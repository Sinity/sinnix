"""Log lines: newest first, and which ones state a failure."""

import os
import re
from collections.abc import Iterator
from typing import BinaryIO

FAILURE_LINE = re.compile(
    r"^\s*(FAIL|TIMEOUT|SIGSEGV|SIGABRT|SIGKILL|SIGBUS|LEAK-FAIL)\s+\["
    r"|^(error|warning: build failed)(\[E\d+\])?:"
    r"|panicked at "
    r"|^\s*recorded as run \d+"
    r"|^(refused|timed out after|could not (start|control) the command)"
)


def reverse_lines(
    stream: BinaryIO,
    *,
    tail_bytes: int | None = None,
    max_line: int | None = None,
) -> Iterator[tuple[bytes | None, int]]:
    """Yield nonempty lines and their byte lengths, excluding the newline.

    A tail window omits the first, possibly partial record unless it reaches
    the file start. An oversized line yields just its length. Keep fragments
    until a delimiter so a long line is joined only once.
    """
    position = stream.seek(0, os.SEEK_END)
    floor = max(0, position - tail_bytes) if tail_bytes is not None else 0
    fragments: list[bytes] = []
    size = 0
    while position > floor:
        step = min(64 * 1024, position - floor)
        position -= step
        stream.seek(position)
        block = stream.read(step)
        if len(block) != step:
            return  # the file shrank, so joining blocks could invent a record
        parts = block.split(b"\n")
        for index in reversed(range(len(parts))):
            part = parts[index]
            size += len(part)
            if max_line is None or size <= max_line:
                fragments.append(part)
            else:
                fragments.clear()
            if index == 0 and position:
                continue
            if size:
                if not fragments:
                    yield None, size
                elif len(fragments) == 1:
                    yield fragments[0], size
                else:
                    yield b"".join(reversed(fragments)), size
            fragments.clear()
            size = 0
