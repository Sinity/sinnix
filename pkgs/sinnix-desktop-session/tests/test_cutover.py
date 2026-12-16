"""Cutover rehearsals on disposable processes, terminals and databases."""

import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import termios
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).parents[3] / "scripts"
LOADER = importlib.machinery.SourceFileLoader(
    "desktop_session_cutover", str(SCRIPTS / "sinnix-desktop-session")
)
session = importlib.util.module_from_spec(
    importlib.util.spec_from_loader(LOADER.name, LOADER)
)
LOADER.exec_module(session)

BOOT = "c" * 32
CLAUDE = "11111111-1111-4111-8111-111111111111"
CODEX = "22222222-2222-4222-8222-222222222222"
PROC = Path("/proc")

# A raw-mode TUI that dies on SIGTERM without restoring its terminal, like an
# agent harness killed mid-screen.
AGENT = """
import signal, sys, termios, time
attributes = termios.tcgetattr(0)
attributes[3] &= ~(termios.ECHO | termios.ICANON)
termios.tcsetattr(0, termios.TCSANOW, attributes)
sys.stdout.write("\\x1b[?1049h"); sys.stdout.flush()
if sys.argv[1] == "ignore":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
while True:
    time.sleep(1)
"""


class Agent:
    def __init__(self, harness, ident, behaviour="die"):
        self.master, self.slave = os.openpty()
        self.terminal = os.ttyname(self.slave)
        self.process = subprocess.Popen(
            [sys.executable, "-c", AGENT, behaviour],
            stdin=self.slave,
            stdout=self.slave,
            stderr=self.slave,
            start_new_session=True,
        )
        deadline = time.monotonic() + 10
        while termios.tcgetattr(self.slave)[3] & termios.ECHO:
            assert time.monotonic() < deadline, "fixture agent never entered raw mode"
            time.sleep(0.02)
        pid = self.process.pid
        self.record = {
            "agent": harness,
            "session": ident,
            "cwd": "/fixture/work",
            "process": {"pid": pid, "start": session.stat_fields(PROC, pid)[19]},
            "socket": "/fixture/kitty-1",
            "owner": "fixture",
            "window_id": pid,
            "terminal": self.terminal,
        }

    def alive(self):
        return self.process.poll() is None

    def echo(self):
        return bool(termios.tcgetattr(self.slave)[3] & termios.ECHO)

    def close(self):
        if self.alive():
            self.process.kill()
        self.process.wait()
        os.close(self.master)
        os.close(self.slave)


@pytest.fixture
def agents():
    made = []

    def make(*args):
        made.append(Agent(*args))
        return made[-1]

    yield make
    for agent in made:
        agent.close()


@pytest.fixture
def rig(tmp_path, monkeypatch):
    commands = []

    def call(*argv):
        commands.append(argv)
        return ""

    monkeypatch.setattr(session, "call", call)
    runtime = tmp_path / "run"
    runtime.mkdir()
    marker = tmp_path / "migrated"

    def plan(**overrides):
        return {
            "id": "1",
            "preflight": [["true"]],
            "migrate": ["touch", str(marker)],
            "grace": 10,
            "reboot": False,
            "message": None,
            **overrides,
        }

    return SimpleNamespace(
        root=tmp_path / "state",
        runtime=runtime,
        commands=commands,
        marker=marker,
        plan=plan,
        report=lambda: session.get_json(tmp_path / "state/cutover-1.json"),
        resumes=lambda: [argv for argv in commands if "send-text" in argv],
    )


def use_agents(monkeypatch, *agents):
    monkeypatch.setattr(session, "check_destination", lambda *_: True)
    monkeypatch.setattr(
        session, "live_agents", lambda runtime, proc: [a.record for a in agents]
    )


def test_cutover_stops_restores_migrates_and_continues_each_session_once(
    rig, agents, monkeypatch
):
    claude, codex = agents("claude", CLAUDE), agents("codex", CODEX)
    use_agents(monkeypatch, claude, codex)
    assert session.run_cutover(rig.plan(), rig.root, BOOT, rig.runtime, PROC) == 0
    report = rig.report()
    assert report["status"] == "migration-succeeded"
    assert rig.marker.exists()
    assert not claude.alive() and not codex.alive()
    assert [row["stop"] for row in report["agents"]] == ["stopped", "stopped"]
    assert [row["terminal"] for row in report["agents"]] == ["restored"] * 2
    assert claude.echo() and codex.echo()
    resumes = rig.resumes()
    assert [argv[-1].split()[:3] for argv in resumes] == [
        ["claude", "--resume", CLAUDE],
        ["codex", "resume", CODEX],
    ]
    assert all("migration-succeeded" in argv[-1] for argv in resumes)
    assert [row["continuation"]["status"] for row in report["agents"]] == [
        "resumed-in-place"
    ] * 2
    assert not session.cutover_active(rig.runtime)
    assert (rig.root / "cutover-1.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("missing_sudo", [True, False])
def test_failed_preflight_touches_no_agent(
    rig, agents, monkeypatch, tmp_path, missing_sudo
):
    agent = agents("codex", CODEX)
    use_agents(monkeypatch, agent)
    if missing_sudo:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        sudo = bin_dir / "sudo"
        sudo.write_text("#!/bin/sh\necho 'sudo: a password is required' >&2\nexit 1\n")
        sudo.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
        preflight = [["sudo", "-n", "true"]]
    else:
        preflight = [["true"], ["test", "-d", str(tmp_path / "missing-destination")]]
    plan = rig.plan(preflight=preflight)
    assert session.run_cutover(plan, rig.root, BOOT, rig.runtime, PROC) == 1
    assert rig.report()["status"] == "preflight-failed"
    assert agent.alive() and not agent.echo()
    assert not rig.marker.exists()
    assert rig.resumes() == []


def test_exited_or_reused_process_is_not_signalled(rig, agents, monkeypatch):
    gone, reused = agents("claude", CLAUDE), agents("codex", CODEX)
    gone.process.kill()
    gone.process.wait()
    reused.record["process"]["start"] = "0"
    use_agents(monkeypatch, gone, reused)
    assert session.run_cutover(rig.plan(), rig.root, BOOT, rig.runtime, PROC) == 0
    report = rig.report()
    assert [row["stop"] for row in report["agents"]] == ["already-exited"] * 2
    assert reused.alive()
    assert report["status"] == "migration-succeeded"
    assert len(rig.resumes()) == 2


def test_agent_outliving_grace_is_reported_and_blocks_migration(
    rig, agents, monkeypatch
):
    first, stubborn, later = (
        agents("claude", CLAUDE),
        agents("codex", CODEX, "ignore"),
        agents("codex", "33333333-3333-4333-8333-333333333333"),
    )
    use_agents(monkeypatch, first, stubborn, later)
    plan = rig.plan(grace=0.3)
    assert session.run_cutover(plan, rig.root, BOOT, rig.runtime, PROC) == 1
    report = rig.report()
    assert report["status"] == "stop-incomplete"
    assert [row["stop"] for row in report["agents"]] == ["stopped", "still-running"]
    assert stubborn.alive() and later.alive()
    assert not rig.marker.exists()
    # Only the conversation that was actually stopped continues.
    assert [argv[-1].split()[2] for argv in rig.resumes()] == [CLAUDE]


def test_interrupted_copy_keeps_original_authority(rig, agents, monkeypatch, tmp_path):
    original, destination = tmp_path / "original.db", tmp_path / "copy.db"
    with sqlite3.connect(original) as db:
        db.execute("create table turns (n integer)")
        db.executemany("insert into turns values (?)", [(n,) for n in range(50)])
    pointer = tmp_path / "current"
    pointer.symlink_to(original)
    copier = """
import os, signal, sqlite3, sys
source, target = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
source.backup(target, pages=1, progress=lambda *_: os.kill(os.getpid(), signal.SIGINT))
os.replace(sys.argv[3] + ".new", sys.argv[3])
"""
    agent = agents("codex", CODEX)
    use_agents(monkeypatch, agent)
    plan = rig.plan(
        migrate=[
            sys.executable,
            "-c",
            copier,
            str(original),
            str(destination),
            str(pointer),
        ]
    )
    assert session.run_cutover(plan, rig.root, BOOT, rig.runtime, PROC) == 1
    report = rig.report()
    assert report["status"] == "migration-interrupted"
    assert report["migration"] == {"status": "interrupted", "signal": "SIGINT"}
    assert pointer.resolve() == original
    with sqlite3.connect(original) as db:
        assert db.execute("pragma integrity_check").fetchone() == ("ok",)
        assert db.execute("select count(*) from turns").fetchone() == (50,)
    (resume,) = rig.resumes()
    assert "migration-interrupted" in resume[-1]


def test_competing_cutover_snapshot_and_resume_wait(rig, agents, monkeypatch, tmp_path):
    agent = agents("codex", CODEX)
    use_agents(monkeypatch, agent)
    with session.cutover_hold(rig.runtime) as held:
        assert held and session.cutover_active(rig.runtime)
        assert session.run_cutover(rig.plan(), rig.root, BOOT, rig.runtime, PROC) == 1
        assert rig.report()["status"] == "another-cutover-active"
        assert agent.alive()
        session.snapshot(rig.root, BOOT, PROC, rig.runtime)
        assert not list(rig.root.glob("snapshot-*.json"))
        assert rig.commands == []
        launched = []
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(
            session.os, "execv", lambda exe, argv: launched.append(argv)
        )
        monkeypatch.chdir(tmp_path)
        session.reopen_terminal(tmp_path, "codex", CODEX, None, rig.runtime)
        assert launched == [[str(tmp_path / ".local/bin/sinnix-captured-shell")]]
    assert not session.cutover_active(rig.runtime)


def test_reboot_cutover_publishes_the_pre_stop_conversations(rig, agents, monkeypatch):
    agent = agents("codex", CODEX)
    use_agents(monkeypatch, agent)
    pane = {
        "title": "Codex",
        "cwd": "/fixture/work",
        "agent": "codex",
        "session": CODEX,
    }
    monkeypatch.setattr(session, "kitty_inventory", lambda runtime: [])
    monkeypatch.setattr(
        session,
        "kitty_windows",
        lambda *_: [
            {"class": "kitty", "workspace": 2, "tabs": [{"title": "", "panes": [pane]}]}
        ],
    )
    monkeypatch.setattr(session, "call", lambda *argv: "[]")
    reboots = []
    plan = rig.plan(reboot=True, message="Continue the storage cutover.")
    assert (
        session.run_cutover(
            plan, rig.root, BOOT, rig.runtime, PROC, reboot=lambda: reboots.append(1)
        )
        == 0
    )
    assert reboots == [1]
    assert not agent.alive()
    saved = session.read_snapshot(rig.root, BOOT)
    (published,) = saved["kitty"][0]["tabs"][0]["panes"]
    assert published["continue_with"].startswith(
        "Continue the storage cutover. Cutover 1 ended: migration-succeeded."
    )
    text = session.kitty_session(saved["kitty"][0], "/fixture/desktop-session")
    assert "'--message=Continue the storage cutover. Cutover 1 ended" in text
    assert rig.report()["agents"][0]["continuation"] == {"status": "after-reboot"}


def test_start_runs_preflight_then_a_collected_transient_unit(
    rig, monkeypatch, tmp_path
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    args = SimpleNamespace(
        preflight=["false"],
        sudo=False,
        grace=5,
        reboot=False,
        message=None,
        migrate=["true"],
    )
    with pytest.raises(SystemExit, match="preflight failed"):
        session.start_cutover(args, rig.runtime)
    assert rig.commands == []
    args.preflight = ["true"]
    session.start_cutover(args, rig.runtime)
    (launch,) = rig.commands
    assert launch[:3] == ("systemd-run", "--user", "--collect")
    plan_path = Path(launch[-1])
    assert launch[-2] == "cutover-run"
    assert session.get_json(plan_path)["migrate"] == ["true"]
    assert plan_path.stat().st_mode & 0o777 == 0o600


def test_manual_writer_blocks_migration_and_cannot_enter_during_copy(rig, monkeypatch):
    use_agents(monkeypatch)
    lock = rig.runtime / "sinnix-agent-writers.lock"
    with lock.open("a") as writer:
        session.fcntl.flock(writer, session.fcntl.LOCK_SH)
        assert session.run_cutover(rig.plan(), rig.root, BOOT, rig.runtime, PROC) == 1
        assert rig.report()["migration"]["status"] == "not-started"
        assert not rig.marker.exists()
    source = rig.runtime / "original.db"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
        db.execute("INSERT INTO sessions VALUES (?)", (CODEX,))
    probe = """
import fcntl, sqlite3, sys
with open(sys.argv[1], "a") as writer:
    try:
        fcntl.flock(writer, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        with sqlite3.connect(sys.argv[2]) as source, sqlite3.connect(sys.argv[3]) as target:
            source.backup(target)
    else:
        sys.exit("a second writer entered during migration")
"""
    plan = rig.plan(
        migrate=[sys.executable, "-c", probe, str(lock), str(source), str(rig.marker)]
    )
    assert session.run_cutover(plan, rig.root, BOOT, rig.runtime, PROC) == 0
    with sqlite3.connect(rig.marker) as copied:
        assert copied.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert copied.execute("SELECT id FROM sessions").fetchall() == [(CODEX,)]
    with lock.open("a") as writer:
        session.fcntl.flock(writer, session.fcntl.LOCK_SH | session.fcntl.LOCK_NB)


def test_resume_refuses_occupied_pane_and_never_replays_timeout(
    rig, agents, monkeypatch
):
    agent = agents("codex", CODEX).record
    agent["shell"] = {"pid": 123, "start": "1"}
    monkeypatch.setattr(session, "kitty_owner", lambda *_: "fixture")
    fields = ["0"] * 20
    fields[2], fields[5], fields[19] = "123", "456", "1"
    monkeypatch.setattr(session, "stat_fields", lambda *_: fields)
    actions = []

    def command(*args):
        if args[-1] == "ls":
            return json.dumps([{"tabs": [{"windows": [{"id": agent["window_id"]}]}]}])
        actions.append(args[4])
        raise subprocess.TimeoutExpired(args, 5)

    monkeypatch.setattr(session, "call", command)
    assert session.resume_in_place(agent, "continue")["status"] == "not-resumed"
    assert actions == []
    fields[5] = "123"
    monkeypatch.setattr(os, "readlink", lambda path: agent["terminal"])
    assert session.resume_in_place(agent, "continue")["status"] == "unconfirmed"
    assert actions == ["send-text"]
