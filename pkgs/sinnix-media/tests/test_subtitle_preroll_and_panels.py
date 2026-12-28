import pytest
from sinnix_media.ass import _caption_mask_events, _Line, _rollup_events, render_ass
from sinnix_media.cues import CueProfile


def line(text, start, end):
    words = text.split()
    step = (end - start) / len(words)
    return _Line(
        start,
        end,
        text,
        [
            {"t": w, "s": start + i * step, "e": start + (i + 1) * step}
            for i, w in enumerate(words)
        ],
        "Speech",
    )


def test_arrival_finishes_before_first_spoken_word_without_retiming():
    source = line("Pierwsze słowo.", 2.0, 3.0)
    rows = _rollup_events([source], CueProfile(), slots=2, lead_in_s=0.30)
    first = rows[0]
    assert ",0:00:01.70," in first
    assert r"\fad(300,0)" in first
    assert r"{\k30}\h" in first
    assert source.tokens[0]["s"] == 2.0
    assert r"\move(" in first


def test_upper_slot_keeps_pending_word_unhighlighted_during_preroll():
    a = line("Raz dwa trzy cztery", 1.0, 3.0)
    b = line("Nowy wers", 3.0, 4.0)
    rows = _rollup_events([a, b], CueProfile(), slots=2, lead_in_s=0.30)
    # Previous line enters its upper slot at 2.70, before its last word ends.
    old = [r for r in rows if "cztery" in r and r.split(",")[1] == "0:00:02.70"]
    assert old and all(r"{\k" in r for r in old)
    assert all(r"\1a&H20&" in r for r in old)


def test_frame_zero_never_has_negative_start_or_delayed_fade():
    rows = _rollup_events([line("Już mówię", 0.0, 1.0)], CueProfile(), lead_in_s=0.3)
    assert ",0:00:00.00," in rows[0]
    assert r"\fad(0,0)" in rows[0]


@pytest.mark.parametrize("lead", [-1.0, 1.1, float("nan")])
def test_invalid_preroll_rejected(lead):
    with pytest.raises(ValueError):
        _rollup_events([line("Test", 1.0, 2.0)], CueProfile(), lead_in_s=lead)


def test_mask_is_opaque_on_lower_layer_and_preserves_geometry():
    rows = _caption_mask_events(
        [
            {
                "box": [32, 850, 1856, 216],
                "start": 0.0,
                "end": 10.0,
                "color": "#10151C",
                "radius": 12,
            }
        ]
    )
    assert len(rows) == 1 and rows[0].startswith("Dialogue: -1,")
    assert r"\pos(32,850)" in rows[0]
    assert r"\1a&H00&" in rows[0]
    assert r"\1c&H001C1510" in rows[0]
    assert r"\p1" in rows[0]


@pytest.mark.parametrize(
    "mask",
    [
        {"box": [-1, 0, 100, 100], "start": 0, "end": 2},
        {"box": [0, 0, 2000, 100], "start": 0, "end": 2},
        {"box": [0, 0, 100, 100], "start": 2, "end": 1},
        {"box": [0, 0, 100, 100], "start": 0, "end": 2, "color": "orange"},
        {"box": [0, 0, 100, 100], "start": 0, "end": 2, "radius": 70},
    ],
)
def test_invalid_masks_fail(mask):
    with pytest.raises(ValueError):
        _caption_mask_events([mask])


def test_render_ass_threads_masks_and_timing_options(tmp_path):
    row = line("Nowe polskie napisy.", 2.0, 4.0)
    rec = {
        **row.__dict__,
        "id": 0,
        "source_id": 0,
        "kind": "speech",
        "speaker": "speaker_0",
        "pl_text": row.text,
        "display_start": 1.7,
        "display_end": 4.3,
    }
    path = tmp_path / "caption.ass"
    render_ass(
        [rec],
        path,
        style="rollup",
        slots=2,
        rollup_lead_in_s=0.3,
        rollup_margin_v=72,
        caption_masks=[{"box": [32, 850, 1856, 216], "start": 0.0, "end": 10.0}],
    )
    s = path.read_text()
    assert "Dialogue: -1," in s
    assert "&H001C1510" in s
    assert r"\move(960,1083,960,1008" in s
    assert "Nowe" in s and "polskie" in s and "napisy." in s
