"""Typed job actions over a recorded LocalJobs stand-in."""

from __future__ import annotations

import base64
import json
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from agentctl import artifacts, job_queries, launch, pueue
from agentctl.config import Config
from conftest import DirectJobs, call
from pydantic import ValidationError
from sinnix_agent_gateway import server as server_module
from sinnix_agent_gateway.actions import jobs, projects, waits
from sinnix_agent_gateway.app import Runtime, create_server
from sinnix_agent_gateway.config import GatewayConfig, ProjectConfig
from sinnix_agent_gateway.execution import LocalJobs
from sinnix_agent_gateway.locators import JobLocator

OWNED = (
    *jobs.ACTIONS,
    *waits.ACTIONS,
    *(a for a in projects.ACTIONS if a.name == "projects.context"),
)


FakeJobs = DirectJobs


def git(path: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


def make_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    with_git: bool = False,
) -> tuple[Any, Runtime, FakeJobs]:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    if with_git and not (project / ".git").exists():
        git(project, "init", "-q", "-b", "master")
        git(
            project,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@x",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "root",
        )
    config = GatewayConfig(
        state_dir=tmp_path / "state",
        projects={"fixture": ProjectConfig(project_id="fixture", path=project)},
    )
    runtime = Runtime.create(config)
    fake = FakeJobs(
        config=Config(
            project_roots=(),
            event_spool=tmp_path / "events.jsonl",
            state_dir=tmp_path / "agentctl",
            agentctl_executable="agentctl",
        )
    )
    runtime.jobs = fake  # type: ignore[assignment]
    monkeypatch.setattr(Runtime, "create", classmethod(lambda _cls, _c: runtime))
    monkeypatch.setattr(
        server_module,
        "ALL_ACTIONS",
        OWNED,
    )
    return create_server(config), runtime, fake


RUN_ID = "fixture-20260906-012123-a2c81926"
RUNNING = {
    "task_id": "41",
    "label": f"fixture:worker:{RUN_ID}:fixture-7",
    "kind": "attested-agent",
    "project_id": "fixture",
    "operation": f"worker:{RUN_ID}:fixture-7",
    "binding": {
        "beads": ["fixture-7", "fixture-8"],
        "run_id": RUN_ID,
        "worker": "fixture-7",
    },
    "group": "agent",
    "checkout": {
        "path": "/mnt/nvme-1tb/development/worktree/fixture-feature-packet-fixture-7"
    },
    "state": {"phase": "running", "terminal": False, "exit_code": None},
    "enqueued_at": "2026-09-05T10:00:00+00:00",
}
DONE = {**RUNNING, "state": {"phase": "succeeded", "terminal": True, "exit_code": 0}}


def test_job_locator_accepts_ref_or_id_and_carries_the_job_id_argument() -> None:
    assert JobLocator(task_id=41).resolve() == (41, "sinnix://jobs/41", None)
    assert JobLocator(ref="sinnix://jobs/41").resolve() == (
        41,
        "sinnix://jobs/41",
        None,
    )
    assert JobLocator(task_id=41, job_id="fixture-check-abc").resolve() == (
        41,
        "sinnix://jobs/41",
        "fixture-check-abc",
    )
    with pytest.raises(ValueError, match="exactly one"):
        JobLocator()
    # A job_id names one file under the state directory, never a path.
    with pytest.raises(ValidationError):
        JobLocator(task_id=41, job_id="../../etc/passwd")


def test_list_pages_with_refs_and_forwards_the_project_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.list"] = {
        "jobs": [
            RUNNING,
            {
                **DONE,
                "task_id": "40",
                "label": "fixture:check",
                "kind": "declared-operation",
                "binding": None,
            },
        ],
        "total": 2,
        "truncated": True,
        "next_cursor": "c2",
        "snapshot": {
            "ordering": "created_at_desc_task_id_desc",
            "ceiling": ["x", "41"],
        },
    }
    page = call(server, "jobs.list", {"project": {"project": "fixture"}, "limit": 2})
    assert page["result"]["outcome"] == "ok", page
    data = page["data"]
    assert [job["ref"] for job in data["jobs"]] == [
        "sinnix://jobs/41",
        "sinnix://jobs/40",
    ]
    assert data["next_cursor"] == "c2" and data["truncated"] is True
    binding = data["jobs"][0]["binding"]
    assert binding["beads"] == ["fixture-7", "fixture-8"]
    assert binding["bead_refs"] == [
        "sinnix://projects/fixture/beads/fixture-7",
        "sinnix://projects/fixture/beads/fixture-8",
    ]
    assert binding["run_id"] == RUN_ID and binding["worker_id"] == "fixture-7"
    assert data["jobs"][1]["binding"] is None
    assert "jobs.cancel" in data["jobs"][0]["next_actions"]
    assert "jobs.retry" in data["jobs"][1]["next_actions"]
    assert fake.calls[0].arguments == {"limit": 2, "project_id": "fixture"}

    unknown = call(server, "jobs.list", {"project": {"project": "nope"}})
    assert unknown["error"]["code"] == "not_found"


def log_read(task_id, job_id, attempt, text, offset=0, next_offset=None):
    job = {"task_id": task_id, "job_id": job_id, "attempt": attempt, "terminal": True}
    page = {
        "job_id": job_id,
        "attempt": attempt,
        "text": text,
        "offset": offset,
        "returned_bytes": len(text.encode()),
        "next_offset": next_offset,
        "private": "owner-only",
    }
    return job_queries.ArtifactRead(job, page)


def test_get_returns_summary_log_range_and_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    owner = {
        "task_id": 41,
        "project": "fixture",
        "path": "/fixture",
        "phase": "succeeded",
        "terminal": True,
        "exit_code": 0,
        "dependencies": [39],
        "attempt": 2,
        "binding": {**RUNNING["binding"], "private": "owner-only"},
        "input_path": "owner-only",
        "environment": {"private": "owner-only"},
        "result": "Success",
        "outcome": {"exit_code": 0},
    }
    summary_read = Mock(return_value=owner)
    monkeypatch.setattr(job_queries, "get_job", summary_read)
    logs = Mock(
        side_effect=[log_read(41, None, 2, "cd", 2, 4), log_read(41, None, 2, "ef", 4)]
    )
    monkeypatch.setattr(job_queries, "read_job_artifact", logs)
    result_read = Mock(
        return_value={
            **owner,
            "kind": "artifact",
            "value": {"passed": 3},
            "page": {"attempt": 2, "available": True, "private": "owner-only"},
        }
    )
    monkeypatch.setattr(job_queries, "result", result_read)

    summary = call(server, "jobs.get", {"target": {"task_id": 41}})["data"]
    assert (
        summary["ref"] == "sinnix://jobs/41"
        and summary["state"]["phase"] == "succeeded"
    )
    assert summary["log"] is None and summary["result"] is None
    assert summary["binding"]["beads"] == ["fixture-7", "fixture-8"]
    assert (
        summary["binding"]["bead_refs"][0]
        == "sinnix://projects/fixture/beads/fixture-7"
    )
    assert summary["state"]["dependencies"] == [39]
    assert summary["checkout_path"] == "/fixture"
    assert summary["attempt_outcome"] == {"exit_code": 0}
    assert "owner-only" not in json.dumps(summary)

    logged = call(
        server,
        "jobs.get",
        {
            "target": {"ref": "sinnix://jobs/41"},
            "projection": "log",
            "offset": 2,
            "max_bytes": 2,
        },
    )["data"]
    assert logged["log"] == {
        "attempt": 2,
        "path": None,
        "size_bytes": None,
        "base64": None,
        "ref": "sinnix://jobs/41",
        "task_id": 41,
        "content": "cd",
        "offset": 2,
        "max_bytes": 2,
        "returned_bytes": 2,
        "truncated": True,
        "next_offset": 4,
        "next_actions": ["jobs.get", "jobs.logs"],
    }
    tail = call(server, "jobs.logs", {"target": {"task_id": 41}, "offset": 4})["data"]
    assert tail["content"] == "ef" and tail["next_offset"] is None

    result = call(
        server, "jobs.get", {"target": {"task_id": 41}, "projection": "result"}
    )["data"]
    assert result["result"] == {
        "kind": "artifact",
        "value": {"passed": 3},
        "page": {"attempt": 2, "available": True},
    }
    assert "owner-only" not in json.dumps(result)
    assert summary_read.call_count == result_read.call_count == 1
    assert logs.call_count == 2 and not fake.calls
    assert logs.call_args_list[0].kwargs["limit"] == 2

    summary_read.return_value = {**owner, "task_id": 99}
    mismatch = call(server, "jobs.get", {"target": {"task_id": 41}})
    assert mismatch["error"]["code"] == "owner_failed"


@pytest.mark.parametrize("projection", ["log", "result"])
@pytest.mark.parametrize("transition", ["retry", "clean", "allocate"])
def test_get_output_stays_with_observed_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, projection: str, transition: str
) -> None:
    server, runtime, fake = make_server(tmp_path, monkeypatch)
    config = fake.config
    runtime.jobs = LocalJobs(config)
    job_id = "fixture-job"
    path = config.inputs_dir / f"{job_id}.json"
    path.parent.mkdir(parents=True)
    document = {
        "job_id": job_id,
        "queue_task_id": 41,
        "working_directory": str(tmp_path),
        "log_path": str(config.jobs_dir / f"{job_id}.log"),
        "result_path": str(config.jobs_dir / f"{job_id}.result"),
        "label": "fixture:check",
        "pool": "normal",
    }
    path.write_text(json.dumps(document))

    def write_attempt(content, edition):
        output = artifacts.begin(document, str(path))
        Path(output["log_path"]).write_text(content)
        Path(output["result_path"]).write_text(json.dumps({"edition": edition}))

    has_attempt = transition != "allocate"
    if has_attempt:
        write_attempt("previous generation", 1)
    started = datetime.now(UTC).isoformat()
    if has_attempt:
        write_attempt("selected output", 2)
    current = pueue.Task(
        task_id=41,
        label="fixture:check",
        group="normal",
        status="Done" if has_attempt else "Running",
        result="Success" if has_attempt else None,
        exit_code=0 if has_attempt else None,
        path=str(tmp_path),
        dependencies=(),
        command=f"agentctl-run {path}",
        started_at=started,
        ended_at=datetime.now(UTC).isoformat() if has_attempt else None,
    )

    def remove(ids):
        nonlocal current
        assert ids == [41]
        current = None

    monkeypatch.setattr(
        pueue, "task", lambda task_id: current if task_id == 41 else None
    )
    monkeypatch.setattr(pueue, "remove", remove)
    monkeypatch.setattr(
        pueue,
        "live",
        lambda: pueue.Status({41: current} if current else {}, {"normal": {}}),
    )
    select = job_queries._select_attempt
    transitioned = False

    def transition_after_observation(config, task, *args, **kwargs):
        nonlocal current, transitioned
        selected = select(config, task, *args, **kwargs)
        if transitioned:
            return selected
        transitioned = True
        if transition == "allocate":
            write_attempt("later allocation", 1)
        else:
            start = datetime.now(UTC).isoformat()
            if transition == "retry":
                write_attempt("later retry", 3)
            current = replace(
                task,
                started_at=start,
                ended_at=datetime.now(UTC).isoformat(),
                result="Failed",
                exit_code=23,
            )
            if transition == "clean":
                launch.clean(config, task.task_id, job_id)
        return selected

    monkeypatch.setattr(job_queries, "_select_attempt", transition_after_observation)
    request = {
        "target": {"task_id": 41, "job_id": job_id},
        "projection": projection,
        "attempt_limit": 1,
    }
    if projection == "log":
        request.update(offset=1, max_bytes=4)
    response = call(server, "jobs.get", request)
    assert response["result"]["outcome"] == "ok", response
    data = response["data"]
    assert transitioned and data["attempt"] == (2 if has_attempt else 0)
    assert data["state"]["phase"] == ("succeeded" if has_attempt else "running")
    assert [entry["attempt"] for entry in data["attempts"]] == (
        [1] if has_attempt else []
    )
    assert data["next_attempt_offset"] == (1 if has_attempt else None)
    if projection == "log":
        assert data["log"]["attempt"] == data["attempt"]
        assert data["log"]["content"] == ("elec" if has_attempt else "")
        assert data["log"]["next_offset"] == (5 if has_attempt else None)
    else:
        assert data["result"]["page"]["attempt"] == data["attempt"]
        assert data["result"]["value"] == ({"edition": 2} if has_attempt else None)


def test_wait_reports_terminal_running_or_queued_from_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.wait"] = {
        **RUNNING,
        "timed_out": True,
        "detail": "still running",
    }
    waited = call(
        server, "jobs.wait", {"target": {"task_id": 41}, "timeout_seconds": 5}
    )["data"]
    assert waited["outcome"] == "running"
    assert (
        waited["detail"] == "still running" and "jobs.cancel" in waited["next_actions"]
    )
    assert fake.calls[-1].arguments == {"task_id": 41, "timeout_seconds": 5}

    fake.responses["job.wait"] = {
        **RUNNING,
        "state": {"phase": "queued", "terminal": False, "exit_code": None},
        "timed_out": True,
    }
    queued = call(server, "jobs.wait", {"target": {"task_id": 41}})["data"]
    assert queued["outcome"] == "queued"

    fake.responses["job.wait"] = DONE
    done = call(server, "jobs.wait", {"target": {"task_id": 41}})["data"]
    assert done["outcome"] == "terminal" and done["job"]["state"]["terminal"] is True


MOVED = {
    **DONE,
    "task_id": "44",
    "job_id": "fixture-worker-abcd1234",
}


def test_a_wait_passes_the_job_id_as_a_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.wait"] = {**DONE, "job_id": "fixture-worker-abcd1234"}
    waited = call(
        server,
        "jobs.wait",
        {
            "target": {"task_id": 41, "job_id": "fixture-worker-abcd1234"},
            "timeout_seconds": 5,
        },
    )["data"]
    assert fake.calls[-1].arguments == {
        "task_id": 41,
        "job_id": "fixture-worker-abcd1234",
        "timeout_seconds": 5,
    }
    assert waited["outcome"] == "terminal"
    assert (waited["task_id"], waited["ref"]) == (41, "sinnix://jobs/41")
    assert waited["job"]["job_id"] == "fixture-worker-abcd1234"


@pytest.mark.parametrize("requested_attempt", [None, 2])
def test_wait_pins_the_attempt_for_both_status_and_log(
    tmp_path, monkeypatch, requested_attempt
):
    server, _, fake = make_server(tmp_path, monkeypatch)
    job_id = "fixture-worker-abcd1234"
    fake.responses["job.wait"] = {**DONE, "job_id": job_id, "attempt": 2}
    logs = Mock(return_value=log_read(41, job_id, 2, "complete"))
    monkeypatch.setattr(job_queries, "read_job_artifact", logs)
    response = call(
        server,
        "jobs.wait",
        {
            "target": {"task_id": 41, "job_id": job_id},
            "attempt": requested_attempt,
            "output_offset": 0,
        },
    )["data"]
    assert fake.calls[-1].arguments.get("attempt") == requested_attempt
    assert logs.call_args.args == (fake.config, 41, job_id)
    assert logs.call_args.kwargs["attempt"] == 2
    assert response["job"]["attempt"] == response["output"]["attempt"] == 2


def test_wait_without_an_allocated_attempt_never_reads_a_later_log(
    tmp_path, monkeypatch
):
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.wait"] = {**RUNNING, "attempt": 0, "timed_out": True}
    logs = Mock(side_effect=AssertionError("no invocation to read"))
    monkeypatch.setattr(job_queries, "read_job_artifact", logs)
    response = call(
        server, "jobs.wait", {"target": {"task_id": 41}, "output_offset": 0}
    )
    assert response["data"]["outcome"] == "running"
    assert response["data"]["output"] is None
    logs.assert_not_called()


def test_an_answer_about_another_job_is_refused_whichever_identity_was_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Identity is proven against what the call addressed, and always proven."""
    server, _, fake = make_server(tmp_path, monkeypatch)

    fake.responses["job.wait"] = MOVED
    by_id = call(server, "jobs.wait", {"target": {"task_id": 41}})
    assert by_id["error"]["code"] == "owner_failed"
    by_both = call(
        server,
        "jobs.wait",
        {"target": {"task_id": 41, "job_id": "fixture-worker-abcd1234"}},
    )
    assert by_both["error"]["code"] == "owner_failed"

    fake.responses["job.wait"] = {**DONE, "job_id": "fixture-check-9999"}
    by_reference = call(
        server,
        "jobs.wait",
        {"target": {"task_id": 41, "job_id": "fixture-worker-abcd1234"}},
    )
    assert by_reference["error"]["code"] == "owner_failed"


def test_a_job_view_returns_the_reference_a_later_call_addresses_it_by(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.start"] = {**RUNNING, "job_id": "fixture-check-abcd"}

    started = call(
        server,
        "operations.run",
        {
            "checkout": {"project": "fixture"},
            "operation": "check",
            "idempotency_key": "run-1",
        },
    )["data"]

    assert started["job_id"] == "fixture-check-abcd"


def test_cancel_addresses_the_job_the_reference_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    job_id = "fixture-worker-abcd1234"
    preflight = Mock(
        return_value={"task_id": 41, "job_id": job_id, "phase": "succeeded"}
    )
    monkeypatch.setattr(job_queries, "get_job", preflight)
    fake.responses["job.cancel"] = {
        **DONE,
        "job_id": job_id,
        "cancel_requested": True,
        "already_terminal": True,
    }
    cancelled = call(
        server,
        "jobs.cancel",
        {
            "target": {"task_id": 41, "job_id": job_id},
            "idempotency_key": "cancel-1",
        },
    )["data"]
    assert (cancelled["task_id"], cancelled["ref"]) == (41, "sinnix://jobs/41")
    assert cancelled["job"]["job_id"] == job_id
    assert preflight.call_args.args == (41, fake.config, job_id)
    assert all(request.arguments.get("job_id") == job_id for request in fake.calls)


def test_cancel_rejects_a_reused_task_before_requesting_cancellation(
    tmp_path, monkeypatch
):
    server, _, fake = make_server(tmp_path, monkeypatch)
    monkeypatch.setattr(
        job_queries,
        "get_job",
        Mock(return_value={"task_id": 41, "job_id": "replacement", "phase": "running"}),
    )
    response = call(
        server,
        "jobs.cancel",
        {
            "target": {"task_id": 41, "job_id": "original"},
            "idempotency_key": "cancel-stale",
        },
    )
    assert response["error"]["code"] == "owner_failed"
    assert not fake.calls


def test_cancel_checks_the_phase_and_reports_the_stopped_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    monkeypatch.setattr(
        job_queries, "get_job", Mock(return_value={"task_id": 41, "phase": "running"})
    )
    fake.responses["job.cancel"] = {
        **RUNNING,
        "state": {"phase": "cancelled", "terminal": True, "exit_code": None},
        "cancel_requested": True,
        "already_terminal": False,
        "cancellation_state": "stopped",
        "unit": "agentctl-job-fixture.service",
    }
    stale = call(
        server,
        "jobs.cancel",
        {
            "target": {"task_id": 41},
            "expected_phase": "queued",
            "idempotency_key": "c1",
        },
    )
    assert stale["error"]["code"] == "precondition_failed"
    assert stale["error"]["details"]["phase"] == "running"
    assert not fake.calls

    cancelled = call(
        server,
        "jobs.cancel",
        {
            "target": {"task_id": 41},
            "expected_phase": "running",
            "idempotency_key": "c2",
            "reason": "stop requested",
        },
    )["data"]
    assert cancelled["previous_phase"] == "running"
    assert cancelled["cancelled"] == "stopped"
    assert cancelled["unit"] == "agentctl-job-fixture.service"
    assert cancelled["job"]["state"]["phase"] == "cancelled"
    cancel_call = next(c for c in fake.calls if c.operation == "job.cancel")
    assert cancel_call.arguments["actor"] == "gateway:operator"
    assert cancel_call.arguments["reason"] == "stop requested"

    fake.responses["job.cancel"] = {
        **RUNNING,
        "state": {"phase": "cancelled", "terminal": True},
        "cancel_requested": True,
        "already_terminal": False,
        "cancellation_state": "stopped",
        "unit": "fixture.service",
        "cancellation": {
            "actor": "gateway:operator",
            "reason": "stop requested",
            "attempt": 1,
        },
    }
    owner_only = call(
        server, "jobs.cancel", {"target": {"task_id": 41}, "idempotency_key": "c3"}
    )["data"]
    assert owner_only["unit"] == "fixture.service"
    assert owner_only["cancelled"] == "stopped"
    assert owner_only["job"]["cancellation"]["actor"] == "gateway:operator"

    fake.responses["job.retry"] = {
        **RUNNING,
        "state": {"phase": "queued", "terminal": False, "exit_code": None},
    }
    retried = call(
        server, "jobs.retry", {"target": {"task_id": 41}, "idempotency_key": "r1"}
    )["data"]
    assert (
        retried["state"]["phase"] == "queued"
        and fake.calls[-1].operation == "job.retry"
    )


def test_operations_run_targets_the_root_or_a_linked_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, runtime, fake = make_server(tmp_path, monkeypatch, with_git=True)
    fake.responses["job.start"] = {
        **DONE,
        "task_id": "50",
        "label": "fixture:check",
        "kind": "declared-operation",
        "operation": "check",
        "state": {"phase": "queued", "terminal": False, "exit_code": None},
    }
    started = call(
        server,
        "operations.run",
        {
            "checkout": {"project": "fixture"},
            "operation": "check",
            "idempotency_key": "op-1",
        },
    )
    assert started["result"]["outcome"] == "ok", started
    assert started["data"]["ref"] == "sinnix://jobs/50"
    assert fake.calls[-1].arguments == {
        "project_id": "fixture",
        "operation": "check",
        "operation_args": [],
        "idempotency_key": runtime.launch_idempotency_key("operations.run", "op-1"),
    }

    worktree = tmp_path / ("w" * 130) / "wt"
    worktree.parent.mkdir()
    assert len(str(worktree)) > 128
    git(
        runtime.config.projects["fixture"].path,
        "worktree",
        "add",
        "-q",
        str(worktree),
        "-b",
        "lane",
    )
    on_worktree = call(
        server,
        "operations.run",
        {
            "checkout": {"path": str(worktree)},
            "operation": "check",
            "idempotency_key": "op-2",
        },
    )
    assert on_worktree["result"]["outcome"] == "ok", on_worktree.get("error")
    assert fake.calls[-1].arguments["workspace_id"] == str(worktree.resolve())

    fake.errors["job.start"] = ("invalid_request", "unknown operation: nope")
    refused = call(
        server,
        "operations.run",
        {
            "checkout": {"project": "fixture"},
            "operation": "nope",
            "idempotency_key": "op-3",
        },
    )
    assert refused["error"]["code"] == "invalid_request"
    assert refused["error"]["details"]["project"] == "fixture"


def test_launch_bounds_are_checked_before_a_patch_or_submission():
    for invalid in (
        {"timeout_seconds": True},
        {"timeout_seconds": jobs.MAX_AGENT_TIMEOUT_SECONDS + 1},
        {"argv": [""]},
        {"argv": ["x" * 32769]},
        {"argv": ["true"] * 129},
        {"cwd": "x" * 4097},
    ):
        with pytest.raises(ValidationError):
            jobs.ShellRunInput.model_validate(
                {
                    "checkout": {"project": "fixture"},
                    "idempotency_key": "shell",
                    "argv": ["true"],
                    **invalid,
                }
            )
    with pytest.raises(ValidationError, match="operation_args"):
        projects.ApplyPatchOp.model_validate(
            {
                "patch": "diff",
                "verification": {"operation": "check", "operation_args": [""]},
            }
        )


def test_shell_run_is_operator_only_and_keeps_cwd_inside_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, runtime, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.shell.start"] = {
        **DONE,
        "task_id": "51",
        "label": "fixture:shell",
        "operation": "shell",
        "group": "disposable",
    }
    started = call(
        server,
        "shell.run",
        {
            "checkout": {"project": "fixture"},
            "argv": ["git", "status"],
            "cwd": "sub",
            "timeout_seconds": 60,
            "idempotency_key": "sh-1",
        },
    )
    assert started["result"]["outcome"] == "ok", started
    assert started["data"]["group"] == "disposable"
    assert started["data"]["outcome"] == "terminal"
    submitted = fake.calls[-1].arguments
    assert len(submitted.pop("request_digest")) == 64
    assert submitted == {
        "project_id": "fixture",
        "checkout_id": "default",
        "argv": ["git", "status"],
        "cwd": "sub",
        "timeout_seconds": 60,
        "idempotency_key": runtime.launch_idempotency_key("shell.run", "sh-1"),
    }
    fake.errors["job.shell.start"] = (
        "policy_denied",
        "cwd must stay inside the checkout",
    )
    escaped = call(
        server,
        "shell.run",
        {
            "checkout": {"project": "fixture"},
            "argv": ["ls"],
            "cwd": "../..",
            "idempotency_key": "sh-2",
        },
    )
    assert escaped["error"]["code"] == "policy_denied"

    # Placement follows argv. A client with an old contract names a pool, and
    # must hear so before anything is queued.
    submitted = len(fake.calls)
    for field in ("pool", "group"):
        obsolete = call(
            server,
            "shell.run",
            {
                "checkout": {"project": "fixture"},
                "argv": ["git", "status"],
                "idempotency_key": f"sh-{field}",
                field: "quick",
            },
        )
        assert obsolete["error"]["code"] == "invalid_request"
        assert field in json.dumps(obsolete["error"])
    assert len(fake.calls) == submitted


QUEUE = {
    "group": "codex",
    "known": True,
    "status": "Running",
    "parallel": 1,
    "running": [
        {
            "task_id": 60,
            "label": "fixture:shell",
            "job_id": "fixture-shell-aaaa1111",
            "argv": ["/bin/sh", "-c", "claude", "-p", "long work"],
            "since": "2026-09-29T10:00:00+00:00",
            "seconds": 1_800,
        }
    ],
    "running_count": 1,
    "queued": [
        {
            "task_id": 61,
            "label": "fixture:shell",
            "job_id": "fixture-shell-bbbb2222",
            "argv": None,
            "since": "2026-09-29T10:20:00+00:00",
            "seconds": 600,
            "dependencies": [],
        }
    ],
    "queued_count": 1,
    "held_count": 0,
    "oldest_queued_seconds": 600,
}
QUEUED_SHELL = {
    **RUNNING,
    "task_id": "61",
    "job_id": "fixture-shell-bbbb2222",
    "label": "fixture:shell",
    "kind": "declared-operation",
    "operation": "shell",
    "binding": None,
    "group": "codex",
    "state": {"phase": "queued", "terminal": False, "exit_code": None},
    "queue": {
        **QUEUE,
        "position": 1,
        "ahead": [],
        "waiting_for": [],
        "occupied_by": QUEUE["running"],
    },
}


def test_admission_wait_reaches_shell_and_queue_views(tmp_path, monkeypatch):
    from agentctl import exclusion
    from sinnix_agent_gateway.execution import job_payload

    _, runtime, _ = make_server(tmp_path, monkeypatch)
    monkeypatch.setenv(exclusion.DIRECTORY_VARIABLE, str(tmp_path))
    monkeypatch.setenv("PUEUE_ID", "44")
    path = runtime.jobs.config.inputs_dir / "fixture-shell-42.json"
    task = pueue.Task(
        task_id=42,
        label="fixture:shell",
        group="disposable",
        status="Running",
        result=None,
        exit_code=None,
        path=str(tmp_path),
        dependencies=(),
        command=f"agentctl-run {path}",
        started_at="2026-01-01T00:00:00+00:00",
    )
    monkeypatch.setattr(pueue, "task", lambda _: task)
    monkeypatch.setattr(
        pueue, "live", lambda: pueue.Status({42: task}, {"disposable": {}})
    )
    request = jobs.GetInput(target={"task_id": 42})
    with (
        exclusion.waiting_state(path) as waiting,
        exclusion.held("exclusive", cancelled=lambda: False, announce=lambda _: None),
    ):
        waiting.set(exclusion.MEASUREMENT_WAIT)
        row = job_queries.job_view(task)
        result = jobs._shell_result(
            {**job_payload(row), **job_queries.queue_fields(runtime.jobs.config, row)}
        )
        assert result.outcome == "queued" and result.continuation.task_id == 42
        assert result.state.waiting_for == "waiting for measurement #44"
        assert result.queue.reason == "waiting"
        assert result.queue.running[0].admission_wait == result.state.waiting_for
        assert result.queue.running[0].seconds > 0
        assert jobs._get(runtime, request).state == result.state
    recovered = jobs._get(runtime, request)
    assert recovered.state.phase == "running" and recovered.state.waiting_for is None


def test_a_shell_still_queued_answers_with_its_place_and_what_holds_the_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Red if a continuation looks like a timeout or hides the pool occupancy."""
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.shell.start"] = QUEUED_SHELL
    fake.responses["job.wait"] = {**QUEUED_SHELL, "timed_out": True}
    job_id = QUEUED_SHELL["job_id"]
    logs = Mock(
        side_effect=[
            log_read(61, job_id, None, ""),
            log_read(61, job_id, None, "", 4096),
            log_read(61, job_id, 1, "abc", 4096),
            log_read(61, job_id, 1, "abc", 4096),
        ]
    )
    monkeypatch.setattr(job_queries, "read_job_artifact", logs)
    started = call(
        server,
        "shell.run",
        {
            "checkout": {"project": "fixture"},
            "argv": ["claude", "-p", "more"],
            "wait": True,
            "wait_timeout_seconds": 2,
            "idempotency_key": "queued-1",
        },
    )
    data = started["data"]
    assert started["result"]["outcome"] == "ok", started
    assert data["outcome"] == "queued"
    assert data["continuation"] == {
        "ref": None,
        "task_id": 61,
        "job_id": "fixture-shell-bbbb2222",
    }
    queue = data["queue"]
    assert queue["position"] == 1 and queue["oldest_queued_seconds"] == 600
    holder = queue["occupied_by"][0]
    assert holder["ref"] == "sinnix://jobs/60" and holder["seconds"] == 1_800
    assert holder["command"] == "/bin/sh -c claude -p 'long work'"
    assert data["output"]["offset"] == 0
    assert logs.call_count == 1
    assert [c.operation for c in fake.calls] == [
        "job.shell.start",
        "job.wait",
    ]

    waited = call(
        server,
        "jobs.wait",
        {
            "target": {"task_id": 61, "job_id": "fixture-shell-bbbb2222"},
            "timeout_seconds": 2,
            "output_offset": 4_096,
        },
    )["data"]
    assert waited["outcome"] == "queued" and waited["queue"]["position"] == 1
    assert logs.call_args.kwargs["offset"] == 4_096

    # Caught up with a running job's log: the owner says there is nothing
    # further yet, and the answer still names where the next poll resumes.
    fake.responses["job.wait"] = {
        **QUEUED_SHELL,
        "state": {"phase": "running", "terminal": False, "exit_code": None},
        "timed_out": True,
    }
    resumed = call(
        server,
        "jobs.wait",
        {
            "target": {"task_id": 61, "job_id": "fixture-shell-bbbb2222"},
            "timeout_seconds": 2,
            "output_offset": 4_096,
        },
    )["data"]
    assert resumed["outcome"] == "running"
    assert resumed["output"]["content"] == "abc"
    assert resumed["output"]["next_offset"] == 4_099
    tail = call(
        server,
        "jobs.wait",
        {
            "target": {"task_id": 61, "job_id": "fixture-shell-bbbb2222"},
            "output_offset": -3,
        },
    )["data"]["output"]
    assert logs.call_args.kwargs["offset"] == -3
    assert tail["offset"] == 4096 and tail["next_offset"] == 4099
    assert "jobs.queues" in waited["next_actions"]


def test_queues_report_each_groups_occupancy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.queues"] = {"queues": [QUEUE]}
    page = call(server, "jobs.queues", {"groups": ["codex"]})
    assert page["result"]["outcome"] == "ok", page
    (row,) = page["data"]["queues"]
    assert row["group"] == "codex" and row["running_count"] == 1
    assert row["running"][0]["command"].endswith("'long work'")
    assert row["queued"][0]["ref"] == "sinnix://jobs/61"
    assert fake.calls[-1].arguments == {"groups": ["codex"]}


def test_remote_job_binding_is_visible_without_campaign_binding():
    from sinnix_agent_gateway.actions.jobs import _binding

    binding = _binding(
        {
            "binding": {
                "remote_run_id": "wfr_fixture",
                "actor": "sinnix-gateway:operator:wfr_fixture",
            }
        },
        None,
    )
    assert binding.remote_run_id == "wfr_fixture"
    assert binding.actor == "sinnix-gateway:operator:wfr_fixture"


@pytest.mark.parametrize(
    "action,projection",
    [("jobs.logs", None), ("jobs.get", "log"), ("jobs.get", "result")],
)
def test_pages_mask_both_edges_on_a_retained_attempt(
    tmp_path, monkeypatch, action, projection
):
    server, _, fake = make_server(tmp_path, monkeypatch)
    config = fake.config
    monkeypatch.setattr(pueue, "task", lambda _task_id: None)
    monkeypatch.setenv("FIXTURE_TOKEN", "abcde12345")
    path = config.inputs_dir / "fixture-job.json"
    path.parent.mkdir(parents=True)
    document = {
        "queue_task_id": 41,
        "working_directory": str(tmp_path),
        "log_path": str(config.jobs_dir / "fixture-job.log"),
        "result_path": str(config.jobs_dir / "fixture-job.result"),
    }
    path.write_text(json.dumps(document))
    for text in ("x=abcde12345!", "later attempt"):
        attempt = artifacts.begin(document, str(path))
        for key in ("log_path", "result_path"):
            Path(attempt[key]).write_text(text)
    target = {"task_id": 41, "job_id": "fixture-job"}
    request = {"target": target, "attempt": 1, "offset": 3, "max_bytes": 4}
    if projection:
        request.update(projection=projection, attempt_offset=1, attempt_limit=1)
    data = call(server, action, request)["data"]
    if projection:
        assert data["queue_present"] is False
        assert [row["attempt"] for row in data["attempts"]] == [2]
    if projection == "result":
        assert data["result"]["value"] is None
        page = data["result"]["page"]
        assert page["text"] == "REDA"
    else:
        page = data["log"] if projection else data
        assert page["content"] == "REDA"
    assert page.get("base64") is None
    exact = call(server, action, {**request, "representation": "binary"})["data"]
    exact = exact["result"]["page"] if projection == "result" else exact
    exact = exact["log"] if projection == "log" else exact
    assert base64.b64decode(exact["base64"]) == b"REDA"
    assert exact.get("content") is None and exact.get("text") is None
    assert page["attempt"] == data["attempt"] == 1
    assert (page["offset"], page["returned_bytes"], page["next_offset"]) == (3, 4, 7)


@pytest.mark.parametrize(
    "mismatch", ["task", "job", "attempt", "page_job", "page_attempt"]
)
def test_log_refuses_another_identity_before_returning_bytes(
    tmp_path, monkeypatch, mismatch
):
    server, _, _ = make_server(tmp_path, monkeypatch)
    read = log_read(41, "selected", 2, "other output")
    if mismatch == "task":
        read.job["task_id"] = 99
    elif mismatch == "job":
        read.job["job_id"] = read.page["job_id"] = "other"
    elif mismatch == "attempt":
        read.job["attempt"] = read.page["attempt"] = 3
    elif mismatch == "page_job":
        read.page["job_id"] = "other"
    else:
        read.page["attempt"] = 3
    monkeypatch.setattr(job_queries, "read_job_artifact", Mock(return_value=read))
    response = call(
        server,
        "jobs.logs",
        {"target": {"task_id": 41, "job_id": "selected"}, "attempt": 2},
    )
    assert response["error"]["code"] == "owner_failed"
    assert "other output" not in json.dumps(response)


def test_outage_without_a_retained_launch_is_unavailable(tmp_path, monkeypatch):
    server, _, _ = make_server(tmp_path, monkeypatch)
    monkeypatch.setattr(pueue, "task", Mock(side_effect=pueue.PueueError("offline")))
    request = {"target": {"task_id": 41, "job_id": "missing"}, "attempt": 1}
    for action in ("jobs.get", "jobs.logs"):
        response = call(server, action, request)
        assert response["error"]["code"] == "unavailable"


@pytest.mark.parametrize(
    "error,code",
    [
        (job_queries.JobError, "owner_failed"),
        (OSError, "owner_failed"),
        (pueue.PueueError, "unavailable"),
        (ValueError, "invalid_request"),
    ],
)
def test_job_read_errors_reach_the_client(tmp_path, monkeypatch, error, code):
    server, _, _ = make_server(tmp_path, monkeypatch)
    monkeypatch.setattr(job_queries, "get_job", Mock(side_effect=error("read failed")))
    response = call(server, "jobs.get", {"target": {"task_id": 41}})
    assert response["error"]["code"] == code


@pytest.mark.parametrize("representation", ["text", "binary"])
@pytest.mark.parametrize("text", ["plain line\n", "\x1b[1m\x00", "żółw 🦀\n"])
def test_a_large_log_pages_inside_the_response(
    tmp_path, monkeypatch, representation, text
):
    """Red if a page over the response bound is stored and loses its cursor."""
    server, runtime, fake = make_server(tmp_path, monkeypatch)
    monkeypatch.setattr(pueue, "task", lambda _task_id: None)
    config = fake.config
    path = config.inputs_dir / "fixture-job.json"
    path.parent.mkdir(parents=True)
    document = {
        "queue_task_id": 41,
        "working_directory": str(tmp_path),
        "log_path": str(config.jobs_dir / "fixture-job.log"),
        "result_path": str(config.jobs_dir / "fixture-job.result"),
    }
    path.write_text(json.dumps(document))
    original = (text * (400_000 // len(text.encode()))).encode()
    Path(artifacts.begin(document, str(path))["log_path"]).write_bytes(original)
    request = {
        "target": {"task_id": 41, "job_id": "fixture-job"},
        "representation": representation,
        "max_bytes": 262_144,
    }
    restored, offset = b"", 0
    while offset is not None:
        page = call(server, "jobs.logs", {**request, "offset": offset})["data"]
        assert page["offset"] == offset and page["returned_bytes"] > 0
        assert len(json.dumps(page)) < runtime.config.max_result_bytes * 2
        if representation == "binary":
            chunk = base64.b64decode(page["base64"])
        else:
            chunk = page["content"].encode()
        assert len(chunk) == page["returned_bytes"]
        restored += chunk
        offset = page["next_offset"]
    assert restored == original
