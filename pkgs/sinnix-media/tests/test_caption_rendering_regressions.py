"""Subtitle-only rendering regressions; no network, GPU or model downloads."""

import re

import pytest
from sinnix_media.ass import _ass_color, _ass_time, _karaoke_text, render_ass


@pytest.mark.parametrize(
    "value,expected",
    [
        (59.999, "0:01:00.00"),
        (3599.999, "1:00:00.00"),
        (35999.999, "10:00:00.00"),
        (-0.01, "0:00:00.00"),
    ],
)
def test_ass_clock_carries_rounded_centiseconds(value, expected):
    assert _ass_time(value) == expected


@pytest.mark.parametrize("bad", ["blue", "#123", "123456", "#12345678", "#gggggg"])
def test_highlight_color_rejects_invalid_values(bad):
    with pytest.raises(ValueError):
        _ass_color(bad)


def cue_record():
    return {
        "id": 0,
        "kind": "speech",
        "start": 0.0,
        "end": 2.0,
        "display_start": 0.0,
        "display_end": 2.0,
        "speaker": "speaker_0",
        "pl_text": "Żółć działa.",
        "tokens": [
            {"t": "Żółć", "s": 0.2, "e": 0.6},
            {"t": "działa.", "s": 0.6, "e": 2.0},
        ],
    }


def test_blue_default_and_custom_highlight(tmp_path):
    out = tmp_path / "subs.ass"
    render_ass([cue_record()], out, style="rollup")
    header = next(
        row for row in out.read_text().splitlines() if row.startswith("Style: Speech,")
    )
    assert header.split(",")[3] == "&H00FAA560"
    render_ass([cue_record()], out, style="rollup", highlight_color="#7DB7FF")
    header = next(
        row for row in out.read_text().splitlines() if row.startswith("Style: Speech,")
    )
    assert header.split(",")[3] == "&H00FFB77D"


def test_rollup_respects_karaoke_off(tmp_path):
    out = tmp_path / "subs.ass"
    render_ass([cue_record()], out, style="rollup", karaoke=False)
    body = out.read_text()
    assert r"{\k" not in body
    assert "Żółć działa." in body


def test_single_line_rollup_never_inserts_a_wrap():
    words = ["przykładowe"] * 6
    seg = {
        "pl_text": " ".join(words),
        "tokens": [{"t": w, "s": i, "e": i + 1} for i, w in enumerate(words)],
    }
    assert r"\N" not in _karaoke_text(seg, 60, 1)
    assert r"\N" in _karaoke_text(seg, 60, 2)


def test_karaoke_wrap_counts_spaces_but_not_invisible_lead():
    seg = {
        "pl_text": "Ala ma kota",
        "display_start": 0.0,
        "display_end": 3.0,
        "tokens": [
            {"t": "Ala", "s": 0.25, "e": 1.0},
            {"t": "ma", "s": 1.0, "e": 2.0},
            {"t": "kota", "s": 2.0, "e": 3.0},
        ],
    }
    body = _karaoke_text(seg, 6, 2)
    assert r"\k75}Ala {\k100}ma\N{\k100}kota" in body


def test_word_rounding_does_not_accumulate_or_force_50ms():
    tokens = [{"t": str(i), "s": i * 0.034, "e": (i + 1) * 0.034} for i in range(25)]
    body = _karaoke_text(
        {"pl_text": " ".join(t["t"] for t in tokens), "tokens": tokens}, 100, 1
    )
    durations = list(map(int, re.findall(r"\{\\k(\d+)\}", body)))
    assert len(durations) == len(tokens)
    for i, t in enumerate(tokens):
        assert sum(durations[:i]) == round(t["s"] * 100)
