"""Only one memory-heavy job runs at a time, and nobody waits for itself."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from agentctl import config as config_module
from agentctl import exclusion, launch, run, turn
from agentctl.config import ConfigError, OperationTurn
from agentctl.job_queries import JobError
from agentctl.projects import load_project_adapter
from conftest import FakePueue, read_launch
from test_run import fake_systemd, log_of, outcome_of, write_launch  # noqa: F401

DOOR = [sys.executable, turn.__file__, "9"]


def until(condition, seconds: float = 10) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "did not happen in time"
        time.sleep(0.01)


@pytest.fixture(autouse=True)
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A calm host with 24 GiB free, and quick polling."""
    (tmp_path / "psi").write_text("full avg10=0 avg60=0\n")
    (tmp_path / "mem").write_text(f"MemAvailable: {24 << 20} kB\n")
    monkeypatch.setenv("MEMORY_DOOR_PSI", str(tmp_path / "psi"))
    monkeypatch.setenv("MEMORY_DOOR_MEMINFO", str(tmp_path / "mem"))
    monkeypatch.setattr(turn, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(exclusion, "POLL_SECONDS", 0.02)
    turn.directory().mkdir(parents=True, exist_ok=True)
    return tmp_path


@pytest.fixture
def door(tmp_path: Path):
    """Start commands through memory-door; all of them are gone afterwards."""
    started = []

    def start(code: str, *before: str, **options):
        process = subprocess.Popen(
            [*DOOR, *before, sys.executable, "-c", code],
            cwd=tmp_path,
            start_new_session=True,
            **options,
        )
        started.append(process)
        return process

    yield start
    for process in started:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


# Runs until the file named by its first word exists.
HOLD = "import pathlib,time\npathlib.Path('{0}.runs').touch()\nwhile not pathlib.Path('{0}.end').exists(): time.sleep(.01)\n"


@contextmanager
def holder(**options):
    with turn.held(9, "the holder", **options) as held:
        assert held is not None
        yield held


def test_a_second_command_waits_and_exit_codes_pass(tmp_path: Path, door) -> None:
    first = door(HOLD.format("a") + "exit(19)")
    until((tmp_path / "a.runs").exists)
    second = door("exit(7)")
    with pytest.raises(subprocess.TimeoutExpired):
        second.wait(timeout=0.4)
    (tmp_path / "a.end").touch()
    assert first.wait(timeout=10) == 19
    assert second.wait(timeout=10) == 7


def test_pressure_is_read_after_the_turn_is_free(tmp_path: Path, door) -> None:
    with (turn.directory() / "running").open("a") as old:
        fcntl.flock(old, fcntl.LOCK_SH)
        job = door("exit(0)")
        with pytest.raises(subprocess.TimeoutExpired):
            job.wait(timeout=0.4)
        (tmp_path / "psi").write_text("full avg10=30 avg60=30\n")
    with pytest.raises(subprocess.TimeoutExpired):
        job.wait(timeout=0.4)
    (tmp_path / "psi").write_text("full avg10=0 avg60=0\n")
    assert job.wait(timeout=10) == 0


def test_a_command_keeps_the_turn_when_its_supervisor_is_killed(
    tmp_path: Path, door
) -> None:
    first = door(HOLD.format("a"))
    until((tmp_path / "a.runs").exists)
    first.kill()
    first.wait()
    second = door("exit(0)")
    with pytest.raises(subprocess.TimeoutExpired):
        second.wait(timeout=0.4)
    (tmp_path / "a.end").touch()
    assert second.wait(timeout=10) == 0


def test_a_killed_holder_frees_the_turn(tmp_path: Path, door) -> None:
    """The job wrapper's case: its command is a unit that inherits no lock."""
    wrapper = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import time\nfrom agentctl import turn\n"
            "with turn.held(9, 'job') as held:\n print(held.mark, flush=True)\n time.sleep(60)",
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    mark = wrapper.stdout.readline().strip()
    assert turn.alive(mark)
    wrapper.kill()
    wrapper.wait()
    assert not turn.alive(mark) and turn.holder() is None
    assert door("exit(0)").wait(timeout=10) == 0


def test_a_door_inside_a_door_runs_and_two_of_them_take_turns(
    tmp_path: Path, door
) -> None:
    child = (
        "import os,time\n"
        "fd=os.open('busy',os.O_CREAT|os.O_EXCL)\ntime.sleep(.3)\nos.unlink('busy')\n"
    )
    parent = (
        "import subprocess,sys\n"
        f"run=lambda *deeper: subprocess.Popen([*{DOOR!r},*deeper,sys.executable,'-c',{child!r}])\n"
        # Side by side, one of them through a further door of its own.
        f"both=[run(), run(*{DOOR!r})]\n"
        "sys.exit(max(p.wait() for p in both))\n"
    )
    assert door(parent).wait(timeout=20) == 0


def test_a_child_that_outlives_its_parent_holds_the_next_one_off(
    tmp_path: Path, door
) -> None:
    detached = (
        "import subprocess,sys\n"
        f"subprocess.Popen([*{DOOR!r},sys.executable,'-c',{HOLD.format('child')!r}])\n"
        + HOLD.format("parent")
    )
    first = door(detached)
    until((tmp_path / "child.runs").exists)
    (tmp_path / "parent.end").touch()
    assert first.wait(timeout=10) == 0
    second = door("exit(0)")
    with pytest.raises(subprocess.TimeoutExpired):
        second.wait(timeout=0.4)
    (tmp_path / "child.end").touch()
    assert second.wait(timeout=10) == 0


def test_children_leave_the_rotation_alone(
    tmp_path: Path, door, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build's child runs although research waits, and counts as no turn."""
    root = turn.directory()
    monkeypatch.setenv("AGENTCTL_OPERATION", "gate_check")
    child = (
        f"import subprocess; subprocess.run([*{DOOR!r},'touch','child'], check=True)"
    )
    with (root / "line-research").open("a") as research, holder() as held:
        fcntl.flock(research, fcntl.LOCK_EX)
        monkeypatch.setenv(turn.VARIABLE, held.mark)
        assert door(child).wait(timeout=10) == 0
        assert (tmp_path / "child").exists()
        assert (root / "last-class").read_text() == "build"
        assert not (root / "line-landing").exists()


def test_the_command_does_not_see_its_class(
    door, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(turn.CLASS_VARIABLE, "landing")
    code = f"import os; exit({turn.CLASS_VARIABLE!r} in os.environ)"
    assert door(code).wait(timeout=10) == 0
    assert (turn.directory() / "last-class").read_text() == "landing"


def test_the_wait_counts_from_submission_and_reaches_nested_commands(
    door, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(Path(turn.__file__).parent))
    monkeypatch.setenv("PYTHONPATH", str(Path(turn.__file__).parent))
    monkeypatch.setenv(turn.SUBMITTED_VARIABLE, str(time.time() - 1600))
    look = (
        "import os, turn\n"
        f"assert {turn.SUBMITTED_VARIABLE!r} not in os.environ\n"
        "assert 1600 <= turn.entry_wait(os.environ[turn.VARIABLE]) < 1660\n"
    )
    assert door(look).wait(timeout=10) == 0
    # A door inside the door: the same wait, not its own of no time.
    assert door(look, *DOOR).wait(timeout=10) == 0
    monkeypatch.setenv(turn.SUBMITTED_VARIABLE, "yesterday")
    fresh = "import os, turn; exit(turn.entry_wait(os.environ[turn.VARIABLE]) > 60)"
    assert door(fresh).wait(timeout=10) == 0


@pytest.mark.parametrize(
    "operation,line",
    [
        ("gate_check", "landing"),
        ("lean_lake", "research"),
        ("lefttosolve_lean", "research"),
        ("lefttosolve_research", "research"),
        ("focused", "build"),
    ],
)
def test_a_job_waits_in_the_line_of_its_operation(
    tmp_path: Path, wrapper, operation: str, line: str
) -> None:
    assert run.main([str(compiling(tmp_path, operation=operation))]) == 0
    assert (turn.directory() / "last-class").read_text() == line


@pytest.mark.parametrize(
    "arguments,line",
    [
        (
            ["/target/debug/xtask", "land", "--prefixes", "/source", "/target"],
            "landing",
        ),
        (["/target/debug/xtask", "test", "land", "--prefixes", "x"], None),
        (["echo", "land", "--prefixes", "/source", "/target"], None),
        (["bash", "-c", "xtask land --prefixes /source /target"], None),
        (["env", "MEMORY_DOOR_CLASS=landing", "cargo", "build"], None),
    ],
)
def test_the_second_check_of_a_landing_waits_in_its_line(
    fake_pueue: FakePueue,
    config,
    project_root: Path,
    arguments: list[str],
    line: str | None,
) -> None:
    project = load_project_adapter(project_root)
    operation = replace(
        project.operation("check"), name="exec", command=("env",), arguments="required"
    )
    view = launch.start_operation(
        replace(
            config, turns={(project.project_id, "exec"): OperationTurn(9, "always")}
        ),
        project,
        operation,
        extra_argv=arguments,
        fresh=True,
    )
    started = read_launch(config, fake_pueue.task(view["task_id"]))
    assert started["turn_gib"] == 9 and started.get("turn_line") == line


def test_both_checks_of_a_landing_compile_one_after_the_other(
    tmp_path: Path, wrapper
) -> None:
    """The queue takes no turn; its two jobs do, and never overlap."""
    # Whole paths: the fixture's systemd-run does not change directory.
    busy, done = str(tmp_path / "busy"), str(tmp_path / "done")
    served = str(turn.directory() / "last-class")
    alone = (
        f"import os,time\nfd=os.open({busy!r},os.O_CREAT|os.O_EXCL)\n"
        f"line=open({served!r}).read()\ntime.sleep(.3)\nos.unlink({busy!r})\n"
        f"open({done!r},'a').write(line+' ')"
    )
    jobs = []
    for name, options in (
        ("gate", {"operation": "gate_check"}),
        ("prefix", {"operation": "exec", "turn_line": "landing"}),
    ):
        jobs.append(
            compiling(
                tmp_path,
                name=f"{name}.json",
                job_id=name,
                log_path=str(tmp_path / f"{name}.log"),
                argv=[sys.executable, "-c", alone],
                **options,
            )
        )
    program = "import sys; from agentctl import run; sys.exit(run.main([sys.argv[1]]))"
    started = [
        subprocess.Popen([sys.executable, "-c", program, str(job)]) for job in jobs
    ]
    assert [process.wait(timeout=30) for process in started] == [0, 0]
    assert (tmp_path / "done").read_text() == "landing landing "


def test_research_jobs_share_one_turn_across_an_admission_change(
    tmp_path: Path, wrapper
) -> None:
    """A queued job keeps its door. Older checkouts inherit the native turn."""
    served = str(turn.directory() / "last-class")
    busy = str(tmp_path / "busy")
    done = str(tmp_path / "done")
    work = (
        "import os,sys,time\n"
        f"assert open({served!r}).read() == 'research'\n"
        f"fd=os.open({busy!r}, os.O_CREAT | os.O_EXCL)\n"
        "time.sleep(.15)\n"
        f"os.unlink({busy!r})\n"
        f"open({done!r},'a').write(sys.argv[1]+' ')"
    )
    jobs = []
    for name, prefix, options in (
        ("queued", DOOR, {}),
        ("older", DOOR, {"turn_gib": 12}),
        ("native", [], {"turn_gib": 12}),
    ):
        jobs.append(
            write_launch(
                tmp_path,
                name=f"{name}.json",
                job_id=name,
                pool="bulk",
                operation="lean_lake",
                scratch={"kind": "nvme", "path": str(tmp_path / "nvme" / name)},
                log_path=str(tmp_path / f"{name}.log"),
                argv=[*prefix, sys.executable, "-c", work, name],
                **options,
            )
        )
    program = "import sys; from agentctl import run; sys.exit(run.main([sys.argv[1]]))"
    started = [
        subprocess.Popen([sys.executable, "-c", program, str(job)]) for job in jobs
    ]
    assert [process.wait(timeout=30) for process in started] == [0, 0, 0]
    assert sorted((tmp_path / "done").read_text().split()) == [
        "native",
        "older",
        "queued",
    ]


def test_the_mark_of_an_ended_turn_means_nothing() -> None:
    with holder() as ended:
        assert turn.alive(ended.mark)
    assert not turn.alive(ended.mark)
    # A killed holder leaves its file behind.
    (turn.directory() / f"turn-{ended.mark}").touch()
    assert not turn.alive(ended.mark)
    with (
        holder(),
        turn.held(9, "late", parent=ended.mark, cancelled=lambda: True) as late,
    ):
        assert late is None


def test_a_cancelled_waiter_leaves_the_line(door) -> None:
    stop = threading.Event()
    seen: list[object] = []

    def wait() -> None:
        with turn.held(9, "waiter", cancelled=stop.is_set) as held:
            seen.append(held)

    with holder():
        waiter = threading.Thread(target=wait, daemon=True)
        waiter.start()
        time.sleep(0.2)
        stop.set()
        waiter.join(timeout=10)
        assert seen == [None]
    assert door("exit(0)").wait(timeout=10) == 0


def compiling(tmp_path: Path, **options) -> Path:
    return write_launch(tmp_path, pool="bulk", turn_gib=9, **options)


@pytest.fixture
def wrapper(fake_systemd, fake_pueue: FakePueue):  # noqa: F811
    fake_pueue.groups["bulk"] = 0
    return fake_systemd


def test_a_compiling_job_waits_visibly_and_not_as_runtime(
    tmp_path: Path, wrapper
) -> None:
    job = compiling(tmp_path)
    shown = []

    def look() -> None:
        until(lambda: exclusion.waiting_for(job) is not None)
        shown.append(exclusion.waiting_for(job))
        time.sleep(0.5)
        first.__exit__(None, None, None)

    first = holder()
    first.__enter__()
    looking = threading.Thread(target=look, daemon=True)
    looking.start()
    assert run.main([str(job)]) == 0
    looking.join()
    assert shown[0].startswith("waiting for the compile turn, held by the holder since")
    outcome = outcome_of(tmp_path)
    assert outcome["turn_seconds"] >= 0.5 > outcome["duration_seconds"]
    parts = ("turn_seconds", "exclusion_seconds", "preparation_seconds")
    assert outcome["admission_seconds"] == pytest.approx(
        sum(outcome[name] for name in parts), abs=1e-5
    )
    assert any(a.startswith("--setenv=AGENTCTL_TURN=") for a in wrapper.run_argv())


def test_a_job_without_a_turn_passes_on_the_one_it_is_inside(
    tmp_path: Path, wrapper
) -> None:
    """A landing queue started by the holder: its check must recognise the turn."""
    with holder(submitted=time.time() - 1600) as held:
        queue = write_launch(tmp_path, pool="bulk", inside_turn=held.mark)
        assert run.main([str(queue)]) == 0
        outcome = outcome_of(tmp_path)
        assert 1600 <= outcome["entry_wait_seconds"] < 1660
        assert outcome["admission_seconds"] < 60
        assert f"--setenv=AGENTCTL_TURN={held.mark}" in wrapper.run_argv()
        check = compiling(tmp_path, name="check.json", inside_turn=held.mark)
        assert run.main([str(check)]) == 0
    assert "waiting" not in log_of(tmp_path)


def test_a_job_queued_by_an_older_version_runs_as_before(
    tmp_path: Path, wrapper
) -> None:
    with holder():
        assert run.main([str(write_launch(tmp_path, pool="bulk"))]) == 0


def test_an_independent_check_does_not_wait_forever(
    tmp_path: Path, wrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holder waits for a check that a queue without its mark started."""
    monkeypatch.setattr(turn, "STUCK_SECONDS", 0.3)
    with holder():
        assert run.main([str(compiling(tmp_path))]) != 0
    assert outcome_of(tmp_path)["outcome"] == "refused"
    assert "not started: the holder has held the compile turn" in log_of(tmp_path)
    assert wrapper.run_argv() == []


@pytest.mark.parametrize("line,limit", [("build", 5), ("research", 0.1)])
def test_a_legitimate_long_holder_refuses_nobody(
    tmp_path: Path, wrapper, monkeypatch: pytest.MonkeyPatch, line, limit
) -> None:
    """A job may come late to a long build, and Lean may run for hours."""
    monkeypatch.setattr(turn, "STUCK_SECONDS", limit)
    statuses: list[int] = []
    job = str(compiling(tmp_path))
    waiter = threading.Thread(target=lambda: statuses.append(run.main([job])))
    with holder(line=line):
        record = turn.directory() / "holder"
        now = json.loads(record.read_text())
        record.write_text(json.dumps(now | {"since": now["since"] - 14_000}))
        waiter.start()
        time.sleep(0.6)
        assert statuses == [] and wrapper.run_argv() == []
    waiter.join(timeout=20)
    assert statuses == [0]


def test_a_job_waits_for_a_measurement_without_the_turn(
    tmp_path: Path, wrapper, door
) -> None:
    measuring = exclusion.held("exclusive", cancelled=lambda: False, announce=print)
    measuring.__enter__()
    log = tmp_path / "job-a.log"

    def waits() -> bool:
        try:
            return "waiting for a measurement" in log.read_text()
        except FileNotFoundError:  # the job has not opened its log yet
            return False

    job = threading.Thread(
        target=run.main, args=([str(compiling(tmp_path))],), daemon=True
    )
    job.start()
    until(waits)
    assert door("exit(0)").wait(timeout=10) == 0
    measuring.__exit__(None, None, None)
    job.join(timeout=10)
    assert outcome_of(tmp_path)["outcome"] == "success"


def test_who_takes_the_turn_is_decided_at_the_start(
    fake_pueue: FakePueue,
    config,
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = load_project_adapter(project_root)
    operation = project.operation("check")

    def started(when: str | None, **options) -> dict:
        turns = {(project.project_id, "check"): OperationTurn(7, when)} if when else {}
        view = launch.start_operation(
            replace(config, turns=turns), project, operation, fresh=True, **options
        )
        return read_launch(config, fake_pueue.task(view["task_id"]))

    assert started("always")["turn_gib"] == 7
    for when in ("snapshot", "request", None):
        assert "turn_gib" not in started(when)
    assert started("request", take_turn=True)["turn_gib"] == 7
    assert started(None, take_turn=True)["turn_gib"] == 9
    with holder() as held:
        monkeypatch.setenv(turn.VARIABLE, held.mark)
        assert started(None)["inside_turn"] == held.mark
        measuring = replace(config, pool_measurement={"measurement": "exclusive"})
        with pytest.raises(JobError, match="inside a held compile turn"):
            launch.start_operation(measuring, project, operation, timing="controlled")


def test_only_declared_light_selections_share_with_compilers(
    fake_pueue: FakePueue, config, project_root: Path
) -> None:
    project = load_project_adapter(project_root)
    operation = project.operation("check")
    turns = {
        (project.project_id, "check"): OperationTurn(
            7, "always", frozenset(("--keep-going", "fixture", "format"))
        )
    }

    def started(*args, requested=False):
        view = launch.start_operation(
            replace(config, turns=turns),
            project,
            operation,
            fresh=True,
            extra_argv=args,
            take_turn=requested,
        )
        return read_launch(config, fake_pueue.task(view["task_id"]))

    assert "turn_gib" not in started("--keep-going", "fixture", "format")
    assert started("fixture", requested=True)["turn_gib"] == 7
    for args in [(), ("--keep-going",), ("fixture", "build"), ("fixture", "--other")]:
        assert started(*args)["turn_gib"] == 7


def test_a_turn_needs_a_pool_without_a_limit(tmp_path: Path) -> None:
    def load(width: int, **settings):
        path = tmp_path / "agentctl.json"
        path.write_text(
            json.dumps(
                {
                    "pools": {"gate": {"parallel": width}},
                    "operations": {"fixture": {"gate_check": settings}},
                }
            )
        )
        return config_module.load_config(path)

    loaded = load(0, pool="gate", turn=9, turnFor="snapshot")
    assert loaded.turns == {("fixture", "gate_check"): OperationTurn(9, "snapshot")}
    assert load(1, pool="gate", turn=None).turns == {}
    with pytest.raises(ConfigError, match="without a limit"):
        load(1, pool="gate", turn=9)
