"""One ripgrep event reads the same through both search surfaces."""

import base64
import os

import pytest
from sinnix_agent_gateway.projects import ProjectService
from sinnix_agent_gateway.rg_events import RgEventError, RgLine, decode_line


def encoded(raw: bytes) -> dict[str, str]:
    return {"bytes": base64.b64encode(raw).decode()}


def match(path: object, lines: object, kind: str = "match") -> dict:
    return {"type": kind, "data": {"path": path, "lines": lines, "line_number": 3}}


def test_text_and_byte_records_decode_alike() -> None:
    text = match({"text": "a.txt"}, {"text": "needle\n"})
    raw = match(encoded(b"a.txt"), encoded(b"needle\n"))
    assert decode_line(text) == decode_line(raw)
    assert decode_line(text) == RgLine("a.txt", 3, "needle", True, False, False)


def test_bytes_outside_utf8_keep_the_path_and_mark_the_line() -> None:
    event = match(encoded(b"m-\xff.txt"), encoded(b"needle\xff\n"))
    found = decode_line(event)
    assert os.fsencode(found.path) == b"m-\xff.txt" and found.path_escaped
    assert found.text == "needle\ufffd" and found.text_replaced
    assert ProjectService._search_match(event) == {
        "path": found.path,
        "line": 3,
        "text": found.text,
    }


def test_only_the_project_adapter_drops_context_and_excluded_paths() -> None:
    context = match({"text": "a.txt"}, {"text": "near\n"}, "context")
    assert decode_line(context).is_match is False
    assert ProjectService._search_match(context) is None
    excluded = match({"text": ".git/config"}, {"text": "x"})
    assert decode_line(excluded) is not None
    assert ProjectService._search_match(excluded) is None


@pytest.mark.parametrize("kind", ["begin", "end", "summary"])
def test_events_without_a_line_are_not_errors(kind: str) -> None:
    assert decode_line({"type": kind, "data": {}}) is None


@pytest.mark.parametrize(
    "event",
    [
        ["not", "an", "event"],
        {"type": "match"},
        match(None, {"text": "x"}),
        match({}, {"text": "x"}),
        match({"text": ""}, {"text": "x"}),
        match({"text": "a"}, {"bytes": "%%%"}),
    ],
)
def test_malformed_events_are_refused(event: object) -> None:
    with pytest.raises(RgEventError):
        decode_line(event)
