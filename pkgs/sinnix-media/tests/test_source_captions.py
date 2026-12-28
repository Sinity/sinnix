from copy import deepcopy

import pytest
from sinnix_media.source_captions import select_source_caption


def f(query, ext="json3"):
    return {
        "ext": ext,
        "url": "https://www.youtube.com/api/timedtext?" + query,
        "name": "English",
    }


def test_en_display_label_can_be_arabic_translation():
    metadata = {
        "automatic_captions": {"en": [f("lang=ar&tlang=en")], "en-orig": [f("lang=en")]}
    }
    before = deepcopy(metadata)
    chosen = select_source_caption(metadata)
    assert chosen.label == "en-orig" and chosen.language == "en"
    assert chosen.provenance()["is_machine_translation"] is False
    assert "url" not in chosen.provenance()
    assert metadata == before


@pytest.mark.parametrize(
    "query",
    ["lang=ar&tlang=en", "lang=ru&tlang=en", "lang=en&tlang=en", "lang=en&tlang=pl"],
)
def test_never_accepts_a_translated_track_as_source(query):
    with pytest.raises(ValueError, match="No untranslated"):
        select_source_caption({"automatic_captions": {"en": [f(query)]}})


def test_prefers_native_manual_caption_over_native_asr():
    chosen = select_source_caption(
        {
            "subtitles": {"en-GB": [f("lang=en-GB")]},
            "automatic_captions": {"en-orig": [f("lang=en")]},
        }
    )
    assert chosen.kind == "manual" and chosen.language == "en-GB"


def test_bad_manual_translation_does_not_override_native_asr():
    chosen = select_source_caption(
        {
            "subtitles": {"en": [f("lang=es&tlang=en")]},
            "automatic_captions": {"en-orig": [f("lang=en")]},
        }
    )
    assert chosen.kind == "automatic"


def test_parameter_language_not_label_is_authoritative():
    with pytest.raises(ValueError):
        select_source_caption({"automatic_captions": {"en-orig": [f("lang=ar")]}})


def test_direct_manual_file_can_use_its_language_label():
    chosen = select_source_caption(
        {
            "subtitles": {
                "en": [{"ext": "json3", "url": "https://example.org/subtitles.json3"}]
            }
        }
    )
    assert chosen.language == "en"


def test_unknown_automatic_language_is_not_guessed():
    with pytest.raises(ValueError):
        select_source_caption(
            {
                "automatic_captions": {
                    "en": [
                        {"ext": "json3", "url": "https://example.org/subtitles.json3"}
                    ]
                }
            }
        )


def test_filters_format_and_accepts_regional_source_language():
    chosen = select_source_caption(
        {"automatic_captions": {"en-orig": [f("lang=en", "vtt"), f("lang=en-US")]}},
        language="en-US",
    )
    assert chosen.ext == "json3" and chosen.language == "en-US"


def test_empty_metadata_fails_with_explicit_asr_instruction():
    with pytest.raises(ValueError, match="source-language ASR"):
        select_source_caption({})
