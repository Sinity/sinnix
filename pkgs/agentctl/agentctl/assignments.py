"""A job's declared assignments and the results its workers record for them.

A job may declare the assignment ids it is meant to finish. Each worker
records its assignment the moment it finishes (``agentctl assignment done``)
or gives up (``agentctl assignment failed``), into one directory per job that
lives beside the attempts, outside the job's scratch, so results survive the
command, its attempt and a retry. After the command's unit has ended, the
runner reconciles every expected id as done, failed or missing; a retry
reads what is still pending.

Record files are named by a digest of the id, so any id is a valid name.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Sequence

from sinnix_lib.atomic import atomic_publish

ENVIRONMENT_VARIABLE = "AGENTCTL_ASSIGNMENTS"
EXPECTED = "expected.json"


class AssignmentError(Exception):
    """A request the assignment record cannot honour."""


def validate(value: object) -> list[str]:
    """The declared ids: a non-empty list of distinct non-empty strings."""
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and item for item in value)
    ):
        raise AssignmentError(
            "assignments must be a non-empty list of non-empty strings"
        )
    if len(set(value)) != len(value):
        raise AssignmentError("assignment ids must be distinct")
    return list(value)


def read_declaration(path: Path) -> list[str]:
    """Assignment ids from a file: a JSON array of strings."""
    try:
        value = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise AssignmentError(
            f"cannot read assignments from {path}: {error}"
        ) from error
    return validate(value)


def directory_in(attempts_root: Path) -> Path:
    """The job's assignment directory beside its attempt directories, shared
    by all of them."""
    return attempts_root / "assignments"


def _stem(assignment: str) -> str:
    return hashlib.sha256(assignment.encode()).hexdigest()[:32]


def prepare(directory: Path, expected: Sequence[str]) -> None:
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    atomic_publish(
        directory / EXPECTED,
        json.dumps(list(expected)).encode(),
        fsync=True,
        mode=0o600,
    )


def expected(directory: Path) -> list[str]:
    try:
        return validate(json.loads((directory / EXPECTED).read_text()))
    except (OSError, ValueError, AssignmentError) as error:
        raise AssignmentError(
            f"{directory} holds no assignment declaration: {error}"
        ) from error


def _read(path: Path) -> dict[str, Any] | None:
    try:
        record = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return record if isinstance(record, dict) else None


def _known(directory: Path, assignment: str) -> None:
    if assignment not in expected(directory):
        raise AssignmentError(f"{assignment!r} is not an assignment of this job")


def record_done(directory: Path, assignment: str, result: str | None) -> None:
    """Record a finished assignment; a finished one is never overwritten."""
    _known(directory, assignment)
    stem = _stem(assignment)
    record = {
        "assignment": assignment,
        "recorded_at": datetime.now(UTC).isoformat(),
        "result": result,
    }
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=f".{stem}.")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(json.dumps(record).encode())
            handle.flush()
            os.fsync(handle.fileno())
        # A hard link creates the name only if it does not exist yet, so two
        # workers finishing one assignment cannot replace each other's result.
        os.link(temporary, directory / f"{stem}.done.json")
    except FileExistsError:
        raise AssignmentError(f"{assignment!r} is already done") from None
    finally:
        Path(temporary).unlink(missing_ok=True)
    (directory / f"{stem}.failed.json").unlink(missing_ok=True)
    directory_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def record_failed(directory: Path, assignment: str, reason: str) -> None:
    """Record why an assignment did not finish; a later attempt may still do it."""
    _known(directory, assignment)
    stem = _stem(assignment)
    if (directory / f"{stem}.done.json").exists():
        raise AssignmentError(f"{assignment!r} is already done")
    record = {
        "assignment": assignment,
        "recorded_at": datetime.now(UTC).isoformat(),
        "reason": reason,
    }
    atomic_publish(
        directory / f"{stem}.failed.json",
        json.dumps(record).encode(),
        fsync=True,
        mode=0o600,
    )


def reconcile(directory: Path) -> dict[str, Any]:
    """Every expected assignment as done, failed with its reason, or missing."""
    done: list[str] = []
    failed: dict[str, str] = {}
    missing: list[str] = []
    ids = expected(directory)
    for assignment in ids:
        stem = _stem(assignment)
        finished = _read(directory / f"{stem}.done.json")
        if finished is not None and finished.get("assignment") == assignment:
            done.append(assignment)
            continue
        failure = _read(directory / f"{stem}.failed.json")
        if failure is not None and failure.get("assignment") == assignment:
            failed[assignment] = str(failure.get("reason", ""))
        else:
            missing.append(assignment)
    return {
        "directory": str(directory),
        "expected": len(ids),
        "done": done,
        "failed": failed,
        "missing": missing,
    }


def pending(directory: Path) -> list[str]:
    """The assignments with no finished result, in declared order."""
    done = set(reconcile(directory)["done"])
    return [assignment for assignment in expected(directory) if assignment not in done]


def result(directory: Path, assignment: str) -> str | None:
    """The result recorded for a finished assignment."""
    _known(directory, assignment)
    finished = _read(directory / f"{_stem(assignment)}.done.json")
    if finished is None:
        raise AssignmentError(f"{assignment!r} is not done")
    return finished.get("result")
