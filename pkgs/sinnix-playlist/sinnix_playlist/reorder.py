"""Rearranging the real playlist: a plan, a journal, and a careful runner.

A plan is a file: the order it was made from, the order it leads to and every
single move. Carrying it out never trusts its own count of what was done. It
reads the playlist and looks up which of the plan's states that is, so a lost
reply, a crash or a pause all continue the same way. An order that is not one
of those states means someone else changed the playlist, and nothing is sent.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sinnix_lib.atomic import atomic_publish
from sinnix_lib.ledger import append_jsonl, iter_jsonl, utc_ts
from sinnix_lib.lock import LockBusy, flock

from . import moves as steps
from .moves import Move
from .youtube import DAILY, READ, WRITE, Api, ApiError, Listed, Uncertain

#: A list read right after a write can still show the older order.
WAITS = (0, 3, 10, 30)
#: The whole list is read again after the first move and then this often.
CHECK_EVERY = 10
ATTEMPTS = 5
QUOTA = {"quotaExceeded", "dailyLimitExceeded"}
SLOW_DOWN = {"rateLimitExceeded", "userRateLimitExceeded", "conflict"}


class Stopped(Exception):
    """The run ended early. `kind` says why; every kind but `changed` and
    `refused` can be continued with the same plan."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


# The order, with a placeholder for every position the API leaves out.
def order_of(rows: list[Listed]) -> list[str]:
    out: list[str] = []
    hidden = 0
    for row in rows:
        while len(out) < row.position:
            out.append(f"hidden:{hidden}")
            hidden += 1
        if len(out) != row.position or row.id in out:
            raise ValueError("two entries at one position")
        out.append(row.id)
    return out


def read(api: Api, playlist: str, sleep=time.sleep) -> list[Listed]:
    """All entries from one consistent pass."""
    problem: Exception | None = None
    for wait in (0, 2, 5, 15):
        sleep(wait)
        try:
            rows = api.entries(playlist)
            order_of(rows)
            return rows
        except (Uncertain, ValueError) as error:
            problem = error
        except ApiError as error:
            if error.reason not in SLOW_DOWN:
                raise
            sleep(error.wait)
            problem = error
    raise Stopped("unsettled", f"the playlist could not be read: {problem}")


@dataclass
class Plan:
    id: str
    at: str
    playlist: str
    why: str
    entries: dict[str, dict]
    order: list[str]
    moves: list[Move]
    undoes: str | None = None
    v: int = 1
    states: list[list[str]] = field(init=False, repr=False)

    def __post_init__(self):
        self.states = steps.states(self.order, self.moves)

    @property
    def result(self) -> list[str]:
        return self.states[-1]

    def units(self, done: int = 0) -> int:
        """Quota for the remaining moves: a look and a write each, the
        repeated full reads, and those at the start, after the first move, at
        the end and for the closing comparison."""
        left = len(self.moves) - done
        if not left:
            return 0
        pages = max(1, -(-len(self.order) // 50))
        reads = 4 + left // CHECK_EVERY
        return left * (READ + WRITE) + reads * pages * READ


def merge(wanted: list[str], current: list[str]) -> list[str]:
    """`wanted` for the entries that exist now. An entry it does not know
    keeps its place behind the entry it follows today."""
    present, known = set(current), set(wanted)
    out = [entry for entry in wanted if entry in present]
    previous = None
    for entry in current:
        if entry not in known:
            out.insert(out.index(previous) + 1 if previous in out else 0, entry)
        previous = entry
    return out


def make(
    playlist: str,
    rows: list[Listed],
    wanted: list[str],
    why: str,
    undoes: str | None = None,
) -> Plan:
    order = order_of(rows)
    visible = [row.id for row in rows]
    return Plan(
        id=datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4],
        at=utc_ts(),
        playlist=playlist,
        why=why,
        entries={
            row.id: {"video": row.video, "title": row.title, "note": row.note}
            for row in rows
        },
        order=order,
        moves=steps.moves(order, merge(wanted, visible)),
        undoes=undoes,
    )


class Book:
    """Plans, their journals and the count of quota units, on disk."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def folder(self, plan: str) -> Path:
        if Path(plan).name != plan or not plan:
            raise ValueError(f"not a plan id: {plan!r}")
        return self.root / plan

    def save(self, plan: Plan) -> Path:
        folder = self.folder(plan.id)
        folder.mkdir(parents=True, mode=0o700)
        row = {k: v for k, v in asdict(plan).items() if k != "states"}
        path = folder / "plan.json"
        atomic_publish(
            path, json.dumps(row, indent=1, ensure_ascii=False).encode(), fsync=True
        )
        return path

    def load(self, plan: str) -> Plan:
        path = self.folder(plan) / "plan.json"
        if not path.is_file():
            raise ValueError(f"no plan {plan!r}")
        row = json.loads(path.read_text())
        row["moves"] = [Move(**m) for m in row["moves"]]
        return Plan(**row)

    def plans(self) -> list[str]:
        return sorted(p.parent.name for p in self.root.glob("*/plan.json"))

    def note(self, plan: str, event: str, **details) -> None:
        append_jsonl(
            self.folder(plan) / "journal.jsonl",
            {"at": utc_ts(), "event": event} | details,
            mode=0o600,
            fsync=True,
        )

    def events(self, plan: str) -> list[dict]:
        return list(iter_jsonl(self.folder(plan) / "journal.jsonl"))

    def done(self, plan: str) -> int:
        """Moves known to have landed, from the last entry that says so."""
        counts = [e["done"] for e in self.events(plan) if "done" in e]
        return counts[-1] if counts else 0

    def spend(self, units: int, call: str) -> None:
        append_jsonl(
            self.root / "quota.jsonl",
            {"at": utc_ts(), "day": quota_day(), "units": units, "call": call},
            mode=0o600,
        )

    def spent(self) -> int:
        today = quota_day()
        return sum(
            row["units"]
            for row in iter_jsonl(self.root / "quota.jsonl")
            if row["day"] == today
        )


PACIFIC = ZoneInfo("America/Los_Angeles")


def quota_day(now: datetime | None = None) -> str:
    return (now or datetime.now(PACIFIC)).astimezone(PACIFIC).strftime("%Y-%m-%d")


def quota_resets(now: datetime | None = None) -> datetime:
    """The next midnight in California, in local time."""
    today = (now or datetime.now(PACIFIC)).astimezone(PACIFIC)
    tomorrow = (today + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return tomorrow.astimezone()


class Runner:
    def __init__(
        self,
        plan: Plan,
        api: Api,
        book: Book,
        *,
        budget: int = DAILY,
        sleep: Callable[[float], None] = time.sleep,
        say: Callable[[int, int, str], None] = lambda done, total, text: None,
    ):
        self.plan, self.api, self.book = plan, api, book
        self.budget, self.sleep, self.say = budget, sleep, say
        self.total = len(plan.moves)
        #: Off once the service has refused a tag that a full read proved right.
        self.tags = True

    def left(self) -> int:
        """How many moves the playlist itself still lacks. Sends none."""
        return self.total - self.locate(self.book.done(self.plan.id))

    def run(self, agreed: int | None = None) -> None:
        """Carry the plan out, or raise `Stopped`. Safe to call again.

        With `agreed`, no more moves than that: they are what was consented to.
        """
        try:
            with flock(self.book.root / "run.lock", blocking=False):
                self._run(agreed)
        except LockBusy:
            raise Stopped(
                "busy", "another run is rearranging this playlist now"
            ) from None

    def _run(self, agreed: int | None) -> None:
        try:
            done = self.book.done(self.plan.id)
            self.book.note(self.plan.id, "started", done=done)
            done = self.locate(done)
            if agreed is not None and self.total - done > agreed:
                raise Stopped(
                    "changed",
                    f"{self.total - done} moves are left now, not the {agreed} "
                    "agreed to. Nothing was sent.",
                )
            since = stalled = 0
            while done < self.total:
                before, done = done, self.step(done)
                since = since + 1 if done == before + 1 else CHECK_EVERY
                if done in (1, self.total) or since >= CHECK_EVERY:
                    done, since = self.locate(done), 0
                stalled = stalled + 1 if done <= before else 0
                if stalled == ATTEMPTS:
                    raise Stopped(
                        "unsettled",
                        f"YouTube accepts move {done + 1} but the playlist does "
                        "not show it. Continue later.",
                    )
            self.compare()
        except ApiError as error:
            stopped = self.explain(error)
            self.book.note(self.plan.id, "stopped", why=stopped.kind)
            raise stopped from None
        except Stopped as stopped:
            self.book.note(self.plan.id, "stopped", why=stopped.kind)
            raise
        self.book.note(self.plan.id, "finished", done=done)

    def explain(self, error: ApiError) -> Stopped:
        if error.reason in QUOTA:
            return Stopped(
                "quota",
                f"YouTube's daily quota is used up. It resets at "
                f"{quota_resets():%Y-%m-%d %H:%M}; continue then.",
            )
        if error.status == 401:
            return Stopped("login", "YouTube no longer accepts this login.")
        if error.reason == "manualSortRequired":
            return Stopped(
                "refused",
                "This playlist is sorted by a rule. Set its order to Manual on "
                "YouTube first; that is your setting to change, not this tool's.",
            )
        return Stopped("refused", str(error))

    # Reading.
    def locate(self, expected: int) -> int:
        """How many moves the playlist shows as done.

        `expected` or one more is taken at once. Anything else may be an old
        copy of the list, so it is read again before it is believed.
        """
        entries, seen = set(self.plan.states[0]), []
        for wait in WAITS:
            self.sleep(wait)
            rows = read(self.api, self.plan.playlist, self.sleep)
            seen = order_of(rows)
            for done in (expected, expected + 1):
                if done <= self.total and seen == self.plan.states[done]:
                    return self._found(done, expected)
            if set(seen) != entries:
                break
        if seen in self.plan.states:
            return self._found(self.plan.states.index(seen), expected)
        gone, new = len(entries - set(seen)), len(set(seen) - entries)
        what = (
            f"{gone} entries are gone and {new} are new"
            if gone or new
            else "its order is not one this plan passes through"
        )
        raise Stopped(
            "changed",
            f"The playlist was changed by something else: {what}. "
            "Nothing more was sent. Make a new plan from how it is now.",
        )

    def _found(self, done: int, expected: int) -> int:
        self.book.note(self.plan.id, "read", done=done)
        if done != expected:
            self.say(done, self.total, "position in the plan corrected by reading")
        return done

    # Writing.
    def afford(self) -> None:
        # Always leave enough for the closing check.
        need = READ + WRITE + 2 * -(-len(self.plan.order) // 50)
        if self.book.spent() + need > self.budget:
            raise Stopped(
                "budget",
                f"Paused at {self.book.spent()} of {self.budget} quota units for today. "
                f"The count starts again at {quota_resets():%Y-%m-%d %H:%M}.",
            )

    def step(self, done: int) -> int:
        """Send move number `done`, and say how many are done afterwards."""
        move = self.plan.moves[done]
        video = self.plan.entries[move.entry]["video"]
        for attempt in range(ATTEMPTS):
            self.sleep(0 if attempt == 0 else 2.0**attempt)
            self.afford()
            try:
                seen = self.api.entry(move.entry)
            except Uncertain:
                continue
            except ApiError as error:
                if error.reason not in SLOW_DOWN:
                    raise
                self.sleep(error.wait)
                continue
            if seen is None or seen.position != move.origin or seen.video != video:
                now = self.locate(done)
                if now != done:
                    return now
                continue
            self.book.note(self.plan.id, "sending", move=done)
            try:
                reply = self.api.move(
                    self.plan.playlist,
                    move.entry,
                    video,
                    move.to,
                    seen.etag if self.tags else "",
                )
            except Uncertain:
                # It may have landed. Only the playlist knows.
                now = self.locate(done)
                if now != done:
                    return now
                continue
            except ApiError as error:
                if error.status == 412:
                    now = self.locate(done)
                    if now != done:
                        return now
                    # The whole list was just read and is as expected, so the
                    # tag is what the service got wrong, not the order.
                    self.tags = False
                    self.book.note(self.plan.id, "tags refused")
                    continue
                if error.reason not in SLOW_DOWN:
                    raise
                self.sleep(error.wait)
                continue
            if reply.id != move.entry or reply.position != move.to:
                return self.locate(done + 1)
            self.book.note(self.plan.id, "moved", move=done, done=done + 1)
            title = self.plan.entries[move.entry]["title"]
            self.say(done + 1, self.total, title)
            return done + 1
        raise Stopped(
            "unsettled",
            f"Move {done + 1} did not go through after {ATTEMPTS} attempts. "
            "The playlist is in a known state; continue later.",
        )

    def compare(self) -> None:
        """Hold every entry against the plan's record of it."""
        rows = {row.id: row for row in read(self.api, self.plan.playlist, self.sleep)}
        differ = sum(
            entry not in rows
            or (rows[entry].video, rows[entry].note) != (was["video"], was["note"])
            for entry, was in self.plan.entries.items()
        )
        if differ:
            raise Stopped(
                "unsettled",
                f"The order is right, but {differ} entries differ from before in "
                "their video or note.",
            )
