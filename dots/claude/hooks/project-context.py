#!/usr/bin/env -S python3 -I
"""PostToolUse hook: bring a checkout's instructions into context when a
session enters a new checkout or a nested directory.

Claude Code and Codex load AGENTS.md/CLAUDE.md only for the session's start
directory (and, in Claude Code, its subdirectories). A session started in
home, at /, or in one repository that then reads, edits or runs commands in
another checkout otherwise works there without that checkout's rules.

After each tool call this finds the paths the call touched (file paths, a
command's working directory and its absolute path arguments, apply_patch file
headers), walks each up to its Git checkout (a `.git` directory or a linked
worktree's `.git` file, so relocated and linked checkouts need no registry),
and returns as additional context every instruction file from that checkout
root down to the touched directory that this session has not yet been shown.

The instruction chain loaded at startup is skipped. Claude Code itself loads
AGENTS.md and CLAUDE.md files below its start directory (managed settings set
its agents-md plugin to load AGENTS.md beside CLAUDE.md), so for Claude only
files outside that subtree are added. Claude's hook cwd follows the shell's
`cd`; its start directory is CLAUDE_PROJECT_DIR. Each text is shown once per
session (and subagent): a changed file is shown again, while a copy identical
to text already loaded (the global instructions, the startup chain, the same
file in another worktree) is not. Compaction replaces the conversation that
held these texts, so a SessionStart `compact` or `clear` event forgets them.

A shared main checkout can stand behind origin/master for a while. Its
unmodified instruction files are then read at the fetched origin/master, as
`agentctl project instructions ID` does. Linked worktrees, local commits and
local edits keep their own text.

Usage: project-context.py [claude-code|codex]   (the event on stdin)
Fails open: any error produces no output.
"""

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

INSTRUCTION_NAMES = ("AGENTS.md", "CLAUDE.md")
# Inline limit for one injection; larger sets are named, not inlined.
INLINE_LIMIT = 12000
PATCH_HEADER = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)


def touched_paths(tool_input, cwd):
    paths = []
    for key in ("file_path", "path", "notebook_path", "workdir", "cwd"):
        value = tool_input.get(key)
        if isinstance(value, str) and value:
            paths.append(value)
    command = tool_input.get("command")
    if isinstance(command, list):
        command = " ".join(str(part) for part in command)
    if isinstance(command, str):
        paths.extend(PATCH_HEADER.findall(command))
        try:
            tokens = shlex.split(command, comments=False)
        except ValueError:
            tokens = command.split()
        for token in tokens:
            if "=" in token and token.startswith("-"):
                token = token.split("=", 1)[1]
            if token.startswith(("/", "~/")):
                paths.append(token)
    resolved = []
    for raw in paths:
        path = Path(os.path.expanduser(raw))
        if not path.is_absolute():
            path = Path(cwd) / path
        resolved.append(Path(os.path.normpath(path)))
    return resolved


def checkout_root(path):
    """The nearest enclosing Git checkout of path, or None."""
    directory = path
    while not directory.is_dir():
        if directory.parent == directory:
            return None, None
        directory = directory.parent
    start = directory
    while True:
        if (directory / ".git").exists():
            return directory, start
        if directory.parent == directory:
            return None, None
        directory = directory.parent


def instruction_files(root, directory):
    """Instruction files from the checkout root down to directory."""
    chain = [directory, *directory.parents]
    chain = list(reversed(chain[: chain.index(root) + 1]))
    found = []
    for level in chain:
        agents = level / "AGENTS.md"
        claude = level / "CLAUDE.md"
        if agents.is_file():
            found.append(agents)
        elif claude.is_file():
            found.append(claude)
    return found


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, timeout=5
    )


def guide_text(file, root):
    """The file's text and, when it was read there, the origin/master commit."""
    text = file.read_text(errors="replace")
    if not (root / ".git").is_dir() or file.is_symlink():
        return text, None
    try:
        tip = git(
            root, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/master"
        )
        revision = tip.stdout.strip()
        name = file.relative_to(root).as_posix()
        if (
            tip.returncode
            or git(root, "merge-base", "--is-ancestor", "HEAD", revision).returncode
            or git(root, "diff", "--quiet", "HEAD", "--", name).returncode
        ):
            return text, None
        current = git(root, "show", f"{revision}:{name}")
    except (OSError, subprocess.SubprocessError):
        return text, None
    if current.returncode or current.stdout == text:
        return text, None
    return current.stdout, revision


def loaded_digests(startup):
    """Digests of instruction text the harness loaded itself: the global
    files and every instruction file on the startup chain."""
    home = Path.home()
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".config/claude")
    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    digests = set()
    files = [config / "CLAUDE.md", home / ".claude/CLAUDE.md", codex / "AGENTS.md"]
    files += [level / name for level in startup for name in INSTRUCTION_NAMES]
    for file in files:
        try:
            digests.add(digest(file.read_text(errors="replace")))
        except OSError:
            pass
    return digests


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def state_file(session, agent):
    base = os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TMPDIR") or "/tmp"
    key = hashlib.sha256(f"{session}\0{agent}".encode()).hexdigest()[:32]
    return Path(base) / "agent-project-context" / key


def main():
    payload = json.load(sys.stdin)
    client = sys.argv[1] if len(sys.argv) > 1 else ""
    session = payload.get("session_id")
    if not session:
        return
    state = state_file(session, payload.get("agent_id") or "")
    if payload.get("hook_event_name") == "SessionStart":
        if payload.get("source") in ("compact", "clear"):
            state.unlink(missing_ok=True)
        return
    cwd = payload.get("cwd") or os.getcwd()
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return
    launch = os.environ.get("CLAUDE_PROJECT_DIR") if client == "claude-code" else None
    start = Path(launch or cwd).resolve()
    start_root, start_dir = checkout_root(start)
    startup = instruction_files(start_root, start_dir) if start_root else []
    # Claude loads instruction files below its start directory itself (not
    # when started at /, where its walk finds nothing).
    native = start if client == "claude-code" and start != start.parent else None

    candidates = {}
    for path in touched_paths(tool_input, cwd):
        root, directory = checkout_root(path)
        if root is None:
            continue
        for file in instruction_files(root, directory):
            if file in startup:
                continue
            if native is not None and file.parent.is_relative_to(native):
                continue
            candidates.setdefault(file, root)
    if not candidates:
        return

    try:
        seen = set(state.read_text().split("\n"))
    except OSError:
        seen = set()
    seen |= loaded_digests([file.parent for file in startup] + [start_dir or start])
    fresh = []
    for file, root in candidates.items():
        try:
            text, revision = guide_text(file, root)
        except OSError:
            continue
        stamp = digest(text)
        if stamp not in seen:
            seen.add(stamp)
            fresh.append((file, root, revision, text, stamp))
    if not fresh:
        return

    total = sum(len(text) for *_, text, _ in fresh)
    parts = ["Additional instructions apply to paths touched by this tool call."]
    for file, root, revision, text, _ in fresh:
        source = f"checkout {root}"
        if revision:
            source += f", at origin/master {revision[:12]}; the checkout is behind"
        if total <= INLINE_LIMIT:
            parts.append(f"Contents of {file} ({source}):\n\n{text.rstrip()}")
        else:
            parts.append(f"Read {file} ({source}) before working there.")
    context = "\n\n".join(parts)

    state.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with state.open("a") as handle:
        handle.write("".join(stamp + "\n" for *_, stamp in fresh))

    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "additionalContext": context,
            }
        },
        sys.stdout,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception:  # fail open: never break a tool call
        pass
