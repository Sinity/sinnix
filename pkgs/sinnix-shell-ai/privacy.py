"""Projection of text at the shell assistant's outbound boundary."""

import os
import re

from sinnix_lib.secrets import secret_values

_SECRET_SHAPES = re.compile(
    rb"(?i)(-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    rb"\b(?:sk-(?:proj-|ant-)?|gh[pousr]_|github_pat_|xox[baprs]-|AKIA)[\w-]{12,}|"
    rb"\bBearer[ \t]+[\w.+/=-]{10,}|"
    rb"\b(?:password|passwd|api[_-]?key|access[_-]?token|secret|cookie|authorization)"
    rb"[ \t]*[:=][ \t]*[^\s,;]{4,}|"
    rb"://[^/\s:@]+:[^/\s@]+@)"
)


def contains_credentials(text):
    data = text.encode() if isinstance(text, str) else text
    return any(value in data for value in secret_values(os.environ)) or bool(
        _SECRET_SHAPES.search(data)
    )
