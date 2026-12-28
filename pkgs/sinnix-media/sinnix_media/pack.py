"""Put picture and sound into one file, and check what a file really holds."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .errors import MediaError
from .media import describe, new_directory, run_ffmpeg, write_record


def _one(streams: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    found = [s for s in streams if s["type"] == kind]
    if not found:
        raise MediaError(f"There is no {kind} stream.")
    return found[0]


def packets(path: Path, stream: str) -> str:
    """Hash a stream's packets, independent of the container around them."""
    out = run_ffmpeg(
        "-v",
        "error",
        "-i",
        path,
        "-map",
        f"0:{stream}",
        "-c",
        "copy",
        "-f",
        "hash",
        "-hash",
        "sha256",
        "-",
    ).stdout
    return out.decode().strip().rpartition("=")[2]


def pack(
    video: Path,
    audio: Path,
    output: Path,
    *,
    language: str,
    label: str,
    original: Path | None = None,
    original_language: str | None = None,
    title: str | None = None,
    television: bool = False,
    threads: int = 8,
) -> dict[str, Any]:
    """Mux the new performance first and as default, then the original sound.

    The picture is copied unless `television` asks for 1080p H.264, which every
    set-top player can decode.
    """
    if (original is None) != (original_language is None):
        raise MediaError("Name the original recording together with its language.")
    source = describe(video, digest=False)
    picture = _one(source["streams"], "video")
    if not television and picture["codec"] != "h264":
        raise MediaError(
            f"The picture is {picture['codec']}. Use --tv to make an H.264 copy."
        )
    inputs = {"video": video, "audio": audio}
    sources = ["-i", video, "-i", audio]
    mapping = ["-map", "0:v:0", "-map", "1:a:0"]
    tags = [
        "-metadata:s:a:0",
        f"language={language}",
        "-metadata:s:a:0",
        f"handler_name={label}",
        "-disposition:a:0",
        "default",
    ]
    codecs = ["-c:a:0", *_audio_codec(audio, 0)]
    if original:
        inputs["original"] = original
        sources += ["-i", original]
        mapping += ["-map", "2:a:0"]
        tags += [
            "-metadata:s:a:1",
            f"language={original_language}",
            "-disposition:a:1",
            "0",
        ]
        codecs += ["-c:a:1", *_audio_codec(original, 1)]
    if television:
        codecs += [
            "-vf",
            "scale=w='min(1920,iw)':h='min(1080,ih)':force_original_aspect_ratio=decrease:"
            "force_divisible_by=2:flags=lanczos,format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-maxrate",
            "16M",
            "-bufsize",
            "32M",
        ]
    else:
        codecs += ["-c:v", "copy"]
    if title:
        tags += ["-metadata", f"title={title}"]
    with new_directory(output) as folder:
        film = folder / "film.mp4"
        run_ffmpeg(
            "-v",
            "error",
            "-xerror",
            *sources,
            *mapping,
            "-map_metadata",
            "-1",
            *tags,
            *codecs,
            "-threads",
            str(threads),
            "-movflags",
            "+faststart",
            film,
        )
        languages = [language] + ([original_language] if original_language else [])
        facts = verify(film, languages=languages, duration=source["duration"])
        if not television and packets(film, "v:0") != packets(video, "v:0"):
            raise MediaError("The copied picture differs from the source.")
        return write_record(
            folder,
            "pack",
            inputs,
            {"television": television, "label": label},
            media=facts,
        )


def _audio_codec(path: Path, index: int) -> list[str]:
    codec = _one(describe(path, digest=False)["streams"], "audio")["codec"]
    return ["copy"] if codec == "aac" else ["aac", f"-b:a:{index}", "256k"]


def verify(
    path: Path,
    *,
    languages: list[str] | None = None,
    duration: float | None = None,
    digest: str | None = None,
    decode: bool = False,
) -> dict[str, Any]:
    """Compare a file with what was promised. The first language is the default."""
    facts = describe(path)
    audio = [s for s in facts["streams"] if s["type"] == "audio"]
    picture = _one(facts["streams"], "video")
    problems = []
    if digest and facts["sha256"] != digest:
        problems.append("the file's digest differs from the reviewed one")
    if languages is not None:
        actual = [s["language"] for s in audio]
        if actual != languages:
            problems.append(f"audio languages are {actual}, expected {languages}")
        if [s["default"] for s in audio] != [i == 0 for i in range(len(audio))]:
            problems.append("the first audio track is not the only default")
    if duration is not None and abs(facts["duration"] - duration) > 0.5:
        problems.append(
            f"it lasts {facts['duration']:.2f} s, expected {duration:.2f} s"
        )
    for track in audio:
        ends = track.get("duration", facts["duration"]) + track["start"]
        if (
            abs(ends - facts["duration"]) > 0.5
            or abs(track["start"] - picture["start"]) > 0.1
        ):
            problems.append(f"audio track {track['index']} does not cover the picture")
    if decode and not problems:
        run_ffmpeg(
            "-v",
            "error",
            "-xerror",
            "-i",
            path,
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            "-f",
            "null",
            "-",
        )
        facts["decoded"] = True
    if problems:
        raise MediaError(f"{path}: " + "; ".join(problems) + ".")
    return facts
