"""Compare, discover and read findings on a page served to this machine only."""

from __future__ import annotations

import copy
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

from rank_core import read_log
from sinnix_lib.atomic import atomic_publish
from sinnix_lib.http import read_body

from . import images, settings, words
from .ask import Asker
from .criteria import FOLDER, Place
from .observed import digest
from .study import ALONE, MIN_CHOICES, Study, fresh


def question_for(domain_dir: Path) -> str:
    return settings.load(domain_dir).question


class Session:
    """One sitting. The log is the truth; the rest is rebuilt from it."""

    def __init__(
        self, domain: str, domain_dir: Path, seed: int | None = None, base: str = ""
    ):
        self.study = Study(domain, domain_dir)
        self.settings = self.study.settings
        self.question = self.settings.question
        #: Where this session's addresses begin on the server.
        self.base = base
        self.name = "serve-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.rng = random.Random(seed)
        self.asker = Asker(
            self.study.items,
            self.study.families,
            self.rng,
            self.study.usable,
            self.settings.cover,
            self.settings.across,
        )
        self.lock = threading.RLock()
        #: Taken before the other one, never while holding it.
        self.reporting = threading.Lock()
        self.queue: list[dict] = []
        self.recorded: list[str] = []
        self.undone: list[str] = []
        self.done = False
        self.weighing: threading.Thread | None = None
        self.strengths, self.weighed_at = self._recall()
        self.learn()

    def learn(self) -> None:
        self.behind = False
        study = self.study
        if self.strengths:
            self.fit = study.fit(self.strengths)
            now, before = len(study.data), self.weighed_at
            if now != before and fresh(study.data, before):
                self._weigh()
        else:
            self.fit = study.fit()
            self._weighed(self.fit.strengths, study)
        self.asker.update(self.fit, study.data, study.asked(), study.not_known)
        self.asker.probes = study.probes(self.fit)

    def _weigh(self) -> None:
        """Choose the strengths of the inputs anew, beside the questions. With
        several models and hundreds of answers it takes longer than a person
        waits; until it is done the strengths from before are used."""
        if self.weighing and self.weighing.is_alive():
            return
        # Reading the log again gives the study new answers, not its copy.
        study = copy.copy(self.study)

        def work():
            found = study.fit()
            with self.lock:
                self._weighed(found.strengths, study)
                self.behind = True

        self.weighing = threading.Thread(target=work, daemon=True)
        self.weighing.start()

    def _weighed(self, strengths: dict[str, float], study: Study) -> None:
        self.strengths, self.weighed_at = strengths, len(study.data)
        row = {
            "strengths": strengths,
            "choices": self.weighed_at,
            "inputs": self._inputs(study),
        }
        path = self.study.derived / "strengths.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_publish(path, json.dumps(row).encode(), fsync=False, mode=0o600)

    @staticmethod
    def _inputs(study: Study) -> str:
        """Another text when an input was added, or covers other items."""
        told = [study.recipe(), sorted(study.kernels), study.inputs()["items"]]
        # Only now has everything been read that says which items it covers.
        told += sorted([name, int(has.sum())] for name, has in study.known.items())
        return digest([json.dumps(told, sort_keys=True)])[:16]

    def _recall(self) -> tuple[dict[str, float] | None, int]:
        """The strengths of the last sitting, if all its inputs still exist.
        If there are others now, these serve until all are weighed anew."""
        if not self.study.data:
            return None, 0
        try:
            row = json.loads((self.study.derived / "strengths.json").read_text())
            strengths, choices = dict(row["strengths"]), int(row["choices"])
            same = row["inputs"] == self._inputs(self.study)
        except (OSError, ValueError, KeyError, TypeError):
            return None, 0
        if set(strengths) - {*self.study.kernels, ALONE}:
            return None, 0
        return strengths, choices if same else 0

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
        card = {
            "id": item_id,
            "label": item.label,
            "description": item.meta.get("description"),
            "src": f"{self.base}/image/{urllib.parse.quote(item_id)}"
            if has_image
            else None,
        }
        if self.settings.captions:
            page = str(item.meta.get("page") or "")
            card["caption"] = {
                "by": item.meta.get("creator"),
                "about": item.meta.get("about"),
                "link": page if page.startswith("https://") else None,
            }
        return card

    def lead(self, shown: int) -> str:
        """What the page says after the question, for this many items."""
        whole = self.question.endswith("?")
        if not self.settings.criterion:
            return "Pick the best of these." if shown > 2 else ""
        if whole:
            return "Pick one of these." if shown > 2 else ""
        return "Which has most of it?" if shown > 2 else "Which has more of it?"

    def status(self) -> dict:
        data = self.study.data
        shown = {i for c in self.study.comparisons for i in c.set}
        return {
            "to_cover": len(set(self.asker.usable) - shown)
            if self.settings.cover
            else 0,
            "not_known": len(self.study.not_known),
            "domain": self.study.domain,
            "question": self.question,
            "items": len(self.study.ids),
            "comparisons": self.study.answers,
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
            cards = [self.card(i) for i in self.queue[0]["set"]]
            ahead = self.queue[1]["set"] if len(self.queue) > 1 else []
            return {
                "cards": cards,
                "lead": self.lead(len(cards)),
                "pair": {"a": cards[0], "b": cards[1]} if len(cards) == 2 else None,
                "preload": [self.card(i)["src"] for i in ahead if self.card(i)["src"]],
                "status": self.status(),
            }

    def _members(self, members) -> list[str]:
        if not isinstance(members, list):
            raise ValueError(f"a judgment names its items: {members!r}")
        members = [str(m) for m in members]
        if len(members) != 2 and all(q["set"] != members for q in self.queue):
            raise ValueError(
                f"a judgment names exactly two items, or the set shown: {members!r}"
            )
        if any(m not in self.study.items for m in members) or len(set(members)) < 2:
            raise ValueError(f"not a comparable set of roster items: {members!r}")
        return members

    def _record(
        self, record_id, members, winner, kind, took_ms=None, details=None
    ) -> None:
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
            if lead := self.lead(len(members)):
                origin["lead"] = lead
            origin |= details or {}
            if isinstance(took_ms, int) and 0 < took_ms < 3_600_000:
                origin["took_ms"] = took_ms
            self.study.store.record_comparison(
                members,
                winner,
                kind=kind,
                context=self.name,
                provenance=origin,
                record_id=record_id,
                items=self.study.items,
            )
            self.recorded.append(record_id)
            self.undone.clear()
            self.study.reload()
        # The pair already on its way to the screen stays next.
        self.queue = [q for q in self.queue if set(q["set"]) != set(members)]
        self.asker.asked = self.study.asked()
        self.asker.set_aside(self.study.not_known)
        self.behind = True

    def catch_up(self) -> None:
        """Learn from the last answer. The reply does not wait for this: the
        next question was chosen before, and the one after it comes later."""
        with self.lock:
            if self.behind:
                self.learn()

    def answer(self, record_id, members, winner, took_ms=None, opened=None) -> dict:
        with self.lock:
            self.catch_up()
            members = self._members(members)
            winner = str(winner) if winner is not None else None
            if winner is not None and winner not in members:
                raise ValueError(f"winner {winner!r} is not one of {members!r}")
            if winner is None and len(members) > 2:
                raise ValueError("a tie is between two items; skip the others")
            kind = "pair" if len(members) == 2 else "choice-set"
            looked = [m for m in members if m in (opened or [])]
            details = {"opened": looked} if looked else None
            self._record(record_id, members, winner, kind, took_ms, details)
            return self._payload()

    def skip(self, record_id, members) -> dict:
        with self.lock:
            self.catch_up()
            self._record(record_id, self._members(members), None, "skip")
            return self._payload()

    def not_known(self, record_id, members, which) -> dict:
        """The person does not know some of the items shown. That says nothing
        about liking them; they are not asked about until judged by choice."""
        with self.lock:
            self.catch_up()
            members = self._members(members)
            which = [m for m in members if m in (which or [])]
            if not which:
                raise ValueError("an unknown item must be one of those shown")
            asked = next((q for q in self.queue if q["set"] == members), None)
            details = {"unknown": which}
            self._record(record_id, members, None, "unknown", details=details)
            self.queue = [q for q in self.queue if not set(which) & set(q["set"])]
            left = [m for m in members if m not in which]
            if asked and len(members) > 2 and len(left) > 1:
                self.queue.insert(0, asked | {"set": left})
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
                back = set(record["set"])
                self.queue = [q for q in self.queue if not set(q["set"]) <= back]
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
            cards = [self.card(i) for i in sorted(self.study.not_known)]
            found["groups"] = {"not_known": cards} | found["groups"]
            return found | {"needed": MIN_CHOICES}

    def findings(self, again: bool = False) -> dict:
        """The last saved report, or a new one that also states its guesses.

        A new one can take minutes. It is made from the answers so far, while
        questions go on; whoever asks for it meanwhile waits for the same one.
        """
        with self.reporting:
            with self.lock:
                self.catch_up()
                study = copy.copy(self.study)
            # Another version may have saved other fields; its runs are kept
            # but not shown.
            recipe = study.recipe()
            runs = [r for r in study.runs() if r["recipe"] == recipe]
            new = again or not runs
            report = study.report() if new else runs[-1]
            if new:
                study.save(report)
        with self.lock:
            if again and self.study.propose(report):
                self.learn()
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


class Sessions:
    """What one page can switch between, by the first part of the address. A
    criterion is opened when somebody goes there."""

    def __init__(self, main: Session, others: dict[str, Session], place: Place):
        self.running = {"": main} | others
        self.place = place
        self.lock = threading.Lock()

    def _open(self, folder: Path) -> Session:
        for session in self.running.values():
            if session.settings.criterion and session.study.dir.name == folder.name:
                return session
        base = f"/{folder.name}"
        session = Session(self.place.name(folder), folder, base=base)
        self.running[folder.name] = session
        return session

    def ask(self, wording: str) -> Session:
        """The session for a criterion in these words, new or not."""
        with self.lock:
            return self._open(self.place.prepare(wording))

    def routed(self, path: str) -> tuple[Session, str]:
        """The session an address belongs to, and the rest of the address."""
        name, _, rest = path.lstrip("/").partition("/")
        if name in self.running and name:
            return self.running[name], "/" + rest
        if FOLDER.fullmatch(name) and name in (asked := self.place.asked()):
            return self.ask(asked[name]), "/" + rest
        return self.running[""], path

    def listed(self, here: Session) -> list[dict]:
        rows = {
            s.study.dir.name: (s.question, s.base)
            if s.settings.criterion
            else (name or s.study.dir.name, s.base)
            for name, s in list(self.running.items())
        }
        for name, wording in self.place.asked().items():
            rows.setdefault(name, (wording, f"/{name}"))
        return [
            {"name": label, "href": base + "/"}
            | ({"here": True} if name == here.study.dir.name else {})
            for name, (label, base) in rows.items()
        ]


class Handler(BaseHTTPRequestHandler):
    """Loopback-only JSON and image surface for the page."""

    protocol_version = "HTTP/1.1"
    server_version = "sinnix-rank"
    sys_version = ""
    sessions: Sessions | None = None
    session_state: Session | None = None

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

    def _routed(self, path: str) -> str:
        """Choose the session a path belongs to; the rest is its address."""
        if self.sessions:
            self.session_state, path = self.sessions.routed(path)
        return path

    def _get(self):
        address = urllib.parse.urlsplit(self.path)
        path = self._routed(address.path)
        state = self.session_state
        if path == "/":
            page = resources.files(__package__).joinpath("compare.html").read_text()
            config = {
                "domain": state.study.domain,
                "base": state.base,
                "noun": state.study.noun,
                "unknown": state.settings.unknown,
                "criterion": state.settings.criterion,
                "questions": self.sessions.listed(state),
            }
            config = json.dumps(config).replace("<", "\\u003c")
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
        try:
            state = self._post(urllib.parse.urlsplit(self.path).path, self._read_body())
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            self._json({"error": str(exc)}, 400)
        else:
            if state:
                state.catch_up()

    def _post(self, path, body):
        """Answer a request; returns the session that may learn from it."""
        path = self._routed(path)
        state = self.session_state
        if path == "/criterion":
            asked = self.sessions.ask(body.get("wording"))
            self._json({"href": asked.base + "/"})
        elif path == "/answer":
            self._json(
                state.answer(
                    body.get("id"),
                    body.get("set"),
                    body.get("winner"),
                    body.get("took_ms"),
                    body.get("opened"),
                )
            )
        elif path == "/skip":
            self._json(state.skip(body.get("id"), body.get("set")))
        elif path == "/unknown":
            self._json(
                state.not_known(body.get("id"), body.get("set"), body.get("which"))
            )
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
        return state


@functools.lru_cache(maxsize=256)
def _small(source: Path) -> bytes:
    return images.thumbnail(source)


def build_server(
    domain: str,
    domain_dir: Path,
    host="127.0.0.1",
    port=0,
    seed=None,
    also=None,
    place: Place | None = None,
):
    """(bound server, session). The origin and host checks are not a login.

    `also` names further domains, such as other questions about the same
    items, that the page can switch to: {"song": (domain, directory)}. Criteria
    that somebody words on the page are kept in `place`.
    """
    state = Session(domain, domain_dir, seed=seed)
    sessions = {
        name: Session(other, path, seed=seed, base=f"/{name}")
        for name, (other, path) in (also or {}).items()
    }
    place = place or Place.beside(domain, Path(domain_dir))
    switch = Sessions(state, sessions, place)
    handler = type("BoundHandler", (Handler,), {"sessions": switch})
    server = ThreadingHTTPServer((host, port), handler)
    server.configured_host = host
    return server, state


def run(
    domain: str,
    domain_dir: Path,
    host: str,
    port: int,
    opener=None,
    also=None,
    place: Place | None = None,
) -> int:
    started = time.monotonic()
    server, state = build_server(domain, domain_dir, host, port, also=also, place=place)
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
    sessions = server.RequestHandlerClass.sessions.running.values()
    print(f"recorded {sum(len(s.recorded) for s in sessions)} choices")
    return 0
