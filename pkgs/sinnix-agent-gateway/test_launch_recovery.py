"""Finding the job of a launch whose reply a gateway restart lost.

The launch runs through the real AgentCTL owner in a child process that dies
while it waits on pueue. Only the pueue daemon is a stand-in: a JSON file, so
the queue outlives the gateway process as the real daemon does.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agentctl import artifacts, launch, pueue, retention
from agentctl.config import Config
from conftest import call, error, ok
from sinnix_agent_gateway.app import Runtime, create_server
from sinnix_agent_gateway.config import GatewayConfig, ProjectConfig
from sinnix_agent_gateway.execution import LocalJobs

DESCRIPTOR = """
schema = 1

[project]
id = "fixture"
display_name = "Fixture"
root_markers = [".agentctl/project.toml"]

[environment]
kind = "none"
command = ["/bin/sh", "-c"]

[operations.verify]
description = "fixture verification"
exec = ["true"]
"""
KEY = "cloud-submit-1"
MARKER = "private-prompt-text"
CHECKOUT = {"checkout": {"project": "fixture"}, "idempotency_key": KEY}
SHELL = {**CHECKOUT, "argv": ["submit", MARKER], "wait": True}
OPERATION = {**CHECKOUT, "operation": "verify"}
REQUESTS = {"shell.run": SHELL, "operations.run": OPERATION}


class FileQueue:
    """The pueue calls a launch, lookup and read make, over one JSON file."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def rows(self) -> dict[int, dict[str, Any]]:
        if not self.path.exists():
            return {}
        return {int(key): row for key, row in json.loads(self.path.read_text()).items()}

    def store(self, rows: dict[int, dict[str, Any]]) -> None:
        self.path.write_text(json.dumps(rows))

    def add(self, *, group, label, command, working_directory, priority=0, **_rest):
        rows = self.rows()
        task_id = len(rows) + 41
        now = datetime.now(UTC).isoformat()
        rows[task_id] = asdict(
            pueue.Task(
                task_id=task_id,
                label=label,
                group=group,
                status="Running",
                result=None,
                exit_code=None,
                path=str(working_directory),
                dependencies=(),
                command=" ".join(command),
                priority=priority,
                enqueued_at=now,
                started_at=now,
            )
        )
        self.store(rows)
        return task_id

    def tasks(self) -> dict[int, pueue.Task]:
        return {
            key: pueue.Task(**{**row, "dependencies": tuple(row["dependencies"])})
            for key, row in self.rows().items()
        }

    def install(self, patch: Any) -> None:
        patch(pueue, "add", self.add)
        patch(pueue, "tasks", self.tasks)
        patch(pueue, "task", lambda task_id: self.tasks().get(task_id))
        patch(
            pueue,
            "live",
            lambda: pueue.Status(
                {key: task for key, task in self.tasks().items() if not task.terminal},
                {"disposable": {"status": "Running", "parallel_tasks": 1}},
            ),
        )


class Host:
    """One host's durable state; each `gateway` is a freshly started process."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.project = root / "project"
        self.queue = FileQueue(root / "pueue.json")
        self.config = Config(
            project_roots=(self.project,),
            event_spool=root / "events.jsonl",
            state_dir=root / "agentctl",
            agentctl_executable="/bin/true",
        )

    def gateway(self) -> tuple[Any, Runtime]:
        config = GatewayConfig(
            state_dir=self.root / "gateway",
            projects={
                "fixture": ProjectConfig(project_id="fixture", path=self.project)
            },
        )
        runtime = Runtime.create(config)
        runtime.jobs = LocalJobs(self.config)
        original = Runtime.create
        Runtime.create = classmethod(lambda _cls, _config: runtime)  # type: ignore[method-assign]
        try:
            return create_server(config), runtime
        finally:
            Runtime.create = original  # type: ignore[method-assign]

    def launch_input(self) -> Path:
        [path] = self.config.inputs_dir.glob("request-*.json")
        return path

    def finish(self, *, exit_code: int = 0) -> None:
        """The wrapper and pueued complete the job; no gateway takes part."""
        path = self.launch_input()
        document = json.loads(path.read_text())
        artifacts.begin(document, str(path))
        [attempt] = artifacts.attempts(document)
        Path(attempt["artifacts"]["log"]).write_text("submission acknowledged\n")
        Path(attempt["artifacts"]["outcome"]).write_text(
            json.dumps(
                {
                    "attempt": 1,
                    "outcome": "failure" if exit_code else "success",
                    "exit_code": exit_code,
                }
            )
        )
        rows = self.queue.rows()
        for row in rows.values():
            row.update(
                status="Done",
                result="Failed" if exit_code else "Success",
                exit_code=exit_code,
                ended_at=datetime.now(UTC).isoformat(),
            )
        self.queue.store(rows)

    def restart_during(self, action: str, point: str) -> None:
        """Run one call in a gateway process that dies at `point`."""
        crashed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, test_launch_recovery as t; t.die_during(*sys.argv[1:])",
                str(self.root),
                action,
                point,
            ],
            capture_output=True,
            text=True,
        )
        assert crashed.returncode == 37, crashed.stderr


def die_during(root: str, action: str, point: str) -> None:
    host = Host(Path(root))
    host.queue.install(setattr)

    def die(*_args: Any, **_kwargs: Any) -> None:
        os._exit(37)

    if point == "wait" and action == "shell.run":
        pueue.wait_for_completion = die  # type: ignore[assignment]
    elif point == "wait":
        # operations.run does not wait; its reply is lost once the owner returned.
        Runtime._success = die  # type: ignore[method-assign,assignment]
    elif point == "acknowledgement":
        launch._acknowledge_launch = die  # type: ignore[assignment]
    elif point == "submission":
        pueue.add = die  # type: ignore[assignment]
    elif point == "launch":
        launch.enqueue = die  # type: ignore[assignment]
    call(host.gateway()[0], action, REQUESTS[action])


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    host = Host(tmp_path)
    (host.project / ".agentctl").mkdir(parents=True)
    (host.project / ".agentctl" / "project.toml").write_text(DESCRIPTOR)
    host.queue.install(monkeypatch.setattr)
    return host


def recover(server: Any, action: str) -> dict[str, Any]:
    return ok(server, "audit.operation", {"action": action, "key": KEY})


@pytest.mark.parametrize("action", ["shell.run", "operations.run"])
@pytest.mark.parametrize("exit_code", [0, 3])
def test_a_job_that_finished_after_the_restart_is_found_and_read(
    host: Host, action: str, exit_code: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.restart_during(action, "wait")
    host.finish(exit_code=exit_code)
    submitted = host.queue.rows()
    launched = host.launch_input().read_bytes()

    def forbidden(**_arguments: Any) -> None:
        pytest.fail("a read must never submit")

    monkeypatch.setattr(pueue, "add", forbidden)
    server, runtime = host.gateway()
    before = runtime.audit.operation(action, KEY)
    found = recover(server, action)

    # The lost call keeps its own outcome; the job is separate evidence.
    assert found["state"] == "indeterminate" and found["response"] is None
    assert found["receipt_ref"] is None
    assert found["launch_evidence"] == "matched"
    job = found["job"]
    assert (job["task_id"], job["project_id"]) == (41, "fixture")
    assert job["job_id"] == host.launch_input().stem
    assert job["state"]["terminal"] is True and job["state"]["exit_code"] == exit_code
    assert found["next_actions"] == ["jobs.get", "jobs.logs"]
    # The command stays with the job's owner.
    assert MARKER not in json.dumps(found)

    read, log = job["reads"]
    result = ok(server, read["action"], read["input"])
    assert result["job_id"] == job["job_id"]
    assert result["state"]["exit_code"] == exit_code
    assert result["result"]["kind"] == "exit"
    assert (
        ok(server, log["action"], log["input"])["content"]
        == "submission acknowledged\n"
    )

    assert recover(server, action) == found
    assert runtime.audit.operation(action, KEY) == before
    assert host.queue.rows() == submitted and len(submitted) == 1
    assert host.launch_input().read_bytes() == launched


@pytest.mark.parametrize("action", ["shell.run", "operations.run"])
def test_a_job_still_running_is_followed_with_a_wait(host: Host, action: str) -> None:
    host.restart_during(action, "wait")
    server, _ = host.gateway()
    found = recover(server, action)
    assert found["state"] == "indeterminate"
    assert found["launch_evidence"] == "matched"
    assert found["job"]["state"]["phase"] == "running"
    assert found["job"]["state"]["terminal"] is False
    follow = found["job"]["reads"][0]
    assert follow["action"] == "jobs.wait"

    host.finish()
    waited = ok(server, follow["action"], follow["input"])
    assert waited["outcome"] == "terminal"
    assert waited["job"]["job_id"] == found["job"]["job_id"]
    assert recover(server, action)["job"]["state"]["phase"] == "succeeded"
    assert len(host.queue.rows()) == 1


@pytest.mark.parametrize(
    ("point", "evidence"),
    [
        # The queue accepted the task, but the launch record never learned it.
        ("acknowledgement", "matched"),
        # The launch record exists and the queue holds no such task.
        ("submission", "unacknowledged"),
        # The process ended before AgentCTL recorded anything.
        ("launch", "missing"),
    ],
)
def test_evidence_follows_how_far_the_launch_got(
    host: Host, point: str, evidence: str
) -> None:
    host.restart_during("shell.run", point)
    server, _ = host.gateway()
    submitted = host.queue.rows()
    found = recover(server, "shell.run")
    assert found["state"] == "indeterminate" and found["response"] is None
    assert found["launch_evidence"] == evidence
    assert (found["job"] is not None) == (evidence == "matched")
    if evidence != "matched":
        # The same request stays refused too: nothing proves it did not run.
        response = call(server, "shell.run", SHELL)
        assert response["error"]["code"] == "indeterminate"
        assert response["error"]["details"]["operation"] == {
            "action": "shell.run",
            "key": KEY,
        }
    assert host.queue.rows() == submitted


def test_contradicting_or_unreadable_evidence_names_no_job(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.restart_during("operations.run", "wait")
    server, _ = host.gateway()
    path = host.launch_input()
    document = json.loads(path.read_text())

    def evidence() -> str:
        found = recover(server, "operations.run")
        assert found["state"] == "indeterminate" and found["job"] is None
        return found["launch_evidence"]

    for change in (
        {"idempotency_key": "gateway-another-request"},
        # The same key answered an earlier request, before the audit store was
        # reset. That request's job says nothing about this call.
        {"enqueued_at": "2020-01-01T00:00:00+00:00"},
        {"enqueued_at": None},
    ):
        path.write_text(json.dumps({**document, **change}))
        assert evidence() == "conflicting", change
        # Repeating the request must not claim that job as its success either.
        assert error(server, "operations.run", OPERATION) == "indeterminate"
    path.write_text("not json")
    assert evidence() == "conflicting"
    path.write_text(json.dumps(document))

    def unreachable(_task_id: int) -> None:
        raise pueue.PueueError("daemon unreachable")

    with monkeypatch.context() as patch:
        patch.setattr(pueue, "task", unreachable)
        assert evidence() == "unavailable"
        assert recover(server, "operations.run")["next_actions"] == ["audit.operation"]
    assert recover(server, "operations.run")["launch_evidence"] == "matched"
    assert len(host.queue.rows()) == 1


def test_a_cleaned_or_archived_job_keeps_its_answer(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.restart_during("shell.run", "wait")
    host.finish()
    server, _ = host.gateway()
    monkeypatch.setattr(pueue, "remove", lambda _ids: host.queue.store({}))
    job_id = host.launch_input().stem
    launch.clean(host.config, 41, job_id)
    cleaned = recover(server, "shell.run")
    assert cleaned["launch_evidence"] == "matched"
    assert cleaned["job"]["state"]["phase"] == "succeeded"
    for read in cleaned["job"]["reads"]:
        ok(server, read["action"], read["input"])

    document = json.loads(host.launch_input().read_text())
    host.launch_input().unlink()
    entry = {
        "job_id": job_id,
        "launch": {key: document[key] for key in document if key != "environment"},
        "attempts": [{"attempt": 1, "outcome": {"outcome": "success", "exit_code": 0}}],
    }
    monkeypatch.setattr(
        retention, "archived", lambda _config, name: entry if name == job_id else None
    )
    archived = recover(server, "shell.run")
    assert archived["launch_evidence"] == "matched"
    assert archived["job"]["state"]["exit_code"] == 0
    [read] = archived["job"]["reads"]
    assert ok(server, read["action"], read["input"])["job_id"] == job_id


def test_only_an_interrupted_launch_asks_the_owner(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, runtime = host.gateway()
    reply = call(server, "operations.run", OPERATION)
    assert reply["result"]["outcome"] == "ok", reply

    def forbidden(_key: str) -> None:
        pytest.fail("this outcome needs no owner lookup")

    monkeypatch.setattr(runtime.jobs, "reconcile_start", forbidden)
    confirmed = recover(server, "operations.run")
    assert confirmed["state"] == "confirmed" and confirmed["response"] == reply
    assert confirmed["launch_evidence"] is None and confirmed["job"] is None
    assert (
        confirmed["receipt_ref"]
        == f"sinnix://receipts/{reply['receipt']['receipt_id']}"
    )
    assert confirmed["next_actions"] == []
    # An unclaimed key stays unknown and reveals nothing about the owner.
    unknown = recover(server, "shell.run")
    assert unknown["state"] == "unknown" and unknown["launch_evidence"] is None
    # A call still running is pending, and an effect with no launch identity
    # has no job to look for.
    runtime.audit.claim_idempotency("shell.run", KEY, "a" * 64)
    assert recover(server, "shell.run")["state"] == "pending"
    runtime.audit.release_idempotency("shell.run", KEY)
    runtime.audit.claim_idempotency("files.change", KEY, "a" * 64)
    runtime.audit.abandon_idempotency("files.change", KEY)
    other = recover(server, "files.change")
    assert other["state"] == "indeterminate" and other["launch_evidence"] is None


def test_repeating_the_request_after_recovery_reuses_the_single_launch(
    host: Host,
) -> None:
    host.restart_during("shell.run", "wait")
    host.finish()
    server, _ = host.gateway()
    found = recover(server, "shell.run")
    again = call(server, "shell.run", SHELL)
    assert again["data"]["job_id"] == found["job"]["job_id"]
    assert again["data"]["outcome"] == "terminal"
    confirmed = recover(server, "shell.run")
    assert confirmed["state"] == "confirmed" and confirmed["response"] == again
    assert len(host.queue.rows()) == 1
