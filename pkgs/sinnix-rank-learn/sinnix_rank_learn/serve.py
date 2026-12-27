"""Compare, discover and read findings on a page served to this machine only."""

from __future__ import annotations

import datetime as dt
import functools
import html
import json
import mimetypes
import random
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from rank_core.store import append_log, read_log
from sinnix_lib.http import read_body

from . import images, words
from .ask import Asker
from .study import MIN_CHOICES, Study, fresh

QUESTION = "Which do you prefer?"


def question_for(domain_dir: Path) -> str:
    path = domain_dir / "domain.json"
    return json.loads(path.read_text())["question"] if path.exists() else QUESTION


class Session:
    """One sitting. The log is the truth; the rest is rebuilt from it."""

    def __init__(self, domain: str, domain_dir: Path, seed: int | None = None):
        self.study = Study(domain, domain_dir)
        self.question = question_for(self.study.dir)
        self.name = "serve-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.rng = random.Random(seed)
        self.asker = Asker(
            self.study.items, self.study.families, self.rng, self.study.usable
        )
        self.lock = threading.RLock()
        self.queue: list[dict] = []
        self.recorded: list[str] = []
        self.undone: list[str] = []
        self.done = False
        self.strengths, self.weighed_at = None, 0
        self.learn()

    def learn(self) -> None:
        self.behind = False
        study = self.study
        if fresh(study.data, self.weighed_at) or self.strengths is None:
            self.fit = study.fit()
            self.strengths, self.weighed_at = self.fit.strengths, len(study.data)
        else:
            self.fit = study.fit(self.strengths)
        self.asker.update(self.fit, study.data, study.asked())
        self.asker.probes = study.probes(self.fit)

    def refresh(self) -> set[str]:
        """Read the log again; other tools may have written to it."""
        self.study.reload()
        replay = read_log(self.study.store.comparisons_path)
        return replay.seen_ids | replay.tombstoned

    def _fill(self) -> None:
        # A small domain can run out of a second question that differs.
        for _ in range(12 if len(self.study.usable) > 1 else 0):
            if len(self.queue) == 2:
                return
            question = self.asker.next()
            if all(set(q["set"]) != set(question["set"]) for q in self.queue):
                self.queue.append(question)

    def card(self, item_id: str) -> dict:
        item = self.study.items[item_id]
        has_image = bool(item.meta.get("image"))
        return {
            "id": item_id,
            "label": item.label,
            "description": item.meta.get("description"),
            "src": f"/image/{urllib.parse.quote(item_id)}" if has_image else None,
        }

    def status(self) -> dict:
        data = self.study.data
        return {
            "domain": self.study.domain,
            "question": self.question,
            "items": len(self.study.ids),
            "comparisons": len(data),
            "judged_items": len({i for c in data for i in (c.left, c.right)}),
            "this_sitting": len(self.recorded),
            "needed": MIN_CHOICES,
            "can_undo": bool(self.recorded),
            "can_redo": bool(self.undone),
        }

    def next_payload(self) -> dict:
        with self.lock:
            self.catch_up()
            return self._payload()

    def _payload(self) -> dict:
        with self.lock:
            if not self.done:
                self._fill()
            if self.done or not self.queue:
                return {"done": True, "status": self.status()}
            a, b = self.queue[0]["set"]
            ahead = self.queue[1]["set"] if len(self.queue) > 1 else []
            return {
                "pair": {"a": self.card(a), "b": self.card(b)},
                "preload": [self.card(i)["src"] for i in ahead if self.card(i)["src"]],
                "status": self.status(),
            }

    def _members(self, members) -> list[str]:
        if not isinstance(members, list) or len(members) != 2:
            raise ValueError(f"a judgment names exactly two items: {members!r}")
        members = [str(m) for m in members]
        if any(m not in self.study.items for m in members) or members[0] == members[1]:
            raise ValueError(f"not a comparable pair of roster items: {members!r}")
        return members

    def _record(self, record_id, members, winner, kind, took_ms=None) -> None:
        # Any id the log ever carried is refused, undone ones included: a
        # repeated request must neither add a judgment nor revive one.
        record_id = str(record_id or uuid.uuid4())
        if record_id not in self.refresh():
            asked = next(
                (q for q in self.queue if q["set"] == members), {"arm": "direct"}
            )
            origin = {k: v for k, v in asked.items() if k != "set"}
            origin |= {
                "session": self.name,
                "surface": "serve",
                "question": self.question,
            }
            if isinstance(took_ms, int) and 0 < took_ms < 3_600_000:
                origin["took_ms"] = took_ms
            append_log(
                self.study.store.comparisons_path,
                {
                    "id": record_id,
                    "kind": kind,
                    "set": members,
                    "winner": winner,
                    "weight": 1.0,
                    "context": self.name,
                    "provenance": origin,
                },
            )
            self.recorded.append(record_id)
            self.undone.clear()
            self.study.reload()
        # The pair already on its way to the screen stays next.
        self.queue = [q for q in self.queue if set(q["set"]) != set(members)]
        self.asker.asked = self.study.asked()
        self.behind = True

    def catch_up(self) -> None:
        """Learn from the last answer. The reply does not wait for this: the
        next question was chosen before, and the one after it comes later."""
        with self.lock:
            if self.behind:
                self.learn()

    def answer(self, record_id, members, winner, took_ms=None) -> dict:
        with self.lock:
            self.catch_up()
            members = self._members(members)
            winner = str(winner) if winner is not None else None
            if winner is not None and winner not in members:
                raise ValueError(f"winner {winner!r} is not one of {members!r}")
            self._record(record_id, members, winner, "pair", took_ms)
            return self._payload()

    def skip(self, record_id, members) -> dict:
        with self.lock:
            self.catch_up()
            self._record(record_id, self._members(members), None, "skip")
            return self._payload()

    def undo(self) -> dict:
        """Take back the last answer and put its question up again."""
        with self.lock:
            if self.recorded:
                record = next(
                    r
                    for r in read_log(self.study.store.comparisons_path).live
                    if r["id"] == self.recorded[-1]
                )
                self.undone.append(self.study.store.undo(self.recorded.pop()))
                keep = ("arm", "repeat_of", "hypothesis", "expected_bits")
                origin = {k: v for k, v in record["provenance"].items() if k in keep}
                self.queue.insert(0, {"set": record["set"]} | origin)
                self.refresh()
                self.learn()
            return self._payload()

    def redo(self) -> dict:
        with self.lock:
            if self.undone:
                undo_id = self.undone.pop()
                path = self.study.store.comparisons_path
                target = next(
                    json.loads(line)["delete"]
                    for line in path.read_text().splitlines()
                    if f'"{undo_id}"' in line and "delete" in json.loads(line)
                )
                self.study.store.undo(undo_id)
                self.recorded.append(target)
                self.refresh()
                judged = next(
                    set(c.set) for c in self.study.comparisons if c.id == target
                )
                self.queue = [q for q in self.queue if set(q["set"]) != judged]
                self.learn()
            return self._payload()

    def ask_about(self, item_id) -> dict:
        """Put one item up next, against the best liked or a random other."""
        with self.lock:
            item_id = str(item_id)
            self.catch_up()
            if item_id not in self.study.usable:
                raise ValueError(f"no such item to show: {item_id!r}")
            seen = {i for c in self.study.data for i in (c.left, c.right)} - {item_id}
            index = self.study.index
            others = sorted(
                seen & self.study.usable, key=lambda i: -self.fit.mean[index[i]]
            )[:8]
            others = others or [i for i in self.study.usable if i != item_id]
            pair = [item_id, self.rng.choice(others)]
            self.rng.shuffle(pair)
            self.queue.insert(0, {"set": pair, "arm": "chosen by the operator"})
            return self._payload()

    def finish(self) -> dict:
        with self.lock:
            self.done = True
            return {"done": True, "status": self.status()}

    def discover(self) -> dict:
        with self.lock:
            self.catch_up()
            pool = (
                "discovery"
                if any(
                    i.meta.get("pool") == "discovery" for i in self.study.items.values()
                )
                else None
            )
            found = self.study.discover(self.fit, 24, pool)
            for group in found["groups"].values():
                for card in group:
                    path = card.pop("image", None)
                    card |= self.card(card["id"]) | {"file": path}
            return found | {"needed": MIN_CHOICES}

    def findings(self, again: bool = False) -> dict:
        """The last saved report, or a new one that also states its guesses."""
        with self.lock:
            self.catch_up()
            # Another version may have saved other fields; its runs are kept
            # but not shown.
            recipe = self.study.recipe()
            runs = [r for r in self.study.runs() if r["recipe"] == recipe]
            if again or not runs:
                report = self.study.report()
                self.study.save(report)
                if again and self.study.propose(report):
                    self.learn()
            else:
                report = runs[-1]
            report = report | {"hypotheses": self.study.tests()}
            sections = words.findings(report, self.study.standing(report))
            for section in sections:
                for line in section["lines"]:
                    for key in ("examples", "counterexamples"):
                        line[key] = [self._case(case) for case in line.get(key, [])]
            return {
                "made_at": report["made_at"],
                "run": report["run"],
                "sections": sections,
            }

    def _case(self, case: dict) -> dict:
        cards = {}
        for key in ("picked", "over"):
            item_id = self.study.cited.get(case[key])
            cards[key] = self.card(item_id) if item_id else None
        return cards | {"chance_given": case.get("chance_given")}


class Handler(BaseHTTPRequestHandler):
    """Loopback-only JSON and image surface for the page."""

    protocol_version = "HTTP/1.1"
    server_version = "sinnix-rank"
    sys_version = ""
    session_state: Session

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, content_type, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload, code=200):
        self._send(code, json.dumps(payload).encode(), "application/json")

    def _read_body(self):
        raw = read_body(
            self.headers,
            self.rfile,
            max_bytes=sys.maxsize,
            require_content_length=False,
        )
        body = json.loads(raw or b"{}")
        if not isinstance(body, dict):
            raise ValueError("request body must be a JSON object")
        return body

    def _browser_request_allowed(self):
        # Reachability is not authorization for web content. Validate Host
        # before serving private views as well as mutations (DNS rebinding),
        # and reject cross-origin browser requests before reading their body.
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        sites = self.headers.get_all("Sec-Fetch-Site", [])
        bind_host, port = self.server.server_address[:2]
        allowed = {str(bind_host).lower(), self.server.configured_host.lower()}
        if allowed & {"127.0.0.1", "localhost", "::1"}:
            allowed.update({"127.0.0.1", "localhost", "::1"})
        try:
            host = (
                urllib.parse.urlsplit("http://" + hosts[0]) if len(hosts) == 1 else None
            )
            valid = (
                host is not None
                and host.hostname in allowed
                and (host.port if host.port is not None else 80) == port
                and host.username is None
                and host.password is None
                and not host.path
                and not host.query
                and not host.fragment
                and len(origins) <= 1
                and len(sites) <= 1
                and (not sites or sites[0] in {"none", "same-origin"})
            )
            if valid and origins:
                origin = urllib.parse.urlsplit(origins[0])
                valid = (
                    origin.scheme == "http"
                    and origin.hostname == host.hostname
                    and (origin.port if origin.port is not None else 80) == port
                    and origin.username is None
                    and origin.password is None
                    and not origin.path
                    and not origin.query
                    and not origin.fragment
                )
        except ValueError:
            valid = False
        if not valid:
            self.close_connection = True
            self._json({"error": "browser request origin or host refused"}, 403)
        return valid

    def do_GET(self):
        if not self._browser_request_allowed():
            return
        try:
            self._get()
        except (OSError, ValueError) as exc:
            self._json({"error": str(exc)}, 500)

    def _get(self):
        state = self.session_state
        address = urllib.parse.urlsplit(self.path)
        path = address.path
        if path == "/":
            page = resources.files(__package__).joinpath("compare.html").read_text()
            config = json.dumps({"domain": state.study.domain}).replace("<", "\\u003c")
            page = page.replace("__DOMAIN__", html.escape(state.study.domain))
            self._send(
                200,
                page.replace("__CONFIG_JSON__", config).encode(),
                "text/html; charset=utf-8",
            )
        elif path == "/next":
            self._json(state.next_payload())
        elif path == "/status":
            self._json(state.status())
        elif path == "/discover":
            self._json(state.discover())
        elif path == "/findings":
            self._json(state.findings())
        elif path.startswith("/image/"):
            self._image(
                urllib.parse.unquote(path[len("/image/") :]), address.query == "small"
            )
        else:
            self._json({"error": "not found"}, 404)

    def _image(self, item_id, small):
        # The roster is the only source of paths, so a crafted request reaches
        # no file the operator did not register.
        item = self.session_state.study.items.get(item_id)
        image = item.meta.get("image") if item else None
        source = Path(image) if image else None
        if source is None or not source.is_file():
            self._json({"error": f"no image for item {item_id}"}, 404)
            return
        kind = mimetypes.guess_type(source.name)[0] or "application/octet-stream"
        body, kind = (
            (_small(source), "image/jpeg") if small else (source.read_bytes(), kind)
        )
        self._send(200, body, kind, {"Cache-Control": "max-age=3600"})

    def do_POST(self):
        if not self._browser_request_allowed():
            return
        content_types = self.headers.get_all("Content-Type", [])
        if len(content_types) > 1 or (
            content_types
            and content_types[0].split(";", 1)[0].strip().lower() != "application/json"
        ):
            self.close_connection = True
            self._json({"error": "expected application/json"}, 415)
            return
        state = self.session_state
        path = urllib.parse.urlsplit(self.path).path
        try:
            body = self._read_body()
            if path == "/answer":
                self._json(
                    state.answer(
                        body.get("id"),
                        body.get("set"),
                        body.get("winner"),
                        body.get("took_ms"),
                    )
                )
            elif path == "/skip":
                self._json(state.skip(body.get("id"), body.get("set")))
            elif path == "/undo":
                self._json(state.undo())
            elif path == "/redo":
                self._json(state.redo())
            elif path == "/ask":
                self._json(state.ask_about(body.get("id")))
            elif path == "/findings":
                self._json(state.findings(again=True))
            elif path == "/quit":
                self._json(state.finish())
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self._json({"error": "not found"}, 404)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            self._json({"error": str(exc)}, 400)
        else:
            state.catch_up()


@functools.lru_cache(maxsize=256)
def _small(source: Path) -> bytes:
    return images.thumbnail(source)


def build_server(domain: str, domain_dir: Path, host="127.0.0.1", port=0, seed=None):
    """(bound server, session). The origin and host checks are not a login."""
    state = Session(domain, domain_dir, seed=seed)
    handler = type("BoundHandler", (Handler,), {"session_state": state})
    server = ThreadingHTTPServer((host, port), handler)
    server.configured_host = host
    return server, state


def run(domain: str, domain_dir: Path, host: str, port: int, opener=None) -> int:
    started = time.monotonic()
    server, state = build_server(domain, domain_dir, host, port)
    status = state.status()
    missing = [i for i in state.study.ids if i not in state.study.usable]
    if missing:
        print(
            f"{len(missing)} item(s) have no image file and are left out, e.g. {', '.join(missing[:5])}. "
            f"`sinnix rank relocate {domain} --under DIR` finds moved files.",
            file=sys.stderr,
        )
    print(
        f"{domain}: {status['items']} items, {status['comparisons']} choices, "
        f"ready in {time.monotonic() - started:.1f} s"
    )
    url = f"http://{host}:{server.server_port}/"
    # Flushed: the URL is the only way in, and a redirected stdout would hold
    # it in the buffer until the server stops.
    print(f"serving {url}", flush=True)
    if opener:
        opener(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    print(f"recorded {len(state.recorded)} choices")
    return 0
