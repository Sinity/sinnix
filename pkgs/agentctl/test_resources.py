import hashlib
import json
import os
from pathlib import Path

from agentctl import build_receipt, exclusion, pressure, resources

POLICY = {"reserve": 0.05, "protected_mib": 0, "headroom": 2}


def sample(config, job, seconds, peak):
    path = config.jobs_dir / f"{job}.attempts/1/output.outcome"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {"outcome": "success", "duration_seconds": seconds, "memory_peak_mib": peak}
        )
    )
    event = {
        "operation": "check",
        "project": "fixture",
        "attempt": 1,
        "job_id": job,
        "outcome": "success",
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
