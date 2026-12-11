"""Execution artifacts, independent of pueue's mutable task positions.

Directories are allocated once per invocation. Compatibility names point at the
latest invocation; canonical paths never change or get reused by a retry.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .launch_input import write_input

CANONICAL_NAMES = {
    "log": "output.log",
    "result": "output.result",
    "outcome": "output.outcome",
}

MAX_ATTEMPT_METADATA_BYTES = 16_384


def cancellation_path(log: Path, attempt: int) -> Path:
    # A request can precede allocation. A numeric directory would consume the
    # runner's next attempt number, so retain intent beside those directories.
    return root_for(log) / f"{attempt}.cancel-request.json"


def cancellation(
    log: Path, attempt: int, *, requested_by: str | None = None
) -> dict[str, Any] | None:
    path = cancellation_path(log, attempt)
    try:
        with path.open("rb") as handle:
            raw = handle.read(65537)
    except FileNotFoundError:
        return None
    if len(raw) > 65536:
        raise ValueError("cancellation request exceeds its record limit")
    record = json.loads(raw)
    if not isinstance(record, dict) or record.get("attempt") != attempt:
        raise ValueError("cancellation request does not name this attempt")
    if (end := _timestamp(requested_by)) is not None:
        requested = _timestamp(record.get("requested_at"))
        if requested is None or requested > end:
            return None
    return record


def root_for(log: Path) -> Path:
    return log.with_suffix(".attempts")


def paths_for(launch: Mapping[str, Any]) -> dict[str, Path]:
    log = Path(launch["log_path"])
    stem = log.name[:-4] if log.name.endswith(".log") else log.name
    paths = {"log": log, "outcome": log.with_name(stem + ".outcome")}
    if launch.get("result_path"):
        paths["result"] = Path(launch["result_path"])
    return paths


def attempts(launch: Mapping[str, Any]) -> list[dict[str, Any]]:
    paths = paths_for(launch)
    root = root_for(paths["log"])
    directories = sorted(
        (path for path in root.glob("[0-9]*") if path.is_dir() and path.name.isdigit()),
        key=lambda path: int(path.name),
    )
    return [
        {
            "attempt": int(directory.name),
            "artifacts": {key: str(directory / CANONICAL_NAMES[key]) for key in paths},
        }
        for directory in directories
    ]


def attempt_for_start(launch: Mapping[str, Any], started_at: str | None) -> int:
    """The invocation allocated since this queue start, or its next number."""
    records = attempts(launch)
    selected, _ = queue_attempt(records[-1:], started_at, None)
    if selected is not None:
        return selected["attempt"]
    return records[-1]["attempt"] + 1 if records else 1


def attempt_metadata(path: Path, number: int) -> dict[str, Any] | None:
    """Read the allocation record written by the wrapper for this directory."""
    try:
        descriptor = os.open(
            path / "attempt.json", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        )
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            raw = handle.read(MAX_ATTEMPT_METADATA_BYTES + 1)
        record = json.loads(raw) if len(raw) <= MAX_ATTEMPT_METADATA_BYTES else None
    except (OSError, ValueError, RecursionError):
        return None
    if isinstance(record, dict) and record.get("attempt") == number:
        return record
    return None


def queue_attempt(
    records: list[dict[str, Any]], started_at: str | None, ended_at: str | None
) -> tuple[dict[str, Any] | None, int]:
    """Find the attempt inside the observed queue generation's time interval."""
    start, end = _timestamp(started_at), _timestamp(ended_at)
    if start is None:
        return None, records[-1]["attempt"] + 1 if records else 1
    for record in reversed(records):
        log = record["artifacts"].get("log")
        if log is None:
            continue
        metadata = attempt_metadata(Path(log).parent, record["attempt"])
        allocated = _timestamp(metadata.get("started_at")) if metadata else None
        if allocated is None or (end is not None and allocated > end):
            continue
        return (record if allocated >= start else None), record["attempt"] + 1
    return None, 1


def _timestamp(value: str | None) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value) if value is not None else None
    except (TypeError, ValueError):
        return None
    if parsed is not None and parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def begin(launch: Mapping[str, Any], launch_input: str) -> dict[str, Any]:
    """Allocate an invocation and point the compatibility names at it.

    The short allocation lock protects the numbering only. Pueue and the
    wrapper's unit remain the owners of execution.
    """
    paths = paths_for(launch)
    root = root_for(paths["log"])
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (root / ".allocation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = attempts(launch)
        number = max((item["attempt"] for item in existing), default=0) + 1
        # Cancellation can arrive after pueue has started the wrapper but
        # before this allocation. The canceller records the attempt it expects
        # under this same lock. Preserve that intent; discard only a marker
        # left for an earlier invocation.
        marker = paths["log"].with_name(
            paths["log"].name[:-4] + ".cancel"
            if paths["log"].name.endswith(".log")
            else paths["log"].name + ".cancel"
        )
        try:
            requested = json.loads(marker.read_text()).get("attempt")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            requested = None
        if requested != number:
            marker.unlink(missing_ok=True)
        directory = root / str(number)
        directory.mkdir(mode=0o700)
        record = {
            "attempt": number,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "launch_input": launch_input,
        }
        write_input(directory / "attempt.json", record)
        current = dict(launch)
        current["attempt"] = number
        for key, path in paths.items():
            target = directory / CANONICAL_NAMES[key]
            alias = path.with_name(path.name + ".latest")
            alias.unlink(missing_ok=True)
            alias.symlink_to(target.absolute())
            os.replace(alias, path)
            if key != "outcome":
                current[key + "_path"] = str(target)
        return current
