"""Agent-authored caption lines, carried through composition on timed tokens.

Translation records retain source timing. Line boundaries are a separate,
validated plan: a renderer must not silently replace them with width balancing.
"""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .cues import Cue, CueProfile

LINE_KEY = "caption_line"


@dataclass
class PlannedLine:
    line_id: int
    text: str
    tokens: list[dict[str, Any]]
    segment_ids: list[int]
    speaker: str
    caption_speaker: str | None

    @property
    def start(self) -> float:
        return float(self.tokens[0]["s"])

    @property
    def end(self) -> float:
        return float(self.tokens[-1]["e"])


def apply_line_plan(
    translated: list[dict[str, Any]],
    lines: list[str],
    *,
    max_chars: int = 67,
) -> list[dict[str, Any]]:
    """Attach line ids only after checking exact text coverage and width.

    No retiming, retranslation, fuzzy matching, dropped words or changed input.
    A line may span source segments, but never a speaker boundary.
    """
    result = deepcopy(translated)
    tokens = [t for r in result if r["kind"] == "speech" for t in r.get("tokens", [])]
    text_words = [
        w for r in result if r["kind"] == "speech" for w in r["pl_text"].split()
    ]
    if [str(t["t"]) for t in tokens] != text_words:
        raise ValueError(
            "Caption plan requires timed tokens covering every speech word"
        )
    normalized = [" ".join(line.split()) for line in lines]
    if not normalized or any(not line or len(line) > max_chars for line in normalized):
        raise ValueError(
            f"Every authored caption line must contain 1..{max_chars} characters"
        )
    planned_words = [w for line in normalized for w in line.split()]
    if planned_words != text_words:
        raise ValueError(
            "Authored caption plan does not exactly match translated words"
        )
    cursor = 0
    for line_id, line in enumerate(normalized):
        count = len(line.split())
        for token in tokens[cursor : cursor + count]:
            token[LINE_KEY] = line_id
        cursor += count
    planned_lines(result)  # validate identity, order and speaker boundaries now
    return result


def has_line_plan(records: list[dict[str, Any]]) -> bool:
    return any(LINE_KEY in t for r in records for t in (r.get("tokens") or []))


def planned_lines(records: list[dict[str, Any]]) -> list[PlannedLine]:
    """Recover authored lines from translations or canonical cue records.

    Partial metadata is an error: silently ignoring an unmarked cue loses text.
    IDs need not start at zero (clips), but must be monotonically increasing.
    """
    lines: list[PlannedLine] = []
    for rec in records:
        if rec.get("kind", "speech") != "speech":
            continue
        tokens = rec.get("tokens") or []
        text = rec.get("pl_text", rec.get("text", ""))
        if not tokens and text.strip():
            raise ValueError(
                "Speech without timed tokens inside an authored caption plan"
            )
        speaker = str(rec.get("speaker") or "speaker_0")
        caption_speaker = rec.get("caption_speaker")
        ids = rec.get("segment_ids") or [rec.get("source_id", rec.get("id", 0))]
        for token in tokens:
            line_id = token.get(LINE_KEY)
            if not isinstance(line_id, int) or isinstance(line_id, bool) or line_id < 0:
                raise ValueError("Missing or invalid caption_line metadata")
            if lines and line_id < lines[-1].line_id:
                raise ValueError("Authored caption line ids run backwards")
            if not lines or line_id != lines[-1].line_id:
                lines.append(PlannedLine(line_id, "", [], [], speaker, caption_speaker))
            line = lines[-1]
            if (speaker, caption_speaker) != (line.speaker, line.caption_speaker):
                raise ValueError("An authored caption line crosses a speaker boundary")
            if line.tokens and float(token["s"]) < float(line.tokens[-1]["s"]):
                raise ValueError("Authored caption tokens run backwards in time")
            line.tokens.append(token)
            line.segment_ids.extend(s for s in ids if s not in line.segment_ids)
    for line in lines:
        line.text = " ".join(str(t["t"]) for t in line.tokens)
    return lines


def compose_planned_cues(
    translated: list[dict[str, Any]],
    profile: CueProfile,
    *,
    include_audio_events: bool = True,
) -> tuple[list[Cue], list[str]]:
    """Create one/two-line sidecars without breaking authored phrases.

    Pair adjacent lines within a sentence when geometry and time allow. Do not
    add the start of the next sentence simply to fill unused screen width.
    """
    from .cues import _atomic_cues, _readability_warnings

    lines = planned_lines(translated)
    cues: list[Cue] = []
    i = 0
    while i < len(lines):
        group = [lines[i]]
        if i + 1 < len(lines) and profile.max_lines > 1:
            nxt = lines[i + 1]
            complete = bool(re.search(r"[.!?…][”\"»\)]*$", group[-1].text))
            same = (nxt.speaker, nxt.caption_speaker) == (
                group[-1].speaker,
                group[-1].caption_speaker,
            )
            if (
                not complete
                and same
                and nxt.start - group[-1].end <= 0.8
                and nxt.end - group[0].start <= profile.max_duration_s
                and all(
                    len(row.text) <= profile.max_line_chars for row in [*group, nxt]
                )
            ):
                group.append(nxt)
        tokens = [t for line in group for t in line.tokens]
        start = max(0.0, group[0].start - profile.lead_in_s)
        if cues:
            start = max(start, min(group[0].start, cues[-1].tokens[-1]["e"] + 0.03))
        end = max(group[-1].end + profile.lead_out_s, start + profile.min_duration_s)
        cues.append(
            Cue(
                start,
                end,
                "\n".join(row.text for row in group),
                list(dict.fromkeys(s for row in group for s in row.segment_ids)),
                "speech",
                group[0].speaker,
                group[0].caption_speaker,
                tokens,
            )
        )
        i += len(group)
    for a, b in zip(cues, cues[1:], strict=False):
        a.end = max(a.start + 0.01, min(a.end, b.start - 0.03))
    if include_audio_events:
        events = [r for r in translated if r.get("kind") == "audio_event"]
        cues.extend(_atomic_cues(events, profile))
        cues.sort(key=lambda c: c.start)
    return cues, _readability_warnings(cues, profile)
