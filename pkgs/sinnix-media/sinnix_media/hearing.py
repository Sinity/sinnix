"""Keep a film's sound marked unreviewed until someone who can hear has heard it.

A listening record belongs to one exact file:

    {"sha256": "...", "listener": {"model": "...", "session": "..."},
     "probe": "probe.json", "heard": [[0, 1200.5], ...],
     "findings": [{"start": 12.3, "note": "...", "resolution": "..."}]}

Measurements and speech recognition have no place in it. `listen_first` only
points at places in a take where the sound has the shape of a known defect.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from .errors import MediaError
from .media import describe, new_directory, write_json

RATE = 24000
TONES = {"L": 330.0, "H": 1320.0}
LENGTH = 8
# The record may round its times, and nothing is said in so short a gap.
TOLERANCE = 0.5


def _digest(salt: str, answer: str) -> str:
    return hashlib.sha256(f"{salt}:{answer}".encode()).hexdigest()


def make_probe(output: Path) -> dict[str, Any]:
    """Write a random row of low and high tones. Only listening tells which."""
    answer = "".join(secrets.choice("LH") for _ in range(LENGTH))
    clock = np.arange(round(0.35 * RATE)) / RATE
    ramp = np.minimum(1, np.minimum(clock, clock[::-1]) / 0.02)
    parts = [np.zeros(RATE // 2)]
    for name in answer:
        parts += [
            0.3 * np.sin(2 * np.pi * TONES[name] * clock) * ramp,
            np.zeros(round(0.25 * RATE)),
        ]
    salt = secrets.token_hex(8)
    with new_directory(output) as folder:
        sf.write(folder / "probe.wav", np.concatenate(parts), RATE, subtype="PCM_16")
        write_json(
            folder / "probe.json",
            {"salt": salt, "expected": _digest(salt, answer), "passed": False},
        )
    return {
        "play": str(output / "probe.wav"),
        "question": f"{LENGTH} tones, each low (L) or high (H)",
    }


def answer_probe(folder: Path, answer: str) -> dict[str, Any]:
    path = folder / "probe.json"
    probe = json.loads(path.read_text(encoding="utf-8"))
    if probe.get("answered"):
        raise MediaError("This probe was already answered. Make a new one.")
    answer = answer.strip().upper()
    probe.update(
        answered=answer, passed=_digest(probe["salt"], answer) == probe["expected"]
    )
    write_json(path, probe)
    if not probe["passed"]:
        raise MediaError(
            "That is not what was played. Audio does not reach this session: "
            "leave the film unreviewed and hand it to a listener."
        )
    return {"audio": "works"}


def listen_first(wav: Path) -> list[dict[str, Any]]:
    """Places in one spoken line to hear before the rest. Never a verdict.

    Set on 250 delivered Polish takes with planted defects, tried on 250 others:
    a removed ending was found in 92% with no false alarm, a stray sound in 88%
    before and 100% after the words. One take in six is pointed at without a
    defect, mostly for a short word that stands alone. Words missing in the
    middle and wrong words leave no such shape.
    """
    sound, rate = sf.read(wav, dtype="float32", always_2d=True)
    step = rate // 100
    sound = sound.mean(axis=1)
    frames = sound[: len(sound) // step * step].reshape(-1, step)
    if not len(frames) or not np.abs(frames).max():
        return [{"at": 0.0, "why": "silent"}]
    power = np.sqrt(((frames - sound.mean()) ** 2).mean(axis=1)) + 1e-9
    level = 20 * np.log10(power / np.percentile(power, 95))
    loud = np.flatnonzero(level > -38)
    places = []
    if (
        len(level) - loud[-1] <= 3
        and level[max(0, loud[-1] - 5) : loud[-1] + 1].max() > -24
    ):
        places.append(
            {
                "at": round(loud[-1] / 100, 2),
                "why": "the file ends while the voice is still loud",
            }
        )
    pieces = np.split(loud, np.flatnonzero(np.diff(loud) > 10) + 1)
    if len(pieces) > 1:
        if len(pieces[-1]) <= 16 and pieces[-1][0] - pieces[-2][-1] > 12:
            places.append(
                {
                    "at": round(pieces[-1][0] / 100, 2),
                    "why": "a short separate sound after the words",
                }
            )
        if len(pieces[0]) <= 16 and pieces[1][0] - pieces[0][-1] > 12:
            places.append(
                {
                    "at": round(pieces[0][0] / 100, 2),
                    "why": "a short separate sound before the words",
                }
            )
    return places


def listening_state(film: Path, record_file: Path | None) -> dict[str, Any]:
    """`heard`, or `unreviewed` with the reasons."""
    if record_file is None:
        return {"status": "unreviewed", "missing": ["nobody has listened to this file"]}
    record = json.loads(record_file.read_text(encoding="utf-8"))
    facts = describe(film)
    missing = []
    if record.get("sha256") != facts["sha256"]:
        missing.append("the record is about another file")
    listener = record.get("listener") or {}
    if not listener.get("model") or not listener.get("session"):
        missing.append("the listener's model and session are not named")
    probe_file = record_file.parent / str(record.get("probe") or "")
    if not probe_file.is_file() or not json.loads(
        probe_file.read_text(encoding="utf-8")
    ).get("passed"):
        missing.append("no passed audio probe")
    position = 0.0
    for start, end in sorted(map(tuple, record.get("heard", []))):
        if start > position + TOLERANCE:
            missing.append(f"{position:.1f}-{start:.1f} s was not heard")
        position = max(position, end)
    if position < facts["duration"] - TOLERANCE:
        missing.append(f"{position:.1f}-{facts['duration']:.1f} s was not heard")
    missing += [
        f"open finding at {row.get('start')} s: {row.get('note')}"
        for row in record.get("findings", [])
        if not row.get("resolution")
    ]
    state: dict[str, Any] = {"status": "unreviewed" if missing else "heard"}
    if missing:
        state["missing"] = missing
    else:
        state["listener"] = {"model": listener["model"], "session": listener["session"]}
    return state
