"""Two variants of a scenario side by side or in turn, on a local page.

The page puts the question, keeps what was shown and what was said, and tells
how the choice stands down to each answer. It never applies the choice.
"""

from __future__ import annotations

import datetime as dt
import html
import mimetypes
import random
import subprocess
import threading
import urllib.parse
import uuid
from http.server import ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from rank_core import Store, read_log, readings

from . import scenario as scenarios
from .decide import Belief, read
from .serve import Handler
from .settings import load as settings_of

#: A frozen variant may run its own scripts and nothing else: it can load
#: nothing, send nothing, and has an origin of its own.
SANDBOX = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; img-src data:; font-src data:; media-src data:; "
    "form-action 'none'; base-uri 'none'"
)
REPLIES = ("pair", "neither", "skip", "remark")


class Workbench:
    """One sitting over a scenario. The log is the truth; the rest is rebuilt."""

    def __init__(self, domain: str, domain_dir: Path, seed: int | None = None):
        self.domain, self.dir = domain, Path(domain_dir)
        self.store = Store(self.dir)
        self.scenario = scenarios.load(self.dir)
        self.variants = scenarios.Variants(self.dir)
        self.rng = random.Random(seed)
        self.name = "scenario-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.lock = threading.RLock()
        self.asked = 0
        self.budget = self.scenario.sitting
        self.recorded: list[str] = []
        self.undone: list[str] = []
        self.question: dict | None = None
        #: Variants that could not be made, with the reason.
        self.broken: dict[str, str] = {}
        self.learn()
        self.ask()

    # -- the question --------------------------------------------------------
    def learn(self) -> None:
        self.comparisons = self.store.load_comparisons()
        answers = read(self.scenario, self.comparisons, self.variants.items)
        possible = [
            c
            for c in self.scenario.combinations()
            if scenarios.named(c) not in self.broken
        ]
        self.belief = Belief(self.scenario, answers, possible)

    def ask(self) -> None:
        """Choose what to ask next and have both variants ready."""
        while True:
            if self.asked >= self.budget:
                self.question = {"stop": "sitting"}
                return
            self.question = self.belief.next(self.rng)
            if "stop" in self.question:
                return
            try:
                items = self._made(self.question["set"])
            except scenarios.NotAllowed:
                self.question = {"stop": "imported"}
                return
            if items:
                self.question = self.question | {"set": [i.id for i in items]}
                return

    def _made(self, pair):
        items = []
        for levels in pair:
            try:
                items.append(self.variants.get(self.scenario, levels))
            except scenarios.NotAllowed:
                raise
            except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                self.broken[scenarios.named(levels)] = str(error)
                if len(self.belief.combinations) - 1 < 2:
                    raise ValueError(
                        f"no two variants could be made: {error}"
                    ) from None
                self.learn()
                return None
        return items

    # -- replies ---------------------------------------------------------------
    def answer(self, body: dict) -> dict:
        with self.lock:
            kind, members = body.get("kind"), body.get("set")
            record_id = str(body.get("id") or uuid.uuid4())
            said = str(body.get("said") or "").strip() or None
            if kind not in REPLIES:
                raise ValueError(f"unknown reply: {kind!r}")
            members = [str(m) for m in members or []]
            if any(m not in self.variants.items for m in members):
                raise ValueError("an answer names two variants that were shown")
            if len(set(members)) != 2 and (kind != "remark" or members):
                raise ValueError("an answer names two variants that were shown")
            winner = body.get("winner")
            if winner is not None and (kind != "pair" or winner not in members):
                raise ValueError("the preferred variant was not shown")
            replay = read_log(self.store.comparisons_path)
            if record_id in replay.seen_ids | replay.tombstoned:
                return self.state()
            self.store.record_comparison(
                members,
                winner,
                kind=kind,
                context=self.name,
                provenance=self._origin(members, body),
                said=said,
                record_id=record_id,
                items=self.variants.items,
            )
            self.recorded.append(record_id)
            self.undone.clear()
            self.learn()
            current = (self.question or {}).get("set")
            if kind != "remark" and members == current:
                self.asked += 1
                self.ask()
            return self.state()

    def _origin(self, members: list[str], body: dict) -> dict:
        origin = {
            "session": self.name,
            "surface": "scenario",
            "question": self.scenario.question,
        }
        asked = self.question or {}
        if members and asked.get("set") == members:
            origin |= {k: asked[k] for k in ("arm", "value") if k in asked}
        elif members:
            origin["arm"] = "chosen by the person"
        if self.scenario.context:
            origin["context"] = self.scenario.context
        took = body.get("took_ms")
        if isinstance(took, int) and 0 < took < 3_600_000:
            origin["took_ms"] = took
        if isinstance(shown := body.get("presentation"), dict):
            origin["presentation"] = shown
        return origin

    def undo(self, record_id: str | None = None) -> dict:
        """Take back one answer, the last one if none is named, and put its
        question up again if it was the last."""
        with self.lock:
            last = record_id is None
            if last and not self.recorded:
                return self.state()
            record_id = record_id or self.recorded[-1]
            record = next((c for c in self.comparisons if c.id == record_id), None)
            if record is None:
                raise ValueError("no such answer, or it is already undone")
            self.undone.append(self.store.undo(record_id))
            if record_id in self.recorded:
                self.recorded.remove(record_id)
            self.learn()
            if last and record.kind != "remark":
                self.asked = max(self.asked - 1, 0)
                keep = {
                    k: v for k, v in record.provenance.items() if k in ("arm", "value")
                }
                self.question = {"set": record.set} | keep
            elif not last:
                self.ask()
            return self.state()

    def redo(self) -> dict:
        with self.lock:
            if self.undone:
                undo_id = self.undone.pop()
                before = {c.id for c in self.comparisons}
                self.store.undo(undo_id)
                self.learn()
                back = [c for c in self.comparisons if c.id not in before]
                self.recorded += [c.id for c in back]
                self.asked += sum(c.kind != "remark" for c in back)
                self.ask()
            return self.state()

    def pin(self, name, level) -> dict:
        """The person keeps a level, or lets it be asked about again."""
        with self.lock:
            self.scenario = scenarios.pin(self.dir, str(name), level or None)
            self.learn()
            self.ask()
            return self.state()

    def go_on(self) -> dict:
        with self.lock:
            self.budget = self.asked + self.scenario.sitting
            self.ask()
            return self.state()

    def look(self, levels: dict, against: bool = False) -> dict:
        """Make one combination to look at, or to compare with the choice."""
        with self.lock:
            levels = self.scenario.fitted({str(k): str(v) for k, v in levels.items()})
            if levels not in self.belief.combinations:
                raise ValueError("the scenario rules this combination out")
            item = self.variants.get(self.scenario, levels)
            if against:
                own = self.variants.get(self.scenario, self.belief.choice)
                if own.id == item.id:
                    raise ValueError("this is the present choice")
                pair = [own.id, item.id]
                self.rng.shuffle(pair)
                self.question = {"set": pair, "arm": "chosen by the person"}
                self.budget = max(self.budget, self.asked + 1)
            return self.state() | {"look": self.card(item.id)}

    # -- what the page is told -------------------------------------------------
    def card(self, item_id: str) -> dict:
        item, path = self.variants.items.get(item_id), self.variants.path(item_id)
        card = {"id": item_id, "label": item.label if item else item_id}
        if item is None or path is None or not path.is_file():
            return card | {"kind": "gone"}
        levels = item.meta.get("features") or {}
        card["levels"] = {d: levels[d] for d in self.scenario.dimensions if d in levels}
        if path.suffix == ".txt":
            mono = bool(self.scenario.variant.get("mono"))
            text = path.read_text(errors="replace")
            return card | {"kind": "text", "text": text, "mono": mono}
        kind = "page" if path.suffix == ".html" else "picture"
        return card | {
            "kind": kind,
            "src": f"/variant/{urllib.parse.quote(item_id)}",
            "width": self.scenario.variant.get("width"),
        }

    def state(self) -> dict:
        with self.lock:
            asked, belief = self.question or {}, self.belief
            pair = asked.get("set") or []
            shown = [self.variants.items[i].meta["features"] for i in pair]
            about = scenarios.varied(self.scenario, *shown) if pair else []
            cards = {i: self.card(i) for i in pair}
            answers = []
            for a in reversed(belief.answers):
                c = a.record
                cards |= {i: self.card(i) for i in c.set if i not in cards}
                answers.append(
                    {
                        "id": c.id,
                        "at": c.at,
                        "kind": c.kind,
                        "set": c.set,
                        "winner": c.winner,
                        "said": c.said,
                        "about": a.about,
                        "levels": a.shown,
                        "unused": a.unused,
                        "arm": c.provenance.get("arm"),
                        "question": c.provenance.get("question"),
                    }
                )
            return {
                "domain": self.domain,
                "ask": {
                    "set": pair,
                    "about": [self.scenario.dimensions[n].what for n in about],
                    "why": asked.get("arm"),
                }
                if pair
                else None,
                "stop": asked.get("stop"),
                "cards": cards,
                "answers": answers,
                "readings": readings.current(self.store),
                "result": belief.result(),
                "asked": self.asked,
                "budget": self.budget,
                "can_undo": bool(self.recorded),
                "can_redo": bool(self.undone),
                "notes": self.variants.notes
                + [f"could not make {k}: {v}" for k, v in self.broken.items()],
            }


class WorkbenchHandler(Handler):
    """The loopback surface of one workbench."""

    def _page(self, name: str) -> str:
        return resources.files(__package__).joinpath(name).read_text()

    def _get(self):
        path, state = urllib.parse.urlsplit(self.path).path, self.session_state
        if path == "/":
            title = html.escape(state.domain)
            page = self._page("workbench.html").replace("__DOMAIN__", title)
            self._send(200, page.encode(), "text/html; charset=utf-8")
        elif path == "/state":
            self._json(state.state())
        elif path.startswith("/variant/"):
            self._variant(urllib.parse.unquote(path[len("/variant/") :]))
        else:
            self._json({"error": "not found"}, 404)

    def _variant(self, item_id: str):
        path = self.session_state.variants.path(item_id)
        if path is None or not path.is_file():
            self._json({"error": f"no variant {item_id}"}, 404)
            return
        body, kind = path.read_bytes(), mimetypes.guess_type(path.name)[0] or ""
        if path.suffix == ".html":
            # Added when shown, never kept: how the frame tells the page where
            # it is scrolled to and which key was pressed.
            body += f"\n<script>{self._page('frame.js')}</script>".encode()
            kind = "text/html; charset=utf-8"
        self._send(200, body, kind, {"Content-Security-Policy": SANDBOX})

    def _post(self, path, body):
        state = self.session_state
        if path == "/answer":
            reply = state.answer(body)
        elif path == "/undo":
            reply = state.undo(body.get("id"))
        elif path == "/redo":
            reply = state.redo()
        elif path == "/pin":
            reply = state.pin(body.get("dimension"), body.get("level"))
        elif path == "/more":
            reply = state.go_on()
        elif path == "/look":
            reply = state.look(body.get("levels") or {}, bool(body.get("against")))
        else:
            self._json({"error": "not found"}, 404)
            return None
        self._json(reply)
        return None


def build_server(domain, domain_dir, host="127.0.0.1", port=0, seed=None):
    state = Workbench(domain, domain_dir, seed=seed)
    handler = type("BoundWorkbench", (WorkbenchHandler,), {"session_state": state})
    server = ThreadingHTTPServer((host, port), handler)
    server.configured_host = host
    return server, state


def run(domain, domain_dir, host, port, opener=None) -> int:
    server, state = build_server(domain, domain_dir, host, port)
    many = len(state.scenario.combinations())
    print(f"{domain}: {settings_of(domain_dir).question}")
    print(f"{many} combinations, {len(state.belief.used)} answers so far")
    url = f"http://{host}:{server.server_port}/"
    print(f"serving {url}", flush=True)
    if opener:
        opener(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    print(f"recorded {len(state.recorded)} answers")
    return 0
