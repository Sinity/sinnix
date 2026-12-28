"""Jobs: pueue tasks through agentctl's launch routes, in process.

A job is a pueue task. Detail and output reads project AgentCTL observations
directly. Responses carry every identity the caller needs next: project,
beads, checkout, pueue task id, and a typed next action on refusal.
"""

from __future__ import annotations

import hashlib
import json
import shlex
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

import anyio
from agentctl import job_queries
from agentctl.config import ConfigError
from agentctl.launch import EnqueueUncertain
from agentctl.limits import MAX_AGENT_TIMEOUT_SECONDS
from agentctl.pueue import PueueError
from pydantic import Field

from ..action import (
    Action,
    Example,
    MutationControls,
    RequestControls,
)
from ..contracts import PRINCIPAL, VerbFamily
from ..execution import job_errors, queue_fields
from ..locators import (
    CheckoutLocator,
    JobLocator,
    ProjectLocator,
    bead_ref,
    encode_file_ref,
    job_ref,
    project_ref,
)
from ..redaction import redact
from ..results import ProtocolError, canonical_size
from ..schemas import GatewayModel

if TYPE_CHECKING:
    from ..runtime import Runtime

# ------------------------------------------------------------------ views


class JobState(GatewayModel):
    waiting_for: str | None = None
    phase: str | None = None
    terminal: bool | None = None
    exit_code: int | None = None
    dependencies: list[int] | None = None


class JobBinding(GatewayModel):
    """The beads, run and worker a task was queued for, from its launch input."""

    beads: list[str] = Field(default_factory=list)
    bead_refs: list[str] = Field(default_factory=list)
    run_id: str | None = None
    remote_run_id: str | None = None
    actor: str | None = None
    worker_id: str | None = None
    execution: str | None = None
    requested: dict[str, Any] | None = None
    attempt: int | None = None


class JobView(GatewayModel):
    ref: str
    task_id: int
    job_id: str | None = Field(
        default=None,
        description="The job's own name. Include it with the task ID to check "
        "that the response names the expected job.",
    )
    label: str | None = None
    kind: str | None = None
    project_id: str | None = None
    project_ref: str | None = None
    operation: str | None = None
    group: str | None = None
    checkout_path: str | None = None
    checkout_ref: str | None = None
    state: JobState = Field(default_factory=JobState)
    attempt: int | None = None
    artifacts: dict[str, Any] = Field(default_factory=dict)
    attempts: list[dict[str, Any]] = Field(default_factory=list)
    attempt_count: int | None = None
    next_attempt_offset: int | None = None
    queue_present: bool | None = None
    attempt_outcome: dict[str, Any] | None = None
    cancellation: dict[str, Any] | None = Field(
        default=None,
        description="Recorded cancellation request, distinct from its execution outcome.",
    )
    enqueued_at: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    binding: JobBinding | None = None
    next_actions: list[str] = Field(default_factory=list)


# A queue entry's command is a one-line summary for telling slots apart; the
# full argv stays in the job's launch input (jobs.get).
_COMMAND_SUMMARY_CHARS = 240


class QueueEntry(GatewayModel):
    """One job holding or awaiting a slot in its group."""

    ref: str
    task_id: int
    job_id: str | None = None
    label: str | None = None
    project: str | None = None
    project_root: str | None = None
    working_directory: str | None = None
    priority: int = 0
    phase: str | None = None
    admission_wait: str | None = None
    command: str | None = Field(
        default=None, description="The job's argv as one redacted line."
    )
    since: str | None = Field(
        default=None, description="When it started (running) or was queued."
    )
    seconds: int | None = Field(
        default=None, description="How long it has been running or waiting."
    )
    dependencies: list[int] = Field(default_factory=list)


class QueueState(GatewayModel):
    """One pueue group's occupancy: who holds each slot and who waits."""

    group: str
    known: bool = Field(description="False when pueue has no such group.")
    status: str | None = Field(default=None, description="Running or Paused.")
    parallel: int | None = None
    running: list[QueueEntry] = Field(default_factory=list)
    running_count: int = 0
    queued: list[QueueEntry] = Field(default_factory=list)
    queued_count: int = 0
    held_count: int = Field(default=0, description="Stashed or paused jobs.")
    oldest_queued_seconds: int | None = None


class JobQueue(QueueState):
    """Where one unfinished job stands in its group."""

    reason: str | None = None

    position: int | None = Field(
        default=None, description="1-based place among the group's queued jobs."
    )
    ahead: list[int] = Field(default_factory=list)
    waiting_for: list[int] = Field(
        default_factory=list, description="Unfinished dependencies it waits on."
    )
    occupied_by: list[QueueEntry] = Field(
        default_factory=list,
        description="The running jobs holding the slots a queued job needs.",
    )


def _command(argv: Any) -> str | None:
    if not isinstance(argv, list) or not argv:
        return None
    line = redact(shlex.join(str(word) for word in argv))
    if len(line) <= _COMMAND_SUMMARY_CHARS:
        return line
    return line[: _COMMAND_SUMMARY_CHARS - 1] + "…"


def _entry(raw: Mapping[str, Any]) -> QueueEntry:
    task_id = int(raw["task_id"])
    return QueueEntry(
        ref=job_ref(task_id),
        task_id=task_id,
        job_id=raw.get("job_id"),
        label=raw.get("label"),
        project=raw.get("project"),
        project_root=raw.get("project_root"),
        working_directory=raw.get("working_directory"),
        priority=int(raw.get("priority") or 0),
        phase=raw.get("phase"),
        admission_wait=raw.get("admission_wait"),
        command=_command(raw.get("argv")),
        since=raw.get("since"),
        seconds=raw.get("seconds"),
        dependencies=[int(item) for item in raw.get("dependencies") or []],
    )


def _queue_fields(raw: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "group": str(raw.get("group") or ""),
        "known": bool(raw.get("known")),
        "status": raw.get("status"),
        "parallel": raw.get("parallel"),
        "running": [_entry(row) for row in raw.get("running") or []],
        "running_count": int(raw.get("running_count") or 0),
        "queued": [_entry(row) for row in raw.get("queued") or []],
        "queued_count": int(raw.get("queued_count") or 0),
        "held_count": int(raw.get("held_count") or 0),
        "oldest_queued_seconds": raw.get("oldest_queued_seconds"),
    }


def _job_queue(payload: Mapping[str, Any]) -> JobQueue | None:
    """The owner's queue state for an unfinished job, or None when terminal."""
    raw = payload.get("queue")
    if not isinstance(raw, Mapping):
        return None
    return JobQueue(
        **_queue_fields(raw),
        reason=raw.get("reason"),
        position=raw.get("position"),
        ahead=[int(item) for item in raw.get("ahead") or []],
        waiting_for=[int(item) for item in raw.get("waiting_for") or []],
        occupied_by=[_entry(row) for row in raw.get("occupied_by") or []],
    )


Progress = Literal["terminal", "running", "queued"]


def _progress(view: JobView) -> Progress:
    """What a caller should do next: read the result, keep waiting, or both."""
    if view.state.terminal:
        return "terminal"
    return "running" if view.state.phase in {"running", "paused"} else "queued"


def _binding(payload: Mapping[str, Any], project_id: str | None) -> JobBinding | None:
    """What the task was queued for, as agentctl recorded it in the launch input."""
    raw = payload.get("binding") if isinstance(payload.get("binding"), Mapping) else {}
    beads = [str(bead) for bead in raw.get("beads") or []]
    run_id = raw.get("run_id")
    if (
        not beads
        and not run_id
        and not raw.get("actor")
        and not raw.get("remote_run_id")
    ):
        return None
    return JobBinding(
        beads=beads,
        bead_refs=[bead_ref(project_id, bead) for bead in beads] if project_id else [],
        run_id=str(run_id) if run_id else None,
        remote_run_id=raw.get("remote_run_id"),
        actor=raw.get("actor"),
        worker_id=str(raw["worker"]) if raw.get("worker") else None,
        execution=raw.get("execution"),
        requested=raw.get("requested"),
        attempt=raw.get("attempt"),
    )


def _job_view(payload: Mapping[str, Any]) -> JobView:
    # Lists, launches and waits still use the nested observation.
    state, checkout = payload.get("state"), payload.get("checkout")
    return JobView(
        **_job_fields(
            payload,
            state=state if isinstance(state, Mapping) else {},
            project_id=payload.get("project_id"),
            path=(checkout.get("path") or None)
            if isinstance(checkout, Mapping)
            else None,
        )
    )


def _job_fields(
    payload: Mapping[str, Any],
    *,
    state: Mapping[str, Any],
    project_id: str | None,
    path: str | None,
) -> dict[str, Any]:
    """Only fields in the public job view cross the owner boundary."""
    try:
        task_id = int(payload["task_id"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ProtocolError("owner_failed", "job owner omitted the job id") from exc
    terminal = state.get("terminal")
    next_actions = ["jobs.get", "jobs.logs"]
    next_actions.append("jobs.retry" if terminal else "jobs.wait")
    if not terminal:
        next_actions.append("jobs.cancel")
    job_id = payload.get("job_id")
    return dict(
        ref=job_ref(task_id),
        task_id=task_id,
        job_id=str(job_id) if job_id else None,
        label=payload.get("label"),
        kind=payload.get("kind"),
        project_id=project_id,
        project_ref=project_ref(project_id) if project_id else None,
        operation=payload.get("operation"),
        group=payload.get("group"),
        checkout_path=path,
        checkout_ref=encode_file_ref(path) if path else None,
        state=JobState(
            phase=state.get("phase"),
            waiting_for=state.get("waiting_for"),
            terminal=terminal,
            exit_code=state.get("exit_code"),
            dependencies=state.get("dependencies"),
        ),
        **{
            key: payload[key]
            for key in (
                "attempt",
                "artifacts",
                "attempts",
                "attempt_count",
                "next_attempt_offset",
                "queue_present",
            )
            if key in payload
        },
        attempt_outcome=payload.get("outcome"),
        cancellation=payload.get("cancellation"),
        enqueued_at=payload.get("enqueued_at"),
        started_at=payload.get("started_at"),
        ended_at=payload.get("ended_at"),
        binding=_binding(payload, project_id),
        next_actions=next_actions,
    )


def _job(
    operation: Callable[..., dict[str, Any]],
    task_id: int,
    job_id: str | None = None,
    **arguments: Any,
) -> dict[str, Any]:
    """Call one job operation and check both requested IDs."""
    if job_id:
        arguments["job_id"] = job_id
    result = operation(task_id=task_id, **arguments)
    _check_identity(
        result, task_id, job_id, arguments.get("attempt"), operation=operation.__name__
    )
    return result


def _check_identity(
    job: Mapping[str, Any],
    task_id: int,
    job_id: str | None,
    attempt: int | None,
    *,
    page: Mapping[str, Any] | None = None,
    operation: str = "read",
) -> None:
    if str(job.get("task_id")) != str(task_id) or (
        job_id is not None and job.get("job_id") != job_id
    ):
        raise ProtocolError(
            "owner_failed", f"job owner {operation} response names another job"
        )
    if attempt is not None and job.get("attempt") != attempt:
        raise ProtocolError("owner_failed", "job owner returned another attempt")
    if page is not None and (
        page.get("job_id") != job.get("job_id")
        or page.get("attempt") != job.get("attempt")
    ):
        raise ProtocolError(
            "owner_failed", "output does not match the selected job attempt"
        )


# --------------------------------------------------------------- refusals


_NEXT_ACTIONS: tuple[tuple[str, str, str], ...] = (
    ("not a configured project", "not_found", "projects.list"),
)


def _refusal(exc: ProtocolError, identities: Mapping[str, Any]) -> ProtocolError:
    """An owner refusal with the identities the caller has and the action that follows."""
    message = str(exc)
    code = exc.code
    details: dict[str, Any] = {
        **exc.details,
        **{k: v for k, v in identities.items() if v is not None},
    }
    for needle, mapped, next_action in _NEXT_ACTIONS:
        if needle in message:
            code, details["next_action"] = mapped, next_action
            break
    return ProtocolError(
        code, message, details=details, diagnostic_refs=exc.diagnostic_refs
    )


def _launch(
    fn: Callable[..., Any], identities: Mapping[str, Any], **kwargs: Any
) -> Any:
    try:
        result = fn(**kwargs)
        if not isinstance(result.get("task_id"), str) or not result["task_id"]:
            raise ProtocolError(
                "owner_failed", "job owner start response omitted the task ID"
            )
        return result
    except ProtocolError as exc:
        raise _refusal(exc, identities) from exc


def _workspace(
    runtime: Runtime, locator: CheckoutLocator
) -> tuple[str, str | None, str]:
    """``(project_id, absolute worktree path or None for the root, checkout ref)``."""
    resolved = locator.resolve(runtime)
    if resolved.checkout_id is None:
        return resolved.project_id, None, resolved.checkout_ref
    from ..projects import ProjectError

    try:
        # The path is all a job needs; status and content hashing are not.
        row = runtime.projects.checkout_candidate(
            resolved.project_id, resolved.checkout_id
        )
    except ProjectError as exc:
        raise ProtocolError("not_found", str(exc)) from exc
    return resolved.project_id, str(row["path"]), resolved.checkout_ref


# ------------------------------------------------------------------ list


class ListInput(RequestControls):
    project: ProjectLocator | None = Field(
        default=None, description="Only jobs labelled with this project."
    )
    limit: int = Field(default=100, ge=1, le=1_000)
    cursor: str | None = Field(default=None, min_length=1, max_length=512)


class JobPage(GatewayModel):
    jobs: list[JobView]
    limit: int
    total: int | None = None
    truncated: bool
    next_cursor: str | None = None
    snapshot: dict[str, Any] = Field(default_factory=dict)


def _list(runtime: Runtime, inp: ListInput) -> JobPage:
    arguments: dict[str, Any] = {"limit": inp.limit}
    if inp.cursor is not None:
        arguments["cursor"] = inp.cursor
    if inp.project is not None:
        arguments["project_id"] = inp.project.resolve(runtime)
    page = runtime.jobs.list(**arguments)
    rows = page.get("jobs")
    if not isinstance(rows, list) or len(rows) > inp.limit:
        raise ProtocolError("owner_failed", "job owner list response is malformed")
    return JobPage(
        jobs=[_job_view(row) for row in rows],
        limit=inp.limit,
        total=page.get("total"),
        truncated=bool(page.get("truncated")),
        next_cursor=page.get("next_cursor"),
        snapshot=dict(page.get("snapshot") or {}),
    )


# ------------------------------------------------------------------- get


class GetInput(RequestControls):
    target: JobLocator
    attempt: int | None = Field(default=None, ge=1)
    attempt_offset: int = Field(default=0, ge=0)
    attempt_limit: int = Field(default=100, ge=1, le=100)
    projection: Literal["summary", "log", "result"] = "summary"
    offset: int = Field(
        default=0, description="Output byte offset. Negative counts from the end."
    )
    max_bytes: int = Field(default=64_000, ge=1, le=262_144)
    representation: Literal["text", "binary"] = Field(
        default="text",
        description="text decodes the page as UTF-8 and ends it between "
        "characters; binary returns the exact bytes as base64 instead.",
    )


class JobLog(GatewayModel):
    attempt: int | None = None
    path: str | None = None
    size_bytes: int | None = None
    ref: str
    task_id: int
    content: str | None = Field(
        default=None, description="Set for the text representation."
    )
    base64: str | None = Field(
        default=None, description="Set for the binary representation."
    )
    offset: int
    max_bytes: int
    returned_bytes: int
    truncated: bool
    next_offset: int | None = None
    next_actions: list[str] = Field(default_factory=list)


class JobResult(GatewayModel):
    page: dict[str, Any] | None = None
    kind: str | None = Field(default=None, description="exit or artifact.")
    value: Any = None


class JobDetail(JobView):
    projection: Literal["summary", "log", "result"] = "summary"
    queue: JobQueue | None = Field(
        default=None, description="Set while the job is unfinished."
    )
    queue_unavailable: str | None = Field(
        default=None, description="Why the unfinished job's queue could not be read."
    )
    log: JobLog | None = None
    result: JobResult | None = None


def _summary(
    runtime: Runtime,
    task_id: int,
    job_id: str | None,
    **selection: Any,
) -> dict[str, Any]:
    with job_errors():
        job = job_queries.get_job(task_id, runtime.jobs.config, job_id, **selection)
    _check_identity(job, task_id, job_id, selection.get("attempt"))
    return job


def _read_log(
    runtime: Runtime,
    task_id: int,
    job_id: str | None,
    offset: int,
    max_bytes: int,
    representation: str = "text",
    **selection: Any,
) -> tuple[dict[str, Any], JobLog]:
    limit = max_bytes
    while True:
        with job_errors():
            output = job_queries.read_job_artifact(
                runtime.jobs.config,
                task_id,
                job_id,
                offset=offset,
                limit=limit,
                encoding="base64" if representation == "binary" else "text",
                **selection,
            )
        page = output.page
        _check_identity(
            output.job, task_id, job_id, selection.get("attempt"), page=page
        )
        # Escapes and base64 take more room than the log's bytes. A page over
        # the response bound would be stored and lose its place in the log, so
        # read a shorter one. An eighth is left for the job around it.
        size = canonical_size(page)
        bound = runtime.config.max_result_bytes * 7 // 8
        if size <= bound or page["returned_bytes"] <= 4:
            break
        offset = page["offset"]
        limit = max(4, min(limit // 2, page["returned_bytes"] * bound // size))
        selection["attempt"] = page["attempt"] or selection.get("attempt")
    return output.job, JobLog(
        ref=job_ref(task_id),
        task_id=task_id,
        content=page.get("text"),
        offset=page["offset"],
        max_bytes=max_bytes,
        returned_bytes=page["returned_bytes"],
        truncated=page["next_offset"] is not None,
        next_offset=page["next_offset"],
        attempt=page["attempt"],
        path=page.get("path"),
        size_bytes=page.get("size_bytes"),
        base64=page.get("base64"),
        next_actions=["jobs.get", "jobs.logs"],
    )


def _get(runtime: Runtime, inp: GetInput) -> JobDetail:
    task_id, _, job_id = inp.target.resolve()
    selection = {
        "attempt": inp.attempt,
        "attempt_offset": inp.attempt_offset,
        "attempt_limit": inp.attempt_limit,
    }
    log = result = None
    if inp.projection == "log":
        job, log = _read_log(
            runtime,
            task_id,
            job_id,
            inp.offset,
            inp.max_bytes,
            inp.representation,
            **selection,
        )
    elif inp.projection == "result":
        with job_errors():
            job = job_queries.result(
                runtime.jobs.config,
                task_id,
                job_id,
                offset=inp.offset,
                limit=inp.max_bytes,
                encoding="base64" if inp.representation == "binary" else "text",
                **selection,
            )
            page = job["page"]
        _check_identity(job, task_id, job_id, inp.attempt, page=page)
        result = JobResult(
            kind=job["kind"],
            value=job["value"],
            page={
                key: page[key]
                for key in (
                    "job_id",
                    "attempt",
                    "artifact",
                    "path",
                    "available",
                    "offset",
                    "size_bytes",
                    "returned_bytes",
                    "next_offset",
                    "complete",
                    "text",
                    "base64",
                )
                # A complete page's text is the value already.
                if key in page and not (key == "text" and job["value"] is not None)
            },
        )
    else:
        job = _summary(runtime, task_id, job_id, **selection)
    with job_errors():
        queue = queue_fields(runtime.jobs.config, job)
    return JobDetail(
        **_job_fields(
            job, state=job, project_id=job.get("project"), path=job.get("path") or None
        ),
        projection=inp.projection,
        queue=_job_queue(queue),
        queue_unavailable=queue.get("queue_unavailable"),
        log=log,
        result=result,
    )


class LogsInput(RequestControls):
    target: JobLocator
    attempt: int | None = Field(default=None, ge=1)
    offset: int = Field(
        default=0, description="Log byte offset. Negative counts from the end."
    )
    max_bytes: int = Field(default=64_000, ge=1, le=262_144)
    representation: Literal["text", "binary"] = Field(
        default="text",
        description="text decodes the page as UTF-8 and ends it between "
        "characters; binary returns the exact bytes as base64 instead.",
    )


def _logs(runtime: Runtime, inp: LogsInput) -> JobLog:
    task_id, _, job_id = inp.target.resolve()
    _, log = _read_log(
        runtime,
        task_id,
        job_id,
        inp.offset,
        inp.max_bytes,
        inp.representation,
        attempt=inp.attempt,
    )
    return log


# ------------------------------------------------------------------ wait


class JobWaitInput(RequestControls):
    target: JobLocator
    attempt: int | None = Field(
        default=None,
        ge=1,
        description="Require this allocated invocation's result. Set target.job_id.",
    )
    timeout_seconds: int = Field(default=30, ge=1, le=300)
    output_offset: int | None = Field(
        default=None,
        description="Return the log from this byte offset. Negative counts from the end. "
        "Use output.next_offset to resume at the absolute position.",
    )
    max_output_bytes: int = Field(default=64_000, ge=1, le=262_144)


class JobWait(GatewayModel):
    ref: str
    task_id: int
    outcome: Progress = Field(
        description="terminal, or the job is still running or queued; a "
        "running or queued answer is a continuation, not a failure."
    )
    job: JobView
    queue: JobQueue | None = Field(
        default=None,
        description="Set while unfinished: the group's occupancy and this "
        "job's place in it.",
    )
    queue_unavailable: str | None = None
    output: JobLog | None = None
    detail: str | None = None
    next_actions: list[str] = Field(default_factory=list)


async def _wait(runtime: Runtime, inp: JobWaitInput) -> JobWait:
    """Block on pueue in a worker thread; a cancelled MCP request abandons it."""
    task_id, _, job_id = inp.target.resolve()
    raw = await anyio.to_thread.run_sync(
        lambda: _job(
            runtime.jobs.wait,
            task_id,
            job_id,
            timeout_seconds=inp.timeout_seconds,
            **({"attempt": inp.attempt} if inp.attempt is not None else {}),
        ),
        abandon_on_cancel=True,
    )
    view = _job_view(raw)
    outcome = _progress(view)
    output = None
    if inp.output_offset is not None and view.attempt != 0:
        output = await anyio.to_thread.run_sync(
            _logs,
            runtime,
            LogsInput(
                target=JobLocator(task_id=view.task_id, job_id=view.job_id),
                attempt=view.attempt,
                offset=inp.output_offset,
                max_bytes=inp.max_output_bytes,
            ),
            abandon_on_cancel=True,
        )
        if outcome != "terminal" and output.next_offset is None:
            # Caught up with a job that is still writing: the next poll
            # resumes where this one ended, not from the start.
            output.next_offset = output.offset + output.returned_bytes
    return JobWait(
        ref=view.ref,
        task_id=view.task_id,
        outcome=outcome,
        job=view,
        queue=_job_queue(raw),
        queue_unavailable=raw.get("queue_unavailable"),
        output=output,
        detail=raw.get("detail"),
        next_actions=(
            ["jobs.get", "jobs.logs"]
            if outcome == "terminal"
            else ["jobs.wait", "jobs.queues", "jobs.cancel"]
        ),
    )


# ---------------------------------------------------------------- queues


class QueuesInput(RequestControls):
    groups: list[str] | None = Field(
        default=None,
        max_length=64,
        description="Only these pueue groups; omitted, every group pueue has.",
    )


class QueuePage(GatewayModel):
    queues: list[QueueState]
    next_actions: list[str] = Field(default_factory=list)


def _queues(runtime: Runtime, inp: QueuesInput) -> QueuePage:
    arguments: dict[str, Any] = {}
    if inp.groups is not None:
        if any(not group or len(group) > 128 for group in inp.groups):
            raise ProtocolError(
                "invalid_request", "group names must be 1-128 characters"
            )
        arguments["groups"] = list(inp.groups)
    page = runtime.jobs.queues(**arguments)
    rows = page.get("queues")
    if not isinstance(rows, list):
        raise ProtocolError("owner_failed", "job owner queue response is malformed")
    return QueuePage(
        queues=[QueueState(**_queue_fields(row)) for row in rows],
        next_actions=["jobs.get", "jobs.wait", "jobs.cancel"],
    )


# ---------------------------------------------------------------- cancel


class CancelInput(MutationControls):
    target: JobLocator
    reason: str | None = Field(
        default=None,
        max_length=4096,
        description="Reason retained by the job owner with the requester identity.",
    )
    expected_phase: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="Refuse unless the job is still in this phase (queued, running, ...).",
    )


class CancelResult(GatewayModel):
    ref: str
    task_id: int
    previous_phase: str | None = None
    job: JobView
    cancel_requested: bool
    already_terminal: bool
    cancelled: str | None = Field(
        default=None,
        description="The owner's cancellation state, such as stopped, removed, terminal, failed or unresolved.",
    )
    unit: str | None = None
    next_actions: list[str] = Field(default_factory=list)


def _cancel(runtime: Runtime, inp: CancelInput) -> CancelResult:
    task_id, ref, job_id = inp.target.resolve()
    expected = inp.expected_phase
    if inp.preconditions:
        if set(inp.preconditions) - {"expected_phase"}:
            raise ProtocolError(
                "invalid_request", "job preconditions are not recognized"
            )
        expected = expected or inp.preconditions.get("expected_phase")
    previous_phase = _summary(runtime, task_id, job_id).get("phase")
    if expected is not None and previous_phase != expected:
        raise ProtocolError(
            "precondition_failed",
            "job phase no longer matches",
            details={
                "ref": ref,
                "expected_phase": expected,
                "phase": previous_phase,
            },
        )
    raw = _job(
        runtime.jobs.cancel,
        task_id,
        job_id,
        actor=f"gateway:{PRINCIPAL}",
        reason=inp.reason,
    )
    if not isinstance(raw.get("cancel_requested"), bool):
        raise ProtocolError(
            "owner_failed",
            "job owner cancel response does not prove cancellation truth",
        )
    owner_state = raw.get("cancellation_state")
    cancelled_view = _job_view(raw)
    return CancelResult(
        ref=cancelled_view.ref,
        task_id=cancelled_view.task_id,
        previous_phase=previous_phase,
        job=cancelled_view,
        cancel_requested=raw["cancel_requested"],
        already_terminal=bool(raw.get("already_terminal")),
        cancelled=raw.get("cancelled") or owner_state,
        unit=raw.get("unit"),
        next_actions=["jobs.get", "jobs.logs", "jobs.retry"],
    )


class RetryInput(MutationControls):
    target: JobLocator


def _retry(runtime: Runtime, inp: RetryInput) -> JobView:
    task_id, _, job_id = inp.target.resolve()
    return _job_view(_job(runtime.jobs.retry, task_id, job_id))


class CleanInput(MutationControls):
    target: JobLocator


class CleanResult(GatewayModel):
    ref: str
    task_id: int
    cleaned: bool
    removed: list[str] = Field(
        default_factory=list,
        description="Queue entries removed; retained attempt artifacts remain readable.",
    )
    next_actions: list[str] = Field(default_factory=list)


def _clean(runtime: Runtime, inp: CleanInput) -> CleanResult:
    task_id, _, job_id = inp.target.resolve()
    raw = _job(runtime.jobs.clean, task_id, job_id)
    cleaned_id = int(raw.get("task_id", task_id))
    return CleanResult(
        ref=job_ref(cleaned_id),
        task_id=cleaned_id,
        cleaned=bool(raw.get("cleaned")),
        removed=[str(path) for path in raw.get("removed") or []],
        next_actions=["jobs.list"],
    )


# ------------------------------------------------------------------- run


class OperationRunInput(MutationControls):
    checkout: CheckoutLocator = Field(
        description="The project (its configured root) or one of its worktrees."
    )
    operation: str = Field(
        min_length=1, max_length=128, description="A declared operation name."
    )
    operation_args: list[str] = Field(
        default_factory=list,
        max_length=32,
        description="Validated positional arguments accepted by the declared operation.",
    )


def _run_operation(runtime: Runtime, inp: OperationRunInput) -> JobView:
    project_id, workspace, _ = _workspace(runtime, inp.checkout)
    result = _launch(
        runtime.jobs.start,
        {"project": project_id, "operation": inp.operation, "checkout": workspace},
        project_id=project_id,
        operation=inp.operation,
        **({"workspace_id": workspace} if workspace is not None else {}),
        parameters={"argv": inp.operation_args} if inp.operation_args else {},
        idempotency_key=runtime.launch_idempotency_key(
            "operations.run", inp.idempotency_key
        ),
    )
    return _job_view(result)


class ShellRunInput(MutationControls):
    checkout: CheckoutLocator
    argv: list[str] = Field(min_length=1, max_length=128)
    cwd: str = Field(
        default=".",
        min_length=1,
        max_length=4_096,
        description="Relative to the checkout; may not leave it.",
    )
    timeout_seconds: int | None = Field(
        default=None,
        ge=1,
        le=MAX_AGENT_TIMEOUT_SECONDS,
        description="Optional runtime ceiling; omitted, only the week-long worker watchdog applies.",
    )
    wait: bool = False
    wait_timeout_seconds: int = Field(default=5, ge=1, le=30)
    max_output_bytes: int = Field(default=64_000, ge=1, le=262_144)


class ShellRunResult(JobView):
    outcome: Progress = Field(
        default="queued",
        description="terminal, or still running or queued; running and queued "
        "carry a continuation to pass to jobs.wait.",
    )
    queue: JobQueue | None = Field(
        default=None, description="Set while unfinished: the pool's occupancy."
    )
    queue_unavailable: str | None = None
    output: JobLog | None = None
    continuation: JobLocator | None = None


def _shell_request_digest(inp: ShellRunInput) -> str:
    return hashlib.sha256(
        json.dumps(
            inp.model_dump(mode="json", exclude={"request_id"}),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def _start_shell(runtime: Runtime, inp: ShellRunInput) -> dict[str, Any]:
    project_id, workspace, _ = _workspace(runtime, inp.checkout)
    if any(not argument for argument in inp.argv):
        raise ProtocolError("invalid_request", "argv entries must be non-empty")
    return _launch(
        runtime.jobs.shell_start,
        {"project": project_id, "checkout": workspace},
        project_id=project_id,
        checkout_id=workspace or "default",
        argv=inp.argv,
        cwd=inp.cwd,
        timeout_seconds=inp.timeout_seconds,
        idempotency_key=runtime.launch_idempotency_key(
            "shell.run", inp.idempotency_key
        ),
        request_digest=_shell_request_digest(inp),
    )


def _shell_result(result: Mapping[str, Any]) -> ShellRunResult:
    view = _job_view(result)
    return ShellRunResult(
        **view.model_dump(),
        outcome=_progress(view),
        queue=_job_queue(result),
        queue_unavailable=result.get("queue_unavailable"),
        continuation=None
        if view.state.terminal
        else JobLocator(task_id=view.task_id, job_id=view.job_id),
    )


async def _run_shell(runtime: Runtime, inp: ShellRunInput) -> ShellRunResult:
    # Resolving the checkout and enqueueing the job run subprocesses; on the
    # event loop they would stall every other call the server is handling.
    result = await anyio.to_thread.run_sync(_start_shell, runtime, inp)
    view = _job_view(result)
    if not inp.wait:
        return _shell_result(result)
    target = JobLocator(task_id=view.task_id, job_id=view.job_id)
    waited = await _wait(
        runtime,
        JobWaitInput(
            target=target,
            timeout_seconds=inp.wait_timeout_seconds,
            output_offset=0,
            max_output_bytes=inp.max_output_bytes,
        ),
    )
    view = waited.job
    return ShellRunResult(
        **view.model_dump(),
        outcome=waited.outcome,
        queue=waited.queue,
        queue_unavailable=waited.queue_unavailable,
        output=waited.output,
        continuation=(
            None
            if waited.outcome == "terminal"
            else JobLocator(task_id=view.task_id, job_id=view.job_id)
        ),
    )


# -------------------------------------------------------------- recovery


# Actions whose effect is one AgentCTL launch under Runtime.launch_idempotency_key.
KEYED_LAUNCHES = frozenset({"operations.run", "shell.run"})

LaunchEvidence = Literal[
    "matched", "missing", "unacknowledged", "conflicting", "unavailable"
]


def launch_evidence(
    runtime: Runtime, action: str, idempotency_key: str, claimed_at: float
) -> tuple[LaunchEvidence, JobView | None]:
    """What AgentCTL retains for one interrupted call's launch; never submits.

    The launch key derives from the principal, action and caller key, so the
    owner answers for that one job. A launch submitted before this call
    claimed its key belongs to an earlier request (the audit store can be
    reset or restored while AgentCTL's records remain), so it is a conflict.
    """
    try:
        job = runtime.jobs.reconcile_start(
            runtime.launch_idempotency_key(action, idempotency_key)
        )
        if job is None:
            return "missing", None
        view = _job_view(job)
        # AgentCTL records submission in whole seconds, rounded down.
        launched_at = datetime.fromisoformat(job["launched_at"]).timestamp()
    except EnqueueUncertain:
        return "unacknowledged", None
    except (PueueError, ConfigError, OSError):
        return "unavailable", None
    except (
        job_queries.JobError,
        ProtocolError,
        KeyError,
        TypeError,
        ValueError,
    ):
        return "conflicting", None
    if view.job_id is None or launched_at <= claimed_at - 1:
        return "conflicting", None
    return "matched", view


# --------------------------------------------------------------- actions


_JOB = "sinnix://jobs/41"

ACTIONS: tuple[Action, ...] = (
    Action(
        name="jobs.list",
        family=VerbFamily.QUERY,
        owner="systemd-jobs",
        summary="List queued jobs (pueue tasks) newest first, optionally for one project.",
        Input=ListInput,
        Output=JobPage,
        handler=_list,
        examples=(
            Example(title="Newest 20 jobs", input={"limit": 20}),
            Example(
                title="One project's jobs", input={"project": {"project": "sinnix"}}
            ),
        ),
    ),
    Action(
        name="jobs.get",
        family=VerbFamily.GET,
        owner="systemd-jobs",
        summary="One job's state and bead binding, with its log range or typed result on request.",
        Input=GetInput,
        Output=JobDetail,
        handler=_get,
        examples=(
            Example(title="Job summary", input={"target": {"task_id": 41}}),
            Example(
                title="Typed result",
                input={"target": {"ref": _JOB}, "projection": "result"},
            ),
        ),
    ),
    Action(
        name="jobs.logs",
        family=VerbFamily.GET,
        owner="systemd-jobs",
        summary="A byte range of a job's bounded log (workload output, then the wrapper's stderr).",
        Input=LogsInput,
        Output=JobLog,
        handler=_logs,
        examples=(
            Example(title="First 64 KB of a log", input={"target": {"task_id": 41}}),
            Example(
                title="Continue from an offset",
                input={"target": {"ref": _JOB}, "offset": 64_000, "max_bytes": 64_000},
            ),
        ),
    ),
    Action(
        name="jobs.wait",
        remote_wait_field="timeout_seconds",
        progress_field="outcome",
        family=VerbFamily.WAIT,
        owner="systemd-jobs",
        summary="Block until one job reaches a terminal phase or the bounded timeout passes.",
        Input=JobWaitInput,
        Output=JobWait,
        handler=_wait,
        documentation="outcome is terminal, running or queued; running and queued are continuations, never failures, and carry queue: the group's occupancy and the job's place in it. Pass output_offset (the previous output.next_offset) to receive only new log bytes. The wait runs in a worker thread; cancelling the MCP request abandons it without stopping the job. Pass the job_id returned by start alongside the task ID to check that the response names the expected job.",
        examples=(
            Example(
                title="Wait a minute",
                input={"target": {"task_id": 41}, "timeout_seconds": 60},
            ),
            Example(
                title="Continue a shell's output",
                input={
                    "target": {
                        "task_id": 41,
                        "job_id": "sinnix-shell-3f9a21c8",
                    },
                    "timeout_seconds": 20,
                    "output_offset": 4_096,
                },
            ),
            Example(
                title="Wait on the job, not the queue position",
                input={
                    "target": {
                        "task_id": 41,
                        "job_id": "sinnix-check-3f9a21c8",
                    },
                    "timeout_seconds": 60,
                },
            ),
        ),
    ),
    Action(
        name="jobs.queues",
        family=VerbFamily.QUERY,
        owner="systemd-jobs",
        summary="Each pueue group's width, the jobs holding its slots and for how long, and what waits.",
        Input=QueuesInput,
        Output=QueuePage,
        handler=_queues,
        documentation="disposable and codex are the shell.run pools. Reads only unfinished tasks, so it stays cheap however long the queue history is.",
        examples=(
            Example(title="Every group", input={}),
            Example(
                title="The shell pools",
                input={"groups": ["disposable", "codex"]},
            ),
        ),
    ),
    Action(
        name="jobs.cancel",
        family=VerbFamily.OPERATE,
        owner="systemd-jobs",
        summary="Cancel one job through its queue and systemd owner.",
        Input=CancelInput,
        Output=CancelResult,
        handler=_cancel,
        supports_precondition=True,
        documentation="Pass expected_phase to refuse when the job already moved on. The owner retains reason with the gateway caller label before stopping the job. The response returns the stopped systemd unit and the resulting job state.",
        examples=(
            Example(
                title="Cancel a running job",
                input={
                    "target": {"task_id": 41},
                    "expected_phase": "running",
                    "idempotency_key": "cancel-41",
                },
            ),
        ),
    ),
    Action(
        name="jobs.retry",
        family=VerbFamily.OPERATE,
        owner="systemd-jobs",
        summary="Re-run a terminal job in place with the same launch input and id (pueue restart).",
        Input=RetryInput,
        Output=JobView,
        handler=_retry,
        examples=(
            Example(
                title="Retry job 41",
                input={"target": {"task_id": 41}, "idempotency_key": "retry-41"},
            ),
        ),
    ),
    Action(
        name="jobs.clean",
        family=VerbFamily.OPERATE,
        owner="systemd-jobs",
        summary="Remove one terminal job from the queue while retaining its launch input and attempt artifacts.",
        Input=CleanInput,
        Output=CleanResult,
        handler=_clean,
        documentation="Refused while the job is still queued or running; cancel it first.",
        examples=(
            Example(
                title="Clean job 41",
                input={"target": {"task_id": 41}, "idempotency_key": "clean-41"},
            ),
        ),
    ),
    Action(
        name="operations.run",
        family=VerbFamily.RUN,
        owner="systemd-jobs",
        summary="Queue one project-declared operation in its declared pool on the root or a worktree.",
        Input=OperationRunInput,
        Output=JobView,
        handler=_run_operation,
        examples=(
            Example(
                title="Run sinnix check",
                input={
                    "checkout": {"project": "sinnix"},
                    "operation": "check",
                    "idempotency_key": "check-1",
                },
            ),
            Example(
                title="Run on a worktree",
                input={
                    "checkout": {
                        "path": "/mnt/nvme-1tb/development/worktree/sinnix-example"
                    },
                    "operation": "lint",
                    "idempotency_key": "lint-worktree-1",
                },
            ),
        ),
    ),
    Action(
        name="shell.run",
        progress_field="outcome",
        family=VerbFamily.RUN,
        owner="systemd-jobs",
        summary="Run a background command without opening a graphical terminal, in a checkout's declared environment.",
        Input=ShellRunInput,
        Output=ShellRunResult,
        handler=_run_shell,
        documentation="cwd is confined to the checkout. A directly launched agent CLI session (argv[0] claude, codex or pi, not --version/--help) runs in the independent codex pool; direct agentctl start, ls, peek, agent identify and job list/get commands use the same independent pool without Nix. Other commands, including compound scripts, run in the disposable pool, which pressure relief may kill. Start agent sessions inside scripts with agents.start or a declared operation. Default execution is asynchronous. wait=true waits up to wait_timeout_seconds (default 5, maximum 30) and returns output; outcome running or queued is a continuation with queue occupancy, never a failure: pass continuation and output.next_offset to jobs.wait. timeout_seconds is an optional kill ceiling; omitted, the job runs until it finishes or the week-long worker watchdog ends it.",
        examples=(
            Example(
                title="git status in sinnix",
                input={
                    "checkout": {"project": "sinnix"},
                    "argv": ["git", "status", "--short"],
                    "wait": True,
                    "idempotency_key": "status-1",
                },
            ),
            Example(
                title="A long agent run",
                input={
                    "checkout": {"project": "sinnix"},
                    "argv": ["claude", "-p", "Summarize docs/agent-gateway.md"],
                    "idempotency_key": "summary-1",
                },
            ),
        ),
    ),
)
