"""Probing, hashing and publishing files."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import numpy as np

from .errors import MediaError


def run_ffmpeg(
    *args: str | Path, stdin: bytes | None = None
) -> subprocess.CompletedProcess:
    run = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", *map(str, args)],
        input=stdin,
        capture_output=True,
    )
    if run.returncode:
        raise MediaError(
            "FFmpeg failed.", hint=run.stderr.decode(errors="replace").strip()[-800:]
        )
    return run


def probe(path: Path) -> dict[str, Any]:
    run = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if run.returncode:
        raise MediaError(f"Cannot read {path}.", hint=run.stderr.strip()[-500:])
    return json.loads(run.stdout)


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def describe(path: Path, *, digest: bool = True) -> dict[str, Any]:
    """The facts later steps rely on, read from the streams themselves."""
    data = probe(path)
    streams = []
    for stream in data["streams"]:
        tags = {k.lower(): v for k, v in stream.get("tags", {}).items()}
        row = {
            "index": stream["index"],
            "type": stream["codec_type"],
            "codec": stream.get("codec_name"),
            "language": tags.get("language"),
            "title": tags.get("title") or tags.get("handler_name"),
            "default": bool(stream.get("disposition", {}).get("default")),
            "start": float(stream.get("start_time") or 0),
        }
        if stream.get("duration"):
            row["duration"] = float(stream["duration"])
        if stream["codec_type"] == "video":
            row.update(
                width=stream["width"],
                height=stream["height"],
                pixel_aspect=stream.get("sample_aspect_ratio", "1:1"),
                frame_rate=stream.get("avg_frame_rate"),
                pixel_format=stream.get("pix_fmt"),
            )
        elif stream["codec_type"] == "audio":
            row.update(
                channels=stream.get("channels"), sample_rate=int(stream["sample_rate"])
            )
        streams.append(row)
    result = {
        "file": path.name,
        "bytes": path.stat().st_size,
        "duration": float(data["format"].get("duration") or 0),
        "container": data["format"].get("format_name"),
        "streams": streams,
    }
    if digest:
        result["sha256"] = sha256(path)
    return result


def decode_mono(path: Path, sample_rate: int) -> np.ndarray:
    run = run_ffmpeg(
        "-v",
        "error",
        "-xerror",
        "-i",
        path,
        "-map",
        "0:a:0",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "f32le",
        "pipe:1",
    )
    return np.frombuffer(run.stdout, dtype="<f4")


def write_json(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


@contextmanager
def new_directory(output: Path) -> Iterator[Path]:
    """Build a result aside and give it its name only when it is complete."""
    if os.path.lexists(output):
        raise MediaError(f"{output} already exists. Name a new revision.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".making-") as tmp:
        staged = Path(tmp) / "result"
        staged.mkdir(mode=0o700)
        yield staged
        # mkdir is the exclusive claim on the name; replace() then fills it.
        output.mkdir(mode=0o700)
        staged.replace(output)


def write_record(
    folder: Path,
    command: str,
    inputs: dict[str, Path],
    settings: dict[str, Any],
    **facts: Any,
) -> dict[str, Any]:
    """Say what a result was made from, so a later change shows what is stale."""
    record = {
        "command": command,
        "inputs": {
            name: {"path": str(path.resolve()), "sha256": sha256(path)}
            for name, path in inputs.items()
        },
        "settings": settings,
        "outputs": {p.name: sha256(p) for p in sorted(folder.iterdir()) if p.is_file()},
        **facts,
    }
    write_json(folder / "record.json", record)
    return record


def stale(folder: Path) -> list[str]:
    """Everything that no longer matches what the record says."""
    try:
        record = json.loads((folder / "record.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise MediaError(f"{folder} has no record.json.") from None
    problems = []
    for name, item in record["inputs"].items():
        path = Path(item["path"])
        if not path.is_file():
            problems.append(f"input {name} is missing: {path}")
        elif sha256(path) != item["sha256"]:
            problems.append(f"input {name} changed: {path}")
    for name, digest in record["outputs"].items():
        path = folder / name
        if not path.is_file():
            problems.append(f"output is missing: {name}")
        elif sha256(path) != digest:
            problems.append(f"output changed: {name}")
    return problems
