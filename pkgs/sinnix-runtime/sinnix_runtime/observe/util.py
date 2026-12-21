"""Observe-shaped helpers. The generic ones live in sinnix_lib."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from sinnix_lib.values import float_or_none

# After its last probe the collector still encodes and writes the report
# before the caller's deadline ends it.
_OUTPUT_RESERVE_SECONDS = 0.5


def probe_timeout(own: float, deadline: float | None) -> float | None:
    """Time an optional probe may use: its own bound, cut to what is left
    before the caller's wall-clock *deadline*. None means none is left and
    the probe is omitted."""
    if deadline is None:
        return own
    left = deadline - time.time() - _OUTPUT_RESERVE_SECONDS
    return min(own, left) if left > 0 else None


def split_props(text: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        props[key] = value
    return props


def read_proc_cmdline(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()


def float_or_zero(value: Any) -> float:
    parsed = float_or_none(value)
    return 0.0 if parsed is None else parsed


def parse_counts(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        value = json.loads(str(raw))
        return value if isinstance(value, dict) else {}
    except json.JSONDecodeError:
        return {}


def words(value: str | None) -> list[str]:
    if not value:
        return []
    return [part for part in value.split() if part]
