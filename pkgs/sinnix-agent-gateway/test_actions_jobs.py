"""Typed job actions over a recorded LocalJobs stand-in."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import DirectJobs, call
from pydantic import ValidationError
from sinnix_agent_gateway import server as server_module
from sinnix_agent_gateway.actions import contexts, jobs, waits
from sinnix_agent_gateway.app import Runtime, create_server
from sinnix_agent_gateway.config import GatewayConfig, ProjectConfig
from sinnix_agent_gateway.locators import JobLocator

OWNED = (*jobs.ACTIONS, *waits.ACTIONS, *contexts.ACTIONS)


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
    fake = FakeJobs()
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
    "checkout": {"path": "/mnt/nvme-1tb/development/worktree/fixture-feature-packet-fixture-7"},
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


def test_get_returns_summary_log_range_and_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.get"] = DONE
    fake.responses["job.logs"] = lambda args: {
        "task_id": "41",
        "content": "abcdef"[args["offset"] : args["offset"] + args["max_bytes"]],
        "offset": args["offset"],
        "max_bytes": args["max_bytes"],
        "truncated": args["offset"] + args["max_bytes"] < 6,
    }
    fake.responses["job.result"] = {**DONE, "kind": "artifact", "value": {"passed": 3}}

    summary = call(server, "jobs.get", {"target": {"task_id": 41}})["data"]
    assert (
        summary["ref"] == "sinnix://jobs/41"
        and summary["state"]["phase"] == "succeeded"
    )
    assert summary["log"] is None and summary["result"] is None
    assert summary["binding"]["beads"] == ["fixture-7", "fixture-8"]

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
        "attempt": None,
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
        "page": None,
    }
    assert [c.operation for c in fake.calls] == [
        "job.get",
        "job.get",
        "job.logs",
        "job.logs",
        "job.get",
        "job.result",
    ]

    fake.responses["job.get"] = {**DONE, "task_id": "99"}
    mismatch = call(server, "jobs.get", {"target": {"task_id": 41}})
    assert mismatch["error"]["code"] == "owner_failed"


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
    fake.responses["job.logs"] = {
        "task_id": "41",
        "job_id": job_id,
        "attempt": 2,
        "content": "complete",
    }
    response = call(
        server,
        "jobs.wait",
        {
            "target": {"task_id": 41, "job_id": job_id},
            "attempt": requested_attempt,
            "output_offset": 0,
        },
    )["data"]
    wait, logs = fake.calls[-2:]
    assert wait.arguments.get("attempt") == requested_attempt
    assert logs.arguments["attempt"] == 2
    assert response["job"]["attempt"] == response["output"]["attempt"] == 2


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


def test_clean_and_cancel_address_the_job_the_reference_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    job_id = "fixture-worker-abcd1234"
    fake.responses["job.get"] = {**DONE, "job_id": job_id}
    fake.responses["job.cancel"] = {
        **DONE,
        "job_id": job_id,
        "cancel_requested": True,
        "already_terminal": True,
    }
    fake.responses["job.clean"] = {
        **DONE,
        "job_id": job_id,
        "cleaned": True,
        "removed": ["/state/inputs/fixture-worker-abcd1234.json"],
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
    assert all(request.arguments.get("job_id") == job_id for request in fake.calls)

    cleaned = call(
        server,
        "jobs.clean",
        {
            "target": {"task_id": 41, "job_id": job_id},
            "idempotency_key": "clean-1",
        },
    )["data"]
    assert cleaned["removed"] == ["/state/inputs/fixture-worker-abcd1234.json"]


def test_cancel_checks_the_phase_and_reports_the_stopped_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.get"] = RUNNING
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
    assert [c.operation for c in fake.calls] == ["job.get"]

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
        "parameters": {},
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


def test_shell_run_is_operator_only_and_keeps_cwd_inside_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, runtime, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.shell.start"] = {
        **DONE,
        "task_id": "51",
        "label": "fixture:shell",
        "operation": "shell",
        "group": "shell-quick",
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
    assert started["data"]["group"] == "shell-quick"
    assert started["data"]["pool"] == "quick"
    assert started["data"]["outcome"] == "terminal"
    submitted = fake.calls[-1].arguments
    assert len(submitted.pop("request_digest")) == 64
    assert submitted == {
        "project_id": "fixture",
        "checkout_id": "default",
        "argv": ["git", "status"],
        "cwd": "sub",
        "group": "shell-quick",
        "timeout_seconds": 60,
        "result": "exit-status",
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


QUEUE = {
    "group": "shell-long",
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
    "group": "shell-long",
    "state": {"phase": "queued", "terminal": False, "exit_code": None},
    "queue": {
        **QUEUE,
        "position": 1,
        "ahead": [],
        "waiting_for": [],
        "occupied_by": QUEUE["running"],
    },
}


def test_shell_run_starts_agent_clis_in_the_long_lane_and_reads_in_the_quick_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Red if an agent launch lands in the pool quick reads use."""
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.shell.start"] = lambda arguments: {
        **DONE,
        "task_id": "70",
        "label": "fixture:shell",
        "operation": "shell",
        "group": arguments["group"],
    }
    cases = (
        (
            ["bash", "-lc", "claude -p 'review' > out.log"],
            "auto",
            "shell-long",
            "agent-cli:claude",
        ),
        (["rg", "claude", "."], "auto", "shell-quick", "default"),
        (["make", "all"], "long", "shell-long", "declared"),
    )
    for index, (argv, pool, group, reason) in enumerate(cases):
        started = call(
            server,
            "shell.run",
            {
                "checkout": {"project": "fixture"},
                "argv": argv,
                "pool": pool,
                "idempotency_key": f"pool-{index}",
            },
        )
        assert started["result"]["outcome"] == "ok", started
        assert fake.calls[-1].arguments["group"] == group
        # No ceiling requested: none is sent, and the owner applies its watchdog.
        assert fake.calls[-1].arguments["timeout_seconds"] is None
        assert started["data"]["pool_reason"] == reason


def test_a_shell_still_queued_answers_with_its_place_and_what_holds_the_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Red if a continuation looks like a timeout or hides the pool occupancy."""
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.shell.start"] = QUEUED_SHELL
    fake.responses["job.wait"] = {**QUEUED_SHELL, "timed_out": True}
    fake.responses["job.logs"] = {
        **QUEUED_SHELL,
        "content": "",
        "returned_bytes": 0,
        "truncated": False,
        "next_offset": None,
    }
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
    assert [c.operation for c in fake.calls][-3:] == [
        "job.shell.start",
        "job.wait",
        "job.logs",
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
    assert fake.calls[-1].operation == "job.logs"
    assert fake.calls[-1].arguments["offset"] == 4_096

    # Caught up with a running job's log: the owner says there is nothing
    # further yet, and the answer still names where the next poll resumes.
    fake.responses["job.wait"] = {
        **QUEUED_SHELL,
        "state": {"phase": "running", "terminal": False, "exit_code": None},
        "timed_out": True,
    }
    fake.responses["job.logs"] = {
        **QUEUED_SHELL,
        "content": "abc",
        "returned_bytes": 3,
        "truncated": False,
        "next_offset": None,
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
    assert "jobs.queues" in waited["next_actions"]


def test_queues_report_each_groups_occupancy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.queues"] = {"queues": [QUEUE]}
    page = call(server, "jobs.queues", {"groups": ["shell-long"]})
    assert page["result"]["outcome"] == "ok", page
    (row,) = page["data"]["queues"]
    assert row["group"] == "shell-long" and row["running_count"] == 1
    assert row["running"][0]["command"].endswith("'long work'")
    assert row["queued"][0]["ref"] == "sinnix://jobs/61"
    assert fake.calls[-1].arguments == {"groups": ["shell-long"]}


def test_remote_job_binding_is_visible_without_campaign_binding():
    from sinnix_agent_gateway.actions.jobs import _binding

    binding = _binding(
        {
            "binding": {
                "remote_run_id": "wfr_fixture",
                "actor": "sinnix-gateway:operator:wfr_fixture",
            }
        }
    )
    assert binding.remote_run_id == "wfr_fixture"
    assert binding.actor == "sinnix-gateway:operator:wfr_fixture"
