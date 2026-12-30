"""Have Claude's own client copy a hosted session to this machine.

`claude --teleport` is the only documented way to get the conversation of a hosted
Claude session. It goes on with the session in a local one. `read` lets it do so in
a clone and a terminal that exist for this one copy only. What stays is the file
that the client writes to its history, where `claude_copies` finds the records.

This starts a client that is signed in, so it is off unless ``cloud.teleport`` is
set. The hosted session gets no message and no model is asked. The only text ever
typed is the local command ``/branch``, after which the client writes the file if
it did not do so by itself. It goes into an empty input line, once the client says
that the conversation is there, and Enter follows only if the line shows exactly
this text. A question of the client is never answered. Whatever happens, the client
is killed and the clone removed.

What depends on the version of the client is all here. If it shows anything else,
`read` gives up with a reason.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from . import agents, claude_copies, gitcmd
from .agents import AgentError
from .cloud_archive import Unread
from .cloud_observe import Screen, Terminal
from .codex_streams import lines, whole_lines
from .config import Config
from .projects import ProjectConfigError

SECONDS = 120.0  # for one session
POLL_SECONDS = 0.25
# A history that did not change for so long is written.
SETTLE_SECONDS = 2.0
# How long the client may take to show what was typed, and how long it has to stay.
ECHO_SECONDS = 5.0
STAY_SECONDS = 0.5

# Over the operator's own settings: nobody can reach this session from elsewhere,
# and it runs none of their hooks. Those of the machine's administrator still run.
SETTINGS = json.dumps({"remoteControlAtStartup": False, "disableAllHooks": True})
PROMPT, COMMAND = "❯", "/branch"
LOADED = ("Session resumed", "Loaded from the session's last compaction")
# Above the input line the client offers commands. Enter takes the marked one.
OFFER = re.compile(r"\s*(❯ )?\s*(/\S+) {2,}\S")
QUESTION = re.compile(r"\s+❯ |❯ \d+\. ")
# With these a client takes itself for a part of the session that started it.
INHERITED = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID")
# The managed client ends with this status while a cutover holds agents back.
HELD = 75
# What the client says if it does not load a session, and whether it would say so
# for every other one too.
ANSWERS = (
    ("session not found", "not_found", False),
    ("nothing to copy from the cloud", "no_cloud_session", False),
    ("from a checkout of", "other_repository", False),
    ("couldn't load the history", "history_unavailable", False),
    ("trusted device", "trusted_device_needed", True),
    ("/login", "signed_out", True),
    ("claude.ai sign-in", "signed_out", True),
    ("claude.ai account", "signed_out", True),
    ("organization uuid", "signed_out", True),
    ("access denied", "access_denied", True),
    ("rate limit", "rate_limited", True),
    ("cloud sessions are", "not_available", True),
    ("failed to fetch session", "unavailable", True),
)


def read(config: Config, session: Mapping[str, Any], seconds: float) -> list[Path]:
    """The whole files that the client wrote of this session, each with its address.

    There can be two, because ``/branch`` can make a branch. No other file of the
    client is returned, and none is changed or removed.
    """
    deadline = time.monotonic() + seconds
    claude = shutil.which("claude")
    if claude is None or shutil.which("tmux") is None:
        missing = "terminal" if claude else "client"
        raise Unread(f"{missing}_missing", stops=True)
    source = _source(config, session)
    # The managed client adds the operator's tools and directories, unless this
    # option comes first.
    argv = [os.path.abspath(claude), "--strict-mcp-config", "--settings", SETTINGS]
    argv += ["--permission-mode", "plan", "--teleport", session["session_id"]]
    with _clone(source, session["repository"]) as clone:
        folder = config.cloud.claude_projects / claude_copies.project(clone)
        try:
            with Terminal(argv, clone, seconds, INHERITED) as terminal:
                _load(terminal, deadline)
                _write(terminal, folder, deadline)
        except (OSError, subprocess.SubprocessError) as error:
            raise Unread("terminal_failed", stops=True) from error
    # Only now nobody writes to them any more.
    found = _copies(folder)
    if any(copy.answered_here or copy.spent for copy in found.values()):
        raise Unread("model_was_used", stops=True)
    if not found:
        raise Unread("no_copy_written", stops=True)
    return list(found)


# --- the clone ---


def _source(config: Config, session: Mapping[str, Any]) -> Path:
    """A checkout of the session's repository on this machine."""
    for place in filter(None, (session["project"], session["checkout"])):
        with contextlib.suppress(AgentError, ProjectConfigError):
            root, repository, _ = agents.github_checkout(config, place)
            if repository.lower() == session["repository"].lower():
                return root
    raise Unread("no_local_checkout")


@contextlib.contextmanager
def _clone(source: Path, repository: str) -> Iterator[Path]:
    """A private clone for one copy, on the default branch as this machine knows it.

    It borrows the objects of the checkout and contacts nobody. Only the project's
    instructions are in its working tree, and its origin is limited to this branch.
    """
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        raise Unread("no_runtime_directory", stops=True)
    root = Path(tempfile.mkdtemp(prefix="agentctl-teleport-", dir=runtime)).resolve()
    clone = root / repository.rpartition("/")[2]
    try:
        with _git_errors():
            branch, commit = _default(source)
            place = f"refs/heads/{branch}:refs/remotes/origin/{branch}"
            address = f"https://github.com/{repository}.git"
            _git(root, "clone", "--shared", "--no-checkout", str(source), str(clone))
            _git(clone, "remote", "set-url", "origin", address)
            _git(clone, "config", "remote.origin.fetch", f"+{place}")
            _git(clone, "sparse-checkout", "set", "--no-cone", "/AGENTS.md")
            no_hooks = ("-c", "core.hooksPath=/dev/null")
            _git(clone, *no_hooks, "checkout", "--quiet", "-B", branch, commit)
        yield clone
    finally:
        shutil.rmtree(root, ignore_errors=True)


@contextlib.contextmanager
def _git_errors() -> Iterator[None]:
    try:
        yield
    except AgentError as error:
        raise Unread("clone_failed") from error


def _git(path: Path, *arguments: str, **options: Any) -> str:
    return gitcmd.git(path, *arguments, error=AgentError, **options)


def _default(source: Path) -> tuple[str, str]:
    """The default branch of the origin and its commit, as the checkout has them."""
    prefix = "refs/remotes/origin/"
    head = _git(
        source, "symbolic-ref", "--quiet", f"{prefix}HEAD", ok_statuses=(0, 1)
    ) or _git(source, "symbolic-ref", "HEAD").replace("refs/heads/", prefix)
    commit = _git(
        *(source, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}"),
        ok_statuses=(0, 1),
    )
    return head.removeprefix(prefix), commit or _git(source, "rev-parse", "HEAD")


# --- the terminal ---


def _load(terminal: Terminal, deadline: float) -> None:
    """Wait until the conversation is there and the client waits for a message."""
    while True:
        late = time.monotonic() >= deadline
        screen = terminal.screen()
        said = any(words in row for row in screen.rows for words in LOADED)
        if said and screen.typed(PROMPT) == "" and not screen.dead:
            return
        if screen.dead or late:
            raise _refusal(screen, terminal.said())
        terminal.wait(POLL_SECONDS)


def _refusal(screen: Screen, said: list[str]) -> Unread:
    """Why there is no conversation, as far as the client's last words tell it."""
    if screen.dead and screen.status == HELD:
        return Unread("clients_held_back", stops=True)
    text = " ".join(" ".join(said).split()).lower()
    for words, reason, stops in ANSWERS:
        if words in text:
            return Unread(reason, stops=stops)
    if screen.dead:
        return Unread("client_exited", stops=True)
    asks = any(map(QUESTION.match, screen.rows))
    return Unread("client_asks_something" if asks else "timeout", stops=True)


def _write(terminal: Terminal, folder: Path, deadline: float) -> None:
    """Wait for the whole copy, and ask the client for it if none comes."""
    entered, before, since = False, None, time.monotonic()
    while True:
        state = {path: path.stat().st_size for path in folder.glob("*.jsonl")}
        now = time.monotonic()
        if state != before:
            before, since = state, now
        elif now - since >= SETTLE_SECONDS:
            if _copies(folder):
                return
            if not entered:
                _enter(terminal, deadline)
                entered = True
            since = time.monotonic()
        if now >= deadline or terminal.screen().dead:
            raise Unread("no_copy_written", stops=True)
        terminal.wait(POLL_SECONDS)


def _copies(folder: Path) -> dict[Path, claude_copies.Copy]:
    """The complete files here in which a hosted session has its address."""
    found = {}
    for path in sorted(folder.glob("*.jsonl")):
        size = path.stat().st_size
        if whole_lines(path) == size:
            copy = claude_copies.read(lines(path, size))
            if copy.sessions and not copy.damaged:
                found[path] = copy
    return found


def _enter(terminal: Terminal, deadline: float) -> None:
    """Give the client its local command, if nothing else can become of it.

    The slash goes first and alone. If a question came up just then, it is no
    answer to it.
    """
    shown = ""
    for part in ("", COMMAND[:1], COMMAND[1:]):
        if part:
            terminal.type(part)
        shown += part
        if not _shows(terminal, shown, deadline):
            raise Unread("input_line_differs", stops=True)
    terminal.press("Enter")


def _shows(terminal: Terminal, text: str, deadline: float) -> bool:
    """Whether the input line comes to show exactly this, and stays so."""
    deadline = min(deadline, time.monotonic() + ECHO_SECONDS)
    since = None
    while (now := time.monotonic()) < deadline:
        screen = terminal.screen()
        right = screen.typed(PROMPT) == text
        if text == COMMAND:
            right = right and _marked(screen) in (None, COMMAND)
        if not right:
            since = None
        elif since is None:
            since = now
        elif now - since >= STAY_SECONDS:
            return True
        terminal.wait(POLL_SECONDS / 2)
    return False


def _marked(screen: Screen) -> str | None:
    """The command that Enter would take from the list above the input line."""
    for row in reversed(screen.rows[: screen.line - 1]):
        if not (offer := OFFER.match(row)):
            return None
        if offer[1]:
            return offer[2]
    return None
