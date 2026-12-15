"""Job scratch outlives its active unit, not failed result bookkeeping."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from agentctl import owners, pueue, run
from conftest import child_environment
from test_run import outcome_of, user_manager, write_launch


def scratch_launch(tmp_path, monkeypatch, **overrides):
    root = tmp_path / "scratch"
    monkeypatch.setenv("AGENTCTL_NVME_SCRATCH_ROOT", str(root))
    path = root / "job-a"
    return path, write_launch(
        tmp_path, scratch={"kind": "nvme", "path": str(path)}, **overrides
    )


def test_post_exit_bookkeeping_failure_still_removes_owned_scratch(
    tmp_path, monkeypatch
):
    scratch, launch = scratch_launch(
        tmp_path, monkeypatch, argv=["sh", "-c", 'printf synthetic > "$TMPDIR/fixture"']
    )

    def fail_mask(*_args):
        raise RuntimeError("synthetic post-exit failure")

    monkeypatch.setattr(run, "_mask_logs", fail_mask)
    with pytest.raises(RuntimeError, match="synthetic post-exit failure"):
        run.main([str(launch)])
    assert not scratch.exists()
    assert (tmp_path / "job-a.log").exists()


@pytest.mark.parametrize("can_stop", [True, False])
def test_failed_unit_observation_stops_before_cleanup_or_retains_ownership(
    tmp_path, monkeypatch, can_stop
):
    user_manager()
    ready = tmp_path / "ready"
    code = (
        "import os,signal;from pathlib import Path;"
        'Path(os.environ["TMPDIR"],"fixture").write_text("synthetic");'
        f"Path({str(ready)!r}).write_text(str(os.getpid()));signal.pause()"
    )
    scratch, launch = scratch_launch(
        tmp_path, monkeypatch, pool="fixture", argv=[sys.executable, "-c", code]
    )
    unit = run.unit_for(launch, "fixture")
    original_start, original_ctl = run._start_service, run._systemctl

    def start(*args, **kwargs):
        result = original_start(*args, **kwargs)
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        return result

    def fail_observation(*_args):
        raise OSError("synthetic observation failure")

    def ctl(*args, **kwargs):
        if not can_stop and args[0] == "stop" and args[-1] == unit:
            return None
        return original_ctl(*args, **kwargs)

    monkeypatch.setattr(run, "_start_service", start)
    monkeypatch.setattr(run, "_wait_for_unit", fail_observation)
    monkeypatch.setattr(run, "_systemctl", ctl)
    try:
        assert run.main([str(launch)]) == run.REFUSED_EXIT_CODE
        pid = int(ready.read_text())
        if can_stop:
            assert not Path(f"/proc/{pid}").exists(), (
                "the child must exit before scratch is removed"
            )
            assert not scratch.exists()
        else:
            assert Path(f"/proc/{pid}").exists()
            assert (scratch / "fixture").read_text() == "synthetic"
            record = outcome_of(tmp_path)
            assert record["unit"] == unit
            assert "cleanup_error" in record["scratch"]
    finally:
        original_ctl("stop", unit)
        original_ctl("reset-failed", unit)


def test_exited_main_without_confirmed_stop_keeps_descendant_scratch(
    tmp_path, monkeypatch
):
    user_manager()
    child = tmp_path / "child.pid"
    scratch, launch = scratch_launch(
        tmp_path,
        monkeypatch,
        pool="fixture",
        argv=[
            "sh",
            "-c",
            'touch "$TMPDIR/fixture"; sleep 60 & printf "%s" "$!" > "$1"',
            "fixture",
            str(child),
        ],
    )
    unit = run.unit_for(launch, "fixture")
    original_ctl = run._systemctl

    def ctl(*args, **kwargs):
        if args == ("stop", unit):
            return None
        return original_ctl(*args, **kwargs)

    monkeypatch.setattr(run, "_systemctl", ctl)
    try:
        assert run.main([str(launch)]) == run.VANISHED_EXIT_CODE
        properties = run.unit_properties(unit)
        assert (properties["ActiveState"], properties["SubState"]) == (
            "active",
            "exited",
        )
        assert Path(f"/proc/{child.read_text()}").exists()
        assert (scratch / "fixture").exists()
        assert f"could not stop {unit}" in (tmp_path / "job-a.log").read_text()
        assert "cleanup_error" in outcome_of(tmp_path)["scratch"]
    finally:
        original_ctl("stop", unit)
        original_ctl("reset-failed", unit)
    assert not scratch.exists()


@pytest.mark.parametrize("exit_code", [0, 7])
def test_command_result_survives_scratch_cleanup(tmp_path, monkeypatch, exit_code):
    scratch, launch = scratch_launch(
        tmp_path,
        monkeypatch,
        argv=[
            sys.executable,
            "-c",
            'import os,sys;from pathlib import Path;Path(os.environ["TMPDIR"],"fixture").write_text("synthetic");print("retained command output");sys.exit(int(sys.argv[1]))',
            str(exit_code),
        ],
    )
    assert run.main([str(launch)]) == exit_code
    assert outcome_of(tmp_path)["exit_code"] == exit_code
    assert not scratch.exists()
    assert (tmp_path / "job-a.log").read_text() == "retained command output\n"


@pytest.mark.parametrize("cancel", [False, True])
def test_unit_timeout_and_cancellation_remove_only_stopped_scratch(
    tmp_path, monkeypatch, cancel
):
    user_manager()
    ready = tmp_path / "ready"
    code = (
        "import os,signal;from pathlib import Path;"
        'Path(os.environ["TMPDIR"],"fixture").write_text("synthetic");'
        f"Path({str(ready)!r}).write_text(str(os.getpid()));signal.pause()"
    )
    scratch, launch = scratch_launch(
        tmp_path,
        monkeypatch,
        pool="fixture",
        timeout_seconds=1 if not cancel else 30,
        argv=[sys.executable, "-c", code],
    )
    unit = run.unit_for(launch, "fixture")
    original_start = run._start_service
    if cancel:

        def start(*args, **kwargs):
            result = original_start(*args, **kwargs)
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists()
            marker = run.cancel_marker_for(tmp_path / "job-a.log")
            with (tmp_path / "job-a.attempts" / ".allocation.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                marker.write_text(json.dumps({"attempt": 1}))
                run._systemctl("stop", unit)
            return result

        monkeypatch.setattr(run, "_start_service", start)
    try:
        expected = run.CANCELLED_EXIT_CODE if cancel else run.TIMEOUT_EXIT_CODE
        assert run.main([str(launch)]) == expected
        assert ready.exists()
        assert not Path(f"/proc/{int(ready.read_text())}").exists()
        assert not scratch.exists()
    finally:
        run._systemctl("stop", unit)
        run._systemctl("reset-failed", unit)


def _wait_until(condition, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.05)
    return condition()


def test_the_unit_carries_its_own_scratch_removal(tmp_path, monkeypatch):
    scratch, launch = scratch_launch(tmp_path, monkeypatch)
    command = run._service_command(
        json.loads(launch.read_text()),
        unit="fixture.service",
        pool="normal",
        description="fixture",
        argv=["true"],
        environment={},
        stdout=tmp_path / "out",
        log_path=tmp_path / "log",
    )
    hooks = [value for value in command if value.startswith("ExecStopPost=")]
    assert hooks == [
        f"ExecStopPost=-{run.shutil.which('rm')} -rf --one-file-system -- {scratch}"
    ]


@pytest.mark.parametrize("ending", ["sigkill", "failure"])
def test_scratch_goes_with_the_unit_when_the_wrapper_died_first(
    tmp_path, monkeypatch, ending
):
    """The wrapper (the pueue task) can die with or before its unit, as when
    the kernel's out-of-memory killer takes it; the unit still removes its
    scratch when it ends, however it ends."""
    user_manager()
    ready, go = tmp_path / "ready", tmp_path / "go"
    code = (
        "import os,sys,time;from pathlib import Path;"
        'Path(os.environ["TMPDIR"],"fixture").write_text("synthetic");'
        f"Path({str(ready)!r}).write_text(str(os.getpid()))\n"
        f"while not Path({str(go)!r}).exists(): time.sleep(0.05)\n"
        "sys.exit(3)"
    )
    scratch, launch = scratch_launch(
        tmp_path, monkeypatch, pool="fixture", argv=[sys.executable, "-c", code]
    )
    unit = run.unit_for(launch, "fixture")
    wrapper = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys;from agentctl import run;sys.exit(run.main(sys.argv[1:]))",
            str(launch),
        ],
        env=child_environment(PYTHONPATH=os.pathsep.join(sys.path)),
    )
    try:
        assert _wait_until(ready.exists)
        assert (scratch / "fixture").read_text() == "synthetic"
        wrapper.send_signal(signal.SIGKILL)
        wrapper.wait(timeout=10)
        if ending == "sigkill":
            run._systemctl("kill", "--signal=SIGKILL", unit)
        else:
            go.write_text("")
        assert _wait_until(lambda: not scratch.exists()), (
            "the unit's stop hook must remove the scratch"
        )
    finally:
        if wrapper.poll() is None:
            wrapper.kill()
        run._systemctl("stop", unit)
        run._systemctl("reset-failed", unit)


def _task(task_id: int, job_id: str, status: str) -> pueue.Task:
    return pueue.Task(
        task_id=task_id,
        label="fixture",
        group="normal",
        status=status,
        result="Killed" if status == pueue.TERMINAL_STATUS else None,
        exit_code=None,
        path="/",
        dependencies=(),
        command=f"agentctl-run /state/inputs/{job_id}.json",
    )


def test_a_job_start_sweeps_only_scratch_no_job_or_process_holds(
    tmp_path, monkeypatch, scratch_roots
):
    root = scratch_roots["nvme"]
    names = ("job-running", "job-held", "job-ended", "job-unknown")
    for name in names:
        (root / name / "deep").mkdir(parents=True)
        (root / name / "deep" / "fixture").write_text("synthetic")
    monkeypatch.setattr(
        owners.pueue,
        "tasks",
        lambda: {
            1: _task(1, "job-running", "Running"),
            2: _task(2, "job-held", pueue.TERMINAL_STATUS),
            3: _task(3, "job-ended", pueue.TERMINAL_STATUS),
        },
    )
    # A process left behind by an ended job still works in its scratch.
    holder = subprocess.Popen(["sleep", "60"], cwd=root / "job-held" / "deep")
    try:
        run.sweep_ended_scratch()
    finally:
        holder.kill()
        holder.wait()
    assert sorted(path.name for path in root.iterdir()) == ["job-held", "job-running"]


def test_an_unreadable_queue_sweeps_nothing(tmp_path, monkeypatch, scratch_roots):
    (scratch_roots["nvme"] / "job-ended").mkdir(parents=True)

    def unreadable():
        raise pueue.PueueError("synthetic unreadable queue")

    monkeypatch.setattr(owners.pueue, "tasks", unreadable)
    run.sweep_ended_scratch()
    assert (scratch_roots["nvme"] / "job-ended").is_dir()


def test_only_a_queued_run_sweeps(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(run, "sweep_ended_scratch", lambda: calls.append(True))
    _scratch, launch = scratch_launch(tmp_path, monkeypatch)
    assert run.main([str(launch)]) == 0
    assert calls == []
    monkeypatch.setenv("PUEUE_ID", "7")
    assert run.main([str(launch)]) == 0
    assert calls == [True]


def test_a_retry_never_removes_scratch_the_first_attempt_refused_to_own(
    tmp_path, monkeypatch
):
    scratch, launch = scratch_launch(tmp_path, monkeypatch, pool="fixture")
    scratch.mkdir(parents=True)
    (scratch / "unowned").write_text("synthetic")
    monkeypatch.setattr(run, "_unit_snapshot", lambda unit: {})
    monkeypatch.setattr(run, "_unit_is_absent", lambda properties: True)
    for _attempt in (1, 2):
        assert run.main([str(launch)]) == run.REFUSED_EXIT_CODE
        assert (scratch / "unowned").read_text() == "synthetic"


def test_a_retry_reclaims_only_the_directory_an_attempt_recorded_creating(tmp_path):
    scratch = tmp_path / "scratch" / "job-a"
    scratch.mkdir(parents=True)
    record = tmp_path / "scratch-created.json"
    assert not run._created_here(record, scratch)
    observed = scratch.lstat()
    record.write_text(
        json.dumps(
            {"path": str(scratch), "dev": observed.st_dev, "ino": observed.st_ino}
        )
    )
    assert run._created_here(record, scratch)
    scratch.rmdir()
    scratch.mkdir()  # a replacement is not the recorded directory
    scratch_other = tmp_path / "keep"
    scratch_other.mkdir()
    assert not run._created_here(record, scratch_other)
