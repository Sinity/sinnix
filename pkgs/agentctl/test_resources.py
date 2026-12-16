import hashlib
import json
import os
from pathlib import Path

from agentctl import build_receipt, exclusion, pressure, resources

POLICY = {"reserve": 0.05, "protected_mib": 0, "headroom": 2}


def sample(config, job, seconds, peak, outcome="success"):
    path = config.jobs_dir / f"{job}.attempts/1/output.outcome"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {"outcome": outcome, "duration_seconds": seconds, "memory_peak_mib": peak}
        )
    )
    event = {
        "operation": "check",
        "project": "fixture",
        "attempt": 1,
        "job_id": job,
        "outcome": outcome,
        "outcome_ref": {
            "path": str(path),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        },
    }
    with config.event_spool.open("a") as stream:
        print(json.dumps(event), file=stream)
    return path


def test_measured_history_and_projection(config, capsys, monkeypatch):
    sample(config, "a", 10, 100)
    sample(config, "b", 20, 200)
    sample(config, "c", 15, 180)
    sample(config, "bad", 200, 1000).write_text("{}")
    sample(config, "current", 45, 350)
    view = {
        "operation": "check",
        "project": "fixture",
        "job_id": "current",
        "phase": "running",
        "started_at": "1970-01-01T00:00:05Z",
        "enqueued_at": "1970-01-01T00:00:01Z",
    }
    monkeypatch.setattr("time.time", lambda: 50)
    report = pressure.WaitReport(config)
    for _ in range(10):
        report.progress(view)
    report.finish(
        {
            **view,
            "phase": "failed",
            "outcome": {
                "outcome": "timeout",
                "duration_seconds": 45,
                "memory_peak_mib": 350,
            },
        },
        "error: stopped",
    )
    lines = capsys.readouterr().err.splitlines()
    assert len(lines) == 5 and "30s over median" in lines[0]
    assert "verdict timeout, first failure error: stopped, queue 4.0s" in lines[-1]
    assert "3.0× median 15s" in lines[-1]
    bounds = resources.derive(POLICY, report.history)
    assert (bounds.maximum, bounds.expected, bounds.deadline) == (400, 180, 40)


def test_first_run_reserves_all_and_cancel_releases(tmp_path, monkeypatch):
    monkeypatch.setenv(exclusion.DIRECTORY_VARIABLE, str(tmp_path))
    first = resources.derive(POLICY, resources.History())
    known = resources.derive(POLICY, resources.History((10,), (2,)))

    def reserve(bounds):
        return resources.reserve(
            bounds, cancelled=lambda: True, announce=lambda text: None
        )

    with reserve(first) as admitted:
        assert admitted
        with reserve(known) as other:
            assert not other
    with reserve(known) as admitted, reserve(known) as second:
        assert admitted and second
        with reserve(first) as blocked:
            assert not blocked
    assert not list(tmp_path.glob("reservation-*"))


def test_build_keeps_exact_reported_executable(tmp_path, monkeypatch):
    source = tmp_path / "program"
    source.write_bytes(b"built")
    (tmp_path / "rustc").write_text("#!/bin/sh\necho 'host: example'\n")
    cargo = tmp_path / "cargo"
    event = {
        "reason": "compiler-artifact",
        "target": {"kind": ["bin"]},
        "profile": {"test": False},
        "executable": str(source),
    }
    cargo.write_text("#!/bin/sh\necho '" + json.dumps(event) + "'\n")
    for command in (cargo, tmp_path / "rustc"):
        command.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + os.environ["PATH"])
    result = build_receipt.build(
        ["cargo", "xtask", "build", "--bin", "program"], "tree", tmp_path
    )
    source.write_bytes(b"changed")
    assert result["tree"] == "tree" and result["toolchain"] == "host: example"
    assert Path(result["path"]).read_bytes() == b"built"
    assert result["digest"] == "sha256:" + hashlib.sha256(b"built").hexdigest()
    assert "--release" in result["flags"]


def test_wait_separates_memory_admission_from_command(config, monkeypatch, capsys):
    sample(config, "usual", 10, 100)
    job = {
        "project": "fixture",
        "operation": "check",
        "phase": "running",
        "group": "disposable",
        "input_path": "/input.json",
        "started_at": "1970-01-01T00:00:05Z",
    }
    monkeypatch.setattr("time.time", lambda: 305)
    monkeypatch.setattr(pressure, "unit_memory", lambda unit: None)
    monkeypatch.setattr(pressure, "_systemctl", lambda *args: "0")
    report = pressure.WaitReport(config)
    report.progress(job)
    waiting = capsys.readouterr().err
    assert "300s since dispatch" in waiting and "× median" not in waiting
    monkeypatch.setattr(pressure, "_systemctl", lambda *args: "20000000")
    monkeypatch.setattr("time.monotonic", lambda: 50)
    report.progress(job)
    assert "30s elapsed, 3.0× median" in capsys.readouterr().err
    report.finish(
        {
            **job,
            "phase": "succeeded",
            "outcome": {"duration_seconds": 30, "admission_seconds": 270},
        }
    )
    assert "admission 270.0s, runtime 30s (3.0× median" in capsys.readouterr().err


def test_waiting_first_job_drains_before_later_small_job(tmp_path, monkeypatch):
    monkeypatch.setenv(exclusion.DIRECTORY_VARIABLE, str(tmp_path))
    first = resources.derive(POLICY, resources.History())
    small = resources.derive(POLICY, resources.History((10,), (2,)))

    def cancel():
        with resources.reserve(
            small, cancelled=lambda: True, announce=lambda text: None
        ) as other:
            assert not other
        return True

    with resources.reserve(
        small, cancelled=lambda: False, announce=lambda text: None
    ) as running:
        assert running
        with resources.reserve(
            first, cancelled=cancel, announce=lambda text: None
        ) as admitted:
            assert not admitted


def test_cancelled_admission_is_not_command_time(capsys):
    report = pressure.WaitReport(None)
    report.finish(
        {
            "phase": "cancelled",
            "started_at": "1970-01-01T00:00:05Z",
            "ended_at": "1970-01-01T00:10:05Z",
            "outcome": {"admission_seconds": 600},
        }
    )
    assert "admission 600.0s, runtime unknown" in capsys.readouterr().err


def test_caller_ceiling_applies_to_first_and_measured_commands():
    from agentctl.resources import History, derive
    from conftest import TEST_POLICY

    history = History((20,), (8,))
    assert derive(TEST_POLICY, History(), requested=5).deadline == 5
    assert derive(TEST_POLICY, history, requested=5).deadline == 5
    assert derive(TEST_POLICY, history, requested=30).deadline == 16


def test_contended_admission_waits_in_kernel_and_can_cancel(tmp_path, monkeypatch):
    import fcntl

    monkeypatch.setenv(exclusion.DIRECTORY_VARIABLE, str(tmp_path))
    bounds = resources.derive(POLICY, resources.History())
    with (tmp_path / "admission.lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with resources.reserve(
            bounds, cancelled=lambda: True, announce=print
        ) as admitted:
            assert not admitted

        def release():
            fcntl.flock(held, fcntl.LOCK_UN)
            return False

        with resources.reserve(bounds, cancelled=release, announce=print) as admitted:
            assert admitted
            assert len(list(tmp_path.glob("reservation-*"))) == 1


def test_only_timeouts_since_last_success_extend_next_deadline(config):
    def history():
        return resources.histories(config, "fixture", ["check"])["check"]

    sample(config, "warm", 4, 100)
    sample(config, "cold", 9.1, 400, "timeout")
    sample(config, "cancelled", 200, 800, "cancelled")
    measured = history()
    assert measured.durations == (4,) and measured.peaks == (100,)
    assert resources.derive(POLICY, measured).deadline == 19
    assert resources.derive(POLICY, measured, requested=7).deadline == 7
    sample(config, "finished", 5, 110)
    assert resources.derive(POLICY, history()).deadline == 10
