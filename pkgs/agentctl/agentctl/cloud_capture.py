"""Bring the logs of hosted sessions to where another tool reads them.

`agentctl cloud capture` is one run, started by a timer or by hand. It first
delivers what is on this machine: confirmed submissions, the events of turns that
AgentCTL followed, what the operator collected before, copies in Claude's local
history, and the lines of `cloud_export`. Then it asks the providers for sessions
that can have something new, one at a time and within limits.

A run can end anywhere. `cloud_archive` knows a delivered log by its digest, and
an item of a source is not read again while its files stay as they were. Both are
saved as the run goes on, so the next one continues, and a run without news
changes nothing. A dry run takes the same way without a lock, a file or a
question to anybody.

A provider gets a further reader with one more entry in `_readers`.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import signal
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sinnix_lib.lock import LockBusy, flock

from . import (
    claude_copies,
    claude_teleport,
    cloud_archive,
    cloud_client,
    cloud_export,
    cloud_progress,
    cloud_receipts,
    cloud_state,
    cloud_submissions,
    codex_files,
    codex_history,
    codex_streams,
)
from .agents import AgentError
from .cloud_archive import (
    Changed,
    Content,
    Damaged,
    Log,
    Unbound,
    Unread,
    json_files,
)
from .cloud_progress import Look
from .cloud_progress import name as named
from .config import Config
from .exits import EXIT_OK, EXIT_SUBSTRATE
from .operator_view import DETAIL, WRAP, parse_stamp, table

MINUTES = 20.0
HOUR, DAY, WEEK = timedelta(hours=1), timedelta(days=1), timedelta(days=7)
# Less than this is not enough to read a session.
SHORTEST_READ = 20.0
SAVE_SECONDS = 5.0
# What ends without anybody's help, as far as it can be known. The operator is
# told if it lasts. Any other obstacle needs somebody at once.
PASSING = frozenset(
    {
        *("login_expired", "rate_limited", "unavailable", "timeout"),
        *("no_connection", "provider_error", "clients_held_back"),
    }
)
LASTING = timedelta(hours=6)
# The reader finds these out before it asks the provider, so it may try each time.
LOCAL = frozenset(
    {
        *("login_expired", "no_login", "unsupported_login", "managed_settings"),
        *("no_configuration", "other_backend", "other_version"),
        *("reader_not_started", "reader_failed", "clients_held_back"),
        *("client_missing", "terminal_missing", "no_runtime_directory"),
    }
)
# After these the reader reads nothing until a person asks it for a session. It
# must not cost anything, not even once a day.
FINAL = frozenset({"model_was_used"})
# With more time these might not have happened.
SLOW = frozenset({"too_slow", "timeout", "no_copy_written"})

NOT_KEPT = "submission_text_not_kept"
ONLY_IN_HISTORY = "submission_text_only_in_history"

Session = dict[str, Any]
Name = tuple[str, str]  # provider and session ID


class TimeOver(Exception):
    """The time of this run is used up. The next one goes on from here."""


class Undelivered(Exception):
    """The archive cannot be written, so there is no point in reading more."""


@dataclass(frozen=True)
class Reader:
    """One supported way to read a stored session from its provider."""

    provider: str
    most: int  # sessions in one run
    seconds: float  # for one session
    due: Callable[[Session, Look, datetime], datetime | None]
    read: Callable[[Session, float], list[Log]] | None  # None if it is off


def _readers(capture: Capture) -> dict[str, Reader]:
    def thread(session: Session, seconds: float) -> list[Log]:
        return codex_history.read(str(program), session["session_id"], seconds)

    program, teleport = capture.paths.codex_history, capture.paths.teleport
    readers = (
        Reader("codex", 6, 300.0, _thread_due, thread if program else None),
        Reader(
            "claude",
            3,
            claude_teleport.SECONDS,
            _copy_due,
            capture.teleported if teleport else None,
        ),
    )
    return {reader.provider: reader for reader in readers}


def _thread_due(session: Session, look: Look, now: datetime) -> datetime | None:
    """When a thread that was read at some time should be read again.

    Nobody tells AgentCTL of a turn that was started elsewhere. So a thread
    without news is read once more after a day, and then each time after as long
    as it has been quiet by then.
    """
    last = cloud_progress.stirred(session) or parse_stamp(session["created_at"])
    quiet = look.at - last
    if look.running:
        pause = max(quiet, HOUR)
        # A turn that is said to run after days does not deserve so many looks.
        return look.at + (pause if quiet > 2 * DAY else min(pause, 8 * HOUR))
    return now if last > look.at else look.at + max(quiet, DAY)


def _copy_due(session: Session, look: Look, now: datetime) -> datetime | None:
    """When a session that was copied at some time should be copied again.

    A sign of new activity is a message from here, a push or a look that found the
    session at work. Without one, only a session whose last copy ends within a turn
    is copied again, because a compaction can come any time while it works. That is
    an hour later or as long as it was quiet, and not after two quiet days.
    """
    stirred = cloud_progress.stirred(session)
    if stirred and stirred > look.at:
        return look.at + HOUR
    quiet = look.at - max(filter(None, (stirred, look.last)), default=look.at)
    if not look.running or quiet > 2 * DAY:
        return None
    return look.at + max(quiet, HOUR)


# --- one run ---


def _state(path: Path) -> list[int] | None:
    """Changes whenever the content of the file does."""
    try:
        found = path.stat()
    except OSError:
        return None
    return [found.st_ino, found.st_size, found.st_mtime_ns]


def clock() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds")


class Capture:
    def __init__(self, config: Config, *, dry: bool, seconds: float | None) -> None:
        self.config, self.paths, self.dry = config, config.cloud, dry
        self.end = None if seconds is None else time.monotonic() + seconds
        self.now = clock()
        self.progress = cloud_progress.load(config) or cloud_progress.Progress()
        self.items = self._items()
        self.copied = self._copied()
        self.history = claude_copies.History(
            self.paths.claude_projects, self.paths.claude_clones, self.copied["files"]
        )
        self.readers = _readers(self)
        self.seen: set[str] = set()
        self.there: dict[Name, dict[str, dict[str, Any]]] = {}
        self.damaged: set[Name] = set()
        self.new: list[Log] = []
        self.problems: list[dict[str, Any]] = []
        self.notices: list[str] = []
        self.lines = 0
        self.counted = 0
        self.saved = time.monotonic()
        rows, unreadable = cloud_receipts.sessions(config)
        for one in unreadable:
            self.problem("receipts", "receipt_unreadable", one)
        # A session that was launched here and also adopted is one session.
        self.sessions: dict[Name, Session] = {}
        for row in sorted(rows, key=lambda row: row["kind"] != "submission"):
            if row["session_id"]:
                self.sessions.setdefault((row["provider"], row["session_id"]), row)

    def _items(self) -> dict[str, dict[str, Any]]:
        """Which items of the sources were looked at, for this archive only."""
        path = cloud_progress.folder(self.config) / "sources.json"
        try:
            found = json.loads(path.read_bytes())
            if found["archive"] == str(self.paths.snapshots):
                return found["items"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return {}

    def _copied(self) -> dict[str, dict[str, Any]]:
        """What is known of Claude's local history and of the copies from there.

        That is how far each file was examined, by the digest of each delivered
        copy what tells it from others and when a later copy had no more than it,
        and for each session what its copies lack.
        """
        # A shell and a timer can come to it by different links.
        root = os.path.realpath(self.paths.claude_projects)
        try:
            path = cloud_progress.folder(self.config) / "claude.json"
            found = json.loads(path.read_bytes())
            if found["root"] == root:
                return {"seen": {}, **found}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        self.progress.searched_at = None
        return {"root": root, "files": {}, "copies": {}, "seen": {}, "sessions": {}}

    def in_time(self) -> None:
        if self.end is not None and time.monotonic() > self.end:
            raise TimeOver

    # --- what one item of a source gives ---

    def take(
        self,
        key: str,
        session: Name | None,
        files: Iterable[Path],
        read: Callable[[], tuple[Sequence[Log], Sequence[str]]],
        extra: Any = None,
    ) -> bool:
        """Deliver what this item holds, unless it is known. Whether that is done.

        ``extra`` changes when the item does for a reason that its files do not
        show. Without a ``session`` the item itself has to name it.
        """
        self.in_time()
        self.seen.add(key)
        mark = [extra, *map(_state, files)]
        known = self.items.get(key)
        if known and known["mark"] == mark:
            of = known["session"] and self.known(tuple(known["session"]))
            digests = {about["digest"] for about in (of or {}).values()}
            if digests.issuperset(known["digests"]):
                return True
        logs, gaps, final = [], [], True
        try:
            logs, gaps = read()
            for log in logs:
                self.deliver(log)
        except Unread as error:
            gaps = [error.reason]
        except Unbound as error:
            gaps = [error.reason]
            self.set_aside(error)
        except Damaged as error:
            changed = isinstance(error, Changed)
            gaps, final = ["source_changed" if changed else "archive_damaged"], False
        except OSError:
            gaps, final = ["source_unreadable"], False
        if session is None and logs:
            session = logs[0].provider, logs[0].session_id
        self.items[key] = {
            "mark": mark if final else None,
            "session": session and list(session),
            "digests": [f"sha256:{log.digest}" for log in logs] if final else [],
            "gaps": list(gaps),
        }
        self.save_at_times()
        return final

    def known(self, session: Name) -> dict[str, dict[str, Any]]:
        """The descriptions of the logs of this session that are delivered."""
        if session not in self.there:
            self.there[session] = {}
            try:
                self.there[session] = cloud_archive.finished(
                    self.paths.snapshots, *session
                )
            except Damaged as error:
                self.damaged.add(session)
                self.problem("archive", "archive_damaged", str(error))
        return self.there[session]

    def stored(self, session: Name, method: str) -> Iterator[Log]:
        """The delivered logs of this kind, oldest first. A dry run has its own."""
        fresh = {(log.provider, log.session_id, log.name): log for log in self.new}
        for name, about in self.known(session).items():
            if about.get("method") != method:
                continue
            if log := fresh.get((*session, name)):
                yield log
                continue
            path = self.paths.snapshots.joinpath(*session, name)
            digest = about["digest"].removeprefix("sha256:")
            try:
                content = Content(
                    path.stat().st_size, digest, functools.partial(path.open, "rb")
                )
            except OSError as error:
                raise Damaged(f"{path} cannot be read") from error
            at = parse_stamp(about["retrieved_at"])
            yield Log(*session, at, path.suffix, content, about)

    def deliver(self, log: Log) -> None:
        session = log.provider, log.session_id
        there = self.known(session)
        if session in self.damaged:  # nobody can say what is there already
            raise Damaged("a description in the archive cannot be read")
        about = log.description()
        same = about["digest"], about.get("base_digest")
        if same in [(one["digest"], one.get("base_digest")) for one in there.values()]:
            return
        if not self.dry:
            self.write(cloud_archive.deliver, self.paths.snapshots, [log])
        # A source gives its logs in any order, and the newest one has to be last.
        found = [*there.items(), (log.name, about)]
        self.there[session] = dict(
            sorted(found, key=lambda one: one[1]["retrieved_at"])
        )
        self.new.append(log)

    def set_aside(self, error: Unbound) -> None:
        root = self.config.state_dir / "cloud" / "unbound"
        if not self.dry:
            self.write(cloud_archive.set_aside, root, error.log, error.reason)
        self.problem(error.log.about["method"], error.reason, str(root))

    def write(self, how: Callable[..., Any], *what: Any) -> Any:
        try:
            return how(*what)
        except Damaged:
            raise  # this one session only
        except OSError as error:
            raise Undelivered(f"the archive cannot be written: {error}") from error

    def problem(self, source: str, reason: str, detail: str) -> None:
        found = {"source": source, "reason": reason, "detail": detail}
        if found not in self.problems:
            self.problems.append(found)

    def forget(self, prefix: str) -> None:
        """Drop the items of a source that are gone, once it was gone through."""
        for key in [key for key in self.items if key.startswith(prefix)]:
            if key not in self.seen:
                del self.items[key]

    def roots(self) -> None:
        """An importer that finds no directory has to report it as an error."""
        if not self.dry:
            for root in (self.paths.snapshots, self.paths.sessions):
                self.write(cloud_archive.closed, root)

    # --- the sources on this machine ---

    def submissions(self) -> None:
        """Confirmed messages: those that something else collected come first."""
        others = []
        if folder := self.paths.submissions:
            for path, one in cloud_submissions.found(json_files(folder)):
                if one is None:
                    self.problem("submissions", "submission_unreadable", str(path))
                else:
                    others.append(one)
        receipts = {
            one["id"]: one
            for session in self.sessions.values()
            for one in cloud_state.submitted(session)
        }
        confirmed = [
            one for one in receipts.values() if one["submission"] == "submitted"
        ]
        lost = {
            key.partition(":")[2] for key in self.items if key.startswith("without:")
        }
        own, without = cloud_submissions.remaining(
            self.config, confirmed, others, lost=lost, write=not self.dry
        )
        for path in sorted(cloud_submissions.folder(self.config).glob("*.jsonl")):
            if path.stem not in receipts:  # it outlives its receipt
                if one := cloud_submissions.own(self.config, path.stem):
                    own.append(one)
        for log in [one.log() for one in (*others, *own)]:
            self.take(
                f"submission:{log.digest}",
                (log.provider, log.session_id),
                (),
                lambda log=log: ([log], []),
            )
        self.forget("submission:")
        for record in without:
            self.take(
                f"without:{record['id']}",
                (record["provider"], record["session_id"]),
                (),
                lambda: ([], [NOT_KEPT]),
            )
        self.forget("without:")

    def seek_in_histories(self) -> None:
        """Say so where a text that nobody kept stands in the thread's history."""
        for name, session in self.sessions.items():
            for record in cloud_state.submitted(session):
                item = self.items.get(f"without:{record['id']}")
                if item is None or item["gaps"] != [NOT_KEPT]:
                    continue
                *_, newest = None, *self.stored(name, codex_history.METHOD)
                if newest is None or item.get("history") == newest.digest:
                    continue
                messages = codex_history.user_messages(newest.content.bytes())
                item["history"] = newest.digest
                if cloud_submissions.among(record, messages):
                    item["gaps"] = [ONLY_IN_HISTORY]

    def turns(self) -> None:
        """The events of the turns that a launcher followed."""
        for name, session in self.sessions.items():
            if session["provider"] != "codex":
                continue
            sent = [
                one
                for one in cloud_state.submitted(session)
                if one["submission"] != "rejected"
            ]
            for record in sent:
                same = [one for one in sent if one["job_id"] == record["job_id"]]
                self.turn(name, record, same)
        self.forget("turn:")

    def turn(self, session: Name, record: Session, same: list[Session]) -> None:
        key, path = (
            f"turn:{record['id']}",
            codex_streams.path(self.config, record["id"]),
        )
        self.seen.add(key)
        ended = record["launcher"] != "running"
        if not ended:
            # A short turn gives its whole log soon. A long one can break off.
            last = [
                about["retrieved_at"]
                for about in self.known(session).values()
                if about.get("turn_id") == record["id"]
                and about.get("method") == codex_streams.METHOD
            ]
            if self.now - parse_stamp(max(last, default=record["created_at"])) < HOUR:
                return

        def read() -> tuple[list[Log], list[str]]:
            log = codex_streams.kept(self.config, record, self.now)
            if log is None and ended:
                log = codex_streams.from_output(self.config, record, same)
            return [log] if log else [], []

        mark = record["client"]["ended_at"] if ended else _stamp(self.now)
        if not self.take(key, session, (), read, [record["launcher"], mark]):
            return
        if ended:
            try:
                self.count(session, record)
            except (AgentError, OSError, ValueError) as error:
                self.problem("receipts", "counters_not_added", str(error))
        if ended and not self.dry and path.exists():
            self.save()  # first, or nobody would know of it any more
            path.unlink()

    def count(self, session: Name, record: Session) -> None:
        """Give a receipt without token counters what the events of its turn say.

        It has none if it is older than that field.
        """
        item, usage, gap = self.items[f"turn:{record['id']}"], None, None
        if record.get("usage") or record.get("usage_gap") or item.get("counted"):
            return
        for method in (codex_streams.METHOD, codex_streams.FROM_OUTPUT):
            for log in self.stored(session, method):
                if f"sha256:{log.digest}" in item["digests"]:
                    turn = codex_streams.read(log.content.bytes().splitlines())
                    version = record.get("client_version")
                    usage, gap = cloud_client.usage(turn.reports, version)
        if usage or gap:
            found = {"usage": usage, "usage_gap": gap}
            if not self.dry and not cloud_receipts.update(
                self.config, record["id"], lambda one: one.update(found)
            ):
                return  # its launcher is writing it
            self.counted += usage is not None
        item["counted"] = True

    def exports(self) -> None:
        if folder := self.paths.codex_exports:
            for path in codex_files.exports(folder):
                self.take(
                    f"export:{path}",
                    ("codex", path.parent.name),
                    (path, codex_files.description(path)),
                    lambda path=path: ([codex_files.export(path)], []),
                )
        self.forget("export:")

    def histories(self) -> None:
        """Only the file that the manifest names stands for a thread."""
        if manifest := self.paths.codex_manifest:
            try:
                rows = codex_files.manifest(manifest)
            except ValueError as error:
                self.problem("codex_manifest", "manifest_unreadable", str(error))
                return
            folder = self.paths.codex_tools
            tools = json_files(folder) if folder else []
            states = cloud_receipts.digest([[str(one), _state(one)] for one in tools])
            read = functools.cache(lambda: codex_files.tool_files(tools))
            times = Counter(row.session_id for row in rows)
            for row in rows:
                self.take(
                    f"history:{row.session_id}",
                    ("codex", row.session_id),
                    row.files,
                    functools.partial(_named, row, times[row.session_id], read),
                    [cloud_receipts.digest(str(row)), states],
                )
        self.forget("history:")

    def copies(self) -> None:
        """Copies of hosted sessions in Claude's own local history."""
        for name, state in self.history.files():
            self.in_time()
            self.copy(name, state)
            self.save_at_times()
        self.progress.searched_at = _stamp(self.now)
        self.forget("copy:")

    def copy(
        self, name: str, state: os.stat_result, asked: str | None = None
    ) -> Sequence[str]:
        """Deliver this file of the history if it is a copy, and give its gaps.

        ``asked`` is the session that somebody wanted a copy of.
        """

        def read() -> tuple[list[Log], list[str]]:
            try:
                log, copy = claude_copies.log(
                    self.history.root / name, lambda of: self.sent(("claude", of))
                )
            except Unread:
                return [], []  # an ordinary conversation, though it knows the word
            if asked not in (None, log.session_id):
                raise Unbound("names_another_session", log)
            for other in self.stored(("claude", log.session_id), claude_copies.METHOD):
                if self.hosted(other) == copy.history:
                    # Delivered before, but now known to be all for longer.
                    seen, made = self.copied["seen"], _stamp(log.retrieved_at)
                    seen[other.digest] = max(seen.get(other.digest, ""), made)
                    return [other], []
            return [log], []

        # Only hosted records count. A copy can go on as a local conversation.
        if not (end := self.history.hosted(name, state)):
            return ()
        key = f"copy:{name}"
        self.take(key, None, (), read, [state.st_ino, end])
        return self.items[key]["gaps"]

    def teleported(self, session: Session, seconds: float) -> list[Log]:
        """Have Claude's client make a copy, and deliver it like any other."""
        for path in claude_teleport.read(self.config, session, seconds):
            name = f"{path.parent.name}/{path.name}"
            for gap in self.copy(name, path.stat(), session["session_id"]):
                raise Unread(gap)
        return []

    def sent(self, session: Name) -> list[cloud_submissions.Submission]:
        """The delivered confirmed messages to this session."""
        logs = self.stored(session, cloud_submissions.METHOD)
        return [cloud_submissions.read(log.content.bytes()) for log in logs]

    def hosted(self, log: Log) -> str:
        """The digest of the hosted records in this delivered copy."""
        known = self.copied["copies"]
        if log.digest not in known:
            known[log.digest] = claude_copies.of(log).history
        return known[log.digest]

    def compared(self, session: Name) -> dict[str, Any]:
        """How far the copies of this session reach, and what is in none of them."""
        logs = list(self.stored(session, claude_copies.METHOD))
        sent = list(self.stored(session, cloud_submissions.METHOD))
        again = [self.copied["seen"].get(one.digest, "") for one in logs]
        mark = cloud_receipts.digest(*(one.digest for one in (*logs, *sent)), again)
        known = self.copied["sessions"].get(named(*session))
        if known is None or known["mark"] != mark:
            copies = [claude_copies.of(one) for one in logs]
            last = max(filter(None, (one.last for one in copies)), default=None)
            # The names of two logs of one second do not say which one is newer.
            pairs = zip(copies, logs, strict=True)
            times = [copy.made or log.retrieved_at for copy, log in pairs]
            newest = copies[times.index(max(times))]
            known = {
                "mark": mark,
                "made": newest.made and _stamp(newest.made),
                "last": last and _stamp(last),
                "ended": newest.ended,
                "seen": (seen := max(again)) or None,
                "absent": claude_copies.absent(
                    self.sent(session), copies, parse_stamp(seen or None)
                ),
            }
            self.copied["sessions"][named(*session)] = known
        return {name: one for name, one in known.items() if name != "mark"}

    def sources(self) -> None:
        """Everything on this machine. A source that fails does not stop another."""
        for source in (
            *(self.submissions, self.turns, self.exports, self.histories),
            self.copies,
        ):
            try:
                source()
            except (OSError, ValueError) as error:
                self.problem(source.__name__, "source_unreadable", str(error))

    # --- what the providers have ---

    def due(self, reader: Reader, name: Name) -> datetime | None:
        """From when on this session may be read, or None if nothing can be new."""
        session, read = self.sessions[name], self.record(name).get("read") or {}
        if cloud_progress.followed(session):  # that client hears more
            return None
        if name[0] == "claude" and not self.progress.searched_at:
            return None  # a copy may be here already
        if read.get("reason"):
            tried, last = parse_stamp(read["at"]), cloud_progress.stirred(session)
            if last and last > tried:
                return tried + HOUR
            return parse_stamp(read["again_at"])
        look = cloud_progress.looked(name[0], self.record(name))
        return reader.due(session, look, self.now) if look else self.now

    def waiting(self, reader: Reader) -> list[Name]:
        """The sessions to read now: first those of the newest activity.

        One that made the whole reader stop comes last, so that it cannot keep
        it from the others for ever.
        """
        found = []
        for name, session in self.sessions.items():
            if name[0] != reader.provider:
                continue
            due = self.due(reader, name)
            if due and due <= self.now:
                last = cloud_progress.stirred(session)
                last = last or parse_stamp(session["created_at"])
                passed = self.record(name).get("passed_at") or ""
                found.append((passed, -last.timestamp(), name))
        return [name for _, _, name in sorted(found)]

    def wanted(self, reader: Reader, asked: Sequence[Name]) -> list[Name]:
        """What this reader should read in this run, if it is not to rest.

        A person who ``asked`` for a session wants an answer whatever was before.
        """
        state = self.progress.readers.setdefault(reader.provider, {})
        state["off"] = reader.read is None
        if asked and reader.read:
            return [name for name in asked if name[0] == reader.provider]
        return [] if self.rests(reader) else self.waiting(reader)

    def rests(self, reader: Reader) -> bool:
        """Whether this reader reads nothing by itself now."""
        state = self.progress.readers.get(reader.provider, {})
        until = parse_stamp(state.get("again_at"))
        held = state.get("reason") in FINAL or bool(until and until > self.now)
        return held or reader.read is None

    def ask(self, reader: Reader, names: Iterable[Name]) -> None:
        """Read these sessions from their provider, one after the other."""
        state = self.progress.readers[reader.provider]
        for name in names:
            seconds = reader.seconds
            if self.end is not None:
                if (left := self.end - time.monotonic()) < SHORTEST_READ:
                    raise TimeOver
                seconds = min(seconds, left)
            went_on = self.ask_one(reader, name, seconds, state)
            self.save()
            if not went_on:
                break

    def ask_one(
        self, reader: Reader, name: Name, seconds: float, state: dict[str, Any]
    ) -> bool:
        """Read one session. Whether another one can be read after it."""
        known, began = self.record(name), clock()
        try:
            logs = reader.read(self.sessions[name], seconds)
            for log in logs:
                self.deliver(log)
        except Unread as error:
            if error.reason in SLOW and seconds < reader.seconds:
                raise TimeOver from None  # the time was short, not the reader slow
            passed, read_at = known.get("passed_at"), state.get("read_at")
            alone = passed and read_at and read_at > passed
            if error.stops and (not alone or error.reason in LOCAL | FINAL):
                if error.reason not in LOCAL:
                    known["passed_at"] = _stamp(began)
                self.rest(reader, state, error.reason, began)
                return False
            # A provider that answers for others has something against this one.
            _missed(known, error.reason, began)
            return not error.stops
        except Unbound as error:
            self.set_aside(error)
            _missed(known, error.reason, began)
            return True
        except Damaged:
            _missed(known, "archive_damaged", began)
            return True
        running = any(log.about.get("running") for log in logs)
        known["read"] = {"at": _stamp(began), "reason": None, "running": running}
        known.pop("passed_at", None)
        state |= {"read_at": _stamp(began), "failures": 0}
        for field in ("reason", "failing_since", "again_at", "told"):
            state.pop(field, None)
        return True

    def rest(
        self, reader: Reader, state: dict[str, Any], reason: str, at: datetime
    ) -> None:
        """The reader has to rest. This is said once, and again if it lasts."""
        if state.get("reason") != reason:
            state.pop("told", None)
        state["failures"] = state.get("failures", 0) + 1
        state["reason"] = reason
        since = state.setdefault("failing_since", _stamp(at))
        state["again_at"] = None
        if reason not in LOCAL:
            pause = HOUR / 2 * 2 ** min(state["failures"] - 1, 10)
            state["again_at"] = _stamp(at + min(pause, DAY))
        if reason not in PASSING or at - parse_stamp(since) >= LASTING:
            if not state.get("told"):
                state["told"] = True
                self.notices.append(f"{reader.provider}: {reason}")

    # --- the end of a run ---

    def receipt_lines(self) -> None:
        """What AgentCTL itself knows of each session, as `hosted-session/1`."""
        if self.dry:
            return
        try:
            lines, missing = cloud_export.lines(self.config)
        except AgentError as error:
            self.problem("receipts", "no_lines", str(error))
            return
        self.lines = self.write(cloud_archive.deliver_lines, self.paths.sessions, lines)
        for one in missing:
            self.problem("receipts", "line_missing", one)

    def record(self, session: Name) -> dict[str, Any]:
        return self.progress.sessions.setdefault(named(*session), {})

    def sum_up(self) -> None:
        """Say for each session what the archive and the sources show now."""
        try:
            self.seek_in_histories()
        except (OSError, ValueError) as error:
            self.problem("archive", "archive_damaged", str(error))
        gaps: dict[Name, set[str]] = defaultdict(set)
        for item in self.items.values():
            if item["gaps"] and item["session"]:
                gaps[tuple(item["session"])].update(item["gaps"])
        logs = {name for name, found in self.there.items() if found}
        names = {*self.sessions, *gaps, *logs}
        for gone in self.progress.sessions.keys() - {named(*name) for name in names}:
            del self.progress.sessions[gone]
        for name in names:
            known = self.record(name)
            known["logs"] = cloud_progress.kept(self.known(name).values())
            if copies := known["logs"].get("copy"):
                try:
                    copies |= self.compared(name)
                except (OSError, ValueError) as error:
                    self.problem("archive", "archive_damaged", str(error))
            if "history" in known["logs"]:  # it has what the output could add
                gaps[name] -= {"no_output_kept", "output_unclear"}
            known["gaps"] = sorted(gaps[name])
            due = None
            if name in self.sessions and (reader := self.readers[name[0]]).read:
                due = self.due(reader, name)
            known["again_at"] = due and _stamp(max(due, self.now))

    def save_at_times(self) -> None:
        if time.monotonic() - self.saved > SAVE_SECONDS:
            self.save()

    def save(self) -> None:
        if self.dry:
            return
        self.sum_up()
        self.progress.as_of = _stamp(self.now)
        cloud_progress.save(self.config, self.progress)
        # Second, so that nothing counts as looked at before its result is kept.
        document = {"archive": str(self.paths.snapshots), "items": self.items}
        cloud_progress.write(self.config, "sources.json", document)
        cloud_progress.write(self.config, "claude.json", self.copied)
        self.saved = time.monotonic()


def _missed(known: dict[str, Any], reason: str, at: datetime) -> None:
    """This session gave no log now. The distance to the next try doubles."""
    before = known.get("read") or {}
    failures = before["failures"] + 1 if before.get("reason") else 1
    known["read"] = {
        "at": _stamp(at),
        "reason": reason,
        "failures": failures,
        "again_at": _stamp(at + min(HOUR * 2 ** min(failures - 1, 10), WEEK)),
    }
    known.pop("passed_at", None)


def _named(
    row: codex_files.Named, times: int, tools: Callable[[], Mapping[str, list[Path]]]
) -> tuple[list[Log], list[str]]:
    if times > 1:
        raise Unread("history_named_twice")
    return codex_files.histories(row, tools())


def _hold(config: Config, dry: bool) -> Any:
    """One run at a time. A dry run writes nothing, so it needs no turn."""
    if dry:
        return contextlib.nullcontext()
    return flock(cloud_receipts.directory(config) / "capture.lock", blocking=False)


@contextlib.contextmanager
def _stoppable() -> Iterator[None]:
    """A stop of the unit ends the run like an error: the client goes with it."""

    def stop(number: int, _: object) -> None:
        raise SystemExit(128 + number)

    before = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, before)


def run(
    config: Config,
    *,
    dry: bool = False,
    asked: Sequence[str] = (),
    limit: int | None = None,
    seconds: float | None = MINUTES * 60,
    unlimited: bool = False,
) -> dict[str, Any]:
    """One run, and what it did or, if ``dry``, what it would do.

    ``asked`` names sessions to read now, whatever their next time is. ``limit``
    replaces the number of sessions that a reader takes in one run.
    """
    with _hold(config, dry), _stoppable():
        chosen = [
            (row["provider"], row["session_id"])
            for row in (cloud_receipts.find(config, one) for one in asked)
        ]
        capture = Capture(config, dry=dry, seconds=None if unlimited else seconds)
        failure, late, reads = None, False, []

        def providers() -> None:
            capture.sum_up()
            for reader in capture.readers.values():
                most = reader.most if limit is None else limit
                names = capture.wanted(reader, chosen)
                names = names if asked or unlimited else names[:most]
                reads.extend(names)
                if not dry:
                    capture.ask(reader, names)

        try:
            for step in (
                capture.roots,
                capture.sources,
                capture.receipt_lines,
                providers,
            ):
                try:
                    step()
                except TimeOver:
                    late = True
        except Undelivered as error:
            failure = str(error)
        finally:
            try:
                capture.save()
            except OSError as error:
                failure = failure or f"the progress cannot be saved: {error}"
        return _report(capture, reads, late, failure)


def _report(
    capture: Capture, reads: Sequence[Name], late: bool, failure: str | None
) -> dict[str, Any]:
    capture.sum_up()
    news: dict[Name, Counter[str]] = defaultdict(Counter)
    for log in capture.new:
        news[log.provider, log.session_id][log.about["method"]] += 1
    left = [
        name
        for reader in capture.readers.values()
        if not capture.rests(reader)
        for name in capture.waiting(reader)
    ]

    def row(name: Name) -> dict[str, Any]:
        session, known = capture.sessions.get(name), capture.record(name)
        about = capture.known(name).values()
        return {
            "provider": name[0],
            "session_id": name[1],
            "receipt": session and session["id"],
            "repository": session and session["repository"],
            "logs": dict(Counter(str(one.get("method")) for one in about)),
            "new": dict(news[name]),
            "gaps": known["gaps"],
            "log": session and cloud_progress.standing(session, capture.progress),
            "read": "now" if name in reads else known["again_at"],
        }

    rows = [row(name) for name in capture.sessions]
    named_here = [tuple(one.split("/", 1)) for one in capture.progress.sessions]
    others = [row(name) for name in named_here if name not in capture.sessions]
    return {
        "dry_run": capture.dry,
        "as_of": _stamp(capture.now),
        "archive": str(capture.paths.snapshots),
        "failure": failure,
        "out_of_time": late,
        "waiting": 0 if capture.dry else len(left),
        "lines": capture.lines,
        "counted": capture.counted,
        "new": dict(sum(news.values(), Counter())),
        "totals": cloud_progress.totals((one["log"] for one in rows), capture.progress),
        "sessions": rows,
        "without_receipt": others,
        "unbound": [
            {"source": key, "reasons": item["gaps"]}
            for key, item in capture.items.items()
            if item["session"] is None and item["gaps"]
        ],
        "problems": capture.problems,
        "notices": capture.notices,
    }


# --- the command ---


def register(verb: Callable[[str, str], Any], selector: str) -> None:
    one = verb("capture", "deliver the logs of hosted sessions to a private directory")
    one.add_argument(
        "sessions",
        nargs="*",
        metavar="receipt",
        help=f"{selector}; read these from their provider now",
    )
    one.add_argument(
        "--dry-run",
        action="store_true",
        help="only say what is there and what would be read; writes nothing and "
        "asks no provider",
    )
    one.add_argument(
        "--all",
        action="store_true",
        help="without a limit of time or number, for the first time and the backfill",
    )
    one.add_argument(
        "--limit", type=int, metavar="N", help="most sessions to read per provider"
    )
    one.add_argument(
        "--minutes", type=float, default=MINUTES, help="time for one run (%(default)s)"
    )
    one.add_argument(
        "--if-idle", action="store_true", help="do nothing if another run goes on"
    )


def command(args: Any, config: Config, out: Any) -> int:
    try:
        done = run(
            config,
            dry=args.dry_run,
            asked=args.sessions,
            limit=args.limit,
            seconds=args.minutes * 60,
            unlimited=args.all,
        )
    except LockBusy:
        if args.if_idle:
            out.read({"skipped": "another capture is running"})
            return EXIT_OK
        raise AgentError("another capture is running; nothing was done here") from None
    except OSError as error:
        raise AgentError(f"the capture did not start: {error}") from error
    out.read(done, _text(done, out))
    return EXIT_SUBSTRATE if done["failure"] or done["notices"] else EXIT_OK


def _text(done: dict[str, Any], out: Any) -> str:
    words = "would be new" if done["dry_run"] else "new"
    parts = []
    if done["dry_run"]:
        parts.append(_inventory(done, out))
    news = ", ".join(f"{method} {count}" for method, count in done["new"].items())
    parts.append(f"{words}: {news or 'nothing'}")
    if done["counted"]:
        verb = "would get" if done["dry_run"] else "got"
        text = "the token counters that the events of their turn hold"
        parts.append(f"{done['counted']} receipts {verb} {text}")
    text = cloud_progress.totals_text(done["totals"], parse_stamp(done["as_of"]))
    parts.append(f"{len(done['sessions'])} sessions with receipts, {text}")
    if done["without_receipt"]:
        parts.append(f"{len(done['without_receipt'])} more sessions have no receipt")
    if done["unbound"]:
        text = "copies name no single session and are set aside"
        parts.append(f"{len(done['unbound'])} {text}")
    for one in done["problems"]:
        reason = one["reason"].replace("_", " ")
        parts.append(f"! {one['source']}: {reason} {one['detail']}".rstrip())
    if done["out_of_time"] or done["waiting"]:
        parts.append("Not everything was looked at. The next run goes on from here.")
    if done["failure"]:
        parts.append(f"! {done['failure']}")
    return "\n".join(parts)


def _inventory(done: dict[str, Any], out: Any) -> str:
    """Every session with its sources, what would be read and what is missing."""
    rows = []
    for one in (*done["sessions"], *done["without_receipt"]):
        log = one["log"] or {"state": "no receipt", "reasons": []}
        read = one["read"]
        rows.append(
            (
                one["provider"],
                one["session_id"],
                one["repository"] or "-",
                " ".join(f"{name}:{count}" for name, count in one["logs"].items())
                or "-",
                " ".join([log["state"], *log["reasons"], *one["gaps"]]),
                "now" if read == "now" else out.clock(read) if read else "-",
            )
        )
    headings = ("provider", "session", "repository", "logs", "after that", "read")
    return table(headings, rows, fit={1: DETAIL, 3: WRAP, 4: WRAP})
