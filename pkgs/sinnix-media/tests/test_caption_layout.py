from __future__ import annotations

from copy import deepcopy

import pytest
from sinnix_media.ass import _rollup_lines, render_ass
from sinnix_media.caption_layout import apply_line_plan, planned_lines
from sinnix_media.captions import _ass_records
from sinnix_media.cues import CueProfile, compose_cues


def records():
    text = [
        "Tysiące agentów AI zostaje od siebie odizolowanych.",
        "Mają jasno określony cel.",
    ]
    out = []
    clock = 0.0
    for i, sentence in enumerate(text):
        toks = []
        for word in sentence.split():
            toks.append({"t": word, "s": clock, "e": clock + 0.25})
            clock += 0.3
        out.append(
            {
                "id": i,
                "source_id": i,
                "kind": "speech",
                "start": toks[0]["s"],
                "end": toks[-1]["e"],
                "speaker": "speaker_0",
                "caption_speaker": None,
                "pl_text": sentence,
                "tokens": toks,
            }
        )
    return out


def test_authored_breaks_survive_cue_composition_and_rollup(tmp_path):
    original = records()
    before = deepcopy(original)
    texts = [r["pl_text"] for r in original]
    revised = apply_line_plan(original, texts)
    assert original == before
    cues, _ = compose_cues(revised, CueProfile(max_line_chars=60))
    paced = _ass_records(cues)
    lines = _rollup_lines(paced, paced)
    assert [row.text for row in lines] == texts
    assert [t["s"] for row in lines for t in row.tokens] == [
        t["s"] for r in original for t in r["tokens"]
    ]
    path = tmp_path / "test.ass"
    render_ass(paced, path, style="rollup", highlight_color="#FFB454")
    assert "&H0054B4FF" in path.read_text()
    assert all(
        r"\N" not in line
        for line in path.read_text().splitlines()
        if line.startswith("Dialogue")
    )


@pytest.mark.parametrize(
    "bad",
    [
        ["Tysiące agentów AI."],
        ["Zmiana znaczenia."],
        [""],
        ["x" * 68],
        [
            "Mają jasno określony cel.",
            "Tysiące agentów AI zostaje od siebie odizolowanych.",
        ],
    ],
)
def test_plan_rejects_omitted_changed_empty_wide_and_reordered_words(bad):
    with pytest.raises(ValueError):
        apply_line_plan(records(), bad)


def test_line_can_cross_source_segment_boundary_without_changing_words():
    rec = records()
    text = " ".join(r["pl_text"] for r in rec)
    parts = text.split(" od ")
    plan = [parts[0], "od " + parts[1]]
    fixed = apply_line_plan(rec, plan)
    assert [row.text for row in planned_lines(fixed)] == plan
    assert planned_lines(fixed)[1].segment_ids == [0, 1]


def test_plan_may_not_cross_speakers():
    rec = records()
    rec[1]["speaker"] = "guest"
    plan = [
        "Tysiące agentów AI zostaje",
        "od siebie odizolowanych. Mają jasno określony cel.",
    ]
    with pytest.raises(ValueError, match="speaker"):
        apply_line_plan(rec, plan)


def test_partial_metadata_and_untimed_speech_fail_not_drop_words():
    rec = apply_line_plan(records(), [r["pl_text"] for r in records()])
    del rec[1]["tokens"][0]["caption_line"]
    with pytest.raises(ValueError, match="metadata"):
        planned_lines(rec)
    rec = records()
    rec[0]["tokens"] = []
    with pytest.raises(ValueError, match="timed"):
        apply_line_plan(rec, [r["pl_text"] for r in rec])


def test_source_short_fragments_do_not_become_independent_captions():
    rec = records()
    first = rec[0]
    tokens = first["tokens"]
    cut = len(tokens) - 1
    rec = [
        {
            **first,
            "pl_text": " ".join(t["t"] for t in tokens[:cut]),
            "tokens": tokens[:cut],
        },
        {
            **first,
            "id": 2,
            "source_id": 2,
            "start": tokens[cut]["s"],
            "pl_text": tokens[cut]["t"],
            "tokens": tokens[cut:],
        },
        rec[1],
    ]
    plan = [
        "Tysiące agentów AI zostaje od siebie odizolowanych.",
        "Mają jasno określony cel.",
    ]
    fixed = apply_line_plan(rec, plan)
    cues, _ = compose_cues(fixed, CueProfile(max_line_chars=60))
    assert [c.text for c in cues] == plan
    assert all(a.end <= b.start for a, b in zip(cues, cues[1:], strict=False))


def test_line_identity_roundtrip_and_backwards_ids():
    fixed = apply_line_plan(records(), [r["pl_text"] for r in records()])
    fixed[1]["tokens"][-1]["caption_line"] = 0
    with pytest.raises(ValueError, match="backwards"):
        planned_lines(fixed)
