"""Read one hosted session's state through its provider's own CLI.

`observe` opens `codex resume --cloud ID` in a private, unattended terminal,
reads what the client reports about the thread, and kills the client. It sends
no input. It returns metadata only: no prompt, message or screen text.

The state comes from two terminal control sequences that Codex writes itself:
the window title (thread ID and run state) and OSC 7501 (idle, working, blocked,
done, error). Codex strips control characters from messages, so a conversation
cannot write either one. Rendered text confirms the full thread ID in the footer
and can lower a result to `disconnected`. It never raises one.

`docs/cloud-observe.md` explains the states and what they do not prove.
"""

from __future__ import annotations

import math
import os
import re
import select
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

COLUMNS, ROWS = 200, 50
# Codex shows Ready for a moment before it learns that a turn is running.
SETTLE_SECONDS = 3.0
POLL_SECONDS = 0.25
COMMAND_SECONDS = 5.0
MAXIMUM_SECONDS = 3600.0
# A backstop for an observer that was itself killed: its tmux server exits.
WATCHDOG_SECONDS = 30
RUNTIME_BYTES = 64
READ_BYTES = 65536
SEQUENCE_BYTES = 4096
STREAM_BYTES = 64 * 1024 * 1024

# Display settings only. Codex refuses other local overrides with --cloud.
CODEX_DISPLAY = (
    'tui.terminal_title=["thread-id","run-state"]',
    'tui.status_line=["thread-id"]',
)
# An observer is not the engineering owner that asked for it. Without these,
# owner hooks in the client cannot act for that owner or its terminal.
CALLER_VARIABLES = (
    "TMUX",
    "TMUX_PANE",
    "BEADS_ACTOR",
    "SINNIX_OWNER",
    "SINNIX_STARTER",
    "CODEX_THREAD_ID",
)

SEQUENCE = re.compile(rb"\x1b\]([^\x07\x1b]{0,1024})(?:\x07|\x1b\\)")
TITLE = re.compile(r"([0-9a-f-]{36}|[0-9a-f-]{8,35}\.\.\.) \| ([A-Za-z ]{1,32})")
PROGRAM = re.compile(r"7501;state=([a-z_]{1,32})(?::[a-z0-9_=:-]{0,200})?")
# These lines start in the first column, and the marker of a retry blinks.
NOTICE = re.compile(
    r"[•◦■⚠] (?:Reconnecting to server|Cloud stream (?:ended|is not connected))"
)
# Read only after the client exited without opening a thread.
REFUSALS = (
    ("Error: Sign in with ChatGPT", "signed_out"),
    ("Error: Cloud could not find this conversation", "session_not_found"),
    ("Error: Your account no longer has access", "access_denied"),
    ("Error: --cloud cannot", "unsupported_client"),
    ("error: ", "unsupported_client"),
)
SETTLED = frozenset({"idle", "terminal", "blocked", "disconnected"})


@dataclass
class Signals:
    """What the client has reported so far about the thread it has open."""

    session: str
    title: str | None = None
    run: str | None = None
    program: str | None = None
    footer: bool = False
    # A turn was seen running in this attachment, so its end is news.
    worked: bool = False
    size: int = 0
    _tail: bytes = field(default=b"", repr=False)

    def __post_init__(self) -> None:
        style = rb"(?:\x1b\[[0-9;]*m)*"
        rows = b"|".join(str(row).encode() for row in range(ROWS - 2, ROWS + 1))
        self._drawn = re.compile(
            rb"\x1b\[(?:%s);(?:1H%s  |3H)%s%s(?![0-9a-f-])"
            % (rows, style, style, self.session.encode())
        )

    @property
    def matches(self) -> bool:
        """The title names this session, as far as its width shows the ID."""
        title = self.title or ""
        return title == self.session or (
            title.endswith("...")
            and len(title) >= 32
            and self.session.startswith(title[:-3])
        )

    @property
    def working(self) -> bool:
        """Both sources report a running turn, not only one of them."""
        return self.program == "working" and self.run not in (None, "Ready", "Starting")

    def feed(self, chunk: bytes) -> None:
        self.size += len(chunk)
        data = self._tail + chunk
        # An approval dialog replaces the footer right after its first drawing.
        if self._drawn.search(data):
            self.footer = True
        end = 0
        for match in SEQUENCE.finditer(data):
            end = match.end()
            self._sequence(match[1].decode("utf-8", "replace"))
        self._tail = data[max(end, len(data) - SEQUENCE_BYTES) :]

    def _sequence(self, text: str) -> None:
        if program := PROGRAM.fullmatch(text):
            self.program = program[1]
        elif text.startswith(("0;", "2;")):
            title = TITLE.fullmatch(text[2:])
            name, self.run = title.groups() if title else (None, None)
            if name != self.title:
                self.title, self.worked = name, False
        if self.working and self.matches:
            self.worked = True

    def screen(self, lines: list[str]) -> bool:
        """Look for the footer; return whether a connection notice is shown."""
        rows = [line.rstrip() for line in lines if line.strip()]
        # The ID is one item of the status line, whose other items may vary.
        for row in rows[-2:]:
            if row.startswith("  ") and self.session in row[2:].split(" · "):
                self.footer = True
        return any(NOTICE.match(row) for row in rows)


def classify(signals: Signals, notice: bool) -> tuple[str, str | None]:
    """The state these signals support, or why they support none."""
    if notice:
        return "disconnected", "connection_notice"
    if signals.title is None:
        return "not_loaded", "no_thread"
    if not signals.matches:
        return "unavailable", "identity_mismatch"
    if signals.program is None:
        return "not_loaded", "no_client_state"
    if not signals.footer:
        return "unavailable", "identity_unconfirmed"
    if signals.program == "blocked":
        return "blocked", None
    if signals.working:
        return "active", None
    if signals.run == "Ready":
        if signals.program in ("done", "error") and signals.worked:
            return "terminal", None
        if signals.program in ("idle", "done"):
            return "idle", None
        if signals.program == "error":
            return "unavailable", "client_error"
    return "not_loaded", "unsettled"


@dataclass(frozen=True)
class Screen:
    """What the terminal shows at one moment."""

    dead: bool
    status: int | None
    column: int
    line: int
    rows: list[str]

    def typed(self, prompt: str) -> str | None:
        """The text in the client's input line, or None if there is no such line.

        That is the line of the cursor, if it stands between two rules and begins
        with the prompt. Behind the cursor there may only be the hint that an empty
        line shows.
        """
        above, row, below = (self.rows[self.line - 1 : self.line + 2] + [""] * 3)[:3]
        start = len(prompt) + 1
        if (
            self.line < 1
            or self.column < start
            or not row.startswith(prompt)
            or not (above.startswith("──") and below.startswith("──"))
        ):
            return None
        text, rest = row.ljust(self.column)[start : self.column], row[self.column :]
        return None if text and rest.strip() else text


class Terminal:
    """One client in its own tmux server, with its raw output on a FIFO.

    The client does not get the variables of its caller, nor those ``without``.
    """

    def __init__(
        self, argv: list[str], cwd: Path, lifetime: float, without: tuple[str, ...] = ()
    ):
        self.argv = argv
        self.cwd = cwd
        self.lifetime = math.ceil(lifetime) + WATCHDOG_SECONDS
        self.without = frozenset({*CALLER_VARIABLES, *without})
        self.stream = -1

    def __enter__(self) -> Terminal:
        # A Unix socket path holds 107 bytes, and a job's TMPDIR can be longer.
        runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
        if len(os.fsencode(runtime)) > RUNTIME_BYTES or not os.path.isdir(runtime):
            runtime = "/tmp"
        self.root = tempfile.mkdtemp(prefix="agentctl-observe-", dir=runtime)
        try:
            fifo = os.path.join(self.root, "stream")
            os.mkfifo(fifo, 0o600)
            # Held open for writing too, so the reader never sees end of file.
            self.stream = os.open(fifo, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
            environment = {
                name: value
                for name, value in os.environ.items()
                if name not in self.without
            }
            # One command list: tmux runs it all before it reads any output.
            # The directory is inherited because tmux expands formats in -c.
            self._tmux(
                *("new-session", "-d", "-x", str(COLUMNS), "-y", str(ROWS)),
                *("--", *self.argv),
                *(";", "set-option", "-g", "remain-on-exit", "on"),
                *(";", "pipe-pane", "-O", 'exec cat > "$AGENTCTL_OBSERVE_STREAM"'),
                *(";", "run-shell", "-b", "-d", str(self.lifetime), "-C"),
                "kill-server",
                cwd=self.cwd,
                env={**environment, "AGENTCTL_OBSERVE_STREAM": fifo},
            )
        except BaseException:
            self.__exit__()
            raise
        return self

    def _tmux(self, *command: str, **options) -> str:
        return subprocess.run(
            ["tmux", "-u", "-S", f"{self.root}/tmux", "-f", "/dev/null", *command],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=COMMAND_SECONDS,
            check=True,
            **options,
        ).stdout.decode("utf-8", "replace")

    def read(self, seconds: float) -> bytes:
        if not select.select([self.stream], [], [], max(0.0, seconds))[0]:
            return b""
        return os.read(self.stream, READ_BYTES)

    def wait(self, seconds: float) -> None:
        """Let this time pass. The raw output in it is not looked at."""
        until = time.monotonic() + seconds
        while (left := until - time.monotonic()) > 0:
            self.read(left)

    def pane(self) -> tuple[bool, int | None, list[str]]:
        """Whether the client exited, its status, and the visible lines."""
        head, *lines = self._tmux(
            *("display-message", "-p", "#{pane_dead},#{pane_dead_status}"),
            *(";", "capture-pane", "-p", "-J"),
        ).split("\n")
        dead, _, status = head.partition(",")
        return dead == "1", int(status) if status.isdigit() else None, lines

    def screen(self) -> Screen:
        """The visible rows as they are, so that the cursor's line is one of them."""
        fields = ("pane_dead", "pane_dead_status", "cursor_x", "cursor_y")
        head, *rows = self._tmux(
            *("display-message", "-p", ",".join(f"#{{{name}}}" for name in fields)),
            *(";", "capture-pane", "-p"),
        ).split("\n")
        dead, status, column, line = head.split(",")
        return Screen(
            dead == "1",
            int(status) if status.isdigit() else None,
            *(int(column), int(line)),
            [row.replace("\u00a0", " ").rstrip() for row in rows],
        )

    def said(self) -> list[str]:
        """The visible rows and as many above them. A client's last words can be
        there, because tmux moves them up for its own note that it ended."""
        return self._tmux("capture-pane", "-p", "-J", "-S", str(-ROWS)).split("\n")

    def type(self, text: str) -> None:
        self._tmux("send-keys", "-l", "--", text)

    def press(self, key: str) -> None:
        self._tmux("send-keys", key)

    def __exit__(self, *_exc) -> None:
        # A client that is asked to exit may stop its task. SIGKILL leaves it
        # no chance to send anything. The hosted task belongs to the provider.
        try:
            dead, pid = self._tmux(
                "display-message", "-p", "#{pane_dead} #{pane_pid}"
            ).split()
            if dead != "1":
                os.killpg(int(pid), signal.SIGKILL)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        try:
            self._tmux("kill-server")
        except (OSError, subprocess.SubprocessError):
            pass
        if self.stream >= 0:
            os.close(self.stream)
        shutil.rmtree(self.root, ignore_errors=True)


def refusal(lines: list[str]) -> str:
    for line in lines:
        for prefix, reason in REFUSALS:
            if line.startswith(prefix):
                return reason
    return "client_exited"


def _watch(
    terminal: Terminal, signals: Signals, deadline: float
) -> tuple[str, str | None, int | None]:
    current: tuple[str, str | None] = ("not_loaded", "no_thread")
    since = polled = time.monotonic()
    notice = False
    while True:
        now = time.monotonic()
        if now >= deadline:
            break
        signals.feed(terminal.read(min(POLL_SECONDS, deadline - now)))
        if signals.size > STREAM_BYTES:
            return "unavailable", "output_limit", None
        now = time.monotonic()
        if now - polled >= POLL_SECONDS:
            polled = now
            dead, status, lines = terminal.pane()
            if dead:
                if signals.footer and signals.matches:
                    return "disconnected", "client_exited", status
                return "unavailable", refusal(lines), status
            notice = signals.screen(lines)
        observed = classify(signals, notice)
        if observed != current:
            current, since = observed, now
        elif current[0] in SETTLED and now - since >= SETTLE_SECONDS:
            return *current, None
    if current[0] in ("idle", "terminal"):
        return "not_loaded", "unsettled", None
    return *current, None


def observe(
    provider: str, session_id: str, *, cwd: str | os.PathLike, timeout: float = 40
) -> dict:
    """Attach once to a hosted session and return JSON-safe evidence.

    `timeout` bounds the attachment in seconds; closing it can take a few more.
    A settled state returns early. A running turn is watched until the timeout,
    because only a turn that ends during the attachment gives `terminal`.
    """
    if provider not in ("codex", "claude"):
        raise ValueError("provider must be codex or claude")
    if not 0 < timeout <= MAXIMUM_SECONDS:
        raise ValueError(f"timeout must be above 0 and at most {MAXIMUM_SECONDS:.0f}")
    if provider == "codex":
        try:
            canonical = str(uuid.UUID(session_id))
        except (AttributeError, TypeError, ValueError):
            canonical = None
        # A name or a looser spelling could select another thread.
        if canonical is None or session_id != canonical:
            raise ValueError("a Codex session ID is a lowercase UUID with hyphens")
    elif not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,127}", session_id):
        raise ValueError("invalid Claude session ID")
    directory = Path(cwd)
    if not directory.is_dir():
        raise ValueError("cwd must be an existing directory")

    started = time.monotonic()
    signals = Signals(session_id)
    exit_code = None
    codex = shutil.which("codex")
    if provider == "claude":
        # `--cloud ID` can be disabled and `--teleport ID` moves the session here.
        state, reason = "unavailable", "unsupported_provider"
    elif codex is None:
        state, reason = "unavailable", "client_missing"
    elif shutil.which("tmux") is None:
        state, reason = "unavailable", "terminal_missing"
    else:
        argv = [os.path.abspath(codex), "resume", "--cloud", "--no-daemon"]
        for setting in CODEX_DISPLAY:
            argv += ["-c", setting]
        try:
            with Terminal([*argv, session_id], directory, timeout) as terminal:
                state, reason, exit_code = _watch(terminal, signals, started + timeout)
        except (OSError, subprocess.SubprocessError):
            state, reason = "unavailable", "terminal_failed"
    return {
        "provider": provider,
        "session_id": session_id,
        "state": state,
        "reason": reason,
        "turn": {"done": "completed", "error": "error"}[signals.program]
        if state == "terminal"
        else None,
        "identity_confirmed": signals.matches and signals.footer,
        "client_state": signals.program,
        "client_exit_code": exit_code,
        "observed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "elapsed_seconds": round(time.monotonic() - started, 1),
    }
