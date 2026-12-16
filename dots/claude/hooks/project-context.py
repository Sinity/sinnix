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
Skip only the instruction chain already loaded at startup. Each file is shown once per session (and subagent); a
changed file is shown again, and a file identical to the global
instructions the harness already loaded is not shown.

Usage: project-context.py [claude-code|codex]   (the event on stdin)
Fails open: any error produces no output.
"""

import hashlib
import json
import os
import re
import shlex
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


def global_digests():
    """Digests of the global instruction files the harness already loaded."""
    home = Path.home()
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".config/claude")
    codex = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    digests = set()
    for file in (config / "CLAUDE.md", home / ".claude/CLAUDE.md", codex / "AGENTS.md"):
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
    session = payload.get("session_id")
    cwd = payload.get("cwd") or os.getcwd()
    tool_input = payload.get("tool_input")
    if not session or not isinstance(tool_input, dict):
        return
    start_root, start = checkout_root(Path(cwd).resolve())
    startup = set(instruction_files(start_root, start)) if start_root else set()

    candidates = {}
    for path in touched_paths(tool_input, cwd):
        root, directory = checkout_root(path)
        if root is None:
            continue
        # Claude discovers subdirectory instructions inside its own checkout.
        if root == start_root and sys.argv[1:2] == ["claude-code"]:
            continue
        for file in instruction_files(root, directory):
            if file not in startup:
                candidates.setdefault(file, root)
    if not candidates:
        return

    state = state_file(session, payload.get("agent_id") or "")
    try:
        seen = set(state.read_text().split("\n"))
    except OSError:
        seen = set()

    loaded = global_digests()
    fresh = []
    for file, root in candidates.items():
        try:
            text = file.read_text(errors="replace")
        except OSError:
            continue
        if digest(text) in loaded:
            continue
        stamp = f"{file}\0{digest(text)}"
        if stamp not in seen:
            fresh.append((file, root, text, stamp))
    if not fresh:
        return

    total = sum(len(text) for _, _, text, _ in fresh)
    parts = [
        "Additional instructions apply to paths touched by this tool call."
    ]
    for file, root, text, _ in fresh:
        if total <= INLINE_LIMIT:
            parts.append(f"Contents of {file} (checkout {root}):\n\n{text.rstrip()}")
        else:
            parts.append(f"Read {file} (checkout {root}) before working there.")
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
