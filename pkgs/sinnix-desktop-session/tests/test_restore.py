import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[3] / "scripts"
LOADER = importlib.machinery.SourceFileLoader(
    "desktop_session", str(SCRIPTS / "sinnix-desktop-session")
)
session = importlib.util.module_from_spec(
    importlib.util.spec_from_loader(LOADER.name, LOADER)
)
LOADER.exec_module(session)
LAUNCH = re.compile(
    r'hl\.dispatch\(hl\.dsp\.exec_cmd\((?P<command>"(?:[^"\\]|\\\d{3})*")'
    r'(?:, \{ workspace = (?P<rule>"[^"]*") \})?\)\)'
)


def lua_value(literal):
    """Decode the Lua decimal escapes the launcher writes."""
    return re.sub(r"\\(\d{3})", lambda m: chr(int(m[1])), literal[1:-1])


BOOT = "a" * 32
PREVIOUS = "b" * 32
CLAUDE = "11111111-1111-4111-8111-111111111111"
CODEX = "22222222-2222-4222-8222-222222222222"
STARTED_AT = "2026-01-05T00:01:00+00:00"


def process(proc, pid, parent, group, leader, tty, foreground, cwd, argv=None):
    entry = proc / str(pid)
    entry.mkdir(parents=True)
    fields = ["S", str(parent), str(group), str(leader), str(tty), str(foreground)] + [
        "0"
    ] * 14
    (entry / "stat").write_text(f"{pid} (synthetic) " + " ".join(fields))
    (entry / "cwd").symlink_to(cwd)
    if argv:
        (entry / "cmdline").write_bytes(
            b"\0".join(word.encode() for word in argv) + b"\0"
        )
    return entry


def pane(pid, title):
    return {"pid": pid, "title": title, "cwd": "/fixture/original", "is_active": True}


@pytest.fixture
def desktop(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    for root, cwd, agent in [
        (30, "/fixture/one", 33),
        (40, "/fixture/two", 43),
        (50, "/fixture/plain", 0),
    ]:
        process(proc, root, 100, root, root, 10, root, "/fixture/original")
        process(
            proc,
            root + 1,
            root,
            root,
            root,
            10,
            root,
            "/fixture/original",
            ["asciinema"],
        )
        process(
            proc,
            root + 2,
            root + 1,
            root + 2,
            root + 2,
            11,
            agent or root + 2,
            cwd,
            ["zsh"],
        )
        if agent:
            entry = process(
                proc,
                agent,
                root + 2,
                agent,
                root + 2,
                11,
                agent,
                cwd,
                ["codex" if agent == 43 else "claude"],
            )
            if agent == 43:
                (entry / "fd").mkdir()
                (entry / "fd/3").symlink_to(
                    f"/fixture/rollout-2026-01-05T00-00-00-{CODEX}.jsonl"
                )
    registry = tmp_path / "claude/sessions"
    registry.mkdir(parents=True)
    (registry / "33.json").write_text(
        json.dumps(
            {
                "pid": 33,
                "sessionId": CLAUDE,
                "cwd": "/fixture/one",
                "kind": "interactive",
                "procStart": "0",
            }
        )
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(registry.parent))
    windows = [
        {
            "wm_class": "kitty",
            "tabs": [
                {
                    "is_active": True,
                    "title": "Tools $HOME",
                    "windows": [pane(pid, title)],
                }
            ],
        }
        for pid, title in ((30, "Claude"), (40, "Codex"), (50, "Plain"))
    ]
    clients = [
        {
            "pid": 100,
            "class": "kitty",
            "title": title,
            "workspace": {"id": workspace},
            "at": [1, 2],
            "size": [3, 4],
        }
        for title, workspace in (("Plain", 3), ("Claude", 3), ("Codex", 7))
    ]
    clients.append({"pid": 200, "class": "google-chrome"})
    monkeypatch.setattr(
        session,
        "kitty_inventory",
        lambda _: [(100, Path("kitty-100"), "owner", windows)],
    )
    monkeypatch.setattr(session, "previous_boot", lambda: PREVIOUS)
    return proc, clients


def test_snapshot_restore_native_session_grammar(tmp_path, monkeypatch, desktop):
    proc, clients = desktop
    root, runtime = tmp_path / "state", tmp_path / "run"
    runtime.mkdir()
    commands = []
    active = [
        {
            "task_id": n,
            "job_id": f"fixture-{n}",
            "phase": phase,
            "started_at": STARTED_AT,
        }
        for n, phase in (
            (10, "running"),
            (11, "running"),
            (12, "queued"),
            (13, "running"),
        )
    ]

    def call(*argv):
        commands.append(argv)
        if argv == ("hyprctl", "-j", "clients"):
            return json.dumps(clients)
        if argv[:3] == ("agentctl", "job", "list"):
            return json.dumps(active)
        if argv[:3] == ("agentctl", "job", "get"):
            if argv[3] == "13":
                return json.dumps({"phase": "succeeded"})
            return json.dumps(
                {
                    "phase": "cancelled",
                    "queue_present": True,
                    "started_at": STARTED_AT,
                    "result": "Killed",
                }
            )
        if argv[:4] == ("agentctl", "job", "retry", "11"):
            raise RuntimeError("the launch did not declare retry_after_reboot")
        return "ok"

    monkeypatch.setattr(session, "call", call)
    session.snapshot(root, PREVIOUS, proc, runtime)
    snapshot = session.read_snapshot(root, PREVIOUS)
    assert [w["workspace"] for w in snapshot["kitty"]] == [3, 7, 3]
    assert snapshot["kitty"][0]["geometry"] == {"at": [1, 2], "size": [3, 4]}
    assert snapshot["kitty"][0]["tabs"][0]["panes"][0]["process"] == {
        "pid": 33,
        "start": "0",
    }
    assert snapshot["chrome"]
    assert len(snapshot["jobs"]) == 4
    assert (next(root.glob("snapshot-*.json")).stat().st_mode & 0o777) == 0o600
    assert (root.stat().st_mode & 0o777) == 0o700
    # A current-boot snapshot must not win over the previous boot's data.
    session.put_json(
        root / f"snapshot-9999999999999999999-{BOOT}.json",
        {**snapshot, "boot_id": BOOT, "kitty": [], "chrome": False},
    )
    session.restore(root, BOOT, runtime, "/fixture/desktop-session")
    expressions = [argv[2] for argv in commands if argv[:2] == ("hyprctl", "eval")]
    parsed = [LAUNCH.fullmatch(expression) for expression in expressions]
    assert all(parsed), expressions
    assert [lua_value(match["rule"]) for match in parsed] == [
        "3 silent",
        "7 silent",
        "3 silent",
    ]
    launches = [lua_value(match["command"]) for match in parsed]
    # Ask the actual Kitty parser for its parsed program arguments, not just
    # whether the file happens to contain an ID or a directory.
    parse = """
from pathlib import Path
from kitty.config import defaults
from kitty.session import parse_session
import json, sys
saved = list(parse_session(Path(sys.argv[-1]).read_text(), defaults))
print(json.dumps([[tab.name, [pane.launch_spec.args for pane in tab.windows]]
                  for window in saved for tab in window.tabs]))
"""
    expected = [
        ["/fixture/desktop-session", "terminal", "/fixture/one", "claude", CLAUDE],
        ["/fixture/desktop-session", "terminal", "/fixture/two", "codex", CODEX],
        ["/fixture/desktop-session", "terminal", "/fixture/plain"],
    ]
    for launch, want in zip(launches, expected, strict=True):
        name = shlex.split(launch)[-1]
        result = subprocess.run(
            ["kitty", "+runpy", parse, name], capture_output=True, check=True, text=True
        )
        assert json.loads(result.stdout) == [["Tools $HOME", [want]]]
    assert ("sinnix-chrome",) in commands
    assert [
        argv[3] for argv in commands if argv[:3] == ("agentctl", "job", "retry")
    ] == ["10", "11"]
    notice = next(argv[-1] for argv in commands if argv[0] == "notify-send")
    assert "fixture-10" in notice and "fixture-11" in notice
    report = session.get_json(root / "restore.json")
    assert [job["status"] for job in report["jobs"]] == ["retried", "reported"]
    before = list(commands)
    session.restore(root, BOOT, runtime, "/fixture/desktop-session")
    assert commands == before


def test_failed_launch_degrades_keeps_inputs_and_retries_only_failures(
    tmp_path, monkeypatch, desktop
):
    proc, clients = desktop
    root, runtime = tmp_path / "state", tmp_path / "run"
    runtime.mkdir()
    launched = []
    refuse = {"7 silent"}

    def call(*argv):
        if argv == ("hyprctl", "-j", "clients"):
            return json.dumps(clients)
        if argv[:3] == ("agentctl", "job", "list"):
            return "[]"
        if argv[:2] == ("hyprctl", "eval"):
            rule = lua_value(LAUNCH.search(argv[2])["rule"])
            if rule in refuse:
                return "compositor busy"
            launched.append(rule)
        return "ok"

    monkeypatch.setattr(session, "call", call)
    session.snapshot(root, PREVIOUS, proc, runtime)
    with pytest.raises(RuntimeError, match="1 Kitty windows"):
        session.restore(root, BOOT, runtime, "/fixture/desktop-session")
    report = session.get_json(root / "restore.json")
    assert report["status"] == "restored-with-errors"
    assert report["failed_windows"] == [1]
    assert "compositor busy" in report["errors"][0]
    # The new boot's minute snapshots must not expire the recovery input.
    for _ in range(session.SNAPSHOTS_TO_KEEP + 2):
        session.snapshot(root, BOOT, proc, runtime)
    assert (root / report["snapshot"]).exists()
    assert launched == ["3 silent", "3 silent"]

    refuse.clear()
    session.restore(root, BOOT, runtime, "/fixture/desktop-session")
    assert launched[2:] == ["7 silent"]
    report = session.get_json(root / "restore.json")
    assert report["status"] == "restored" and report["failed_windows"] == []
    assert report["kitty_windows_started"] == 3


def test_snapshot_keeps_kitty_window_on_unnumbered_workspace(
    tmp_path, monkeypatch, desktop
):
    proc, clients = desktop
    clients[1]["workspace"] = {
        "address": "special:scratch",
        "type": "special",
        "name": "special:scratch",
    }

    def call(*argv):
        if argv == ("hyprctl", "-j", "clients"):
            return json.dumps(clients)
        if argv[:3] == ("agentctl", "job", "list"):
            return "[]"
        return "active"

    monkeypatch.setattr(session, "call", call)
    root = tmp_path / "state"
    session.snapshot(root, BOOT, proc, tmp_path)
    windows = session.read_snapshot(root, BOOT)["kitty"]
    assert [window["workspace"] for window in windows] == [None, 7, 3]
    assert windows[0]["tabs"][0]["panes"][0]["session"] == CLAUDE


def test_no_snapshot_from_previous_boot(tmp_path, monkeypatch):
    def unexpected(*argv):
        raise AssertionError(argv)

    monkeypatch.setattr(session, "call", unexpected)
    monkeypatch.setattr(session, "previous_boot", lambda: PREVIOUS)
    session.put_json(
        tmp_path / f"snapshot-1-{'c' * 32}.json", {"boot_id": "c" * 32, "kitty": []}
    )
    session.restore(tmp_path, BOOT, tmp_path, "/fixture/session")
    assert (
        session.get_json(tmp_path / "restore.json")["status"]
        == "no-previous-boot-snapshot"
    )


def test_snapshot_requires_active_graphical_target(tmp_path, monkeypatch):
    def inactive(*argv):
        assert argv == ("systemctl", "--user", "is-active", "graphical-session.target")
        raise RuntimeError("inactive")

    monkeypatch.setattr(session, "call", inactive)
    root = tmp_path / "state"
    with pytest.raises(RuntimeError, match="inactive"):
        session.snapshot(root, BOOT, tmp_path, tmp_path)
    assert not root.exists()


@pytest.mark.parametrize("status", [0, 1])
def test_reboot_requires_successful_snapshot(tmp_path, status):
    shell = Path(shutil.which("bash"))
    stub = tmp_path / "systemctl"
    stub.write_text(
        f'#!{shell}\nprintf \'%s\\n\' "$*" >> "$COMMANDS"\n'
        f"if [[ $1 == --user ]]; then exit {status}; fi\n"
    )
    stub.chmod(0o755)
    commands = tmp_path / "commands"
    proc = subprocess.run(
        [shell, str(SCRIPTS / "sinnix-reboot")],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "COMMANDS": str(commands),
        },
    )
    assert proc.returncode == status
    expected = ["--user start sinnix-desktop-snapshot.service"]
    assert commands.read_text().splitlines() == (
        expected if status else [*expected, "reboot"]
    )


@pytest.mark.parametrize(
    ("harness", "ident", "resume"),
    [
        ("claude", CLAUDE, f'claude --resume {CLAUDE}; exec "$SHELL"'),
        ("codex", CODEX, f'codex resume {CODEX}; exec "$SHELL"'),
    ],
)
def test_terminal_resumes_inside_the_captured_shell(
    tmp_path, monkeypatch, harness, ident, resume
):
    commands = []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        session.os, "execv", lambda exe, argv: commands.append((exe, argv))
    )
    cwd = tmp_path / "repository with spaces"
    cwd.mkdir()
    shell = str(tmp_path / ".local/bin/sinnix-captured-shell")
    with monkeypatch.context() as directory:
        directory.chdir(cwd.parent)
        session.reopen_terminal(cwd, harness, ident)
        assert Path.cwd() == cwd
        assert commands == [(shell, [shell, "-ic", resume])]
        session.reopen_terminal(tmp_path / "gone", harness, ident)
        assert Path.cwd() == tmp_path
        assert commands[-1] == (shell, [shell])


def test_lua_string_round_trips_quotes_and_control_characters():
    value = 'kitty --session "/run/a b"\\x\n'
    literal = session.lua_string(value)
    assert "\n" not in literal and literal.count('"') == 2
    assert lua_value(literal) == value


def test_restore_reports_hyprland_refusal(tmp_path, monkeypatch, desktop):
    proc, clients = desktop

    def call(*argv):
        if argv == ("hyprctl", "-j", "clients"):
            return json.dumps(clients)
        if argv[:3] == ("agentctl", "job", "list"):
            return "[]"
        if argv[:2] == ("hyprctl", "eval"):
            raise RuntimeError("error: unknown effect")
        return "ok"

    monkeypatch.setattr(session, "call", call)
    root, runtime = tmp_path / "state", tmp_path / "run"
    runtime.mkdir()
    session.snapshot(root, PREVIOUS, proc, runtime)
    with pytest.raises(RuntimeError):
        session.restore(root, BOOT, runtime, "/fixture/desktop-session")
    report = session.get_json(root / "restore.json")
    assert report["kitty_windows_started"] == 0
    assert report["errors"][0] == (
        "Kitty window 1 could not be started: error: unknown effect"
    )


def test_snapshot_removes_temporaries_left_by_an_earlier_boot(
    tmp_path, monkeypatch, desktop
):
    proc, clients = desktop

    def call(*argv):
        if argv == ("hyprctl", "-j", "clients"):
            return json.dumps(clients)
        if argv[:3] == ("agentctl", "job", "list"):
            return "[]"
        return "active"

    monkeypatch.setattr(session, "call", call)
    root = tmp_path / "state"
    root.mkdir()
    stale = root / f".snapshot-1-{PREVIOUS}.json.atomic-tmp-0123"
    current = root / f".snapshot-2-{BOOT}.json.atomic-tmp-4567"
    stale.write_text("{")
    current.write_text("{")
    session.snapshot(root, BOOT, proc, tmp_path)
    assert not stale.exists()
    assert current.exists()


def test_work_rechecks_terminal_owner_and_pins_attempt(tmp_path, monkeypatch):
    socket = tmp_path / "kitty-fixture-10"
    pane = {"id": 7, "title": "shell", "foreground_processes": [{"cmdline": ["make"]}]}
    windows = [{"wm_class": "terminal", "tabs": [{"windows": [pane]}]}]
    owner = "boot:10:21:55"
    monkeypatch.setattr(
        session, "kitty_inventory", lambda _: [(10, socket, owner, windows)]
    )
    monkeypatch.setattr(session, "kitty_owner", lambda *_: owner)
    calls = []
    client = {"pid": 10, "class": "terminal", "address": "0xabc"}
    clients = [client]

    def run(*cmd):
        calls.append(cmd)
        if cmd == ("hyprctl", "-j", "clients"):
            return json.dumps(clients)
        if cmd == ("hyprctl", "-j", "activewindow"):
            return json.dumps(client)
        return "ok" if cmd[:2] == ("hyprctl", "eval") else "{}"

    monkeypatch.setattr(session, "call", run)
    monkeypatch.setattr(session, "conversations", lambda: [])
    monkeypatch.setattr(session, "hosted_destinations", lambda: [])
    row, missing = session.work_rows(tmp_path)
    assert row["title"] == "make"
    assert missing["title"] == "AgentCTL unavailable"
    session.open_work(tmp_path, row["id"])
    assert calls[3] == (
        "kitten",
        "@",
        "--to",
        f"unix:{socket}",
        "focus-window",
        "--match",
        "id:7",
    )
    assert calls[-2] == (
        "hyprctl",
        "eval",
        'hl.dispatch(hl.dsp.focus({ window = "address:0xabc" }))',
    )
    assert calls[-1] == ("hyprctl", "-j", "activewindow")
    clients.append(dict(client, address="0xdef"))
    before = len(calls)
    with pytest.raises(RuntimeError, match="ambiguous"):
        session.open_work(tmp_path, row["id"])
    assert calls[before:] == [("hyprctl", "-j", "clients")]
    owner = "boot:10:99:88"
    with pytest.raises(RuntimeError, match="stale"):
        session.open_work(tmp_path, row["id"])
    assert len(calls) == before + 1

    def launch(*args):
        assert args[-5:] == ("7", "--job-id", "run-id", "--attempt", "3")
        raise SystemExit

    monkeypatch.setattr(os, "execlp", launch)
    with pytest.raises(SystemExit):
        session.open_work(tmp_path, "job:7:run-id:3")


def test_work_pins_browser_page_and_exact_conversation(monkeypatch, tmp_path):
    browser = {"webSocketDebuggerUrl": "ws://localhost/devtools/browser/one"}
    page = {"id": "ABC", "url": "https://chatgpt.com/c/first", "title": "Example"}
    focused = []
    window = {
        "class": "google-chrome",
        "title": "Example - Google Chrome",
        "address": "0xa1",
    }
    clients = [
        window,
        {"class": "google-chrome", "title": "Other - Google Chrome", "address": "0xb2"},
    ]
    hyprland = []
    monkeypatch.setattr(session.time, "sleep", lambda _: None)

    def chrome(tool, command, *args):
        if tool == "hyprctl":
            hyprland.append((command, *args))
            if args == ("clients",):
                return json.dumps(clients)
            if args == ("activewindow",):
                return json.dumps(window)
            return "ok"
        assert tool == "sinnix-chrome-control"
        if command == "status":
            return json.dumps(browser)
        if command == "list-tabs":
            return json.dumps([page, dict(page, url="https://chatgpt.com/")])
        assert command == "activate"
        focused.append(args)

    monkeypatch.setattr(session, "call", chrome)
    (row,) = session.conversations()
    assert "unknown" in row["subtitle"]
    assert "first" not in row["id"]
    # CDP activation alone leaves the compositor where it was; the Work row
    # focuses the one Chrome client showing the activated page.
    session.open_work(tmp_path, row["id"])
    assert (
        "eval",
        'hl.dispatch(hl.dsp.focus({ window = "address:0xa1" }))',
    ) in hyprland
    # A second window showing the same title is ambiguous: nothing is focused.
    clients.append(dict(window, address="0xc3"))
    hyprland.clear()
    with pytest.raises(RuntimeError, match="ambiguous"):
        session.open_work(tmp_path, row["id"])
    assert not [call for call in hyprland if call[0] == "eval"]
    clients.pop()
    focused.clear()
    session.open_work(tmp_path, row["id"])
    for field, value in (("url", "https://chatgpt.com/c/other"), ("id", "DEF")):
        original = page[field]
        page[field] = value
        with pytest.raises(RuntimeError, match="stale"):
            session.open_work(tmp_path, row["id"])
        page[field] = original
    browser["webSocketDebuggerUrl"] += "-restarted"
    with pytest.raises(RuntimeError, match="stale"):
        session.open_work(tmp_path, row["id"])
    assert focused == [("ABC",)]


def test_delegated_is_private_and_pins_process(tmp_path, monkeypatch):
    item = {
        "owner": "reader",
        "pid": 40,
        "project": "fixture",
        "harness": "claude",
        "claims": ["demo-1"],
        "state": "weekly quota",
        "cwd": "/sensitive",
        "progress_age_seconds": 61,
    }
    monkeypatch.setattr(session, "call", lambda *args: json.dumps([item]))
    view = session.delegated()
    assert view["attention"] == 1 and view["working"] == 0
    assert "/sensitive" not in json.dumps(view)
    assert view["jobs"] is None
    ref = view["owners"][0]["id"]
    item.update(pid=41, state="working", progress_age_seconds=305)
    assert session.owner_row(item)["state"] == "working, no progress 5m"
    commands = []

    def launch(*args):
        commands.append(args)
        raise SystemExit

    monkeypatch.setattr(session.os, "execlp", launch)
    with pytest.raises(SystemExit):
        session.open_work(tmp_path, ref)
    assert commands[0][-4:] == ("watch", "reader", "--pid", "40")


def test_network_wait_and_recovery(monkeypatch):
    owner = {
        "owner": "reader",
        "pid": 40,
        "harness": "codex",
        "claims": [],
        "state": "reconnecting",
        "progress_age_seconds": 1200,
    }
    monkeypatch.setattr(session, "call", lambda *args: json.dumps([owner]))
    view = session.delegated()
    assert view["attention"] == 1 and view["working"] == 0
    assert view["owners"][0]["title"] == "reader · reconnecting"
    owner.update(state="working", progress_age_seconds=2)
    view = session.delegated()
    assert view["attention"] == 0 and view["working"] == 1


def test_owner_wait_and_attempt(monkeypatch, tmp_path):
    owner = {
        "owner": "reader",
        "pid": 40,
        "project": "fixture",
        "harness": "codex",
        "claims": ["demo-1"],
        "claim_titles": ["Measure ingestion"],
        "state": "waiting for job 7 (running)",
        "progress_age_seconds": 302,
        "progress_kind": "function_call_output",
    }
    job = {
        "task_id": 7,
        "job_id": "demo-a",
        "attempt": 2,
        "group": "desktop",
        "phase": "running",
        "project": "fixture",
        "operation": "measure",
        "terminal": False,
    }

    def read(*args):
        return json.dumps(
            [owner]
            if args[1] == "ls"
            else {"jobs": [job], "omitted": {"total": 0, "active": 0}}
        )

    monkeypatch.setattr(session, "call", read)
    view = session.delegated()
    row = view["owners"][0]
    assert row["assignment"] == "demo-1  Measure ingestion"
    assert row["waiting"] == "#7 · fixture:measure · running"
    assert row["progress"].endswith("tool result 5m ago")
    assert view["working"] == view["attention"] == 0
    monkeypatch.setattr(session.time, "time", lambda: 180)
    job.update(
        phase="waiting",
        waiting_for="waiting for measurement #44",
        started_at="1970-01-01T00:00:00+00:00",
    )
    waiting = session.delegated()
    assert waiting["owners"][0]["waiting"] == "measurement #44 · 3m wait"
    assert waiting["owners"][0]["title"] == "reader · #7 · fixture:measure"
    assert waiting["owners"][0]["job"] == "job:7:demo-a:2"
    assert "measurement" in waiting["jobs"][0]["subtitle"]
    assert waiting["queued"] == 1 and waiting["running"] == 0
    commands = []

    def launch(*args):
        commands.append(args)
        raise SystemExit

    monkeypatch.setattr(session.os, "execlp", launch)
    with pytest.raises(SystemExit):
        session.open_work(tmp_path, view["jobs"][0]["id"])
    assert commands[0][-6:] == ("logs", "7", "--job-id", "demo-a", "--attempt", "2")


def test_overview_uses_the_archive_headline_even_without_counts(monkeypatch):
    import runpy

    overview = runpy.run_path(str(SCRIPTS / "sinnix-overview"))
    spec = (["polylogue", "status", "--json"], overview["archive"])
    headline = {
        "state": "up_to_date",
        "words": "up to date",
        "line": "up to date · 1 running",
    }
    value = {
        "headline": headline,
        "running": {
            "waiting": 0,
            "sessions": [{"session": "codex:fixture", "state": "working"}],
        },
    }
    reply = {"outcome": "ok", "value": value}

    def status(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 5 if reply["outcome"] == "degraded" else 0, json.dumps(reply).encode()
        )

    monkeypatch.setattr(subprocess, "run", status)
    assert overview["read"](spec) == {
        "summary": "up to date",
        "detail": "up to date · 1 running",
        "lines": ["codex   working"],
        "alert": False,
    }
    value["running"] = {"error": "private-detail"}
    headline.update(
        state="working",
        words="importing files",
        line="importing files · running unavailable",
    )
    reading = overview["read"](spec)
    assert reading["summary"] == "importing files"
    assert reading["lines"] == []
    reply.update(outcome="degraded", missing=["private-detail"])
    headline.update(
        state="problem",
        words="private-detail",
        line="private-detail",
        problems=["private-detail"],
    )
    reading = overview["read"](spec)
    assert reading["alert"] and reading["summary"] != "Unavailable"
    assert "private-detail" not in json.dumps(reading)


def test_transient_runs_are_not_queue_jobs():
    import runpy

    runs = runpy.run_path(str(SCRIPTS / "sinnix-overview"))["runs"]
    unit = """Id={name}.service
Transient=yes
ActiveState=active
SubState={state}
Result=success
ExecMainStatus=0
FreezerState={freezer}
InvocationID=0123456789abcdef0123456789abcdef"""
    data = runs(
        "\n\n".join(
            unit.format(name=n, state=s, freezer=f)
            for n, s, f in [
                ("export-frozen", "exited", "running"),
                ("measure", "running", "running"),
                ("agentctl-example", "running", "running"),
                ("paused", "running", "frozen-by-parent"),
            ]
        )
    )
    assert data["running"] == 1
    paused, running, done = data["rows"]
    assert paused["alert"] and "frozen" in paused["subtitle"]
    assert running["running"] and running["title"] == "measure"
    assert (
        not done["running"] and "active/exited · success · status 0" == done["subtitle"]
    )


def test_blocked_release_progress_and_recovery(monkeypatch, tmp_path):
    owner = {
        "owner": "release",
        "pid": 42,
        "harness": "codex",
        "claims": [],
        "state": "waiting for job 8 (queued)",
    }
    job = {
        "task_id": 8,
        "job_id": "sample",
        "attempt": 1,
        "group": "check",
        "phase": "queued",
        "wait": {"reason": "dependencies", "waiting_for": [6]},
        "terminal": False,
    }
    monkeypatch.setattr(
        session,
        "call",
        lambda *args: json.dumps(
            [owner]
            if args[1] == "ls"
            else {"jobs": [job], "omitted": {"total": 0, "active": 0}}
        ),
    )
    view = session.delegated()
    assert view["attention"] == 1 and view["owners"][0]["waiting"] == "dependencies #6"
    assert view["owners"][0]["job"] == "job:8:sample:1"
    log = tmp_path / "log"
    log.write_text("private")
    job.pop("wait")
    job.update(
        phase="running",
        started_at=session.datetime.now().isoformat(),
        log_path=str(log),
    )
    owner.update(state="waiting for job 8 (running)")
    view = session.delegated()
    assert view["attention"] == 0 and "log updated" in view["jobs"][0]["progress"]
    assert "private" not in json.dumps(view) and str(log) not in json.dumps(view)
