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
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sinnix_lib.atomic import atomic_publish
from sinnix_lib.ledger import append_jsonl, iter_jsonl, utc_ts
from sinnix_lib.lock import LockBusy, flock

from . import moves as steps
from .login import LoginNeeded
from .moves import Move
from .youtube import DAILY, READ, WRITE, Api, ApiError, Listed, Uncertain

#: A list read right after a write can still show the older order.
WAITS = (0, 3, 10, 30)
#: Seconds after which no copy of the list is taken to be older than a write.
SETTLED = 600
#: The whole list is read again after the first move and then this often.
CHECK_EVERY = 10
ATTEMPTS = 5
QUOTA = {"quotaExceeded", "dailyLimitExceeded", "dailyLimitExceededUnreg"}
SLOW_DOWN = {
    "rateLimitExceeded",
    "userRateLimitExceeded",
    "servingLimitExceeded",
    "conflict",
}


def slow_down(error: ApiError) -> bool:
    return error.reason in SLOW_DOWN or (
        error.status == 429 and error.reason not in QUOTA
    )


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


def shown(order: list[str]) -> list[str]:
    """The part of an order that a reading can show: nothing tells how many
    hidden entries come after the last visible one."""
    end = len(order)
    while end and order[end - 1].startswith("hidden:"):
        end -= 1
    return order[:end]


def forecast(moves: int, entries: int) -> int:
    """Quota for that many moves: a look at the entry, a count and a write
    each, the repeated full reads, and those before the question, at the
    start, after the first move, at the end and for the closing comparison."""
    pages = max(1, -(-entries // 50))
    reads = 5 + moves // CHECK_EVERY
    return moves * (2 * READ + WRITE) + reads * pages * READ if moves else 0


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
            if not slow_down(error):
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
        return forecast(len(self.moves) - done, len(self.order))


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
    # YouTube refuses to move an entry whose video is gone.
    fixed = {row.id for row in rows if row.state != "ok"}
    target = steps.settle(merge(wanted, visible), visible, fixed)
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
        moves=steps.moves(order, target, fixed),
        undoes=undoes,
    )


class Book:
    """Plans, their journals and the count of quota units, on disk.

    The count and the locks are in `shared`: the quota belongs to the Google
    project and a playlist can be set up under two names.
    """

    def __init__(self, root: Path, shared: Path | None = None):
        self.root = Path(root)
        self.shared = Path(shared or root)
        self.quota = self.shared / "quota.jsonl"

    def lock(self, playlist: str) -> Path:
        return self.shared / f"{playlist}.lock"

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

    def unsettled(self, plan: str) -> bool:
        """Whether the last event is a write without a known outcome."""
        told = [
            e["event"]
            for e in self.events(plan)
            if e["event"] in ("sending", "moved", "read")
        ]
        return bool(told) and told[-1] == "sending"

    def wrote(self, plan: str) -> str:
        """When this plan last wrote, as a sortable text."""
        return max(
            (e["at"] for e in self.events(plan) if e["event"] in WROTE), default=""
        )

    def settled(self, plan: str) -> bool:
        """Whether an order from before this plan's moves can be a new one:
        its last write is long ago, or another plan has written since."""
        mine = self.wrote(plan)
        if not mine or any(self.wrote(p) > mine for p in self.plans() if p != plan):
            return True
        age = datetime.now(UTC) - datetime.fromisoformat(mine)
        return age.total_seconds() > SETTLED

    def spend(self, units: int, call: str) -> None:
        self.shared.mkdir(parents=True, exist_ok=True, mode=0o700)
        append_jsonl(
            self.quota,
            {"at": utc_ts(), "day": quota_day(), "units": units, "call": call},
            mode=0o600,
        )

    def spent(self) -> int:
        today = quota_day()
        return sum(
            row["units"] for row in iter_jsonl(self.quota) if row["day"] == today
        )


WROTE = ("sending", "moved")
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
        self.states = [shown(order) for order in plan.states]
        #: Off once the service has refused a tag that a full read proved right.
        self.tags = True
        self.held = False
        self.count: int | None = None

    @contextmanager
    def alone(self):
        """Hold the playlist, from the first reading to the last write."""
        if self.held:
            yield
            return
        try:
            with flock(self.book.lock(self.plan.playlist), blocking=False):
                self.held = True
                try:
                    yield
                finally:
                    self.held = False
        except LockBusy:
            raise Stopped(
                "busy", "another run is rearranging this playlist now"
            ) from None

    @contextmanager
    def told(self):
        """Every way to end early is written down and raised as `Stopped`."""
        try:
            yield
        except (Stopped, ApiError, LoginNeeded, Uncertain) as error:
            if isinstance(error, ApiError):
                stopped = self.explain(error)
            elif isinstance(error, LoginNeeded):
                stopped = Stopped("login", str(error))
            elif isinstance(error, Uncertain):
                stopped = Stopped("unsettled", f"{error}. Continue later.")
            else:
                stopped = error
            self.book.note(self.plan.id, "stopped", why=stopped.kind)
            raise stopped from None

    def left(self) -> int:
        """How many moves the playlist itself still lacks. Sends none."""
        with self.alone(), self.told():
            self.afford()
            done = self.book.done(self.plan.id)
            return self.total - self.locate(
                done,
                pending=self.book.unsettled(self.plan.id),
                back=self.book.settled(self.plan.id),
            )

    def run(self, agreed: int | None = None) -> None:
        """Carry the plan out, or raise `Stopped`. Safe to call again.

        With `agreed`, no more moves than that: they are what was consented to.
        """
        with self.alone(), self.told():
            done = self.total - self.left()
            self.book.note(self.plan.id, "started", done=done)
            if agreed is not None and self.total - done > agreed:
                raise Stopped(
                    "changed",
                    f"{self.total - done} moves are left now, not the {agreed} "
                    "agreed to. Nothing was sent.",
                )
            self.count = self.api.count(self.plan.playlist)
            since = 0
            while done < self.total:
                before, done = done, self.step(done)
                since = since + 1 if done == before + 1 else CHECK_EVERY
                if done in (1, self.total) or since >= CHECK_EVERY:
                    done, since = self.locate(done), 0
            self.compare()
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
    def locate(self, expected: int, pending: bool = False, back: bool = False) -> int:
        """How many moves the playlist shows as done.

        A list can be an old copy. `expected` or one more is taken at once,
        but with a write `pending` whose outcome is unknown, `expected` is
        what an old copy would show, so it is believed only if it stays. An
        order from before `expected` is no reason to repeat moves that are
        known to have landed. It is believed only with `back`, when enough
        time has passed or another plan has written.
        """
        entries = set(self.plan.entries)
        for wait in WAITS:
            self.sleep(wait)
            seen = order_of(read(self.api, self.plan.playlist, self.sleep))
            at = self.states.index(seen) if seen in self.states else None
            if at == expected + 1 or (at == expected and not pending):
                return self._found(at, expected)
            now = {entry for entry in seen if not entry.startswith("hidden:")}
            if now != entries:
                break
        if at is not None and (at >= expected or back):
            return self._found(at, expected)
        if at is not None:
            raise Stopped(
                "unsettled",
                f"YouTube shows the order after {at} moves, although {expected} "
                "have arrived. That is probably an old copy. Continue in ten minutes.",
            )
        gone, new = len(entries - now), len(now - entries)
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
        # Room for a move that is sent twice, for repeated reads of the whole
        # list and for the closing check.
        need = 2 * (2 * READ + WRITE) + 8 * READ * -(-len(self.plan.order) // 50)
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
            sent = False
            try:
                # Somebody adding or removing an entry shows in the count.
                count = self.api.count(self.plan.playlist)
                if count != self.count:
                    now = self.locate(done, pending=True)
                    self.count = count
                    if now != done:
                        return now
                seen = self.api.entry(move.entry)
                if seen is None or (seen.position, seen.video) != (move.origin, video):
                    now = self.locate(done)
                    if now != done:
                        return now
                    continue
                self.book.note(self.plan.id, "sending", move=done)
                sent = True
                tag = seen.etag if self.tags else ""
                reply = self.api.move(
                    self.plan.playlist, move.entry, video, move.to, tag
                )
            except Uncertain:
                # A write may have landed. Only the playlist knows.
                if sent and (now := self.locate(done, pending=True)) != done:
                    return now
                continue
            except ApiError as error:
                if error.status == 412:
                    now = self.locate(done, pending=True)
                    if now != done:
                        return now
                    # The list was read for a while and is as expected, so the
                    # tag is what the service got wrong, not the order.
                    self.tags = False
                    self.book.note(self.plan.id, "tags refused")
                    continue
                if not slow_down(error):
                    raise
                self.sleep(error.wait)
                continue
            if (reply.id, reply.position) != (move.entry, move.to):
                now = self.locate(done, pending=True)
                if now != done:
                    return now
                continue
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
