"""The gateway's job owner: agentctl's native launch and job routes, called in process.

A job is a pueue task. Direct adapter calls return owner mappings and raise
typed owner errors.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping

from agentctl import job_queries, launch, retention
from agentctl.config import Config, ConfigError, load_config, resolve_project
from agentctl.limits import MAX_AGENT_TIMEOUT_SECONDS
from agentctl.projects import ProjectConfigError
from agentctl.pueue import PueueError, Task

from . import shell_pools
from .calllog import run_binding
from .results import ProtocolError

OWNER = "systemd-jobs"
JOB_LIST_ORDERING = "created_at_desc_task_id_desc"
DEFAULT_CHECKOUT = "default"
SHELL_OPERATION = "shell"


@contextmanager
def job_errors() -> Iterator[None]:
    """Map AgentCTL failures consistently for direct reads and adapter calls."""
    try:
        yield
    except ProtocolError:
        raise
    except PueueError as error:
        raise ProtocolError("unavailable", str(error)) from error
    except (
        job_queries.JobError,
        ConfigError,
        ProjectConfigError,
        KeyError,
        OSError,
    ) as error:
        raise ProtocolError("owner_failed", str(error)) from error
    except ValueError as error:
        raise ProtocolError("invalid_request", str(error)) from error


def _job_id_argument(arguments: Mapping[str, Any]) -> str | None:
    """The job's own name, when the caller kept the one its start returned.

    It becomes a filename under the state directory, so it is one path
    component here and not a path.
    """
    job_id = arguments.get("job_id")
    if job_id is not None and (
        not isinstance(job_id, str) or not job_queries.JOB_ID.fullmatch(job_id)
    ):
        raise ProtocolError("invalid_request", "job_id must be a job id")
    return job_id


def _sort_key(task: Task) -> tuple[str, str]:
    return (task.enqueued_at or "", str(task.task_id))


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
        raise ProtocolError("stale_cursor", "job list cursor is unreadable") from error
    if not isinstance(value, dict):
        raise ProtocolError("stale_cursor", "job list cursor is unreadable")
    key = value.get("key")
    project_id = value.get("project_id")
    if (
        not isinstance(key, list)
        or len(key) != 2
        or any(not isinstance(item, str) for item in key)
        or (project_id is not None and not isinstance(project_id, str))
    ):
        raise ProtocolError("stale_cursor", "job list cursor is unreadable")
    return (key[0], key[1]), project_id


def job_payload(job: Mapping[str, Any]) -> dict[str, Any]:
    """The nested observation shared by launches, waits and lists.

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
            {**job_payload(job), **job_queries.queue_fields(self.config, job)}
            if job is not None
            else None
        )

    def _project(self, project_id: str) -> Any:
        try:
            return resolve_project(self.config, project_id)
        except (KeyError, ConfigError) as error:
            raise ProtocolError(
                "invalid_request", f"unknown project: {project_id}"
            ) from error

    def _worktree(self, project: Any, checkout_id: Any) -> Path:
        if checkout_id is None or checkout_id == DEFAULT_CHECKOUT:
            return Path(project.root)
        if isinstance(checkout_id, str) and checkout_id.startswith("/"):
            return Path(checkout_id)
        raise ProtocolError(
            "invalid_request",
            "checkout must be 'default' or an absolute worktree path",
        )

    @job_errors()
    def start(self, **arguments: Any) -> dict[str, Any]:
        project = self._project(arguments["project_id"])
        name = arguments["operation"]
        try:
            operation = project.operation(name)
        except KeyError as error:
            raise ProtocolError("invalid_request", str(error)) from error
        workspace_id = arguments.get("workspace_id")
        workspace = (
            None if workspace_id is None else self._worktree(project, workspace_id)
        )
        job = launch.start_operation(
            self.config,
            project,
            operation,
            workspace=workspace,
            extra_argv=arguments.get("operation_args", []),
            binding=run_binding(),
            idempotency_key=arguments.get("idempotency_key"),
        )
        return job_payload(job)

    @job_errors()
    def wait(self, **arguments: Any) -> dict[str, Any]:
        job = job_queries.wait(
            arguments["task_id"],
            timeout_seconds=arguments["timeout_seconds"],
            job_id=_job_id_argument(arguments),
            config=self.config,
            attempt=arguments.get("attempt"),
        )
        return {
            **job_payload(job),
            **job_queries.queue_fields(self.config, job),
            "timed_out": bool(job.get("wait_timed_out")),
        }

    @job_errors()
    def queues(self, **arguments: Any) -> dict[str, Any]:
        states = job_queries.queue_state(self.config, arguments.get("groups"))
        return {"queues": [states[name] for name in sorted(states)]}

    @job_errors()
    def cancel(self, **arguments: Any) -> dict[str, Any]:
        job = launch.cancel(
            self.config,
            arguments["task_id"],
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

    @job_errors()
    def list(self, **arguments: Any) -> dict[str, Any]:
        limit = int(arguments.get("limit") or 50)
        project_id = arguments.get("project_id")
        rows = sorted(
            job_queries.list_tasks(project_id if isinstance(project_id, str) else None),
            key=_sort_key,
            reverse=True,
        )
        ceiling = list(_sort_key(rows[0])) if rows else ["", ""]
        cursor = arguments.get("cursor")
        if isinstance(cursor, str) and cursor:
            after, cursor_project_id = _decode_cursor(cursor)
            if cursor_project_id != project_id:
                raise ProtocolError(
                    "stale_cursor",
                    "job list cursor does not match the project filter",
                )
            rows = [row for row in rows if _sort_key(row) < after]
        page = rows[:limit]
        # A second queue read could see a different task under the same ID.
        jobs = []
        for task in page:
            job = job_queries.job_view(task)
            job["binding"] = (
                job_queries.read_launch_input(self.config, task) or {}
            ).get("binding") or None
            jobs.append(job_payload(job))
        truncated = len(rows) > len(page)
        active_total = sum(not task.terminal for task in rows)
        active_returned = sum(not task.terminal for task in page)
        terminal_total = len(rows) - active_total
        terminal_returned = len(page) - active_returned
        return {
            "jobs": jobs,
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

    @job_errors()
    def retry(self, **arguments: Any) -> dict[str, Any]:
        return job_payload(
            launch.retry(
                self.config,
                arguments["task_id"],
                _job_id_argument(arguments),
            )
        )

    @job_errors()
    def shell_start(
        self,
        *,
        project_id: str,
        argv: list[str],
        checkout_id: str | None = None,
        cwd: str = ".",
        timeout_seconds: int | None = None,
        idempotency_key: str | None = None,
        request_digest: str | None = None,
    ) -> dict[str, Any]:
        """Place one validated shell request inside the resolved checkout."""
        project = self._project(project_id)
        worktree = self._worktree(project, checkout_id)
        directory = (worktree / cwd).resolve()
        if worktree.resolve() not in (directory, *directory.parents):
            raise ProtocolError("policy_denied", "cwd must stay inside the checkout")
        if not directory.is_dir():
            raise ProtocolError("invalid_request", f"cwd does not exist: {directory}")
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
            "working_directory": directory,
            "timeout_seconds": timeout_seconds
            if timeout_seconds is not None
            else MAX_AGENT_TIMEOUT_SECONDS,
            "result_kind": "exit",
            "environment": project.environment.values(),
            "binding": run_binding(),
        }
        if idempotency_key is not None:
            if not request_digest:
                raise ProtocolError("invalid_request", "missing shell request digest")
            job = launch.enqueue_request(
                self.config,
                idempotency_key=idempotency_key,
                request_digest=request_digest,
                **submission,
            )
        else:
            job = launch.enqueue(self.config, **submission)
        return {**job_payload(job), **job_queries.queue_fields(self.config, job)}
