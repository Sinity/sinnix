from __future__ import annotations

from pathlib import Path

import pytest
from sinnix_media.cues import (
    READING_LEVEL_PROFILES,
    Cue,
    CueProfile,
    _srt_time,
    _token_chunks,
    _wrap_text,
    compose_cues,
    parse_vtt,
    write_srt,
    write_vtt,
)
from sinnix_media.cues import compose_cues as _compose_cues


def _seg(
    sid: int,
    start: float,
    end: float,
    text: str,
    speaker: str = "speaker_0",
    tokens=None,
):
    return {
        "id": sid,
        "kind": "speech",
        "start": start,
        "end": end,
        "speaker": speaker,
        "pl_text": text,
        "tokens": tokens or [],
    }


def test_cue_roundtrip_through_json():
    cue = Cue(start=1.0, end=2.0, text="cześć", segment_ids=[1], speaker="speaker_2")
    assert Cue.from_json(cue.to_json()) == cue


def test_merge_never_crosses_speakers():
    translated = [
        _seg(0, 0.0, 1.0, "Pierwsza.", speaker="A"),
        _seg(1, 1.1, 2.0, "Druga.", speaker="B"),
    ]
    cues, _ = compose_cues(translated)
    # Two speakers → never merged.
    assert len(cues) == 2
    assert cues[0].speaker == "A"
    assert cues[1].speaker == "B"


def test_merge_never_crosses_caption_speakers():
    translated = [
        _seg(0, 0.0, 1.0, "Pierwsza.", speaker="A") | {"caption_speaker": "semantic_A"},
        _seg(1, 1.1, 2.0, "Druga.", speaker="A") | {"caption_speaker": "semantic_B"},
    ]
    cues, _ = compose_cues(translated)
    assert len(cues) == 2
    assert cues[0].caption_speaker == "semantic_A"
    assert cues[1].caption_speaker == "semantic_B"


def test_merge_same_speaker_short_gap():
    translated = [
        _seg(0, 0.0, 1.0, "Pierwsza."),
        _seg(1, 1.2, 2.0, "Druga."),
    ]
    cues, _ = compose_cues(translated)
    assert len(cues) == 1
    assert cues[0].segment_ids == [0, 1]


def test_close_turns_do_not_overlap_to_preserve_min_dwell():
    translated = [
        _seg(0, 10.00, 10.10, "Czemu?", speaker="A")
        | {"caption_speaker": "semantic_A"},
        _seg(1, 10.42, 11.00, "Bo tak.", speaker="A")
        | {"caption_speaker": "semantic_B"},
    ]
    cues, _ = compose_cues(translated)
    assert cues[0].end <= cues[1].start - 0.049


def test_lead_in_does_not_cut_off_previous_continuous_speech():
    translated = [
        _seg(
            0,
            0.0,
            2.0,
            "Pierwsza wypowiedź.",
            tokens=[
                {"t": "Pierwsza", "s": 0.0, "e": 1.0},
                {"t": "wypowiedź.", "s": 1.0, "e": 2.0},
            ],
        ),
        _seg(
            1,
            2.1,
            4.0,
            "Druga wypowiedź.",
            speaker="speaker_1",
            tokens=[
                {"t": "Druga", "s": 2.1, "e": 3.0},
                {"t": "wypowiedź.", "s": 3.0, "e": 4.0},
            ],
        ),
    ]
    cues, _ = compose_cues(translated)
    assert cues[0].end == pytest.approx(2.0)
    assert cues[1].start >= 2.0


def test_reading_level_lowers_cps_thresholds():
    assert (
        READING_LEVEL_PROFILES["very-easy"].target_cps
        < READING_LEVEL_PROFILES["standard"].target_cps
    )
    assert (
        READING_LEVEL_PROFILES["easy"].max_line_chars
        < READING_LEVEL_PROFILES["standard"].max_line_chars
    )


def test_two_line_wrap_is_balanced_and_within_geometry():
    profile = CueProfile(max_line_chars=30, max_lines=2)
    wrapped = _wrap_text(
        "To zdanie tworzy dwie podobnie długie i czytelne linie.",
        profile,
    )
    lines = wrapped.splitlines()
    assert len(lines) == 2
    assert all(len(line) <= 30 for line in lines)
    assert abs(len(lines[0]) - len(lines[1])) <= 8


def test_parse_vtt_basic(tmp_path: Path):
    path = tmp_path / "t.vtt"
    path.write_text(
        "WEBVTT\n\n"
        "00:00:01.000 --> 00:00:03.000\n"
        "Pierwsza linia.\n"
        "\n"
        "00:00:03.500 --> 00:00:05.000\n"
        "Druga linia.\n"
    )
    cues = parse_vtt(path)
    assert len(cues) == 2
    assert cues[0].text == "Pierwsza linia."
    assert cues[0].start == 1.0
    assert cues[1].end == 5.0


def test_parse_srt_works_too(tmp_path: Path):
    path = tmp_path / "t.srt"
    path.write_text(
        "1\n"
        "00:00:01,000 --> 00:00:03,000\n"
        "First.\n"
        "\n"
        "2\n"
        "00:00:03,500 --> 00:00:05,000\n"
        "Second.\n"
    )
    cues = parse_vtt(path)
    assert len(cues) == 2
    assert cues[0].text == "First."


def test_audio_event_timing_uses_profile():
    """event_lead_in_s and event_lead_out_s from CueProfile must control audio-event cue windows."""
    import pytest

    profile = CueProfile(
        event_lead_in_s=0.3, event_lead_out_s=0.9, event_min_duration_s=2.0
    )
    translated = [
        {
            "id": 0,
            "kind": "audio_event",
            "start": 1.0,
            "end": 1.5,
            "speaker": "speaker_0",
            "pl_text": "brawa",
            "tokens": [],
        }
    ]
    cues, _ = compose_cues(translated, profile)
    assert len(cues) == 1
    assert cues[0].start == pytest.approx(1.0 - 0.3)
    assert cues[0].end >= cues[0].start + 2.0


def test_audio_event_default_profile_unchanged():
    """Default CueProfile still produces the same audio-event timing as before the refactor."""
    import pytest

    translated = [
        {
            "id": 0,
            "kind": "audio_event",
            "start": 2.0,
            "end": 2.5,
            "speaker": "speaker_0",
            "pl_text": "muzyka",
            "tokens": [],
        }
    ]
    cues, _ = compose_cues(translated)
    assert cues[0].start == pytest.approx(2.0 - CueProfile().event_lead_in_s)
    assert cues[0].end >= cues[0].start + CueProfile().event_min_duration_s


def test_vtt_roundtrip(tmp_path: Path):
    cues = [Cue(start=0.0, end=2.0, text="A < B --> C", segment_ids=[1])]
    out = tmp_path / "x.vtt"
    write_vtt(cues, out)
    text = out.read_text(encoding="utf-8")
    assert "A &lt; B --&gt; C" in text
    assert text.startswith("WEBVTT\n")


def test_colored_vtt_uses_webvtt_classes(tmp_path: Path):
    cues = [
        Cue(0.0, 1.0, "Pierwsza.", [0], caption_speaker="semantic_A"),
        Cue(1.0, 2.0, "Druga.", [1], caption_speaker="semantic_B"),
    ]
    out = tmp_path / "colored.vtt"
    write_vtt(cues, out, color_speakers=True)
    text = out.read_text(encoding="utf-8")
    assert "::cue(.spk0)" in text
    assert "<c.spk0>Pierwsza.</c>" in text
    assert "<c.spk1>Druga.</c>" in text


# ── input timing validation ──────────────────────────


def test_nonpositive_duration_segment_flagged():
    # A start>=end segment must produce an explicit timing warning, not a
    # meaningless 10000-CPS readability warning from the 0.001s clamp.
    translated = [
        {
            "id": 7,
            "kind": "speech",
            "start": 5.0,
            "end": 5.0,  # zero duration
            "speaker": "s",
            "pl_text": "Tekst",
            "tokens": [],
        }
    ]
    _, warnings = _compose_cues(translated)
    assert any("non-positive duration" in w and "7" in w for w in warnings)


def test_token_end_before_start_flagged():
    translated = [
        {
            "id": 3,
            "kind": "speech",
            "start": 0.0,
            "end": 3.0,
            "speaker": "s",
            "pl_text": "a b",
            "tokens": [{"t": "a", "s": 1.0, "e": 0.5}],
        }
    ]
    _, warnings = _compose_cues(translated)
    assert any("end < start" in w for w in warnings)


# ── J: SRT export ───────────────────────────────────────────────────────────


def test_srt_time_uses_comma_decimal():
    assert _srt_time(3661.5) == "01:01:01,500"
    assert _srt_time(-1.0) == "00:00:00,000"


def test_write_srt_indices_and_roundtrip(tmp_path: Path):
    cues = [
        Cue(start=1.0, end=2.0, text="Pierwsza.", segment_ids=[0]),
        Cue(start=3.5, end=5.0, text="Druga.", segment_ids=[1]),
    ]
    out = tmp_path / "x.srt"
    write_srt(cues, out)
    body = out.read_text(encoding="utf-8")
    assert body.startswith("1\n")
    assert "00:00:01,000 --> 00:00:02,000" in body
    # parse_vtt also reads SRT → round-trips text + timing.
    back = parse_vtt(out)
    assert [c.text for c in back] == ["Pierwsza.", "Druga."]
    assert back[1].end == 5.0


# ── balanced chunking ──────────────────────────────────────────────────────


def _even_tokens(words: list[str], step: float = 0.4) -> list[dict]:
    return [{"t": w, "s": i * step, "e": (i + 1) * step} for i, w in enumerate(words)]


def test_token_chunks_leaves_no_orphan_tail():
    """Greedy filling used to strand the overflow word in a cue of its own."""
    words = ["dziewiec"] * 15 + ["ogon."]
    chunks = _token_chunks(_even_tokens(words), 52)
    assert len(chunks) >= 2
    sizes = [len(" ".join(t["t"] for t in c)) for c in chunks]
    assert min(sizes) > 0.4 * max(sizes), sizes


def test_token_chunks_prefer_sentence_boundaries():
    tokens = _even_tokens(
        "Pierwsze zdanie konczy sie tutaj. Drugie zdanie zaczyna sie w tym miejscu.".split()
    )
    chunks = _token_chunks(tokens, 40)
    assert " ".join(t["t"] for t in chunks[0]).endswith("tutaj.")


def test_token_chunks_respects_the_char_budget():
    tokens = _even_tokens(["slowo"] * 40)
    for chunk in _token_chunks(tokens, 30):
        assert len(" ".join(t["t"] for t in chunk)) <= 30


def test_token_chunks_refuses_a_stub_line():
    """A two-word line next to a full one is the thing the floor exists for."""
    words = (
        "Modele frontierowe naprawdę lubią oszukiwać podczas treningu, "
        "bo działa na nie presja."
    ).split()
    chunks = _token_chunks(_even_tokens(words), 52)
    sizes = [len(" ".join(t["t"] for t in c)) for c in chunks]
    assert len(chunks) > 1
    assert min(sizes) >= 0.55 * (sum(sizes) / len(sizes)), sizes


def test_token_chunks_may_run_slightly_over_to_avoid_a_stub():
    tokens = _even_tokens(["dziesiec123"] * 5)  # 55 chars, would strand a tail
    chunks = _token_chunks(tokens, 52)
    assert len(chunks) == 2
    sizes = [len(" ".join(t["t"] for t in c)) for c in chunks]
    assert min(sizes) >= 20, sizes


def test_a_short_record_still_gets_its_own_single_line():
    chunks = _token_chunks(_even_tokens(["Utknęliśmy."]), 52)
    assert len(chunks) == 1


def test_a_real_pause_keeps_sentences_in_separate_cues():
    def segment(number, start, text):
        return {
            "id": number,
            "kind": "speech",
            "start": start,
            "end": start + 1.0,
            "speaker": "speaker_0",
            "pl_text": text,
            "tokens": [{"t": text, "s": start, "e": start + 1.0}],
        }

    cues, _ = compose_cues(
        [segment(1, 1.0, "Pytanie?"), segment(2, 4.0, "Odpowiedź.")], CueProfile()
    )
    assert [c.text for c in cues] == ["Pytanie?", "Odpowiedź."]
    assert cues[1].start > 3.5
