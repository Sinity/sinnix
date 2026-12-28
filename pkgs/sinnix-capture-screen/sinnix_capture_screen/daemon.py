"""Capture focused-window WebP frames on Hyprland events, cursor pauses and a
periodic floor. Per-window perceptual hashes suppress duplicates.

Use grim's stdout interface with global window geometry for region capture.
Noctalia's screenshot IPC writes files or clipboard data and cannot supply
per-trigger frame bytes. Both clients use wlr-screencopy and share compositor
failures; flat frames are rejected before publication (see hashing.py).
Hyprland/NVIDIA HDR failures can persist despite `render:keep_unmodified_copy`
and `render:use_shader_blur_blend` in the Hyprland module. The compositor log
may report an unsupported XR30 GBM buffer format.

The idle-pause trigger measures a stationary cursor, not keyboard inactivity.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

from sinnix_lib.atomic_json import write_json_atomic
from sinnix_lib.layout import capture_lane_path

from . import capture, hypr
from .hashing import (
    CaptureAttemptGate,
    DailyThrottleGuard,
    PauseDetector,
    ThrottleState,
    is_degenerate_frame,
    is_near_duplicate,
    phash64,
    should_capture_periodic,
)


def _load_throttle_state(path: Path, clock) -> ThrottleState | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    today = time.strftime("%Y-%m-%d", time.gmtime(clock()))
    if data.get("day") != today:
        return None  # stale from a previous day; start fresh
    return ThrottleState(
        day=str(data.get("day")),
        bytes_written=int(data.get("bytes_written", 0)),
        tripped=bool(data.get("tripped", False)),
    )


def _screencopy_stall_context(read_json, compositor: int | None) -> str:
    """Compositor wait state and output power just after a screencopy timeout.

    Host memory, swap and pressure are already recorded per second by Below;
    these are the parts that cannot be reconstructed afterwards."""
    compositor_wait = (
        capture.process_wait(compositor) if compositor is not None else "absent"
    )
    started = time.monotonic()
    monitors = hypr.get_monitors(read_json)
    elapsed = time.monotonic() - started
    if monitors is None:
        outputs = f"query failed after {elapsed:.1f}s"
    else:
        outputs = (
            " ".join(
                f"{m.get('name')}:dpms={m.get('dpmsStatus')},disabled={m.get('disabled')}"
                for m in monitors
            )
            or "none"
        )
    return f"compositor {compositor_wait}; outputs {outputs}"


def _save_throttle_state(path: Path, state: ThrottleState) -> None:
    write_json_atomic(
        path,
        {
            "day": state.day,
            "bytes_written": state.bytes_written,
            "tripped": state.tripped,
        },
        mode=0o600,
        fsync=True,
    )


def _window_key(window: dict | None) -> str:
    if window is None:
        return "unknown"
    return f"{window.get('class')}\x00{window.get('title')}"


def run(args: argparse.Namespace) -> int:
    def record_outcome(outcome: str) -> None:
        if args.outcome_path is None:
            return
        try:
            write_json_atomic(
                args.outcome_path, {"ts": time.time(), "outcome": outcome}, mode=0o600
            )
        except OSError as exc:
            print(
                f"sinnix-capture-screen: cannot report outcome: {exc}", file=sys.stderr
            )

    record_outcome("starting")
    if not args.runtime_dir or not args.instance_signature:
        record_outcome("compositor-environment-failed")
        print(
            "sinnix-capture-screen: --runtime-dir/--instance-signature are unset and "
            "XDG_RUNTIME_DIR/HYPRLAND_INSTANCE_SIGNATURE are not in the environment "
            "-- refusing to guess a socket path.",
            file=sys.stderr,
        )
        return 1
    read_json = hypr.make_hyprctl_json_reader(args.hyprctl_bin)
    sock_path = hypr.socket2_path(args.runtime_dir, args.instance_signature)
    try:
        sock = hypr.connect_socket2(sock_path)
        sock.setblocking(False)
    except OSError as exc:
        record_outcome("compositor-connection-failed")
        print(
            f"sinnix-capture-screen: cannot connect to Hyprland socket2 at {sock_path}: {exc}",
            file=sys.stderr,
        )
        return 1

    throttle_state_path = (
        capture_lane_path(args.capture_root, args.lane) / "throttle-state.json"
    )
    throttle_state_path.parent.mkdir(parents=True, exist_ok=True)
    throttle = DailyThrottleGuard(
        ceiling_bytes=args.daily_ceiling_bytes,
        state=_load_throttle_state(throttle_state_path, time.time),
    )

    if throttle.blocked():
        print(
            f"sinnix-capture-screen: DAILY VOLUME CEILING STILL TRIPPED "
            f"({throttle.state.bytes_written}/{throttle.ceiling_bytes} bytes); "
            "frame acquisition is paused until the UTC day rolls over",
            file=sys.stderr,
        )

    pause_detector = PauseDetector(idle_seconds=args.idle_pause_seconds)
    attempt_gate = CaptureAttemptGate()
    last_hash_by_window: dict[str, int] = {}
    last_capture_ts: float | None = None
    unavailable_monitor: str | None = None
    seq = 0

    def do_capture(trigger: str) -> None:
        nonlocal last_capture_ts
        attempt_now = time.monotonic()
        if not attempt_gate.allow(attempt_now):
            return
        now = time.time()
        last_capture_ts = now
        try:
            outcome = capture_frame(trigger, now)
        except OSError:
            record_outcome("capture-io-failed")
            raise
        if outcome.endswith("-failed"):
            attempt_gate.record_failure(attempt_now)
        elif outcome in ("unchanged", "published"):
            attempt_gate.record_success()
        record_outcome(outcome)

    def capture_frame(trigger: str, now: float) -> str:
        nonlocal seq, unavailable_monitor
        if throttle.blocked():
            return "throttled"
        window = hypr.get_active_window(read_json)
        monitors = hypr.get_monitors(read_json)
        if monitors is None:
            return "monitor-query-failed"
        if not monitors:
            return "display-unavailable"
        monitor_name = (
            hypr.monitor_name_for_id(monitors, window.get("monitor_id"))
            if window
            else None
        )
        if monitor_name is None:
            monitor_name = monitors[0].get("name")
        if monitor_name is None:
            return "monitor-query-failed"

        monitor = next(item for item in monitors if item.get("name") == monitor_name)
        if monitor.get("dpmsStatus") is False or monitor.get("disabled") is True:
            # An output without scanout cannot deliver a screencopy frame. This
            # is expected unavailability, not a failed capture or an empty frame.
            if unavailable_monitor != monitor_name:
                print(
                    f"sinnix-capture-screen: output unavailable, skipping screencopy (monitor={monitor_name})",
                    file=sys.stderr,
                )
            unavailable_monitor = monitor_name
            return "display-unavailable"
        unavailable_monitor = None

        geometry = window.get("geometry") if window else {}
        grim_geometry = None
        if window and all(
            geometry.get(k) is not None for k in ("x", "y", "width", "height")
        ):
            grim_geometry = f"{geometry['x']},{geometry['y']} {geometry['width']}x{geometry['height']}"

        png_bytes, grim_error = capture.run_grim(
            args.grim_bin, monitor_name, grim_geometry
        )
        if png_bytes is None:
            if grim_error and grim_error.startswith(capture.TIMEOUT_REASON):
                grim_error += f"; {
                    _screencopy_stall_context(
                        read_json,
                        hypr.compositor_pid(args.runtime_dir, args.instance_signature),
                    )
                }"
            print(
                f"sinnix-capture-screen: grim capture failed (trigger={trigger} "
                f"monitor={monitor_name} geometry={grim_geometry}): {grim_error}",
                file=sys.stderr,
            )
            return "screencopy-failed"

        im = capture.load_image(png_bytes)
        gray = capture.image_to_phash_array(im)
        if is_degenerate_frame(gray):
            print(
                f"sinnix-capture-screen: refusing degenerate (flat/black) frame -- "
                f"trigger={trigger} monitor={monitor_name} window={_window_key(window)}. "
                "Check the compositor screencopy path before retrying.",
                file=sys.stderr,
            )
            return "frame-validation-failed"

        window_key = _window_key(window)
        new_hash = phash64(gray)
        if is_near_duplicate(
            last_hash_by_window.get(window_key),
            new_hash,
            threshold=args.dedup_hamming_threshold,
        ):
            last_hash_by_window[window_key] = new_hash
            return "unchanged"
        webp_bytes = capture.encode_webp(
            im, max_width=args.max_width, quality=args.quality
        )
        allowed, newly_tripped = throttle.allow(len(webp_bytes))
        _save_throttle_state(throttle_state_path, throttle.state)
        if newly_tripped:
            print(
                f"sinnix-capture-screen: DAILY VOLUME CEILING TRIPPED "
                f"({throttle.state.bytes_written}/{throttle.ceiling_bytes} bytes) -- this is a "
                "runaway-bug backstop, not a policy cap; capture writes are suspended until "
                "the UTC day rolls over. If this trips under normal use, raise "
                "--daily-ceiling-bytes or investigate a stuck dedup/trigger loop.",
                file=sys.stderr,
            )
        if not allowed:
            return "throttled"

        sha256 = hashlib.sha256(webp_bytes).hexdigest()
        seq += 1
        filename = capture.frame_filename(
            now, window.get("class") if window else None, seq
        )
        payload = capture.build_frame_payload(
            ts=now,
            window_class=window.get("class") if window else None,
            window_title=window.get("title") if window else None,
            workspace=window.get("workspace") if window else None,
            geometry=geometry,
            monitor=monitor_name,
            sha256=sha256,
            trigger=trigger,
        )
        written_path = capture.write_frame(
            payload=payload,
            webp_bytes=webp_bytes,
            capture_root=args.capture_root,
            lane=args.lane,
            sinnix_capture_bin=args.sinnix_capture_bin,
            filename=filename,
        )
        if written_path is None:
            return "publication-failed"
        # A failed publication must remain eligible for an identical retry.
        last_hash_by_window[window_key] = new_hash
        return "published"

    event_pump = hypr.SocketEventPump(sock)
    try:
        while True:
            capture_for_event_burst, socket_error = event_pump.poll(timeout=1.0)
            if capture_for_event_burst:
                do_capture("hyprland-event")
            if socket_error is not None:
                record_outcome("event-stream-failed")
                print(f"sinnix-capture-screen: {socket_error}", file=sys.stderr)
                return 1

            now = time.time()
            pos = hypr.get_cursor_pos(read_json)
            if pos is not None and pause_detector.sample(now, *pos):
                do_capture("idle-pause")

            if should_capture_periodic(
                now, last_capture_ts, floor_seconds=args.periodic_floor_seconds
            ):
                do_capture("periodic-floor")
    finally:
        event_pump.close()
        sock.close()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="capture-screen")
    parser.add_argument("--capture-root", required=True, type=Path)
    parser.add_argument("--lane", default="screen-frames")
    parser.add_argument("--outcome-path", type=Path)
    # Defaults come from the environment a systemd --user service tied to
    # graphical-session.target already inherits (UWSM/Hyprland populate
    # these at session start into the user manager's own environment, the
    # same inheritance every other Hyprland-dependent user unit in this
    # repo relies on -- e.g. activitywatch-watcher-awatcher.service).
    # Explicit flags remain available for tests/manual invocation.
    parser.add_argument("--runtime-dir", default=os.environ.get("XDG_RUNTIME_DIR"))
    parser.add_argument(
        "--instance-signature", default=os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    )
    parser.add_argument("--grim-bin", default="grim")
    parser.add_argument("--hyprctl-bin", default="hyprctl")
    parser.add_argument("--sinnix-capture-bin", default="sinnix-capture")
    parser.add_argument("--periodic-floor-seconds", type=float, default=30.0)
    parser.add_argument("--idle-pause-seconds", type=float, default=3.0)
    parser.add_argument("--dedup-hamming-threshold", type=int, default=4)
    parser.add_argument("--max-width", type=int, default=1920)
    parser.add_argument("--quality", type=int, default=80)
    parser.add_argument(
        "--daily-ceiling-bytes",
        type=int,
        default=10_000_000_000,
        help="Runaway-bug backstop, not a policy cap (default: 10GB/day)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
