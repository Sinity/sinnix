"""Run one provider client for a hosted task or message and read what it says.

Claude Code creates a cloud session only from an interactive terminal, so its
client gets a pseudo-terminal of its own as the controlling terminal. Nothing is
ever typed there: a question the client asks waits until the submission bound,
and then the client is stopped. Codex streams JSON lines through a pipe for as
long as its turn runs. A message to an existing Claude session needs no terminal:
the client answers with one JSON object once the message is queued.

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

from .cloud_receipts import CLAUDE_SESSION, CLAUDE_URL, canonical

# Until the client says that the provider has it. An upload may be part of it.
SUBMIT_SECONDS = 600.0
# How long a client that only submits may stay after it named the session.
RELEASE_SECONDS = 20.0
# From SIGTERM to SIGKILL, and for output held open after the client's exit.
STOP_SECONDS = 10.0
POLL_SECONDS = 0.25
# How often a client that keeps talking is noted as still connected.
HEARD_SECONDS = 60.0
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
_COUNTER = re.compile(r"[a-z][a-z_]{0,63}")
# Only these answers show that Claude's client sent nothing. Any other failure
# can follow a message that arrived.
_REFUSALS = (
    ("Session not found", "session_not_found"),
    ("is archived and cannot accept new messages", "session_archived"),
    ("Cloud sessions aren't available", "not_available"),
    ("Cloud sessions are disabled", "not_available"),
    ("Couldn't verify your organization's policy", "not_available"),
)


def _show(text: str) -> None:
    """Pass output on to the job log or terminal; losing it loses no evidence."""
    try:
        print(text, file=sys.stderr, flush=True)
    except OSError:
        pass


class Output:
    """What one client has said so far."""

    terminal = False  # it needs a terminal of its own
    errors = False  # what it says on stderr is part of its answer
    session_id: str | None = None
    turn = "unobserved"
    # Why it certainly sent nothing, or what is wrong with its answer.
    refusal: str | None = None
    doubt: str | None = None
    # What each ended turn said of its tokens. Only Codex says anything.
    reports: Sequence[dict[str, int] | str] = ()

    @property
    def accepted(self) -> bool:
        return self.session_id is not None

    @property
    def facts(self) -> tuple[object, ...]:
        return (
            *(self.session_id, self.accepted, self.turn),
            *(self.refusal, self.doubt, len(self.reports)),
        )

    def line(self, raw: bytes) -> None:
        raise NotImplementedError

    def rest(self, raw: bytes) -> None:
        """Show a last line without its end. A cut one could name the wrong
        session, so it is no evidence."""
        if raw:
            _show(raw.decode(errors="replace"))


class ClaudeOutput(Output):
    """The session named after `Created cloud session:`, and only there.

    A title or an echoed task can mention other sessions, so a line counts only
    in the client's own closing block and only when it is complete. The client
    returns when the task is submitted, so it never reports on the turn.
    """

    terminal = True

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
                    self.sessions.add(canonical("claude", match[1]))


class ClaudeReply(Output):
    """The answer of `claude -p MESSAGE --cloud ID --output-format json`.

    It says that the message is queued, never that the session read it.
    """

    errors = True

    def __init__(self, target: str) -> None:
        self.target = target
        self._queued = False
        self._text = ""

    @property
    def accepted(self) -> bool:
        return self._queued

    def line(self, raw: bytes) -> None:
        text = raw.decode(errors="replace").strip()
        if text:
            _show(text)
        if not self._text and not text.startswith("{"):
            if text.startswith("Error: "):
                self._refuse(text)
            return
        self._text = (self._text + text)[:MAX_LINE_BYTES]
        try:
            # A warning can follow on the same line.
            reply, _ = json.JSONDecoder().raw_decode(self._text)
        except (ValueError, RecursionError):
            return
        self._text = ""
        named = reply.get("session_id")
        if isinstance(named, str) and canonical("claude", named) != self.target:
            self.doubt = "other_session"
        elif reply.get("ok") is True and named:
            self._queued = True
        else:
            self._refuse(str(reply.get("error")))

    def rest(self, raw: bytes) -> None:
        # An object that is complete needs no line end, and no part of one is
        # complete. The words of a refusal are looked for whole.
        self.line(raw)

    def _refuse(self, text: str) -> None:
        self.refusal = next(
            (reason for words, reason in _REFUSALS if words in text), None
        )
        self.doubt = None if self.refusal else "send_failed"


def counters(usage: object) -> dict[str, int] | str:
    """The token counts of one Codex turn, or why there are none.

    Codex reports zeros when it received no count, so a turn that ended with
    nothing but zeros has an unknown use, not a free one.
    """
    if usage is None:
        return "not_reported"
    if not isinstance(usage, dict):
        return "malformed"
    counts = {name: value for name, value in usage.items() if _COUNTER.fullmatch(name)}
    if len(counts) > 32 or any(
        type(value) is not int or not 0 <= value < 2**63 for value in counts.values()
    ):
        return "malformed"
    return counts if any(counts.values()) else "zero_placeholder"


# Which counters are a part of another one. The two totals are not in it.
_PART_OF = {
    "cached_input_tokens": "input_tokens",
    "cache_write_input_tokens": "input_tokens",
    "reasoning_output_tokens": "output_tokens",
}
_TOTALS = ("input_tokens", "output_tokens")
# From this version on, Codex counts every turn from zero.
_COUNTS_TURNS = (0, 180, 0)


def usage(
    reports: Sequence[dict[str, int] | str], version: str | None
) -> tuple[dict[str, object] | None, str | None]:
    """What one message used, or why that is not known.

    Several turns can answer one message. Their counters are added up only if
    every one of them counts its own turn and says so in the same terms.
    """
    usable = [one for one in reports if isinstance(one, dict)]
    if not usable:
        return None, str(reports[-1]) if reports else None
    known = version is not None and (
        tuple(int(part) for part in version.split(".")) >= _COUNTS_TURNS
    )
    whole = (
        known
        and len(usable) == len(reports)
        and all(one.keys() == usable[0].keys() for one in usable)
    )
    counts = (
        {name: sum(one[name] for one in usable) for name in usable[0]}
        if whole
        else usable[-1]
    )
    return {
        "scope": "turn" if whole else "unknown",
        "counters": counts,
        "included_in": {
            name: _PART_OF.get(name, "unknown")
            for name in counts
            if name not in _TOTALS
        },
        "reported_by": "codex exec --json",
    }, None


class CodexOutput(Output):
    """The thread and the last turn event of `codex exec --json`.

    With a ``target`` the message goes to that thread, and only a turn that
    starts there shows that it arrived.
    """

    def __init__(self, target: str | None = None) -> None:
        self.target = target
        self.reports: list[dict[str, int] | str] = []

    @property
    def accepted(self) -> bool:
        if self.target is None:
            return self.session_id is not None
        return self.turn != "unobserved" and self.doubt is None

    def line(self, raw: bytes) -> None:
        _show(raw.decode(errors="replace").rstrip("\r"))
        self.event(raw)

    def event(self, raw: bytes) -> None:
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
                if self.target not in (None, thread):
                    self.doubt = "other_session"
        elif kind == "turn.started":
            self.turn = "running"
        elif kind == "turn.completed":
            self.turn = "completed"
            self.reports.append(counters(event.get("usage")))
        elif kind == "turn.failed":
            error = event.get("error")
            message = error.get("message") if isinstance(error, dict) else None
            self.turn = _failure(message if isinstance(message, str) else "")


def _failure(message: str) -> str:
    # The client gives up on a thread that asks for something, and it also
    # calls the end of its own connection a failed turn.
    if "waiting for approval or user input" in message:
        return "blocked"
    return "disconnected" if message.startswith("Cloud stream") else "failed"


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
    command: Sequence[str], root: Path, output: Output, extra: Mapping[str, str]
) -> tuple[subprocess.Popen[bytes], int]:
    """The client in a session of its own, and the descriptor with its output."""
    if not output.terminal:
        process = subprocess.Popen(
            command,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if output.errors else None,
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
    output: Output,
    changed: Callable[[], None],
    extra: Mapping[str, str],
    keep: Callable[[bytes], None] | None = None,
) -> tuple[str, int | None]:
    """How the client ended, and its exit status.

    ``changed`` is called while the client runs: after each new fact in
    ``output``, and now and then while there is output without one. ``keep``
    gets every byte of that output, before anything reads it. The outcome
    is ``exited``, ``released`` (stopped after it had submitted), ``timeout``
    (nothing accepted within the bound) or ``cancelled``. `NotStarted` means
    that the client never ran.
    """
    with _signals() as stopped:
        try:
            process, stream = _spawn(command, root, output, extra)
        except (OSError, subprocess.SubprocessError) as error:
            raise NotStarted(f"cannot start {command[0]}: {error}") from error
        try:
            outcome = _follow(process, stream, output, changed, stopped, keep)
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
    output: Output,
    changed: Callable[[], None],
    stopped: list[int],
    keep: Callable[[bytes], None] | None,
) -> str:
    began = kept = time.monotonic()
    accepted = exited = None
    outcome, kill_at = "exited", None
    pending, oversized = b"", False
    known = output.facts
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
                break
            if keep:
                keep(chunk)
            # Only a terminated line is read: a cut one could cut a name short.
            # A terminal client also redraws a line after a bare return.
            lines = re.split(rb"[\r\n]" if output.terminal else b"\n", pending + chunk)
            pending = lines.pop()
            for line in lines:
                if oversized:
                    oversized = False  # the rest of a dropped line
                    continue
                output.line(line)
                # A whole turn can arrive at once, and each step has its place.
                if output.facts != known:
                    known, kept = output.facts, moment
                    changed()
            if len(pending) > MAX_LINE_BYTES:
                pending, oversized = b"", True
            if moment - kept >= HEARD_SECONDS:
                kept = moment
                changed()
        if process.poll() is not None:
            exited = exited or moment
            # A descendant may hold the stream open after the client's exit.
            if not readable or moment - exited >= STOP_SECONDS:
                break
            continue
        if output.accepted:
            accepted = accepted or moment
        if kill_at is not None:
            if moment >= kill_at:
                _signal(process, signal.SIGKILL)
            continue
        if stopped:
            outcome = "cancelled"
        elif accepted is None and moment - began >= SUBMIT_SECONDS:
            outcome = "timeout"
        elif output.terminal and accepted and moment - accepted >= RELEASE_SECONDS:
            outcome = "released"
        else:
            continue
        _signal(process, signal.SIGTERM)
        kill_at = moment + STOP_SECONDS
    if not oversized:
        output.rest(pending)
        if output.facts != known:
            changed()
    return outcome
