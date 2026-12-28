"""The authored script: what each speech segment says, and when.

A script is one JSON object. Only `segments` is required:

    {"segments": [{"id": 1, "start": 0.4, "end": 3.1, "text": "...",
                   "speaker": "host", "words": [{"t": "Hello", "s": 0.4, "e": 0.7}],
                   "anchors": [{"source": "Hello", "text": "..."}]}],
     "lines": ["..."], "graphics": [...], "masks": [...], "style": {...}}

`text` is the display wording. `spoken` may hold a different wording for a
voice; captions never use it. `words` is the source-language word clock and
`anchors` splits a segment into clauses when the translation reorders them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from typing import Any

from .caption_layout import apply_line_plan
from .errors import MediaError


@dataclass(frozen=True)
class Word:
    text: str
    start: float
    end: float


def _time_at_fraction(words, frac: float, edge: str = "end") -> float:
    """Time at `frac` of the way through a segment's *spoken characters*.

    Interpolating over the English word stream rather than over the wall-clock
    window is what keeps Polish tokens on the words they translate: the map
    jumps from one word's end to the next word's start, so a pause inside the
    segment consumes no Polish text. A fraction landing exactly on a word
    boundary resolves to that word's end for `edge="end"` and to the next
    word's start for `edge="start"`, so neither side of a cut hangs over a pause.
    """
    weights = [max(len(w.text.strip()), 1) for w in words]
    total = sum(weights)
    want = min(max(frac, 0.0), 1.0) * total
    seen = 0.0
    for i, (w, weight) in enumerate(zip(words, weights, strict=False)):
        last = i == len(words) - 1
        inside_word = want < seen + weight or (
            want <= seen + weight and (edge == "end" or last)
        )
        if inside_word:
            return w.start + (w.end - w.start) * ((want - seen) / weight)
        seen += weight
    return words[-1].end


def _redistribute(words_en, polish_text: str) -> list[tuple[str, float, float]]:
    """Place Polish tokens on the English word stream by character proportion."""
    if not words_en:
        return []
    pl_tokens = polish_text.split()
    if not pl_tokens:
        return []
    weights = [max(len(t), 1) for t in pl_tokens]
    total_w = sum(weights)
    out: list[tuple[str, float, float]] = []
    seen = 0
    for tok, w in zip(pl_tokens, weights, strict=False):
        start = _time_at_fraction(words_en, seen / total_w, edge="start")
        seen += w
        end = _time_at_fraction(words_en, seen / total_w)
        out.append((tok, start, max(end, start + 0.01)))
    return out


def _redistribute_in_window(
    polish_text: str,
    start: float,
    end: float,
) -> list[tuple[str, float, float]]:
    pl_tokens = polish_text.split()
    if not pl_tokens:
        return []
    total_dur = max(end - start, 0.001)
    weights = [max(len(t), 1) for t in pl_tokens]
    total_w = sum(weights)
    out = []
    cursor = start
    for tok, w in zip(pl_tokens, weights, strict=False):
        dur = total_dur * (w / total_w)
        out.append((tok, cursor, cursor + dur))
        cursor += dur
    if out:
        last = out[-1]
        out[-1] = (last[0], last[1], end)
    return out


def _anchored(
    segment: dict[str, Any], words: list[Word]
) -> list[tuple[str, float, float]]:
    """Place each translated clause on the source words it translates.

    Both languages must be complete, ordered partitions, and a source part
    cannot end inside a timed word. Nothing is dropped, added or guessed.
    """

    def key(text: str) -> str:
        return "".join(c.casefold() for c in text if c.isalnum())

    name = segment["id"]
    parts = segment["anchors"]
    if not words or any(
        not p.get("source", "").strip() or not p.get("text", "").strip() for p in parts
    ):
        raise MediaError(
            f"Segment {name!r}: anchors need timed words and nonempty clauses."
        )
    if " ".join(p["text"] for p in parts).split() != segment["text"].split():
        raise MediaError(f"Segment {name!r}: anchors change or omit translated words.")
    if "".join(key(p["source"]) for p in parts) != "".join(key(w.text) for w in words):
        raise MediaError(f"Segment {name!r}: anchors change or omit source words.")
    boundaries, count = {}, 0
    for index, word in enumerate(words):
        count += len(key(word.text))
        boundaries[count] = index + 1
    placed, cursor, seen = [], 0, 0
    for part in parts:
        seen += len(key(part["source"]))
        stop = boundaries.get(seen)
        if stop is None or stop <= cursor:
            raise MediaError(f"Segment {name!r}: an anchor splits a timed source word.")
        placed.extend(_redistribute(words[cursor:stop], part["text"]))
        cursor = stop
    return placed


def _record(segment: dict[str, Any]) -> dict[str, Any]:
    name = segment.get("id")
    if isinstance(name, bool) or not isinstance(name, (int, str)) or name == "":
        raise MediaError(f"Every segment needs a nonempty id, not {name!r}.")
    try:
        start, end = float(segment["start"]), float(segment["end"])
        text = " ".join(str(segment["text"]).split())
        words = [
            Word(str(w["t"]), float(w["s"]), float(w["e"]))
            for w in segment.get("words", [])
        ]
    except (KeyError, TypeError, ValueError) as exc:
        raise MediaError(f"Segment {name!r}: missing or invalid {exc}.") from exc
    if not text:
        raise MediaError(f"Segment {name!r} has no text.")
    if not (isfinite(start) and isfinite(end) and 0 <= start < end):
        raise MediaError(f"Segment {name!r} has no valid time interval.")
    kind = segment.get("kind", "speech")
    if kind not in {"speech", "audio_event"}:
        raise MediaError(f"Segment {name!r}: unknown kind {kind!r}.")
    tokens = []
    if kind == "speech":
        if segment.get("anchors"):
            tokens = _anchored({**segment, "text": text}, words)
        elif words:
            tokens = _redistribute(words, text)
        else:
            tokens = _redistribute_in_window(text, start, end)
    return {
        "id": name,
        "kind": kind,
        "start": start,
        "end": end,
        "pl_text": text,
        "speaker": str(segment.get("speaker", "speaker_0")),
        "caption_speaker": segment.get("caption_speaker"),
        "tokens": [{"t": t, "s": s, "e": e} for t, s, e in tokens],
    }


def load_script(path: Path) -> dict[str, Any]:
    script = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(script, dict) or not script.get("segments"):
        raise MediaError(f"{path}: expected an object with a nonempty segments list.")
    return script


def caption_records(
    script: dict[str, Any], *, max_line_chars: int = 67
) -> list[dict[str, Any]]:
    """Validate a script and give every translated word a time."""
    records = [_record(segment) for segment in script["segments"]]
    seen = set()
    for record in records:
        if record["id"] in seen:
            raise MediaError(f"Duplicate segment id {record['id']!r}.")
        seen.add(record["id"])
    records.sort(key=lambda r: r["start"])
    if script.get("lines"):
        try:
            records = apply_line_plan(
                records, script["lines"], max_chars=max_line_chars
            )
        except ValueError as exc:
            raise MediaError(str(exc)) from exc
    return records
