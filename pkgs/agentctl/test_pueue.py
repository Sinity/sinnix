"""The pueue adapter, exercised against payloads recorded from pueue 4.0.4.

The stub replays documents captured from the live daemon rather than shapes
invented here, and records the argv it was called with, so a wrong flag or a
misread enum fails.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
import sinnix_lib
from agentctl import exclusion, job_queries, launch, pueue
from agentctl.config import Config
from agentctl.job_queries import JobError
from agentctl.projects import load_project_adapter
from agentctl.run import unit_for

# Child runners need the shared library after replacing the parent PYTHONPATH.
CHILD_PYTHONPATH = os.pathsep.join(
    [str(Path(__file__).parent), str(Path(sinnix_lib.__file__).parent.parent)]
)

# Recorded from `pueue status --json` on pueue 4.0.4 after one failing task.
LIVE_STATUS = {
    "tasks": {
        "0": {
            "id": 0,
            "original_command": "sh -c exit 3",
            "command": "sh -c exit 3",
            "path": "/realm/project/sinex",
            "envs": {"PATH": "/run/current-system/sw/bin"},
            "group": "default",
            "dependencies": [],
            "priority": 0,
            "label": "probe:schema",
            "status": {
                "Done": {
                    "enqueued_at": "2026-09-03T01:18:23.935179686+02:00",
                    "start": "2026-09-03T01:18:24.038100335+02:00",
                    "end": "2026-09-03T01:18:24.338953441+02:00",
                    "result": {"Failed": 3},
                }
            },
        },
        "1": {
            "id": 1,
            "path": "/realm/project/polylogue",
            "group": "agent",
            "dependencies": [0],
            "label": "polylogue:verify_affected:abc",
            "status": {"Running": {"start": "2026-09-03T01:19:00+02:00"}},
        },
        "2": {
            "id": 2,
            "path": "/realm/project/polylogue",
            "group": "pytest",
            "dependencies": [],
            "label": "polylogue:verify_all:master",
            "status": {"Done": {"result": "Success"}},
        },
    },
    "groups": {
        "agent": {"status": "Running", "parallel_tasks": 6},
        "bulk": {"status": "Running", "parallel_tasks": 1},
        "default": {"status": "Running", "parallel_tasks": 1},
        "pytest": {"status": "Running", "parallel_tasks": 1},
    },
}


def test_task_reads_one_task_without_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def response(arguments: list[str]) -> str:
        assert arguments == ["log", "--json", "--lines", "0", "0"]
        return json.dumps({"0": {"task": LIVE_STATUS["tasks"]["0"], "output": {}}})

    monkeypatch.setattr(pueue, "_run", response)
    assert pueue.task(0).task_id == 0


def test_task_is_none_for_an_id_the_daemon_does_not_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pueue, "_run", lambda arguments: "{}")
    assert pueue.task(999) is None


LIVE_LOG = {
    "0": {
        "task": {"id": 0, "label": "probe:schema"},
        "output": "\nerr",
    }
}


@pytest.fixture
def stub_pueue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put a recording `pueue` on PATH that replays the captured documents."""
    calls = tmp_path / "calls"
    binary = tmp_path / "bin" / "pueue"
    binary.parent.mkdir(parents=True)
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"calls = {str(calls)!r}\n"
        f"status = {json.dumps(LIVE_STATUS)!r}\n"
        f"log = {json.dumps(LIVE_LOG)!r}\n"
        "open(calls, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "verb = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "if verb == 'status':\n"
        "    print(status)\n"
        "elif verb == 'group':\n"
        "    print(json.dumps(json.loads(status)['groups']))\n"
        "elif verb == 'log':\n"
        "    if '--all' in sys.argv:\n"
        "        print(json.dumps({key: {'task': dict(row, envs={}), 'output': ''} for key, row in json.loads(status)['tasks'].items()}))\n"
        "    else:\n"
        "        print(log)\n"
        "elif verb == 'add':\n"
        "    print('7')\n"
        "sys.exit(0)\n"
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{binary.parent}{os.pathsep}{os.environ['PATH']}")
    return calls


def _calls(path: Path) -> list[list[str]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_status_reads_each_task_state_result_and_exit_code(stub_pueue: Path) -> None:
    """Anti-vacuity: a misread of pueue's tagged enums makes a failure look Queued."""
    tasks = pueue.tasks()

    failed = tasks[0]
    assert failed.terminal and not failed.succeeded
    assert (failed.status, failed.result, failed.exit_code) == ("Done", "Failed", 3)
    assert failed.label == "probe:schema"

    running = tasks[1]
    assert running.status == "Running"
    assert not running.terminal
    assert running.result is None
    assert running.dependencies == (0,)

    passed = tasks[2]
    assert passed.terminal and passed.succeeded
    assert passed.exit_code == 0

    queue = pueue.status()
    assert queue.groups["agent"] == {"status": "Running", "parallel_tasks": 6}
    assert queue.tasks == tasks


def test_add_names_the_group_label_directory_and_dependencies(
    stub_pueue: Path, tmp_path: Path
) -> None:
    task_id = pueue.add(
        group="agent",
        label="polylogue:verify_affected:abc",
        command=("agentctl-run", "input.json"),
        working_directory=tmp_path,
        after=(3, 5),
    )

    assert task_id == 7
    assert _calls(stub_pueue)[0] == [
        "add",
        "--escape",
        "--group",
        "agent",
        "--label",
        "polylogue:verify_affected:abc",
        "--working-directory",
        str(tmp_path),
        "--print-task-id",
        "--after",
        "3",
        "--after",
        "5",
        "--",
        "agentctl-run",
        "input.json",
    ]


def test_add_stashed_holds_the_task_and_enqueue_releases_it(
    stub_pueue: Path, tmp_path: Path
) -> None:
    """The landing task of an external run waits stashed until its results are filed."""
    task_id = pueue.add(
        group="fixture-land",
        label="fixture:land:run-1",
        command=("agentctl", "batch", "land", "run-1"),
        working_directory=tmp_path,
        after=(3,),
        stashed=True,
    )
    pueue.enqueue(task_id)

    calls = _calls(stub_pueue)
    assert "--stashed" in calls[0]
    assert calls[0].index("--stashed") < calls[0].index("--")
    assert calls[1] == ["enqueue", "7"]


def test_group_add_creates_only_a_missing_group(stub_pueue: Path) -> None:
    pueue.group_add("agent", 8)
    pueue.group_add("fixture-land", 1)

    calls = _calls(stub_pueue)
    assert [call[0] for call in calls] == ["group", "group", "group"]
    assert calls[-1] == ["group", "add", "--parallel", "1", "fixture-land"]


def _interpreter_own_variables() -> set[str]:
    """The names this interpreter sets whatever it is given.

    The fake client below is a script run by `sys.executable`, and both CPython
    (`LC_CTYPE`) and a Nix python wrapper (`PYTHONNOUSERSITE`) put names into
    their own environment; finding one in the client's environment is not
    evidence that the adapter passed the caller's on.
    """
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, os; print(json.dumps(sorted(os.environ)))",
        ],
        env={},
        capture_output=True,
        text=True,
        check=True,
    )
    return set(json.loads(probe.stdout))


def test_the_client_environment_carries_no_inherited_secret(
    stub_pueue: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pueue writes the client's environment into world-readable state.json.

    Anti-vacuity: dropping the scrub would publish every inherited API key of
    whichever process called `pueue add`, which is the daemon's own environment.
    """
    monkeypatch.setenv("SECRET_API_KEY", "must-not-be-published")
    dump = tmp_path / "bin" / "pueue"
    dump.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(tmp_path / 'env')!r}, 'w').write(json.dumps(sorted(os.environ)))\n"
        "print('7')\n"
    )

    pueue.add(
        group="agent",
        label="lane",
        command=("true",),
        working_directory=tmp_path,
    )

    published = set(json.loads((tmp_path / "env").read_text()))
    assert "SECRET_API_KEY" not in published
    # Nothing the daemon inherited survives except the allowlist; what the
    # child interpreter sets for itself is measured, not guessed, so a
    # wrapper that exports its own variables is not read as a leak.
    inherited = (
        set(os.environ)
        - set(pueue._CLIENT_ENVIRONMENT_KEYS)
        - _interpreter_own_variables()
    )
    assert inherited
    assert not published & inherited


def test_groups_report_current_widths(stub_pueue: Path) -> None:
    assert pueue.groups() == {"agent": 6, "bulk": 1, "default": 1, "pytest": 1}


def test_log_reads_the_whole_output_not_a_tail(stub_pueue: Path) -> None:
    """Anti-vacuity: without --full pueue publishes a tail, which a result
    parser would read as the complete run."""
    assert pueue.log(0) == "\nerr"
    assert _calls(stub_pueue)[0] == ["log", "0", "--json", "--full"]


def test_pause_drains_running_tasks_and_resume_names_the_group(
    stub_pueue: Path,
) -> None:
    pueue.pause("agent")
    pueue.resume("agent")

    assert _calls(stub_pueue) == [
        ["pause", "--wait", "--group", "agent"],
        ["start", "--group", "agent"],
    ]


def test_restart_is_the_only_retry(stub_pueue: Path) -> None:
    pueue.restart(4)

    assert _calls(stub_pueue) == [
        ["restart", "--in-place", "4"],
    ]


def test_remove_of_nothing_does_not_call_pueue(stub_pueue: Path) -> None:
    pueue.remove(())

    assert not stub_pueue.exists()


def test_a_refusal_is_typed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))

    with pytest.raises(pueue.PueueError):
        pueue.tasks()


def test_a_job_runs_and_restarts_with_only_its_providers_on_path(
    live_pueue: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = tmp_path / "bin"
    provider.mkdir()
    runner = provider / "agentctl-run"
    runner.write_text('#!/bin/sh\necho "$1 $PATH"\n')
    runner.chmod(0o755)
    unrelated = str(tmp_path / "unrelated")
    monkeypatch.setenv(
        "PATH", os.pathsep.join([unrelated, str(provider), os.environ["PATH"]])
    )
    path = pueue.queued_path("agentctl-run")
    assert unrelated not in path.split(os.pathsep)

    task_id = pueue.add(
        group="default",
        label="fixture:short-path",
        command=("agentctl-run", "ran"),
        working_directory=tmp_path,
        path=path,
    )
    assert pueue.wait(task_id, timeout_seconds=60).succeeded, pueue.log(task_id)
    pueue.restart(task_id)
    assert pueue.wait(task_id, timeout_seconds=60).succeeded, pueue.log(task_id)

    assert pueue.log(task_id).strip() == f"ran {path}"
    state = json.loads((Path(live_pueue).parent / "d" / "state.json").read_text())
    assert state["tasks"][str(task_id)]["envs"]["PATH"] == path


def test_path_is_kept_whole_when_nothing_on_it_provides_the_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = os.pathsep.join([str(tmp_path), os.environ["PATH"]])
    monkeypatch.setenv("PATH", path)
    assert pueue.queued_path("fixture-absent-command") == path


def test_the_adapter_drives_a_real_daemon_end_to_end(
    live_pueue: str, tmp_path: Path
) -> None:
    """Anti-vacuity: recorded payloads cannot catch a flag the real daemon rejects."""
    assert pueue.groups()["default"] >= 1

    failing = pueue.add(
        group="default",
        label="fixture:failing:job-a",
        command=("sh", "-c", "echo captured; exit 3"),
        working_directory=tmp_path,
    )
    finished = pueue.wait(failing, timeout_seconds=60)

    assert finished.terminal and not finished.succeeded
    assert (finished.result, finished.exit_code) == ("Failed", 3)
    assert finished.label == "fixture:failing:job-a"
    # Anti-vacuity for --escape: without it the shell splits this command and
    # neither the output nor the exit status is the one the caller asked for.
    assert "captured" in pueue.log(failing)

    dependent = pueue.add(
        group="default",
        label="fixture:dependent:job-b",
        command=("true",),
        working_directory=tmp_path,
        after=(failing,),
    )
    assert pueue.task(dependent) is not None
    assert pueue.task(dependent).dependencies == (failing,)

    pueue.remove([dependent])
    assert pueue.task(dependent) is None
    assert pueue.task(failing) is not None


def test_a_private_pueue_task_places_its_child_in_the_declared_pool_scope(
    live_pueue: str, tmp_path: Path
) -> None:
    """The private daemon must observe the same cgroup boundary as production."""
    if not Path(f"/run/user/{os.getuid()}/bus").exists():
        pytest.skip("no user systemd bus is available")

    launch_path = tmp_path / "launch.json"
    log_path = tmp_path / "queue.log"
    job_id = "private-job"
    private_config = tmp_path / "agentctl.json"
    private_config.write_text(
        json.dumps(
            {"pools": {"normal": {"parallel": 1}}}
        )
    )
    subprocess.run(["pueue", "group", "add", "normal"], check=True)
    subprocess.run(["pueue", "parallel", "-g", "normal", "1"], check=True)
    launch_path.write_text(
        json.dumps(
            {
                "job_id": job_id,
                "project_id": "fixture",
                "operation": "verify",
                "pool": "normal",
                "argv": ["sh", "-c", "cat /proc/self/cgroup"],
                "environment": {
                    "HOME": os.environ["HOME"],
                    "PATH": os.environ["PATH"],
                    "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
                    "PYTHONPATH": CHILD_PYTHONPATH,
                },
                "working_directory": str(tmp_path),
                "timeout_seconds": 30,
                "result_kind": "exit",
                "label": "fixture:verify:private",
                "log_path": str(log_path),
                "scratch": {"kind": "nvme", "path": str(tmp_path / "nvme" / job_id)},
            }
        )
    )
    task_id = pueue.add(
        group="normal",
        label="fixture:verify:private",
        command=(
            "env",
            f"PYTHONPATH={CHILD_PYTHONPATH}",
            f"AGENTCTL_CONFIG={private_config}",
            f"{exclusion.DIRECTORY_VARIABLE}={os.environ[exclusion.DIRECTORY_VARIABLE]}",
            # A queued task gets only the allowlisted client environment.
            f"AGENTCTL_NVME_SCRATCH_ROOT={tmp_path / 'nvme'}",
            sys.executable,
            "-m",
            "agentctl.run",
            str(launch_path),
        ),
        working_directory=tmp_path,
    )

    finished = pueue.wait(task_id, timeout_seconds=60)

    assert finished.succeeded, pueue.log(task_id)
    cgroup = log_path.read_text()
    assert f"/{unit_for(launch_path, 'normal')}" in cgroup
    assert "/agent-ctl-normal.slice/" in cgroup


def test_kill_reaches_the_whole_process_tree(live_pueue: str, tmp_path: Path) -> None:
    """Whether `pueue kill` stops a task's descendants decides how cancel works.

    Anti-vacuity: if the grandchild survives, cancelling a job leaves work
    running with nothing left to reap it.
    """
    marker = tmp_path / "survivor"
    task_id = pueue.add(
        group="default",
        label="fixture:tree:job",
        command=("sh", "-c", f"(sleep 6; touch {marker}) & sleep 6"),
        working_directory=tmp_path,
    )
    deadline = time.monotonic() + 20
    while (task := pueue.task(task_id)) is None or task.status != "Running":
        assert time.monotonic() < deadline, "task never started"
        time.sleep(0.1)

    pueue.kill(task_id)
    pueue.wait(task_id, timeout_seconds=30)
    time.sleep(8)

    assert not marker.exists(), (
        "pueue kill left a descendant running; cancel must reach the group itself"
    )


def test_kill_is_not_catchable_so_a_wrapper_cannot_clean_up(
    live_pueue: str, tmp_path: Path
) -> None:
    """`pueue kill` is not catchable, which is why the canceller stops the unit.

    Anti-vacuity: if pueue ever delivered a catchable signal, a wrapper could
    clean up its own detached session and agentctl's reaping would be dead
    weight. This turns red the day that changes.
    """
    caught = tmp_path / "caught"
    task_id = pueue.add(
        group="default",
        label="fixture:signal:job",
        command=(
            "sh",
            "-c",
            f"trap 'echo TERM > {caught}; exit 0' TERM; sleep 6; echo NONE > {caught}",
        ),
        working_directory=tmp_path,
    )
    deadline = time.monotonic() + 20
    while (task := pueue.task(task_id)) is None or task.status != "Running":
        assert time.monotonic() < deadline, "task never started"
        time.sleep(0.1)
    time.sleep(0.5)

    pueue.kill(task_id)
    pueue.wait(task_id, timeout_seconds=30)
    time.sleep(1)

    assert not caught.exists(), (
        "pueue delivered a catchable signal; the wrapper could clean up itself"
    )


def test_cancelling_a_task_reaps_every_descendant_it_started(
    live_pueue: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancel by task id ends the whole tree, and only it.

    Anti-vacuity: the grandchild leaves both the session and the process group,
    so a reap that signals the recorded group alone leaves it running. Only the
    cgroup still holds it.
    """
    if not Path(f"/run/user/{os.getuid()}/bus").exists():
        pytest.skip("no user systemd bus is available")
    monkeypatch.setenv(
        "DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{os.getuid()}/bus"
    )
    subprocess.run(["pueue", "group", "add", "normal"], check=True)
    subprocess.run(["pueue", "parallel", "-g", "normal", "1"], check=True)

    pids = tmp_path / "pids"
    scripts = {}
    for name, body in {
        "leader": '"$CHILD" &\nexec sleep 300\n',
        "child": 'setsid "$GRANDCHILD" &\nexec sleep 300\n',
        "grandchild": "exec sleep 300\n",
    }.items():
        script = tmp_path / f"{name}.sh"
        script.write_text(f'#!/bin/sh\necho "$$" >> "$PIDS"\n{body}')
        script.chmod(0o755)
        scripts[name] = script
    # The command must be a `agentctl-run` and one launch input, which is
    # what identifies a queued task's artifacts and the scope holding its
    # workload; anything else is another program that happens to be queued.
    wrapper = tmp_path / "agentctl-run"
    wrapper.write_text(
        f"#!/bin/sh\nexport PYTHONPATH={CHILD_PYTHONPATH}\nexport AGENTCTL_CONFIG={os.environ['AGENTCTL_CONFIG']}\n"
        f"export {exclusion.DIRECTORY_VARIABLE}={os.environ[exclusion.DIRECTORY_VARIABLE]}\n"
        f"export AGENTCTL_NVME_SCRATCH_ROOT={tmp_path / 'nvme'}\n"
        f'exec {sys.executable} -m agentctl.run "$@"\n'
    )
    wrapper.chmod(0o755)
    launch_path = tmp_path / "reaped-job.json"
    launch_path.write_text(
        json.dumps(
            {
                "job_id": "reaped-job",
                "project_id": "fixture",
                "operation": "verify",
                "argv": [str(scripts["leader"])],
                "environment": {
                    "HOME": os.environ["HOME"],
                    "PATH": os.environ["PATH"],
                    "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
                    "PYTHONPATH": CHILD_PYTHONPATH,
                    "PIDS": str(pids),
                    "CHILD": str(scripts["child"]),
                    "GRANDCHILD": str(scripts["grandchild"]),
                },
                "working_directory": str(tmp_path),
                "timeout_seconds": 300,
                "result_kind": "exit",
                "label": "fixture:verify:reaped",
                "log_path": str(tmp_path / "reaped-job.log"),
                "scratch": {
                    "kind": "nvme",
                    "path": str(tmp_path / "nvme" / "reaped-job"),
                },
            }
        )
    )
    config = Config(
        project_roots=(),
        event_spool=tmp_path / "events.jsonl",
        state_dir=tmp_path / "state",
        agentctl_executable="/fixture/agentctl",
    )
    task_id = pueue.add(
        group="normal",
        label="fixture:verify:reaped",
        command=(str(wrapper), str(launch_path)),
        working_directory=tmp_path,
    )
    unrelated = pueue.add(
        group="default",
        label="fixture:unrelated:job",
        command=("sh", "-c", "sleep 4; exit 0"),
        working_directory=tmp_path,
    )
    deadline = time.monotonic() + 60
    while len(started := pids.read_text().split() if pids.exists() else []) < 3:
        assert time.monotonic() < deadline, (
            f"the workload never started: {(tmp_path / 'reaped-job.log').read_text()}"
        )
        time.sleep(0.1)
    descendants = [int(pid) for pid in started]
    unit = unit_for(launch_path, "normal")
    for pid in descendants:
        assert unit in Path(f"/proc/{pid}/cgroup").read_text(), (
            "a descendant outside the task's scope is one a cancel cannot reach"
        )

    cancelled = launch.cancel(config, task_id)

    assert cancelled["unit"] == unit
    assert cancelled["state"] == "stopped"
    assert pueue.wait(task_id, timeout_seconds=60).result in {"Killed", "Failed"}
    for pid in descendants:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    assert pueue.wait(unrelated, timeout_seconds=60).succeeded, (
        "cancelling one task must not disturb another"
    )


def test_live_tasks_use_one_filtered_snapshot(monkeypatch):
    rows = {
        str(i): {"id": i, "status": {state: {}}, "group": "agent"}
        for i, state in enumerate(("Stashed", "Paused", "Queued", "Running"))
    }
    groups = {"agent": {"status": "Paused", "parallel_tasks": 2}}
    calls = []

    def run(arguments):
        calls.append(arguments)
        assert arguments == ["status", "--json", "status!=success", "status!=failed"]
        return json.dumps({"tasks": rows, "groups": groups})

    monkeypatch.setattr(pueue, "_run", run)
    result = pueue.live()
    assert len(calls) == 1
    assert {row.status for row in result.tasks.values()} == {
        "Stashed",
        "Paused",
        "Queued",
        "Running",
    }
    assert result.groups == groups


def test_live_native_filter_keeps_stashes_and_excludes_all_terminal_results(
    live_pueue, tmp_path
):
    def add(name, command, **kwargs):
        return pueue.add(
            group="default",
            label=f"fixture:{name}",
            command=command,
            working_directory=tmp_path,
            **kwargs,
        )

    success = add("success", ("true",))
    failure = add("failure", ("sh", "-c", "exit 3"))
    assert pueue.wait(success, timeout_seconds=5).succeeded
    assert pueue.wait(failure, timeout_seconds=5).result == "Failed"
    killed = add("killed", ("sleep", "30"))
    deadline = time.monotonic() + 5
    while pueue.task(killed).status != "Running":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    pueue.kill(killed)
    assert pueue.wait(killed, timeout_seconds=5).result == "Killed"
    stashed = add("stashed", ("true",), stashed=True)
    result = pueue.live()
    assert set(result.tasks) == {stashed}
    assert result.tasks[stashed].status == "Stashed"
    assert "default" in result.groups
    selected = pueue.tasks_by_ids([success, failure, killed, stashed])
    assert set(selected) == {success, failure, killed, stashed}
    assert all(selected[task_id].terminal for task_id in (success, failure, killed))


def test_selected_tasks_use_one_bounded_log_request(monkeypatch):
    calls = []

    def run(arguments):
        calls.append(arguments)
        return json.dumps(
            {str(i): {"task": LIVE_STATUS["tasks"][str(i)]} for i in (0, 1)}
        )

    monkeypatch.setattr(pueue, "_run", run)
    assert set(pueue.tasks_by_ids([1, 0, 1, 999])) == {0, 1}
    assert calls == [["log", "--json", "--lines", "0", "0", "1", "999"]]


def test_empty_selected_task_page_does_not_query_pueue(monkeypatch):
    def query(arguments):
        raise AssertionError("empty page queried pueue")

    monkeypatch.setattr(pueue, "_run", query)
    assert pueue.tasks_by_ids([]) == {}


@pytest.mark.parametrize(
    "payload", [[], {"0": {"task": {"id": 1, "status": "Queued"}}}]
)
def test_selected_tasks_refuse_malformed_or_mismatched_records(monkeypatch, payload):
    monkeypatch.setattr(pueue, "_run", lambda arguments: json.dumps(payload))
    with pytest.raises(pueue.PueueError):
        pueue.tasks_by_ids([0])


def test_history_tasks_request_metadata_without_output(monkeypatch):
    calls = []

    def query(arguments):
        calls.append(arguments)
        assert arguments == ["log", "--all", "--json", "--lines", "0"]
        return json.dumps(
            {key: {"task": row} for key, row in LIVE_STATUS["tasks"].items()}
        )

    monkeypatch.setattr(pueue, "_run", query)
    result = pueue.tasks()
    assert set(result) == {0, 1, 2}
    assert len(calls) == 1


def test_native_history_metadata_preserves_every_task_field_and_state(
    live_pueue, tmp_path
):
    def add(name, command, **kwargs):
        return pueue.add(
            group="default",
            label=f"fixture:{name}",
            command=command,
            working_directory=tmp_path,
            **kwargs,
        )

    def state(task_id, expected):
        deadline = time.monotonic() + 5
        while pueue.task(task_id).status != expected:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    pueue.set_parallel("default", 2)
    success = add("success", ("true",))
    failure = add("failure", ("sh", "-c", "exit 3"))
    pueue.wait(success, timeout_seconds=5)
    pueue.wait(failure, timeout_seconds=5)
    killed = add("killed", ("sleep", "30"))
    state(killed, "Running")
    pueue.kill(killed)
    pueue.wait(killed, timeout_seconds=5)
    running = add("running", ("sleep", "30"))
    paused = add("paused", ("sleep", "30"))
    try:
        state(running, "Running")
        state(paused, "Running")
        pueue._run(["pause", str(paused)])
        state(paused, "Paused")
        queued = add("queued", ("true",), after=(running,))
        stashed = add("stashed", ("true",), stashed=True)
        full = pueue.status().tasks
        assert set(full) == {success, failure, killed, running, paused, queued, stashed}
        assert pueue.tasks() == full
    finally:
        for task_id in (running, paused):
            if pueue.task(task_id).status in {"Running", "Paused"}:
                pueue.kill(task_id)


def test_native_fixture_uses_short_socket_path_and_refuses_inherited_config(
    tmp_path, monkeypatch
):
    import conftest as fixtures

    deep = tmp_path / ("nested-" * 20)
    deep.mkdir()
    monkeypatch.setenv("TMPDIR", str(deep))
    monkeypatch.setattr(tempfile, "tempdir", None)
    override = tmp_path / "foreign.yml"
    override.write_text("invalid: [")
    monkeypatch.setenv("PUEUE_CONFIG_PATH", str(override))
    monkeypatch.setenv("PUEUE_PROFILE", "foreign-fixture")
    daemon = fixtures.live_pueue.__wrapped__(monkeypatch)
    try:
        home = Path(next(daemon))
        assert home.parent.is_relative_to(deep)
        assert "PUEUE_CONFIG_PATH" not in os.environ
        assert "PUEUE_PROFILE" not in os.environ
        config = (home / ".config/pueue/pueue.yml").read_text()
        runtime = Path(
            next(
                line.split(": ", 1)[1]
                for line in config.splitlines()
                if line.strip().startswith("runtime_directory:")
            )
        )
        assert runtime.parent == Path("/tmp")
        assert runtime.stat().st_mode & 0o777 == 0o700
        sockets = list(runtime.glob("*.socket"))
        assert sockets and all(len(str(path).encode()) < 108 for path in sockets)
        task_id = pueue.add(
            group="default",
            label="fixture:isolated",
            command=("true",),
            working_directory=tmp_path,
        )
        assert pueue.wait(task_id, timeout_seconds=5).succeeded
    finally:
        daemon.close()
    assert not home.parent.exists()
    assert not runtime.exists()


def test_native_fixture_cleans_allocations_when_startup_fails(monkeypatch):
    import conftest as fixtures

    allocated = []
    original = tempfile.mkdtemp

    def allocate(*args, **kwargs):
        path = original(*args, **kwargs)
        allocated.append(Path(path))
        return path

    calls = []

    def run(arguments, **kwargs):
        calls.append(arguments)
        if arguments[0] == "pueued":
            raise subprocess.CalledProcessError(1, arguments)
        return subprocess.CompletedProcess(arguments, 1)

    monkeypatch.setattr(fixtures.tempfile, "mkdtemp", allocate)
    monkeypatch.setattr(fixtures.subprocess, "run", run)
    monkeypatch.setattr(fixtures.subprocess, "Popen", run)
    daemon = fixtures.live_pueue.__wrapped__(monkeypatch)
    with pytest.raises(subprocess.CalledProcessError):
        next(daemon)
    assert len(allocated) == 2
    assert all(not path.exists() for path in allocated)
    assert calls == [["pueue", "status", "--json"], ["pueued"]]


def test_add_passes_a_priority_before_the_command(
    stub_pueue: Path, tmp_path: Path
) -> None:
    pueue.add(
        group="fixture",
        label="fixture:compile",
        command=("agentctl-run", "input.json"),
        working_directory=tmp_path,
        priority=10,
    )
    pueue.add(
        group="fixture",
        label="fixture:test",
        command=("agentctl-run", "input.json"),
        working_directory=tmp_path,
    )
    first, second = _calls(stub_pueue)
    assert first.index("--priority=10") < first.index("--")
    assert not any(argument.startswith("--priority") for argument in second)


def test_a_negative_priority_is_accepted_by_pueue(
    live_pueue: str, tmp_path: Path
) -> None:
    pueue.group_add("fixture", 1)
    task_id = pueue.add(
        group="fixture",
        label="fixture:baseline",
        command=("true",),
        working_directory=tmp_path,
        stashed=True,
        priority=-100,
    )
    # Split as "--priority -100", pueue's parser rejected the value as a flag.
    status = json.loads(pueue._run(["status", "--json"]))
    assert status["tasks"][str(task_id)]["priority"] == -100


def test_native_priority_is_retained_when_reading_a_task():
    payload = {"id": 19, "status": "Queued", "priority": -5}
    assert pueue.Task.from_entry(payload).priority == -5
    payload["priority"] = 50
    assert pueue.Task.from_entry(payload).priority == 50


@pytest.mark.parametrize("prior_success", [False, True])
def test_clean_retains_an_unallocated_failure(
    live_pueue, config, tmp_path, prior_success
):
    wrapper = tmp_path / "agentctl-run"
    failure_script = "#!/bin/sh\nexit 23\n"
    if prior_success:
        wrapper.write_text(
            f"#!/bin/sh\nexport PYTHONPATH={CHILD_PYTHONPATH}\nexport AGENTCTL_CONFIG={os.environ['AGENTCTL_CONFIG']}\n"
            f"export {exclusion.DIRECTORY_VARIABLE}={os.environ[exclusion.DIRECTORY_VARIABLE]}\n"
            f"export AGENTCTL_NVME_SCRATCH_ROOT={tmp_path / 'nvme'}\n"
            "unset PUEUE_GROUP\n"
            f'exec {sys.executable} -m agentctl.run "$@"\n'
        )
    else:
        wrapper.write_text(failure_script)
    wrapper.chmod(0o755)
    job_id = "fixture-retry-before-allocation"
    path = config.inputs_dir / f"{job_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "job_id": job_id,
        "project_id": "fixture",
        "label": "fixture:retry",
        "operation": "retry",
        "working_directory": str(tmp_path),
        "argv": [sys.executable, "-c", 'print("first execution")'],
        "timeout_seconds": 10,
        "result_kind": "exit",
        "log_path": str(tmp_path / "retry.log"),
        "scratch": {"kind": "nvme", "path": str(tmp_path / "nvme" / job_id)},
        "environment": {"PATH": os.environ["PATH"]},
    }
    path.write_text(json.dumps(document))
    task_id = pueue.add(
        group="default",
        label=document["label"],
        command=(str(wrapper), str(path)),
        working_directory=tmp_path,
    )
    path.write_text(json.dumps({**document, "queue_task_id": task_id}))
    if prior_success:
        first = job_queries.wait(
            task_id, config=config, job_id=job_id, timeout_seconds=10
        )
        assert (first["phase"], first["attempt"]) == ("succeeded", 1), pueue.log(
            task_id
        )
        wrapper.write_text(failure_script)
        launch.retry(config, task_id, job_id)
    failure = job_queries.wait(
        task_id, config=config, job_id=job_id, timeout_seconds=10
    )
    assert (failure["phase"], failure["attempt"], failure["exit_code"]) == (
        "failed",
        0,
        23,
    )
    current_output = job_queries.read_job_artifact(config, task_id, job_id)
    assert current_output.job["attempt"] == current_output.page["attempt"] == 0
    assert current_output.page["available"] is False
    assert "first execution" not in job_queries.logs(config, task_id, job_id)
    launch.clean(config, task_id, job_id)
    terminal = job_queries.wait(task_id, config=config, job_id=job_id)
    assert (terminal["phase"], terminal["exit_code"], terminal["queue_present"]) == (
        "failed",
        23,
        False,
    )
    assert terminal["attempt"] == 0 and terminal["attempt_count"] == int(prior_success)
    if prior_success:
        pinned = job_queries.wait(task_id, config=config, job_id=job_id, attempt=1)
        assert (pinned["phase"], pinned["exit_code"]) == ("succeeded", 0)
        assert "first execution" in job_queries.logs(config, task_id, job_id, attempt=1)
    else:
        with pytest.raises(JobError, match="has no attempt 1"):
            job_queries.wait(task_id, config=config, job_id=job_id, attempt=1)


def test_reordered_queue_requires_the_current_numeric_id(
    live_pueue, config, project_root
):
    project = load_project_adapter(project_root)
    pueue.group_add("reorder", 1)
    pueue.pause("reorder")
    jobs = [
        launch.enqueue(
            config,
            project=project,
            operation="check",
            label=f"fixture:{name}",
            group="reorder",
            argv=["true"],
            working_directory=project_root,
            timeout_seconds=60,
            result_kind="exit",
            environment={},
        )
        for name in ("first", "second")
    ]
    first, second = jobs
    inputs = [config.inputs_dir / f"{job['job_id']}.json" for job in jobs]
    original = [path.read_bytes() for path in inputs]
    subprocess.run(
        ["pueue", "switch", str(first["task_id"]), str(second["task_id"])], check=True
    )
    controls = [
        lambda: job_queries.get_job(first["task_id"], config, first["job_id"]),
        lambda: launch.cancel(config, first["task_id"], job_id=first["job_id"]),
        lambda: launch.retry(config, first["task_id"], first["job_id"]),
        lambda: launch.clean(config, first["task_id"], first["job_id"]),
        lambda: job_queries.wait(
            first["task_id"], job_id=first["job_id"], config=config, timeout_seconds=1
        ),
    ]
    for control in controls:
        with pytest.raises(JobError, match="does not match job"):
            control()
    selected = job_queries.get_job(first["task_id"], config)
    assert selected["job_id"] == second["job_id"] and selected["phase"] == "queued"
    current = job_queries.get_job(second["task_id"], config, first["job_id"])
    assert current["job_id"] == first["job_id"] and current["phase"] == "queued"
    assert [path.read_bytes() for path in inputs] == original
