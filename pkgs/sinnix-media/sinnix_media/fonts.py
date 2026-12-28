"""Fit translated text into a box on the frame, measured in the caption font."""

from __future__ import annotations

import subprocess
from pathlib import Path

from .errors import MediaError

CAPTION_FONT = "Inter"
LINE_SPACING = 1.22
MIN_BOX_FONT_SIZE = 16


def _font_file(family: str) -> str | None:
    try:
        proc = subprocess.run(
            ["fc-match", "-f", "%{file}", family],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return proc.stdout.strip() or None


def require_font(family: str) -> Path:
    """The file for a family. A silent substitute would change every width."""
    try:
        found = subprocess.run(
            ["fc-match", "-f", "%{family}\n%{file}", f"{family}:bold"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise MediaError(f"Cannot look up the font {family}.") from exc
    names = [n.strip().casefold() for n in found[0].split(",")] if found else []
    if family.casefold() not in names or len(found) < 2:
        raise MediaError(
            f"The font {family} is not installed. The system would use "
            f"{found[0] if found else 'another one'} instead."
        )
    return Path(found[1])


def text_width(text: str, font: Path, size: int) -> float:
    """Width as the subtitle renderer draws it: its size is the full line height."""
    from PIL import ImageFont

    face = ImageFont.truetype(str(font), 200)
    try:
        face.set_variation_by_axes(
            [
                700 if axis["name"] in (b"Weight", "Weight") else axis["default"]
                for axis in face.get_variation_axes()
            ]
        )
    except OSError:
        pass  # A static bold file already has its final widths.
    return face.getlength(text) * size / sum(face.getmetrics())


def fit_box_text(
    text: str,
    box: list[int],
    family: str = CAPTION_FONT,
    max_size: int | None = None,
) -> tuple[int, list[str]]:
    """Largest font size at which `text` wraps inside `box`, and those lines.

    Polish runs longer than English, so a translation dropped into the box its
    source occupied has to be allowed to shrink or take an extra line — the
    alternative is text spilling across the slide. `max_size` keeps a short
    translation from being blown up to fill a box the English needed three
    lines for.
    """
    from PIL import ImageFont

    path = _font_file(family)
    width, height = max(box[2], 1), max(box[3], 1)
    # A newline is a break the translator asked for — the items of a list keep
    # their own lines however the wrapping works out.
    paragraphs = [p.split() for p in text.split("\n") if p.strip()]
    if not paragraphs:
        return MIN_BOX_FONT_SIZE, [""]

    def wrap(size: int) -> list[str] | None:
        font = ImageFont.truetype(path, size) if path else ImageFont.load_default(size)
        lines: list[str] = []
        for words in paragraphs:
            current = ""
            for word in words:
                candidate = f"{current} {word}".strip()
                if font.getlength(candidate) <= width or not current:
                    current = candidate
                else:
                    lines.append(current)
                    current = word
            lines.append(current)
        if any(font.getlength(line) > width for line in lines):
            return None
        if len(lines) * size * LINE_SPACING > height:
            return None
        return lines

    size = max(min(int(height), max_size or height), MIN_BOX_FONT_SIZE)
    while size > MIN_BOX_FONT_SIZE:
        lines = wrap(size)
        if lines is not None:
            return size, lines
        size -= 1
    return MIN_BOX_FONT_SIZE, wrap(MIN_BOX_FONT_SIZE) or [text.replace("\n", " ")]
