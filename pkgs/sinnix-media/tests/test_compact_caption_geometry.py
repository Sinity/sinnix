from copy import deepcopy

import pytest
from sinnix_media.ass import (
    _caption_mask_events,
    _Line,
    _rollup_events,
    _slot_y,
)
from sinnix_media.cues import CueProfile


def sample():
    return _Line(
        2.0,
        4.0,
        "Czytelny polski tekst.",
        [
            {"t": "Czytelny", "s": 2.0, "e": 2.5},
            {"t": "polski", "s": 2.5, "e": 3.0},
            {"t": "tekst.", "s": 3.0, "e": 4.0},
        ],
        "Speech",
    )


def test_default_geometry_does_not_change():
    line = sample()
    assert _rollup_events([line], CueProfile()) == _rollup_events(
        [line], CueProfile(), font_size=56
    )
    assert _slot_y(1) == 1080 - 65 - round(56 * 1.34)


def test_compact_two_line_geometry_keeps_word_clocks():
    line = sample()
    original = deepcopy(line.tokens)
    rows = _rollup_events(
        [line], CueProfile(), slots=2, lead_in_s=0.30, margin_v=10, font_size=48
    )
    assert all(r"\fs48" in row for row in rows)
    assert _slot_y(0, 10, 48) == 1070 and _slot_y(1, 10, 48) == 1006
    assert ",0:00:01.70," in rows[0] and r"{\k30}\h" in rows[0]
    assert line.tokens == original


@pytest.mark.parametrize("size", [0, 35, 81, 48.5, True, float("nan")])
def test_invalid_font_size_fails(size):
    with pytest.raises(ValueError):
        _rollup_events([sample()], CueProfile(), font_size=size)


def test_feather_is_bounded_and_has_an_opaque_core():
    rows = _caption_mask_events(
        [
            {
                "box": [0, 950, 1920, 130],
                "start": 8.2,
                "end": 229,
                "radius": 0,
                "feather_top": 16,
            }
        ]
    )
    assert len(rows) == 17
    assert r"\pos(0,950)" in rows[0] and r"\1a&HEF&" in rows[0]
    assert r"\pos(0,966)" in rows[-1] and r"\1a&H00&" in rows[-1]
    assert all("{{" not in row and "}}" not in row for row in rows)
    assert all(row.startswith("Dialogue: -1,0:00:08.20,0:03:49.00,") for row in rows)


@pytest.mark.parametrize("value", [-1, 65, 130, 1.5, True])
def test_invalid_feather_fails(value):
    with pytest.raises(ValueError):
        _caption_mask_events(
            [
                {
                    "box": [0, 950, 1920, 130],
                    "start": 0,
                    "end": 1,
                    "radius": 0,
                    "feather_top": value,
                }
            ]
        )


def test_round_corner_feather_combination_is_not_silently_misrendered():
    with pytest.raises(ValueError):
        _caption_mask_events(
            [
                {
                    "box": [0, 950, 1920, 130],
                    "start": 0,
                    "end": 1,
                    "radius": 5,
                    "feather_top": 16,
                }
            ]
        )
