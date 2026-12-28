"""Place independently synthesized speech phrases on the source clock."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from math import ceil, inf, isfinite
from pathlib import Path

import numpy as np


@dataclass(frozen=True)
class NarrationTake:
    """Mono audio at the plan's sample rate with source dialogue anchors in seconds."""

    id: str | int
    start: float
    end: float
    audio: np.ndarray = field(repr=False, compare=False)


@dataclass(frozen=True)
class NarrationPlacement:
    id: str | int
    start: float
    end: float
    speed: float
    natural_duration: float


@dataclass(frozen=True)
class NarrationProblem:
    ids: tuple[str | int, ...]
    required_speed: float


@dataclass(frozen=True)
class NarrationPlan:
    sample_rate: int
    duration_s: float
    placements: tuple[NarrationPlacement, ...]
    problems: tuple[NarrationProblem, ...]
    _audio: tuple[np.ndarray, ...] = field(repr=False, compare=False)
    trimmed: tuple[str | int, ...] = ()


@dataclass(frozen=True)
class _Window:
    id: str | int
    anchor: int
    earliest_start: int
    latest_start: int
    deadline: int
    pause_after: int
    audio: np.ndarray = field(repr=False, compare=False)


def _trim_edges(take: NarrationTake, sample_rate: int) -> np.ndarray:
    audio = np.asarray(take.audio, dtype=np.float32)
    if audio.ndim != 1 or not audio.size or not np.isfinite(audio).all():
        raise ValueError(
            f"Narration take {take.id!r} requires finite, nonempty mono audio"
        )
    block = max(1, round(sample_rate * 0.010))
    padded = np.pad(audio.astype(np.float64), (0, -audio.size % block))
    rms = np.sqrt(np.mean(padded.reshape(-1, block) ** 2, axis=1))
    active = np.flatnonzero(rms > max(1e-6, float(rms.max()) * 0.005))
    if not len(active):
        raise ValueError(f"Narration take {take.id!r} is silent")
    # Leave room for breaths and quiet consonants at the outside edges only.
    margin = round(sample_rate * 0.060)
    start = max(0, int(active[0]) * block - margin)
    end = min(len(audio), (int(active[-1]) + 1) * block + margin)
    return audio[start:end].copy()


def spoken_end(audio: np.ndarray, sample_rate: int) -> int | None:
    """Where a take really ends, if a short burst follows its last word.

    Cloned voices often add a buzz or a stray syllable after the sentence. It
    is a burst that starts within the last 220 ms, after at least 240 ms of
    quiet, and runs to the end. Anything closer to the speech may be a final consonant and stays.
    """
    block = max(1, sample_rate // 100)
    count = len(audio) // block
    if count < 50:
        return None
    level = np.abs(audio[: count * block]).reshape(count, block).max(axis=1)
    active = np.flatnonzero(level > max(float(level.max()) * 0.045, 0.015))
    gaps = np.flatnonzero(np.diff(active) >= 25)
    if not len(gaps):
        return None
    last, burst = int(active[gaps[-1]]), int(active[gaps[-1] + 1])
    if count - burst > 22 or count - int(active[-1]) > 14 or burst < 0.7 * count:
        return None
    return min(burst - 4, last + 26) * block


def _slot_length(window: _Window, speed: float) -> int:
    return ceil(len(window.audio) / speed)


def _latest_starts(group: Sequence[_Window], speed: float) -> list[int] | None:
    starts = [0] * len(group)
    next_start = inf
    for index in range(len(group) - 1, -1, -1):
        window = group[index]
        end = min(window.deadline, next_start - window.pause_after)
        latest = int(min(window.latest_start, end - _slot_length(window, speed)))
        if latest < window.earliest_start:
            return None
        starts[index] = latest
        next_start = latest
    return starts


def _required_speed(group: Sequence[_Window], upper: float) -> float:
    """Find the smallest common speed ceiling that gives this group a schedule."""
    if _latest_starts(group, 1.0) is not None:
        return 1.0
    lower = 1.0
    while _latest_starts(group, upper) is None:
        if upper >= max(len(window.audio) for window in group):
            # Even one sample per take would fail under these anchors.
            return inf
        lower, upper = upper, upper * 2
    for _ in range(30):
        mid = (lower + upper) / 2
        if _latest_starts(group, mid) is None:
            lower = mid
        else:
            upper = mid
    return upper


def _congested_spans(group: Sequence[_Window], speed: float) -> list[Sequence[_Window]]:
    """Report the blocking runs, excluding neighbors with independent slack."""
    spans = []
    available = blocking_start = 0
    for index, window in enumerate(group):
        if window.earliest_start >= available:
            available = window.earliest_start
            blocking_start = index
        end = available + _slot_length(window, speed)
        if available > window.latest_start or end > window.deadline:
            # A long line can block several later ones. Emit the first
            # conflict then continue from the affected line's right edge.
            spans.append(group[blocking_start : index + 1])
            available = 0
            continue
        available = end + window.pause_after
    return spans


def plan_narration(
    takes: Sequence[NarrationTake],
    duration_s: float,
    *,
    sample_rate: int = 24000,
    max_speed: float = 1.25,
    max_shift_s: float = 0.30,
    min_pause_s: float = 0.11,
) -> NarrationPlan:
    """Fit speech to its anchors with bounded shifts and speedups.

    Source gaps greater than the shift budget on both sides retain at least
    their duration minus that budget. Dense groups share timing slack before
    accelerating. If a group cannot fit, its problematic phrase IDs are
    reported for rewriting or resynthesis and the plan cannot be rendered.
    """
    if (
        not all(isfinite(v) for v in (duration_s, max_speed, max_shift_s, min_pause_s))
        or duration_s <= 0
        or max_speed < 1
        or max_shift_s < 0
        or min_pause_s < 0
        or not isinstance(sample_rate, int)
        or sample_rate <= 0
    ):
        raise ValueError("Invalid narration timing parameters")
    duration = round(duration_s * sample_rate)
    if duration <= 0:
        raise ValueError("Narration duration must contain at least one sample")
    shift = round(max_shift_s * sample_rate)
    pause = round(min_pause_s * sample_rate)

    windows: list[_Window] = []
    groups: list[list[_Window]] = [windows]
    ids: set[int | str] = set()
    previous_start = -1.0
    starts = [
        round(take.start * sample_rate) if isfinite(take.start) else 0 for take in takes
    ]
    for index, take in enumerate(takes):
        if (
            not isfinite(take.start)
            or not isfinite(take.end)
            or not 0 <= take.start < take.end <= duration_s
            or take.start < previous_start
        ):
            raise ValueError(
                f"Narration take {take.id!r} has invalid or unordered anchors"
            )
        if take.id in ids:
            raise ValueError(f"Duplicate narration take ID {take.id!r}")
        ids.add(take.id)
        previous_start = take.start
        start = starts[index]
        end = round(take.end * sample_rate)
        gap = starts[index + 1] - end if index + 1 < len(takes) else 0
        windows.append(
            _Window(
                take.id,
                start,
                max(0, start - shift),
                min(duration, start + shift),
                min(duration, end + shift),
                max(pause, gap - 2 * shift),
                _trim_edges(take, sample_rate),
            )
        )
        if gap >= pause + 2 * shift:
            windows = []
            groups.append(windows)

    placements: list[NarrationPlacement] = []
    problems: list[NarrationProblem] = []
    audio: list[np.ndarray] = []
    for group in groups:
        if not group:
            continue
        if _latest_starts(group, max_speed) is None:
            for span in _congested_spans(group, max_speed):
                problems.append(
                    NarrationProblem(
                        tuple(window.id for window in span),
                        _required_speed(span, max_speed),
                    )
                )
            continue

        speed = _required_speed(group, max_speed)
        latest = _latest_starts(group, speed)
        assert latest is not None
        available = 0
        for index, window in enumerate(group):
            start = max(
                window.earliest_start, available, min(window.anchor, latest[index])
            )
            deadline = window.deadline
            if index + 1 < len(group):
                deadline = min(deadline, latest[index + 1] - window.pause_after)
            length = min(len(window.audio), deadline - start)
            placements.append(
                NarrationPlacement(
                    window.id,
                    start / sample_rate,
                    (start + length) / sample_rate,
                    len(window.audio) / length,
                    len(window.audio) / sample_rate,
                )
            )
            audio.append(window.audio)
            available = start + length + window.pause_after

    return NarrationPlan(
        sample_rate, duration_s, tuple(placements), tuple(problems), tuple(audio)
    )


def _speed_up(audio: np.ndarray, sample_rate: int, speed: float) -> np.ndarray:
    # Rubber Band's tempo option changes duration while preserving pitch. The
    # raw float pipe keeps headroom and leaves no per-phrase temporary files.
    result = subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "f32le",
            "-ar",
            str(sample_rate),
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-af",
            f"rubberband=tempo={speed:.10f}",
            "-f",
            "f32le",
            "pipe:1",
        ],
        input=audio.astype("<f4", copy=False).tobytes(),
        capture_output=True,
        check=True,
        timeout=30,
    )
    return np.frombuffer(result.stdout, dtype="<f4")


def render_narration(plan: NarrationPlan) -> np.ndarray:
    """Render a complete mono narration track, failing before mixing an infeasible plan."""
    if plan.problems:
        details = ", ".join(
            f"{item.ids!r} needs {item.required_speed:.2f}x" for item in plan.problems
        )
        raise ValueError(f"Narration does not fit: {details}")

    sample_rate = plan.sample_rate
    output = np.zeros(round(plan.duration_s * sample_rate), dtype=np.float32)
    for placement, source in zip(plan.placements, plan._audio, strict=True):
        start = round(placement.start * sample_rate)
        end = round(placement.end * sample_rate)
        size = end - start
        if placement.speed > 1.0:
            try:
                audio = _speed_up(source, sample_rate, placement.speed)
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(
                    f"Cannot shorten narration take {placement.id!r} with FFmpeg rubberband"
                ) from exc
            if not audio.size or not np.isfinite(audio).all():
                raise RuntimeError(
                    f"Tempo filter returned invalid audio for {placement.id!r}"
                )
            if len(audio) > size:
                # The filter can differ by a few samples after flushing. Cut
                # inaudible rounding residue only, never an audible word tail.
                residue = np.abs(audio[size:]).max()
                if residue > np.abs(audio).max() * 0.005:
                    raise RuntimeError(
                        f"Tempo filter exceeded the slot for {placement.id!r}"
                    )
                audio = audio[:size]
        else:
            audio = source

        copied = output[start : start + len(audio)]
        copied[:] = audio
        fade = min(round(sample_rate * 0.003), len(copied) // 2)
        if fade:
            ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
            copied[:fade] *= ramp
            copied[-fade:] *= ramp[::-1]
    return output


def plan_recordings(
    script: Path,
    duration_s: float,
    *,
    sample_rate: int | None = None,
    max_speed: float = 1.0,
    max_shift_s: float = 0.30,
    min_pause_s: float = 0.11,
) -> NarrationPlan:
    """Load an ordered JSON array of {id, start, end, wav} from any synthesis engine.

    `from` and `to` keep part of a take, in seconds. `"trim": false` keeps a
    quiet ending that looks like residue.

    Speech anchors are independent of display padding, wrapping and title cards.
    Apply one gain per take from its active speech, never from soundtrack peaks.
    """
    import json

    import soundfile as sf

    rows = json.loads(script.read_text(encoding="utf-8"))
    if not isinstance(rows, list) or not rows:
        raise ValueError("Supply a nonempty JSON array of recorded phrases")
    takes, trimmed = [], []
    for index, row in enumerate(rows, 1):
        try:
            key = row["id"]
            if isinstance(key, bool) or not isinstance(key, (int, str)) or key == "":
                raise ValueError("Expected a nonempty string or integer ID")
            start, end = float(row["start"]), float(row["end"])
            path = script.parent / row["wav"]
            rate = sf.info(path).samplerate
            if sample_rate is None:
                sample_rate = rate
            if rate != sample_rate:
                from .media import decode_mono

                mono = decode_mono(path, sample_rate)
            else:
                audio, _ = sf.read(path, dtype="float32", always_2d=True)
                mono = audio.mean(axis=1)
            length = len(mono) / sample_rate
            first, last = float(row.get("from", 0)), float(row.get("to", length))
            if not 0 <= first < last <= length + 0.01:
                raise ValueError(
                    f"The kept part {first}-{last} s is outside the {length:.2f} s take"
                )
            whole = len(mono)
            mono = mono[round(first * sample_rate) : round(last * sample_rate)]
            if not mono.size or not np.isfinite(mono).all() or not mono.any():
                raise ValueError("Empty, invalid or silent recording")
            ending = spoken_end(mono, sample_rate) if row.get("trim", True) else None
            if ending is not None:
                mono = mono[:ending]
                trimmed.append(key)
            if len(mono) < whole:
                # A cut inside a recording needs a ramp or it clicks.
                mono = mono.copy()
                fade = min(round(sample_rate * 0.020), len(mono) // 2)
                mono[-fade:] *= np.linspace(1, 0, fade, dtype=np.float32)
                if first:
                    start_fade = min(round(sample_rate * 0.008), len(mono) // 2)
                    mono[:start_fade] *= np.linspace(0, 1, start_fade, dtype=np.float32)
            block = max(1, sample_rate // 20)
            frames = np.pad(mono, (0, -mono.size % block)).reshape(-1, block)
            power = np.mean(frames.astype(np.float64) ** 2, axis=1)
            active = power[power > power.max() * 0.001]
            level = np.sqrt(active.mean())
            # Room for transients and the stereo score. Don't amplify near-silence.
            gain = min(10 ** (-20 / 20) / level, 0.94 / float(abs(mono).max()), 16.0)
            takes.append(NarrationTake(key, start, end, mono * np.float32(gain)))
        except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
            raise ValueError(f"Recording {index} in {script}: {exc}") from exc
    assert sample_rate is not None
    plan = plan_narration(
        takes,
        duration_s,
        sample_rate=sample_rate,
        max_speed=max_speed,
        max_shift_s=max_shift_s,
        min_pause_s=min_pause_s,
    )
    return replace(plan, trimmed=tuple(trimmed))
