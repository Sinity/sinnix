"""Capture PNG bytes with grim, encode WebP, and publish frames with metadata.

The daemon owns trigger policy; this module owns frame I/O and payload shape.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from sinnix_lib.atomic import atomic_publish
from sinnix_lib.layout import capture_lane_path

PHASH_IMAGE_SIZE = 32  # hash_size(8) * high_freq_factor(4), see hashing.phash64


def run_grim(
    grim_bin: str, monitor: str, geometry: str | None, *, timeout: float = 5.0
) -> tuple[bytes | None, str | None]:
    """Capture one PNG frame to stdout via grim (wlr-screencopy protocol).

    `geometry`, when given, is a grim `-g "X,Y WxH"`-style string cropping
    to a single window's bounding box -- the per-window framing mechanism, in
    the absence of a hyprland-toplevel-export protocol on this Hyprland
    version. grim rejects `-o` together with `-g` ("-o and -g are mutually
    exclusive"), and `-g` is already in the global compositor coordinate space
    Hyprland's `at`/`size` report, so a geometry crop replaces the output
    selector rather than narrowing it.

    Returns `(png_bytes, None)` on success and `(None, reason)` on failure,
    where `reason` carries grim's own stderr. Callers MUST log the reason;
    swallowing it degrades this lane silently."""
    # PNG is only an in-memory bridge to WebP. Avoid spending the capture
    # deadline compressing pixels that are immediately decoded again.
    cmd = [grim_bin, "-l", "0"]
    if geometry:
        cmd += ["-g", geometry, "-"]
    else:
        cmd += ["-o", monitor, "-"]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    try:
        stdout, stderr_bytes = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Read where grim is blocked before killing it: afterwards the
        # evidence that separates a stalled compositor from a stalled
        # client is gone.
        waiting = process_wait(proc.pid)
        proc.kill()
        proc.communicate()
        return None, f"{TIMEOUT_REASON} after {timeout}s (grim {waiting})"
    if proc.returncode:
        stderr = stderr_bytes.decode("utf-8", "replace").strip()
        return None, f"exit {proc.returncode}: {stderr or '(no stderr)'}"
    if not stdout:
        return None, "grim produced no output"
    return stdout, None


TIMEOUT_REASON = "timed out"


def process_wait(pid: int, proc_root: Path = Path("/proc")) -> str:
    """Scheduler state and kernel wait channel of `pid`, e.g. `state=S
    wchan=do_epoll_wait`. Both are readable by the process owner, unlike
    the kernel stack."""

    def read(name: str) -> str | None:
        try:
            return (proc_root / str(pid) / name).read_text().strip()
        except OSError:
            return None

    stat = read("stat")
    state = stat.rpartition(")")[2].split()[0] if stat and ")" in stat else "?"
    return f"state={state} wchan={read('wchan') or '?'}"


def load_image(png_bytes: bytes) -> Image.Image:
    return Image.open(io.BytesIO(png_bytes)).convert("RGB")


def image_to_phash_array(im: Image.Image, size: int = PHASH_IMAGE_SIZE) -> np.ndarray:
    gray = im.convert("L").resize((size, size), Image.LANCZOS)
    return np.asarray(gray, dtype=np.float64)


def encode_webp(im: Image.Image, *, max_width: int = 1920, quality: int = 80) -> bytes:
    if im.width > max_width:
        new_height = max(1, round(im.height * (max_width / im.width)))
        im = im.resize((max_width, new_height), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, format="WEBP", quality=quality)
    return buf.getvalue()


def frame_filename(ts: float, window_class: str | None, seq: int) -> str:
    """Deterministic, sortable frame filename: `<ts>-<seq>-<class-slug>.webp`."""
    slug = "".join(
        c if (c.isalnum() or c in "-_") else "-" for c in (window_class or "unknown")
    ).strip("-")
    slug = slug[:40] or "unknown"
    return f"{ts:.3f}-{seq}-{slug}.webp"


def build_frame_payload(
    *,
    ts: float,
    window_class: str | None,
    window_title: str | None,
    workspace: str | None,
    geometry: dict[str, Any],
    monitor: str | None,
    sha256: str,
    trigger: str,
) -> dict[str, Any]:
    """Describe the captured window, encoded bytes and acquisition trigger."""
    return {
        "ts": ts,
        "window_class": window_class,
        "window_title": window_title,
        "workspace": workspace,
        "geometry": geometry,
        "monitor": monitor,
        "sha256": sha256,
        "trigger": trigger,
    }


def write_frame(
    *,
    payload: dict[str, Any],
    webp_bytes: bytes,
    capture_root: Path,
    lane: str,
    sinnix_capture_bin: str,
    filename: str,
) -> Path | None:
    """Persist the WebP frame under `{capture_root}/{lane}/frames/` and
    record its metadata envelope via `sinnix-capture write --raw-ref
    <frame_path>` (the shared JSONL envelope writer every capture lane
    uses). Returns the frame path on success, None if the writer failed
    (logged to stderr, never silently dropped)."""
    frames_dir = capture_lane_path(capture_root, lane) / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    frame_path = frames_dir / filename
    atomic_publish(frame_path, webp_bytes, fsync=True, mode=0o600)
    proc = subprocess.run(
        [
            sinnix_capture_bin,
            "write",
            "--capture-root",
            str(capture_root),
            "--lane",
            lane,
            "--raw-ref",
            str(frame_path),
        ],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        print(
            f"sinnix-capture-screen: write failed (exit {proc.returncode}): {proc.stderr.strip()}",
            file=sys.stderr,
        )
        return None
    return frame_path
