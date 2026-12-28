"""ASS subtitle renderer with karaoke-fill highlighting and slow-reader pacing.

Two burn-in styles share this module:

  block   — one cue on screen at a time, replaced whole (the sidecar VTT's
            geometry, so burn-in and sidecar agree)
  rollup  — broadcast-style: lines enter at the bottom of a stack and are
            pushed up by the next line, so a line the reader is still on
            stays legible for several more lines. Burn-in only; a WebVTT
            sidecar has no way to express it.

Layers:
  0 — speech karaoke lines (bottom, large, speaker-colored word flips)
  1 — audio events (top, smaller italic, dim)
  2 — on-screen text translation (top, italic; slides and terminals)
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .cues import CueProfile
from .fonts import CAPTION_FONT

DEFAULT_HIGHLIGHT_COLOR = "#60A5FA"


def _ass_color(rgb: str) -> str:
    """Convert a CSS RGB colour to opaque ASS AABBGGRR."""
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", rgb):
        raise ValueError("highlight_color must be #RRGGBB")
    return "&H00" + rgb[5:7].upper() + rgb[3:5].upper() + rgb[1:3].upper()


HEADER_TEMPLATE = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Speech,Atkinson Hyperlegible,66,&H00FAA560,&H00D8D8D8,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech0,Atkinson Hyperlegible,66,&H00FFE655,&H00D8D8D8,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech1,Atkinson Hyperlegible,66,&H009BFF7D,&H00D8D8D8,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech2,Atkinson Hyperlegible,66,&H00E28AFF,&H00D8D8D8,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech3,Atkinson Hyperlegible,66,&H005AADFF,&H00D8D8D8,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech4,Atkinson Hyperlegible,66,&H00FFA778,&H00D8D8D8,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech5,Atkinson Hyperlegible,66,&H0069F1C8,&H00D8D8D8,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech6,Atkinson Hyperlegible,66,&H00AFA0FF,&H00D8D8D8,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: AudioEvent,Atkinson Hyperlegible,42,&H00D0D0D0,&H00D0D0D0,&H58000000,&H58000000,0,1,0,0,100,100,0,0,3,4,0,8,40,40,170,238
Style: OnScreen,Atkinson Hyperlegible,50,&H00FFFFFF,&H00FFFFFF,&H68000000,&H68000000,0,1,0,0,100,100,0,0,3,4,0,8,60,60,56,238

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

STATIC_HEADER_TEMPLATE = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Speech,Atkinson Hyperlegible,66,&H00FFFFFF,&H00FFFFFF,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech0,Atkinson Hyperlegible,66,&H00FFE655,&H00FFE655,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech1,Atkinson Hyperlegible,66,&H009BFF7D,&H009BFF7D,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech2,Atkinson Hyperlegible,66,&H00E28AFF,&H00E28AFF,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech3,Atkinson Hyperlegible,66,&H005AADFF,&H005AADFF,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech4,Atkinson Hyperlegible,66,&H00FFA778,&H00FFA778,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech5,Atkinson Hyperlegible,66,&H0069F1C8,&H0069F1C8,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: Speech6,Atkinson Hyperlegible,66,&H00AFA0FF,&H00AFA0FF,&H48000000,&H48000000,1,0,0,0,100,100,0,0,3,6,0,2,40,40,70,238
Style: AudioEvent,Atkinson Hyperlegible,42,&H00D0D0D0,&H00D0D0D0,&H58000000,&H58000000,0,1,0,0,100,100,0,0,3,4,0,8,40,40,170,238
Style: OnScreen,Atkinson Hyperlegible,50,&H00FFFFFF,&H00FFFFFF,&H68000000,&H68000000,0,1,0,0,100,100,0,0,3,4,0,8,60,60,56,238

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _ass_time(t: float) -> str:
    # Round the whole timestamp, not the seconds field: 59.999 must carry.
    total_cs = max(0, int(round(t * 100)))
    h, rest = divmod(total_cs, 360000)
    m, rest = divmod(rest, 6000)
    seconds, cs = divmod(rest, 100)
    return f"{h}:{m:02d}:{seconds:02d}.{cs:02d}"


def _wrap(text: str, max_chars: int = 48) -> list[str]:
    words = text.split()
    if not words:
        return [""]
    lines = []
    cur = ""
    for w in words:
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= max_chars:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _split_segments_for_lines(
    seg: dict[str, Any],
    max_chars: int,
    max_lines: int,
) -> list[dict[str, Any]]:
    """If a segment renders to > max_lines, split it in token-time."""
    lines = _wrap(seg["pl_text"], max_chars)
    if len(lines) <= max_lines:
        return [seg]

    tokens = seg.get("tokens") or []
    if not tokens:
        return [seg]

    # Group tokens into chunks whose joined text fits in max_lines lines.
    chunks: list[list[dict[str, Any]]] = [[]]
    char_budget = max_chars * max_lines

    def chunk_chars(chunk):
        return sum(len(t["t"]) for t in chunk) + max(len(chunk) - 1, 0)

    for tok in tokens:
        if chunk_chars(chunks[-1]) + len(tok["t"]) + 1 > char_budget and chunks[-1]:
            chunks.append([])
        chunks[-1].append(tok)

    sub_segs: list[dict[str, Any]] = []
    for chunk in chunks:
        if not chunk:
            continue
        text = " ".join(t["t"] for t in chunk)
        speech_start = chunk[0]["s"]
        speech_end = chunk[-1]["e"]
        sub_segs.append(
            {
                **seg,
                "pl_text": text,
                "tokens": chunk,
                "start": speech_start,
                "end": speech_end,
                # display window is reproportioned within the original window
                "display_start": max(seg["display_start"], speech_start - 0.35),
                "display_end": min(seg["display_end"], speech_end + 1.5),
            }
        )
    return sub_segs


def _karaoke_text(seg: dict[str, Any], max_chars: int, max_lines: int) -> str:
    """Discrete whole-word flips anchored to absolute source timestamps.

    Rounding each duration independently (and forcing every word to last
    50ms) accumulated drift. Difference rounded absolute boundaries instead.
    Wrap token units, never an escaped ASS string: invisible lead-in and
    override tags must not count towards visible width. A roll-up line is
    explicitly one line even when the balanced chunker stretches its width.
    """
    tokens = seg.get("tokens") or []
    if not tokens:
        return _ass_escape(seg["pl_text"])
    display_start = float(seg.get("display_start", tokens[0]["s"]))
    starts = [max(0, int(round((float(t["s"]) - display_start) * 100))) for t in tokens]
    for i in range(1, len(starts)):
        starts[i] = max(starts[i], starts[i - 1])
    finish = max(
        starts[-1],
        int(
            round(
                (float(seg.get("display_end", tokens[-1]["e"])) - display_start) * 100
            )
        ),
    )
    pieces: list[str] = []
    if starts[0]:
        pieces.append(rf"{{\alpha&HFF&}}{{\k{starts[0]}}}\h{{\alpha&H00&}}")
    line_width = 0
    line_count = 1
    for i, tok in enumerate(tokens):
        word = str(tok["t"])
        separator = "" if i == 0 else " "
        if i and line_count < max_lines and line_width + 1 + len(word) > max_chars:
            separator = r"\N"
            line_width = 0
            line_count += 1
        next_start = starts[i + 1] if i + 1 < len(starts) else finish
        duration = max(0, next_start - starts[i])
        pieces.append(separator + rf"{{\k{duration}}}" + _ass_escape(word))
        line_width += len(word) + (1 if separator == " " else 0)
    return "".join(pieces)


def _static_text(seg: dict[str, Any], max_chars: int) -> str:
    lines = seg["pl_text"].splitlines() or [""]
    wrapped = [part for line in lines for part in _wrap(line, max_chars)]
    return r"\N".join(_ass_escape(line) for line in wrapped)


def _ass_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


# ── roll-up burn-in ───────────────────────────────────────────────────────

PLAY_RES_X = 1920
PLAY_RES_Y = 1080
# Must match the Speech style in the header: roll-up positions lines by hand.
SPEECH_FONT_SIZE = 66
SPEECH_MARGIN_V = 70
# A block cue shows at most two lines; the roll-up stack shows three, so the
# same per-line weight becomes a slab. Lighter type and a slimmer box keep the
# stack from owning the bottom third of the frame.
ROLLUP_FONT_SIZE = 56
ROLLUP_BORDER = 5
# Low, near the frame edge. The arriving line rises from below the edge, which
# is fine; a stack held higher to avoid that covers the picture instead.
ROLLUP_MARGIN_V = 65
ROLLUP_LINE_CHARS = 60
ONSCREEN_MASK_PAD = 5
ONSCREEN_LINE_SPACING = 1.22
ROLLUP_TRANSITION_S = 0.30
ROLLUP_LEAD_IN_S = 0.22
# A line the reader is still on rides up the stack instead of blanking, so its
# real reading time is its own duration plus the lines that follow it. That
# buys reading room for a fast speaker without cutting the translation down.
ROLLUP_SLOTS = 3
# Bigger than the cue merge gap: a real pause between paragraphs should flush
# the stack rather than park stale lines over the next thought.
ROLLUP_FLUSH_GAP_S = 2.5
# Dim only the glyph fill (\\1a): the box behind the text has to stay opaque
# or an older line sits unreadable on top of the slide it is explaining.
ROLLUP_TEXT_ALPHA = ("&H00&", "&H20&", "&H40&")  # current, one back, two back
# The stack reaches further up the frame than a two-line block cue does, so it
# lands on slide artwork; the box behind it goes fully opaque to stay readable.
# \q2 pins one visual line per stack line. Left to wrap, libass splits a long
# line in two and the tail reads exactly like the stranded stub the balanced
# chunker exists to prevent.
ROLLUP_BOX = rf"\q2\3a&H00&\4a&H00&\fs{ROLLUP_FONT_SIZE}\bord{ROLLUP_BORDER}"


@dataclass
class _Line:
    """One rendered line: the roll-up unit, where the cue is the block unit."""

    start: float
    end: float
    text: str
    tokens: list[dict[str, Any]]
    style: str


def _lines_from_cue(
    seg: dict[str, Any],
    style: str,
    max_chars: int,
) -> list[_Line]:
    from .cues import _token_chunks

    tokens = list(seg.get("tokens") or [])
    if not tokens:
        return [
            _Line(
                start=float(seg.get("display_start", seg["start"])),
                end=float(seg.get("display_end", seg["end"])),
                text=str(seg["pl_text"]).replace("\n", " "),
                tokens=[],
                style=style,
            )
        ]
    lines: list[_Line] = []
    for idx, chunk in enumerate(_token_chunks(tokens, max_chars)):
        if not chunk:
            continue
        lines.append(
            _Line(
                # The first line keeps the cue's lead-in; later lines start on
                # their own first word.
                start=(
                    float(seg.get("display_start", seg["start"]))
                    if idx == 0
                    else float(chunk[0]["s"])
                ),
                end=float(chunk[-1]["e"]),
                text=" ".join(str(t["t"]) for t in chunk),
                tokens=list(chunk),
                style=style,
            )
        )
    return lines


# A cue is two lines' worth of text; a roll-up line is one. Chunking per cue
# therefore strands the tail of a short cue on a line of its own, so the line
# stream is cut across cue boundaries instead — the reader sees sentences, not
# the ASR's idea of where a segment ended.
ROLLUP_JOIN_GAP_S = 0.8


def _rollup_lines(
    cues: list[dict[str, Any]],
    expanded: list[dict[str, Any]],
    line_chars: int = ROLLUP_LINE_CHARS,
) -> list[_Line]:
    from .caption_layout import has_line_plan, planned_lines
    from .cues import _token_chunks

    speech = sorted(
        (c for c in cues if c["kind"] == "speech"),
        key=lambda c: c["start"],
    )
    if has_line_plan(speech):
        # The translator's phrase boundaries are authoritative. Repacking
        # them by width undoes the editorial work and joins unrelated clauses.
        return [
            _Line(
                line.start,
                line.end,
                line.text,
                line.tokens,
                _caption_style(
                    {"speaker": line.speaker, "caption_speaker": line.caption_speaker},
                    expanded,
                ),
            )
            for line in planned_lines(speech)
        ]
    runs: list[list[dict[str, Any]]] = []
    for cue in speech:
        previous = runs[-1][-1] if runs else None
        joinable = (
            previous is not None
            and previous.get("speaker") == cue.get("speaker")
            and previous.get("caption_speaker") == cue.get("caption_speaker")
            and float(cue["start"]) - float(previous["end"]) <= ROLLUP_JOIN_GAP_S
        )
        (runs[-1] if joinable else runs.append([]) or runs[-1]).append(cue)

    lines: list[_Line] = []
    for run in runs:
        tokens = [t for cue in run for t in (cue.get("tokens") or [])]
        style = _caption_style(run[0], expanded)
        if not tokens:
            lines.append(
                _Line(
                    start=float(run[0].get("display_start", run[0]["start"])),
                    end=float(run[-1].get("display_end", run[-1]["end"])),
                    text=" ".join(str(c["pl_text"]).replace("\n", " ") for c in run),
                    tokens=[],
                    style=style,
                )
            )
            continue
        lead_in = float(run[0].get("display_start", run[0]["start"]))
        for idx, chunk in enumerate(_token_chunks(tokens, line_chars)):
            if not chunk:
                continue
            lines.append(
                _Line(
                    start=lead_in if idx == 0 else float(chunk[0]["s"]),
                    end=float(chunk[-1]["e"]),
                    text=" ".join(str(t["t"]) for t in chunk),
                    tokens=list(chunk),
                    style=style,
                )
            )
    return sorted(lines, key=lambda line: line.start)


def _paragraphs(lines: list[_Line]) -> list[list[_Line]]:
    groups: list[list[_Line]] = []
    for line in lines:
        if groups and line.start - groups[-1][-1].end <= ROLLUP_FLUSH_GAP_S:
            groups[-1].append(line)
        else:
            groups.append([line])
    return groups


def reading_rates(
    lines: list[_Line], profile: CueProfile, slots: int, lead_in_s: float
) -> list[tuple[float, _Line]]:
    """Characters per second over the time each rolling line stays readable."""
    rates = []
    for para in _paragraphs(lines):
        arrivals = [max(0.0, line.start - lead_in_s) for line in para]
        tail = para[-1].end + profile.lead_out_s
        for i, line in enumerate(para):
            leaves = arrivals[i + slots] if i + slots < len(para) else tail
            rates.append((len(line.text) / max(leaves - arrivals[i], 0.01), line))
    return rates


def _slot_y(
    slot: int, margin_v: int = ROLLUP_MARGIN_V, font_size: int = ROLLUP_FONT_SIZE
) -> int:
    # Tight enough that the boxes behind consecutive lines abut into one slab.
    line_height = int(round(font_size * 1.34))
    return PLAY_RES_Y - margin_v - slot * line_height


def _rollup_events(
    lines: list[_Line],
    profile: CueProfile,
    slots: int = ROLLUP_SLOTS,
    karaoke: bool = True,
    lead_in_s: float = ROLLUP_LEAD_IN_S,
    margin_v: int = ROLLUP_MARGIN_V,
    font_size: int = ROLLUP_FONT_SIZE,
    width: int = PLAY_RES_X,
) -> list[str]:
    """Settle each arrival by speech onset, without moving its word clocks.

    Previously the fade and 300ms entrance began at the first spoken word:
    technically matching timestamps still produced visibly late captions.
    Older slots must continue karaoke during pre-roll, not mark future words
    as spoken when the next line starts moving.
    """
    if not math.isfinite(lead_in_s) or not 0 <= lead_in_s <= 1:
        raise ValueError("rollup_lead_in_s must be finite and within 0..1 seconds")
    if not 0 <= margin_v <= PLAY_RES_Y // 2:
        raise ValueError("rollup_margin_v is outside the supported frame area")
    if (
        not isinstance(font_size, int)
        or isinstance(font_size, bool)
        or not 36 <= font_size <= 80
    ):
        raise ValueError("rollup_font_size must be an integer within 36..80")
    box = ROLLUP_BOX.replace(rf"\fs{ROLLUP_FONT_SIZE}", rf"\fs{font_size}")
    rows: list[str] = []
    x = width // 2
    for para in _paragraphs(lines):
        tail = para[-1].end + profile.lead_out_s
        arrivals = [max(0.0, line.start - lead_in_s) for line in para]
        slides = [
            min(
                ROLLUP_TRANSITION_S,
                max(0.0, line.start - arrivals[i]),
                ((arrivals[i + 1] if i + 1 < len(para) else tail) - arrivals[i]) / 2,
            )
            for i, line in enumerate(para)
        ]
        for i, line in enumerate(para):

            def body_at(start: float, end: float, line=line) -> str:
                return (
                    _karaoke_text(
                        {
                            **line.__dict__,
                            "pl_text": line.text,
                            "display_start": start,
                            "display_end": end,
                        },
                        ROLLUP_LINE_CHARS,
                        1,
                    )
                    if karaoke
                    else _ass_escape(line.text)
                )

            for slot in range(slots):
                j = i + slot
                if j >= len(para):
                    break
                enters = arrivals[j]
                leaves = arrivals[j + 1] if j + 1 < len(para) else tail
                if leaves <= enters:
                    continue
                alpha = ROLLUP_TEXT_ALPHA[min(slot, len(ROLLUP_TEXT_ALPHA) - 1)]
                slide = slides[j]
                if slot == 0:
                    rows.append(
                        f"Dialogue: 0,{_ass_time(enters)},{_ass_time(leaves)},"
                        f"{line.style},,0,0,0,,"
                        f"{{\\an2{box}\\fad({round(slide * 1000)},0)"
                        f"\\move({x},{_slot_y(-1, margin_v, font_size)},{x},{_slot_y(0, margin_v, font_size)},0,"
                        f"{round(slide * 1000)})}}{body_at(enters, leaves)}"
                    )
                    continue
                y_from, y_to = (
                    _slot_y(slot - 1, margin_v, font_size),
                    _slot_y(slot, margin_v, font_size),
                )
                settled = enters + slide
                if slide > 0.005:
                    rows.append(
                        f"Dialogue: 0,{_ass_time(enters)},{_ass_time(settled)},"
                        f"{line.style},,0,0,0,,"
                        f"{{\\an2{box}\\1a{alpha}\\move({x},{y_from},{x},{y_to},0,"
                        f"{round(slide * 1000)})}}{body_at(enters, settled)}"
                    )
                if leaves > settled:
                    rows.append(
                        f"Dialogue: 0,{_ass_time(settled)},{_ass_time(leaves)},"
                        f"{line.style},,0,0,0,,"
                        f"{{\\an2{box}\\1a{alpha}\\pos({x},{y_to})}}{body_at(settled, leaves)}"
                    )
    return rows


def _caption_mask_events(
    masks: list[dict[str, Any]], width: int = PLAY_RES_X
) -> list[str]:
    """Manually specified opaque backing panels; no OCR or image inference.

    Coordinates are in the ASS canvas, 1080 high. Negative layer places the
    mask behind all subtitle glyphs. Rounded corners avoid a hard full-width
    wipe of the source frame while covering its embedded English lyric strip.
    """
    rows = []
    for mask in masks:
        box = mask.get("box", [])
        if len(box) != 4 or not all(
            isinstance(v, (int, float)) and math.isfinite(v) for v in box
        ):
            raise ValueError("caption mask needs four finite box coordinates")
        x, y, w, h = map(int, box)
        if min(x, y) < 0 or min(w, h) <= 0 or x + w > width or y + h > PLAY_RES_Y:
            raise ValueError("caption mask lies outside the video canvas")
        start, end = float(mask["start"]), float(mask["end"])
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
            raise ValueError("caption mask has an invalid time range")
        colour = _ass_color(mask.get("color", "#10151C"))
        radius = int(mask.get("radius", 12))
        if not 0 <= radius <= min(w, h) // 2:
            raise ValueError("caption mask corner radius is invalid")
        feather = mask.get("feather_top", 0)
        if (
            not isinstance(feather, int)
            or isinstance(feather, bool)
            or not 0 <= feather <= min(h // 2, 64)
        ):
            raise ValueError(
                "caption mask feather_top must be an integer within 0..min(height/2,64)"
            )
        if feather:
            if radius:
                raise ValueError("Feathered edge masks must have square corners")
            # Opacity is confined to the specified rectangle; its uppermost
            # pixels blend into the existing image, never exposing core text.
            for dy in range(feather):
                alpha = 255 - round(255 * (dy + 1) / feather)
                shape = f"m 0 0 l {w} 0 l {w} 1 l 0 1"
                rows.append(
                    f"Dialogue: -1,{_ass_time(start)},{_ass_time(end)},Speech,,0,0,0,,"
                    f"{{\\an7\\pos({x},{y + dy})\\bord0\\shad0\\1a&H{alpha:02X}&"
                    f"\\3a&HFF&\\4a&HFF&\\1c{colour}\\p1}}{shape}{{\\p0}}"
                )
            y += feather
            h -= feather
        r = radius
        shape = (
            f"m {r} 0 l {w - r} 0 b {w} 0 {w} 0 {w} {r} "
            f"l {w} {h - r} b {w} {h} {w} {h} {w - r} {h} "
            f"l {r} {h} b 0 {h} 0 {h} 0 {h - r} "
            f"l 0 {r} b 0 0 0 0 {r} 0"
        )
        rows.append(
            f"Dialogue: -1,{_ass_time(start)},{_ass_time(end)},Speech,,0,0,0,,"
            f"{{\\an7\\pos({x},{y})\\bord0\\shad0\\1a&H00&\\3a&HFF&\\4a&HFF&"
            f"\\1c{colour}\\p1}}{shape}{{\\p0}}"
        )
    return rows


def render_ass(
    translated: list[dict[str, Any]],
    out_path: Path,
    karaoke: bool = True,
    profile: CueProfile | None = None,
    onscreen: list[dict[str, Any]] | None = None,
    style: str = "block",
    slots: int = ROLLUP_SLOTS,
    highlight_color: str = DEFAULT_HIGHLIGHT_COLOR,
    rollup_lead_in_s: float = ROLLUP_LEAD_IN_S,
    rollup_margin_v: int = ROLLUP_MARGIN_V,
    rollup_font_size: int = ROLLUP_FONT_SIZE,
    caption_masks: list[dict[str, Any]] | None = None,
    width: int = PLAY_RES_X,
    font: str = CAPTION_FONT,
) -> None:
    """Render the burn-in script.

    `style` is "block" (one cue at a time) or "rollup" (lines pushed up a
    stack by the ones that follow them). `onscreen` adds the top-anchored
    translation of text visible in the frame (slides, terminals, diagrams) on
    its own layer, so it never displaces the spoken captions at the bottom.

    `width` is the canvas width for a height of 1080. It must follow the
    picture's shape: the renderer scales both axes to the picture, so a 16:9
    canvas on a square film squeezes every letter.
    """
    profile = profile or CueProfile()
    max_chars, max_lines = profile.max_line_chars, profile.max_lines
    color = _ass_color(highlight_color)
    header = HEADER_TEMPLATE.replace(_ass_color(DEFAULT_HIGHLIGHT_COLOR), color, 1)
    selected_header = (
        (header if karaoke else STATIC_HEADER_TEMPLATE)
        .replace(f"PlayResX: {PLAY_RES_X}", f"PlayResX: {width}")
        .replace("Atkinson Hyperlegible", font)
    )
    if caption_masks:
        # Match individual text boxes to the opaque panel, so the panel reads
        # as one calm surface rather than stacked black bars.
        panel_color = _ass_color(caption_masks[0].get("color", "#10151C"))
        selected_header = selected_header.replace("&H48000000", panel_color)
    rows = [selected_header]
    rows.extend(_caption_mask_events(caption_masks or [], width))
    expanded: list[dict[str, Any]] = []
    for seg in translated:
        if seg["kind"] == "speech":
            expanded.extend(_split_segments_for_lines(seg, max_chars, max_lines))
        else:
            expanded.append(seg)

    if style == "rollup":
        rows.extend(
            _rollup_events(
                _rollup_lines(translated, expanded, max_chars),
                profile,
                slots,
                karaoke,
                rollup_lead_in_s,
                rollup_margin_v,
                rollup_font_size,
                width,
            )
        )

    for seg in expanded:
        if style == "rollup" and seg["kind"] == "speech":
            continue
        start = _ass_time(seg.get("display_start", seg["start"]))
        end = _ass_time(seg.get("display_end", seg["end"]))
        if seg["kind"] == "audio_event":
            text = f"[{_ass_escape(seg['pl_text'])}]"
            rows.append(f"Dialogue: 1,{start},{end},AudioEvent,,0,0,0,,{text}")
        else:
            text = (
                _karaoke_text(seg, max_chars, max_lines)
                if karaoke
                else _static_text(seg, max_chars)
            )
            speech_style = _caption_style(seg, expanded)
            rows.append(f"Dialogue: 0,{start},{end},{speech_style},,0,0,0,,{text}")

    for rec in onscreen or []:
        rows.extend(_onscreen_events(rec, max_chars, font))

    out_path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def _onscreen_events(
    rec: dict[str, Any], max_chars: int, font: str = CAPTION_FONT
) -> list[str]:
    """A top banner, or the Polish drawn in place over the English."""
    start, end = _ass_time(rec["start"]), _ass_time(rec["end"])
    if not rec.get("box"):
        text = r"\N".join(
            _ass_escape(line) for line in _wrap(str(rec["pl_text"]), max_chars)
        )
        return [f"Dialogue: 2,{start},{end},OnScreen,,0,0,0,,{text}"]

    from .fonts import fit_box_text

    # Cover a little more than the box OCR reported: it is drawn tight to the
    # glyphs, so an unpadded patch leaves the descenders and the antialiased
    # edge of the English showing through.
    pad = ONSCREEN_MASK_PAD
    x, y = max(rec["box"][0] - pad, 0), max(rec["box"][1] - pad, 0)
    w, h = rec["box"][2] + 2 * pad, rec["box"][3] + 2 * pad
    rows = max(int(rec.get("rows") or 1), 1)
    size, lines = fit_box_text(
        str(rec["pl_text"]),
        rec["box"],
        font,
        max_size=int(rec["box"][3] / rows / ONSCREEN_LINE_SPACING),
    )
    body = r"\N".join(_ass_escape(line) for line in lines)
    align = {"left": 7, "center": 8, "right": 9}.get(rec.get("align", "left"), 7)
    text_x, text_y = rec["box"][0], rec["box"][1]
    anchor_x = {7: text_x, 8: text_x + rec["box"][2] // 2, 9: text_x + rec["box"][2]}[
        align
    ]
    return [
        # The patch of slide colour goes underneath: Polish printed straight
        # over English is unreadable no matter how it is styled.
        f"Dialogue: 1,{start},{end},OnScreen,,0,0,0,,"
        f"{{\\an7\\pos({x},{y})\\1c{rec.get('bg', '&H000000&')}\\bord0\\shad0"
        f"\\p1}}m 0 0 l {w} 0 l {w} {h} l 0 {h}{{\\p0}}",
        f"Dialogue: 2,{start},{end},OnScreen,,0,0,0,,"
        f"{{\\an{align}\\pos({anchor_x},{text_y})\\fs{size}\\bord0\\shad0"
        f"\\1c{rec.get('fg', '&HFFFFFF&')}\\3a&HFF&\\4a&HFF&\\i0}}{body}",
    ]


def _caption_style(seg: dict[str, Any], expanded: list[dict[str, Any]]) -> str:
    """Pick the ASS style: narrator neutral (white), each guest a tint.

    Semantic caption_speaker labels (splits within one audio speaker) take
    precedence when present; otherwise the audio `speaker` field drives the
    coloring, with the most-talkative speaker treated as the narrator.
    """
    semantic = sorted(
        {
            str(s.get("caption_speaker"))
            for s in expanded
            if s.get("kind") == "speech" and s.get("caption_speaker")
        }
    )
    if len(semantic) >= 2:
        speaker = seg.get("caption_speaker")
        if not speaker:
            return "Speech"
        return f"Speech{semantic.index(str(speaker)) % 7}"

    counts: dict[str, int] = {}
    for s in expanded:
        if s.get("kind") == "speech" and s.get("speaker"):
            counts[str(s["speaker"])] = counts.get(str(s["speaker"]), 0) + 1
    if len(counts) < 2:
        return "Speech"
    narrator = max(counts, key=lambda k: counts[k])
    speaker = str(seg.get("speaker") or "")
    if not speaker or speaker == narrator:
        return "Speech"
    guests = sorted(k for k in counts if k != narrator)
    return f"Speech{guests.index(speaker) % 7}"
