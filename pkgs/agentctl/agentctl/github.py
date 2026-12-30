"""Read JSON from the signed-in GitHub CLI."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Sequence

from .limits import CALL_TIMEOUT_SECONDS


class GithubError(RuntimeError):
    """gh refused a request or published output this module cannot read."""


def _run(
    argv: Sequence[str], *, cwd: Path, timeout: float = CALL_TIMEOUT_SECONDS
) -> str:
    try:
        completed = subprocess.run(
            list(argv), cwd=cwd, capture_output=True, text=True, timeout=timeout
        )
    except FileNotFoundError as error:
        raise GithubError(f"{argv[0]} is not installed") from error
    except subprocess.TimeoutExpired as error:
        raise GithubError(f"{' '.join(argv[:2])} timed out") from error
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise GithubError(detail or f"{' '.join(argv[:2])} failed")
    return completed.stdout


def gh_json(
    arguments: Sequence[str], *, cwd: Path, timeout: float = CALL_TIMEOUT_SECONDS
) -> Any:
    output = _run(["gh", *arguments], cwd=cwd, timeout=timeout)
    try:
        return json.loads(output) if output.strip() else None
    except json.JSONDecodeError as error:
        raise GithubError("gh did not print JSON") from error
