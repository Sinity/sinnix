"""The CLI: every verb reaches its function in-process and prints one document."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

import pytest
from agentctl import (
    artifacts,
    cli,
    exits,
    job_commands,
    job_queries,
    operator_view,
    pueue,
    run,
)
from agentctl.config import Config
from conftest import (
    FakePueue,
    child_environment,
    read_launch,
    write_project,
)


@pytest.fixture
def cli_config(
    tmp_path: Path, config: Config, monkeypatch: pytest.MonkeyPatch
) -> Config:
    location = tmp_path / "agentctl.json"
    location.write_text(
        json.dumps(
            {
                "project_roots": [str(root) for root in config.project_roots],
                "event_spool": str(config.event_spool),
                "state_dir": str(config.state_dir),
                "agentctl": config.agentctl_executable,
            }
        )
    )
    monkeypatch.setenv("AGENTCTL_CONFIG", str(location))
    return config


def test_job_start_get_logs_and_wait_round_trip(
    fake_pueue: FakePueue, cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["job", "start", "fixture", "check", "--", "--flag"]) == 0
    captured = capsys.readouterr()
    started = json.loads(captured.out)
    assert started["task_id"] == 1 and started["phase"] == "running"
    first, second = captured.err.splitlines()[:2]
    assert first.startswith("fixture:check for ") and first.endswith(
        " at no Git revision"
    )
    assert second.startswith("job 1 fixture:check running since ")
    assert fake_pueue.added[0]["label"] == "fixture:check"

    assert cli.main(["job", "list", "--project", "fixture"]) == 0
    listed = capsys.readouterr().out
    assert "fixture:check" in listed and "age" in listed and "disposable" in listed
    assert cli.main(["job", "list", "--project", "fixture", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["label"] == "fixture:check"

    fake_pueue.finish_when_waited(1, lambda fake: fake.succeed(1))
    assert cli.main(["job", "wait", "1"]) == 0
    assert "succeeded" in capsys.readouterr().out
    assert cli.main(["--json", "job", "wait", "1", "--job-id", started["job_id"]]) == 0
    assert json.loads(capsys.readouterr().out)["phase"] == "succeeded"

    assert cli.main(["job", "get", "1"]) == 0
    line = capsys.readouterr().out
    assert line.startswith("job 1 fixture:check succeeded finished ")


@pytest.mark.parametrize(
    "payload, value_format, value",
    [
        (b'{"passed": 1}', "json", {"passed": 1}),
        (b"null", "json", None),
        (b'{"passed":', "text", '{"passed":'),
        (b'"\xff"', "text", '"\ufffd"'),
        (b"NaN", "text", "NaN"),
        (None, None, None),
        (b'"' + b"x" * job_commands.DEFAULT_ARTIFACT_PAGE_BYTES + b'"', None, None),
    ],
    ids=["json", "null", "malformed", "encoding", "nonfinite", "missing", "large"],
)
def test_wait_result_matches_the_bounded_result_view(
    payload, value_format, value, fake_pueue, cli_config, capsys
):
    assert cli.main(["job", "start", "fixture", "verify"]) == 0
    job_id = json.loads(capsys.readouterr().out)["job_id"]
    task = fake_pueue.task(1)
    invocation = artifacts.begin(read_launch(cli_config, task), "")
    if payload is not None:
        Path(invocation["result_path"]).write_bytes(payload)
    Path(run.outcome_path_for(Path(invocation["log_path"]))).write_text(
        json.dumps({"attempt": 1, "outcome": "success", "exit_code": 0})
    )
    fake_pueue.succeed(1)
    selection = ["1", "--job-id", job_id, "--attempt", "1", "--json"]

    assert cli.main(["job", "wait", *selection, "--result"]) == exits.EXIT_OK
    waited = json.loads(capsys.readouterr().out)
    assert cli.main(["job", "result", *selection]) == exits.EXIT_OK
    assert waited == json.loads(capsys.readouterr().out)
    assert (waited["value_format"], waited["value"]) == (value_format, value)
    page = waited["page"]
    assert page["available"] == (payload is not None)
    assert page["complete"] == (value_format is not None)
    if payload and len(payload) > job_commands.DEFAULT_ARTIFACT_PAGE_BYTES:
        assert page["returned_bytes"] == page["next_offset"]
        assert page["returned_bytes"] == job_commands.DEFAULT_ARTIFACT_PAGE_BYTES
        assert cli.main(["job", "wait", *selection[:-1], "--result"]) == exits.EXIT_OK
        assert f"agentctl job result 1 --job-id {job_id} --attempt 1 --json" in (
            capsys.readouterr().out
        )


@pytest.mark.parametrize("explicit", [False, True])
def test_wait_result_keeps_the_attempt_and_failure_log_when_a_retry_finishes(
    explicit, fake_pueue, cli_config, monkeypatch, capsys
):
    assert cli.main(["job", "start", "fixture", "verify"]) == 0
    job_id = json.loads(capsys.readouterr().out)["job_id"]
    launch = read_launch(cli_config, fake_pueue.task(1))
    first = artifacts.begin(launch, "")
    observations = []
    receipt_reads = []
    read_outcome = job_queries.read_outcome

    def task(task_id):
        observations.append(task_id)
        assert len(observations) <= 2
        return fake_pueue.task(task_id)

    def receipt(path, limit):
        receipt_reads.append(path.parent.name)
        return read_outcome(path, limit)

    def retry(fake):
        Path(first["result_path"]).write_text('{"passed": 0}')
        Path(first["log_path"]).write_text("error: first attempt failed\n")
        run.outcome_path_for(Path(first["log_path"])).write_text(
            json.dumps({"attempt": 1, "outcome": "failed", "exit_code": 7})
        )
        fake.fail(1, exit_code=7)
        fake.restart(1)
        fake._set(1, status="Running", started_at=datetime.now(UTC).isoformat())
        second = artifacts.begin(launch, "")
        Path(second["result_path"]).write_text('{"passed": 1}')
        run.outcome_path_for(Path(second["log_path"])).write_text(
            json.dumps({"attempt": 2, "outcome": "success", "exit_code": 0})
        )
        fake.succeed(1)

    fake_pueue.finish_when_waited(1, retry)
    monkeypatch.setattr(pueue, "task", task)
    monkeypatch.setattr(job_queries, "read_outcome", receipt)
    command = ["job", "wait", "1", "--job-id", job_id, "--result", "--json"]
    if explicit:
        command += ["--attempt", "1"]
    assert cli.main(command) == exits.EXIT_JOB_NOT_SUCCEEDED
    output = capsys.readouterr()
    job = json.loads(output.out)
    assert (job["attempt"], job["phase"], job["exit_code"]) == (1, "failed", 7)
    assert job["value"] == {"passed": 0}
    assert "error: first attempt failed" in output.err
    assert observations == [1, 1]
    assert receipt_reads == ["1", "1"]


@pytest.mark.parametrize("terminal", [False, True])
def test_wait_result_projects_only_terminal_output_at_wait_deadline(
    terminal, fake_pueue, cli_config, monkeypatch, capsys
):
    assert cli.main(["job", "start", "fixture", "verify"]) == 0
    job_id = json.loads(capsys.readouterr().out)["job_id"]
    invocation = artifacts.begin(read_launch(cli_config, fake_pueue.task(1)), "")
    Path(invocation["result_path"]).write_text('{"passed": 1}')

    def wait(task_id, *, timeout_seconds):
        assert timeout_seconds == 1
        if terminal:
            run.outcome_path_for(Path(invocation["log_path"])).write_text(
                json.dumps({"attempt": 1, "outcome": "success", "exit_code": 0})
            )
            fake_pueue.succeed(task_id)
        raise pueue.PueueTimeout("fixture deadline")

    monkeypatch.setattr(pueue, "wait_for_completion", wait)
    command = [
        "job",
        "wait",
        "1",
        "--job-id",
        job_id,
        "--attempt",
        "1",
        "--timeout-seconds",
        "1",
        "--result",
        "--json",
    ]
    assert cli.main(command) == (
        exits.EXIT_OK if terminal else exits.EXIT_JOB_NOT_SUCCEEDED
    )
    result = json.loads(capsys.readouterr().out)
    assert result["attempt"] == 1
    if terminal:
        assert result["value"] == {"passed": 1}
        assert "wait_timed_out" not in result
    else:
        assert result["wait_timed_out"] is True
        assert "page" not in result and "value" not in result


def test_partial_result_requires_json_with_the_selected_attempt(
    fake_pueue: FakePueue, cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["job", "start", "fixture", "verify"]) == 0
    started = json.loads(capsys.readouterr().out)
    task = fake_pueue.task(started["task_id"])
    launch = read_launch(cli_config, task)
    execution = artifacts.begin(launch, "")
    result = Path(execution["result_path"])
    result.write_text('{"accepted": true}')

    assert cli.main(["job", "result", "1", "--limit", "4"]) == 1
    partial = capsys.readouterr()
    assert partial.out == ""
    selection = f"--job-id {started['job_id']} --attempt 1"
    command = f"agentctl job result 1 {selection} --offset 0 --limit 4 --json"
    assert command in partial.err
    assert str(result) not in partial.err

    assert cli.main(shlex.split(command)[1:]) == 0
    page = json.loads(capsys.readouterr().out)["page"]
    assert page["text"] == '{"ac' and page["next_offset"] == 4

    result.write_text("null")
    assert cli.main(["job", "result", "1", "--limit", "4"]) == 0
    assert capsys.readouterr().out == "null\n"


def test_log_page_names_the_selected_attempt_and_continuation(
    fake_pueue: FakePueue, cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["job", "start", "fixture", "verify"]) == 0
    started = json.loads(capsys.readouterr().out)

    assert cli.main(["job", "logs", "1"]) == 0
    pending = capsys.readouterr()
    assert "no attempt selected" in pending.err
    assert f"agentctl job logs 1 --job-id {started['job_id']}" in pending.err

    task = fake_pueue.task(started["task_id"])
    launch = read_launch(cli_config, task)
    execution = artifacts.begin(launch, "")
    log = Path(execution["log_path"])
    log.write_text("one\ntwo\n")
    assert cli.main(["job", "logs", "1", "--limit", "4"]) == 0
    first = capsys.readouterr()
    selection = f"--job-id {started['job_id']} --attempt 1"
    assert first.out.strip() == "one"
    command = f"agentctl job logs 1 {selection} --offset 4 --limit 4"
    assert command in first.err
    assert str(log) not in first.err

    assert cli.main(["job", "logs", "1", "--limit", "4", "--json"]) == 0
    machine = capsys.readouterr()
    assert machine.err == ""
    assert json.loads(machine.out)["next_offset"] == 4

    retry = artifacts.begin(launch, "")
    Path(retry["log_path"]).write_text("new\nlog\n")
    assert cli.main(shlex.split(command)[1:]) == 0
    assert capsys.readouterr().out.strip() == "two"


@pytest.mark.parametrize("verb", ["cancel", "retry"])
def test_job_controls_refuse_discarded_operation_arguments(
    monkeypatch: pytest.MonkeyPatch, verb: str
) -> None:
    def dispatch(*_args: object) -> int:
        pytest.fail("invalid command reached a mutation")

    monkeypatch.setattr(cli, "_dispatch", dispatch)
    with pytest.raises(SystemExit) as refused:
        cli.main(["job", verb, "42", "--", "unexpected"])
    assert refused.value.code == 2


@pytest.mark.usefixtures("recording_systemctl")
def test_cli_cancel_before_start_retains_not_started_across_reads(
    fake_pueue: FakePueue, cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["job", "start", "fixture", "check"]) == 0
    started = json.loads(capsys.readouterr().out)
    fake_pueue.queue(started["task_id"])
    assert (
        cli.main(
            [
                "job",
                "cancel",
                str(started["task_id"]),
                "--job-id",
                started["job_id"],
            ]
        )
        == 0
    )
    cancelled = json.loads(capsys.readouterr().out)
    assert cancelled["phase"] == "cancelled" and cancelled["started"] is False
    for _ in range(2):
        assert (
            cli.main(
                [
                    "--json",
                    "job",
                    "get",
                    str(started["task_id"]),
                    "--job-id",
                    started["job_id"],
                ]
            )
            == 0
        )
        document = json.loads(capsys.readouterr().out)
        assert document["phase"] == "cancelled"
        assert document["started"] is False
        assert document["cancellation"]["started"] is False
        assert document["cancellation"]["stopped"] is True


def test_job_list_is_newest_first_and_bounded_unless_all(
    fake_pueue: FakePueue, cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    from agentctl.operator_view import DEFAULT_JOB_ROWS

    for _ in range(DEFAULT_JOB_ROWS + 3):
        assert cli.main(["job", "start", "fixture", "check"]) == 0
        capsys.readouterr()
    assert cli.main(["--json", "job", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [row["task_id"] for row in listed][:3] == [
        DEFAULT_JOB_ROWS + 3,
        DEFAULT_JOB_ROWS + 2,
        DEFAULT_JOB_ROWS + 1,
    ]
    assert len(listed) == DEFAULT_JOB_ROWS
    assert cli.main(["--json", "job", "list", "--all"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == DEFAULT_JOB_ROWS + 3
    assert cli.main(["job", "list"]) == 0
    # The fixture tasks started on 2026-09-03, which is not today: the date shows.
    assert "09-03 " in capsys.readouterr().out


def test_job_snapshot_bounds_terminal_history_without_hiding_active_jobs(
    fake_pueue: FakePueue,
    cli_config: Config,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for _ in range(80):
        task_id = fake_pueue.add(
            group="normal",
            label="fixture:history",
            command=("true",),
            working_directory=cli_config.project_roots[0],
        )
        fake_pueue.succeed(task_id)
    running = fake_pueue.add(
        group="agent",
        label="fixture:worker:run",
        command=("true",),
        working_directory=cli_config.project_roots[0],
    )
    queued = fake_pueue.add(
        group="agent",
        label="fixture:queued",
        command=("true",),
        working_directory=cli_config.project_roots[0],
        after=(running,),
    )
    monkeypatch.setattr(
        pueue,
        "status",
        lambda: pueue.Status(
            fake_pueue.tasks(),
            {
                name: {
                    "status": "Paused" if name in fake_pueue.paused else "Running",
                    "parallel_tasks": parallel,
                }
                for name, parallel in fake_pueue.groups.items()
            },
        ),
    )

    assert cli.main(["--json", "job", "snapshot", "--limit", "3"]) == 0
    snapshot = json.loads(capsys.readouterr().out)
    assert [row["task_id"] for row in snapshot["jobs"][:2]] == [queued, running]
    # A queued row says why it waits, from the same queue snapshot.
    assert snapshot["jobs"][0]["wait"] == {
        "reason": "dependencies",
        "waiting_for": [running],
        "group": "agent",
    }
    assert "wait" not in snapshot["jobs"][1]
    assert snapshot["groups"]["agent"]["running"] == 1
    assert snapshot["groups"]["agent"]["queued"] == 1
    assert snapshot["groups"]["normal"]["terminal"] == 80
    assert snapshot["coverage"] == {
        "active": {"total": 2, "returned": 2},
        "terminal": {"total": 80, "returned": 1},
    }
    assert snapshot["omitted"] == {"total": 79, "active": 0, "terminal": 79}
    assert cli.main(["job", "snapshot", "--limit", "101"]) == exits.EXIT_REFUSED
    assert "between 1 and 100" in capsys.readouterr().err


def test_job_start_infers_the_project_from_the_working_directory(
    fake_pueue: FakePueue,
    cli_config: Config,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(cli_config.project_roots[0])
    assert cli.main(["job", "start", "check", "--", "--flag"]) == 0
    assert json.loads(capsys.readouterr().out)["label"] == "fixture:check"
    assert read_launch(cli_config, fake_pueue.task(1))["argv"][-1] == "--flag"
    assert cli.main(["job", "start", "--project", "fixture", "check"]) == 0
    assert json.loads(capsys.readouterr().out)["label"] == "fixture:check"
    assert cli.main(["job", "start", str(cli_config.project_roots[0]), "check"]) == 0
    assert json.loads(capsys.readouterr().out)["label"] == "fixture:check"


def test_job_start_with_wait_reports_a_failure_in_the_exit_status(
    fake_pueue: FakePueue, cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_pueue.finish_when_waited(1, lambda fake: fake.fail(1, exit_code=3))
    assert (
        cli.main(["job", "start", "fixture", "check", "--wait"])
        == exits.EXIT_JOB_NOT_SUCCEEDED
    )
    captured = capsys.readouterr()
    assert json.loads(captured.out)["phase"] == "failed"
    assert "failed exit 3" in captured.err


def test_singleton_operation_refuses_a_second_job(
    fake_pueue: FakePueue, cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    descriptor = cli_config.project_roots[0] / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text().replace(
            'description = "Fixture check"\n',
            'description = "Fixture check"\nsingleton = true\n',
        )
    )
    assert cli.main(["job", "start", "fixture", "check"]) == exits.EXIT_OK
    capsys.readouterr()
    assert cli.main(["job", "start", "fixture", "check"]) == exits.EXIT_REFUSED
    assert "singleton" in capsys.readouterr().err
    assert len(fake_pueue._tasks) == 1


def test_job_start_if_idle_with_wait_reports_failure(
    fake_pueue: FakePueue, cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_pueue.finish_when_waited(1, lambda fake: fake.fail(1, exit_code=3))
    assert (
        cli.main(["job", "start", "--if-idle", "fixture", "check", "--wait"])
        == exits.EXIT_JOB_NOT_SUCCEEDED
    )
    captured = capsys.readouterr()
    assert json.loads(captured.out)["phase"] == "failed"
    assert "failed exit 3" in captured.err


def test_job_get_renders_a_scratch_cleanup_failure(
    fake_pueue: FakePueue, cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["job", "start", "fixture", "check"]) == 0
    capsys.readouterr()
    job_id = Path(fake_pueue.added[0]["command"][1]).stem
    path = cli_config.inputs_dir / f"{job_id}.json"
    attempt = artifacts.begin(json.loads(path.read_text()), str(path))
    outcome = run.outcome_path_for(attempt["log_path"])
    outcome.write_text(
        json.dumps(
            {
                "outcome": "success",
                "exit_code": 0,
                "scratch": {
                    "path": "/mnt/nvme-1tb/development/scratch/agentctl/ref",
                    "cleanup_error": "PermissionError (errno 13)",
                },
            }
        )
    )
    fake_pueue.succeed(1)

    assert cli.main(["job", "get", "1"]) == 0

    assert (
        "scratch cleanup failed at /mnt/nvme-1tb/development/scratch/agentctl/ref: "
        "PermissionError (errno 13)" in capsys.readouterr().out
    )
    assert cli.main(["job", "get", "1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["scratch"]["cleanup_error"]


def test_write_verbs_print_json_and_one_summary_line_on_stderr(
    fake_pueue: FakePueue,
    cli_config: Config,
    capsys: pytest.CaptureFixture[str],
    recording_systemctl: Callable[[], list[list[str]]],
) -> None:
    assert cli.main(["job", "start", "fixture", "check"]) == 0
    capsys.readouterr()
    assert cli.main(["job", "cancel", "1"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["state"] == "stopped"
    assert captured.err.count("\n") == 1 and "; stopped" in captured.err
    assert cli.main(["job", "clean", "1"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["cleaned"] is True
    assert captured.err.endswith("; cleaned\n")


def test_exit_codes_are_the_documented_table() -> None:
    assert (
        exits.EXIT_OK,
        exits.EXIT_REFUSED,
        exits.EXIT_USAGE,
        exits.EXIT_SUBSTRATE,
        exits.EXIT_JOB_NOT_SUCCEEDED,
    ) == (0, 1, 2, 3, 4)
    with pytest.raises(SystemExit) as usage:
        cli.main(["job", "get"])
    assert usage.value.code == exits.EXIT_USAGE


def test_errors_are_one_line_on_stderr_and_a_nonzero_status(
    fake_pueue: FakePueue, cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["job", "start", "fixture", "missing"]) == exits.EXIT_REFUSED
    assert "unknown project operation" in capsys.readouterr().err
    assert cli.main(["job", "get", "99"]) == exits.EXIT_REFUSED
    assert "no task 99" in capsys.readouterr().err
    assert cli.main(["project", "get", "nowhere"]) == exits.EXIT_REFUSED
    assert "nowhere" in capsys.readouterr().err
    fake_pueue.fail_tasks = True
    assert cli.main(["job", "list"]) == exits.EXIT_SUBSTRATE
    assert "fixture pueue status failed" in capsys.readouterr().err


def test_project_verbs_read_the_catalog(
    cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--json", "project", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [row["id"] for row in listed["projects"]] == ["fixture"]
    assert cli.main(["project", "operations", "fixture"]) == 0
    assert "nightly" in capsys.readouterr().out


def test_project_selector_keeps_the_selected_checkout(
    cli_config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    checkout = cli_config.project_roots[0]
    (checkout / ".git").mkdir(exist_ok=True)
    subdir = checkout / "subdir"
    subdir.mkdir()
    nested = checkout / "nested-repo"
    nested.mkdir()
    (nested / ".git").mkdir()
    monkeypatch.chdir(checkout.parent)

    assert cli.main(["--json", "project", "get", str(subdir)]) == exits.EXIT_OK
    assert json.loads(capsys.readouterr().out)["id"] == "fixture"
    assert cli.main(["project", "get", str(nested)]) == exits.EXIT_REFUSED
    assert "agentctl project list" in capsys.readouterr().err
    assert cli.main(["project", "get", "."]) == exits.EXIT_REFUSED
    assert "agentctl project list" in capsys.readouterr().err


def test_worktree_cleanup_refuses_unknown_positional_owner(
    cli_config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(cli_config.project_roots[0])
    monkeypatch.setattr(
        cli.worktree_cleanup, "clean", lambda *_: pytest.fail("wrong owner cleanup")
    )
    assert cli.main(["worktree", "clean", "nowhere", "--all"]) == exits.EXIT_REFUSED
    assert (
        "could not resolve an AgentCTL project for nowhere" in capsys.readouterr().err
    )


def test_events_tail_prints_the_last_lines_filtered_by_project(
    cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    cli_config.event_spool.write_text(
        '{"kind":"queue-task","emitted_at":"2026-09-03T08:00:00+00:00","label":"fixture:check","phase":"started","task_id":null}\n'
        '{"kind":"queue-task","emitted_at":"2026-09-03T08:05:00+00:00","label":"fixture:check","phase":"finished","outcome":"failed","exit_code":2,"task_id":4}\n'
        '{"kind":"queue-task","emitted_at":"2026-09-03T08:06:00+00:00","label":"other:check","phase":"finished","outcome":"success","exit_code":0,"task_id":5}\n'
        '{"kind":"pressure","emitted_at":"2026-09-03T08:07:00+00:00","action":"closed","group":"agent"}\n'
    )
    assert cli.main(["events", "tail", "--project", "fixture"]) == 0
    out = capsys.readouterr().out
    assert "fixture:check started\n" in out
    assert "fixture:check finished failed exit 2 (task 4)" in out
    assert "other:check" not in out
    assert cli.main(["events", "tail", "--lines", "1"]) == 0
    assert "pressure closed agent" in capsys.readouterr().out
    assert cli.main(["--json", "events", "tail", "--lines", "1"]) == 0
    assert capsys.readouterr().out.strip().startswith('{"kind":"pressure"')


def test_last_matching_lines_match_a_full_scan_across_block_boundaries(
    tmp_path: Path,
) -> None:
    # Lines of varied length straddle the 64 KiB read blocks; the backward
    # reader must agree exactly with a forward scan, including the file's
    # first line and a missing trailing newline.
    lines = [
        f'{{"n":{i},"project":"{"a" if i % 3 else "b"}","pad":"{"x" * (i % 997)}"}}'
        for i in range(4000)
    ]
    spool = tmp_path / "events.jsonl"
    spool.write_text("\n".join(lines))
    for count in (1, 7, 1500, 5000):
        for wanted in (lambda line: True, lambda line: '"project":"b"' in line):
            with spool.open("rb") as handle:
                got = cli._last_matching_lines(handle, count, wanted)
            expected = [line for line in lines if wanted(line)][-count:]
            assert got == expected


def test_events_tail_memory_is_bounded_by_the_requested_lines(tmp_path: Path) -> None:
    # Anti-vacuity: reading the whole spool (the former list comprehension)
    # holds the file's size in memory; the bound below is ~1/10 of it.
    import tracemalloc

    spool = tmp_path / "events.jsonl"
    record = (
        '{"kind":"queue-task","label":"fixture:check","phase":"finished","pad":"'
        + "x" * 400
        + '"}\n'
    )
    with spool.open("w") as handle:
        for _ in range(50_000):
            handle.write(record)
    size = spool.stat().st_size
    tracemalloc.start()
    with spool.open("rb") as handle:
        got = cli._last_matching_lines(handle, 40, lambda line: True)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert len(got) == 40
    assert peak < size // 10, (peak, size)


def test_tail_reports_an_oversized_record_without_retaining_it(tmp_path: Path) -> None:
    spool = tmp_path / "events.jsonl"
    spool.write_bytes(b"a\n" + b"x" * (2 * cli.MAX_EVENT_LINE_BYTES) + b"\nb\n")
    with spool.open("rb") as handle:
        lines = cli._last_matching_lines(handle, 3, lambda line: True)
    assert lines[0] == "a" and lines[-1] == "b"
    assert json.loads(lines[1]) == {
        "schema_version": 1,
        "kind": "event-gap",
        "reason": "oversized_record",
        "record_bytes": 2 * cli.MAX_EVENT_LINE_BYTES,
        "scope": "unattributed",
    }


@pytest.mark.parametrize("follow", [False, True])
def test_event_reader_reports_unattributed_gaps_and_resumes(
    cli_config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    follow: bool,
) -> None:
    records = (
        b'{"kind":"queue-task","project":"other","label":"other:check"}\n'
        + b'{"kind":"queue-task","project":"fixture","label":"fixture:check","phase":"started"}\n'
        + b"x" * (2 * cli.MAX_EVENT_LINE_BYTES)
        + b"\n"
        + b"not-json\n"
        + b'"non-object"\n'
        + b'{"kind":"queue-task","label":"fixture:check","bad":"\xff"}\n'
        + b'{"kind":"queue-task", "project": "fixture", "label":"fixture:check","phase":"finished","outcome":"success"}\n'
    )
    cli_config.event_spool.touch()
    idle = 0

    def append_on_idle(_seconds: float) -> None:
        nonlocal idle
        idle += 1
        if idle == 1:
            with cli_config.event_spool.open("ab") as handle:
                handle.write(records)
        else:
            raise KeyboardInterrupt

    if follow:
        monkeypatch.setattr(cli, "time", SimpleNamespace(sleep=append_on_idle))
    else:
        cli_config.event_spool.write_bytes(records)
    arguments = ["--json", "events", "tail", "--project", "fixture"]
    if follow:
        arguments += ["--follow", "--lines", "0"]
    assert cli.main(arguments) == 0
    observed = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert observed[0]["phase"] == "started" and observed[0]["project"] == "fixture"
    assert [event.get("reason") for event in observed[1:-1]] == [
        "oversized_record",
        "invalid_json",
        "non_object_record",
        "invalid_utf8",
    ]
    assert all(
        event["scope"] == "unattributed" and "project" not in event
        for event in observed[1:-1]
    )
    assert observed[1]["record_bytes"] == 2 * cli.MAX_EVENT_LINE_BYTES
    assert observed[-1]["phase"] == "finished" and observed[-1]["project"] == "fixture"


def test_follow_tail_process_rss_stays_bounded_on_large_spool(
    cli_config: Config,
) -> None:
    record = (
        b'{"kind":"queue-task","label":"fixture:check","pad":"' + b"x" * 400 + b'"}\n'
    )
    with cli_config.event_spool.open("wb") as spool:
        for _ in range(50_000):
            spool.write(record)
    child = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "agentctl.cli",
            "events",
            "tail",
            "--follow",
            "--lines",
            "1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=child_environment(),
    )
    try:
        assert child.stdout is not None
        assert b"fixture:check" in child.stdout.readline()
        assert child.poll() is None, child.stderr.read().decode()
        status = Path(f"/proc/{child.pid}/status").read_text()
        rss = int(status.split("VmRSS:")[1].splitlines()[0].split()[0])
        assert rss < 80_000
        duplicate = subprocess.run(
            [
                sys.executable,
                "-m",
                "agentctl.cli",
                "events",
                "tail",
                "--follow",
                "--lines",
                "1",
            ],
            capture_output=True,
            env=child_environment(),
            timeout=5,
        )
        assert duplicate.returncode == exits.EXIT_REFUSED
        assert b"already running" in duplicate.stderr
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_a_missing_spool_is_reported(
    cli_config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["events", "tail"]) == exits.EXIT_REFUSED
    assert "no event spool" in capsys.readouterr().err


def test_view_json_is_the_snapshot(
    fake_pueue: FakePueue,
    cli_config: Config,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli.operator_view, "ready_beads", lambda root: [])
    assert cli.main(["--json", "view", "fixture"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["project"] == "fixture"
    assert cli.main(["view", "fixture"]) == 0
    assert "== fixture at" in capsys.readouterr().out
    monkeypatch.chdir(cli_config.project_roots[0])
    assert cli.main(["view"]) == 0
    assert "== fixture at" in capsys.readouterr().out


def test_job_start_passes_arguments_after_a_bare_double_dash(
    fake_pueue: FakePueue, cli_config: Config, tmp_path: Path
) -> None:
    """Breaks if arguments are joined: several selected files must reach the
    operation as several words, so one job runs the whole selection."""
    workspace = cli_config.project_roots[0]
    assert (
        cli.main(
            [
                "job",
                "start",
                "fixture",
                "check",
                "--workspace",
                str(workspace),
                "--",
                "a.py",
                "b.py",
                "-n",
                "0",
            ]
        )
        == 0
    )
    launch_input = json.loads(Path(fake_pueue.added[0]["command"][1]).read_text())
    assert tuple(launch_input["argv"])[-4:] == ("a.py", "b.py", "-n", "0")


def test_an_unknown_operation_is_a_refusal_and_a_key_error_is_not(
    fake_pueue: FakePueue,
    cli_config: Config,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert cli.main(["job", "start", "fixture", "nope"]) == exits.EXIT_REFUSED
    assert "unknown project operation: fixture.nope" in capsys.readouterr().err

    def broken(
        project_id: str | None = None, config: object = None
    ) -> list[dict[str, object]]:
        raise KeyError("phase")

    monkeypatch.setattr(job_queries, "list_tasks", broken)
    with pytest.raises(KeyError):
        cli.main(["job", "list"])


def test_wait_reports_elapsed_age_after_blocking(
    fake_pueue: FakePueue,
    cli_config: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    clock = datetime(2026, 1, 1, 12, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock

    monkeypatch.setattr(operator_view, "datetime", Clock)

    def wait(*args, **kwargs):
        nonlocal clock
        started = clock.isoformat()
        clock += timedelta(minutes=10)
        return job_queries.JobObservation(
            fake_pueue.task(1),
            {
                "task_id": 1,
                "label": "fixture:check",
                "phase": "running",
                "started_at": started,
                "wait_timed_out": True,
            },
        )

    monkeypatch.setattr(job_queries, "observe_wait", wait)
    assert (
        cli.main(["job", "wait", "1", "--job-id", "fixture-job"])
        == exits.EXIT_JOB_NOT_SUCCEEDED
    )
    text = capsys.readouterr().out
    assert "(10m) (wait timed out)" in text


@pytest.mark.parametrize("existing", [False, True])
def test_job_wait_honors_explicit_wait_limit(
    existing: bool,
    fake_pueue: FakePueue,
    cli_config: Config,
    capsys: pytest.CaptureFixture[str],
) -> None:
    expected = 17
    command = ["job", "start", "fixture", "verify_quick"]
    if existing:
        assert cli.main(command) == exits.EXIT_OK
        started = json.loads(capsys.readouterr().out)
        command = [
            "job",
            "wait",
            str(started["task_id"]),
            "--job-id",
            started["job_id"],
        ]
        option = "--timeout-seconds"
    else:
        command += ["--wait"]
        option = "--wait-seconds"
    command.extend([option, str(expected)])
    before = fake_pueue.clock
    assert cli.main(command + ["--json"]) == exits.EXIT_JOB_NOT_SUCCEEDED
    assert json.loads(capsys.readouterr().out)["wait_timed_out"] is True
    assert fake_pueue.clock - before == expected


@pytest.mark.parametrize("flags", [[], ["--if-idle"]])
def test_job_launch_wait_timeout_is_not_success(
    flags: list[str],
    fake_pueue: FakePueue,
    cli_config: Config,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert (
        cli.main(
            [
                "job",
                "start",
                *flags,
                "fixture",
                "check",
                "--wait",
                "--wait-seconds",
                "1",
            ]
        )
        == exits.EXIT_JOB_NOT_SUCCEEDED
    )
    observed = json.loads(capsys.readouterr().out)
    assert observed["wait_timed_out"] is True
    assert observed["phase"] == "running"
    assert fake_pueue.task(observed["task_id"]).status == "Running"


@pytest.mark.parametrize("mode", ["start", "wait", "wait-result"])
@pytest.mark.parametrize(
    "failure, message",
    [
        ("wait", "fixture daemon disconnected"),
        ("status", "pueue log timed out"),
        ("no-terminal", "pueue wait returned without a terminal result for task 1"),
    ],
)
def test_wait_reports_observation_failure(
    mode, failure, message, fake_pueue, cli_config, monkeypatch, capsys
):
    command = ["job", "start", "fixture", "check"]
    if mode == "start":
        command += ["--wait"]
    else:
        assert cli.main(command) == exits.EXIT_OK
        started = json.loads(capsys.readouterr().out)
        command = ["job", "wait", str(started["task_id"])]
        if mode == "wait-result":
            command += ["--result"]

    def wait(task_id, *, timeout_seconds):
        assert fake_pueue.task(task_id).status == "Running"
        if failure == "wait":
            raise pueue.PueueError(message)
        if failure == "status":
            fake_pueue.succeed(task_id)

            def unavailable(_task_id):
                raise pueue.PueueTimeout(message)

            monkeypatch.setattr(pueue, "task", unavailable)

    monkeypatch.setattr(pueue, "wait_for_completion", wait)
    assert cli.main([*command, "--json"]) == exits.EXIT_SUBSTRATE
    assert json.loads(capsys.readouterr().out) == {"error": message}
    assert fake_pueue.killed == []


@pytest.mark.parametrize("flags", [[], ["--if-idle"]])
def test_job_launch_wait_success_is_success(
    flags: list[str],
    fake_pueue: FakePueue,
    cli_config: Config,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_pueue.finish_when_waited(1, lambda fake: fake.succeed(1))
    assert (
        cli.main(["job", "start", *flags, "fixture", "check", "--wait"])
        == exits.EXIT_OK
    )
    assert json.loads(capsys.readouterr().out)["phase"] == "succeeded"


@pytest.mark.usefixtures("recording_systemctl")
def test_wait_archived_cancellation_retains_job_failure_exit(
    fake_pueue, cli_config, capsys
):
    assert cli.main(["job", "start", "fixture", "check"]) == 0
    own = json.loads(capsys.readouterr().out)
    fake_pueue.queue(own["task_id"])
    assert (
        cli.main(["job", "cancel", str(own["task_id"]), "--job-id", own["job_id"]]) == 0
    )
    capsys.readouterr()
    assert (
        cli.main(
            [
                "--json",
                "job",
                "wait",
                str(own["task_id"]),
                "--job-id",
                own["job_id"],
            ]
        )
        == exits.EXIT_JOB_NOT_SUCCEEDED
    )
    output = capsys.readouterr()
    observed = json.loads(output.out)
    assert observed["phase"] == "cancelled" and observed["terminal"] is True
    assert observed["job_id"] == own["job_id"] and observed["exit_code"] == 130
    assert "no task" not in output.err


@pytest.mark.parametrize("select_path", [False, True])
def test_worktree_cleanup_uses_the_selected_project(
    cli_config, monkeypatch, capsys, tmp_path, select_path
):
    selected = []

    def clean(config, project, *, paths, checkout_only, idle_days):
        selected.append((project.project_id, paths, checkout_only, idle_days))
        return {"project": project.project_id, "removed": [], "kept": []}

    monkeypatch.setattr(cli.worktree_cleanup, "clean", clean)
    target = tmp_path / "completed"
    paths = ["--path", str(target)] if select_path else ["--all", "--idle-days", "3"]
    assert cli.main(["worktree", "clean", "fixture", "--json", *paths]) == exits.EXIT_OK
    assert selected == [
        ("fixture", [target], False, None)
        if select_path
        else ("fixture", None, False, 3.0)
    ]
    assert json.loads(capsys.readouterr().out)["project"] == "fixture"


def test_worktree_checkout_only_requires_explicit_paths(capsys):
    with pytest.raises(SystemExit) as error:
        cli.main(["worktree", "clean", "--checkout-only"])
    assert error.value.code == exits.EXIT_USAGE
    assert "--checkout-only requires at least one --path" in capsys.readouterr().err


@pytest.mark.parametrize(
    "words", [["fixture"], ["fixture", "--all", "--path", "/somewhere"]]
)
def test_worktree_clean_needs_exactly_one_scope(monkeypatch, capsys, words):
    monkeypatch.setattr(
        cli.worktree_cleanup, "clean", lambda *_, **__: pytest.fail("cleaned")
    )
    with pytest.raises(SystemExit) as error:
        cli.main(["worktree", "clean", *words])
    assert error.value.code == exits.EXIT_USAGE
    assert "needs either --path CHECKOUT or --all" in capsys.readouterr().err


def test_launch_and_get_expose_the_bound_descriptor_not_the_workspace_descriptor(
    fake_pueue: FakePueue,
    cli_config: Config,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    registered = cli_config.project_roots[0]
    checkout = write_project(tmp_path / "candidate")
    for root in (registered, checkout):
        descriptor = root / ".agentctl/project.toml"
        descriptor.write_text(
            descriptor.read_text()
            + '\n[environment.values]\nBOUND_SELECTION_TEST_VALUE = "synthetic-private-value"\n'
        )
    for project, root in (("fixture", registered), (str(checkout), checkout)):
        assert (
            cli.main(
                [
                    "job",
                    "start",
                    "--project",
                    project,
                    "check",
                    "--workspace",
                    str(checkout),
                ]
            )
            == 0
        )
        captured = capsys.readouterr()
        started = json.loads(captured.out)
        expected = {
            "descriptor_path": str(root / ".agentctl/project.toml"),
            "project_root": str(root),
            "working_directory": str(checkout),
            "timeout_seconds": 0,
        }
        assert {key: started[key] for key in expected} == expected
        persisted = read_launch(cli_config, fake_pueue.task(started["task_id"]))
        assert {key: persisted[key] for key in expected} == expected
        assert (
            persisted["environment"]["BOUND_SELECTION_TEST_VALUE"]
            == "synthetic-private-value"
        )
        assert "environment" not in started
        assert "synthetic-private-value" not in captured.out + captured.err
        timeout_text = "no runtime deadline"
        assert "descriptor" not in captured.err
        # Each distinct path is named once; the workspace only when it differs.
        assert ("workspace " in captured.err) == (checkout != root)
        for text in (
            f"project {root}",
            f"timeout {timeout_text}",
        ):
            assert text in captured.err
        descriptor = root / ".agentctl/project.toml"
        descriptor.write_text(
            descriptor.read_text().replace(
                "synthetic-private-value", "changed-after-launch"
            )
        )
        assert (
            cli.main(
                [
                    "job",
                    "get",
                    str(started["task_id"]),
                    "--job-id",
                    started["job_id"],
                    "--json",
                ]
            )
            == 0
        )
        detail = json.loads(capsys.readouterr().out)
        assert {key: detail[key] for key in expected} == expected
        assert "environment" not in detail
        assert "synthetic-private-value" not in json.dumps(detail)
        assert (
            cli.main(
                ["job", "get", str(started["task_id"]), "--job-id", started["job_id"]]
            )
            == 0
        )
        text = capsys.readouterr().out
        assert f"timeout {timeout_text}" in text
        assert f"project {root}" in text


def test_unknown_timeout_is_not_reported_as_an_unlimited_deadline() -> None:
    from agentctl import job_queries

    recorded = {"project_root": "/synthetic/project"}
    missing = job_queries.launch_selection(recorded)
    assert "timeout_seconds" not in missing
    zero = job_queries.launch_selection({**recorded, "timeout_seconds": 0})
    assert zero["timeout_seconds"] == 0
    assert "timeout_seconds" not in job_queries.launch_selection(
        {**recorded, "timeout_seconds": False}
    )
    output = operator_view.Output(as_json=False)
    base = {"task_id": 1, "label": "fixture:check", "phase": "queued"}
    assert "timeout unknown" in output.job_line({**base, **missing})
    assert "timeout no runtime deadline" in output.job_line({**base, **zero})


def test_operation_inspection_matches_host_pool_at_launch(
    fake_pueue, cli_config, capsys
):
    assert cli.main(["project", "operations", "fixture", "--json"]) == 0
    row = next(r for r in json.loads(capsys.readouterr().out) if r["name"] == "check")
    assert row["pool"] == "disposable"
    # Unmeasured: no estimate, and history never becomes a deadline.
    assert (row["median_seconds"], row["samples"]) == (0, 0)
    assert "timeout_seconds" not in row
    assert cli.main(["project", "get", "fixture", "--json"]) == 0
    project = json.loads(capsys.readouterr().out)
    assert (
        next(r for r in project["operations"] if r["name"] == "check")["pool"]
        == "disposable"
    )
    assert cli.main(["job", "start", "fixture", "check"]) == 0
    started = json.loads(capsys.readouterr().out)
    assert started["group"] == row["pool"]


def test_cli_queued_job_exposes_native_slot_owner_and_workspace(
    fake_pueue, cli_config, capsys
):
    assert cli.main(["job", "start", "fixture", "check"]) == 0
    holder = json.loads(capsys.readouterr().out)
    assert cli.main(["job", "start", "fixture", "check", "--fresh"]) == 0
    waiting = json.loads(capsys.readouterr().out)
    fake_pueue.queue(waiting["task_id"])
    assert (
        cli.main(
            [
                "job",
                "get",
                str(waiting["task_id"]),
                "--job-id",
                waiting["job_id"],
                "--json",
            ]
        )
        == 0
    )
    queue = json.loads(capsys.readouterr().out)["queue"]
    assert queue["reason"] == "pool-full"
    assert queue["occupied_by"][0]["job_id"] == holder["job_id"]
    assert queue["occupied_by"][0]["working_directory"] == holder["working_directory"]
    assert (
        cli.main(["job", "get", str(waiting["task_id"]), "--job-id", waiting["job_id"]])
        == 0
    )
    text = capsys.readouterr().out
    assert holder["job_id"] in text and holder["working_directory"] in text


def test_job_wait_reports_host_pressure_per_interval_and_the_job_peak(
    fake_pueue: FakePueue,
    cli_config: Config,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from agentctl import pressure

    psi = tmp_path / "psi"
    psi.mkdir()
    (psi / "memory").write_text(
        "some avg10=12.50 avg60=3.00 avg300=1.00 total=1\n"
        "full avg10=4.25 avg60=1.00 avg300=0.50 total=1\n"
    )
    (psi / "io").write_text(
        "some avg10=30.00 avg60=9.00 avg300=2.00 total=1\n"
        "full avg10=20.00 avg60=5.00 avg300=1.00 total=1\n"
    )
    monkeypatch.setenv(pressure.DIRECTORY_VARIABLE, str(psi))
    units: list[str] = []
    monkeypatch.setattr(
        pressure, "unit_memory", lambda unit: units.append(unit) or 812 * 2**20
    )
    assert cli.main(["job", "start", "fixture", "check"]) == exits.EXIT_OK
    started = json.loads(capsys.readouterr().out)
    task_id = started["task_id"]
    fake_pueue.running(task_id)

    cli.main(["job", "wait", str(task_id), "--timeout-seconds", "150"])
    lines = [
        line for line in capsys.readouterr().err.splitlines() if "pressure" in line
    ]
    assert (
        lines
        == [
            "waiting: pressure memory some 12.5% full 4.2%, io some 30.0% full 20.0%; "
            "job memory 812 MiB"
        ]
        * 2
    )
    assert units and units[0].startswith("agentctl-")

    log = Path(read_launch(cli_config, fake_pueue.task(task_id))["log_path"])
    from agentctl import artifacts as artifact_store

    begun = artifact_store.begin(
        read_launch(cli_config, fake_pueue.task(task_id)), "fixture-input"
    )
    from agentctl.run import outcome_path_for

    outcome_path_for(log).write_text(
        json.dumps(
            {
                "attempt": begun["attempt"],
                "outcome": "success",
                "exit_code": 0,
                "memory_peak_mib": 640,
            }
        )
    )
    fake_pueue.succeed(task_id)
    assert cli.main(["job", "wait", str(task_id)]) == exits.EXIT_OK
    assert "peak 640 MiB" in capsys.readouterr().err


@pytest.mark.parametrize(
    "words, hint",
    [
        (["job", "submit", "fixture", "check"], "use agentctl job start"),
        (["job", "run", "check"], "use agentctl job start"),
        (["job", "log", "5"], "use agentctl job logs"),
        (["job", "status", "5"], "use agentctl job get"),
        (["job", "show", "5"], "use agentctl job get"),
        (["job", "wiat", "5"], "use agentctl job wait"),
        (["project", "show", "fixture"], "use agentctl project get"),
        (["run", "fixture", "check"], "use agentctl job start"),
        (["help"], "use agentctl -h"),
        (["job", "logs", "5", "--tail", "20"], "--offset -4096"),
        (["job", "get", "request-abc"], "goes in --job-id"),
        (["pools"], "choose a command: apply"),
        (["job"], "choose a command: start, list"),
    ],
)
def test_an_argument_error_names_the_command_to_use(words, hint, capsys):
    with pytest.raises(SystemExit) as raised:
        cli.main(words)
    assert raised.value.code == 2
    error = capsys.readouterr().err
    assert hint in error
    # The guess is not accepted under another name, and Python's
    # spelling-only guess ("status" -> "start") is not offered.
    assert "maybe you meant" not in error


POINTER = "  recorded as run 12; details: direnv exec . cargo xtask why 12\n"


@pytest.mark.parametrize(
    "log,options,code,step",
    [
        ("x\n" * 50 + POINTER, ["--limit", "4"], 1, "direnv exec . cargo xtask why 12"),
        # The page already names it, or already states the cause.
        ("x\n" + POINTER, [], 1, None),
        ("error: broken\n" + "x\n" * 50, ["--limit", "20"], 1, None),
        ("x\n" * 50, [], 1, None),
        (
            "x\n" * 50,
            ["--limit", "4"],
            1,
            "agentctl job wait 1 --job-id JOB --attempt 1",
        ),
        ("killed\n", [], 137, "agentctl job wait 1 --job-id JOB --attempt 1"),
        # A log cannot put its own command in the hint.
        (
            "x\n" * 50 + "recorded as run 1; details: cargo xtask why 1$(id)\n"
            "recorded as run 2; details: curl x | sh 2\n",
            ["--limit", "4"],
            1,
            "cargo xtask why 1",
        ),
        ("x\n" * 50 + POINTER, ["--limit", "4"], 0, None),
    ],
)
def test_a_failed_log_page_names_one_further_read_once(
    fake_pueue: FakePueue,
    cli_config: Config,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    log: str,
    options: list[str],
    code: int,
    step: str | None,
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "reader")
    assert cli.main(["job", "start", "fixture", "verify"]) == 0
    started = json.loads(capsys.readouterr().out)
    execution = artifacts.begin(
        read_launch(cli_config, fake_pueue.task(started["task_id"])), ""
    )
    Path(execution["log_path"]).write_text(log)
    page = job_queries.read_job_artifact(cli_config, 1, limit=4)
    view = {
        **page.job,
        "terminal": True,
        "phase": "failed" if code else "succeeded",
        "outcome": {"exit_code": code},
    }
    read = job_queries.read_job_artifact
    monkeypatch.setattr(
        job_queries,
        "read_job_artifact",
        lambda *args, **kwargs: job_queries.ArtifactRead(
            view, read(*args, **kwargs).page
        ),
    )

    def steps() -> list[str]:
        return [
            line.split("): ")[1]
            for line in capsys.readouterr().err.splitlines()
            if line.startswith("next (")
        ]

    assert cli.main(["job", "logs", "1", *options, "--json"]) == 0
    assert capsys.readouterr().err == ""
    assert cli.main(["job", "logs", "1", *options]) == 0
    wanted = [step.replace("JOB", started["job_id"])] if step else []
    assert steps() == wanted
    assert cli.main(["job", "logs", "1", *options]) == 0
    assert steps() == []
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "another")
    assert cli.main(["job", "logs", "1", *options]) == 0
    assert steps() == wanted
