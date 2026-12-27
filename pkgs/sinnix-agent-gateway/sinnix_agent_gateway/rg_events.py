"""Decode one event of `rg --json`.

Callers own the search itself: which roots and files are allowed, how much
output is kept and when the process stops.
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass


class RgEventError(ValueError):
    """The event does not have the shape ripgrep documents."""


@dataclass(frozen=True, slots=True)
class RgLine:
    path: str
    # None where ripgrep has no line numbers, as in a binary match.
    line_number: int | None
    text: str
    is_match: bool
    # The path holds bytes outside UTF-8, kept as surrogate escapes.
    path_escaped: bool
    # The line held bytes outside UTF-8, now replacement characters.
    text_replaced: bool


def _bytes_or_text(value: object, field: str) -> str | bytes:
    if not isinstance(value, dict):
        raise RgEventError(f"ripgrep emitted malformed {field} data")
    text = value.get("text")
    if isinstance(text, str):
        return text
    encoded = value.get("bytes")
    if not isinstance(encoded, str):
        raise RgEventError(f"ripgrep omitted {field} text")
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise RgEventError(f"ripgrep emitted invalid base64 {field} data") from exc


def decode_line(event: object) -> RgLine | None:
    """Return the matching or context line, or None for any other event."""
    if not isinstance(event, dict):
        raise RgEventError("ripgrep emitted a malformed record")
    # begin, end and summary are valid events that carry no line.
    if event.get("type") not in {"match", "context"}:
        return None
    data = event.get("data")
    if not isinstance(data, dict):
        raise RgEventError("ripgrep emitted malformed match data")
    path = _bytes_or_text(data.get("path"), "path")
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    if not path:
        raise RgEventError("ripgrep emitted an empty path")
    line = _bytes_or_text(data.get("lines"), "line")
    replaced = False
    if isinstance(line, bytes):
        line = line.decode("utf-8", "replace")
        replaced = "\ufffd" in line
    number = data.get("line_number")
    return RgLine(
        path=path,
        line_number=number if isinstance(number, int) else None,
        text=line.rstrip("\n"),
        is_match=event["type"] == "match",
        path_escaped=any("\udc80" <= character <= "\udcff" for character in path),
        text_replaced=replaced,
    )
