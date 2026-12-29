"""Queue cleanup preserves terminal results and exact job output."""

import fcntl
import json
import shlex
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agentctl import artifacts, job_queries, launch, pueue
from agentctl.projects import load_project_adapter
from conftest import read_launch


def completed(fake, config, root):
    project = load_project_adapter(root)
    started = launch.start_operation(config, project, project.operation("verify"))
    task = fake.task(started["task_id"])
    written = read_launch(config, task)
    log = Path(written["log_path"])
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("original output\n")
    result = Path(written["result_path"])
    result.write_bytes(b'{"original": 9223372036854775807}')
    fake.succeed(task.task_id)
    return task, log, result


def add_newer(queue, root):
    """Cleanup always keeps the newest row, so give the queue another one."""
    return queue.add(
        group="default",
        label="fixture:newer",
        command=("true",),
        stashed=True,
        working_directory=root,
    )


def test_terminal_cleanup_releases_queue_only_preserving_raw_outputs(
    fake_pueue, config, project_root
):
    task, log, result = completed(fake_pueue, config, project_root)
    ended_at = "2026-09-03T08:10:00+00:00"
    fake_pueue._set(task.task_id, ended_at=ended_at)
    add_newer(fake_pueue, project_root)
    input_path = job_queries.launch_input_path(task)
    before = json.loads(input_path.read_bytes())
    output_before = (log.read_bytes(), result.read_bytes())
    cleaned = launch.clean_terminal(config)
    assert [row["task_id"] for row in cleaned] == [task.task_id]
    assert fake_pueue.task(task.task_id) is None
    retained = json.loads(input_path.read_bytes())
    assert retained.pop("terminal_without_attempt") == {
        "phase": "succeeded",
        "terminal": True,
        "exit_code": 0,
        "result": "Success",
        "started_at": task.started_at,
        "ended_at": ended_at,
    }
    assert retained == before
    assert (log.read_bytes(), result.read_bytes()) == output_before
    waited = job_queries.wait(
        task.task_id, config=config, job_id=job_queries.job_id_of(task)
    )
    assert (waited["phase"], waited["attempt"], waited["queue_present"]) == (
        "succeeded",
        0,
        False,
    )
    assert (
        job_queries.logs(config, task.task_id, job_id=job_queries.job_id_of(task))
        == "original output\n"
    )


def test_hourly_cleanup_keeps_recent_ids_and_tasks_without_a_known_finish(
    fake_pueue, config, project_root
):
    old, _, _ = completed(fake_pueue, config, project_root)
    recent, _, _ = completed(fake_pueue, config, project_root)
    boundary, _, _ = completed(fake_pueue, config, project_root)
    unknown, _, _ = completed(fake_pueue, config, project_root)
    running, _, _ = completed(fake_pueue, config, project_root)
    for task, stamp in [
        (old, "2026-11-15T11:59:59+00:00"),
        (recent, "2026-11-16T11:00:00+00:00"),
        (boundary, "2026-11-15T12:00:00+00:00"),
        (unknown, None),
    ]:
        fake_pueue._tasks[task.task_id] = replace(
            fake_pueue.task(task.task_id), ended_at=stamp
        )
    fake_pueue.running(running.task_id)
    now = datetime(2026, 11, 16, 12, tzinfo=UTC)

    removed = launch.clean_terminal(config, now=now)

    assert [row["task_id"] for row in removed] == [old.task_id]
    assert set(fake_pueue._tasks) == {
        recent.task_id,
        boundary.task_id,
        unknown.task_id,
        running.task_id,
    }
    assert (
        job_queries.get_job(recent.task_id, config, job_queries.job_id_of(recent))[
            "task_id"
        ]
        == recent.task_id
    )
    project = load_project_adapter(project_root)
    next_job = launch.start_operation(config, project, project.operation("verify"))
    assert next_job["task_id"] > running.task_id


def test_gateway_shell_rows_leave_after_an_hour_but_the_newest_id_stays(
    fake_pueue, config, project_root
):
    ended = {
        "old shell": ("fixture:shell", "2026-11-16T10:59:59+00:00"),
        "recent shell": ("fixture:shell", "2026-11-16T11:00:00+00:00"),
        "declared": ("fixture:verify", "2026-11-16T10:59:59+00:00"),
        "newest": ("fixture:shell", "2026-11-10T00:00:00+00:00"),
    }
    ids = {}
    for name, (label, stamp) in ended.items():
        task, _, _ = completed(fake_pueue, config, project_root)
        fake_pueue._set(task.task_id, label=label, ended_at=stamp)
        ids[name] = task.task_id

    removed = launch.clean_terminal(config, now=datetime(2026, 11, 16, 12, tzinfo=UTC))

    assert [row["task_id"] for row in removed] == [ids["old shell"]]


def test_mass_cleanup_batches_calls_and_skips_locked_or_unattributable_rows(
    fake_pueue, config, project_root, monkeypatch
):
    tasks = [completed(fake_pueue, config, project_root) for _ in range(7)]
    newer = add_newer(fake_pueue, project_root)
    old = "2026-09-03T08:10:00+00:00"
    for task, _, _ in tasks:
        fake_pueue._set(task.task_id, ended_at=old)
    busy, busy_log, _ = tasks[0]
    missing, _, _ = tasks[1]
    job_queries.launch_input_path(missing).unlink()
    wrong_id, _, _ = tasks[2]
    path = job_queries.launch_input_path(wrong_id)
    launch.write_input(path, {**read_launch(config, wrong_id), "queue_task_id": 999})
    # Simulate a native identity change after the initial scan. The replacement
    # names a different input with the same basename and the same queue ID.
    replaced, _, _ = tasks[4]
    logs = {task.task_id: log for task, log, _ in tasks}
    ids_read = []
    removals = []
    flock = fcntl.flock

    def read(ids):
        ids_read.append(tuple(ids))
        if replaced.task_id in ids:
            other_path = project_root / job_queries.launch_input_path(replaced).name
            fake_pueue._set(
                replaced.task_id, command=shlex.join(("agentctl-run", str(other_path)))
            )
        return fake_pueue.tasks_by_ids(ids)

    def remove(ids):
        for task_id in ids:
            allocation_lock = artifacts.root_for(logs[task_id]) / ".allocation.lock"
            with (
                allocation_lock.open("a") as retry_lock,
                pytest.raises(BlockingIOError),
            ):
                flock(retry_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        removals.append(tuple(ids))
        fake_pueue.remove(ids)

    monkeypatch.setattr(pueue, "tasks_by_ids", read)
    monkeypatch.setattr(pueue, "remove", remove)
    monkeypatch.setattr(launch, "CLEAN_BATCH_SIZE", 3)
    root = artifacts.root_for(busy_log)
    root.mkdir(exist_ok=True)
    with (root / ".allocation.lock").open("a") as held_by_retry:
        flock(held_by_retry, fcntl.LOCK_EX)

        def require_nonblocking_lock(file, flags):
            assert flags == fcntl.LOCK_EX | fcntl.LOCK_NB
            flock(file, flags)

        monkeypatch.setattr(fcntl, "flock", require_nonblocking_lock)
        result = launch.clean_terminal(config, now=datetime(2026, 9, 5, tzinfo=UTC))

    expected = [tasks[i][0].task_id for i in (3, 5, 6)]
    assert [row["task_id"] for row in result] == expected
    assert removals == [tuple(expected[:2]), tuple(expected[2:])]
    assert max(map(len, ids_read)) == 3
    assert set(fake_pueue.tasks()) == {
        busy.task_id,
        missing.task_id,
        wrong_id.task_id,
        replaced.task_id,
        newer,
    }


def _native_completed(config, tmp_path, name):
    wrapper = tmp_path / "agentctl-run"
    wrapper.write_text("#!/bin/sh\nexit 23\n")
    wrapper.chmod(0o700)
    path = config.inputs_dir / f"fixture-{name}.json"
    log = config.jobs_dir / f"fixture-{name}.log"
    launch.write_input(path, {"job_id": path.stem, "log_path": str(log)})
    task_id = pueue.add(
        group="default",
        label=f"fixture:{name}",
        command=(str(wrapper), str(path)),
        working_directory=tmp_path,
    )
    return pueue.wait(task_id, timeout_seconds=5)


def test_mass_cleanup_rechecks_native_restarts_and_id_reuse(
    live_pueue, config, tmp_path, monkeypatch
):
    stashed = _native_completed(config, tmp_path, "stashed")
    retried = _native_completed(config, tmp_path, "retried")
    stable = _native_completed(config, tmp_path, "stable")
    replaced = _native_completed(config, tmp_path, "replaced")
    read = pueue.tasks_by_ids
    write = launch.write_input

    def change_before_locked_read(ids):
        if stashed.task_id in ids:
            pueue._run(["restart", "--in-place", "--stashed", str(stashed.task_id)])
            pueue.remove([replaced.task_id])
            reused = pueue.add(
                group="default",
                label="fixture:foreign",
                command=("true",),
                stashed=True,
                working_directory=tmp_path,
            )
            assert reused == replaced.task_id
        return read(ids)

    def retry_during_evidence_write(path, document):
        if path == job_queries.launch_input_path(retried):
            pueue.restart(retried.task_id)
            pueue.wait(retried.task_id, timeout_seconds=5)
        write(path, document)

    monkeypatch.setattr(pueue, "tasks_by_ids", change_before_locked_read)
    monkeypatch.setattr(launch, "write_input", retry_during_evidence_write)
    result = launch.clean_terminal(config, now=datetime.now(UTC) + timedelta(days=2))
    monkeypatch.setattr(pueue, "tasks_by_ids", read)

    assert [row["task_id"] for row in result] == [stable.task_id]
    assert pueue.task(stashed.task_id).status == "Stashed"
    retry = pueue.task(retried.task_id)
    assert retry.terminal and retry.ended_at != retried.ended_at
    assert pueue.task(replaced.task_id).label == "fixture:foreign"
    assert pueue.task(stable.task_id) is None
    retained = job_queries.get_job(
        stable.task_id, config, job_queries.job_id_of(stable)
    )
    assert (retained["attempt"], retained["exit_code"], retained["queue_present"]) == (
        0,
        23,
        False,
    )


def test_mass_cleanup_reports_only_removals_accepted_by_native_daemon(
    live_pueue, config, tmp_path, monkeypatch
):
    blocked = _native_completed(config, tmp_path, "blocked")
    stable = _native_completed(config, tmp_path, "stable")
    newer = add_newer(pueue, tmp_path)
    remove = pueue.remove
    dependent = None

    def add_dependent_then_remove(ids):
        nonlocal dependent
        dependent = pueue.add(
            group="default",
            label="fixture:dependent",
            command=("true",),
            after=(blocked.task_id,),
            stashed=True,
            working_directory=tmp_path,
        )
        remove(ids)

    monkeypatch.setattr(pueue, "remove", add_dependent_then_remove)
    now = datetime.now(UTC) + timedelta(days=2)
    result = launch.clean_terminal(config, now=now)

    assert [row["task_id"] for row in result] == [stable.task_id]
    assert set(pueue.tasks()) == {blocked.task_id, newer, dependent}
    # A dependency visible at scan time keeps its prerequisite out of the batch.
    assert launch.clean_terminal(config, now=now) == []


def test_cleanup_retains_queue_terminal_of_an_allocated_attempt_without_outcome(
    fake_pueue, config, project_root
):
    """A wrapper that died after allocating attempt 1 left only Pueue's result."""
    project = load_project_adapter(project_root)
    started = launch.start_operation(config, project, project.operation("verify"))
    task = fake_pueue.task(started["task_id"])
    begun = datetime.now(UTC)
    fake_pueue._set(task.task_id, started_at=(begun - timedelta(seconds=1)).isoformat())
    artifacts.begin(read_launch(config, task), "fixture-input")
    fake_pueue.fail(task.task_id, exit_code=137)
    fake_pueue._set(task.task_id, ended_at=(begun + timedelta(minutes=1)).isoformat())
    add_newer(fake_pueue, project_root)
    job_id = job_queries.job_id_of(task)
    assert job_queries.get_job(task.task_id, config, job_id)["attempt"] == 1

    cleaned = launch.clean_terminal(config, now=begun + timedelta(days=2))
    assert [row["task_id"] for row in cleaned] == [task.task_id]
    assert fake_pueue.task(task.task_id) is None

    for view in (
        job_queries.get_job(task.task_id, config, job_id),
        job_queries.wait(task.task_id, config=config, job_id=job_id),
        job_queries.wait(task.task_id, config=config, job_id=job_id, attempt=1),
    ):
        assert view["attempt"] == 1
        assert (view["phase"], view["terminal"], view["exit_code"]) == (
            "failed",
            True,
            137,
        )
        # Queue evidence of the wrapper's end, not a command receipt.
        assert view["terminal_evidence"] == "queue"
        assert "outcome" not in view
