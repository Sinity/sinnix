"""Which videos the operator already has as files. Nothing is fetched."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

MEDIA = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".m4a", ".opus", ".mp3", ".flac"}
#: Folders of works made from a video rather than the video itself.
DERIVED = re.compile(r"^(dub|napisy|subtitles|thumb)", re.I)
IN_NAME = re.compile(r"\[([\w-]{11})\]")


def candidates(roots: list[Path], wanted: set[str]):
    """`(video, file)` for files whose place or name states the video's ID."""
    for root in roots:
        for folder, inner, files in os.walk(root):
            inner[:] = sorted(d for d in inner if not DERIVED.match(d))
            here = Path(folder)
            stated = {}
            for name in files:
                if name.endswith(".info.json"):
                    try:
                        video = json.loads((here / name).read_text()).get("id")
                    except (OSError, ValueError, AttributeError):
                        continue
                    stated[name.removesuffix(".info.json")] = video
            above = [p for p in here.relative_to(root).parts if p in wanted]
            for name in sorted(files):
                path = here / name
                if path.suffix.lower() not in MEDIA:
                    continue
                named = IN_NAME.findall(name)
                video = stated.get(path.stem) or (named or above or [None])[-1]
                if video in wanted:
                    yield video, path


def seconds(path: Path) -> float | None:
    """The length of a file, read from its header."""
    done = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration"]
        + ["-of", "default=nw=1:nk=1", f"file:{path}"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    try:
        return float(done.stdout.strip())
    except ValueError:
        return None


def find(roots: list[Path], videos: dict[str, dict], length=seconds) -> dict[str, str]:
    """One file per video, if its length is the video's. A cut or another
    version under the same name is not the video."""
    found: dict[str, str] = {}
    for video, path in candidates(roots, set(videos)):
        whole = videos[video].get("seconds")
        if video in found or not whole:
            continue
        actual = length(path)
        if actual is not None and abs(actual - whole) <= max(2, 0.01 * whole):
            found[video] = str(path)
    return found
