"""Bounded job directories; every job's files kept in compressed archives.

Every terminal job leaves a launch input under ``inputs/`` and an attempt
directory per invocation under ``jobs/``; a quarter million of them make the
directories slow to list. Retention moves a record no longer queued, untouched
for ``max_age_days`` or beyond the newest ``keep_per_operation`` of its
operation, into ``<state_dir>/archive/<project>/<YYYY-MM>.sqlite``: one row
per file, symlink or directory with its mode, mtime, size, SHA-256 and
zstd-compressed content. Its sources are removed only after every row reads
back with the matching digest and the sources are unchanged since reading.

The launch and outcome facts (operation, timings, exit, memory peak, verdict;
the launch environment is left to the archive) are appended to
``<state_dir>/history/<YYYY-MM>.jsonl`` with the archive's path. ``job get``,
``job logs``, idempotent requests and the resource estimator's receipt check
fall back to that index. A cached result whose job was archived is no longer
reused; its pointer goes.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from compression import zstd

from . import pueue
from .config import Config

JOB_ID = re.compile(r"^[A-Za-z0-9._-]+$")

# Launch fields dropped from history: the full environment (the receipt digest
# stays) and the paths of files this removal deletes.
DROPPED_LAUNCH_FIELDS = {"environment", "log_path", "result_path"}
# A larger field (an unusual argv) is kept as its size and digest only.
MAX_FIELD_BYTES = 16_384
MAX_OUTCOME_BYTES = 65_536
MAX_SMALL_FILE_BYTES = 65_536
MIN_AGE_SECONDS = 24 * 60 * 60
# A record with a larger file stays in place.
MAX_MEMBER_BYTES = 2**30
BATCH = 200
JOB_SUFFIXES = (".attempts", ".log", ".outcome", ".result", ".cancel")
INPUT_SUFFIXES = (".json", ".json.disposition", ".json.lock", ".lock")
ATTEMPT_FILE = re.compile(r"^(\d+)\.cancel-request\.json$")


def history_dir(config: Config) -> Path:
    return config.state_dir / "history"


def archive_dir(config: Config) -> Path:
    return config.state_dir / "archive"


@dataclass
class _Record:
    job_id: str
    paths: list[Path] = field(default_factory=list)
    modified: float = 0.0

    def add(self, path: Path, modified: float) -> None:
        self.paths.append(path)
        self.modified = max(self.modified, modified)


def _split(name: str, suffixes: tuple[str, ...]) -> tuple[str, str] | None:
    for suffix in suffixes:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)], suffix
    return None


def _records(config: Config) -> dict[str, _Record]:
    """One scan of both directories, grouping entries by job id."""
    records: dict[str, _Record] = {}
    for directory, suffixes in (
        (config.jobs_dir, JOB_SUFFIXES),
        (config.inputs_dir, INPUT_SUFFIXES),
    ):
        try:
            entries = os.scandir(directory)
        except FileNotFoundError:
            continue
        with entries:
            for entry in entries:
                split = _split(entry.name, suffixes)
                if split is None or entry.name.startswith("admission-"):
                    continue
                job_id, suffix = split
                try:
                    modified = entry.stat(follow_symlinks=False).st_mtime
                    if suffix == ".attempts":
                        # Attempt directories gain files as the run proceeds.
                        with os.scandir(entry.path) as inner:
                            for child in inner:
                                modified = max(
                                    modified, child.stat(follow_symlinks=False).st_mtime
                                )
                except OSError:
                    continue
                records.setdefault(job_id, _Record(job_id)).add(
                    Path(entry.path), modified
                )
    return records


def _read_small(path: Path, limit: int = MAX_SMALL_FILE_BYTES) -> bytes | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as handle:
        try:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            raw = handle.read(limit + 1)
        except OSError:
            return None
    return raw if len(raw) <= limit else None


def _json(raw: bytes | None) -> Any:
    try:
        return json.loads(raw) if raw is not None else None
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None


def _bounded(value: Any) -> Any:
    text = json.dumps(value, sort_keys=True)
    if len(text) <= MAX_FIELD_BYTES:
        return value
    return {
        "omitted_bytes": len(text),
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
    }


def _launch(config: Config, job_id: str) -> dict[str, Any] | None:
    raw = _read_small(config.inputs_dir / f"{job_id}.json", 4 * 2**20)
    document = _json(raw)
    if not isinstance(document, dict):
        return None
    return {
        key: _bounded(value)
        for key, value in document.items()
        if key not in DROPPED_LAUNCH_FIELDS
    }


def _attempts(root: Path) -> list[dict[str, Any]]:
    numbered: dict[int, dict[str, Any]] = {}
    try:
        entries = list(os.scandir(root))
    except OSError:
        return []
    for entry in entries:
        if entry.name.isdigit() and entry.is_dir(follow_symlinks=False):
            number = int(entry.name)
            item = numbered.setdefault(number, {"attempt": number})
            started = _json(_read_small(Path(entry.path) / "attempt.json"))
            if isinstance(started, dict):
                item["started"] = started
            outcome = _read_small(Path(entry.path) / "output.outcome", 2**21)
            if outcome is not None:
                try:
                    # Older outcomes carry no duration; their write time ends it.
                    item["outcome_mtime"] = (
                        (Path(entry.path) / "output.outcome").stat().st_mtime
                    )
                except OSError:
                    pass
                item["outcome_sha256"] = hashlib.sha256(outcome).hexdigest()
                parsed = _json(outcome)
                if len(outcome) <= MAX_OUTCOME_BYTES:
                    # Raw text, so the event spool's receipt digest still verifies.
                    item["outcome_raw"] = outcome.decode("utf-8", "replace")
                elif isinstance(parsed, dict):
                    item["outcome"] = {k: _bounded(v) for k, v in parsed.items()}
            for name, key in (
                ("output.log", "log_bytes"),
                ("output.result", "result_bytes"),
            ):
                try:
                    item[key] = (Path(entry.path) / name).lstat().st_size
                except OSError:
                    pass
        elif match := ATTEMPT_FILE.fullmatch(entry.name):
            request = _json(_read_small(Path(entry.path)))
            if isinstance(request, dict):
                number = int(match.group(1))
                numbered.setdefault(number, {"attempt": number})["cancellation"] = (
                    request
                )
    return [numbered[key] for key in sorted(numbered)]


def summarize(config: Config, record: _Record) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "job_id": record.job_id,
        "archived_at": datetime.now(UTC).isoformat(),
        "last_modified": datetime.fromtimestamp(record.modified, UTC).isoformat(),
    }
    if (launch := _launch(config, record.job_id)) is not None:
        summary["launch"] = launch
    disposition = _json(
        _read_small(config.inputs_dir / f"{record.job_id}.json.disposition")
    )
    if isinstance(disposition, dict):
        summary["disposition"] = disposition
    summary["attempts"] = _attempts(config.jobs_dir / f"{record.job_id}.attempts")
    return summary


def _operation_key(record: _Record, config: Config) -> str:
    raw = _read_small(config.inputs_dir / f"{record.job_id}.json", 4 * 2**20)
    document = _json(raw)
    if isinstance(document, dict) and isinstance(document.get("label"), str):
        return document["label"]
    # Job ids are `<project>-<operation>-<random>`.
    return record.job_id.rpartition("-")[0] or record.job_id


def _remove(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    except FileNotFoundError:
        pass


def _append(directory: Path, month: str, lines: list[bytes]) -> None:
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = directory / f"{month}.jsonl"
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "ab") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(b"".join(lines))
        handle.flush()
        os.fsync(handle.fileno())


@dataclass(frozen=True)
class _Member:
    path: str  # relative to the state directory
    kind: str  # file, symlink or dir
    size: int
    mtime_ns: int
    mode: int
    sha256: str
    data: bytes  # file content or link target; empty for a directory


def _members(config: Config, record: _Record) -> list[_Member] | None:
    """Every entry of the record, or None when one cannot be read whole."""
    found: list[_Member] = []
    for top in record.paths:
        walk = [top]
        if top.is_dir() and not top.is_symlink():
            walk += sorted(top.rglob("*"))
        for path in walk:
            try:
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode):
                    kind, data = "symlink", os.readlink(path).encode()
                elif stat.S_ISDIR(info.st_mode):
                    kind, data = "dir", b""
                elif stat.S_ISREG(info.st_mode) and info.st_size <= MAX_MEMBER_BYTES:
                    kind, data = "file", path.read_bytes()
                else:
                    return None
            except OSError:
                return None
            found.append(
                _Member(
                    str(path.relative_to(config.state_dir)),
                    kind,
                    len(data),
                    info.st_mtime_ns,
                    stat.S_IMODE(info.st_mode),
                    hashlib.sha256(data).hexdigest(),
                    data,
                )
            )
    return found


def archive_path(config: Config, project: str, month: str) -> Path:
    return archive_dir(config) / project / f"{month}.sqlite"


def _open_archive(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    connection = sqlite3.connect(path, timeout=60)
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS members ("
        " job_id TEXT NOT NULL, path TEXT NOT NULL, kind TEXT NOT NULL,"
        " size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, mode INTEGER NOT NULL,"
        " sha256 TEXT NOT NULL, data BLOB NOT NULL,"
        " PRIMARY KEY (job_id, path))"
    )
    return connection


def _store(path: Path, batch: list[tuple[str, list[_Member]]]) -> set[str]:
    """Write members compressed, then read every one back; return the jobs
    whose stored member count and digests match their source."""
    connection = _open_archive(path)
    try:
        with connection:
            for job_id, members in batch:
                connection.execute("DELETE FROM members WHERE job_id = ?", (job_id,))
                connection.executemany(
                    "INSERT INTO members VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            job_id,
                            m.path,
                            m.kind,
                            m.size,
                            m.mtime_ns,
                            m.mode,
                            m.sha256,
                            zstd.compress(m.data, level=10),
                        )
                        for m in members
                    ],
                )
    finally:
        connection.close()
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    verified = set()
    try:
        for job_id, members in batch:
            expected = {m.path: m.sha256 for m in members}
            stored = {
                row[0]: hashlib.sha256(zstd.decompress(row[1])).hexdigest() == row[2]
                and row[2]
                for row in connection.execute(
                    "SELECT path, data, sha256 FROM members WHERE job_id = ?",
                    (job_id,),
                )
            }
            if stored == expected:
                verified.add(job_id)
    finally:
        connection.close()
    return verified


def _unchanged(config: Config, members: list[_Member]) -> bool:
    for member in members:
        try:
            info = (config.state_dir / member.path).lstat()
        except OSError:
            return False
        if info.st_mtime_ns != member.mtime_ns or (
            member.kind == "file" and info.st_size != member.size
        ):
            return False
    return True


def _project_of(config: Config, record: _Record) -> str:
    document = _json(
        _read_small(config.inputs_dir / f"{record.job_id}.json", 4 * 2**20)
    )
    project = document.get("project_id") if isinstance(document, dict) else None
    if isinstance(project, str) and JOB_ID.fullmatch(project):
        return project
    return "unattributed"


def prune(
    config: Config,
    *,
    max_age_days: float = 14,
    keep_per_operation: int = 200,
    now: datetime | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Move terminal job records past the age or count bound into archives.

    A job still known to the queue (queued, running or not yet cleaned) is
    never touched, nor is anything modified within the last day, so an
    unacknowledged submission keeps its input. A record's files are removed
    only after its archive holds every one of them with matching digests and
    the source has not changed since it was read.
    """
    moment = (now or datetime.now(UTC)).timestamp()
    queued = _queued()
    records = _records(config)
    groups: dict[str, list[_Record]] = defaultdict(list)
    for record in records.values():
        if record.job_id in queued or moment - record.modified < MIN_AGE_SECONDS:
            continue
        groups[_operation_key(record, config)].append(record)
    selected: list[_Record] = []
    for members in groups.values():
        members.sort(key=lambda item: item.modified, reverse=True)
        for rank, record in enumerate(members):
            if (
                moment - record.modified > max_age_days * 86400
                or rank >= keep_per_operation
            ):
                selected.append(record)
    report: dict[str, Any] = {
        "records": len(records),
        "selected": len(selected),
        "archived": 0,
        "archived_bytes": 0,
        "skipped": 0,
    }
    if dry_run:
        return report
    archived: set[str] = set()
    for start in range(0, len(selected), BATCH):
        with ExitStack() as locks:
            ready: list[_Record] = []
            for record in selected[start : start + BATCH]:
                lock_path = (
                    config.jobs_dir / f"{record.job_id}.attempts" / ".allocation.lock"
                )
                if lock_path.exists():
                    handle = locks.enter_context(lock_path.open("a"))
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        report["skipped"] += 1
                        continue
                ready.append(record)
            # Retry and launch acknowledgement take the same lock; recheck the
            # queue after acquiring it.
            current = _queued()
            stores: dict[Path, list[tuple[str, list[_Member]]]] = defaultdict(list)
            facts: dict[str, list[bytes]] = defaultdict(list)
            summaries = {}
            for record in ready:
                members = (
                    _members(config, record) if record.job_id not in current else None
                )
                if members is None:
                    report["skipped"] += 1
                    continue
                summary = summarize(config, record)
                month = summary["last_modified"][:7]
                path = archive_path(config, _project_of(config, record), month)
                summary["archive"] = str(path.relative_to(config.state_dir))
                stores[path].append((record.job_id, members))
                summaries[record.job_id] = (record, members, month, summary)
            for path, batch in stores.items():
                for job_id in _store(path, batch):
                    record, members, month, summary = summaries[job_id]
                    if not _unchanged(config, members):
                        report["skipped"] += 1
                        continue
                    facts[month].append(
                        json.dumps(
                            summary, separators=(",", ":"), sort_keys=True
                        ).encode()
                        + b"\n"
                    )
                    archived.add(job_id)
                    report["archived_bytes"] += sum(m.size for m in members)
            for month, lines in facts.items():
                _append(history_dir(config), month, lines)
            # The facts are durable before any source goes.
            for job_id in archived.intersection(summaries):
                for path in summaries[job_id][0].paths:
                    _remove(path)
    report["archived"] = len(archived)
    report["result_keys_removed"] = _drop_result_keys(config, archived)
    return report


def _queued() -> set[str]:
    return {
        job_id
        for task in pueue.tasks().values()
        if (job_id := _job_id_of(task)) is not None
    }


def read_member(config: Config, entry: dict[str, Any], relative: str) -> bytes | None:
    """An archived file's content, by its path relative to the state directory."""
    archive = entry.get("archive")
    if not isinstance(archive, str):
        return None
    path = config.state_dir / archive
    if not path.is_file():
        return None
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = connection.execute(
            "SELECT data FROM members WHERE job_id = ? AND path = ? AND kind = 'file'",
            (entry["job_id"], relative),
        ).fetchone()
    finally:
        connection.close()
    return zstd.decompress(row[0]) if row else None


def archived_log(
    config: Config, job_id: str, attempt: int | None = None
) -> bytes | None:
    entry = archived(config, job_id)
    if entry is None:
        return None
    numbers = [item["attempt"] for item in entry.get("attempts", ())]
    if attempt is None:
        if not numbers:
            return None
        attempt = numbers[-1]
    return read_member(
        config, entry, f"jobs/{job_id}.attempts/{int(attempt)}/output.log"
    )


def _job_id_of(task: Any) -> str | None:
    from .job_queries import job_id_of

    return job_id_of(task)


def _drop_result_keys(config: Config, archived: set[str]) -> int:
    removed = 0
    try:
        entries = list(os.scandir(config.state_dir / "results"))
    except FileNotFoundError:
        return 0
    for entry in entries:
        raw = _read_small(Path(entry.path), 256)
        if raw is not None and raw.decode("ascii", "replace").strip() in archived:
            Path(entry.path).unlink(missing_ok=True)
            removed += 1
    return removed


def _lines(config: Config, needle: bytes) -> Iterator[dict[str, Any]]:
    """History entries containing ``needle``, newest month first."""
    try:
        files = sorted(history_dir(config).glob("*.jsonl"), reverse=True)
    except OSError:
        return
    for path in files:
        try:
            handle = path.open("rb")
        except OSError:
            continue
        with handle:
            for raw in handle:
                if needle in raw and (entry := _json(raw)) is not None:
                    yield entry


def archived(config: Config, job_id: str) -> dict[str, Any] | None:
    needle = b'"job_id":' + json.dumps(job_id).encode()
    for entry in _lines(config, needle):
        if entry.get("job_id") == job_id:
            return entry
    return None


def archived_outcomes(
    config: Config, project: str
) -> dict[tuple[str, int], tuple[bytes, float | None]]:
    """A project's archived duration samples: per job and attempt the raw
    outcome record and the duration between allocation and outcome write."""
    try:
        state = tuple(
            (path.name, path.stat().st_size)
            for path in sorted(history_dir(config).glob("*.jsonl"))
        )
    except OSError:
        state = ()
    key = (str(history_dir(config)), project)
    cached = _OUTCOME_CACHE.get(key)
    if cached is not None and cached[0] == state:
        return cached[1]
    needle = b'"project_id":' + json.dumps(project).encode()
    found: dict[tuple[str, int], tuple[bytes, float | None]] = {}
    for entry in _lines(config, needle):
        for attempt in entry.get("attempts", ()):
            raw = attempt.get("outcome_raw")
            if not isinstance(raw, str):
                continue
            seconds = None
            try:
                started = (attempt.get("started") or {}).get("started_at")
                seconds = (
                    attempt["outcome_mtime"]
                    - datetime.fromisoformat(started).timestamp()
                )
            except (KeyError, TypeError, ValueError):
                pass
            found[(entry["job_id"], attempt["attempt"])] = (raw.encode(), seconds)
    _OUTCOME_CACHE[key] = (state, found)
    return found


# A long-lived admission re-reads history only after an archive append.
_OUTCOME_CACHE: dict[tuple[str, str], tuple[tuple, dict]] = {}


def archived_view(entry: dict[str, Any]) -> dict[str, Any]:
    """A `job get` answer for a job whose files were archived."""
    launch = entry.get("launch") or {}
    label = launch.get("label", "")
    project, _, operation = label.partition(":")
    attempts = entry.get("attempts") or []
    last = attempts[-1] if attempts else {}
    outcome = last.get("outcome") or _json(
        last["outcome_raw"].encode()
        if isinstance(last.get("outcome_raw"), str)
        else None
    )
    view: dict[str, Any] = {
        "task_id": launch.get("queue_task_id", -1),
        "label": label,
        "kind": launch.get("kind", "declared-operation"),
        "project": project,
        "operation": operation,
        "group": launch.get("pool", ""),
        "phase": "unknown",
        "terminal": True,
        "archived": True,
        "job_id": entry["job_id"],
        "attempt": last.get("attempt", 0),
        "started_at": (last.get("started") or {}).get("started_at"),
        "ended_at": None,
        "exit_code": None,
        "attempts": attempts,
    }
    if isinstance(outcome, dict):
        view["outcome"] = outcome
        view["exit_code"] = outcome.get("exit_code")
        view["phase"] = (
            "succeeded"
            if outcome.get("outcome") == "success"
            else outcome.get("outcome")
        )
    for key in ("terminal_without_attempt", "terminal_without_outcome"):
        if isinstance(launch.get(key), dict):
            observed = launch[key]
            view.update(
                {
                    k: observed.get(k)
                    for k in ("phase", "exit_code", "started_at", "ended_at")
                }
            )
    return view
