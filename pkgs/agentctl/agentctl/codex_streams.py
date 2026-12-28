"""The events that Codex prints while it follows a hosted turn.

`codex exec --cloud --json` writes one JSON object per line: messages, commands,
file changes, tool calls and how the turn ended. The message that started the
turn is not among them (`cloud_submissions` has it). The launcher keeps every
byte in ``<state_dir>/cloud/streams/<receipt>.jsonl`` while the client runs, so a
lost connection or launcher leaves what was heard until then. The file goes once
it is delivered.

A turn from before these files can have left the same events in the kept output
of its job, between lines of other kinds.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sinnix_lib.files import open_regular

from . import artifacts, retention
from .cloud_archive import BLOCK, Content, Log, Unbound, Unread, private
from .cloud_client import CodexOutput
from .config import Config
from .operator_view import parse_stamp

EVENTS = frozenset(
    {
        *("thread.started", "turn.started", "turn.completed", "turn.failed"),
        *("item.started", "item.updated", "item.completed", "error"),
    }
)
METHOD, FROM_OUTPUT = "codex exec --cloud --json", "agentctl-job-output"
# The client says this of itself when it was too slow for its own events.
DROPPED = "event stream lagged; dropped"

Record = Mapping[str, Any]


def path(config: Config, receipt: str) -> Path:
    return config.state_dir / "cloud" / "streams" / f"{receipt}.jsonl"


class Stream:
    """What one client prints, as it arrives.

    A full disk may cost the log, never the client or its receipt.
    """

    def __init__(self, target: Path) -> None:
        self.failure: OSError | None = None
        private(target.parent)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC
        self._descriptor = os.open(target, flags, 0o600)

    def write(self, chunk: bytes) -> None:
        # After a lost piece the rest would hide that there is a hole.
        while chunk and self.failure is None:
            try:
                chunk = chunk[os.write(self._descriptor, chunk) :]
            except OSError as error:
                self.failure = error

    def close(self) -> None:
        try:
            os.fsync(self._descriptor)
        except OSError as error:
            self.failure = self.failure or error
        os.close(self._descriptor)


# --- what the events say ---


@dataclass(frozen=True)
class Turn:
    session_id: str | None
    state: str  # as in a receipt
    reports: tuple[dict[str, int] | str, ...]
    begins: bool  # the first event is the client's first one
    dropped: bool


def read(events: Iterable[bytes]) -> Turn:
    output, first, dropped = CodexOutput(), None, False
    for raw in events:
        output.event(raw)
        event = _object(raw) or {}
        first = first or event.get("type")
        item = event.get("item")
        said = item if isinstance(item, dict) else event
        if said.get("type") == "error" and DROPPED in str(said.get("message")):
            dropped = True
    return Turn(
        output.session_id,
        output.turn,
        tuple(output.reports),
        first == "thread.started",
        dropped,
    )


def _object(raw: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def whole_lines(target: Path) -> int:
    """The size of the file up to its last line end. More may be on its way."""
    with open_regular(target) as stream:
        end = os.fstat(stream.fileno()).st_size
        while end:
            start = max(0, end - BLOCK)
            stream.seek(start)
            found = stream.read(end - start).rfind(b"\n")
            if found >= 0:
                return start + found + 1
            end = start
    return 0


def lines(target: Path, size: int) -> Iterator[bytes]:
    """The complete lines within the first bytes of a file."""
    with open_regular(target) as stream:
        for line in stream:
            size -= len(line)
            if size < 0 or not line.endswith(b"\n"):
                return
            yield line


def _log(
    record: Record,
    turn: Turn,
    content: Content,
    at: datetime,
    method: str,
    said: Sequence[str],
    *,
    torn: bool = False,
) -> Log:
    """These events with their description, if they are of the record's session."""
    running, version = record["launcher"] == "running", record.get("client_version")
    ended = turn.state in ("completed", "failed")
    evidence = [*said, "The message that started the turn is not among them"]
    if turn.dropped:
        evidence.append("The client said that it dropped events")
    if running:
        evidence.append("The client still follows the turn")
    elif not ended:
        evidence.append("The client stopped before the end of the turn")
    states = turn.state, record["turn"]["state"]
    log = Log(
        "codex",
        record["session_id"],
        at,
        ".jsonl",
        content,
        {
            "client": version and {"name": "codex-cli", "version": version},
            "method": method,
            "completeness": {
                "start": "complete" if turn.begins else "missing",
                # Nothing numbers the events, so a hole would not show.
                "middle": "missing" if turn.dropped or torn else "unknown",
                "end": "complete" if ended else "missing",
            },
            "evidence": ". ".join(evidence) + ".",
            "running": True if running else None,
            "disconnected": True if "disconnected" in states and not ended else None,
            "turn_id": record["id"],
        },
    )
    if turn.session_id is None:
        raise Unbound("names_no_session", log)
    if turn.session_id != record["session_id"]:
        raise Unbound("names_another_session", log)
    return log


def kept(config: Config, record: Record, now: datetime) -> Log | None:
    """What the launcher of this record has kept so far, if it says anything."""
    target = path(config, record["id"])
    try:
        size = whole_lines(target)
        cut = target.stat().st_size > size
        ended = datetime.fromtimestamp(target.stat().st_mtime, UTC)
    except FileNotFoundError:
        return None
    if not size:
        return None
    turn = read(lines(target, size))
    running = record["launcher"] == "running"
    if running and turn.session_id is None:
        return None  # it has not said yet which one it is
    said = ["The events of one turn, as Codex printed them"]
    if cut and not running:
        said.append("The last line was cut and is left out")
    return _log(
        record,
        turn,
        Content.of_file(target, size),
        now if running else parse_stamp(record["client"]["ended_at"]) or ended,
        METHOD,
        said,
    )


# --- turns from before these files ---


def in_output(output: Iterable[bytes]) -> list[tuple[bytes, bool]]:
    """The events of each client run within other output, and whether one is torn.

    A launcher prints them to its job's log between its own notes. The client
    writes its errors there at the same time, which can tear a long line.
    """
    runs: list[list[bytes]] = []
    torn: set[int] = set()
    for raw in output:
        if b'{"type"' not in raw:
            continue
        kind = (event := _object(raw)) and event.get("type")
        if kind == "thread.started":
            runs.append([])
        if runs and kind in EVENTS:
            runs[-1].append(raw.strip() + b"\n")
        elif runs and event is None:
            torn.add(len(runs) - 1)
    return [(b"".join(run), index in torn) for index, run in enumerate(runs)]


def _outputs(config: Config, job: str) -> Iterator[Iterable[bytes]]:
    """What each attempt of the job printed, also after its retention."""
    if attempts := artifacts.attempts({"log_path": f"{config.jobs_dir}/{job}.log"}):
        for attempt in attempts:
            target = Path(attempt["artifacts"]["log"])
            if target.is_file():
                yield lines(target, whole_lines(target))
    elif entry := retention.archived(config, job):
        for attempt in entry.get("attempts", ()):
            name = f"jobs/{job}.attempts/{int(attempt['attempt'])}/output.log"
            if raw := retention.read_member(config, entry, name):
                yield raw.splitlines(keepends=True)


def from_output(config: Config, record: Record, siblings: Sequence[Record]) -> Log:
    """The events of this record's turn in the kept output of its job.

    ``siblings`` are all records of the same job and session, oldest first. The
    job must have printed exactly as many turns of that session.
    """
    job = record["job_id"]
    if not job or not retention.JOB_ID.fullmatch(job):
        raise Unread("no_output_kept")
    outputs = [found for one in _outputs(config, job) for found in in_output(one)]
    runs = [
        (turn, raw, torn)
        for raw, torn in outputs
        if (turn := read(raw.splitlines())).session_id == record["session_id"]
    ]
    if not runs:
        raise Unread("no_output_kept")
    if len(runs) != len(siblings):
        raise Unread("output_unclear")
    turn, raw, torn = runs[[one["id"] for one in siblings].index(record["id"])]
    said = [
        "The events of one turn, from the kept output of the job that followed it",
        "Other lines of that output are left out, and secret values are masked",
    ]
    if torn:
        said.append("A line between them was torn and is left out")
    ended = record["client"]["ended_at"] or record["submitted_at"]
    return _log(
        record,
        turn,
        Content.of_bytes(raw),
        parse_stamp(ended or record["created_at"]),
        FROM_OUTPUT,
        said,
        torn=torn,
    )
