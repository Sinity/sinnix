"""Old job records move into verified archives and stay readable."""

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest
from agentctl import job_queries, launch, resources, retention
from agentctl.projects import load_project_adapter
from conftest import read_launch
from test_resources import sample

DAY = 86400


def finished(fake, config, root, *, age_days, outcome="success"):
    project = load_project_adapter(root)
    started = launch.start_operation(config, project, project.operation("verify"))
    task = fake.task(started["task_id"])
    written = read_launch(config, task)
    directory = Path(written["log_path"]).with_suffix(".attempts") / "1"
    directory.mkdir(parents=True)
    (directory / "attempt.json").write_text(
        json.dumps({"attempt": 1, "started_at": task.started_at})
    )
    (directory / "output.log").write_text("bulky output\n" * 100)
    (directory / "output.outcome").write_text(
        json.dumps(
            {"attempt": 1, "outcome": outcome, "exit_code": 0, "memory_peak_mib": 7}
        )
    )
    job_id = job_queries.job_id_of(task)
    fake.succeed(task.task_id)
    launch.clean(config, task.task_id, job_id)
    stamp = time.time() - age_days * DAY
    age(config, job_id, stamp)
    return job_id, task.task_id


def age(config, job_id, stamp):
    for top in [
        *config.jobs_dir.glob(f"{job_id}*"),
        *config.inputs_dir.glob(f"{job_id}*"),
    ]:
        for path in [top, *top.rglob("*")]:
            os.utime(path, (stamp, stamp), follow_symlinks=False)


def entries(config, job_id):
    return [
        path
        for directory in (config.jobs_dir, config.inputs_dir)
        for path in directory.glob(f"{job_id}*")
    ]


def test_archived_request_keeps_its_launch_time_and_rejects_changed_arguments(
    fake_pueue, config, project_root
):
    project = load_project_adapter(project_root)

    def start(*args):
        return launch.start_operation(
            config,
            project,
            project.operation("verify"),
            idempotency_key="retained",
            extra_argv=args,
        )

    first = start()
    task = fake_pueue.task(first["task_id"])
    submitted = read_launch(config, task)["enqueued_at"]
    assert start()["launched_at"] == submitted
    fake_pueue.succeed(task.task_id)
    launch.clean(config, task.task_id)
    age(config, first["job_id"], time.time() - 20 * DAY)
    assert retention.prune(config, keep_per_operation=0)["archived"] == 1
    retained = start()
    assert retained["archived"] and retained["launched_at"] == submitted
    with pytest.raises(job_queries.JobError, match="different launch request"):
        start("changed")
    assert len(fake_pueue.added) == 1


def test_old_records_move_to_history_and_stay_readable(
    fake_pueue, config, project_root
):
    old, old_task = finished(fake_pueue, config, project_root, age_days=20)
    recent, _ = finished(fake_pueue, config, project_root, age_days=2)
    report = retention.prune(config)
    assert (report["archived"], report["selected"]) == (1, 1)
    assert entries(config, old) == []
    assert entries(config, recent)
    (month,) = (config.state_dir / "history").iterdir()
    entry = json.loads(month.read_text())
    assert "environment" not in entry["launch"]
    assert entry["attempts"][0]["log_bytes"] == len("bulky output\n" * 100)
    archive = config.state_dir / entry["archive"]
    with sqlite3.connect(archive) as connection:
        paths = {row[0] for row in connection.execute("SELECT path FROM members")}
    # The full launch input, including its environment, is archived.
    assert f"inputs/{old}.json" in paths
    assert f"jobs/{old}.attempts/1/output.log" in paths
    assert job_queries.logs(config, old_task, old) == "bulky output\n" * 100
    view = job_queries.get_job(-1, config, old)
    assert (view["archived"], view["phase"], view["task_id"]) == (
        True,
        "succeeded",
        old_task,
    )
    assert view["outcome"]["memory_peak_mib"] == 7


@pytest.mark.parametrize("archived", [False, True])
def test_reused_number_reads_the_old_job_but_cannot_control_its_replacement(
    fake_pueue, config, project_root, archived, monkeypatch
):
    old, number = finished(fake_pueue, config, project_root, age_days=20)
    if archived:
        assert retention.prune(config, keep_per_operation=0)["archived"] == 1
        with pytest.raises(
            job_queries.JobError, match="only for attempt 1, requested 2"
        ):
            job_queries.get_job(number, config, old, attempt=2)
    fake_pueue.reset_state()
    project = load_project_adapter(project_root)
    new = launch.start_operation(config, project, project.operation("check"))
    assert new["task_id"] == number and new["job_id"] != old
    view = job_queries.get_job(number, config, old)
    assert (view["phase"], view["attempt"]) == ("succeeded", 1)
    assert job_queries.logs(config, number, old) == "bulky output\n" * 100
    assert job_queries.logs(config, number, old, attempt=1) == "bulky output\n" * 100
    monkeypatch.setenv("FIXTURE_TOKEN", "bulky output")
    page = job_queries.read_job_artifact(
        config, number, old, attempt=1, offset=1, limit=4
    ).page
    assert (page["job_id"], page["text"], page["next_offset"]) == (old, "REDA", 5)
    for read in (
        lambda: job_queries.get_job(number + 1, config, old),
        lambda: job_queries.logs(config, number + 1, old),
    ):
        with pytest.raises(job_queries.JobError, match="does not match"):
            read()
    with pytest.raises(job_queries.JobError, match="does not match job"):
        launch.cancel(config, number, job_id=old)
    with pytest.raises(job_queries.JobError, match="does not match job"):
        launch.clean(config, number, old)
    assert job_queries.get_job(number, config)["job_id"] == new["job_id"]
    assert not fake_pueue.killed and fake_pueue.removed == [number]


def test_count_bound_keeps_newest_and_skips_queued(fake_pueue, config, project_root):
    jobs = [
        finished(fake_pueue, config, project_root, age_days=2 + i)[0] for i in range(3)
    ]
    project = load_project_adapter(project_root)
    queued = launch.start_operation(config, project, project.operation("verify"))
    report = retention.prune(config, keep_per_operation=1)
    assert report["archived"] == 2
    assert (
        entries(config, jobs[0])
        and not entries(config, jobs[1])
        and not entries(config, jobs[2])
    )
    assert entries(config, queued["job_id"])


def test_fresh_records_are_never_selected(fake_pueue, config, project_root):
    job_id, _ = finished(fake_pueue, config, project_root, age_days=0)
    assert (
        retention.prune(config, max_age_days=0, keep_per_operation=0)["archived"] == 0
    )
    assert entries(config, job_id)


def test_estimates_survive_archival(config, fake_pueue, monkeypatch):
    path = sample(config, "fixture-check-aaaa", 30, 300)
    (path.parent / "attempt.json").write_text(
        json.dumps({"attempt": 1, "started_at": "2026-09-01T00:00:00+00:00"})
    )
    launch_input = config.inputs_dir / "fixture-check-aaaa.json"
    launch_input.parent.mkdir(parents=True, exist_ok=True)
    launch_input.write_text(
        json.dumps(
            {
                "job_id": "fixture-check-aaaa",
                "project_id": "fixture",
                "label": "fixture:check",
            }
        )
    )
    before = resources.histories(config, "fixture", ["check"])["check"]
    stamp = time.time() - 30 * DAY
    for item in (launch_input, path, path.parent, path.parent.parent):
        os.utime(item, (stamp, stamp))
    assert retention.prune(config)["archived"] == 1
    assert not path.exists()
    # The advisory clock expires during the archive scan. An explicit
    # query afterwards must still see the complete uncached history.
    with monkeypatch.context() as patch:
        clock = iter([0, 0.01, 1])
        patch.setattr(resources.time, "monotonic", lambda: next(clock, 1))
        partial = resources.histories(config, "fixture", ["check"], advisory=True)
        assert partial["check"].incomplete and not partial["check"].durations
    after = resources.histories(config, "fixture", ["check"])["check"]
    assert after == before and after.peaks == (300,)


def test_cached_result_pointer_goes_with_its_job(fake_pueue, config, project_root):
    job_id, _ = finished(fake_pueue, config, project_root, age_days=20)
    pointer = config.state_dir / "results" / "key"
    pointer.parent.mkdir()
    pointer.write_text(job_id)
    assert retention.prune(config)["result_keys_removed"] == 1
    assert not pointer.exists()


def test_unreadable_member_keeps_the_record(fake_pueue, config, project_root):
    job_id, _ = finished(fake_pueue, config, project_root, age_days=20)
    fifo = config.jobs_dir / f"{job_id}.attempts" / "1" / "pipe"
    os.mkfifo(fifo)
    age(config, job_id, time.time() - 20 * DAY)
    report = retention.prune(config)
    assert (report["archived"], report["skipped"]) == (0, 1)
    assert fifo.exists() and entries(config, job_id)


def test_clean_command_reports_the_archive(
    fake_pueue, config, project_root, monkeypatch, capsys
):
    from agentctl import cli

    finished(fake_pueue, config, project_root, age_days=30)
    monkeypatch.setattr(cli, "load_config", lambda *_: config)
    assert (
        cli.main(["job", "clean", "--all-terminal", "--archive-records", "--json"]) == 0
    )
    captured = capsys.readouterr()
    assert json.loads(captured.out)["archive"]["archived"] == 1
    assert "archived 1 of 1 job record(s)" in captured.err
