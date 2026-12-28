"""Fit approved takes to the picture and mix them with the original sound."""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

import soundfile as sf

from .errors import MediaError
from .media import describe, new_directory, run_ffmpeg, write_json, write_record
from .narration import plan_recordings, render_narration

RATE = 48000
# Speech keys a gentle compressor on the bed. The gate quiets separation
# residue between sounds, and the limiter leaves headroom for lossy encoding.
VOICE = f"aresample={RATE},highpass=f=65,volume=1.09"
BED = (
    f"aresample={RATE},aformat=channel_layouts=stereo,volume=0.89,"
    "agate=threshold=0.006:ratio=1.65:range=0.20:attack=6:release=280"
)
DUCK = "sidechaincompress=threshold=0.03:ratio=2:attack=35:release=430:link=average:detection=rms"
MASTER = (
    "amix=inputs=2:normalize=0:duration=longest,"
    "alimiter=limit=0.82:attack=4:release=90:level=0:latency=1"
)
CODECS = {
    "aac": ("mix.m4a", ["-c:a", "aac", "-b:a", "256k"]),
    "opus": ("mix.opus", ["-c:a", "libopus", "-b:a", "192k"]),
    "flac": ("mix.flac", ["-c:a", "flac"]),
}
CROSSFADE = 0.045


def fit(
    takes: Path,
    output: Path,
    duration: float,
    *,
    max_speed: float = 1.0,
    max_shift: float = 0.30,
    min_pause: float = 0.11,
) -> dict[str, Any]:
    """Place each take on the source clock, or name the ones that do not fit."""
    try:
        plan = plan_recordings(
            takes,
            duration,
            max_speed=max_speed,
            max_shift_s=max_shift,
            min_pause_s=min_pause,
        )
        if plan.problems:
            raise MediaError(
                "These takes do not fit. Shorten their text or record them again:\n"
                + "\n".join(
                    f"  {', '.join(map(str, p.ids))}: needs {p.required_speed:.2f}x"
                    for p in plan.problems
                )
            )
        speech = render_narration(plan)
    except ValueError as exc:
        raise MediaError(str(exc)) from exc
    rows = json.loads(takes.read_text(encoding="utf-8"))
    with new_directory(output) as folder:
        sf.write(folder / "speech.wav", speech, plan.sample_rate, subtype="FLOAT")
        write_json(folder / "timing.json", [asdict(row) for row in plan.placements])
        inputs = {
            "takes": takes,
            **{f"take {r['id']}": takes.parent / r["wav"] for r in rows},
        }
        return write_record(
            folder,
            "fit",
            inputs,
            {
                "duration": duration,
                "max_speed": max_speed,
                "max_shift": max_shift,
                "min_pause": min_pause,
            },
            takes=len(rows),
            fastest=max(p.speed for p in plan.placements),
            trimmed=list(plan.trimmed),
        )


def changes(
    before: Path, after: Path, *, lead: float = 0.4, tail: float = 0.5
) -> list[dict[str, Any]]:
    """The passages to hear again after retakes: every line whose sound or place differs."""

    def lines(folder: Path) -> dict[Any, tuple[str, dict[str, Any]]]:
        record = json.loads((folder / "record.json").read_text(encoding="utf-8"))
        if record["command"] != "fit":
            raise MediaError(f"{folder} is not a result of fit.")
        rows = json.loads((folder / "timing.json").read_text(encoding="utf-8"))
        return {
            r["id"]: (record["inputs"][f"take {r['id']}"]["sha256"], r) for r in rows
        }

    old, new = lines(before), lines(after)
    spans = []
    for name in old.keys() | new.keys():
        if old.get(name) == new.get(name):
            continue
        rows = [side[name][1] for side in (old, new) if name in side]
        spans.append(
            (
                max(0.0, min(r["start"] for r in rows) - lead),
                max(r["end"] for r in rows) + tail,
                name,
            )
        )
    merged: list[dict[str, Any]] = []
    for start, end, name in sorted(spans, key=lambda s: s[:2]):
        if merged and start < merged[-1]["end"] + 0.3:
            merged[-1]["end"] = max(merged[-1]["end"], round(end, 3))
            merged[-1]["ids"].append(name)
        else:
            merged.append(
                {"start": round(start, 3), "end": round(end, 3), "ids": [name]}
            )
    return merged


def _kept(keep: list[tuple[float, float]]) -> str:
    """1 inside a kept passage, 0 outside, with a short linear ramp."""
    ramps = [f"clip(min(t-{a}\\,{b}-t)/{CROSSFADE}\\,0\\,1)" for a, b in keep]
    level = ramps[0]
    for ramp in ramps[1:]:
        level = f"max({level}\\,{ramp})"
    return level


def mix(
    speech: Path,
    output: Path,
    *,
    bed: Path | None = None,
    original: Path | None = None,
    keep: list[tuple[float, float]] | None = None,
    codec: str = "aac",
) -> dict[str, Any]:
    """Mix speech over a bed. `keep` passages play the original recording instead."""
    keep = sorted(keep or [])
    if codec not in CODECS:
        raise MediaError(f"Choose one of {', '.join(CODECS)}.")
    if not bed and not original:
        raise MediaError("Give a separated bed, the original recording, or both.")
    if keep and not original:
        raise MediaError("Kept passages need the original recording.")
    if original and not bed and not keep:
        raise MediaError(
            "An original without a bed plays only in kept passages. Name them."
        )
    if any(not 0 <= a < b for a, b in keep) or any(
        x[1] > y[0] for x, y in zip(keep, keep[1:], strict=False)
    ):
        raise MediaError("Kept passages must be ordered and must not overlap.")
    length = sf.info(speech).duration
    inputs = {"speech": speech}
    sources, graph, parts = ["-i", speech], [], []
    if bed:
        inputs["bed"] = bed
        sources += ["-i", bed]
        out = f",volume='1-{_kept(keep)}':eval=frame" if keep else ""
        graph.append(
            f"[1:a]aresample={RATE},aformat=channel_layouts=stereo,asetnsamples=240{out}[separated]"
        )
        parts.append("[separated]")
    if keep:
        inputs["original"] = original
        index = len(inputs) - 1
        sources += ["-i", original]
        graph.append(
            f"[{index}:a:0]aresample={RATE},aformat=channel_layouts=stereo,asetnsamples=240,"
            f"volume='{_kept(keep)}':eval=frame[kept]"
        )
        parts.append("[kept]")
    if len(parts) == 2:
        graph.append(
            f"{''.join(parts)}amix=inputs=2:normalize=0:duration=longest[ground]"
        )
        parts = ["[ground]"]
    graph += [
        f"[0:a]{VOICE},asplit=2[key][mono]",
        "[mono]pan=stereo|c0=c0|c1=c0[voice]",
        f"{parts[0]}{BED}[bed]",
        f"[bed][key]{DUCK}[duck]",
        f"[duck][voice]{MASTER},atrim=end={length}[master]",
    ]
    name, encode = CODECS[codec]
    with new_directory(output) as folder:
        run_ffmpeg(
            "-v",
            "error",
            "-xerror",
            *sources,
            "-filter_complex",
            ";".join(graph),
            "-map",
            "[master]",
            *encode,
            folder / name,
        )
        measured = loudness(folder / name)
        actual = describe(folder / name, digest=False)["duration"]
        if abs(actual - length) > 0.1:
            raise MediaError(
                f"The mix lasts {actual:.2f} s, the speech track {length:.2f} s."
            )
        return write_record(
            folder,
            "mix",
            inputs,
            {"keep": keep, "codec": codec},
            duration=actual,
            loudness=measured,
        )


def loudness(path: Path, track: int = 0) -> dict[str, float]:
    text = run_ffmpeg(
        "-i",
        path,
        "-map",
        f"0:a:{track}",
        "-af",
        "ebur128=peak=true:framelog=quiet",
        "-f",
        "null",
        "-",
    ).stderr.decode(errors="replace")
    found = {
        name: re.findall(pattern, text)
        for name, pattern in {
            "integrated_lufs": r"I:\s+(-?[\d.]+|-inf) LUFS",
            "range_lu": r"LRA:\s+(-?[\d.]+) LU",
            "true_peak_dbfs": r"Peak:\s+(-?[\d.]+|-inf) dBFS",
        }.items()
    }
    if not all(found.values()):
        raise MediaError(f"Cannot measure the loudness of {path}.")
    return {name: float(values[-1]) for name, values in found.items()}
