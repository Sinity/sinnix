"""Copies that a made-up Claude client makes in a real private terminal."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
import test_claude_copies
import test_cloud
import test_cloud_capture
from agentctl import claude_copies, claude_teleport
from conftest import child_environment
from test_claude_copies import (
    COMPACTED,
    OTHER,
    RESUMED,
    TALK,
    answer,
    bound,
    launched,
    raw,
    record,
    said,
    stamp,
)
from test_cloud import cloud, until
from test_cloud_capture import capture, later, log_of
from test_cloud_follow import QUEUED, SESSION
from test_cloud_observe import gone

checkout, client = test_cloud.checkout, test_cloud.client
host, claude = test_cloud_capture.host, test_claude_copies.claude

pytestmark = pytest.mark.skipif(
    shutil.which("tmux") is None, reason="needs tmux, an agentctl runtime dependency"
)

# The screen of Claude Code 2.1.358 with an open conversation: the input line stands
# between two rules, its cursor is hidden, and commands are offered above it.
CLIENT = r"""
import json, re, signal, tty

def note(name, value):
    with (state / "seen.jsonl").open("a") as out:
        out.write(json.dumps([name, value]) + "\n")

for name in ("SIGHUP", "SIGTERM", "SIGINT"):
    signal.signal(getattr(signal, name), lambda *_: note("signal", 1))
tty.setraw(0)
session, here = words[-1], Path.cwd()
folder = Path(os.environ["CLAUDE_CONFIG_DIR"], "projects")
folder /= re.sub("[^A-Za-z0-9]", "-", str(here))
git = lambda *argv: subprocess.run(
    ["git", *argv], capture_output=True, text=True).stdout.split()
note("start", dict(
    argv=words, pid=os.getpid(), cwd=str(here), names=sorted(os.listdir(here)),
    environment=sorted(name for name in os.environ if name.startswith("CLAUDE")),
    origin=git("remote", "get-url", "origin"), branch=git("branch", "--show-current"),
    fetch=git("config", "remote.origin.fetch"), mode=oct(here.parent.stat().st_mode)))
LOADED = ["❯ /review this, please", "● Done.", "  ⎿  Session resumed"]
shown, typed, offers = LOADED, "", []
LIST = ["  ❯ /branch            Create a branch of the conversation", "    /code   Review"]

def draw(rows=None, line=True):
    global shown
    shown = shown if rows is None else rows
    rule, out = "─" * 200, "\x1b[?25l\x1b[2J"
    for number, row in enumerate(shown, 1):
        out += f"\x1b[{number};1H{row}"
    if line:
        for number, row in enumerate(offers, 47 - len(offers)):
            out += f"\x1b[{number};1H{row}"
        out += f"\x1b[47;1H{rule}\x1b[48;1H❯\u00a0{typed}\x1b[49;1H{rule}"
        out += f"\x1b[50;1H  ⏸ plan mode on\x1b[48;{3 + len(typed)}H"
    sys.stdout.write(out)
    sys.stdout.flush()

def written(name="copy", tail=""):
    now = time.time()
    made = time.strftime("%Y-%m-%dT%H:%M:%S.", time.gmtime(now))
    made += f"{int(now % 1 * 1000):03}Z"
    found = (state / "records" / session).read_text().replace("MADE", made)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.jsonl").write_text(found + tail)

def keys():
    key = os.read(0, 1024).decode()
    note("key", key)
    return key

def serve(enter=lambda text: None, echo=lambda text: text):
    global typed, offers
    while True:
        key = keys()
        if key == "\r":
            text, typed, offers = typed, "", []
            enter(text)
        else:
            typed += echo(key)
            offers = LIST if typed.startswith("/") else []
        draw()

def leave(text, status=1):
    sys.stdout.write("\x1b[2J\x1b[1;1H" + text + "\r\n")
    sys.stdout.flush()
    os._exit(status)
"""
QUESTION = [
    *("Autocompact now defaults to 400k tokens", ""),
    *("  ❯ Apply (all models)", "    Keep it", "", "  enter to confirm · esc to close"),
]


class Client:
    """The made-up client, what the provider has, and what was done to the client."""

    def __init__(self, root: Path, install: Any) -> None:
        self.root, self.install = root, install
        (root / "records").mkdir()

    def has(self, *records: dict, session: str = SESSION) -> None:
        """What a copy of this session has. The hosted part of it is an hour old."""
        dated = [
            one | {"timestamp": stamp(number - 60) if hosted else "MADE"}
            for number, one in enumerate(records)
            for hosted in [one.get("remoteSourced")]
        ]
        (self.root / "records" / session).write_bytes(raw(*dated))

    def plays(self, scene: str) -> None:
        self.install(CLIENT + textwrap.dedent(scene))

    def seen(self, what: str) -> list[Any]:
        path = self.root / "seen.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        return [value for name, value in map(json.loads, lines) if name == what]

    def asked(self) -> list[str]:
        """The sessions that a client was started for since the last call."""
        found = [one["argv"][-1] for one in self.seen("start")]
        (self.root / "seen.jsonl").unlink(missing_ok=True)
        return found


@pytest.fixture
def teleport(client, claude, host, tmp_path, monkeypatch) -> Client:
    for name, value in {
        "SECONDS": 6.0,
        "SETTLE_SECONDS": 0.2,
        "ECHO_SECONDS": 1.0,
        "STAY_SECONDS": 0.1,
        "POLL_SECONDS": 0.05,
    }.items():
        monkeypatch.setattr(claude_teleport, name, value)
    runtime = tmp_path / "run"
    runtime.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude.root.parent))
    for name in claude_teleport.INHERITED:
        monkeypatch.setenv(name, "1")
    host.uses(teleport=True)
    found = Client(tmp_path, client)
    found.has(*TALK, bound(), RESUMED)
    return found


def left(teleport: Client) -> list[Path]:
    """What is still there of the clones and the terminals."""
    clones = (teleport.root / "run").glob("agentctl-*")
    return [*clones, *Path("/tmp").glob("agentctl-observe-*")]


def refs(checkout: Path) -> str:
    argv = ["git", "for-each-ref", "--include-root-refs"]
    return subprocess.run(argv, cwd=checkout, capture_output=True, text=True).stdout


# --- one copy ---


def test_a_client_that_writes_by_itself_gets_no_key(
    client, teleport, host, capsys, checkout
) -> None:
    launched(client, capsys)
    before = refs(checkout)
    teleport.plays("draw(); written(); serve()")
    code, done = capture(capsys)
    assert (code, done["new"]) == (0, {"agentctl-submissions": 1, "claude-teleport": 1})
    (began,) = teleport.seen("start")
    # No tool server, no way in from elsewhere, no hook, and nothing it may change.
    assert began["argv"] == [
        *("--strict-mcp-config", "--settings", claude_teleport.SETTINGS),
        *("--permission-mode", "plan", "--teleport", SESSION),
    ]
    assert json.loads(claude_teleport.SETTINGS) == {
        "remoteControlAtStartup": False,
        "disableAllHooks": True,
    }
    assert began["environment"] == ["CLAUDE_CONFIG_DIR"]
    # The clone has nothing of the checkout but its commit, and it is private.
    assert (began["names"], began["branch"], began["mode"]) == (
        *([".git"], ["main"], "0o40700"),
    )
    assert began["origin"] == ["https://github.com/Test/project.git"]
    assert began["fetch"] == ["+refs/heads/main:refs/remotes/origin/main"]
    assert Path(began["cwd"]).name == "project"
    assert teleport.seen("key") == [] and teleport.seen("signal") == []
    assert gone(began["pid"]) and not left(teleport) and refs(checkout) == before
    # The delivered copy is the client's own file, which stays where it was.
    (own,) = (teleport.root / "claude" / "projects").rglob("*.jsonl")
    (name,) = [
        name
        for name, about in host.delivered("claude", SESSION).items()
        if about["method"] == claude_copies.METHOD
    ]
    assert (host.snapshots / "claude" / SESSION / name).read_bytes() == own.read_bytes()
    assert log_of(done, SESSION)["state"] == "partial"


def test_a_client_that_waits_for_it_gets_one_local_command(
    client, teleport, capsys
) -> None:
    launched(client, capsys)
    teleport.plays("draw(); serve(lambda text: text == '/branch' and written())")
    _, done = capture(capsys)
    assert done["new"]["claude-teleport"] == 1
    assert teleport.seen("key") == ["/", "branch", "\r"]


def test_a_copy_that_starts_at_a_compaction_is_ready_too(
    client, teleport, capsys
) -> None:
    launched(client, capsys)
    teleport.has(*COMPACTED, answer(12, "Yes."), bound())
    teleport.plays(
        """
        draw(["  Loaded from the session's last compaction, so the messages it "
              "summarized aren't here."])
        written(); serve()
        """
    )
    _, done = capture(capsys)
    assert done["new"]["claude-teleport"] == 1
    assert "compacted" in log_of(done, SESSION)["reasons"]


def test_a_branch_with_the_same_records_is_no_second_copy(
    client, teleport, host, capsys
) -> None:
    launched(client, capsys)
    own = [
        record("cost-state", 9, here=True, totalCostUSD=0, modelUsage={}),
        record("system", 10, here=True, subtype="local_command", content="Branched"),
    ]
    tail = raw(*own).decode()
    teleport.plays(f"draw(); written(); written('branch', {tail!r}); serve()")
    _, done = capture(capsys)
    assert done["new"]["claude-teleport"] == 1
    _, done = capture(capsys)
    assert done["new"] == {} and not done["problems"]
    assert len(list((teleport.root / "claude" / "projects").rglob("*.jsonl"))) == 2


# --- what must not happen ---


def reason(done: dict[str, Any]) -> str | None:
    """Why the reader rests."""
    return done["totals"]["readers"]["claude"].get("reason")


@pytest.mark.parametrize(
    ("scene", "keys"),
    [
        # Nothing is typed as long as the client does not wait for a message.
        ("draw([*LOADED, '✻ Working…'], line=False); keys()", []),
        ("draw(['Loading the session']); keys()", []),
        ("typed = 'a draft'; draw(); keys()", []),
        # The line shows something else, or another command would be taken.
        ("draw(); serve(echo=str.upper)", ["/", "branch"]),
        ("draw(); serve(echo=lambda key: key + ' ')", ["/"]),
        (
            "LIST = ['  ❯ /branches   Mine', *LIST[1:]]; draw(); serve()",
            ["/", "branch"],
        ),
        # A question comes up under the first key.
        (
            "draw(); keys(); draw(['  ❯ 1. Yes', '    2. No'], line=False); keys()",
            ["/"],
        ),
    ],
)
def test_enter_follows_only_the_exact_command(
    client, teleport, capsys, monkeypatch, scene, keys
) -> None:
    monkeypatch.setattr(claude_teleport, "SECONDS", 2.0)
    launched(client, capsys)
    teleport.plays(f"{scene}\nkeys()")
    code, done = capture(capsys)
    assert teleport.seen("key") == keys
    assert "claude-teleport" not in done["new"]
    assert reason(done) == ("input_line_differs" if keys else "timeout")
    assert gone(teleport.seen("start")[0]["pid"]) and not left(teleport)
    # A client that behaves otherwise needs somebody. A slow one may not.
    assert code == (3 if keys else 0)


def test_a_question_is_never_answered(client, teleport, capsys, monkeypatch) -> None:
    monkeypatch.setattr(claude_teleport, "SECONDS", 1.0)
    launched(client, capsys)
    teleport.plays(f"draw({QUESTION!r}, line=False); keys()")
    code, done = capture(capsys)
    assert (code, reason(done)) == (3, "client_asks_something")
    assert done["notices"] == ["claude: client_asks_something"]
    assert teleport.seen("key") == [] and not left(teleport)
    # Until somebody has answered it, the reader rests, longer each time.
    assert capture(capsys)[1]["notices"] == [] and len(teleport.asked()) == 1


@pytest.mark.parametrize(
    "own",
    [
        answer(1, "Hello.", here=True),
        record("cost-state", 1, here=True, totalCostUSD=0.01, totalAPIDuration=900),
    ],
)
def test_a_client_that_used_a_model_is_not_started_again(
    client, teleport, capsys, monkeypatch, own
) -> None:
    launched(client, capsys)
    teleport.has(*TALK, bound(), own)
    teleport.plays("draw(); written(); serve()")
    code, done = capture(capsys)
    assert (code, reason(done)) == (3, "model_was_used")
    assert teleport.asked() == [SESSION]
    # The copy is there all the same, and it is delivered from the local history.
    cloud("adopt", "claude", OTHER, "fixture")
    capsys.readouterr()
    later(monkeypatch, days=30)
    code, done = capture(capsys)
    assert (code, done["new"]) == (0, {"claude-teleport": 1})
    assert reason(done) == "model_was_used" and teleport.asked() == []
    assert done["waiting"] == 0  # nothing that another run would do
    # Only a person can make it read again.
    teleport.has(*TALK, bound(OTHER), RESUMED, session=OTHER)
    _, done = capture(capsys, OTHER)
    assert teleport.asked() == [OTHER] and reason(done) is None


# --- what goes wrong ---


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Error: Your session has expired. Please run /login to sign in", "signed_out"),
        ("Cloud sessions are disabled by your organization's policy", "not_available"),
        ("Failed to fetch session from Sessions API: Bad gateway", "unavailable"),
        ("Segmentation fault", "client_exited"),
    ],
)
def test_an_obstacle_for_every_session_stops_the_reader(
    client, teleport, capsys, text, expected
) -> None:
    launched(client, capsys)
    assert cloud("adopt", "claude", OTHER, "fixture") == 0
    capsys.readouterr()
    teleport.plays(f"leave({text!r})")
    code, done = capture(capsys)
    assert reason(done) == expected and len(teleport.asked()) == 1
    assert code == (0 if expected == "unavailable" else 3)
    assert "private" not in json.dumps(done)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Error: Session not found: session_X", "not_found"),
        (
            "Couldn't load the history of cloud session session_X.",
            "history_unavailable",
        ),
        ("Run claude --teleport session_X from a checkout of a/b.", "other_repository"),
    ],
)
def test_a_session_without_a_history_does_not_stop_the_reader(
    client, teleport, capsys, text, expected
) -> None:
    launched(client, capsys)
    cloud("adopt", "claude", OTHER, "fixture")
    capsys.readouterr()
    teleport.has(*TALK, bound(OTHER), RESUMED, session=OTHER)
    teleport.plays(
        f"if session == '{SESSION}': leave({text!r})\ndraw(); written(); serve()"
    )
    code, done = capture(capsys)
    assert (code, reason(done)) == (0, None)
    assert log_of(done, SESSION)["reasons"] == [expected]
    assert log_of(done, OTHER)["state"] == "partial"


def test_a_cutover_holds_the_reader_back_without_a_failure(
    client, teleport, capsys, monkeypatch
) -> None:
    launched(client, capsys)
    teleport.plays("leave('clients are held back', 75)")
    code, done = capture(capsys)
    assert (code, reason(done)) == (0, "clients_held_back")
    assert log_of(done, SESSION)["trouble"] is None
    # The next run may try at once. Only if it lasts, somebody hears of it.
    teleport.asked()
    assert capture(capsys)[0] == 0 and teleport.asked() == [SESSION]
    later(monkeypatch, hours=7)
    assert capture(capsys)[1]["notices"] == ["claude: clients_held_back"]


@pytest.mark.parametrize("tail", ["none", "torn"])
def test_without_a_whole_file_there_is_no_copy(
    client, teleport, capsys, monkeypatch, tail
) -> None:
    monkeypatch.setattr(claude_teleport, "SECONDS", 2.0)
    launched(client, capsys)
    torn = 'written(tail=\'{"type": "us\')' if tail == "torn" else ""
    teleport.plays(f"draw(); {torn}\nserve()")
    code, done = capture(capsys)
    assert (code, reason(done)) == (3, "no_copy_written")
    assert "claude-teleport" not in done["new"]
    # What the client left is found like any other copy, up to its last whole line.
    news = capture(capsys)[1]["new"]
    assert news == ({"claude-teleport": 1} if tail == "torn" else {})


def test_a_copy_of_another_session_is_set_aside_for_good(
    client, teleport, host, capsys, config
) -> None:
    launched(client, capsys)
    teleport.has(*TALK, bound(OTHER), RESUMED)
    teleport.plays("draw(); written(); serve()")
    _, done = capture(capsys)
    assert log_of(done, SESSION)["reasons"] == ["names_another_session"]
    assert [one["reasons"] for one in done["unbound"]] == [["names_another_session"]]
    assert list((config.state_dir / "cloud" / "unbound").rglob("*.jsonl"))
    # The local search that meets the file later does not take it for the other's.
    _, done = capture(capsys)
    assert done["new"] == {} and not (host.snapshots / "claude" / OTHER).exists()


def test_a_repository_that_is_not_here_starts_no_client(
    client, teleport, capsys, checkout
) -> None:
    launched(client, capsys)
    teleport.plays("draw(); written(); serve()")
    origin = ["git", "remote", "set-url", "origin", "git@github.com:Test/moved.git"]
    subprocess.run(origin, cwd=checkout, check=True)
    code, done = capture(capsys)
    assert log_of(done, SESSION)["reasons"] == ["no_local_checkout"]
    assert code == 0 and teleport.asked() == [] and not left(teleport)


# --- how often ---


def test_no_client_is_started_unless_this_is_turned_on(
    client, teleport, host, capsys
) -> None:
    launched(client, capsys)
    teleport.plays("draw(); written(); serve()")
    host.uses(teleport=None)
    _, done = capture(capsys)
    assert done["totals"]["readers"]["claude"] == {"off": True}
    assert capture(capsys, SESSION)[1]["new"] == {}
    host.uses(teleport=True)
    _, done = capture(capsys, "--dry-run")
    assert [one["read"] for one in done["sessions"]] == ["now"]
    assert teleport.asked() == []


def test_one_run_reads_a_few_sessions_and_the_next_one_goes_on(
    client, teleport, capsys
) -> None:
    names = [f"session_01Many{number}" for number in range(5)]
    for name in names:
        assert cloud("adopt", "claude", name, "fixture") == 0
        teleport.has(*TALK, bound(name), RESUMED, session=name)
    capsys.readouterr()
    teleport.plays("draw(); written(); serve()")
    _, done = capture(capsys)
    first = teleport.asked()
    assert (len(first), done["waiting"]) == (3, 2)
    assert (len(capture(capsys, "--limit", "1")[1]["new"]), len(teleport.asked())) == (
        1,
        1,
    )
    capture(capsys)
    assert len(teleport.asked()) == 1
    assert capture(capsys)[1]["new"] == {} and teleport.asked() == []


def test_a_session_is_copied_again_only_after_something_happened(
    client, teleport, host, capsys, monkeypatch
) -> None:
    launched(client, capsys)
    teleport.plays("draw(); written(); serve()")
    capture(capsys)
    assert teleport.asked() == [SESSION]
    before = host.files()
    with monkeypatch.context() as patch:
        for days in (1, 30, 300):
            later(patch, days=days)
            capture(capsys)
    assert teleport.asked() == [] and host.files() == before
    # A message to the session is a sign. Two copies are still an hour apart.
    client(QUEUED)
    assert cloud("send", SESSION, "--message", "go on") == 0
    capsys.readouterr()
    teleport.plays("draw(); written(); serve()")
    capture(capsys)
    assert teleport.asked() == []
    with monkeypatch.context() as patch:
        later(patch, minutes=61)
        # The session said nothing since, so there is no other log of it.
        _, done = capture(capsys)
        assert teleport.asked() == [SESSION]
        assert "claude-teleport" not in done["new"]
        assert "messages_missing" in log_of(done, SESSION)["reasons"]
        capture(capsys)
        assert teleport.asked() == []


def test_a_copy_that_ends_within_a_turn_is_followed_by_another(
    client, teleport, host, capsys, monkeypatch
) -> None:
    launched(client, capsys)
    teleport.has(*TALK, said(3, "go on"), bound(), RESUMED)
    teleport.plays("draw(); written(); serve()")
    _, done = capture(capsys)
    assert "mid_turn" in log_of(done, SESSION)["reasons"]
    assert teleport.asked() == [SESSION]
    capture(capsys)
    assert teleport.asked() == []
    teleport.has(*TALK, said(3, "go on"), answer(4, "Yes."), bound(), RESUMED)
    with monkeypatch.context() as patch:
        later(patch, minutes=62)
        _, done = capture(capsys)
        assert teleport.asked() == [SESSION] and done["new"] == {"claude-teleport": 1}
        # Both copies are kept. The turn has ended, so nothing calls for a third.
        assert host.methods("claude", SESSION).count("claude-teleport") == 2
        later(patch, hours=30)
        capture(capsys)
        assert teleport.asked() == []


def test_a_stopped_run_ends_the_client_and_removes_the_clone(
    client, teleport, capsys
) -> None:
    launched(client, capsys)
    teleport.plays("draw(['Loading'], line=False); keys()")
    names = ("AGENTCTL_CONFIG", "XDG_RUNTIME_DIR", "CLAUDE_CONFIG_DIR")
    run = subprocess.Popen(
        [sys.executable, "-m", "agentctl.cli", "cloud", "capture"],
        env=child_environment(**{name: os.environ[name] for name in names}),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pid = until(lambda: teleport.seen("start"))[0]["pid"]
    os.kill(run.pid, signal.SIGTERM)
    assert run.wait(20) == 128 + signal.SIGTERM
    until(lambda: gone(pid))
    assert not left(teleport)
