"""Read the Git worktree registry and serialize its mutations."""

from __future__ import annotations

import fcntl
import hashlib
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Mapping

from . import gitcmd


class WorktreeError(RuntimeError):
    """Git refused a worktree operation."""


@dataclass(frozen=True)
class Worktree:
    """One registered checkout, with no branch when HEAD is detached."""

    branch: str | None
    path: Path | None
    main: bool = False
    locked: bool = False


def _lock_directory() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return Path(runtime) / "agentctl"
    return Path(tempfile.gettempdir()) / f"agentctl-{os.getuid()}"


@contextmanager
def repository_locked(root: Path) -> Iterator[None]:
    """Any linked checkout in this repository takes the same registry lock."""
    common = gitcmd.git(
        root,
        "rev-parse",
        "--path-format=absolute",
        "--git-common-dir",
        error=WorktreeError,
    )
    key = hashlib.sha256(os.fsencode(Path(common).resolve())).hexdigest()[:16]
    directory = _lock_directory()
    directory.mkdir(parents=True, exist_ok=True)
    # An installed agentctl may still be running with the previous lock name.
    with (directory / f"worktrunk-{key}.lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _entry(fields: Mapping[str, str], *, main: bool) -> Worktree:
    branch = fields.get("branch")
    path = fields.get("worktree")
    return Worktree(
        branch=branch.removeprefix("refs/heads/") if branch else None,
        path=Path(path) if path else None,
        main=main,
        locked="locked" in fields,
    )


def registered(root: Path) -> tuple[Worktree, ...]:
    """Read Git's registry without statusing or entering any checkout."""
    payload = gitcmd.git(
        root, "worktree", "list", "--porcelain", "-z", error=WorktreeError
    )
    trees: list[Worktree] = []
    fields: dict[str, str] = {}
    for record in payload.split("\0"):
        if not record:
            if fields:
                trees.append(_entry(fields, main=not trees))
                fields = {}
            continue
        key, _separator, value = record.partition(" ")
        fields[key] = value
    if fields:
        trees.append(_entry(fields, main=not trees))
    return tuple(trees)
