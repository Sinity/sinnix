from __future__ import annotations

from pathlib import Path

from sinnix_media.cues import CueProfile as CaptionProfile
from sinnix_media.cues import compose_cues, write_vtt


def test_long_segment_splits_into_readable_token_chunks() -> None:
    text = (
        "Amfetaminy mogą przeprowadzić cię przez brutalne zmiany w pracy, "
        "przepchnąć przez nudne sesje nauki lub sprawić, że będziesz tańczyć do świtu."
    )
    translated = [
        {
            "id": 7,
            "kind": "speech",
            "start": 1.0,
            "end": 7.0,
            "speaker": "speaker_0",
            "pl_text": text,
            "tokens": [
                {"t": token, "s": 1.0 + idx * 0.25, "e": 1.25 + idx * 0.25}
                for idx, token in enumerate(text.split())
            ],
        }
    ]

    cues, _warnings = compose_cues(translated, CaptionProfile(max_line_chars=56))

    assert len(cues) > 1
    assert all(7 in cue.segment_ids for cue in cues)
    assert all(len(line) <= 56 for cue in cues for line in cue.text.splitlines())
    assert all(len(cue.text.replace("\n", " ")) <= 112 for cue in cues)


def test_long_segment_uses_two_line_cues_instead_of_single_line_flashes() -> None:
    text = (
        "Pierwsza część wyjaśnia problem bardzo jasno, druga część dodaje "
        "ważny kontekst i prowadzi do końcowego wniosku dla widza."
    )
    words = text.split()
    translated = [
        {
            "id": 4,
            "kind": "speech",
            "start": 0.0,
            "end": 12.0,
            "speaker": "speaker_0",
            "pl_text": text,
            "tokens": [
                {"t": word, "s": idx * 0.5, "e": (idx + 1) * 0.5}
                for idx, word in enumerate(words)
            ],
        }
    ]
    profile = CaptionProfile(max_line_chars=42, max_lines=2)

    cues, _ = compose_cues(translated, profile)

    assert len(cues) == 2
    assert all(1 <= len(cue.text.splitlines()) <= 2 for cue in cues)
    assert any(len(cue.text.splitlines()) == 2 for cue in cues)
    assert all(len(cue.text.replace("\n", " ")) >= 35 for cue in cues)


def test_vtt_writer_escapes_text_and_emits_settings(tmp_path: Path) -> None:
    translated = [
        {
            "id": 1,
            "kind": "speech",
            "start": 0.0,
            "end": 2.0,
            "speaker": "speaker_0",
            "pl_text": "A < B --> prawda",
            "tokens": [],
        }
    ]
    out = tmp_path / "subs.pl.vtt"

    cues, warnings = compose_cues(translated, CaptionProfile())
    write_vtt(cues, out, CaptionProfile())

    assert warnings == []
    text = out.read_text(encoding="utf-8")
    assert text.startswith("WEBVTT\n")
    assert "00:00:00.000 --> 00:00:03.200 line:90%" in text
    assert "A &lt; B --&gt; prawda" in text


def test_cues_do_not_overlap() -> None:
    translated = [
        {
            "id": 1,
            "kind": "speech",
            "start": 0.0,
            "end": 1.0,
            "speaker": "speaker_0",
            "pl_text": "Pierwsza bardzo czytelna linia.",
            "tokens": [],
        },
        {
            "id": 2,
            "kind": "speech",
            "start": 1.2,
            "end": 2.0,
            "speaker": "speaker_0",
            "pl_text": "Druga linia.",
            "tokens": [],
        },
    ]

    cues, _warnings = compose_cues(translated)

    assert all(
        left.end <= right.start for left, right in zip(cues, cues[1:], strict=False)
    )
