from __future__ import annotations

import json
import time
from pathlib import Path

from sinnix_capture_screen import capture, daemon, hypr


def test_timed_out_grim_reports_its_wait_state_and_is_killed(tmp_path: Path) -> None:
    fake_grim = tmp_path / "grim"
    pid_file = tmp_path / "pid"
    fake_grim.write_text(f'#!/bin/sh\necho $$ > {pid_file}\nexec sleep 30\n')
    fake_grim.chmod(0o755)

    started = time.monotonic()
    png, reason = capture.run_grim(str(fake_grim), "DP-3", None, timeout=0.5)

    assert png is None
    assert time.monotonic() - started < 5
    assert reason.startswith(f"{capture.TIMEOUT_REASON} after 0.5s (grim state=")
    assert "wchan=" in reason
    # The child was killed and reaped, not left behind.
    assert not Path(f"/proc/{int(pid_file.read_text())}").exists()


def test_process_wait_parses_state_after_command_name(tmp_path: Path) -> None:
    proc = tmp_path / "42"
    proc.mkdir()
    (proc / "stat").write_text("42 (a) b (c)) D 1 42 42 0\n")
    (proc / "wchan").write_text("nv_drm_atomic_commit")

    assert (
        capture.process_wait(42, proc_root=tmp_path)
        == "state=D wchan=nv_drm_atomic_commit"
    )
    assert capture.process_wait(7, proc_root=tmp_path) == "state=? wchan=?"


def test_compositor_pid_reads_instance_lock(tmp_path: Path) -> None:
    lock = tmp_path / "hypr" / "sig" / "hyprland.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("6311\nwayland-1\n")

    assert hypr.compositor_pid(str(tmp_path), "sig") == 6311
    assert hypr.compositor_pid(str(tmp_path), "other") is None


def test_stall_context_names_compositor_wait_and_output_power() -> None:
    monitors = [{"name": "DP-3", "dpmsStatus": True, "disabled": False}]

    context = daemon._screencopy_stall_context(
        lambda args: json.dumps(monitors), compositor=None
    )
    assert context == "compositor absent; outputs DP-3:dpms=True,disabled=False"

    unanswered = daemon._screencopy_stall_context(lambda args: None, compositor=None)
    assert unanswered.startswith("compositor absent; outputs query failed after ")
