from copy import deepcopy

import pytest
from sinnix_media.errors import MediaError
from sinnix_media.script import caption_records

WORDS = [
    {"t": "Hello", "s": 1.0, "e": 1.3},
    {"t": "world,", "s": 1.3, "e": 1.8},
    {"t": "goodbye", "s": 3.0, "e": 3.5},
    {"t": "me.", "s": 3.5, "e": 4.0},
]
SEGMENT = {
    "id": "a",
    "start": 1.0,
    "end": 4.0,
    "words": WORDS,
    "text": "Witaj, świecie. Mnie już nie ma.",
}


def test_a_clause_starts_with_the_source_clause_it_translates():
    segment = {
        **SEGMENT,
        "anchors": [
            {"source": "Hello world,", "text": "Witaj, świecie."},
            {"source": "goodbye me.", "text": "Mnie już nie ma."},
        ],
    }
    before = deepcopy(segment)
    (record,) = caption_records({"segments": [segment]})
    assert segment == before
    assert record["tokens"][1]["e"] == 1.8 and record["tokens"][2]["s"] == 3.0
    assert " ".join(t["t"] for t in record["tokens"]) == segment["text"]


@pytest.mark.parametrize(
    "anchors",
    [
        [{"source": "Hello world,", "text": "Witaj, świecie."}],
        [{"source": "Hello world, goodbye me.", "text": "Inne słowa."}],
        [{"source": "Hello world, goodbye you.", "text": SEGMENT["text"]}],
        [
            {"source": "Hello wor", "text": "Witaj,"},
            {"source": "ld goodbye me", "text": "świecie. Mnie już nie ma."},
        ],
    ],
)
def test_anchors_never_lose_or_split_words(anchors):
    with pytest.raises(MediaError):
        caption_records({"segments": [{**SEGMENT, "anchors": anchors}]})


@pytest.mark.parametrize(
    "change",
    [
        {"text": " "},
        {"start": 4.0},
        {"end": float("nan")},
        {"id": ""},
        {"kind": "song"},
        {"start": None},
    ],
)
def test_an_unusable_segment_is_named_not_skipped(change):
    with pytest.raises(MediaError):
        caption_records({"segments": [{**SEGMENT, **change}]})


def test_repeated_ids_are_refused():
    with pytest.raises(MediaError, match="Duplicate"):
        caption_records({"segments": [SEGMENT, SEGMENT]})


def test_authored_lines_must_cover_the_text():
    script = {"segments": [SEGMENT], "lines": ["Witaj, świecie.", "Mnie już nie ma."]}
    (record,) = caption_records(script)
    assert [t["caption_line"] for t in record["tokens"]] == [0, 0, 1, 1, 1, 1]
    with pytest.raises(MediaError):
        caption_records({**script, "lines": ["Witaj, świecie."]})
