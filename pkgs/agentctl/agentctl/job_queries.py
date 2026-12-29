"""Job queries over queue tasks and saved output.

Reads select attempts and mask secrets. Waiting observes completion.
"""

from __future__ import annotations

import base64
import codecs
import json
import math
import os
import re
import shlex
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator, Literal, Mapping, Sequence

from sinnix_lib.secrets import mask_secret_values, masked_window, secret_values

from . import artifacts, exclusion, pueue, retention
from .config import Config
from .launch_input import secret_environment
from .limits import MAX_LAUNCH_INPUT_BYTES
from .lines import FAILURE_LINE, RUN_POINTER
from .pueue import PueueError, PueueTimeout, Task
from .run import (
    CANCELLED_EXIT_CODE,
    INCOMPLETE_EXIT_CODE,
    MAX_LOG_BYTES,
    MAX_RESULT_BYTES,
    OUT_OF_MEMORY_EXIT_CODE,
    REFUSED_EXIT_CODE,
    TIMEOUT_EXIT_CODE,
    VANISHED_EXIT_CODE,
    Outcome,
    unit_for,
    unit_pool,
)

QUEUE_RUN_EXECUTABLE = "agentctl-run"
# Bound on an outcome file read back; the largest historical one is 1.4 MB.
MAX_OUTCOME_BYTES = 2 * MAX_LAUNCH_INPUT_BYTES
MAX_SNAPSHOT_ROWS = 100
# How often a reporting wait describes the host and the job.
WAIT_REPORT_SECONDS = 60.0
MAX_SNAPSHOT_TEXT = 256


class JobError(RuntimeError):
    """A launch or read that agentctl itself refuses; pueue's own refusals are PueueError."""


def read_outcome(path: Path | None, limit: int) -> dict[str, Any] | None:
    """The outcome record at ``path``, or None when absent, oversized or invalid.

    Symlinks and nonregular files are refused, so a log alias cannot point
    the reader at an arbitrary file.
    """
    if path is None:
        return None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as handle:
        try:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                return None
            result = json.loads(handle.read(limit + 1))
        except (OSError, ValueError, UnicodeError, RecursionError):
            return None
    return result if isinstance(result, dict) else None


# A job id names one file under inputs/, so it is a single path component
# in the characters a sanitised label leaves.
JOB_ID = re.compile(r"^[A-Za-z0-9._-]+$")


def read_launch_input(config: Config, task: Task) -> dict[str, Any] | None:
    path = launch_input_path(task)
    if path is None or not owns_path(config, task, path):
        return None
    raw = read_bounded(path, MAX_LAUNCH_INPUT_BYTES)
    if raw is None:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _age_seconds(stamp: str | None, now: datetime) -> float | None:
    if not stamp:
        return None
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (now - moment).total_seconds())


def queue_state(
    config: Config,
    groups: Sequence[str] | None = None,
    *,
    now: datetime | None = None,
    live: pueue.Status | None = None,
) -> dict[str, dict[str, Any]]:
    """The running and waiting jobs in each requested group."""
    live = live or pueue.live()
    moment = now or datetime.now(UTC)
    selected = sorted(live.groups) if groups is None else list(groups)
    states: dict[str, dict[str, Any]] = {}
    for name in selected:
        detail = live.groups.get(name) or {}
        members = sorted(
            (task for task in live.tasks.values() if task.group == name),
            key=lambda task: task.task_id,
        )

        def row(task: Task, since: str | None) -> dict[str, Any]:
            age = _age_seconds(since, moment)
            document = read_launch_input(config, task) or {}
            argv = document.get("argv")
            phase, reason = _phase(task)
            return {
                "task_id": task.task_id,
                "label": task.label,
                "job_id": job_id_of(task),
                "project": task.label.partition(":")[0],
                "project_root": document.get("project_root"),
                "working_directory": document.get("working_directory") or task.path,
                "priority": task.priority,
                "phase": phase,
                "admission_wait": reason,
                # The command comes from this job's launch input.
                "argv": [str(word) for word in argv]
                if isinstance(argv, list)
                else None,
                "since": since,
                "seconds": int(age) if age is not None else None,
            }

        running = [
            row(task, task.started_at) for task in members if task.status == "Running"
        ]
        queued = []
        for entry in _queued(members, set(live.tasks)):
            task = live.tasks[entry["task_id"]]
            queued.append({**row(task, task.enqueued_at), **entry})
        waits = [entry["seconds"] for entry in queued if entry["seconds"] is not None]
        states[name] = {
            "group": name,
            "known": name in live.groups,
            "status": str(detail.get("status") or "") or None,
            "parallel": int(detail.get("parallel_tasks") or 0) or None,
            "running": running,
            "running_count": len(running),
            "paused": [
                row(task, task.started_at)
                for task in members
                if task.status == "Paused"
            ],
            "queued": queued,
            "queued_count": len(queued),
            "held_count": sum(
                1 for task in members if task.status in {"Stashed", "Paused"}
            ),
            "oldest_queued_seconds": max(waits) if waits else None,
        }
    return states


def queue_fields(config: Config, job: Mapping[str, Any]) -> dict[str, Any]:
    """Queue occupancy is optional. Keep an observed job if Pueue goes away."""
    if job.get("queue_unavailable"):
        return {"queue_unavailable": job["queue_unavailable"]}
    try:
        queue = job_queue(config, job)
    except PueueError as error:
        return {"queue_unavailable": str(error)}
    return {"queue": queue} if queue is not None else {}


def job_queue(
    config: Config, job: Mapping[str, Any], *, now: datetime | None = None
) -> dict[str, Any] | None:
    """Where one unfinished job stands: its group's occupancy and its place.

    A terminal job has no queue. A queued job names its dependencies and the
    running jobs and higher-priority jobs ahead of it.
    """
    group = job.get("group")
    if job.get("terminal") or not isinstance(group, str) or not group:
        return None
    live = pueue.live()
    task = live.tasks.get(job.get("task_id"))
    if task is not None and job.get("job_id") not in {None, job_id_of(task)}:
        task = None
    group = task.group if task else group
    state = queue_state(config, [group], now=now, live=live)[group]
    result = {
        **state,
        "position": None,
        "ahead": [],
        "waiting_for": [],
        "occupied_by": [],
    }
    if task is None:
        return {**result, "reason": "not-in-live-queue"}
    if task.status == "Running":
        row = next(r for r in state["running"] if r["task_id"] == task.task_id)
        return {**result, "reason": row["phase"]}
    if task.status == "Paused":
        return {**result, "reason": "task-paused"}
    if task.status == "Stashed":
        return {**result, "reason": "stashed"}
    holders = [*state["running"], *state["paused"]]
    for _, wait in _queue_waits(
        state["queued"],
        state["status"],
        state["parallel"],
        len(holders),
        target=task.task_id,
    ):
        if wait["reason"] in {"pool-full", "priority-order"}:
            wait["occupied_by"] = holders
        return {**result, **wait}
    return {**result, "reason": "not-queued"}


def _queue_waits(
    queued: Sequence[Mapping[str, Any]],
    status: str | None,
    width: int | None,
    occupied: int,
    *,
    target: int | None = None,
) -> Iterator[tuple[int, dict[str, Any]]]:
    """One pass over priority order. Only detail needs the full list ahead."""
    free = max(0, width - occupied) if width else len(queued)
    ahead: list[int] = []
    for row in queued:
        number = row["task_id"]
        dependencies = row["waiting_for"]
        if status == "Paused" or dependencies:
            reason = "group-paused" if status == "Paused" else "dependencies"
            if target is None or target == number:
                yield number, {"reason": reason, "waiting_for": dependencies}
            continue
        position = len(ahead)
        if target is None or target == number:
            reason = (
                "ready"
                if position < free
                else "pool-full"
                if not free
                else "priority-order"
            )
            yield (
                number,
                {
                    "reason": reason,
                    "position": position + 1,
                    "ahead": ahead[:4] if target is None else ahead.copy(),
                },
            )
        ahead.append(number)


def _queued(members: Sequence[Task], live_ids: set[int]) -> Iterator[dict[str, Any]]:
    """Pueue orders by priority descending, then ID ascending."""
    for task in sorted(members, key=lambda task: (-task.priority, task.task_id)):
        if task.status == "Queued":
            yield {
                "task_id": task.task_id,
                "dependencies": list(task.dependencies),
                "waiting_for": [dep for dep in task.dependencies if dep in live_ids],
            }


def phase_of(task: Task) -> str:
    return _phase(task)[0]


def _phase(task: Task) -> tuple[str, str | None]:
    """Take one admission reading so phase and explanation always agree."""
    if not task.terminal:
        # A started wrapper may still wait for admission, a measurement or a
        # checkout; its command is not running yet.
        reason = waiting_for(task)
        return ("waiting", reason) if reason else (task.status.lower(), None)
    return _terminal_phase(task), None


def _terminal_phase(task: Task) -> str:
    if task.result == "Success":
        return "succeeded"
    if task.result == "Killed":
        return "cancelled"
    if task.result == "DependencyFailed":
        return "dependency-failed"
    if task.result == "FailedToSpawn":
        return "launch-failed"
    return _WRAPPER_PHASES.get(task.exit_code, "failed")


# The wrapper's own exit statuses, named as run.Outcome names them; any
# other status is the command's.
_WRAPPER_PHASES = {
    TIMEOUT_EXIT_CODE: Outcome.TIMEOUT.value,
    REFUSED_EXIT_CODE: "refused",
    CANCELLED_EXIT_CODE: Outcome.CANCELLED.value,
    VANISHED_EXIT_CODE: Outcome.VANISHED.value,
    OUT_OF_MEMORY_EXIT_CODE: Outcome.OUT_OF_MEMORY.value,
    INCOMPLETE_EXIT_CODE: Outcome.INCOMPLETE.value,
}


def waiting_for(task: Task) -> str | None:
    """What a running task's wrapper waits for before its command starts."""
    if task.status != "Running":
        return None
    path = launch_input_path(task)
    return exclusion.waiting_for(path) if path is not None else None


def launch_input_path(task: Task) -> Path | None:
    """The launch input a task's command names, or None for any other command.

    pueue records one command per task; the wrapper's is its own name and one
    absolute path, and nothing else. A command that merely contains that text
    runs a different program, and claiming its artifacts or its scope would
    reap a task that no one cancelled.
    """
    try:
        words = shlex.split(task.command)
    except ValueError:
        return None
    if len(words) != 2 or PurePosixPath(words[0]).name != QUEUE_RUN_EXECUTABLE:
        return None
    candidate = PurePosixPath(words[1])
    if not candidate.is_absolute() or candidate.suffix != ".json":
        return None
    return Path(words[1])


def owns_path(config: Config, task: Task, path: Path) -> bool:
    """Whether a task may read this path back as one of its own artifacts.

    A task owns agentctl's state directory and the working directory pueue
    recorded for it; a launch input naming anything else is publishing another
    owner's file through `job logs`. Both sides are resolved, so neither a
    parent reference nor a symlink planted inside a root reaches outside one.
    """
    roots = [config.state_dir]
    if task.path.startswith("/"):
        roots.append(Path(task.path))
    try:
        resolved = path.resolve()
        return any(resolved.is_relative_to(root.resolve()) for root in roots)
    except OSError:
        return False


def read_bounded(path: Path, limit: int) -> bytes | None:
    """At most ``limit`` bytes of a regular file, or None for anything else.

    A launch input names its own artifact paths, so the read must survive one
    naming a device or a fifo: opening without blocking and proving the file is
    regular before reading is what keeps `job logs` from hanging on it.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        chunks: list[bytes] = []
        remaining = limit
        while remaining > 0:
            chunk = os.read(descriptor, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(descriptor)


def job_id_of(task: Task) -> str | None:
    path = launch_input_path(task)
    return path.stem if path is not None else None


def unit_of(task: Task) -> str | None:
    """The transient service holding this task's workload.

    Derived from the queue's own record so a cancel reaches the unit after the
    wrapper is gone and after the launch input its owner wrote has been deleted.
    """
    path = launch_input_path(task)
    pool = unit_pool(task.group)
    return unit_for(path, pool) if path is not None and pool else None


def job_view(task: Task) -> dict[str, Any]:
    phase, reason = _phase(task)
    project, _, operation = task.label.partition(":")
    return {
        "task_id": task.task_id,
        "label": task.label,
        "kind": "declared-operation",
        "project": project,
        "operation": operation,
        "group": task.group,
        "dependencies": list(task.dependencies),
        "priority": task.priority if task.status != "Archived" else None,
        "phase": phase,
        "waiting_for": reason,
        "terminal": task.terminal,
        "result": task.result,
        "exit_code": task.exit_code,
        "path": task.path,
        "job_id": job_id_of(task),
        "enqueued_at": task.enqueued_at,
        "started_at": task.started_at,
        "ended_at": task.ended_at,
    }


def list_tasks(project_id: str | None = None) -> list[Task]:
    """Keep the original tasks through filtering and paging, including their launch paths."""
    return [
        task
        for task in pueue.tasks().values()
        if project_id is None or task.label.startswith(f"{project_id}:")
    ]


def snapshot_jobs(limit: int, config: Config | None = None) -> dict[str, Any]:
    """A bounded operator projection of one Pueue status response.

    Active tasks receive the available rows first.  Terminal history stays in
    Pueue, with explicit coverage telling a caller what this view omitted.
    """
    if not 1 <= limit <= MAX_SNAPSHOT_ROWS:
        raise JobError(f"job snapshot limit must be between 1 and {MAX_SNAPSHOT_ROWS}")
    queue = pueue.status()
    groups: dict[str, dict[str, Any]] = {}
    for name, detail in queue.groups.items():
        groups[name] = {
            "status": str(detail.get("status") or ""),
            "parallel": int(detail.get("parallel_tasks") or 0),
            "running": 0,
            "queued": 0,
            "paused": 0,
            "stashed": 0,
            "terminal": 0,
            "total": 0,
        }
    active: list[Task] = []
    terminal: list[Task] = []
    for task in queue.tasks.values():
        group = groups.get(task.group)
        if group is None:
            group = groups.setdefault(
                task.group,
                {
                    "status": "",
                    "parallel": 0,
                    "running": 0,
                    "queued": 0,
                    "paused": 0,
                    "stashed": 0,
                    "terminal": 0,
                    "total": 0,
                },
            )
        group["total"] += 1
        if task.terminal:
            group["terminal"] += 1
            terminal.append(task)
        else:
            state = task.status.lower()
            if state in {"running", "queued", "paused", "stashed"}:
                group[state] += 1
            active.append(task)
    active.sort(key=lambda task: task.task_id, reverse=True)
    terminal.sort(key=lambda task: task.task_id, reverse=True)
    waits = wait_reasons(active, queue.groups)
    selected = [*active, *terminal][:limit]
    returned_active = sum(not task.terminal for task in selected)
    returned_terminal = len(selected) - returned_active
    return {
        "schema": "sinnix.agentctl.job-snapshot.v1",
        "limit": limit,
        "groups": groups,
        "jobs": [
            {
                **_snapshot_row(task, config),
                **waits.get(task.task_id, {}),
            }
            for task in selected
        ],
        "omitted": {
            "total": len(queue.tasks) - len(selected),
            "active": len(active) - returned_active,
            "terminal": len(terminal) - returned_terminal,
        },
        "coverage": {
            "active": {"total": len(active), "returned": returned_active},
            "terminal": {"total": len(terminal), "returned": returned_terminal},
        },
        "truncated": len(queue.tasks) > len(selected),
    }


def wait_reasons(
    active: Sequence[Task], groups: Mapping[str, Mapping[str, Any]]
) -> dict[int, dict[str, Any]]:
    """Why each queued task has not started, from one queue snapshot.

    The reasons match ``job_queue``: a paused group, an unfinished dependency,
    a full pool (naming the jobs that hold it), or queue order (naming the
    jobs ahead).
    """

    def brief(task: Task) -> dict[str, Any]:
        return {
            "task_id": task.task_id,
            "label": task.label[:MAX_SNAPSHOT_TEXT],
            "job_id": job_id_of(task),
            "started_at": task.started_at,
        }

    by_id = {task.task_id: task for task in active}
    live_ids = set(by_id)
    reasons: dict[int, dict[str, Any]] = {}
    by_group: dict[str, list[Task]] = {}
    for task in active:
        by_group.setdefault(task.group, []).append(task)
    for name, members in by_group.items():
        detail = groups.get(name) or {}
        holding = [task for task in members if task.status in {"Running", "Paused"}]
        for number, wait in _queue_waits(
            list(_queued(members, live_ids)),
            detail.get("status"),
            int(detail.get("parallel_tasks") or 0),
            len(holding),
        ):
            if wait["reason"] == "pool-full":
                wait["occupied_by"] = [brief(item) for item in holding[:4]]
            if ahead := wait.pop("ahead", []):
                wait["ahead"] = [brief(by_id[item]) for item in ahead]
            reasons[number] = {"wait": {**wait, "group": name}}
    return reasons


def _snapshot_row(task: Task, config: Config | None = None) -> dict[str, Any]:
    """One snapshot row with foreign queue strings bounded for transport."""
    row = job_view(task)
    if config is not None:
        document = read_launch_input(config, task) or {}
        selected = _select_attempt(config, task, document, None).record
        row["attempt"] = selected["attempt"] if selected else 0
        if not task.terminal:
            # What an unfinished job runs and for whom, from its launch input.
            argv = document.get("argv")
            if isinstance(argv, list):
                command = " ".join(str(word) for word in argv)
                row["command"] = (
                    command
                    if len(command) <= MAX_SNAPSHOT_TEXT
                    else command[: MAX_SNAPSHOT_TEXT - 1] + "…"
                )
            if isinstance(document.get("caller"), dict):
                row["caller"] = document["caller"]
            if document.get("announce") is True:
                row["announce"] = True
                if isinstance(document.get("revision"), dict):
                    row["revision"] = document["revision"]
            if not row.get("enqueued_at") and document.get("enqueued_at"):
                # pueue reports no enqueue time for a held task.
                row["enqueued_at"] = document["enqueued_at"]
            if isinstance(document.get("working_directory"), str):
                row["working_directory"] = document["working_directory"][
                    :MAX_SNAPSHOT_TEXT
                ]
            if selected and (log := selected["artifacts"].get("log")):
                row["log_path"] = log
    shortened = []
    for key in ("label", "operation", "path", "job_id"):
        value = row.get(key)
        if isinstance(value, str) and len(value) > MAX_SNAPSHOT_TEXT:
            row[key] = value[: MAX_SNAPSHOT_TEXT - 1] + "…"
            shortened.append(key)
    if shortened:
        row["shortened"] = shortened
    return row


def _task(task_id: int) -> Task:
    task = pueue.task(task_id)
    if task is None:
        raise JobError(f"pueue has no task {task_id}")
    return task


def task_by_id(task_id: int, job_id: str | None = None) -> Task:
    """Read one queue task, checking the optional job ID on that same row."""
    task = _task(task_id)
    if job_id is not None and job_id_of(task) != job_id:
        raise JobError(f"task {task_id} does not match job {job_id}")
    return task


class _ReusedTask(JobError):
    """The queue row belongs to another job. Controls must stop here."""


class _MissingLaunch(JobError):
    """Only missing launch inputs warrant consulting cold history."""


def read_task(config: Config, task_id: int, job_id: str | None = None) -> Task:
    task = pueue.task(task_id) if task_id >= 0 else None
    if task is not None:
        if job_id is not None and job_id_of(task) != job_id:
            raise _ReusedTask(f"task {task_id} does not match job {job_id}")
        return task
    return _retained_task(config, task_id, job_id)


def _retained_task(config: Config, task_id: int, job_id: str | None) -> Task:
    if job_id is None or not JOB_ID.fullmatch(job_id):
        raise JobError(
            f"pueue has no task {job_id or task_id}; archived reads require a job id"
        )
    path = config.inputs_dir / f"{job_id}.json"
    raw = read_bounded(path, MAX_LAUNCH_INPUT_BYTES)
    try:
        document = json.loads(raw) if raw else None
    except (ValueError, UnicodeDecodeError):
        document = None
    if not isinstance(document, dict):
        raise _MissingLaunch(f"no retained launch {job_id}")
    if document.get("job_id", job_id) != job_id:
        raise JobError(f"retained launch does not match job {job_id}")
    if task_id >= 0 and document.get("queue_task_id") != task_id:
        raise JobError(f"task {task_id} does not match retained job {job_id}")
    return Task(
        task_id=document.get("queue_task_id", task_id),
        label=document.get("label", ""),
        group=document.get("pool", ""),
        status="Archived",
        result=None,
        exit_code=None,
        path=document.get("working_directory", ""),
        dependencies=(),
        command=shlex.join((QUEUE_RUN_EXECUTABLE, str(path))),
    )


@dataclass(frozen=True)
class _AttemptSelection:
    records: list[dict[str, Any]]
    record: dict[str, Any] | None
    is_current: bool
    unallocated: int
    explicit: bool


def _select_attempt(
    config: Config,
    task: Task,
    document: Mapping[str, Any],
    attempt: int | None,
    *,
    previous_attempt: int | None = None,
) -> _AttemptSelection:
    job_id = job_id_of(task)
    if not document.get("log_path") and job_id is not None:
        # Older queue entries can outlive their input while their conventional
        # state-directory artifacts remain available by the job id in the command.
        document = {
            "log_path": str(config.jobs_dir / f"{job_id}.log"),
            "result_path": str(config.jobs_dir / f"{job_id}.result"),
        }
    records = artifacts.attempts(document) if document.get("log_path") else []
    # Retain ownership checks even for externally authored launch inputs.
    for record in records:
        record["artifacts"] = {
            key: value
            for key, value in record["artifacts"].items()
            if owns_path(config, task, Path(value))
        }
    current, unallocated = artifacts.queue_attempt(
        records, task.started_at, task.ended_at or task.observed_before
    )
    if task.status != "Archived":
        selected = current
    elif document.get("terminal_without_attempt") is not None:
        selected = None
    else:
        selected = records[-1] if records else None
    # A retry may replace the queue's row before the wait can recheck it.
    # Read the already observed invocation's evidence in that case.
    if (
        attempt is None
        and previous_attempt
        and (selected is None or selected["attempt"] != previous_attempt)
    ):
        attempt = previous_attempt
    if attempt is not None:
        selected = next(
            (record for record in records if record["attempt"] == attempt), None
        )
        if selected is None and not (attempt == 0 and not records):
            known = (
                ", ".join(str(record["attempt"]) for record in records) or "none yet"
            )
            raise JobError(
                f"launch {job_id} has no attempt {attempt} (attempts: {known}); "
                "omit --attempt for the latest"
            )
    return _AttemptSelection(
        records,
        selected,
        selected is not None and selected is current,
        unallocated,
        attempt is not None,
    )


@dataclass(frozen=True)
class JobObservation:
    task: Task
    job: dict[str, Any]


def _observe(
    config: Config,
    task_id: int,
    job_id: str | None,
    attempt: int | None,
    offset: int = 0,
    limit: int = 100,
    *,
    previous_attempt: int | None = None,
) -> JobObservation:
    """A retained receipt can settle one invocation, never an unseen retry."""
    try:
        task = read_task(config, task_id, job_id)
    except (PueueError, _ReusedTask) as error:
        # A reused number rules out a live retry on that row. An outage
        # does not, so only an already selected attempt can settle it.
        offline = isinstance(error, PueueError)
        pinned = attempt if attempt is not None else previous_attempt
        if not job_id or (offline and (not pinned or pinned < 1)):
            raise
        try:
            task = _retained_task(config, task_id, job_id)
        except _MissingLaunch:
            if offline:
                raise error from None
            raise
        job = job_detail(config, task, pinned, offset, limit)
        if not job["terminal"]:
            raise
        if offline:
            job["queue_unavailable"] = str(error)
        return JobObservation(task, job)
    job = job_detail(
        config, task, attempt, offset, limit, previous_attempt=previous_attempt
    )
    return JobObservation(task, job)


def get_job(
    task_id: int,
    config: Config | None = None,
    job_id: str | None = None,
    *,
    attempt: int | None = None,
    attempt_offset: int = 0,
    attempt_limit: int = 100,
) -> dict[str, Any]:
    if config is None:
        _check_attempt_page(attempt_offset, attempt_limit)
        return job_view(task_by_id(task_id, job_id))
    try:
        return _observe(
            config, task_id, job_id, attempt, attempt_offset, attempt_limit
        ).job
    except _MissingLaunch:
        # Retention keeps a removed job's launch and outcome facts.
        _check_attempt_page(attempt_offset, attempt_limit)
        archived = retention.archived_view(_archive_entry(config, task_id, job_id))
        if attempt is not None and archived["attempt"] != attempt:
            raise JobError(
                f"archived job {job_id} has a summary only for attempt "
                f"{archived['attempt']}, requested {attempt}"
            ) from None
        return archived


def _archive_entry(config: Config, task_id: int, job_id: str | None) -> dict[str, Any]:
    entry = retention.archived(config, job_id) if job_id else None
    if task_id >= 0 and (
        entry is None or (entry.get("launch") or {}).get("queue_task_id") != task_id
    ):
        raise JobError(
            f"task {task_id} does not match any retained or archived launch for job {job_id}"
        ) from None
    if entry is None:
        raise JobError(f"no retained launch {job_id}") from None
    return entry


def launch_selection(launch_input: Mapping[str, Any]) -> dict[str, Any]:
    """Public selection provenance from the retained input, never its environment."""
    selected = {
        key: launch_input[key]
        for key in ("descriptor_path", "project_root", "working_directory")
        if isinstance(launch_input.get(key), str) and launch_input[key]
    }
    timeout = launch_input.get("timeout_seconds")
    if isinstance(timeout, int) and not isinstance(timeout, bool) and timeout >= 0:
        selected["timeout_seconds"] = timeout
    return selected


def _check_attempt_page(offset: int, limit: int) -> None:
    if offset < 0 or not 1 <= limit <= 100:
        raise JobError(
            "attempt_offset must be nonnegative and attempt_limit must be 1..100"
        )


def job_detail(
    config: Config,
    task: Task,
    attempt: int | None = None,
    attempt_offset: int = 0,
    attempt_limit: int = 100,
    *,
    previous_attempt: int | None = None,
) -> dict[str, Any]:
    """Observe an attempt, its owner result, and its output paths together."""
    _check_attempt_page(attempt_offset, attempt_limit)
    view = job_view(task)
    launch_input = read_launch_input(config, task) or {}
    view.update(launch_selection(launch_input))
    binding = launch_input.get("binding")
    if binding:
        view["binding"] = binding
        if isinstance(binding, dict) and "gate_commit" in binding:
            view["gate_commit"] = binding.get("gate_commit")
            view["gate_base"] = binding.get("gate_base")
    allocation = _select_attempt(
        config, task, launch_input, attempt, previous_attempt=previous_attempt
    )
    view.update(allocation.record or {"attempt": 0, "artifacts": {}})
    view["input_path"] = str(launch_input_path(task))
    retained_terminal = launch_input.get("terminal_without_attempt")
    log = launch_input.get("log_path")
    records = allocation.records
    selected_outcome = view["artifacts"].get("outcome")
    outcome_path = Path(selected_outcome) if selected_outcome else None
    record = read_outcome(outcome_path, MAX_OUTCOME_BYTES) or {}
    number = view["attempt"]
    # Earlier wrappers could omit the number. Their canonical directory
    # identifies the invocation. A receipt naming another invocation does not.
    if record.get("attempt", number) != number:
        record = {}
    view["attempts"] = records[attempt_offset : attempt_offset + attempt_limit]
    view["attempt_count"] = len(records)
    view["next_attempt_offset"] = (
        attempt_offset + attempt_limit
        if attempt_offset + attempt_limit < len(records)
        else None
    )
    if record:
        view["outcome"] = record
        # Receipts from wrappers that derived a deadline from history record
        # the one their unit actually had.
        if (
            isinstance(record.get("resources"), dict)
            and "deadline" in record["resources"]
        ):
            view["timeout_seconds"] = record["resources"]["deadline"]
    view["queue_present"] = task.status != "Archived"
    # Queue cleanup retained Pueue's end of an attempt that has no receipt.
    queue_end = launch_input.get("terminal_without_outcome")
    if (
        task.status == "Archived"
        and not record
        and isinstance(queue_end, dict)
        and queue_end.get("attempt") == number
        and number
    ):
        view.update(
            {key: value for key, value in queue_end.items() if key != "attempt"},
            terminal_evidence="queue",
        )
    if "terminal_evidence" in view:
        pass
    elif allocation.explicit:
        # An explicit invocation is identified by its own runner receipt.
        # Pueue's row may now describe a retry of the same job.
        from_queue = allocation.is_current
        active = from_queue and not task.terminal
        view.update(
            phase=(
                "succeeded"
                if record.get("outcome") == Outcome.SUCCESS.value
                else record.get("outcome") or (view["phase"] if active else "unknown")
            ),
            terminal=bool(record.get("outcome")),
            exit_code=record.get("exit_code"),
            result=record.get("systemd_result"),
            started_at=task.started_at if from_queue else None,
            ended_at=task.ended_at if from_queue else None,
        )
    elif task.terminal and allocation.is_current and record.get("outcome"):
        # The current attempt's receipt classifies it; a command's own status
        # can equal a reserved wrapper status. exit_code stays numeric.
        view["phase"] = (
            "succeeded"
            if record["outcome"] == Outcome.SUCCESS.value
            else record["outcome"]
        )
    elif task.status == "Archived" and retained_terminal is not None:
        view.update(retained_terminal)
    elif task.status == "Archived":
        view.update(
            phase=(
                "succeeded"
                if record.get("outcome") == "success"
                else record.get("outcome", "unknown")
            ),
            terminal=bool(record),
            exit_code=record.get("exit_code"),
        )
    if isinstance(record.get("scratch"), dict):
        view["scratch"] = record["scratch"]
    if log and owns_path(config, task, Path(log)):
        if (
            not allocation.explicit
            and task.started_at is not None
            and not allocation.is_current
        ):
            number = allocation.unallocated
        elif not allocation.explicit and task.status == "Archived":
            previous = records[-1]["attempt"] if records else 0
            pending = artifacts.cancellation(Path(log), previous + 1)
            if pending and pending.get("stopped"):
                number = previous + 1
        # An unallocated or queued observation has no exact invocation to bind
        # cancellation to. Apply the same queue-time bound to its intent.
        intent_end = task.ended_at or task.observed_before
        request = artifacts.cancellation(
            Path(log),
            number,
            requested_by=(
                intent_end
                if not allocation.explicit and not allocation.record
                else None
            ),
        )
        queued = (
            artifacts.cancellation(Path(log), 0, requested_by=intent_end)
            if not allocation.explicit
            else None
        )
        request = queued or request
        if request:
            view["cancellation"] = request
            if request.get("stopped") and (
                allocation.explicit or task.terminal or task.status == "Archived"
            ):
                view.update(
                    phase="cancelled",
                    terminal=True,
                    started=request.get("started", True),
                )
                view["exit_code"] = CANCELLED_EXIT_CODE
    if view["phase"] != "waiting":
        view["waiting_for"] = None
    return view


# How a page carries its bytes. Never both: they would be the same bytes twice.
Encoding = Literal["text", "base64"]


@dataclass(frozen=True)
class ArtifactRead:
    job: dict[str, Any]
    page: dict[str, Any]


def read_job_artifact(
    config: Config,
    task_id: int,
    job_id: str | None = None,
    *,
    attempt: int | None = None,
    attempt_offset: int = 0,
    attempt_limit: int = 100,
    artifact: str = "log",
    offset: int = 0,
    limit: int = MAX_RESULT_BYTES,
    encoding: Encoding = "text",
) -> ArtifactRead:
    """The selected job detail and a bounded byte page from that same attempt.

    Negative offsets count back from the observed end. Returned offsets are
    absolute, even for a growing log. A page carries `text`, decoded as UTF-8
    with replacement, or `base64` with the exact bytes. A text page leaves a
    character that its limit would split to the next page, so returned_bytes
    can be a little below the limit. Follow next_offset
    with the returned attempt number to remain on one invocation during retries.
    """
    try:
        observed = _observe(
            config, task_id, job_id, attempt, attempt_offset, attempt_limit
        )
    except _MissingLaunch:
        if artifact != "log":
            raise
        _check_attempt_page(attempt_offset, attempt_limit)
        return _archived_log(config, task_id, job_id, attempt, offset, limit, encoding)
    return ArtifactRead(
        observed.job,
        _read_artifact(
            config, observed.task, observed.job, artifact, offset, limit, encoding
        )[0],
    )


def _archived_log(
    config: Config,
    task_id: int,
    job_id: str | None,
    attempt: int | None,
    offset: int,
    limit: int,
    encoding: Encoding,
) -> ArtifactRead:
    entry = _archive_entry(config, task_id, job_id)
    if attempt is not None:
        selected = [a for a in entry["attempts"] if a["attempt"] == attempt]
        if not selected:
            raise JobError(
                f"archived job {job_id} has no log for attempt {attempt}"
            ) from None
        entry = {**entry, "attempts": selected}
    view = retention.archived_view(entry)
    page, _ = _read_artifact(
        config, None, view, "log", offset, limit, encoding, archive=entry
    )
    return ArtifactRead(view, page)


def _read_artifact(
    config: Config,
    task: Task | None,
    view: Mapping[str, Any],
    artifact: str,
    offset: int,
    limit: int,
    encoding: Encoding = "text",
    *,
    archive: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bytes]:
    """One page, and the bytes it was made from."""
    if artifact not in {"log", "result", "outcome"}:
        raise JobError(f"unknown artifact {artifact!r}")
    if encoding not in {"text", "base64"}:
        raise JobError(f"unknown encoding {encoding!r}")
    if (
        isinstance(offset, bool)
        or not isinstance(offset, int)
        or isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_LOG_BYTES
    ):
        raise JobError(
            f"offset must be an integer and limit must be 1..{MAX_LOG_BYTES}"
        )
    raw = b""
    size = 0
    available = False
    path = None
    if task is None:
        assert archive is not None and artifact == "log"
        data = retention.read_member(
            config,
            archive,
            f"jobs/{view['job_id']}.attempts/{view['attempt']}/output.log",
        )
        if data is not None:
            available = True
            size = len(data)
            if offset < 0:
                offset = max(0, size + offset)
            raw = masked_window(
                lambda start, length: data[start : start + length],
                offset,
                limit,
                secret_values(dict(os.environ)),
            )
    elif (declared := view["artifacts"].get(artifact)) and owns_path(
        config, task, Path(declared)
    ):
        path = Path(declared)
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except OSError:
            descriptor = None
        if descriptor is not None:
            try:
                status = os.fstat(descriptor)
                if stat.S_ISREG(status.st_mode):
                    size = status.st_size
                    available = True
                    # Resolve and read against one descriptor. An append
                    # after fstat belongs to a later page.
                    if offset < 0:
                        offset = max(0, size + offset)
                    if offset < size:
                        raw = masked_window(
                            lambda start, length, fd=descriptor: os.pread(
                                fd, length, start
                            ),
                            offset,
                            min(limit, size - offset),
                            _secret_values(config, task),
                        )
            finally:
                os.close(descriptor)
    offset = max(0, offset)  # An unavailable artifact has no end to seek from.
    if encoding == "base64":
        content = base64.b64encode(raw).decode("ascii")
    else:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        content = decoder.decode(raw, final=offset + len(raw) >= size)
        held = len(decoder.getstate()[0])
        if held == len(raw):
            # The limit is below one character; the page must still advance.
            content = raw.decode("utf-8", "replace")
        else:
            raw = raw[: len(raw) - held]
    next_offset = offset + len(raw)
    page = {
        "job_id": view["job_id"],
        "attempt": view["attempt"],
        "artifact": artifact,
        "path": str(path) if path else None,
        "available": available,
        "offset": offset,
        "size_bytes": size,
        "returned_bytes": len(raw),
        "next_offset": next_offset if next_offset < size else None,
        "complete": available and offset == 0 and len(raw) == size,
        encoding: content,
    }
    return page, raw


def result(
    config: Config,
    task_id: int,
    job_id: str | None = None,
    *,
    attempt: int | None = None,
    attempt_offset: int = 0,
    attempt_limit: int = 100,
    offset: int = 0,
    limit: int = MAX_RESULT_BYTES,
    encoding: Encoding = "text",
) -> dict[str, Any]:
    observed = _observe(config, task_id, job_id, attempt, attempt_offset, attempt_limit)
    task, view = observed.task, observed.job
    return result_view(
        config, task, view, offset=offset, limit=limit, encoding=encoding
    )


def result_view(
    config: Config,
    task: Task,
    view: Mapping[str, Any],
    *,
    offset: int = 0,
    limit: int = MAX_RESULT_BYTES,
    encoding: Encoding = "text",
) -> dict[str, Any]:
    """Project one page from the already selected attempt's result artifact."""
    page, raw = _read_artifact(config, task, view, "result", offset, limit, encoding)
    value: Any = None
    value_format = None
    if page["complete"]:
        try:
            value = json.loads(
                raw.decode("utf-8"),
                parse_float=_finite_result_float,
                parse_constant=_finite_result_float,
            )
            value_format = "json"
        except (ValueError, RecursionError):
            value = raw.decode("utf-8", "replace")
            value_format = "text"
    return {
        **view,
        "kind": "artifact" if page["available"] else "exit",
        "value": value,
        "value_format": value_format,
        "page": page,
    }


def _finite_result_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite number in result")
    return number


def _secret_values(config: Config, task: Task) -> tuple[bytes, ...]:
    """Values to mask in what a job wrote: its own secrets and the reader's.

    The runner masks a finished job's logs on disk. A running job's logs, and
    logs written before masking existed, are masked as they are read.
    """
    environment = dict(os.environ)
    path = launch_input_path(task)
    value = read_launch_input(config, task)
    if path is not None and value is not None:
        environment.update(secret_environment(path, value)[0])
    return secret_values(environment)


def logs(
    config: Config,
    task_id: int,
    job_id: str | None = None,
    *,
    attempt: int | None = None,
) -> str:
    try:
        observed = _observe(config, task_id, job_id, attempt)
    except _MissingLaunch:
        return _archived_log(
            config, task_id, job_id, attempt, -MAX_LOG_BYTES, MAX_LOG_BYTES, "text"
        ).page["text"]
    task, view = observed.task, observed.job
    page, _ = _read_artifact(config, task, view, "log", -MAX_LOG_BYTES, MAX_LOG_BYTES)
    text = page["text"]
    if attempt is None and not view["attempt_count"]:
        # A direct launch can write to its declared path without allocating an
        # attempt. The bounded read refuses the mutable aliases managed launches
        # publish, including an alias created after the observation above.
        declared = (read_launch_input(config, task) or {}).get("log_path")
        if (
            isinstance(declared, str)
            and declared
            and owns_path(config, task, Path(declared))
        ):
            raw = read_bounded(Path(declared), MAX_LOG_BYTES)
            if raw:
                text = mask_secret_values(raw, _secret_values(config, task)).decode(
                    "utf-8", "replace"
                )
    secrets = _secret_values(config, task)
    # Pueue's wrapper capture belongs only to the current queue invocation.
    wrapper = (
        pueue.log(task.task_id) if attempt is None and task.status != "Archived" else ""
    )
    wrapper = mask_secret_values(wrapper.encode(), secrets).decode("utf-8", "replace")
    if wrapper.strip():
        text = f"{text}\n[wrapper]\n{wrapper}" if text else wrapper
    return text


# Lines that say why a build or test command failed: nextest's per-test
# verdicts, compiler errors, panics, the runner's own refusals and the devkit
# history pointer ("recorded as run N; details: xtask history failures N").
FAILURE_EXCERPT_LINES = 12
FAILURE_TAIL_LINES = 8


def failure_excerpt(
    config: Config, task: Task, *, observed: Mapping[str, Any]
) -> list[str]:
    """Read the tail from the same observation that settled the wait."""
    page, _ = _read_artifact(
        config, task, observed, "log", -MAX_LOG_BYTES, MAX_LOG_BYTES
    )
    return failure_lines(page["text"])


def failure_lines(text: str) -> list[str]:
    lines = text.splitlines()
    tail = lines[-FAILURE_TAIL_LINES:]
    matched: list[str] = []
    pointer = []
    for index, line in enumerate(lines[: len(lines) - len(tail)]):
        if RUN_POINTER.search(line):
            pointer = [line]
        elif FAILURE_LINE.search(line):
            matched.append(line)
            # A panic's message is the line after its location.
            if "panicked at " in line and index + 1 < len(lines) - len(tail):
                matched.append(lines[index + 1])
    if any(RUN_POINTER.search(line) for line in tail):
        pointer = []
    room = FAILURE_EXCERPT_LINES - len(tail) - len(pointer)
    if len(matched) > room:
        matched = matched[: room - 1] + [
            f"... {len(matched) - room + 1} failure line(s) omitted"
        ]
    return [*matched, *pointer, *tail]


def unfinished_attempt(config: Config, task: Task) -> bool:
    """Whether the latest allocated invocation has no outcome yet.

    A previous successful attempt with an outcome is not an active start; a
    wrapper that has allocated an attempt without finishing one is.
    """
    document = read_launch_input(config, task) or {}
    if not document.get("log_path"):
        return False
    records = artifacts.attempts(document)
    if not records:
        return False
    outcome = records[-1]["artifacts"].get("outcome")
    return not (isinstance(outcome, str) and Path(outcome).exists())


def wait(
    task_id: int,
    *,
    timeout_seconds: float | None = None,
    job_id: str | None = None,
    config: Config | None = None,
    attempt: int | None = None,
) -> dict[str, Any]:
    """Wait on a job, or require the completion of one allocated invocation."""
    return observe_wait(
        task_id,
        timeout_seconds=timeout_seconds,
        job_id=job_id,
        config=config,
        attempt=attempt,
    ).job


def observe_wait(
    task_id: int,
    *,
    timeout_seconds: float | None = None,
    job_id: str | None = None,
    config: Config | None = None,
    attempt: int | None = None,
    report: Callable[[Mapping[str, Any]], None] | None = None,
    interval_seconds: float = WAIT_REPORT_SECONDS,
) -> JobObservation:
    """Keep the queue row and attempt detail together for follow-up artifact reads.

    With `report`, the wait is sliced into `interval_seconds` and `report`
    receives the job's current view after each slice it is still unfinished.
    """
    if attempt is not None and (attempt < 1 or not job_id or config is None):
        raise JobError("waiting for an attempt requires a positive attempt and job id")

    def observe(previous_attempt: int | None = None) -> JobObservation:
        if config is None:
            task = task_by_id(task_id, job_id)
            return JobObservation(task, job_view(task))
        observed = _observe(
            config, task_id, job_id, attempt, previous_attempt=previous_attempt
        )
        view = observed.job
        if (attempt is not None or previous_attempt) and view["phase"] == "unknown":
            raise JobError(
                f"job {job_id} attempt {view['attempt']} has no terminal result "
                "and is no longer observable"
            )
        if not view["terminal"] and not view["queue_present"]:
            raise JobError(f"job {job_id} has no terminal result")
        return observed

    observation = observe()
    view = observation.job
    if view["terminal"]:
        return observation
    job_id = view["job_id"]
    previous_attempt = view.get("attempt") if attempt is None else None
    wait_error = None
    remaining = timeout_seconds
    while True:
        slice_seconds = (
            interval_seconds
            if remaining is None
            else min(interval_seconds, remaining)
            if report is not None
            else remaining
        )
        try:
            pueue.wait_for_completion(task_id, timeout_seconds=slice_seconds)
        except PueueTimeout as error:
            if remaining is not None:
                remaining -= slice_seconds
            if remaining is not None and (report is None or remaining <= 0):
                wait_error = error
                break
            current = observe(previous_attempt)
            if current.job["terminal"]:
                return current
            if attempt is None and not previous_attempt:
                previous_attempt = current.job.get("attempt")
            if report:
                report(current.job)
            continue
        except PueueError as error:
            wait_error = error
        break
    observation = observe(previous_attempt)
    if observation.job["terminal"]:
        return observation
    if isinstance(wait_error, PueueTimeout):
        observation.job["wait_timed_out"] = True
        return observation
    if wait_error is not None:
        raise wait_error
    raise PueueError(
        f"pueue wait returned without a terminal result for task {task_id}"
    )
