"""Terminal colour for people reading agentctl's text output.

Colour is on only for a terminal: ``NO_COLOR`` or ``TERM=dumb`` turns it
off, ``FORCE_COLOR`` turns it on (for ``watch -c`` or a pager with ``-R``).
Layout follows the same rule: a terminal (or an explicit ``COLUMNS``, which
``watch`` sets) gives a width budget; a pipe gets the unbounded layout.
JSON output never passes through here.
"""

from __future__ import annotations

import os
import re
import sys
import unicodedata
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
    """Terminal cells the text occupies once escape sequences are removed.

    Wide (East Asian W/F) characters take two cells; combining marks and
    format characters take none.
    """
    plain = _ANSI.sub("", text)
    if plain.isascii():
        return len(plain)
    return sum(_cells(char) for char in plain)


def _cells(char: str) -> int:
    if unicodedata.combining(char) or unicodedata.category(char) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def columns(stream: TextIO | None = None) -> int | None:
    """The width budget for text written to ``stream``; None means unbounded.

    An explicit ``COLUMNS`` wins (``watch`` sets it); otherwise only a
    terminal has a width, so pipes and files keep one record per line.
    """
    explicit = os.environ.get("COLUMNS", "")
    if explicit.isdigit() and int(explicit) > 0:
        return int(explicit)
    target = sys.stdout if stream is None else stream
    try:
        if not target.isatty():
            return None
        return os.get_terminal_size(target.fileno()).columns or None
    except (AttributeError, ValueError, OSError):
        return None


def wrap(text: str, limit: int) -> list[str]:
    """Break ``text`` at spaces into lines of at most ``limit`` cells.

    A separator such as ``, `` or ``; `` stays at the end of its line, so a
    continued list reads as continued. A single word wider than ``limit``
    keeps its own line whole rather than being cut.
    """
    lines: list[str] = []
    current = ""
    for word in text.split(" "):
        candidate = f"{current} {word}" if current else word
        if current and width(candidate) > limit:
            lines.append(current)
            current = word
        else:
            current = candidate
    lines.append(current)
    return lines


def flow(
    text: str, limit: int | None, *, separator: str = "; ", indent: str = "  "
) -> str:
    """Fold each overlong line at ``separator`` into indented continuations.

    Clauses are packed greedily; a clause is never split, so an exact path
    or identifier stays whole and copyable.
    """
    if limit is None:
        return text
    out: list[str] = []
    for line in text.split("\n"):
        if width(line) <= limit or separator not in line:
            out.append(line)
            continue
        clauses = line.split(separator)
        current = clauses[0]
        for clause in clauses[1:]:
            candidate = current + separator + clause
            if width(candidate) > limit:
                out.append(current + separator.rstrip())
                current = indent + clause
            else:
                current = candidate
        out.append(current)
    return "\n".join(out)


def repaint(painted: str, plain: str, fragment: str) -> str:
    """Give ``fragment`` of ``plain`` the escape prefix ``painted`` used."""
    if painted == plain or plain not in painted:
        return fragment
    prefix = painted[: painted.index(plain)]
    return f"{prefix}{fragment}\033[0m" if prefix and fragment else fragment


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
    "idle": (DIM,),
    "unknown": (DIM,),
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
    if text.startswith("waiting at") or text in (
        "reconnecting",
        "weekly quota",
        "rate limit",
        "API error",
    ):
        return paint(text, BOLD, RED)
    if text.startswith("idle:"):
        return paint(text, YELLOW)
    if text.startswith(("waiting for", "waiting:", "finished, not closed")):
        return paint(text, YELLOW)
    return paint(text, *_STATE_COLOURS.get(text, ()))
