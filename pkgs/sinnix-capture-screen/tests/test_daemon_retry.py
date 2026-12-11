from __future__ import annotations

import io
import json
import time
from types import SimpleNamespace

import pytest
from PIL import Image
from sinnix_capture_screen import daemon


@pytest.mark.parametrize(
    "unavailable",
    [{}, {"dpmsStatus": False}, {"disabled": True}, {"budget_blocked": True}],
)
def test_failed_frame_publication_does_not_suppress_identical_retry(
    tmp_path, monkeypatch, unavailable, capsys
):
    image = Image.new("RGB", (32, 32))
    for x in range(32):
        for y in range(32):
            image.putpixel((x, y), (255, 255, 255) if (x + y) % 2 else (0, 0, 0))
    png = io.BytesIO()
    image.save(png, format="PNG")
    iteration = 0
    now = time.time()
    outcome_path = tmp_path / "outcome.json"
    outcomes = []

    class Socket:
        closed = False

        def setblocking(self, value):
            pass

        def recv(self, size):
            return b""

        def close(self):
            self.closed = True

    sock = Socket()

    class EventPump:
        def __init__(self, _sock):
            pass

        def poll(self, timeout):
            nonlocal iteration
            outcomes.append(json.loads(outcome_path.read_text())["outcome"])
            iteration += 1
            closed = iteration == (5 if unavailable else 4)
            return False, "Hyprland socket2 closed" if closed else None

        def close(self):
            pass

    monkeypatch.setattr(daemon.hypr, "SocketEventPump", EventPump)
    monkeypatch.setattr(
        daemon,
        "time",
        SimpleNamespace(
            time=lambda: now + iteration * 40,
            monotonic=lambda: iteration * 40,
            strftime=time.strftime,
            gmtime=time.gmtime,
        ),
    )
    monkeypatch.setattr(daemon.hypr, "connect_socket2", lambda *args: sock)
    monkeypatch.setattr(daemon.hypr, "make_hyprctl_json_reader", lambda *args: None)
    monkeypatch.setattr(daemon.hypr, "get_cursor_pos", lambda *args: None)
    monkeypatch.setattr(
        daemon.hypr,
        "get_monitors",
        lambda *args: [
            {
                "id": 0,
                "name": "fixture",
                **(
                    unavailable
                    if iteration == 1
                    else {"dpmsStatus": True, "disabled": False}
                ),
            }
        ],
    )
    monkeypatch.setattr(
        daemon.hypr,
        "get_active_window",
        lambda *args: {
            "monitor_id": 0,
            "class": "fixture",
            "title": "fixture",
            "workspace": "1",
            "geometry": {"x": 0, "y": 0, "width": 32, "height": 32},
        },
    )
    grabs = []

    def grab(*args):
        assert not (unavailable and iteration == 1), (
            "screencopy attempted on unavailable output"
        )
        grabs.append(args)
        return png.getvalue(), None

    writes = []

    def write(**kwargs):
        writes.append(kwargs)
        return None if len(writes) == 1 else tmp_path / "retained.webp"

    monkeypatch.setattr(daemon.capture, "run_grim", grab)
    monkeypatch.setattr(daemon.capture, "write_frame", write)
    if unavailable.get("budget_blocked"):
        from sinnix_lib.layout import capture_lane_path

        lane = capture_lane_path(tmp_path, "fixture")
        lane.mkdir(parents=True, exist_ok=True)
        (lane / "throttle-state.json").write_text(
            json.dumps(
                {
                    "day": time.strftime("%Y-%m-%d", time.gmtime(now)),
                    "bytes_written": 10_000_000_000,
                    "tripped": True,
                }
            )
        )
    args = daemon.build_arg_parser().parse_args(
        [
            "--capture-root",
            str(tmp_path),
            "--lane",
            "fixture",
            "--runtime-dir",
            str(tmp_path),
            "--instance-signature",
            "fixture",
            "--outcome-path",
            str(outcome_path),
            "--periodic-floor-seconds",
            "1",
        ]
    )
    assert daemon.run(args) == 1  # Controlled socket close ends the loop.
    assert sock.closed
    assert json.loads(outcome_path.read_text())["outcome"] == "event-stream-failed"
    assert outcomes[0] == "starting"
    if unavailable.get("budget_blocked"):
        assert outcomes[1:] == ["throttled"] * 4
        assert not grabs
        assert not writes
        assert "DAILY VOLUME CEILING STILL TRIPPED" in capsys.readouterr().err
        return
    if unavailable:
        assert outcomes[1] == "display-unavailable"
    assert outcomes[-3:] == ["publication-failed", "published", "unchanged"]
    assert len(grabs) == 3
    assert len(writes) == 2  # Failed first write retried; successful frame deduped.
    assert writes[0]["webp_bytes"] == writes[1]["webp_bytes"]
    assert writes[0]["filename"] != writes[1]["filename"]


def test_pending_trigger_is_consumed_before_socket_close(tmp_path, monkeypatch):
    class Socket:
        def setblocking(self, value):
            pass

        def close(self):
            pass

    class Pump:
        def __init__(self, sock):
            pass

        def poll(self, timeout):
            return True, "Hyprland socket2 closed"

        def close(self):
            pass

    observations = []
    monkeypatch.setattr(daemon.hypr, "connect_socket2", lambda *_: Socket())
    monkeypatch.setattr(daemon.hypr, "SocketEventPump", Pump)
    monkeypatch.setattr(daemon.hypr, "make_hyprctl_json_reader", lambda *_: None)
    monkeypatch.setattr(
        daemon.hypr, "get_active_window", lambda *_: observations.append(True)
    )
    monkeypatch.setattr(daemon.hypr, "get_monitors", lambda *_: [])
    args = daemon.build_arg_parser().parse_args(
        [
            "--capture-root",
            str(tmp_path),
            "--runtime-dir",
            str(tmp_path),
            "--instance-signature",
            "fixture",
        ]
    )
    assert daemon.run(args) == 1
    assert observations == [True]
