"""Drive the actual ZLE client through a terminal without network access."""

import base64
import errno
import fcntl
import os
import pty
import select
import signal
import struct
import sys
import termios
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

EDITOR = os.environ.get("SINNIX_SHELL_AI_TEST_EDITOR") or (
    Path(__file__).resolve().parents[3] / "dots/zsh/shell-ai.zsh"
)
PROPOSE, ASK, DIAGNOSE = b"\x18\x01", b"\x18q", b"\x18f"
INSPECT, INSERT, CANCEL = b"\x18\x10", b"\x18\x19", b"\x18\x07"
DUMP = b"\x18\x1a"
EXECUTION = "00000000-0000-7000-8000-000000000001"
PROPOSAL = "printf '%s\n' 'żółć 🙂 $(touch forbidden)'\n"

FIXTURE = r"""
import base64
import os
from pathlib import Path
import sys
import time

root = Path(os.environ["TEST_ROOT"])
output = sys.stdout.buffer
proposal = os.environ["TEST_PROPOSAL"]
encoded = base64.b64encode(proposal.encode())
pending_at_insert = False
withdraw_at_insert = False

for raw in sys.stdin.buffer:
    fields = raw.rstrip(b"\n").decode().split("\t")
    with (root / "requests").open("a") as log:
        log.write(raw.decode())
    if fields[0] == "insert":
        if pending_at_insert:
            (root / "checking-insert").touch()
            deadline = time.monotonic() + 5
            while not (root / "release-insert").exists():
                assert time.monotonic() < deadline
                time.sleep(0.01)
        if withdraw_at_insert:
            reason = base64.b64encode(b"Execution evidence changed")
            output.write(f"{fields[1]}\twithdraw\t".encode() + reason + b"\n")
        else:
            output.write(f"{fields[1]}\tinsert\t".encode() + encoded + b"\n")
        output.flush()
        (root / "insert-replied").touch()
        continue
    if fields[0] == "accept":
        request = fields[1]
        output.write(f"{request}\tstatus\tc3ludGhldGljIHJlY2VpcHQ=\n".encode())
        output.flush()
    if fields[0] != "request":
        continue
    _, request, mode, execution, cwd, prompt = fields
    assert execution == "00000000-0000-7000-8000-000000000001"
    assert base64.b64decode(cwd)
    prompt = base64.b64decode(prompt).decode()
    if mode == "ask":
        output.write(f"{request}\tanswer\tc3ludGhldGljIGFuc3dlcg==\n".encode())
        output.flush()
        continue
    pending_at_insert = prompt == "insert-pending"
    withdraw_at_insert = prompt == "insert-withdrawn"
    frame = f"{request}\tcommand\t".encode() + encoded + b"\n"
    if prompt == "wrong":
        frame = b"999:999:999\tcommand\t" + encoded + b"\n"
    if prompt == "oversize":
        frame = f"{request}\tcommand\t".encode() + b"A" * 16400 + b"\n"
    if prompt in {"partial", "abrupt"}:
        output.write(frame[:22])
        output.flush()
        (root / "partial").touch()
        if prompt == "abrupt":
            os._exit(0)
        deadline = time.monotonic() + 5
        while not (root / "release").exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        frame = frame[22:]
    output.write(frame)
    output.flush()
    (root / "complete").touch()
"""


class Editor:
    def __init__(self, root, keymap):
        self.root = root
        self.dump_path = root / "buffer"
        bridge = root / "bridge"
        bridge.write_text(f"#!{sys.executable}\n" + FIXTURE)
        bridge.chmod(0o700)
        (root / ".zshrc").write_text(r"""
PROMPT='fixture> '
bindkey "$TEST_KEYMAP"
unsetopt beep
for plugin in "${TEST_AUTOSUGGEST:-}" "${TEST_HIGHLIGHT:-}"; do
  [[ ! -r $plugin ]] || source "$plugin"
done
typeset -g SINEX_LAST_EXECUTION=00000000-0000-7000-8000-000000000001
source "$TEST_EDITOR"
_dump_buffer() {
  { print -rn -- "$BUFFER" | base64 -w0; print; } >> "$TEST_ROOT/buffer"
}
zle -N _dump_buffer
for map in emacs viins vicmd; do
  bindkey -M "$map" '^X^Z' _dump_buffer
done
""")
        env = {
            "PATH": os.environ["PATH"],
            **{
                key: os.environ[key]
                for key in ("TEST_AUTOSUGGEST", "TEST_HIGHLIGHT")
                if key in os.environ
            },
            "HOME": str(root),
            "ZDOTDIR": str(root),
            "TERM": "xterm-256color",
            "LC_ALL": "C.UTF-8",
            "SINNIX_SHELL_AI_RUNTIME": str(bridge),
            "TEST_ROOT": str(root),
            "TEST_EDITOR": str(EDITOR),
            "TEST_KEYMAP": keymap,
            "TEST_PROPOSAL": PROPOSAL,
        }
        self.transcript = bytearray()
        self.pid, self.master = pty.fork()
        if self.pid == 0:
            os.chdir(root)
            os.execvpe("zsh", ["zsh", "-di"], env)
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 120, 0, 0))

    def send(self, data):
        os.write(self.master, data)

    def read(self, timeout=0.025):
        if not select.select([self.master], [], [], timeout)[0]:
            return True
        try:
            data = os.read(self.master, 4096)
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            return False
        self.transcript.extend(data)
        return bool(data)

    def expect(self, text, timeout=2):
        deadline = time.monotonic() + timeout
        while (
            text not in self.transcript and time.monotonic() < deadline and self.read()
        ):
            pass
        assert text in self.transcript, (text, self.transcript.decode(errors="replace"))
        del self.transcript[: self.transcript.index(text) + len(text)]

    def wait(self, predicate, timeout=2):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            self.read()
        assert predicate(), self.transcript.decode(errors="replace")

    def buffer(self, expected, timeout=2):
        def entries():
            return (
                self.dump_path.read_bytes().splitlines()
                if self.dump_path.exists()
                else []
            )

        count = len(entries())
        self.send(DUMP)
        self.wait(lambda: len(entries()) > count, timeout)
        assert base64.b64decode(entries()[count]).decode() == expected

    def records(self):
        path = self.root / "requests"
        return (
            [line.split("\t") for line in path.read_text().splitlines()]
            if path.exists()
            else []
        )

    def close(self):
        try:
            self.send(b"\x03")
            try:
                self.expect(b"fixture> ", timeout=0.4)
            except AssertionError:
                pass
            self.send(b"exit\r")
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and self.read():
                pass
        finally:
            os.close(self.master)
            if not os.waitpid(self.pid, os.WNOHANG)[0]:
                os.kill(self.pid, signal.SIGKILL)
                os.waitpid(self.pid, 0)


@contextmanager
def open_editor(root, mode="-e"):
    editor = Editor(root, mode)
    try:
        editor.expect(b"fixture> ")
        yield editor
    finally:
        editor.close()


@pytest.mark.parametrize("keymap,undo", [("-e", b"\x1f"), ("-v", b"\x1bu")])
def test_insertion_is_explicit_literal_and_undoable(tmp_path, keymap, undo):
    with open_editor(tmp_path, keymap) as editor:
        editor.send(b"original" + PROPOSE)
        editor.expect(b"Ctrl-X Ctrl-Y inserts")
        editor.buffer("original")
        editor.send(INSPECT + INSERT)
        editor.expect(b"synthetic receipt")
        editor.buffer(PROPOSAL)
        editor.send(undo)
        editor.buffer("original")
        assert not (tmp_path / "forbidden").exists()
        editor.wait(lambda: len(editor.records()) >= 4)
        request, inspect, insert, accepted = editor.records()[:4]
        assert inspect == ["inspect", request[1]]
        assert insert == ["insert", request[1]]
        assert accepted == ["accept", request[1]]


@pytest.mark.parametrize("change", [b"x\x7f", b"\x02", CANCEL])
def test_partial_frame_does_not_block_or_revive_a_stale_proposal(tmp_path, change):
    with open_editor(tmp_path) as editor:
        editor.send(b"partial" + PROPOSE)
        editor.wait(lambda: (tmp_path / "partial").exists())
        editor.send(change)
        editor.buffer("partial", timeout=0.4)
        (tmp_path / "release").touch()
        editor.wait(lambda: (tmp_path / "complete").exists())
        editor.send(INSERT)
        editor.buffer("partial")
        editor.wait(lambda: any(row[0] == "cancel" for row in editor.records()))


@pytest.mark.parametrize("prompt", ["wrong", "abrupt", "oversize"])
def test_invalid_or_incomplete_frame_cannot_insert(tmp_path, prompt):
    with open_editor(tmp_path) as editor:
        editor.send(prompt.encode() + PROPOSE)
        if prompt == "wrong":
            editor.wait(lambda: (tmp_path / "complete").exists())
        else:
            editor.expect(b"connection closed")
        editor.send(INSERT)
        editor.buffer(prompt)


def test_new_prompt_epoch_cancels_and_accepts_empty_diagnose(tmp_path):
    with open_editor(tmp_path) as editor:
        editor.send(b"partial" + PROPOSE)
        editor.wait(lambda: (tmp_path / "partial").exists())
        # Redisplay another prompt without executing the old editing buffer.
        editor.send(b"\x03")
        editor.expect(b"fixture> ")
        editor.send(b"partial")
        (tmp_path / "release").touch()
        editor.wait(lambda: (tmp_path / "complete").exists())
        editor.send(INSERT)
        editor.buffer("partial")
        editor.send(b"\x15" + DIAGNOSE)
        editor.expect(b"Ctrl-X Ctrl-Y inserts")
        requests = [row for row in editor.records() if row[0] == "request"]
        assert requests[-1][2] == "diagnose"
        assert not base64.b64decode(requests[-1][-1])
        assert requests[-1][1].split(":")[0] != requests[0][1].split(":")[0]


def test_answer_does_not_insert(tmp_path):
    with open_editor(tmp_path) as editor:
        editor.send(ASK)
        editor.expect(b"synthetic answer")
        editor.send(INSERT)
        editor.buffer("")


@pytest.mark.parametrize(
    "edit,buffer", [(b"-edited", "insert-pending-edited"), (b"x\x7f", "insert-pending")]
)
def test_editor_changes_while_insert_is_waiting_for_authorization(
    tmp_path, edit, buffer
):
    with open_editor(tmp_path) as editor:
        editor.send(b"insert-pending" + PROPOSE)
        editor.expect(b"Ctrl-X Ctrl-Y inserts")
        editor.send(INSERT)
        editor.wait(lambda: (tmp_path / "checking-insert").exists())
        editor.send(edit)
        editor.buffer(buffer)
        (tmp_path / "release-insert").touch()
        editor.wait(lambda: (tmp_path / "insert-replied").exists())
        editor.buffer(buffer)
        assert not any(row[0] == "accept" for row in editor.records())


def test_withdrawn_proposal_cannot_insert(tmp_path):
    with open_editor(tmp_path) as editor:
        editor.send(b"insert-withdrawn" + PROPOSE)
        editor.expect(b"Ctrl-X Ctrl-Y inserts")
        editor.send(INSERT)
        editor.expect(b"Execution evidence changed")
        editor.send(INSERT)
        editor.expect(b"No current Shell AI proposal")
        editor.buffer("insert-withdrawn")
        assert not any(row[0] == "accept" for row in editor.records())
