"""Keep a film's sound marked unreviewed until someone who can hear has heard it.

A listening record belongs to one exact file:

    {"sha256": "...", "listener": {"model": "...", "session": "..."},
     "probe": "probe.json", "heard": [[0, 1200.5], ...],
     "findings": [{"start": 12.3, "note": "...", "resolution": "..."}]}

Measurements and speech recognition have no place in it.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import secrets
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
        parts += [0.3 * np.sin(2 * np.pi * TONES[name] * clock) * ramp, np.zeros(round(0.25 * RATE))]
    salt = secrets.token_hex(8)
    with new_directory(output) as folder:
        sf.write(folder / "probe.wav", np.concatenate(parts), RATE, subtype="PCM_16")
        write_json(folder / "probe.json", {"salt": salt, "expected": _digest(salt, answer), "passed": False})
    return {"play": str(output / "probe.wav"), "question": f"{LENGTH} tones, each low (L) or high (H)"}


def answer_probe(folder: Path, answer: str) -> dict[str, Any]:
    path = folder / "probe.json"
    probe = json.loads(path.read_text(encoding="utf-8"))
    if probe.get("answered"):
        raise MediaError("This probe was already answered. Make a new one.")
    answer = answer.strip().upper()
    probe.update(answered=answer, passed=_digest(probe["salt"], answer) == probe["expected"])
    write_json(path, probe)
    if not probe["passed"]:
        raise MediaError("That is not what was played. Audio does not reach this session: "
                         "leave the film unreviewed and hand it to a listener.")
    return {"audio": "works"}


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
    if not probe_file.is_file() or not json.loads(probe_file.read_text(encoding="utf-8")).get("passed"):
        missing.append("no passed audio probe")
    position = 0.0
    for start, end in sorted(map(tuple, record.get("heard", []))):
        if start > position + TOLERANCE:
            missing.append(f"{position:.1f}-{start:.1f} s was not heard")
        position = max(position, end)
    if position < facts["duration"] - TOLERANCE:
        missing.append(f"{position:.1f}-{facts['duration']:.1f} s was not heard")
    missing += [f"open finding at {row.get('start')} s: {row.get('note')}"
                for row in record.get("findings", []) if not row.get("resolution")]
    state: dict[str, Any] = {"status": "unreviewed" if missing else "heard"}
    if missing:
        state["missing"] = missing
    else:
        state["listener"] = {"model": listener["model"], "session": listener["session"]}
    return state
