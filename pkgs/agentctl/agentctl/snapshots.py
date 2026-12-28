"""Run a check on the exact source it was asked for while editing continues.

``job start --snapshot`` (or ``source = "snapshot"`` on an operation) records
the caller's working copy as a commit object at submission: HEAD's tree when
the checkout is clean, otherwise the content tree of every tracked and
untracked nonignored file (``run.content_tree``), parented on HEAD. Nothing in
the caller's checkout, index or refs changes.

The runner checks that commit out in a reusable, locked, detached worktree
of the same repository, ``<worktree root>/<project>-verify-<slot>``, held
exclusively by one job through a lock file for the whole command. Ignored
files survive between jobs, so build directories and compiler caches keyed
by the checkout path are reused. The command's start and end observations
are taken in that worktree; other writers cannot change it, so a matching
pair binds the outcome to the recorded tree. Process outcome (passed,
failed, cancelled) and that binding are reported separately.

The snapshot commit is unreachable until a verification worktree checks it
out; Git's prune grace period (two weeks by default) covers the queue wait.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping

from . import gitcmd, worktrees

# Concurrent snapshot checks per project; a further job waits for a slot.
SLOTS = 2
# How often a job waiting for a verification checkout retries every slot.
SLOT_POLL_SECONDS = 0.5
# Checking out a large tree is far slower than an ordinary Git read.
CHECKOUT_TIMEOUT_SECONDS = 900.0
SNAPSHOT_MESSAGE = "agentctl source snapshot"


class SnapshotError(RuntimeError):
    """The snapshot could not be recorded or checked out."""


def _git(path: Path, *arguments: str, **options: Any) -> str:
    return gitcmd.git(path, *arguments, error=SnapshotError, **options)


def capture(working_directory: Path) -> dict[str, Any]:
    """Record the working copy at ``working_directory`` as a commit object."""
    from .run import content_tree

    top = Path(_git(working_directory, "rev-parse", "--show-toplevel")).resolve()
    head = _git(top, "rev-parse", "HEAD")
    dirty = bool(_git(top, "status", "--porcelain=v1", "--untracked-files=all"))
    tree = content_tree(top) if dirty else _git(top, "rev-parse", "HEAD^{tree}")
    if not tree:
        raise SnapshotError(f"could not record the working copy of {top}")
    commit = _git(
        top,
        # The caller's identity is not the snapshot's author; fixed values keep
        # the commit independent of whoever's environment records it.
        "-c",
        "user.name=agentctl",
        "-c",
        "user.email=agentctl@localhost",
        "commit-tree",
        tree,
        "-p",
        head,
        "-m",
        SNAPSHOT_MESSAGE,
    )
    return {
        "origin": str(top),
        "subdirectory": str(working_directory.resolve().relative_to(top)),
        "head": head,
        "tree": tree,
        "commit": commit,
        "origin_dirty": dirty,
    }


def tree_receipt(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """The cache key of a snapshot: its exact tree, never dirty."""
    return {"head": snapshot["head"], "tree": snapshot["tree"], "dirty": False}


def slot_path(root: Path, project_id: str, slot: int) -> Path:
    return root / f"{project_id}-verify-{slot}"


def _lock_path(project_id: str, slot: int) -> Path:
    directory = worktrees._lock_directory()
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"verify-{project_id}-{slot}.lock"


@contextmanager
def _slot(project_id: str, preferred: int) -> Iterator[int]:
    """Hold one slot exclusively: the preferred one if free, else whichever
    frees first, never waiting on one while another is available."""
    order = [preferred % SLOTS] + [
        slot for slot in range(SLOTS) if slot != preferred % SLOTS
    ]
    while True:
        for slot in order:
            handle = _lock_path(project_id, slot).open("a")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                continue
            try:
                yield slot
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)
                handle.close()
            return
        time.sleep(SLOT_POLL_SECONDS)


def _prepare(repository: Path, path: Path, snapshot: Mapping[str, Any]) -> list[str]:
    """Put the checkout at ``path`` on the snapshot; the changes and link files
    an earlier job left in it, which are gone afterwards."""
    commit = str(snapshot["commit"])
    leftovers: list[str] = []
    if not (path / ".git").exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with worktrees.repository_locked(repository):
            _git(
                repository,
                "worktree",
                "add",
                "--detach",
                "--lock",
                "--reason",
                "agentctl verification checkout",
                str(path),
                commit,
                timeout=CHECKOUT_TIMEOUT_SECONDS,
            )
    else:
        leftovers = _git(
            path, "diff", "HEAD", "--name-only", timeout=CHECKOUT_TIMEOUT_SECONDS
        ).splitlines()
        _git(
            path,
            "checkout",
            "--detach",
            "--force",
            "--quiet",
            commit,
            timeout=CHECKOUT_TIMEOUT_SECONDS,
            owned=True,
        )
        # A killed job cannot unlink, and Cargo would load the ignored patch in
        # the next one. Only the link goes: build output and caches stay warm.
        cargo = path / ".cargo"
        for link in [cargo / "local.toml", *sorted(cargo.glob("common-link*"))]:
            if link.is_dir() and not link.is_symlink():
                shutil.rmtree(link)
            elif os.path.lexists(link):
                link.unlink()
            else:
                continue
            leftovers.append(str(link.relative_to(path)))
        removed = _git(path, "clean", "-d", "--force", timeout=CHECKOUT_TIMEOUT_SECONDS)
        leftovers += [line.removeprefix("Removing ") for line in removed.splitlines()]
    if _git(path, "rev-parse", "HEAD^{tree}") != snapshot["tree"] or _git(
        path, "status", "--porcelain=v1", "--untracked-files=all"
    ):
        raise SnapshotError(f"{path} does not hold snapshot {commit}")
    return leftovers


def _git_pins(path: Path, commit: str) -> frozenset[str]:
    """The Git revisions a commit's Cargo.lock names."""
    try:
        lock = _git(path, "show", f"{commit}:Cargo.lock")
    except SnapshotError:
        return frozenset()
    return frozenset(
        line for line in lock.splitlines() if line.startswith('source = "git+')
    )


@contextmanager
def checked_out(
    launch: Mapping[str, Any], worktree_root: Path
) -> Iterator[tuple[Path, list[str]]]:
    """The working directory, inside an exclusively held checkout of the
    snapshot, and what an earlier job had left there."""
    snapshot = launch["source_snapshot"]
    project_id = str(launch["project_id"])
    repository = Path(str(snapshot["origin"]))
    # Prefer the same tree after a spill to another slot or a worktree
    # change, then the same Git pins: branches on two pins that take turns in
    # one target rebuild the shared crates, and all above them, every time.
    # Otherwise keep edits together, avoiding an unused cold slot.
    # This is only a hint. Always prepare and verify under the exclusive lock.
    preferred = (
        int.from_bytes(hashlib.sha256(os.fsencode(repository)).digest(), "big") % SLOTS
    )
    pins = _git_pins(repository, str(snapshot["commit"]))
    warm = []
    for slot in range(SLOTS):
        candidate = slot_path(worktree_root, project_id, slot)
        if (candidate / ".git").exists():
            try:
                tree = _git(candidate, "rev-parse", "HEAD^{tree}")
            except SnapshotError:
                continue
            same_pins = _git_pins(candidate, "HEAD") == pins
            warm.append((tree == snapshot["tree"], same_pins, slot == preferred, slot))
    if warm:
        preferred = max(warm)[-1]
    with _slot(project_id, preferred) as slot:
        path = slot_path(worktree_root, project_id, slot)
        leftovers = _prepare(repository, path, snapshot)
        yield path / str(snapshot.get("subdirectory") or "."), leftovers


def worktree_root() -> Path:
    from .build_output import DEFAULT_ROOT

    return Path(os.environ.get("AGENTCTL_VERIFY_ROOT", str(DEFAULT_ROOT)))
