"""Bring a source into a private production revision with its provenance."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .errors import MediaError
from .library import clone
from .media import describe, new_directory, write_json
from .source_captions import select_source_caption


def _downloader(*args: str) -> str:
    run = subprocess.run(
        ["yt-dlp", "--no-playlist", "--no-progress", *args],
        capture_output=True,
        text=True,
    )
    if run.returncode:
        raise MediaError("The download failed.", hint=run.stderr.strip()[-600:])
    return run.stdout


def ingest(
    source: str,
    output: Path,
    *,
    language: str = "en",
    max_height: int = 1080,
    captions: bool = True,
) -> dict[str, Any]:
    """Keep the source, its streams and where its captions really come from."""
    if urlsplit(source).scheme in {"http", "https"}:
        return _remote(source, output, language, max_height, captions)
    path = Path(source)
    if not path.is_file():
        raise MediaError(f"No such file: {source}")
    with new_directory(output) as folder:
        kept = folder / f"source{path.suffix.lower()}"
        clone(path, kept)
        record = {
            "acquired": {"kind": "file", "name": path.name},
            "language": language,
            "media": describe(kept),
            "captions": None,
        }
        write_json(folder / "source.json", record)
        return record


def _remote(
    url: str, output: Path, language: str, max_height: int, captions: bool
) -> dict[str, Any]:
    info = json.loads(_downloader("--dump-json", "--skip-download", url))
    with new_directory(output) as folder:
        _downloader(
            "-f",
            f"bv*[height<={max_height}]+ba/b",
            "--merge-output-format",
            "mkv",
            "-o",
            str(folder / "source.%(ext)s"),
            url,
        )
        found = [
            p for p in folder.glob("source.*") if p.suffix in {".mkv", ".mp4", ".webm"}
        ]
        if len(found) != 1:
            raise MediaError("The downloader produced no single finished file.")
        provenance: dict[str, Any] | None = None
        if captions:
            try:
                track = select_source_caption(info, language)
            except ValueError as exc:
                provenance = {"status": "unavailable", "reason": str(exc)}
            else:
                _downloader(
                    "--skip-download",
                    "--sub-langs",
                    track.label,
                    "--sub-format",
                    "json3",
                    "--write-subs" if track.kind == "manual" else "--write-auto-subs",
                    "-o",
                    str(folder / "captions.%(ext)s"),
                    url,
                )
                files = sorted(folder.glob("captions.*.json3"))
                provenance = {
                    "status": "downloaded" if files else "unavailable",
                    **track.provenance(),
                    "file": files[0].name if files else None,
                }
        record = {
            "acquired": {
                "kind": "url",
                "url": info.get("webpage_url", url),
                "id": info.get("id"),
                "title": info.get("title"),
                "channel": info.get("channel"),
                "license": info.get("license"),
            },
            "language": language,
            "media": describe(found[0]),
            "captions": provenance,
        }
        write_json(folder / "source.json", record)
        return record
