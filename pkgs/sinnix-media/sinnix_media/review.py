"""Prepare local audio and video for a multimodal reviewer."""

from __future__ import annotations

import math
import os
import subprocess
import tempfile
import wave
from pathlib import Path

from .errors import MediaError


def review_clip(media: Path, output: Path, start: float, duration: float) -> None:
    """Decode an accurate interval, including non-keyframe starts.

    WAV is the low-cost speech check. MP4 keeps motion at source cadence
    and uses lossless ALAC so the review transcode adds no audio artifacts.
    """
    if (
        not math.isfinite(start)
        or start < 0
        or not math.isfinite(duration)
        or duration <= 0
    ):
        raise MediaError("Choose a nonnegative start and a positive finite duration.")
    if output.exists():
        raise MediaError(f"Review output already exists: {output}")
    suffix = output.suffix.lower()
    if suffix == ".wav":
        options = ["-map", "0:a:0", "-c:a", "pcm_s16le", "-ar", "24000", "-ac", "1"]
    elif suffix == ".mp4":
        options = [
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-vf",
            "scale=w='min(1280,iw)':h=-2",
            "-c:v",
            "libx264",
            "-threads",
            "4",
            "-preset",
            "veryfast",
            "-crf",
            "17",
            "-pix_fmt",
            "yuv420p",
            "-fps_mode",
            "passthrough",
            "-c:a",
            "alac",
        ]
    else:
        raise MediaError(
            "Use .wav for speech or .mp4 for joint picture and sound review."
        )
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / ("clip" + suffix)
        run = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-abort_on",
                "empty_output_stream",
                "-ss",
                str(start),
                "-threads",
                "4",
                "-i",
                str(media),
                "-t",
                str(duration),
                *options,
                "-map_metadata",
                "-1",
                "-map_chapters",
                "-1",
                str(staged),
            ],
            capture_output=True,
            text=True,
        )
        if run.returncode:
            raise MediaError(
                "Cannot extract this review window.", hint=run.stderr.strip()[-500:]
            )
        os.link(staged, output)


def review_passages(media: Path, passages: list[dict], output: Path) -> int:
    """Cut the listed passages from a finished file, named by their start time."""
    if os.path.lexists(output):
        raise MediaError(f"Review output already exists: {output}")
    if not passages:
        raise MediaError("There is nothing to review: the list of passages is empty.")
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        for row in passages:
            start, end = float(row["start"]), float(row["end"])
            review_clip(media, Path(tmp) / f"{start:09.2f}.wav", start, end - start)
        output.mkdir(mode=0o700)
        Path(tmp).replace(output)
    return len(passages)


def _write_review_opus(path: Path, pcm: bytes, rate: int) -> None:
    run = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-f",
            "s16le",
            "-ar",
            str(rate),
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-c:a",
            "libopus",
            "-b:a",
            "64k",
            "-vbr",
            "constrained",
            str(path),
        ],
        input=pcm,
        capture_output=True,
    )
    if run.returncode:
        raise MediaError(
            "Cannot encode Opus review audio.",
            hint=run.stderr.decode(errors="replace").strip()[-500:],
        )


def review_audio(
    media: Path,
    output: Path,
    *,
    track: int = 0,
    seconds: int = 15,
    codec: str = "wav",
) -> int:
    """Split one continuous decode into consecutive audio files and return its sample count.

    Window boundaries are audio sample offsets, independent of video timestamps.
    Only the final window can be short. The default lossless WAV windows fit a
    1 MiB transport after base64 encoding. Ogg Opus uses less space and records
    exact window lengths in its container. Preparing files implies no listening coverage.
    """
    if track < 0 or not 1 <= seconds <= 300:
        raise MediaError(
            "Select a nonnegative audio track and 1 to 300 seconds per file."
        )
    if codec not in {"wav", "opus"}:
        raise MediaError("Select wav or opus for the review audio codec.")
    if os.path.lexists(output):
        raise MediaError(f"Review output already exists: {output}")
    rate = 24_000
    samples = 0
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-i",
        str(media),
        "-map",
        f"0:a:{track}",
        "-ac",
        "1",
        "-ar",
        str(rate),
        "-c:a",
        "pcm_s16le",
        "-f",
        "s16le",
        "pipe:1",
    ]
    with (
        tempfile.TemporaryDirectory(dir=output.parent) as tmp,
        tempfile.TemporaryFile() as errors,
    ):
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errors) as process:
            assert process.stdout is not None
            try:
                while pcm := process.stdout.read(rate * seconds * 2):
                    if len(pcm) % 2:
                        raise MediaError(
                            "Incomplete PCM sample at the end of the recording."
                        )
                    stem = Path(tmp) / f"{samples // rate:09d}"
                    if codec == "opus":
                        _write_review_opus(stem.with_suffix(".ogg"), pcm, rate)
                    else:
                        with wave.open(str(stem.with_suffix(".wav")), "wb") as wav:
                            wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                            wav.writeframes(pcm)
                    samples += len(pcm) // 2
            except BaseException:
                process.kill()
                raise
        if process.returncode or not samples:
            errors.seek(0)
            raise MediaError(
                "Cannot decode the complete audio track.",
                hint=errors.read().decode(errors="replace").strip()[-500:]
                or "No audio samples.",
            )
        # Reserve the name exclusively, including against concurrent reviewers.
        output.mkdir(mode=0o700)
        Path(tmp).replace(output)
    return samples
