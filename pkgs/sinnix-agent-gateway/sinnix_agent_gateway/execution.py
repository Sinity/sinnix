"""The gateway's job owner: agentctl's native launch and job routes, called in process.

A job is a pueue task. Direct adapter calls return owner mappings and raise
typed owner errors.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Mapping

from agentctl import job_queries, launch, retention
from agentctl.config import Config, ConfigError, load_config, resolve_project
from agentctl.limits import MAX_AGENT_TIMEOUT_SECONDS
from agentctl.projects import ProjectConfigError
from agentctl.pueue import PueueError

from . import shell_pools
from .calllog import run_binding
from .results import ProtocolError
from .schemas import ErrorCode

OWNER = "systemd-jobs"
JOB_LIST_ORDERING = "created_at_desc_task_id_desc"
DEFAULT_CHECKOUT = "default"
SHELL_OPERATION = "shell"
MAX_LOG_BYTES = 262_144


class JobOwnerError(ProtocolError):
    """A bounded, typed refusal from the in-process agentctl adapter."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, details=details)


@contextmanager
def job_errors() -> Iterator[None]:
    """Map AgentCTL failures consistently for direct reads and adapter calls."""
    try:
        yield
    except ProtocolError:
        raise
    except PueueError as error:
        raise JobOwnerError("unavailable", str(error)) from error
    except (
        job_queries.JobError,
        ConfigError,
        ProjectConfigError,
        KeyError,
        OSError,
    ) as error:
        raise JobOwnerError("owner_failed", str(error)) from error
    except ValueError as error:
        raise JobOwnerError("invalid_request", str(error)) from error


def queue_fields(config: Config, job: Mapping[str, Any]) -> dict[str, Any]:
    """Queue occupancy is optional. Keep an observed job if Pueue goes away."""
    try:
        queue = job_queries.job_queue(config, job)
    except PueueError as error:
        return {"queue_unavailable": str(error)}
    return {"queue": queue} if queue is not None else {}


def _require_int(arguments: Mapping[str, Any], name: str) -> int:
    value = arguments.get(name)
    if isinstance(value, bool):
        raise JobOwnerError("invalid_request", f"{name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError as error:
            raise JobOwnerError(
                "invalid_request", f"{name} must be an integer"
            ) from error
    raise JobOwnerError("invalid_request", f"{name} must be an integer")


def _require_str(
    arguments: Mapping[str, Any], name: str, limit: int | None = None
) -> str:
    value = arguments.get(name)
    if not isinstance(value, str) or not value:
        raise JobOwnerError("invalid_request", f"{name} must be a non-empty string")
    if limit is not None and len(value) > limit:
        raise JobOwnerError("invalid_request", f"{name} is malformed")
    return value


def _optional_str(arguments: Mapping[str, Any], name: str) -> str | None:
    value = arguments.get(name)
    if value is None:
        return None
    return _require_str(arguments, name)


def _job_id_argument(arguments: Mapping[str, Any]) -> str | None:
    """The job's own name, when the caller kept the one its start returned.

    It becomes a filename under the state directory, so it is one path
    component here and not a path.
    """
    job_id = _optional_str(arguments, "job_id")
    if job_id is not None and not job_queries.JOB_ID.match(job_id):
        raise JobOwnerError("invalid_request", "job_id must be a job id")
    return job_id


def _sort_key(job: Mapping[str, Any]) -> tuple[str, str]:
    return (str(job.get("enqueued_at") or ""), str(job.get("task_id")))


def _encode_cursor(key: tuple[str, str], project_id: str | None = None) -> str:
    return base64.urlsafe_b64encode(
        json.dumps(
            {"key": list(key), "project_id": project_id}, separators=(",", ":")
        ).encode()
    ).decode()


def _decode_cursor(cursor: str) -> tuple[tuple[str, str], str | None]:
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
    except (ValueError, json.JSONDecodeError) as error:
        raise JobOwnerError("stale_cursor", "job list cursor is unreadable") from error
    if not isinstance(value, dict):
        raise JobOwnerError("stale_cursor", "job list cursor is unreadable")
    key = value.get("key")
    project_id = value.get("project_id")
    if (
        not isinstance(key, list)
        or len(key) != 2
        or any(not isinstance(item, str) for item in key)
        or (project_id is not None and not isinstance(project_id, str))
    ):
        raise JobOwnerError("stale_cursor", "job list cursor is unreadable")
    return (key[0], key[1]), project_id


def job_payload(job: Mapping[str, Any]) -> dict[str, Any]:
    """The nested observation shared by launches, waits, lists and job.review.

    ``binding`` is what the task was queued for — its beads, run and worker —
    read back from the launch input, so bead membership never depends on
    parsing a pueue label.
    """
    return {
        "task_id": str(job.get("task_id")),
        "job_id": job.get("job_id"),
        "binding": job.get("binding"),
        "label": job.get("label"),
        "kind": job.get("kind"),
        "project_id": job.get("project"),
        "operation": job.get("operation"),
        "group": job.get("group"),
        "checkout": {"path": job.get("path")},
        "state": {
            "phase": job.get("phase"),
            "waiting_for": job.get("waiting_for"),
            "terminal": job.get("terminal"),
            "exit_code": job.get("exit_code"),
            "dependencies": job.get("dependencies"),
        },
        "enqueued_at": job.get("enqueued_at"),
        "started_at": job.get("started_at"),
        "ended_at": job.get("ended_at"),
        **{
            key: job[key]
            for key in (
                "attempt",
                "artifacts",
                "attempts",
                "attempt_count",
                "next_attempt_offset",
                "queue_present",
                "outcome",
                "cancellation",
                "reused",
                "queue",
                "queue_unavailable",
            )
            if key in job
        },
    }


def _operation(handler: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Apply the owner error and response checks to each direct operation."""

    @wraps(handler)
    def checked(self: LocalJobs, **arguments: Any) -> dict[str, Any]:
        with job_errors():
            payload = handler(self, **arguments)
        if not isinstance(payload, Mapping):
            raise JobOwnerError("owner_failed", "job owner response must be an object")
        try:
            json.dumps(payload, sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError) as error:
            raise JobOwnerError(
                "owner_failed", "job owner response is not JSON serializable"
            ) from error
        return payload

    return checked


class LocalJobs:
    """AgentCTL configuration and operations that use the nested job shape."""

    def __init__(self, config: Config | None = None) -> None:
        self._config = config

    @property
    def config(self) -> Config:
        if self._config is None:
            self._config = load_config()
        return self._config

    def reconcile_start(self, idempotency_key: str) -> dict[str, Any] | None:
        """The retained job of one launch key and when it was submitted.

        AgentCTL matches the key against its own launch record and never
        submits; it may complete that record with the ID of a queue task whose
        acknowledgement was lost. ``launched_at`` is the record's submission
        time, which a retry or a cleaned queue entry does not change.
        """
        job = launch.lookup_operation_request(self.config, idempotency_key)
        if job is None:
            return None
        return {**job_payload(job), "launched_at": self._launched_at(job["job_id"])}

    def _launched_at(self, job_id: str) -> Any:
        raw = job_queries.read_bounded(
            self.config.inputs_dir / f"{job_id}.json",
            job_queries.MAX_LAUNCH_INPUT_BYTES,
        )
        record = (
            json.loads(raw)
            if raw is not None
            else (retention.archived(self.config, job_id) or {}).get("launch") or {}
        )
        return record.get("enqueued_at")

    def reconcile_shell_start(
        self, idempotency_key: str, request_digest: str
    ) -> dict[str, Any] | None:
        job = launch.lookup_operation_request(
            self.config, idempotency_key, request_digest
        )
        return (
            {**job_payload(job), **queue_fields(self.config, job)}
            if job is not None
            else None
        )

    def _project(self, project_id: str) -> Any:
        try:
            return resolve_project(self.config, project_id)
        except (KeyError, ConfigError) as error:
            raise JobOwnerError(
                "invalid_request", f"unknown project: {project_id}"
            ) from error

    def _worktree(self, project: Any, checkout_id: Any) -> Path:
        if checkout_id is None or checkout_id == DEFAULT_CHECKOUT:
            return Path(project.root)
        if isinstance(checkout_id, str) and checkout_id.startswith("/"):
            return Path(checkout_id)
        raise JobOwnerError(
            "invalid_request",
            "checkout must be 'default' or an absolute worktree path",
        )

    @_operation
    def start(self, **arguments: Any) -> dict[str, Any]:
        project = self._project(_require_str(arguments, "project_id", 128))
        name = _require_str(arguments, "operation", 128)
        try:
            operation = project.operation(name)
        except KeyError as error:
            raise JobOwnerError("invalid_request", str(error)) from error
        workspace_id = arguments.get("workspace_id")
        workspace = (
            None if workspace_id is None else self._worktree(project, workspace_id)
        )
        parameters = arguments.get("parameters", {})
        if not isinstance(parameters, Mapping):
            raise JobOwnerError("invalid_request", "parameters must be an object")
        if not isinstance(parameters, Mapping):
            raise JobOwnerError("invalid_request", "parameters must be an object")
        extra_argv = parameters.get("argv", [])
        if not isinstance(extra_argv, list) or not all(
            isinstance(item, str) and item for item in extra_argv
        ):
            raise JobOwnerError(
                "invalid_request",
                "parameters.argv must be a list of non-empty strings",
            )
        job = launch.start_operation(
            self.config,
            project,
            operation,
            workspace=workspace,
            extra_argv=extra_argv,
            binding=run_binding(),
            **(
                {"idempotency_key": arguments["idempotency_key"]}
                if arguments.get("idempotency_key") is not None
                else {}
            ),
        )
        return job_payload(job)

    @_operation
    def wait(self, **arguments: Any) -> dict[str, Any]:
        task_id = _require_int(arguments, "task_id")
        timeout_seconds = _require_int(arguments, "timeout_seconds")
        job = job_queries.wait(
            task_id,
            timeout_seconds=float(timeout_seconds),
            job_id=_job_id_argument(arguments),
            config=self.config,
            attempt=arguments.get("attempt"),
        )
        return {
            **job_payload(job),
            **queue_fields(self.config, job),
            "timed_out": bool(job.get("wait_timed_out")),
        }

    @_operation
    def queues(self, **arguments: Any) -> dict[str, Any]:
        groups = arguments.get("groups")
        if groups is not None and (
            not isinstance(groups, list)
            or any(not isinstance(group, str) or not group for group in groups)
        ):
            raise JobOwnerError(
                "invalid_request", "groups must be a list of group names"
            )
        states = job_queries.queue_state(self.config, groups)
        return {"queues": [states[name] for name in sorted(states)]}

    @_operation
    def result(self, **arguments: Any) -> dict[str, Any]:
        # job.review retains its existing flattened snapshot shape.
        job = job_queries.result(
            self.config,
            _require_int(arguments, "task_id"),
            _job_id_argument(arguments),
            attempt=arguments.get("attempt"),
            attempt_offset=arguments.get("attempt_offset", 0),
            attempt_limit=arguments.get("attempt_limit", 100),
            offset=int(arguments.get("offset") or 0),
            limit=int(arguments.get("max_bytes") or MAX_LOG_BYTES),
        )
        return {**job_payload(job), "value": job["value"], "page": job["page"]}

    @_operation
    def cancel(self, **arguments: Any) -> dict[str, Any]:
        task_id = _require_int(arguments, "task_id")
        job = launch.cancel(
            self.config,
            task_id,
            job_id=_job_id_argument(arguments),
            actor=arguments.get("actor"),
            reason=arguments.get("reason"),
        )
        return {
            **job_payload(job),
            "cancel_requested": True,
            "already_terminal": bool(job.get("already_terminal")),
            "cancellation_state": job.get("state"),
            "unit": job.get("unit"),
        }

    @_operation
    def list(self, **arguments: Any) -> dict[str, Any]:
        limit = int(arguments.get("limit") or 50)
        project_id = arguments.get("project_id")
        rows = sorted(
            job_queries.list_jobs(project_id if isinstance(project_id, str) else None),
            key=_sort_key,
            reverse=True,
        )
        ceiling = list(_sort_key(rows[0])) if rows else ["", ""]
        cursor = arguments.get("cursor")
        if isinstance(cursor, str) and cursor:
            after, cursor_project_id = _decode_cursor(cursor)
            if cursor_project_id != project_id:
                raise JobOwnerError(
                    "stale_cursor",
                    "job list cursor does not match the project filter",
                )
            rows = [row for row in rows if _sort_key(row) < after]
        page = job_queries.attach_bindings(self.config, rows[:limit])
        truncated = len(rows) > len(page)
        active_total = sum(1 for row in rows if not row.get("terminal"))
        active_returned = sum(1 for row in page if not row.get("terminal"))
        terminal_total = len(rows) - active_total
        terminal_returned = len(page) - active_returned
        return {
            "jobs": [job_payload(row) for row in page],
            "total": len(rows),
            "truncated": truncated,
            "next_cursor": _encode_cursor(_sort_key(page[-1]), project_id)
            if truncated and page
            else None,
            "snapshot": {"ordering": JOB_LIST_ORDERING, "ceiling": ceiling},
            "coverage": {
                "active": {"total": active_total, "returned": active_returned},
                "terminal": {"total": terminal_total, "returned": terminal_returned},
            },
            "omitted": {
                "active": active_total - active_returned,
                "terminal": terminal_total - terminal_returned,
            },
        }

    @_operation
    def retry(self, **arguments: Any) -> dict[str, Any]:
        return job_payload(
            launch.retry(
                self.config,
                _require_int(arguments, "task_id"),
                _job_id_argument(arguments),
            )
        )

    @_operation
    def clean(self, **arguments: Any) -> dict[str, Any]:
        task_id = _require_int(arguments, "task_id")
        cleaned = launch.clean(self.config, task_id, _job_id_argument(arguments))
        return {
            **job_payload(cleaned),
            "cleaned": bool(cleaned.get("cleaned")),
            "removed": [str(path) for path in cleaned.get("removed") or []],
        }

    @_operation
    def shell_start(self, **arguments: Any) -> dict[str, Any]:
        """One argv queued in a shell pool, inside the project's environment."""
        project = self._project(_require_str(arguments, "project_id", 128))
        checkout = (
            _require_str(arguments, "checkout_id", 128)
            if "checkout_id" in arguments
            else None
        )
        worktree = self._worktree(project, checkout)
        argv = arguments.get("argv")
        if (
            not isinstance(argv, list)
            or not 1 <= len(argv) <= 128
            or any(
                not isinstance(item, str) or not 1 <= len(item) <= 32_768
                for item in argv
            )
        ):
            raise JobOwnerError("invalid_request", "argv is malformed")
        relative = _require_str(arguments, "cwd", 4096) if "cwd" in arguments else "."
        cwd = (worktree / relative).resolve()
        if worktree.resolve() not in (cwd, *cwd.parents):
            raise JobOwnerError("policy_denied", "cwd must stay inside the checkout")
        if not cwd.is_dir():
            raise JobOwnerError("invalid_request", f"cwd does not exist: {cwd}")
        if "group" in arguments:
            raise JobOwnerError("invalid_request", "shell placement follows argv")
        # No ceiling requested: the job runs until it finishes, under the same
        # week-long watchdog an agent worker's unit gets.
        timeout_seconds = arguments.get("timeout_seconds")
        if timeout_seconds is None:
            timeout_seconds = MAX_AGENT_TIMEOUT_SECONDS
        elif (
            type(timeout_seconds) is not int
            or not 1 <= timeout_seconds <= MAX_AGENT_TIMEOUT_SECONDS
        ):
            raise JobOwnerError(
                "invalid_request",
                f"run timeout_seconds must be between 1 and {MAX_AGENT_TIMEOUT_SECONDS}",
            )
        idempotency_key = arguments.get("idempotency_key")
        # Control commands belong to the host. Entering the project's
        # development shell could fetch or build during a measurement.
        group, control = shell_pools.placement(argv)
        command = (
            (self.config.agentctl_executable, *control[1:])
            if control
            else project.environment.command_for(argv)
        )
        submission = {
            "project": project,
            "operation": SHELL_OPERATION,
            "label": launch.label_for(project.project_id, SHELL_OPERATION),
            "group": group,
            "argv": command,
            "working_directory": cwd,
            "timeout_seconds": timeout_seconds,
            "result_kind": "exit",
            "environment": project.environment.values(),
            "binding": run_binding(),
        }
        if idempotency_key is not None:
            job = launch.enqueue_request(
                self.config,
                idempotency_key=idempotency_key,
                request_digest=_require_str(arguments, "request_digest"),
                **submission,
            )
        else:
            job = launch.enqueue(self.config, **submission)
        return {**job_payload(job), **queue_fields(self.config, job)}
