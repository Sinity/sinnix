"""Terminal colour for people reading agentctl's text output.

Colour is on only for a terminal: ``NO_COLOR`` or ``TERM=dumb`` turns it
off, ``FORCE_COLOR`` turns it on (for ``watch -c`` or a pager with ``-R``).
JSON output never passes through here.
"""

from __future__ import annotations

import os
import re
import sys
from typing import TextIO

_ANSI = re.compile(r"\033\[[0-9;]*m")

BOLD = "1"
DIM = "2"
RED = "31"
GREEN = "32"
YELLOW = "33"
BLUE = "34"
MAGENTA = "35"
CYAN = "36"


def enabled(stream: TextIO | None = None) -> bool:
    if "NO_COLOR" in os.environ or os.environ.get("TERM") == "dumb":
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    target = sys.stdout if stream is None else stream
    try:
        return bool(target and target.isatty())
    except (AttributeError, ValueError):
        return False


def paint(text: str, *codes: str, stream: TextIO | None = None) -> str:
    if not codes or not text or not enabled(stream):
        return text
    return f"\033[{';'.join(codes)}m{text}\033[0m"


def width(text: str) -> int:
    """Columns the text occupies once escape sequences are removed."""
    return len(_ANSI.sub("", text))


def heading(text: str) -> str:
    return paint(text, BOLD, CYAN)


def command(text: str, stream: TextIO | None = None) -> str:
    return paint(text, BOLD, stream=stream)


def muted(text: str) -> str:
    return paint(text, DIM)


def good(text: str) -> str:
    return paint(text, GREEN)


def warning(text: str) -> str:
    return paint(text, YELLOW)


def bad(text: str, stream: TextIO | None = None) -> str:
    return paint(text, BOLD, RED, stream=stream)


# Owner terminal states from agents.state and pueue/job phases from
# job_queries.phase_of; anything unlisted stays plain.
_STATE_COLOURS = {
    "working": (GREEN,),
    "running": (GREEN,),
    "succeeded": (GREEN,),
    "started": (CYAN,),
    "starting": (CYAN,),
    "interactive": (BLUE,),
    "queued": (DIM,),
    "waiting": (YELLOW,),
    "stashed": (DIM,),
    "paused": (YELLOW,),
    "locked": (YELLOW,),
    "cancelled": (YELLOW,),
    "not identified": (YELLOW,),
    "failed": (BOLD, RED),
    "refused": (BOLD, RED),
    "timeout": (BOLD, RED),
    "launch-failed": (BOLD, RED),
    "dependency-failed": (RED,),
    "out-of-memory": (BOLD, RED),
    "vanished": (RED,),
    "incomplete": (RED,),
}


def state(text: str) -> str:
    """Colour a state or phase by what it asks of the reader."""
    if text.startswith("waiting at"):
        return paint(text, BOLD, RED)
    if text.startswith("idle"):
        return paint(text, YELLOW)
    return paint(text, *_STATE_COLOURS.get(text, ()))
