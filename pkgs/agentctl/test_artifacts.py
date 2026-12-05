"""Execution preservation through the public launch/read/clean interfaces."""

from __future__ import annotations

import base64
import json
import os
import sys
from pathlib import Path

import pytest
from agentctl import artifacts, job_queries, launch, pueue, run
from agentctl.config import Config
from agentctl.projects import load_project_adapter
from conftest import FakePueue, read_launch


def execute(config, fake_pueue, project_root, *, stdout="first", exit_code=0):
    project = load_project_adapter(project_root)
    job = launch.enqueue(
        config,
        project=project,
        operation="verify",
        label="fixture:verify",
        group="pytest",
        argv=[
            sys.executable,
            "-c",
            f"import sys; print({stdout!r}); sys.exit({exit_code})",
        ],
        working_directory=project_root,
        timeout_seconds=30,
        result_kind="json",
        environment={"PATH": os.environ["PATH"]},
    )
    document = read_launch(config, fake_pueue.task(job["task_id"]))
    # Execute synthetic fixture commands without a systemd unit.
    document.pop("pool")
    return job, document


def test_retry_preserves_complete_outputs_outcomes_and_reads_after_clean(
    config: Config,
    fake_pueue: FakePueue,
    project_root: Path,
):
    job, document = execute(
        config,
        fake_pueue,
        project_root,
        stdout=json.dumps({"payload": "x" * 100_000}),
        exit_code=7,
    )
    input_path = str(job_queries.launch_input_path(fake_pueue.task(job["task_id"])))
    assert run.run(document, launch_input=input_path) == 7
    first = job_queries.result(config, job["task_id"])
    assert first["attempt"] == 1
    assert first["value"] is None
    assert not first["page"]["complete"]
    canonical = Path(first["artifacts"]["result"])
    original = canonical.read_bytes()
    assert json.loads(original) == {"payload": "x" * 100_000}
    first_outcome = Path(first["artifacts"]["outcome"]).read_bytes()
    document["argv"] = [
        sys.executable,
        "-c",
        "import sys; print('{\"second\": true}'); print('diagnostics', file=sys.stderr)",
    ]
    assert run.run(document, launch_input=input_path) == 0
    second = job_queries.result(config, job["task_id"])
    assert second["attempt"] == 2 and second["value"] == {"second": True}
    assert canonical.read_bytes() == original
    assert Path(first["artifacts"]["outcome"]).read_bytes() == first_outcome
    assert (
        job_queries.result(config, job["task_id"], attempt=1)["outcome"]["exit_code"]
        == 7
    )
    assert job_queries.logs(config, job["task_id"], attempt=2).strip() == "diagnostics"
    restored = bytearray()
    offset = 0
    while True:
        page = job_queries.read_job_artifact(
            config,
            job["task_id"],
            artifact="result",
            attempt=1,
            offset=offset,
            limit=17001,
        )
        restored.extend(base64.b64decode(page["base64"]))
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    assert bytes(restored) == original
    fake_pueue.succeed(job["task_id"])
    cleaned = launch.clean(config, job["task_id"], job["job_id"])
    assert cleaned["retained"]
    archived = job_queries.result(config, job["task_id"], job["job_id"], attempt=1)
    assert archived["queue_present"] is False
    assert archived["attempt_count"] == 2
    assert archived["outcome"]["exit_code"] == 7
    assert canonical.read_bytes() == original


def test_interrupted_attempt_partial_output_survives_the_next_invocation(
    config: Config,
    fake_pueue: FakePueue,
    project_root: Path,
    monkeypatch,
):
    job, document = execute(config, fake_pueue, project_root)
    original = run._run_bare

    def interrupt(argv, launch_input, environment, stdout, log):
        stdout.write(b'{"partial":')
        log.write(b"interrupted diagnostics")
        raise KeyboardInterrupt

    monkeypatch.setattr(run, "_run_bare", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run.run(document, launch_input="fixture-input")
    partial = job_queries.get_job(job["task_id"], config)
    monkeypatch.setattr(run, "_run_bare", original)
    assert run.run(document, launch_input="fixture-input") == 0
    assert Path(partial["artifacts"]["result"]).read_bytes() == b'{"partial":'
    assert Path(partial["artifacts"]["log"]).read_bytes() == b"interrupted diagnostics"
    assert not Path(partial["artifacts"]["outcome"]).exists()
    assert job_queries.get_job(job["task_id"], config)["attempt"] == 2


def test_durable_idempotent_request_reconciles_acceptance_and_survives_clean(
    config: Config,
    fake_pueue: FakePueue,
    project_root: Path,
):
    project = load_project_adapter(project_root)
    first = launch.start_operation(
        config,
        project,
        project.operation("verify"),
        idempotency_key="fixture-request",
    )
    again = launch.start_operation(
        config,
        project,
        project.operation("verify"),
        idempotency_key="fixture-request",
    )
    assert first["job_id"] == again["job_id"] and again["reused"]
    assert len(fake_pueue.added) == 1
    fake_pueue.succeed(first["task_id"])
    launch.clean(config, first["task_id"])
    retained = launch.lookup_operation_request(config, "fixture-request")
    assert retained["job_id"] == first["job_id"]
    assert retained["queue_present"] is False
    with pytest.raises(job_queries.JobError, match="different launch request"):
        launch.start_operation(
            config,
            project,
            project.operation("verify"),
            idempotency_key="fixture-request",
            extra_argv=("changed",),
        )


def test_keyed_shell_launch_reuses_exact_job_and_refuses_changed_request(
    config: Config, fake_pueue: FakePueue, project_root: Path
):
    project = load_project_adapter(project_root)
    arguments = {
        "project": project,
        "operation": "shell",
        "label": "fixture:shell",
        "group": "pytest",
        "argv": ["echo", "fixture"],
        "working_directory": project_root,
        "timeout_seconds": 30,
        "result_kind": "exit",
        "environment": {},
    }
    first = launch.enqueue_request(
        config, idempotency_key="shell-key", request_digest="original", **arguments
    )
    again = launch.enqueue_request(
        config, idempotency_key="shell-key", request_digest="original", **arguments
    )
    assert again["job_id"] == first["job_id"]
    assert len(fake_pueue.added) == 1
    with pytest.raises(job_queries.JobError, match="identity mismatch"):
        launch.enqueue_request(
            config, idempotency_key="shell-key", request_digest="changed", **arguments
        )
    assert len(fake_pueue.added) == 1


def test_keyed_shell_launch_recovers_lost_queue_ack_without_duplicate(
    config: Config, fake_pueue: FakePueue, project_root: Path, monkeypatch
):
    project = load_project_adapter(project_root)
    real_add = pueue.add

    def uncertain(**kwargs):
        real_add(**kwargs)
        raise pueue.PueueError("acknowledgement lost")

    monkeypatch.setattr(pueue, "add", uncertain)
    arguments = {
        "idempotency_key": "shell-accepted",
        "request_digest": "original",
        "project": project,
        "operation": "shell",
        "label": "fixture:shell",
        "group": "pytest",
        "argv": ["echo", "fixture"],
        "working_directory": project_root,
        "timeout_seconds": 30,
        "result_kind": "exit",
        "environment": {},
    }
    with pytest.raises(launch.EnqueueUncertain):
        launch.enqueue_request(config, **arguments)
    recovered = launch.enqueue_request(config, **arguments)
    assert recovered["reused"] and recovered["task_id"] == 1
    assert len(fake_pueue.added) == 1

    fake_pueue.succeed(recovered["task_id"])
    launch.clean(config, recovered["task_id"], recovered["job_id"])
    retained = launch.enqueue_request(config, **arguments)
    assert retained["reused"] and retained["task_id"] == recovered["task_id"]
    assert retained["queue_present"] is False
    assert len(fake_pueue.added) == 1


def test_idempotent_request_does_not_repeat_an_uncertain_submission(
    config: Config,
    fake_pueue: FakePueue,
    project_root: Path,
    monkeypatch,
):
    project = load_project_adapter(project_root)
    calls = []

    def uncertain(**kwargs):
        calls.append(kwargs)
        raise pueue.PueueError("connection lost")

    monkeypatch.setattr(pueue, "add", uncertain)
    for _ in range(2):
        with pytest.raises(launch.EnqueueUncertain):
            launch.start_operation(
                config,
                project,
                project.operation("verify"),
                idempotency_key="uncertain",
            )
    assert len(calls) == 1


def test_idempotent_request_recovers_lost_acknowledgement_without_duplicate(
    config: Config,
    fake_pueue: FakePueue,
    project_root: Path,
    monkeypatch,
):
    project = load_project_adapter(project_root)
    real_add = pueue.add

    def uncertain(**kwargs):
        real_add(**kwargs)
        raise pueue.PueueError("acknowledgement lost")

    monkeypatch.setattr(pueue, "add", uncertain)
    with pytest.raises(launch.EnqueueUncertain):
        launch.start_operation(
            config, project, project.operation("verify"), idempotency_key="accepted"
        )
    recovered = launch.start_operation(
        config, project, project.operation("verify"), idempotency_key="accepted"
    )
    assert recovered["reused"] and recovered["task_id"] == 1
    assert len(fake_pueue.added) == 1


@pytest.mark.usefixtures("recording_systemctl")
def test_cancel_attempt_guard_rejects_a_newer_retry_before_mutating_queue(
    config: Config,
    fake_pueue: FakePueue,
    project_root: Path,
    monkeypatch,
):
    monkeypatch.setattr(pueue, "status", lambda: pueue.Status(fake_pueue.tasks(), {}))
    job, document = execute(config, fake_pueue, project_root)
    assert job_queries.get_job(job["task_id"], config)["attempt"] == 0
    assert job_queries.snapshot_jobs(10, config)["jobs"][0]["attempt"] == 0
    assert run.run(document, launch_input="fixture-input") == 0
    assert job_queries.snapshot_jobs(10, config)["jobs"][0]["attempt"] == 1
    with pytest.raises(job_queries.JobError, match="attempt changed"):
        launch.cancel(config, job["task_id"], job_id=job["job_id"], expected_attempt=0)
    assert not fake_pueue.killed and not fake_pueue.removed
    fake_pueue.queue(job["task_id"])
    cancelled = launch.cancel(
        config, job["task_id"], job_id=job["job_id"], expected_attempt=1
    )
    assert cancelled["state"] == "removed"
    assert job_queries.result(config, job["task_id"], job["job_id"])["attempt"] == 1


def test_cancel_allows_the_wrapper_to_finish_saving_its_output(
    config, fake_pueue, project_root, monkeypatch
):
    import subprocess
    import threading

    job, document = execute(config, fake_pueue, project_root)
    task = fake_pueue.task(job["task_id"])
    input_path = job_queries.launch_input_path(task)
    running = threading.Event()
    stopped = threading.Event()
    failures = []

    def workload(*args):
        running.set()
        assert stopped.wait(5)
        return run.Outcome.CANCELLED, run.CANCELLED_EXIT_CODE

    real_run = subprocess.run
    systemctl_calls = []
    unit = run.unit_for(input_path, task.group)

    def systemctl(command, **kwargs):
        if command[0] != "systemctl":
            return real_run(command, **kwargs)
        systemctl_calls.append(command[2])
        assert command == ["systemctl", "--user", "stop", unit]
        assert run.cancel_marker_for(document["log_path"]).exists()
        stopped.set()
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(run, "_run_bare", workload)
    monkeypatch.setattr(run, "git_observation", lambda *_a: {"status": "unavailable"})
    monkeypatch.setattr(launch.subprocess, "run", systemctl)

    def wrapper():
        try:
            status = run.run(document, launch_input=str(input_path))
            assert status == run.CANCELLED_EXIT_CODE
            fake_pueue.fail(job["task_id"], exit_code=status)
        except BaseException as error:
            failures.append(error)

    thread = threading.Thread(target=wrapper)

    def wait_for_wrapper(task_id, *, timeout_seconds):
        assert stopped.is_set()
        thread.join(5)
        assert not thread.is_alive(), repr(failures)
        return fake_pueue.task(task_id)

    monkeypatch.setattr(pueue, "wait", wait_for_wrapper)
    thread.start()
    try:
        assert running.wait(5), repr(failures)
        result = launch.cancel(
            config,
            job["task_id"],
            job_id=job["job_id"],
            expected_attempt=1,
            finish_seconds=0.5,
        )
    finally:
        stopped.set()
        thread.join(2)
    assert not thread.is_alive() and not failures
    assert systemctl_calls == ["stop"]
    assert not fake_pueue.killed, (
        "cancellation killed the wrapper before it saved output"
    )
    assert result["outcome"]["outcome"] == "cancelled"
    assert result["outcome"]["cancellation"]["attempt"] == 1
    assert not run.cancel_marker_for(document["log_path"]).exists()
    events = [json.loads(line) for line in config.event_spool.read_text().splitlines()]
    assert events[-1]["phase"] == "finished" and events[-1]["outcome"] == "cancelled"


@pytest.mark.parametrize("retry", ["allocated", "starting"])
def test_cancel_does_not_kill_a_newer_retry(
    config, fake_pueue, project_root, monkeypatch, recording_systemctl, retry
):
    from dataclasses import replace

    from agentctl import artifacts

    job, document = execute(config, fake_pueue, project_root)
    task = fake_pueue.task(job["task_id"])
    input_path = str(job_queries.launch_input_path(task))
    first = artifacts.begin(document, input_path)
    path = run.outcome_path_for(first["log_path"])

    def restart(task_id, *, timeout_seconds):
        path.write_text('{"attempt":1,"outcome":"cancelled","exit_code":130}')
        if retry == "allocated":
            artifacts.begin(document, input_path)
        else:
            fake_pueue._tasks[task_id] = replace(
                task, started_at="2026-09-03T08:00:02+00:00"
            )
        raise pueue.PueueTimeout("fixture wrapper did not finish")

    monkeypatch.setattr(pueue, "wait", restart)
    with pytest.raises(
        job_queries.JobError, match="attempt changed during cancellation"
    ):
        launch.cancel(
            config,
            task.task_id,
            job_id=job["job_id"],
            expected_attempt=1,
            finish_seconds=0,
        )
    assert fake_pueue.killed == []
    assert json.loads(path.read_text())["attempt"] == 1
    assert artifacts.cancellation(Path(document["log_path"]), 1)["attempt"] == 1


def test_cancel_can_kill_only_the_same_running_wrapper(
    config, fake_pueue, project_root, monkeypatch
):
    import subprocess

    from agentctl import artifacts

    job, document = execute(config, fake_pueue, project_root)
    task = fake_pueue.task(job["task_id"])
    artifacts.begin(document, str(job_queries.launch_input_path(task)))
    monkeypatch.setattr(
        launch.subprocess,
        "run",
        lambda command, **_kw: subprocess.CompletedProcess(
            command, 0, stdout="", stderr=""
        ),
    )
    launch.cancel(
        config,
        task.task_id,
        job_id=job["job_id"],
        expected_attempt=1,
        finish_seconds=0,
    )
    assert fake_pueue.killed == [task.task_id]
    assert artifacts.cancellation(Path(document["log_path"]), 1)["attempt"] == 1


def test_cancel_preserves_output_already_saved_by_the_same_wrapper(
    config, fake_pueue, project_root, monkeypatch
):
    import subprocess

    from agentctl import artifacts

    job, document = execute(config, fake_pueue, project_root)
    task = fake_pueue.task(job["task_id"])
    allocated = artifacts.begin(document, str(job_queries.launch_input_path(task)))
    path = run.outcome_path_for(allocated["log_path"])
    previous = b'{"attempt":1,"outcome":"cancelled","exit_code":130}'
    path.write_bytes(previous)
    monkeypatch.setattr(
        launch.subprocess,
        "run",
        lambda command, **_kw: subprocess.CompletedProcess(
            command, 0, stdout="", stderr=""
        ),
    )
    fake_pueue.finish_when_waited(
        task.task_id, lambda fake: fake.fail(task.task_id, exit_code=130)
    )
    result = launch.cancel(
        config,
        task.task_id,
        job_id=job["job_id"],
        expected_attempt=1,
        finish_seconds=0,
    )
    assert not fake_pueue.killed
    assert result["outcome"]["attempt"] == 1
    assert path.read_bytes() == previous
    assert (
        json.loads(run.cancel_marker_for(document["log_path"]).read_text())["attempt"]
        == 1
    )


def test_cancel_before_retry_allocation_targets_the_new_attempt(
    config, fake_pueue, project_root, recording_systemctl, tmp_path
):
    job, document = execute(config, fake_pueue, project_root)
    task = fake_pueue.task(job["task_id"])
    input_path = job_queries.launch_input_path(task)
    first = artifacts.begin(document, str(input_path))
    run.outcome_path_for(first["log_path"]).write_text(
        '{"attempt":1,"outcome":"success","exit_code":0}'
    )
    metadata = Path(first["log_path"]).parent / "attempt.json"
    record = json.loads(metadata.read_text())
    record["started_at"] = "2026-09-03T08:00:01+00:00"
    metadata.write_text(json.dumps(record))
    fake_pueue.fail(task.task_id, exit_code=1)
    fake_pueue.restart(task.task_id)
    fake_pueue.running(task.task_id)
    fake_pueue._set(task.task_id, started_at="2026-09-03T08:00:02+00:00")

    cancelled = launch.cancel(
        config, task.task_id, job_id=job["job_id"], finish_seconds=0
    )
    marker = run.cancel_marker_for(document["log_path"])
    assert json.loads(marker.read_text()) == {"attempt": 2}
    assert cancelled["cancellation"]["attempt"] == 2
    launch.clean(config, task.task_id, job["job_id"])
    archived = job_queries.get_job(task.task_id, config, job["job_id"])
    assert archived["phase"] == "cancelled" and archived["queue_present"] is False
    assert archived["cancellation"]["attempt"] == 2
    assert (
        job_queries.get_job(task.task_id, config, job["job_id"], attempt=1)["outcome"][
            "outcome"
        ]
        == "success"
    )

    side_effect = tmp_path / "unexpected-command"
    document["argv"] = ["touch", str(side_effect)]
    assert run.run(document, launch_input=str(input_path)) == run.CANCELLED_EXIT_CODE
    assert side_effect.exists() is False
    result = job_queries.get_job(task.task_id, config, job["job_id"], attempt=2)
    assert result["outcome"]["cancellation"]["attempt"] == 2
    assert (
        job_queries.get_job(task.task_id, config, job["job_id"], attempt=1)["outcome"][
            "outcome"
        ]
        == "success"
    )
