from __future__ import annotations

import io
from pathlib import Path

from PIL import Image
from sinnix_capture_screen import capture as capture_module
from sinnix_capture_screen.capture import (
    build_frame_payload,
    encode_webp,
    frame_filename,
    image_to_phash_array,
)


def test_build_frame_payload_preserves_capture_attribution() -> None:
    payload = build_frame_payload(
        ts=1723459200.123,
        window_class="kitty",
        window_title="sinex",
        workspace="1",
        geometry={"x": 0, "y": 0, "width": 1920, "height": 1080},
        monitor="DP-3",
        sha256="deadbeef",
        trigger="hyprland-event",
    )
    # {ts, window_class, window_title, workspace, geometry, monitor, sha256}
    # -- every required field present with the right value.
    assert payload["ts"] == 1723459200.123
    assert payload["window_class"] == "kitty"
    assert payload["window_title"] == "sinex"
    assert payload["workspace"] == "1"
    assert payload["geometry"] == {"x": 0, "y": 0, "width": 1920, "height": 1080}
    assert payload["monitor"] == "DP-3"
    assert payload["sha256"] == "deadbeef"
    assert payload["trigger"] == "hyprland-event"


def test_frame_filename_is_sortable_and_slugified() -> None:
    name = frame_filename(1723459200.5, "org.qutebrowser.qutebrowser", 7)
    assert name.startswith("1723459200.500-7-")
    assert name.endswith(".webp")
    assert " " not in name
    assert "/" not in name


def test_frame_filename_falls_back_to_unknown_for_missing_class() -> None:
    name = frame_filename(1.0, None, 1)
    assert "unknown" in name


def test_encode_webp_resizes_when_wider_than_max_width() -> None:
    im = Image.new("RGB", (3840, 2160), color=(10, 20, 30))
    webp_bytes = encode_webp(im, max_width=1920, quality=80)
    decoded = Image.open(io.BytesIO(webp_bytes))
    assert decoded.width == 1920
    assert decoded.height == 1080  # aspect ratio preserved


def test_encode_webp_leaves_narrower_images_untouched() -> None:
    im = Image.new("RGB", (800, 600), color=(1, 2, 3))
    webp_bytes = encode_webp(im, max_width=1920, quality=80)
    decoded = Image.open(io.BytesIO(webp_bytes))
    assert (decoded.width, decoded.height) == (800, 600)


def test_encode_webp_produces_actual_webp_bytes() -> None:
    im = Image.new("RGB", (16, 16), color=(255, 0, 0))
    webp_bytes = encode_webp(im)
    assert webp_bytes[:4] == b"RIFF"
    assert webp_bytes[8:12] == b"WEBP"


def test_image_to_phash_array_is_square_and_matches_requested_size() -> None:
    im = Image.new("RGB", (1920, 1080), color=(50, 100, 150))
    arr = image_to_phash_array(im, size=32)
    assert arr.shape == (32, 32)


class _FakeGrim:
    """Popen stand-in: no test may reach the live compositor's screencopy."""

    def __init__(self, cmd, *, returncode=0, stdout=b"png", stderr=b""):
        self.cmd = cmd
        self.returncode = returncode
        self._out = (stdout, stderr)

    def communicate(self, timeout=None):
        assert timeout == 5.0
        return self._out


def test_run_grim_never_combines_output_and_geometry(monkeypatch) -> None:
    """grim's output selector and global region crop are mutually exclusive."""
    seen: list[list[str]] = []

    def fake_popen(cmd, **_kwargs):
        seen.append(cmd)
        return _FakeGrim(cmd)

    monkeypatch.setattr(capture_module.subprocess, "Popen", fake_popen)

    png, err = capture_module.run_grim("grim", "DP-3", "23,23 800x600")
    assert (png, err) == (b"png", None)
    assert seen[-1] == ["grim", "-l", "0", "-g", "23,23 800x600", "-"]

    png, err = capture_module.run_grim("grim", "DP-3", None)
    assert (png, err) == (b"png", None)
    assert seen[-1] == ["grim", "-l", "0", "-o", "DP-3", "-"]


def test_run_grim_returns_stderr_as_failure_reason(monkeypatch) -> None:
    monkeypatch.setattr(
        capture_module.subprocess,
        "Popen",
        lambda cmd, **_kwargs: _FakeGrim(
            cmd,
            returncode=1,
            stdout=b"",
            stderr=b"-o and -g are mutually exclusive\n",
        ),
    )
    png, err = capture_module.run_grim("grim", "DP-3", None)
    assert png is None
    assert err == "exit 1: -o and -g are mutually exclusive"


def test_write_frame_publishes_a_complete_private_frame(
    tmp_path: Path, monkeypatch
) -> None:
    class Result:
        returncode = 0
        stderr = ""

    monkeypatch.setattr(
        capture_module.subprocess, "run", lambda *_args, **_kwargs: Result()
    )
    frame = capture_module.write_frame(
        payload={"ts": 1},
        webp_bytes=b"RIFFframe",
        capture_root=tmp_path,
        lane="screen",
        sinnix_capture_bin="sinnix-capture",
        filename="frame.webp",
    )

    assert frame == tmp_path / "screen" / "frames" / "frame.webp"
    assert frame.read_bytes() == b"RIFFframe"
    assert frame.stat().st_mode & 0o777 == 0o600
    assert not list(frame.parent.glob(".*.atomic-tmp-*"))


def test_write_frame_returns_none_when_envelope_write_fails(
    tmp_path: Path, monkeypatch
) -> None:
    class Result:
        returncode = 1
        stderr = "capture writer failed"

    monkeypatch.setattr(
        capture_module.subprocess, "run", lambda *_args, **_kwargs: Result()
    )
    assert (
        capture_module.write_frame(
            payload={"ts": 1},
            webp_bytes=b"RIFFframe",
            capture_root=tmp_path,
            lane="screen",
            sinnix_capture_bin="sinnix-capture",
            filename="frame.webp",
        )
        is None
    )
