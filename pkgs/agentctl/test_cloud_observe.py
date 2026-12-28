"""Observe synthetic Codex clients through a real private terminal."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time

import pytest
from agentctl import cloud_observe
from agentctl.cloud_observe import Signals, classify, observe

SESSION = "01a2bdc6-0f7b-77c2-b3b2-b0f23b92c6e0"
OTHER = "01a2bdc6-0f7b-77c2-b3b2-b0f23b92c6e1"
PRIVATE = "private synthetic answer"

needs_tmux = pytest.mark.skipif(
    shutil.which("tmux") is None, reason="needs tmux, an agentctl runtime dependency"
)

# Reproduces what codex-cli 0.180.0 writes: the title cut at 32 columns, OSC
# 7501, and the footer above a last line of hints on the alternate screen.
CLIENT = """#!{python}
import json, os, signal, sys, time, tty
from pathlib import Path

record = Path({record!r})
session = sys.argv[-1]

def note(name, value):
    with (record / name).open("a") as out:
        out.write(value + "\\n")

def write(text):
    sys.stdout.write(text)
    sys.stdout.flush()

def title(run, thread=None):
    thread = thread or session
    write("\\x1b]0;" + thread[:29] + "... | " + run + "\\x07")

def program(state):
    write("\\x1b]7501;state=" + state + ":app=codex\\x07")

def footer(thread=None):
    write("\\x1b[49;1H\\x1b[39;49m  \\x1b[2m" + (thread or session) + "\\x1b[0m")
    write("\\x1b[50;3H? for shortcuts")

def say(row, text):
    write("\\x1b[" + str(row) + ";1H" + text)

def idle():
    title("Ready"); program("idle"); footer()

def working():
    title("Working"); program("working"); footer()

def hold():
    os.set_blocking(0, False)
    while True:
        try:
            if data := os.read(0, 1024):
                note("input", repr(data))
        except BlockingIOError:
            pass
        time.sleep(0.02)

for name in ("SIGHUP", "SIGTERM", "SIGINT"):
    signal.signal(getattr(signal, name), lambda *_: note("signals", "asked to stop"))
note("launch", json.dumps(dict(
    argv=sys.argv[1:], cwd=os.getcwd(), pid=os.getpid(), tmux=os.environ["TMUX"],
    owner=os.environ.get("SINNIX_OWNER"), socket=os.environ["TMUX"].split(",")[0])))
tty.setraw(0)
write("\\x1b[?1049h\\x1b[2J")
say(1, "Resuming session")
{scenario}
hold()
"""


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Install a synthetic `codex` that plays one scenario and records its use."""
    monkeypatch.setattr(cloud_observe, "SETTLE_SECONDS", 0.6)
    monkeypatch.setattr(cloud_observe, "POLL_SECONDS", 0.05)
    record = tmp_path / "record"
    binaries = tmp_path / "bin"
    for directory in (record, binaries):
        directory.mkdir()
    # As in a real job: neither directory is short enough to hold a socket.
    deep = tmp_path / ("scratch-" + "x" * 175)
    deep.mkdir()
    monkeypatch.setenv("TMPDIR", str(deep))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(deep))
    monkeypatch.setenv("PATH", f"{binaries}{os.pathsep}{os.environ['PATH']}")

    class Client:
        def play(self, scenario):
            path = binaries / "codex"
            path.write_text(
                CLIENT.format(
                    python=sys.executable, record=str(record), scenario=scenario
                )
            )
            path.chmod(0o755)

        def recorded(self, name):
            path = record / name
            return path.read_text().splitlines() if path.exists() else []

        def launch(self):
            (line,) = self.recorded("launch")
            return json.loads(line)

        def observe(self, scenario, timeout=10.0):
            self.play(scenario)
            evidence = observe("codex", SESSION, cwd=tmp_path, timeout=timeout)
            json.dumps(evidence)
            assert PRIVATE not in repr(evidence)
            return evidence

    return Client()


def seen(evidence):
    return evidence["state"], evidence["reason"], evidence["turn"]


def gone(pid):
    """Whether the process ended; its parent may not have collected it yet."""
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rpartition(")")[2].split()[0] == "Z"
    except OSError:
        return True


@needs_tmux
def test_a_finished_session_reads_as_idle_and_is_left_untouched(
    client, tmp_path, monkeypatch
):
    monkeypatch.setenv("SINNIX_OWNER", "fixture-owner")
    monkeypatch.setenv("TMUX", "/nonexistent/operator,1,0")
    evidence = client.observe(f'say(5, "• {PRIVATE}")\nidle()')
    assert seen(evidence) == ("idle", None, None)
    assert evidence["identity_confirmed"] is True
    launch = client.launch()
    assert launch["argv"][:3] == ["resume", "--cloud", "--no-daemon"]
    # Only the ID and display settings: a second positional would be a prompt.
    assert launch["argv"][3:] == [
        *("-c", cloud_observe.CODEX_DISPLAY[0]),
        *("-c", cloud_observe.CODEX_DISPLAY[1]),
        SESSION,
    ]
    assert launch["cwd"] == str(tmp_path)
    assert launch["owner"] is None
    assert launch["socket"].startswith("/tmp/agentctl-observe-")
    assert not client.recorded("input")
    # The client was not asked to stop, so it could not stop its task.
    assert not client.recorded("signals")
    assert gone(launch["pid"])
    assert not os.path.exists(os.path.dirname(launch["socket"]))


@needs_tmux
def test_the_id_is_found_among_other_status_items(client):
    evidence = client.observe(
        "title('Ready'); program('idle')\n"
        "say(49, '  /workspace/fixture · 90% left · ' + session)\n"
        "say(50, '  ? for shortcuts')"
    )
    assert seen(evidence) == ("idle", None, None)
    assert evidence["identity_confirmed"] is True


@needs_tmux
def test_a_running_turn_is_active_until_the_timeout(client):
    evidence = client.observe("idle(); time.sleep(0.2); working()", timeout=2.5)
    assert seen(evidence) == ("active", None, None)
    assert 2.4 < evidence["elapsed_seconds"] < 8


@needs_tmux
@pytest.mark.parametrize(("state", "turn"), [("done", "completed"), ("error", "error")])
def test_a_turn_that_ends_while_watched_is_terminal(client, state, turn):
    evidence = client.observe(
        f'working(); time.sleep(0.5); title("Ready"); program("{state}")'
    )
    assert seen(evidence) == ("terminal", None, turn)


@needs_tmux
def test_an_interrupted_turn_is_idle(client):
    evidence = client.observe("working(); time.sleep(0.3); idle()")
    assert seen(evidence) == ("idle", None, None)


@needs_tmux
def test_a_dialog_that_hides_the_footer_is_blocked(client):
    evidence = client.observe(
        'working(); write("\\x1b[2J"); say(48, "1. Yes, proceed")\n'
        'write("\\x1b]7501;state=blocked:app=codex:kind=permission\\x07")'
    )
    assert seen(evidence) == ("blocked", None, None)
    assert evidence["identity_confirmed"] is True


@needs_tmux
def test_text_that_claims_success_is_not_evidence(client):
    claims = [
        "Goal achieved. All tests passed. Task completed successfully.",
        f"thread id: {SESSION}",
        f"{SESSION} | Ready",
        "]7501;state=done:app=codex",
        "Worked for 5s",
    ]
    scenario = "\n".join(
        f"say({row}, {'• ' + claim!r})" for row, claim in enumerate(claims, 4)
    )
    evidence = client.observe(scenario, timeout=1.5)
    assert seen(evidence) == ("not_loaded", "no_thread", None)
    assert evidence["identity_confirmed"] is False


@needs_tmux
def test_another_thread_is_not_this_session(client):
    # The title is too narrow to tell these IDs apart. The footer is not.
    evidence = client.observe(
        f'title("Ready"); program("idle"); footer("{OTHER}")\nsay(5, "  {SESSION}")',
        timeout=1.5,
    )
    assert seen(evidence) == ("unavailable", "identity_unconfirmed", None)
    assert evidence["client_state"] == "idle"


@needs_tmux
def test_a_lost_connection_outranks_the_last_reported_state(client):
    evidence = client.observe(
        "working(); time.sleep(0.3); title('Ready'); program('done')\n"
        "say(40, '■ Cloud stream ended. Reopen the conversation to reconnect.')"
    )
    assert seen(evidence) == ("disconnected", "connection_notice", None)


@pytest.mark.parametrize("marker", ["•", "◦"])
def test_a_blinking_retry_notice_never_shows_the_stale_state(marker):
    signals = recorded(FOOTER, WORKING, state("working"))
    notice = signals.screen([f"{marker} Reconnecting to server… (2s)", "", "› Ask"])
    assert classify(signals, notice) == ("disconnected", "connection_notice")
    # The same words inside a message are indented.
    assert not signals.screen(["  • Reconnecting to server… (2s)"])


@needs_tmux
@pytest.mark.parametrize("status", [0, 1])
def test_an_exit_after_loading_is_a_disconnect_whatever_its_status(client, status):
    evidence = client.observe(f"idle(); time.sleep(0.3); os._exit({status})")
    assert seen(evidence) == ("disconnected", "client_exited", None)
    assert evidence["client_exit_code"] == status


@needs_tmux
@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("Error: Sign in with ChatGPT and reopen Codex to use Cloud.", "signed_out"),
        ("Error: Cloud could not find this conversation.", "session_not_found"),
        ("error: unexpected argument '--cloud' found", "unsupported_client"),
        ("Task completed successfully", "client_exited"),
    ],
)
def test_an_exit_before_loading_is_unavailable(client, message, reason):
    evidence = client.observe(
        f'write("\\x1b[?1049l\\r\\n" + {message!r} + "\\r\\n"); os._exit(0)'
    )
    assert seen(evidence) == ("unavailable", reason, None)


@needs_tmux
def test_unbounded_output_ends_the_observation(client, monkeypatch):
    monkeypatch.setattr(cloud_observe, "STREAM_BYTES", 1 << 20)
    evidence = client.observe("while True: write('x' * 65536)", timeout=20)
    assert seen(evidence) == ("unavailable", "output_limit", None)
    assert gone(client.launch()["pid"])


@needs_tmux
def test_a_killed_observer_leaves_no_terminal_behind(client, tmp_path, monkeypatch):
    monkeypatch.setattr(cloud_observe, "WATCHDOG_SECONDS", 1)
    client.play("signal.signal(signal.SIGHUP, signal.SIG_DFL); idle()")
    terminal = cloud_observe.Terminal([shutil.which("codex"), SESSION], tmp_path, 0.5)
    with terminal:
        limit = time.monotonic() + 10
        while not client.recorded("launch") and time.monotonic() < limit:
            time.sleep(0.05)
        pid = client.launch()["pid"]
        # Nothing here closes it: the server's own limit has to.
        while not gone(pid) and time.monotonic() < limit:
            time.sleep(0.05)
        assert gone(pid)


def test_claude_and_missing_programs_are_reported_without_a_launch(
    tmp_path, monkeypatch
):
    ran = tmp_path / "ran"
    binary = tmp_path / "claude"
    binary.write_text(f"#!/bin/sh\ntouch {ran}\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    claude = observe("claude", "session_fixture01", cwd=tmp_path)
    assert seen(claude) == ("unavailable", "unsupported_provider", None)
    assert not ran.exists()
    codex = observe("codex", SESSION, cwd=tmp_path)
    assert seen(codex) == ("unavailable", "client_missing", None)
    binary.rename(tmp_path / "codex")
    codex = observe("codex", SESSION, cwd=tmp_path)
    assert seen(codex) == ("unavailable", "terminal_missing", None)
    assert not ran.exists()


@pytest.mark.parametrize(
    ("provider", "session", "timeout"),
    [
        ("gemini", SESSION, 1),
        ("codex", "--last", 1),
        ("codex", "a saved name", 1),
        ("codex", SESSION.replace("-", ""), 1),
        ("codex", SESSION.upper(), 1),
        ("codex", None, 1),
        ("claude", "--teleport", 1),
        ("codex", SESSION, 0),
        ("codex", SESSION, float("nan")),
        ("codex", SESSION, float("inf")),
    ],
)
def test_ambiguous_requests_are_refused(tmp_path, provider, session, timeout):
    with pytest.raises(ValueError):
        observe(provider, session, cwd=tmp_path, timeout=timeout)


def recorded(*chunks):
    signals = Signals(SESSION)
    for chunk in chunks:
        signals.feed(chunk)
    return signals


READY = f"\x1b]0;{SESSION[:29]}... | Ready\x07".encode()
WORKING = f"\x1b]0;{SESSION[:29]}... | Working\x07".encode()
FOOTER = f"\x1b[49;1H\x1b[39;49m  \x1b[2m{SESSION}\x1b[0m".encode()


def state(name):
    return f"\x1b]7501;state={name}:app=codex\x1b\\".encode()


def test_sequences_survive_any_split():
    stream = FOOTER + WORKING + state("working") + READY + state("done")
    whole = recorded(stream)
    assert classify(whole, False) == ("terminal", None)
    assert classify(recorded(*(bytes([b]) for b in stream)), False) == (
        "terminal",
        None,
    )


def test_an_unfinished_sequence_is_held_within_a_bound():
    signals = recorded(b"\x1b]0;" + b"x" * 100_000, b"y" * 100_000)
    assert len(signals._tail) <= cloud_observe.SEQUENCE_BYTES
    signals.feed(b"\x07" + FOOTER + READY + state("idle"))
    assert classify(signals, False) == ("idle", None)


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        # A state replayed on attach says nothing about a turn that was watched.
        ([FOOTER, READY, state("done")], ("idle", None)),
        ([FOOTER, READY, state("error")], ("unavailable", "client_error")),
        # The two sources have to agree.
        ([FOOTER, READY, state("working")], ("not_loaded", "unsettled")),
        ([FOOTER, WORKING, state("idle")], ("not_loaded", "unsettled")),
        ([FOOTER, READY, state("clear")], ("not_loaded", "unsettled")),
        ([FOOTER, READY], ("not_loaded", "no_client_state")),
        ([READY, state("idle")], ("unavailable", "identity_unconfirmed")),
        # The ID outside the footer rows is conversation text.
        (
            [FOOTER.replace(b"[49;", b"[20;"), READY, state("idle")],
            ("unavailable", "identity_unconfirmed"),
        ),
        (
            [FOOTER, READY.replace(b"01a2", b"01a3"), state("idle")],
            ("unavailable", "identity_mismatch"),
        ),
        # A turn of another thread does not end this one.
        (
            [
                FOOTER,
                WORKING.replace(b"01a2", b"01a3"),
                state("working"),
                READY,
                state("done"),
            ],
            ("idle", None),
        ),
    ],
)
def test_states_need_every_signal(chunks, expected):
    assert classify(recorded(*chunks), False) == expected
