"""Run one provider client for a hosted submission and read its native output.

Claude Code creates a cloud session only from an interactive terminal, so its
client gets a pseudo-terminal of its own as the controlling terminal. Nothing is
ever typed there: a question the client asks waits until the submission bound,
and then the client is stopped. Codex streams JSON lines through a pipe for as
long as its turn runs.

Neither client starts a second submission or a local session here. What a
client did not say stays unknown.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import pty
import re
import select
import signal
import subprocess
import sys
import termios
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Mapping, Sequence

from .cloud_receipts import CLAUDE_SESSION, CLAUDE_URL

# Until the provider names the session. An upload may be part of it.
SUBMIT_SECONDS = 600.0
# How long a client that only submits may stay after it named the session.
RELEASE_SECONDS = 20.0
# From SIGTERM to SIGKILL, and for output held open after the client's exit.
STOP_SECONDS = 10.0
POLL_SECONDS = 0.25
MAX_LINE_BYTES = 1024 * 1024
# A waiting terminal client can redraw a spinner for the whole bound.
MAX_SCREEN_CHARACTERS = 64_000
# Wide enough that a URL is one line, however long the title before it.
TERMINAL_SIZE = (50, 500)

_CURSOR_FORWARD = re.compile(r"\x1b\[\d*C")
_ESCAPE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC, as in a hyperlink
    r"|\x1b\[[0-?]*[ -/]*[@-~]"  # CSI
    r"|\x1b[ -/]*[0-~]"
)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_CLAUDE_LINES = (
    re.compile("View: " + CLAUDE_URL.pattern),
    re.compile(r"Resume with: claude --teleport (\S+)"),
)
_THREAD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def _show(text: str) -> None:
    """Pass output on to the job log or terminal; losing it loses no evidence."""
    try:
        print(text, file=sys.stderr, flush=True)
    except OSError:
        pass


class ClaudeOutput:
    """The session named after `Created cloud session:`, and only there.

    A title or an echoed task can mention other sessions, so a line counts only
    in the client's own closing block and only when it is complete.
    """

    terminal = True
    turn = "unobserved"  # the client returns when the task is submitted

    def __init__(self) -> None:
        self.sessions: set[str] = set()
        self._created = False
        self._last = ""
        self._shown = 0

    @property
    def session_id(self) -> str | None:
        # Two different names are a contradiction, not a choice.
        return next(iter(self.sessions)) if len(self.sessions) == 1 else None

    def rest(self, raw: bytes) -> None:
        """Show a last line without its end; it is no evidence of a session."""
        self._screen(raw)

    def _screen(self, raw: bytes) -> str:
        text = _CURSOR_FORWARD.sub(" ", raw.decode(errors="replace"))
        text = _CONTROL.sub("", _ESCAPE.sub("", text)).strip()
        if text and text != self._last and self._shown < MAX_SCREEN_CHARACTERS:
            self._shown += len(text)
            _show(text)
        return text

    def line(self, raw: bytes) -> None:
        text = self._screen(raw)
        if not text:
            return
        self._last = text
        if text.startswith("Created cloud session:"):
            self._created = True
        elif self._created:
            for pattern in _CLAUDE_LINES:
                match = pattern.fullmatch(text)
                if match and CLAUDE_SESSION.fullmatch(match[1]):
                    self.sessions.add(match[1])


class CodexOutput:
    """The thread and the last turn event of `codex exec --json`."""

    terminal = False

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.turn = "unobserved"

    def rest(self, raw: bytes) -> None:
        """Show a last line without its end; a cut event is not read."""
        if raw:
            _show(raw.decode(errors="replace"))

    def line(self, raw: bytes) -> None:
        _show(raw.decode(errors="replace").rstrip("\r"))
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError):
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "thread.started" and self.session_id is None:
            thread = event.get("thread_id")
            if isinstance(thread, str) and _THREAD.fullmatch(thread):
                self.session_id = thread
        elif kind == "turn.started":
            self.turn = "running"
        elif kind == "turn.completed":
            self.turn = "completed"
        elif kind == "turn.failed":
            error = event.get("error")
            message = error.get("message") if isinstance(error, dict) else None
            # The client's own connection, not the remote turn, has ended.
            lost = isinstance(message, str) and message.startswith("Cloud stream")
            self.turn = "disconnected" if lost else "failed"


OUTPUTS = {"claude": ClaudeOutput, "codex": CodexOutput}


@contextmanager
def _signals() -> Iterator[list[int]]:
    """Collect stop requests, so the client ends and the receipt is written."""
    received: list[int] = []
    previous = {}
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(number) is not signal.SIG_IGN:  # nohup stays nohup
            previous[number] = signal.signal(
                number, lambda signum, _: received.append(signum)
            )
    try:
        yield received
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


class NotStarted(OSError):
    """The client never ran, so nothing was submitted."""


def _controlling_terminal() -> None:
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


def _spawn(
    command: Sequence[str], root: Path, terminal: bool, extra: Mapping[str, str]
) -> tuple[subprocess.Popen[bytes], int]:
    """The client in a session of its own, and the descriptor with its output."""
    if not terminal:
        process = subprocess.Popen(
            command,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            env={**os.environ, **extra},
            start_new_session=True,
        )
        assert process.stdout is not None
        return process, os.dup(process.stdout.fileno())
    master, slave = pty.openpty()
    try:
        termios.tcsetwinsize(slave, TERMINAL_SIZE)
        process = subprocess.Popen(
            command,
            cwd=root,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env={"TERM": "xterm-256color", **os.environ, **extra},
            start_new_session=True,
            preexec_fn=_controlling_terminal,
        )
    except BaseException:
        os.close(master)
        raise
    finally:
        os.close(slave)
    return process, master


def _signal(process: subprocess.Popen[bytes], number: int) -> None:
    if process.poll() is None:
        try:
            os.killpg(process.pid, number)
        except ProcessLookupError:
            pass


def _end(process: subprocess.Popen[bytes]) -> int:
    for number in (None, signal.SIGTERM, signal.SIGKILL):
        if number is not None:
            _signal(process, number)
        try:
            return process.wait(timeout=STOP_SECONDS)
        except subprocess.TimeoutExpired:
            continue
    return process.wait()


def run(
    command: Sequence[str],
    root: Path,
    output: ClaudeOutput | CodexOutput,
    changed: Callable[[], None],
    extra: Mapping[str, str],
) -> tuple[str, int | None]:
    """How the client ended, and its exit status.

    ``changed`` is called after each new fact in ``output``, while the client
    still runs. The outcome is ``exited``, ``released`` (stopped after it had
    submitted), ``timeout`` (no session within the bound) or ``cancelled``.
    `NotStarted` means that the client never ran.
    """
    with _signals() as stopped:
        try:
            process, stream = _spawn(command, root, output.terminal, extra)
        except (OSError, subprocess.SubprocessError) as error:
            raise NotStarted(f"cannot start {command[0]}: {error}") from error
        try:
            outcome = _follow(process, stream, output, changed, stopped)
            code = _end(process)
            # Stopping a job signals its whole unit, so the client can be gone
            # before the loop sees the request that ended it.
            return "cancelled" if stopped and code else outcome, code
        finally:
            # Also on an unexpected error: no client outlives its launcher.
            _signal(process, signal.SIGKILL)
            os.close(stream)
            if process.stdout is not None:
                process.stdout.close()


def _follow(
    process: subprocess.Popen[bytes],
    stream: int,
    output: ClaudeOutput | CodexOutput,
    changed: Callable[[], None],
    stopped: list[int],
) -> str:
    began = time.monotonic()
    named = exited = None
    outcome, kill_at = "exited", None
    pending, oversized = b"", False
    known = (output.session_id, output.turn)
    while True:
        readable = select.select([stream], [], [], POLL_SECONDS)[0]
        moment = time.monotonic()
        if readable:
            try:
                chunk = os.read(stream, 65536)
            except OSError as error:
                if error.errno != errno.EIO:  # a terminal's end of file
                    raise
                chunk = b""
            if not chunk:
                output.rest(pending)
                return outcome
            # Only a terminated line is read: a cut one could cut a name short.
            # A terminal client also redraws a line after a bare return.
            lines = re.split(rb"[\r\n]" if output.terminal else b"\n", pending + chunk)
            pending = lines.pop()
            for line in lines:
                if oversized:
                    oversized = False  # the rest of a dropped line
                else:
                    output.line(line)
            if len(pending) > MAX_LINE_BYTES:
                pending, oversized = b"", True
            if (output.session_id, output.turn) != known:
                known = (output.session_id, output.turn)
                changed()
        if process.poll() is not None:
            exited = exited or moment
            # A descendant may hold the stream open after the client's exit.
            if not readable or moment - exited >= STOP_SECONDS:
                output.rest(pending)
                return outcome
            continue
        if output.session_id is not None:
            named = named or moment
        if kill_at is not None:
            if moment >= kill_at:
                _signal(process, signal.SIGKILL)
            continue
        if stopped:
            outcome = "cancelled"
        elif named is None and moment - began >= SUBMIT_SECONDS:
            outcome = "timeout"
        elif output.terminal and named and moment - named >= RELEASE_SECONDS:
            outcome = "released"
        else:
            continue
        _signal(process, signal.SIGTERM)
        kill_at = moment + STOP_SECONDS
