from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
from sinnix_runtime.observe.sources.agent_gateway import collect_agent_gateway


def test_native_timeout_reaps_descendant_before_closing_output(tmp_path, monkeypatch):
    pidfile = tmp_path / "child.pid"
    script = tmp_path / "probe.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import subprocess,sys,time\n"
        "from pathlib import Path\n"
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])\n"
        f"Path({str(pidfile)!r}).write_text(str(child.pid))\n"
        "time.sleep(30)\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("AGENTCTL_EXECUTABLE", str(script))
    assert "timed out" in collect_agent_gateway()["error"]
    pid = int(pidfile.read_text())
    state = Path(f"/proc/{pid}/stat")

    def stopped():
        try:
            return state.read_text().split(") ", 1)[1].startswith("Z ")
        except (FileNotFoundError, ProcessLookupError):
            # The entry vanishes, or reads as gone, while the process is reaped.
            return True

    try:
        # SIGKILL delivery is asynchronous for non-child descendants. The
        # parent is reaped, but this child may still be exiting on another CPU.
        deadline = time.monotonic() + 1
        while not stopped() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert stopped()
    finally:
        if not stopped():
            import os
            import signal

            os.kill(pid, signal.SIGKILL)


def test_snapshot_reads_one_bounded_owner_projection(tmp_path, monkeypatch):
    snapshot = {
        "schema": "sinnix.agentctl.job-snapshot.v1",
        "groups": {"agent": {"running": 1}},
        "jobs": [{"task_id": 7}],
        "omitted": {"total": 1, "active": 0, "terminal": 1},
        "coverage": {"active": {"total": 1, "returned": 1}},
    }
    script = tmp_path / "agentctl"

    def install(limit):
        script.write_text(
            f"#!{sys.executable}\nimport sys\n"
            f"assert sys.argv[1:] == ['--json', 'job', 'snapshot', '--limit', '{limit}']\n"
            f"print({json.dumps(snapshot)!r})\n"
        )
        script.chmod(0o755)

    monkeypatch.setenv("AGENTCTL_EXECUTABLE", str(script))
    install(100)
    assert collect_agent_gateway(101) == {
        **snapshot,
        "schema": "sinnix-observe-agentctl-v2",
        "available": True,
        "error": None,
    }
    snapshot["jobs"].append({"task_id": 8})
    install(1)
    assert "invalid job rows" in collect_agent_gateway(0)["error"]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (None, "unavailable"),
        ("exit 1", "rejected"),
        ("echo '{'", "malformed"),
        ("echo '{}'", "bounded job document"),
        ("exec head -c 4194304 /dev/zero", "protocol bound"),
    ],
)
def test_agent_gateway_keeps_owner_failure_visible(body, reason, tmp_path, monkeypatch):
    script = tmp_path / "agentctl"
    if body:
        script.write_text("#!/bin/sh\n" + body + "\n")
        script.chmod(0o755)
    monkeypatch.setenv("AGENTCTL_EXECUTABLE", str(script))
    out = collect_agent_gateway()
    assert out["available"] is False
    assert out["jobs"] == []
    assert reason in out["error"]
