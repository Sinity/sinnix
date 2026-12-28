#!/usr/bin/env python3
"""SessionEnd hook: a Claude Code session's scratch ends with the session.

A session owns three directories under ``$CLAUDE_CODE_TMPDIR/claude-<uid>/``:
Claude Code's own ``<project>/<session-id>/`` (background task output) and
``s/<number>/`` (the scratchpad), and ``session-tmp/<session-id>/``, the TMPDIR
agent-tool-command gives its tool commands. When the session ends this hook records the end in
``.ended/<session-id>`` and starts a detached remover, so the harness never
waits on a large deletion.

A session that never reaches SessionEnd (killed, crashed) remains resumable
and keeps its scratch. Resuming it and ending it later removes the trees.
Resuming an ended session clears its marker (``--started``, a SessionStart
hook): the resumed claude process neither carries the session id nor works
in its directories, so the holder check alone cannot see it.

The remover makes one pass over every session recorded as ended, the one
just ended included, with one snapshot of the user's processes. A session is
held while a process carries its id, works inside its directories, has a file
there open or names a path there in its command line. That covers its own tool
commands finishing late and another session's command that uses its files. A
path a process only learns later, or a job not yet started, is not seen. A held session keeps its marker and
gets its next attempt when another session ends. Removers run one at a time.
Removal renames each tree into ``.released/`` first, so a half-deleted tree
never sits at a session's path.

Uncommitted changes or uncertain Git state keep the trees. When the common
Git directory would also be removed, every ref must be covered by remote
refs and no stash may remain. The existing end marker explains retention.

Usage: sessionend-scratch.py             (the SessionEnd hook; event on stdin)
       sessionend-scratch.py --started   (the SessionStart hook; event on stdin)
       sessionend-scratch.py --remove    (the detached remover)
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SESSION_VARIABLE = b"CLAUDE_CODE_SESSION_ID="


def scratch_base() -> Path:
    root = os.environ.get("CLAUDE_CODE_TMPDIR") or os.environ.get("TMPDIR") or "/tmp"
    return Path(root) / f"claude-{os.getuid()}"


def scratchpad_number(session: str) -> str:
    """The name Claude Code gives a session's directory under ``s/``.

    Read from version 2.1.355 and checked against every scratchpad with
    content on this host. Should Claude Code change it, the scratchpad is not
    found and stays; another session's is not taken for it.
    """
    digest = hashlib.sha256(session.encode()).digest()
    return f"{int.from_bytes(digest[:8], 'big') % 10**12:012d}"


def session_trees(base: Path, session: str) -> list[Path]:
    """The session's directories in each group of ``base``, real and ours."""
    trees = []
    try:
        groups = list(base.iterdir())
    except OSError:
        return []
    for group in groups:
        if group.name.startswith(".") or group.is_symlink() or not group.is_dir():
            continue
        tree = group / (scratchpad_number(session) if group.name == "s" else session)
        try:
            if (
                tree.is_dir()
                and not tree.is_symlink()
                and tree.stat().st_uid == os.getuid()
            ):
                trees.append(tree)
        except OSError:
            continue
    return trees


def processes() -> list[tuple[bytes | None, bytes]]:
    """One snapshot of the user's other processes: session id and paths in use.

    The paths are the working directory, the open files and the command line,
    joined by NUL.
    """
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal() or int(entry.name) == os.getpid():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            environ = (entry / "environ").read_bytes().split(b"\0")
            session = next(
                (
                    v[len(SESSION_VARIABLE) :]
                    for v in environ
                    if v.startswith(SESSION_VARIABLE)
                ),
                None,
            )
            used = [os.fsencode(os.readlink(entry / "cwd"))]
            used.append((entry / "cmdline").read_bytes())
            for handle in (entry / "fd").iterdir():
                try:
                    used.append(os.fsencode(os.readlink(handle)))
                except FileNotFoundError:
                    continue  # closed since the listing
        except OSError:
            continue
        found.append((session, b"\0".join(used)))
    return found


def held(session: str, trees: list[Path], snapshot) -> bool:
    """A process carries the session or uses a path in one of its trees."""
    names = {os.fsencode(name) for tree in trees for name in (tree, tree.resolve())}
    return any(
        carried == session.encode() or any(name in used for name in names)
        for carried, used in snapshot
    )


def unfinished_work(trees: list[Path]) -> str | None:
    """Check all repositories against the entire set of paths being removed."""
    environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    environment.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "--no-replace-objects", "-C", directory, *args],
            capture_output=True,
            check=True,
            text=True,
            timeout=120,
            env=environment,
        ).stdout.rstrip("\n")

    def unreadable(error: OSError) -> None:
        raise error

    for tree in trees:
        directory = str(tree)
        try:
            for directory, children, files in os.walk(tree, onerror=unreadable):
                checkout = ".git" in children or ".git" in files
                if ".git" in children:
                    children.remove(".git")
                if not checkout:
                    if not (
                        "HEAD" in files and "objects" in children and "refs" in children
                    ):
                        continue
                    children.clear()  # bare repository
                elif git("status", "--porcelain", "--untracked-files=normal"):
                    return f"{directory}: uncommitted changes"
                common = Path(
                    git("rev-parse", "--path-format=absolute", "--git-common-dir")
                ).resolve(strict=True)
                if any(common.is_relative_to(path.resolve()) for path in trees):
                    if git("for-each-ref", "--count=1", "refs/stash"):
                        return f"{directory}: local stash"
                    if git("rev-list", "-n", "1", "--all", "--not", "--remotes"):
                        return f"{directory}: commits not on a remote"
                elif git(
                    "rev-list", "-n", "1", "HEAD", "--not", "--branches", "--remotes"
                ):
                    return f"{directory}: detached commit exists only in this worktree"
        except (OSError, UnicodeError, subprocess.SubprocessError) as error:
            return f"{directory}: cannot establish Git state ({error})"
    return None


def release(base: Path, session: str, snapshot) -> str | None:
    """Remove one ended session's trees; otherwise say why they stay."""
    trees = session_trees(base, session)
    released = base / ".released"
    if held(session, trees + list(released.glob(f"{session}.*")), snapshot):
        return "held"  # transient: the marker stays for the next pass
    reason = unfinished_work(trees)
    if reason:
        marker = base / ".ended" / session
        try:
            with os.fdopen(
                os.open(marker, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW), "w"
            ) as stream:
                stream.write(reason + "\n")
        except FileNotFoundError:
            pass
        return reason
    if not (base / ".ended" / session).exists():
        return "resumed"  # the session started again during this pass
    released.mkdir(mode=0o700, exist_ok=True)
    for tree in trees:
        trash = released / f"{session}.{tree.parent.name}"
        # An interrupted earlier removal can have left the same name behind.
        shutil.rmtree(trash, ignore_errors=True)
        if os.path.lexists(trash):
            return f"cannot clear {trash}"
        try:
            tree.rename(trash)
        except FileNotFoundError:
            continue
    for trash in released.glob(f"{session}.*"):
        shutil.rmtree(trash, ignore_errors=True)
    if any(released.glob(f"{session}.*")):
        return "removal incomplete"
    (base / ".ended" / session).unlink(missing_ok=True)
    return None


def remove_ended(base: Path) -> None:
    """One serialized pass over every ended session, each tried once."""
    ended = base / ".ended"
    try:
        lock = os.open(ended, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pending = [p.name for p in ended.iterdir() if SESSION_ID.fullmatch(p.name)]
        if not pending:
            return
        snapshot = processes()
        for session in pending:
            release(base, session, snapshot)
    finally:
        os.close(lock)


def on_session_end(payload: dict, base: Path) -> bool:
    """Record the end; True when a remover should run."""
    session = payload.get("session_id")
    if not isinstance(session, str) or not SESSION_ID.fullmatch(session):
        return False
    if not session_trees(base, session):
        return False
    ended = base / ".ended"
    ended.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A fresh end replaces a retention reason recorded at an earlier end.
    (ended / session).write_text("")
    return True


def on_session_start(payload: dict, base: Path) -> None:
    """A resumed session is live again: its scratch is no longer ended."""
    session = payload.get("session_id")
    if isinstance(session, str) and SESSION_ID.fullmatch(session):
        (base / ".ended" / session).unlink(missing_ok=True)


def main(argv: list[str]) -> int:
    base = scratch_base()
    if argv[1:] == ["--remove"]:
        remove_ended(base)
        return 0
    try:
        payload = json.load(sys.stdin)
    except (OSError, ValueError):
        return 0
    if not isinstance(payload, dict):
        return 0
    if argv[1:] == ["--started"]:
        on_session_start(payload, base)
        return 0
    if not on_session_end(payload, base):
        return 0
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--remove"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env={**os.environ, "CLAUDE_CODE_TMPDIR": str(base.parent)},
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
