"""Tests for sinnix_media.ass — time formatting, text wrapping, ASS escaping."""

from __future__ import annotations

import pytest
from sinnix_media.ass import (
    HEADER_TEMPLATE,
    STATIC_HEADER_TEMPLATE,
    _ass_escape,
    _ass_time,
    _split_segments_for_lines,
    _static_text,
    _wrap,
    render_ass,
)
from sinnix_media.cues import CueProfile

# Wrapping is now profile-driven (was hardcoded 48). Tests exercise the default
# profile's line geometry.
MAX_LINE_CHARS = CueProfile().max_line_chars  # 52
MAX_LINES_PER_EVENT = CueProfile().max_lines  # 2


# ── _ass_time ──────────────────────────────────────────────────────────────


def test_ass_time_zero():
    assert _ass_time(0.0) == "0:00:00.00"


def test_ass_time_one_second():
    assert _ass_time(1.0) == "0:00:01.00"


def test_ass_time_one_minute():
    assert _ass_time(60.0) == "0:01:00.00"


def test_ass_time_one_hour():
    assert _ass_time(3600.0) == "1:00:00.00"


def test_ass_time_mixed():
    # 1h 2m 3.45s
    t = 3600 + 2 * 60 + 3.45
    assert _ass_time(t) == "1:02:03.45"


def test_ass_time_negative_clamped_to_zero():
    assert _ass_time(-5.0) == "0:00:00.00"


def test_ass_time_sub_second_precision():
    # 0.5 s → 0:00:00.50
    result = _ass_time(0.5)
    assert result == "0:00:00.50"


# ── _wrap ─────────────────────────────────────────────────────────────────


def test_wrap_empty_string_returns_single_empty_line():
    assert _wrap("") == [""]


def test_wrap_short_text_stays_on_one_line():
    short = "Krótki tekst."
    result = _wrap(short, max_chars=MAX_LINE_CHARS)
    assert len(result) == 1
    assert result[0] == short


def test_wrap_long_text_splits():
    # 100-char text, max 48 chars → must wrap
    text = " ".join(["słowo"] * 20)
    lines = _wrap(text, max_chars=MAX_LINE_CHARS)
    assert len(lines) > 1
    for line in lines:
        assert len(line) <= MAX_LINE_CHARS


def test_wrap_single_very_long_word_stays_on_one_line():
    """A word longer than max_chars cannot be split — stays as a single line."""
    word = "a" * (MAX_LINE_CHARS + 10)
    lines = _wrap(word, max_chars=MAX_LINE_CHARS)
    assert lines == [word]


def test_wrap_preserves_all_words():
    text = "Alpha Beta Gamma Delta Epsilon Zeta Eta Theta"
    lines = _wrap(text, max_chars=20)
    reconstructed = " ".join(lines)
    assert reconstructed == text


def test_wrap_custom_max_chars():
    text = "One two three four five six"
    lines = _wrap(text, max_chars=10)
    for line in lines:
        assert len(line) <= 10 or " " not in line  # single long word is allowed


# ── _ass_escape ────────────────────────────────────────────────────────────


def test_ass_escape_backslash():
    assert _ass_escape("a\\b") == "a\\\\b"


def test_ass_escape_braces():
    assert _ass_escape("{tag}") == "\\{tag\\}"


def test_ass_escape_plain_text_unchanged():
    t = "Zwykły tekst bez specjalnych znaków."
    assert _ass_escape(t) == t


def test_ass_escape_vtt_arrows_not_touched():
    # '<' and '>' are not ASS special chars
    assert _ass_escape("a < b > c") == "a < b > c"


def test_static_ass_preserves_composed_line_break():
    seg = {"pl_text": "Pierwsza linia\nDruga linia"}
    assert _static_text(seg, 46) == r"Pierwsza linia\NDruga linia"


def test_static_style_uses_large_wide_translucent_readability_box():
    speech = next(
        line
        for line in STATIC_HEADER_TEMPLATE.splitlines()
        if line.startswith("Style: Speech,")
    )
    fields = speech.split(",")
    assert fields[1:4] == ["Atkinson Hyperlegible", "66", "&H00FFFFFF"]
    assert fields[5] == "&H48000000"
    assert fields[15:18] == ["3", "6", "0"]
    assert fields[19:22] == ["40", "40", "70"]


def test_static_header_defines_every_diarized_speaker_style():
    """Every style emitted by speaker coloring must retain the readable box."""
    for index in range(7):
        assert f"Style: Speech{index}," in STATIC_HEADER_TEMPLATE


def test_karaoke_style_uses_visible_highlight_and_dim_base_text():
    speech = next(
        line
        for line in HEADER_TEMPLATE.splitlines()
        if line.startswith("Style: Speech,")
    )
    fields = speech.split(",")
    assert fields[3] == "&H00FAA560"
    assert fields[4] == "&H00D8D8D8"


# ── _split_segments_for_lines ──────────────────────────────────────────────


def _seg_with_tokens(text: str, n_tokens: int | None = None) -> dict:
    """Build a minimal segment dict with synthetic token timings."""
    words = text.split()
    n = n_tokens if n_tokens is not None else len(words)
    tokens = [{"t": w, "s": float(i), "e": float(i + 0.9)} for i, w in enumerate(words)]
    return {
        "id": 0,
        "kind": "speech",
        "start": 0.0,
        "end": float(len(words)),
        "speaker": "speaker_0",
        "pl_text": text,
        "tokens": tokens[:n],
        "display_start": 0.0,
        "display_end": float(len(words) + 2),
    }


def test_short_segment_not_split():
    seg = _seg_with_tokens("Krótka linia bez problemów.")
    result = _split_segments_for_lines(seg, MAX_LINE_CHARS, MAX_LINES_PER_EVENT)
    assert len(result) == 1
    assert result[0] is seg


def test_long_segment_split_into_multiple():
    # ~100 chars → definitely > MAX_LINE_CHARS * MAX_LINES_PER_EVENT
    text = " ".join(["słowodługie"] * 12)
    seg = _seg_with_tokens(text)
    result = _split_segments_for_lines(seg, MAX_LINE_CHARS, MAX_LINES_PER_EVENT)
    assert len(result) > 1


def test_split_preserves_token_timing_order():
    text = " ".join([f"w{i}" for i in range(20)])
    seg = _seg_with_tokens(text)
    result = _split_segments_for_lines(seg, MAX_LINE_CHARS, MAX_LINES_PER_EVENT)
    if len(result) > 1:
        for sub in result:
            # Each sub-segment's tokens must be sorted by start time.
            times = [t["s"] for t in sub["tokens"]]
            assert times == sorted(times)


def test_split_no_tokens_returns_single():
    """Without tokens, can't meaningfully split — return original."""
    text = " ".join(["x"] * 30)
    seg = {
        "id": 0,
        "kind": "speech",
        "start": 0.0,
        "end": 30.0,
        "speaker": "speaker_0",
        "pl_text": text,
        "tokens": [],
        "display_start": 0.0,
        "display_end": 32.0,
    }
    result = _split_segments_for_lines(seg, MAX_LINE_CHARS, MAX_LINES_PER_EVENT)
    assert len(result) == 1


def test_split_subsegments_within_parent_display_window():
    text = " ".join(["słowo"] * 20)
    seg = _seg_with_tokens(text)
    result = _split_segments_for_lines(seg, MAX_LINE_CHARS, MAX_LINES_PER_EVENT)
    for sub in result:
        assert sub["display_start"] >= seg["display_start"] - 0.01
        assert sub["display_end"] <= seg["display_end"] + 0.01


def test_render_ass_uses_caption_speaker_styles(tmp_path):
    out = tmp_path / "subs.ass"
    render_ass(
        [
            {
                "id": 0,
                "kind": "speech",
                "start": 0.0,
                "end": 1.0,
                "display_start": 0.0,
                "display_end": 1.0,
                "speaker": "speaker_0",
                "caption_speaker": "semantic_A",
                "pl_text": "Pierwsza.",
                "tokens": [],
            },
            {
                "id": 1,
                "kind": "speech",
                "start": 1.0,
                "end": 2.0,
                "display_start": 1.0,
                "display_end": 2.0,
                "speaker": "speaker_0",
                "caption_speaker": "semantic_B",
                "pl_text": "Druga.",
                "tokens": [],
            },
        ],
        out,
        karaoke=False,
    )
    text = out.read_text(encoding="utf-8")
    assert "Style: Speech0" in text
    assert "Dialogue: 0,0:00:00.00,0:00:01.00,Speech0" in text
    assert "Dialogue: 0,0:00:01.00,0:00:02.00,Speech1" in text


# ── F: VTT-fits ⇒ ASS-fits (the 48-vs-56 wrap bug must not recur) ───────────


@pytest.mark.parametrize("level", ["standard", "easy", "very-easy"])
def test_ass_wrap_matches_profile_line_width(level):
    from sinnix_media.cues import READING_LEVEL_PROFILES

    profile = READING_LEVEL_PROFILES[level]
    # A line composed to exactly fit one VTT line must wrap to a single ASS line
    # too — they now share profile.max_line_chars instead of ass hardcoding 48.
    text = "x" * profile.max_line_chars
    assert _wrap(text, max_chars=profile.max_line_chars) == [text]
    # And one char over the budget wraps in both (here: a long word can't split,
    # but two words at the boundary must).
    words = ("a" * (profile.max_line_chars - 3)) + " bb"
    ass_lines = _wrap(words, max_chars=profile.max_line_chars)
    assert all(len(line) <= profile.max_line_chars for line in ass_lines)


def test_audio_speaker_coloring_narrator_neutral_guests_tinted(tmp_path):
    """Multi-speaker jobs color by audio speaker: most-talkative = white
    narrator style, each guest a distinct tinted style."""
    from sinnix_media.ass import render_ass

    translated = [
        {
            "id": 0,
            "kind": "speech",
            "start": 0.0,
            "end": 1.0,
            "speaker": "speaker_1",
            "pl_text": "Raz.",
            "tokens": [{"t": "Raz.", "s": 0.0, "e": 1.0}],
        },
        {
            "id": 1,
            "kind": "speech",
            "start": 1.0,
            "end": 2.0,
            "speaker": "speaker_1",
            "pl_text": "Dwa.",
            "tokens": [{"t": "Dwa.", "s": 1.0, "e": 2.0}],
        },
        {
            "id": 2,
            "kind": "speech",
            "start": 2.0,
            "end": 3.0,
            "speaker": "speaker_5",
            "pl_text": "Trzy.",
            "tokens": [{"t": "Trzy.", "s": 2.0, "e": 3.0}],
        },
    ]
    out = tmp_path / "t.ass"
    render_ass(translated, out)
    lines = [
        row for row in out.read_text().splitlines() if row.startswith("Dialogue: 0")
    ]
    assert ",Speech," in lines[0] and ",Speech," in lines[1]  # narrator neutral
    assert ",Speech0," in lines[2]  # guest tinted


def test_karaoke_uses_discrete_word_flip(tmp_path):
    """Operator preference: discrete \\k whole-word flips, not \\kf sweep."""
    from sinnix_media.ass import _karaoke_text

    seg = {
        "pl_text": "Ala ma",
        "display_start": 0.0,
        "tokens": [{"t": "Ala", "s": 0.0, "e": 0.5}, {"t": "ma", "s": 0.5, "e": 1.0}],
    }
    body = _karaoke_text(seg, 40, 2)
    assert "\\k" in body and "\\kf" not in body


def test_karaoke_aligns_lead_in_and_inter_word_pauses():
    from sinnix_media.ass import _karaoke_text

    seg = {
        "pl_text": "Ala ma",
        "display_start": 0.0,
        "display_end": 1.2,
        "tokens": [
            {"t": "Ala", "s": 0.25, "e": 0.5},
            {"t": "ma", "s": 0.75, "e": 1.0},
        ],
    }
    body = _karaoke_text(seg, 40, 2)
    assert r"{\alpha&HFF&}{\k25}\h{\alpha&H00&}" in body
    assert r"{\k50}Ala" in body
    assert r"{\k45}ma" in body


# ── roll-up style ──────────────────────────────────────────────────────────


def _roll_cue(start: float, end: float, words: list[str], speaker: str = "s0") -> dict:
    step = (end - start) / max(len(words), 1)
    return {
        "kind": "speech",
        "start": start,
        "end": end,
        "display_start": start,
        "display_end": end,
        "speaker": speaker,
        "caption_speaker": None,
        "pl_text": " ".join(words),
        "segment_ids": [0],
        "tokens": [
            {"t": w, "s": start + i * step, "e": start + (i + 1) * step}
            for i, w in enumerate(words)
        ],
    }


def _long(word):
    """A cue whose text fills a roll-up line on its own."""
    return [word] * 6


def test_rollup_keeps_a_line_on_screen_while_later_lines_arrive(tmp_path):
    """The point of the stack: a line outlives its own speech window."""
    cues = [
        _roll_cue(0.0, 2.0, ["pierwsza"] + _long("wypelniacz")),
        _roll_cue(2.0, 4.0, _long("drugie")),
        _roll_cue(4.0, 6.0, _long("trzecie")),
    ]
    out = tmp_path / "roll.ass"
    render_ass(cues, out, style="rollup")
    body = out.read_text(encoding="utf-8")
    first_line_events = [
        row
        for row in body.splitlines()
        if row.startswith("Dialogue") and "pierwsza" in row
    ]
    # One karaoke event in the bottom slot plus a slide + settle for each slot
    # it is pushed up into.
    assert len(first_line_events) > 1
    assert any("\\move(" in row for row in first_line_events)


def test_rollup_never_stacks_more_than_the_slot_count(tmp_path):
    cues = [_roll_cue(i * 2.0, i * 2.0 + 2.0, _long(f"linia{i}")) for i in range(8)]
    out = tmp_path / "roll.ass"
    render_ass(cues, out, style="rollup")
    events = []
    for row in out.read_text(encoding="utf-8").splitlines():
        if not row.startswith("Dialogue"):
            continue
        parts = row.split(",", 9)
        events.append((_secs(parts[1]), _secs(parts[2]), parts[9]))
    for probe in (3.0, 7.0, 11.0, 15.0):
        live = [e for e in events if e[0] <= probe < e[1]]
        assert len(live) <= 3, (probe, live)


def test_rollup_flushes_the_stack_after_a_long_pause(tmp_path):
    cues = [
        _roll_cue(0.0, 2.0, ["przed", "przerwą"]),
        _roll_cue(20.0, 22.0, ["po", "przerwie"]),
    ]  # a 18s gap: neither joined into one line nor kept in the stack
    out = tmp_path / "roll.ass"
    render_ass(cues, out, style="rollup")
    rows = [
        r
        for r in out.read_text(encoding="utf-8").splitlines()
        if r.startswith("Dialogue") and "przerwą" in r
    ]
    latest = max(_secs(r.split(",", 9)[2]) for r in rows)
    assert latest < 20.0


def test_block_style_is_untouched_by_the_rollup_path(tmp_path):
    cues = [_roll_cue(0.0, 2.0, ["jedna", "linia"])]
    block, roll = tmp_path / "b.ass", tmp_path / "r.ass"
    render_ass(cues, block)
    render_ass(cues, roll, style="rollup")
    assert "\\move(" not in block.read_text(encoding="utf-8")
    assert "\\pos(" not in block.read_text(encoding="utf-8")


def _secs(stamp: str) -> float:
    h, m, s = stamp.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def test_rollup_cuts_lines_across_cue_boundaries():
    """A cue's short tail joins the next cue's text instead of being a stub."""
    from sinnix_media.ass import _rollup_lines

    cues = [
        _roll_cue(
            0.0,
            4.0,
            "wziął jakąś podatność pamięci i wyciągnął z niej "
            "dowolny odczyt lub zapis".split(),
        ),
        _roll_cue(4.0, 4.6, ["jakiegoś", "pliku."]),
    ]
    lines = _rollup_lines(cues, cues)
    assert all(len(line.text) > 20 for line in lines), [row.text for row in lines]


def test_rollup_does_not_join_across_a_pause():
    from sinnix_media.ass import _rollup_lines

    cues = [
        _roll_cue(0.0, 2.0, ["pierwsze", "zdanie."]),
        _roll_cue(9.0, 11.0, ["drugie", "zdanie."]),
    ]
    lines = _rollup_lines(cues, cues)
    assert len(lines) == 2


def test_rollup_does_not_join_across_speakers():
    from sinnix_media.ass import _rollup_lines

    cues = [
        _roll_cue(0.0, 2.0, ["mówi", "pierwszy."], speaker="s0"),
        _roll_cue(2.1, 4.0, ["mówi", "drugi."], speaker="s1"),
    ]
    lines = _rollup_lines(cues, cues)
    assert len(lines) == 2
