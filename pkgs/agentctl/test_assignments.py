"""Declared assignments: results recorded as workers finish, reconciled by
the runner after the command's unit has ended, and only missing work left for
a retry."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from agentctl import assignments
from agentctl.launch_input import QueueInputError, read_input
from agentctl.run import INCOMPLETE_EXIT_CODE, main
from test_run import outcome_of, write_launch

# The command a worker runs inside the job: agentctl's own CLI.
AGENTCTL = (
    f"{sys.executable} -c 'from agentctl.cli import main; raise SystemExit(main())'"
)


def launch_with(tmp_path: Path, script: str, ids: list[str]) -> Path:
    return write_launch(
        tmp_path,
        argv=["sh", "-c", script],
        environment={
            "PATH": os.environ["PATH"],
            "PYTHONPATH": os.pathsep.join(sys.path),
        },
        assignments=ids,
    )


def test_a_command_that_exits_0_with_missing_work_is_incomplete(tmp_path: Path) -> None:
    script = (
        f"echo '{{\"n\": 1}}' | {AGENTCTL} assignment done a --result - "
        f"&& {AGENTCTL} assignment failed b --reason 'no input' "
        "&& exit 0"
    )
    launch = launch_with(tmp_path, script, ["a", "b", "c"])

    assert main([str(launch)]) == INCOMPLETE_EXIT_CODE

    record = outcome_of(tmp_path)
    assert record["outcome"] == "incomplete"
    assert record["exit_code"] == INCOMPLETE_EXIT_CODE
    state = record["assignments"]
    assert (state["expected"], state["done"], state["failed"], state["missing"]) == (
        3,
        ["a"],
        {"b": "no input"},
        ["c"],
    )
    directory = Path(state["directory"])
    # The results live beside the attempts, outside the job's scratch.
    assert directory == tmp_path / "job-a.attempts" / "assignments"
    assert assignments.result(directory, "a") == '{"n": 1}\n'
    assert (
        "assignments: 1 done, 1 failed, 1 missing of 3"
        in (tmp_path / "job-a.log").read_text()
    )


def test_a_retry_sees_only_unfinished_work_and_keeps_finished_results(
    tmp_path: Path,
) -> None:
    first = f"{AGENTCTL} assignment done a --result /dev/null && exit 0"
    launch = launch_with(tmp_path, first, ["a", "b", "c"])
    assert main([str(launch)]) == INCOMPLETE_EXIT_CODE
    directory = tmp_path / "job-a.attempts" / "assignments"
    before = (directory / f"{assignments._stem('a')}.done.json").read_bytes()

    # The retry re-runs the same launch input; this command does whatever is
    # pending and records it.
    seen = tmp_path / "pending.txt"
    second = (
        f"{AGENTCTL} assignment pending > {seen} "
        f"&& for id in $(cat {seen}); do {AGENTCTL} assignment done $id; done"
    )
    launch = launch_with(tmp_path, second, ["a", "b", "c"])
    assert main([str(launch)]) == 0

    assert seen.read_text().split() == ["b", "c"]
    record = outcome_of(tmp_path)
    assert record["outcome"] == "success"
    assert record["attempt"] == 2
    assert record["assignments"]["done"] == ["a", "b", "c"]
    assert (directory / f"{assignments._stem('a')}.done.json").read_bytes() == before


def test_a_finished_assignment_is_never_replaced(tmp_path: Path) -> None:
    assignments.prepare(tmp_path, ["a"])
    assignments.record_done(tmp_path, "a", "first")
    with pytest.raises(assignments.AssignmentError, match="already done"):
        assignments.record_done(tmp_path, "a", "second")
    with pytest.raises(assignments.AssignmentError, match="already done"):
        assignments.record_failed(tmp_path, "a", "late failure")
    assert assignments.result(tmp_path, "a") == "first"
    assert assignments.reconcile(tmp_path)["done"] == ["a"]


def test_done_supersedes_an_earlier_failure(tmp_path: Path) -> None:
    assignments.prepare(tmp_path, ["a", "b"])
    assignments.record_failed(tmp_path, "a", "timed out")
    assert assignments.pending(tmp_path) == ["a", "b"]
    assignments.record_done(tmp_path, "a", None)
    state = assignments.reconcile(tmp_path)
    assert (state["done"], state["failed"], state["missing"]) == (["a"], {}, ["b"])


def test_an_undeclared_id_is_refused(tmp_path: Path) -> None:
    assignments.prepare(tmp_path, ["a"])
    with pytest.raises(assignments.AssignmentError, match="not an assignment"):
        assignments.record_done(tmp_path, "z", None)


def test_a_failed_command_keeps_its_outcome_and_carries_the_reconciliation(
    tmp_path: Path,
) -> None:
    script = f"{AGENTCTL} assignment done a && exit 3"
    launch = launch_with(tmp_path, script, ["a", "b"])

    assert main([str(launch)]) == 3

    record = outcome_of(tmp_path)
    assert record["outcome"] == "failed"
    assert record["assignments"]["missing"] == ["b"]


def test_a_job_without_assignments_records_none(tmp_path: Path) -> None:
    launch = write_launch(tmp_path, argv=["true"])
    assert main([str(launch)]) == 0
    assert "assignments" not in outcome_of(tmp_path)


@pytest.mark.parametrize("ids", [[], ["a", "a"], ["a", ""], "a", [1]])
def test_a_launch_input_with_invalid_assignments_is_refused(
    tmp_path: Path, ids: object
) -> None:
    launch = write_launch(tmp_path, assignments=ids)
    with pytest.raises(QueueInputError, match="assignment"):
        read_input(launch)


def test_a_declaration_file_is_a_json_array_of_ids(tmp_path: Path) -> None:
    path = tmp_path / "ids.json"
    path.write_text(json.dumps(["x", "y"]))
    assert assignments.read_declaration(path) == ["x", "y"]
    path.write_text("x\ny\n")
    with pytest.raises(assignments.AssignmentError):
        assignments.read_declaration(path)
