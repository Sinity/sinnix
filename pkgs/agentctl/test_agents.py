"""Interactive CLI affordances using separate temporary project homes."""

import json
import subprocess
from dataclasses import replace
from unittest.mock import Mock

import pytest
from agentctl import agents, cli, completion, operator_view
from conftest import write_project


def test_location_and_guide(tmp_path, config, monkeypatch, capsys):
    root = write_project(tmp_path / "subject" / "repo")
    other = write_project(tmp_path / "other")
    (root / "AGENTS.md").write_text("Canonical guidance")
    (other / "AGENTS.md").write_text("Other guidance")
    config = replace(config, project_roots=(root,))
    monkeypatch.setattr(cli, "load_config", lambda *_: config)
    monkeypatch.chdir(other)
    assert agents.project_root(config, "fixture") == root
    assert agents.project_root(config, str(other)) == other
    assert cli.main(["project", "instructions", "fixture", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["content"] == "Canonical guidance"
    for kind, path in (
        ("repo", root),
        ("home", root.parent),
        ("analysis", root.parent / "analysis"),
    ):
        assert cli.main(["project", "path", "fixture", kind]) == 0
        assert capsys.readouterr().out.strip() == str(path)
    assert not (root.parent / "analysis").exists()
    assert cli.main(["start", "fixture", "archive"]) != 0
    assert "brief" in capsys.readouterr().err
    assert cli.main(["project", "path", "missing"]) != 0
    assert "project list" in capsys.readouterr().err


def test_registered_guide_uses_fetched_commit_without_touching_checkout(
    project_root, config
):
    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.org", *args],
            cwd=project_root,
            text=True,
        ).strip()

    git("init", "-q")
    guide = project_root / "CLAUDE.md"
    guide.write_text("Old")
    (project_root / "AGENTS.md").symlink_to("CLAUDE.md")
    git("add", ".")
    git("commit", "-qm", "old")
    old = git("rev-parse", "HEAD")
    assert agents.project_guide(config, "fixture")["content"] == "Old"
    guide.write_text("Current\n")
    git("commit", "-qam", "new")
    new = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/master", new)
    git("checkout", "-q", "--detach", old)
    guide.write_text("Unpublished")
    before = git("status", "--porcelain", "--branch")
    fetched = agents.project_guide(config, "fixture")
    assert fetched["revision"] == new and fetched["content"] == "Current\n"
    assert agents.project_guide(config, str(project_root))["content"] == "Unpublished"
    assert git("status", "--porcelain", "--branch") == before
    assert git("rev-parse", "HEAD") == old
    assert "agentctl project instructions fixture" in agents.prompt(
        "a", "brief", "x", "fixture"
    )
    assert "explicit checkout" in agents.prompt("a", "brief", "x")


def test_complete(config, monkeypatch):
    monkeypatch.setattr(agents, "screen", lambda name: "")
    monkeypatch.setattr(completion, "load_config", lambda *_: config)
    monkeypatch.setattr(
        agents, "inventory", lambda: iter([_owner_row(owner="archive")])
    )

    def options(*args):
        return completion.candidates(cli.parser(), [*args, ""])

    assert "start" in options()
    assert "archive" in options("attach")
    assert "analysis" in options("project", "path", "fixture")
    assert "fixture" in options("agent", "start")
    assert "codex" in options("start", "fixture", "owner", "--harness")
    assert "check" in options("job", "start", "fixture")
    assert not options("job", "start", "fixture", "check", "--")
    # Each candidate carries the description a shell shows beside it.
    assert options()["job"] == "declared operations as pueue tasks"
    assert options()["ls"].startswith("(agent ls)")
    assert options("attach")["archive"]
    assert completion.candidates(cli.parser(), ["job", "start", "--wa"])["--wait"]


def test_colour(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(operator_view.sys.stdout, "isatty", lambda: True)
    assert "\x1b[" in operator_view.table(("one",), [])
    monkeypatch.setenv("NO_COLOR", "1")
    assert "\x1b[" not in operator_view.table(("one",), [])


def _owner_row(**overrides):
    row = {
        "owner": "fixture",
        "harness": "claude",
        "pid": 1,
        "attached": 0,
        "session": "claude-code:11111111-1111-4111-8111-111111111111",
        "identified": False,
        "scope": "brief",
        "created": 1_000,
        "cwd": "/work",
    }
    row.update(overrides)
    return row


def _transcript(tmp_path, monkeypatch, text, stamp="1970-01-01T00:16:50Z"):
    import json

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    path = tmp_path / "claude/projects/-work/11111111-1111-4111-8111-111111111111.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "type": "user",
                "timestamp": stamp,
                "message": {"role": "user", "content": text},
            }
        )
        + "\n"
    )
    return path


def test_an_owner_at_a_prompt_is_reported_never_answered(tmp_path, monkeypatch):

    trust = "Is this a project you created?\n ❯ 1. Yes, I trust this folder\n   2. No"
    permission = "Bash command\n Do you want to proceed?\n ❯ 1. Yes"
    row = _owner_row(identified=True)
    assert agents.state(row, text=trust) == "waiting at trust prompt"
    assert agents.state(row, text=permission) == "waiting at permission prompt"

    sent = []
    monkeypatch.setattr(agents, "metadata", lambda owner: _owner_row())
    monkeypatch.setattr(agents, "screen", lambda owner: trust)
    monkeypatch.setattr(
        agents.subprocess, "run", lambda *a, **k: sent.append(a) or None
    )
    with pytest.raises(RuntimeError, match="waiting at a trust prompt"):
        agents.acknowledge(_owner_row(), deadline=5, poll=0)
    assert sent == []  # no keys were sent to the terminal


def test_start_is_acknowledged_by_the_brief_in_the_transcript(tmp_path, monkeypatch):

    monkeypatch.setattr(agents, "metadata", lambda owner: _owner_row())
    monkeypatch.setattr(agents, "screen", lambda owner: "> ")
    monkeypatch.setattr(agents.time, "sleep", lambda _s: None)
    row = _owner_row()
    # The terminal runs but the session never took its brief.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty"))
    with pytest.raises(RuntimeError, match="has not started on its brief"):
        agents.acknowledge(row, deadline=0.05, poll=0)
    _transcript(
        tmp_path,
        monkeypatch,
        "You are independent engineering owner fixture, actor owner-fixture. ...",
    )
    assert agents.acknowledge(row, deadline=5, poll=0)["state"] == "started"
    # A brief from before this terminal (an earlier run of the session) is
    # not this start's acknowledgement.
    assert not agents.began(row["session"], "fixture", 5_000)


@pytest.mark.parametrize(
    "stamp", [None, "bad", "1970-01-01T00:16:39Z", "1970-01-01T00:16:40.010Z"]
)
def test_resume_needs_a_new_dated_brief(tmp_path, monkeypatch, stamp):
    row = _owner_row()
    _transcript(
        tmp_path,
        monkeypatch,
        "You are independent engineering owner fixture, actor owner-fixture.",
        stamp,
    )
    monkeypatch.setattr(agents, "metadata", lambda owner: row)
    monkeypatch.setattr(agents, "screen", lambda owner: "")
    with pytest.raises(RuntimeError, match="has not started"):
        agents.acknowledge(row, since=1000.02, deadline=0)
    assert agents.state(dict(row, scope="resume"), text="", now=2000) == "interactive"


def test_only_the_main_user_brief_acknowledges_start(tmp_path, monkeypatch):
    row = _owner_row()
    marker = "You are independent engineering owner fixture, actor owner-fixture."
    path = _transcript(tmp_path, monkeypatch, marker)
    record = json.loads(path.read_text())
    for change in (
        {"isSidechain": True},
        {"isCompactSummary": True},
        {"isMeta": True},
        {"message": {"content": "quoted " + marker}},
    ):
        path.write_text(json.dumps({**record, **change}) + "\n")
        assert not agents.began(row["session"], row["owner"], row["created"])


def test_screen_reads_the_pane_once_and_checks_missing_terminals(monkeypatch):
    import subprocess

    monkeypatch.setattr(agents, "tmux", lambda owner: ["tmux"])
    result = subprocess.CompletedProcess(["tmux"], 0, stdout="working\n")
    monkeypatch.setattr(agents.subprocess, "run", lambda *args, **kwargs: result)
    probes = []
    monkeypatch.setattr(agents, "metadata", lambda owner: probes.append(owner))
    assert agents.screen("fixture") == "working"
    assert not probes
    result.returncode = 1
    with pytest.raises(agents.AgentError, match="no such terminal"):
        agents.screen("fixture")
    assert probes == ["fixture"]


def test_codex_start_follows_only_the_launched_pane(monkeypatch):
    row = _owner_row(harness="codex", session=None)
    current = row.copy()
    monkeypatch.setattr(agents, "metadata", lambda owner: current)
    monkeypatch.setattr(agents, "screen", lambda owner: "")
    assert agents.acknowledge(row, deadline=0)["state"] == "starting"
    current.update(session="codex:fixture", identified=True)
    assert agents.acknowledge(row, deadline=0) == dict(current, state="started")
    current["pid"] += 1
    with pytest.raises(RuntimeError, match="replaced"):
        agents.acknowledge(row, deadline=0)


def test_validate_all_scope_options_before_launch(monkeypatch, tmp_path):
    monkeypatch.setattr(
        agents, "inventory", lambda: pytest.fail("unexpected inventory")
    )
    for options in (
        {"label": "work", "parent": "other"},
        {"bead": "bad name"},
        {"interactive": True, "brief": "task"},
        {"brief": " ", "label": "work"},
        {"resume": "codex:invalid", "harness": "claude"},
        {"resume": "codex:invalid"},
    ):
        with pytest.raises(ValueError):
            agents.start(tmp_path, ["example"], **options)


@pytest.mark.parametrize(
    "harness, effort, passed",
    [
        ("claude", "xhigh", ["--effort", "xhigh"]),
        ("codex", "high", ["-c", 'model_reasoning_effort="high"']),
        ("claude", None, []),
        ("codex", None, []),
    ],
)
def test_effort_reaches_the_cli_and_the_launch_result(
    config, tmp_path, monkeypatch, capsys, harness, effort, passed
):
    root = write_project(tmp_path / "repo")
    config = replace(config, project_roots=(root,))
    monkeypatch.setattr(cli, "load_config", lambda *_: config)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(agents, "inventory", lambda: iter(()))
    options = {}

    def run(cmd, **kwargs):
        assert cmd[0] == "systemd-run"
        # Each tmux command after the first follows a separate ";" word.
        tail = cmd[cmd.index("new-session") :]
        opened = tail[: tail.index(";")]
        options["argv"] = opened[opened.index(harness) :]
        words = iter(tail)
        for word in words:
            if word == "set-option" and (key := next(words)).startswith("@"):
                options[key] = next(words)
        assert not any("EFFORT" in word for word in cmd)

    monkeypatch.setattr(agents.subprocess, "run", run)
    monkeypatch.setattr(agents, "socket", lambda owner: Mock(is_socket=lambda: True))
    monkeypatch.setattr(
        agents,
        "metadata",
        lambda owner: _owner_row(
            harness=options["@harness"], effort=options["@effort"] or None
        ),
    )
    monkeypatch.setattr(agents, "acknowledge", lambda row, **_: row)
    argv = ["start", "fixture", "fixture", "--harness", harness, "--brief", "Check"]
    if effort:
        argv += ["--effort", effort]

    assert cli.main([*argv, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["effort"] == effort
    cli_options = options["argv"][: options["argv"].index("--")]
    flags = [n for n, word in enumerate(cli_options) if word in ("--effort", "-c")]
    assert [word for n in flags for word in cli_options[n : n + 2]] == passed
    assert cli.main(argv) == 0
    assert f"effort {effort or 'default'}" in capsys.readouterr().out


def test_an_effort_the_cli_does_not_have_is_refused_before_launch(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(agents, "launch", lambda *a, **k: pytest.fail("launched"))
    monkeypatch.setattr(agents, "inventory", lambda: iter(()))
    for harness, effort in (("claude", "ultra"), (None, "hihg"), ("codex", "")):
        with pytest.raises(ValueError, match="takes effort low, medium, high"):
            agents.start(
                tmp_path, ["example"], brief="x", harness=harness, effort=effort
            )


def test_ls_distinguishes_idle_owners_from_working_ones(tmp_path, monkeypatch):

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty"))
    row = _owner_row()
    assert agents.state(row, now=1_030, text="> ") == "starting"
    assert agents.state(row, now=1_000 + agents.BRIEF_GRACE + 1, text="> ") == (
        "idle: brief not received"
    )
    assert agents.state(_owner_row(scope="interactive"), now=9_999, text="> ") == (
        "interactive"
    )
    assert agents.state(
        _owner_row(harness="codex", session=None), now=9_999, text="> "
    ) == ("not identified")
    _transcript(
        tmp_path,
        monkeypatch,
        [{"type": "text", "text": "You are independent engineering owner fixture, x"}],
    )
    assert agents.state(row, now=9_999, text="> ") == "started"
    monkeypatch.setattr(agents, "_process_tree", lambda: {})
    assert agents.state(_owner_row(identified=True), now=9_999, text="> ") == "working"


def _append(path, *records):
    import json

    with path.open("a") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")


def test_an_identified_claude_owner_is_idle_once_its_turn_ends(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "_process_tree", lambda: {})
    owner = _owner_row(identified=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "none"))
    # No transcript says nothing either way.
    assert agents.state(owner, text="> ") == "unknown"
    path = _transcript(tmp_path, monkeypatch, "Fix the listing.")
    assert agents.state(owner, text="> ") == "working"
    tool = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}
    _append(
        path,
        {
            "type": "assistant",
            "message": {"stop_reason": "tool_use", "content": [tool]},
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1"}]},
        },
        {"type": "assistant", "message": {"stop_reason": "end_turn", "content": []}},
    )
    # The answer is written; stop hooks may still continue the turn.
    assert agents.state(owner, text="> ") == "working"
    _append(
        path,
        {"type": "system", "subtype": "stop_hook_summary"},
        {"type": "system", "subtype": "turn_duration", "durationMs": 5000},
        # Bookkeeping after the turn changes nothing.
        {"type": "system", "subtype": "away_summary"},
        {"type": "attachment", "attachment": {"type": "output_style"}},
        {
            "type": "user",
            "isMeta": True,
            "message": {"content": "<local-command-caveat>"},
        },
        {"type": "assistant", "isSidechain": True, "message": {"content": []}},
        {"type": "last-prompt"},
    )
    assert agents.state(owner, text="> ") == "idle"
    # Compacting an idle session leaves it idle.
    _append(
        path,
        {"type": "system", "subtype": "compact_boundary"},
        {
            "type": "user",
            "isCompactSummary": True,
            "message": {"content": "This session is being continued"},
        },
        {"type": "system", "subtype": "informational"},
    )
    assert agents.state(owner, text="> ") == "idle"
    # A new prompt starts a turn; interrupting it ends that turn.
    _append(path, {"type": "user", "message": {"content": "Next one."}})
    assert agents.state(owner, text="> ") == "working"
    _append(
        path,
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "text",
                        "text": "[Request interrupted by user for tool use]",
                    }
                ]
            },
        },
    )
    assert agents.state(owner, text="> ") == "idle"
    # A prompt on screen outranks the transcript.
    permission = "Bash command\n Do you want to proceed?\n ❯ 1. Yes"
    assert agents.state(owner, text=permission) == "waiting at permission prompt"


def test_long_codex_turn_keeps_progress_past_the_start_record(tmp_path, monkeypatch):
    path = tmp_path / "rollout.jsonl"
    monkeypatch.setattr(agents, "transcript", lambda _: path)
    monkeypatch.setattr(agents, "_process_tree", lambda: {})
    monkeypatch.setattr(agents, "TAIL_BYTES", 512)
    owner = _owner_row(identified=True, harness="codex")
    _append(
        path,
        {"type": "event_msg", "payload": {"type": "task_started"}},
        {"type": "response_item", "payload": {"output": "x" * 600}},
        {"type": "event_msg", "payload": {"type": "token_count"}},
    )
    assert agents.state(owner, text="") == "unknown"
    _append(
        path,
        {
            "timestamp": "2026-12-20T14:12:21Z",
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": "turn",
                "item": {"type": "CommandExecution"},
            },
        },
    )
    assert agents.state(owner, text="") == "working"
    assert owner["last_event"] == "2026-12-20T14:12:21Z"
    _append(path, {"type": "event_msg", "payload": {"type": "turn_aborted"}})
    assert agents.state(owner, text="") == "idle"


def test_an_identified_codex_owner_reads_its_rollout(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "_process_tree", lambda: {})
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    # A UUIDv7 begins with its creation time: 0x01a293cbdd9f ms is
    # 2026-12-20 14:12:21 UTC, so the rollout is filed under that day.
    native = "01a293cb-dd9f-70c3-a8b8-4aa3dcb5e56b"
    owner = _owner_row(identified=True, harness="codex", session="codex:" + native)
    assert agents.state(owner, text="> ") == "unknown"
    day = tmp_path / "codex/sessions/2026/12/20"
    day.mkdir(parents=True)
    path = day / f"rollout-2026-12-20T15-12-21-{native}.jsonl"
    _append(path, {"type": "session_meta", "payload": {"id": native}})
    assert agents.state(owner, text="> ") == "unknown"
    _append(
        path,
        {"type": "event_msg", "payload": {"type": "task_started"}},
        {"type": "event_msg", "payload": {"type": "token_count"}},
        {"type": "response_item", "payload": {"type": "function_call"}},
    )
    assert agents.state(owner, text="> ") == "working"
    _append(
        path,
        {
            "timestamp": "2026-12-20T14:12:21Z",
            "type": "response_item",
            "payload": {"type": "function_call_output"},
        },
    )
    now = 1797775941 + 300
    wait = "• Reconnecting... waiting for network (20m 3s • esc to interrupt)"
    assert agents.state(owner, now=now - 1, text=wait) == "working"
    assert agents.state(owner, now=now, text=wait) == "reconnecting"
    for screen in (
        wait.replace("20m 3s", "4m 59s"),
        "› " + wait,
        wait + "\n• Working (21m 0s • esc to interrupt)",
        "Reconnecting... waiting for network",
        "› ",
    ):
        assert agents.state(owner, now=now, text=screen) == "working"
    _append(path, {"type": "event_msg", "payload": {"type": "task_complete"}})
    assert agents.state(owner, now=now, text=wait) == "idle"
    assert agents.state(owner, text="> ") == "idle"
    _append(
        path,
        {"type": "event_msg", "payload": {"type": "task_started"}},
        {"type": "event_msg", "payload": {"type": "turn_aborted"}},
    )
    assert agents.state(owner, text="> ") == "idle"
    assert agents.activity_age(owner) is not None


@pytest.mark.parametrize(
    "argv, awaited",
    [
        (["agentctl", "job", "wait", "22795"], "job 22795"),
        (
            ["agentctl", "job", "wait", "--attempt", "3", "--job-id", "demo", "9"],
            "job 9",
        ),
        (["agentctl", "--json", "job", "wait", "--timeout-seconds", "6", "8"], "job 8"),
        (["agentctl", "job", "start", "probe", "--", "--wait"], None),
        (
            [
                "/nix/store/x-python3/bin/python3.14",
                "/nix/store/y-agentctl/bin/.agentctl-wrapped",
                "job",
                "wait",
                "--json",
                "7",
            ],
            "job 7",
        ),
        (
            [
                "agentctl",
                "job",
                "start",
                "--project",
                "/work/tree",
                "--wait",
                "sinnix",
                "test_package",
                "--",
                "agentctl",
                "-k",
                "x",
            ],
            "sinnix test_package",
        ),
        (["agentctl", "job", "start", "sinnix", "check"], None),
        (["agentctl", "job", "get", "7"], None),
        (["pueue", "wait", "--quiet", "7"], None),
        (["bash", "-c", "agentctl job wait 7"], None),
        ([], None),
    ],
)
def test_the_wait_an_owner_blocks_on(argv, awaited):
    assert agents.awaited_job(argv) == awaited


def test_transcript_stops_after_the_latest_record_and_ignores_cut_prefix(tmp_path):
    from io import BytesIO
    from types import SimpleNamespace

    class Measured(BytesIO):
        bytes_read = 0

        def read(self, size=-1):
            data = super().read(size)
            self.bytes_read += len(data)
            return data

    record = b'{"type":"assistant"}'
    stream = Measured(b"x" * agents.TAIL_BYTES + b"\n" + record)
    records = agents._tail_records(SimpleNamespace(open=lambda mode: stream))
    assert next(records) == {"type": "assistant"}
    assert stream.bytes_read == 64 * 1024
    records.close()

    # A cut through a long line can leave an apparently valid JSON suffix.
    # It must never become evidence of a completed turn.
    path = tmp_path / "session.jsonl"
    latest = json.dumps({"text": "a" * 150_000}).encode()
    tail = record + b"\n" + latest
    path.write_bytes(b"prefix" + tail + b" " * (agents.TAIL_BYTES - len(tail)))
    assert list(agents._tail_records(path)) == [json.loads(latest)]


def test_an_owner_waiting_for_a_job_names_it(tmp_path, monkeypatch):
    _transcript(tmp_path, monkeypatch, "Run the suite.")
    commands = {
        10: ["agentctl", "job", "wait", "5"],
        11: ["pueue", "wait", "--quiet", "5"],
        12: ["agentctl", "job", "wait", "9"],
        13: ["zsh", "-c", "agentctl job wait 9"],
    }
    # (start time, pid): the latest wait is the one the turn blocks on now.
    from agentctl import pueue

    scans, requests = [], []
    children = {1: [(100, 10), (101, 11), (300, 12), (299, 13)], 2: [(100, 10)]}
    monkeypatch.setattr(agents, "_process_tree", lambda: scans.append(1) or children)
    monkeypatch.setattr(agents, "_cmdline", lambda pid: commands[pid])
    monkeypatch.setattr(agents, "screen", lambda name: "> ")

    def read(ids):
        requests.append(ids)
        return {
            9: pueue.Task(9, "fixture:test", "normal", "Queued", None, None, "/", ())
        }

    monkeypatch.setattr(pueue, "tasks_by_ids", read)
    owners = [_owner_row(identified=True, pid=pid) for pid in (1, 2, 1)]
    assert [row["state"] for row in agents.observed(owners)] == [
        "waiting for job 9 (queued)",
        "waiting for job 5",
        "waiting for job 9 (queued)",
    ]
    assert scans == [1] and requests == [[9, 5]]
    children[1] = [(100, 11)]
    assert agents.observed(owners[:1])[0]["state"] == "working"
    assert scans == [1, 1] and requests == [[9, 5]]

    def offline(ids):
        raise pueue.PueueError("offline")

    monkeypatch.setattr(pueue, "tasks_by_ids", offline)
    assert agents.observed(owners[1:2])[0]["state"] == "waiting for job 5"


def test_owner_environment(monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "11111111-1111-4111-8111-111111111111")
    args = agents.owner_environment()
    assert set(args[::2]) == {"-e"}
    assert {
        "GIT_TERMINAL_PROMPT=0",
        "GH_PROMPT_DISABLED=1",
        "SUDO_ASKPASS=/bin/false",
        "SINNIX_STARTER=codex:11111111-1111-4111-8111-111111111111",
    } <= set(args[1::2])


def test_transcript_age_and_claims(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "screen", lambda name: "")
    path = _transcript(tmp_path, monkeypatch, "test")
    monkeypatch.setattr(agents.time, "time", lambda: path.stat().st_mtime + 185)
    monkeypatch.setattr(
        agents,
        "inventory",
        lambda: iter([_owner_row(), _owner_row(session=None, owner="other")]),
    )
    reads = []
    monkeypatch.setattr(
        agents, "claims", lambda cwd: reads.append(cwd) or {"owner-fixture": ["test-1"]}
    )
    first, second = agents.listing()
    assert first["claims"] == ["test-1"] and second["claims"] == []
    assert agents.age_text(first["activity_age_seconds"]) == "3m"
    assert second["activity_age_seconds"] is None and reads == ["/work"]


def test_idle_notification_targets_only_the_starter(monkeypatch):
    row = _owner_row(identified=True)
    session = row["session"].partition(":")[2]
    monkeypatch.setenv("SINNIX_OWNER", "fixture")
    monkeypatch.setenv("BEADS_ACTOR", "owner-fixture")
    monkeypatch.setenv("SINNIX_STARTER", "codex:" + session)
    monkeypatch.setattr(agents, "metadata", lambda owner: row)
    held = {}
    monkeypatch.setattr(agents, "claims", lambda cwd: held)
    sent = []
    monkeypatch.setattr(
        agents.subprocess, "run", lambda cmd, **kwargs: sent.append(cmd)
    )
    agents.notify_idle(session)
    held["owner-fixture"] = ["test-1"]
    agents.notify_idle("different-child")
    assert not sent
    agents.notify_idle(session)
    assert sent[0][:3] == ["polylogue", "session:codex:" + session, "send"]
    assert "test-1" in sent[0][-1]


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_only_completed_owner_turn_releases_terminal(tmp_path, monkeypatch, harness):
    row = _owner_row(harness=harness, identified=True)
    path = tmp_path / "session.jsonl"
    monkeypatch.setattr(agents, "transcript", lambda item: path)
    monkeypatch.setattr(agents, "_process_tree", lambda: {})

    def record(**fields):
        with path.open("a") as f:
            print(json.dumps(fields), file=f)

    def end(text):
        if harness == "claude":
            record(
                type="assistant", message={"content": [{"type": "text", "text": text}]}
            )
            assert agents.turn(row) != "finished"
            record(type="system", subtype="turn_duration")
        else:
            record(
                type="event_msg",
                payload={"type": "task_complete", "last_agent_message": text},
            )

    for text in ("waiting", "Finished other.", "Finished fixture.\nStill waiting."):
        end(text)
        assert agents.turn(row) != "finished"
    end("Published.\nFinished fixture.\n")
    assert agents.state(row, text="> ") == "finished"
    for scope in ("interactive", "resume"):
        assert agents.state(dict(row, scope=scope), text="> ") == "idle"
    if harness == "claude":
        record(type="user", message={"content": "continue"})
    else:
        record(type="event_msg", payload={"type": "task_started"})
    assert agents.turn(row) != "finished"


def test_retire_rechecks_live_owner_and_work(monkeypatch, tmp_path):
    item = _owner_row(identified=True)
    current = dict(item)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(agents, "turn", lambda item: "finished")
    monkeypatch.setattr(agents, "metadata", lambda owner: current)
    monkeypatch.setattr(agents, "claims", lambda cwd: {})
    monkeypatch.setattr(agents, "pending_jobs", lambda config, row: False)
    monkeypatch.setattr(agents, "screen", lambda owner, **_: "done")
    monkeypatch.setattr(agents, "_process_tree", lambda: {})
    sent = []
    monkeypatch.setattr(agents.subprocess, "run", lambda cmd, **kw: sent.append(cmd))
    for changes in (
        {"attached": 1},
        {"identified": False},
        {"scope": "interactive"},
        {"scope": "resume"},
    ):
        agents.retire(None, dict(item, **changes))
    for changes in ({"pid": 99}, {"attached": 1}, {"session": "other"}):
        current.update(changes)
        agents.retire(None, item)
        current.update(item)
    for key, value in (
        ("claims", lambda cwd: None),
        ("claims", lambda cwd: {"owner-fixture": ["test-1"]}),
        ("pending_jobs", lambda config, item: True),
        ("screen", lambda owner, **_: "1 shell still running"),
        ("screen", lambda owner, **_: "Do you want to proceed?"),
        ("screen", lambda owner, **_: "\x1b[1m›\x1b[0m A draft"),
        ("turn", lambda item: "idle"),
        ("turn", lambda item, states=iter(["finished", "active"]): next(states)),  # noqa: B008
    ):
        with monkeypatch.context() as patch:
            patch.setattr(agents, key, value)
            agents.retire(None, item)
    # A shell started after the listing must still prevent retirement.
    monkeypatch.setattr(agents, "_cmdline", lambda pid: ["/bin/sh", "-c", "read line"])
    with monkeypatch.context() as patch:
        patch.setattr(agents, "_process_tree", lambda: {item["pid"]: [(100, 12)]})
        agents.retire(None, item)
    assert not sent
    agents.retire(None, item)
    assert len(sent) == 1
    assert "session_attached" in sent[0][-2] and "pane_pid" in sent[0][-2]


def test_identify_peers_follow_project_across_checkouts(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(agents, "screen", lambda name: "")

    row = _owner_row()
    other = _owner_row(owner="peer", cwd="/another-checkout")
    unrelated = _owner_row(owner="foreign", cwd="/unrelated")
    same = _owner_row(owner="same")
    gone = _owner_row(owner="gone", cwd="/gone")
    reads = []

    def resolve(cfg, cwd):
        reads.append(cwd)
        if cwd == "/gone":
            raise ValueError("unavailable")
        return SimpleNamespace(project_id=cwd != "/unrelated")

    monkeypatch.setattr(
        agents, "inventory", lambda: iter([row, other, same, unrelated, gone])
    )
    monkeypatch.setattr(agents, "resolve_project", resolve)
    monkeypatch.setattr(agents, "claims", lambda cwd: {"owner-peer": ["test-1"]})
    monkeypatch.setattr(agents, "activity_age", lambda item: 2)
    assert [(p["owner"], p["claims"]) for p in agents.peers(None, row)] == [
        ("peer", ["test-1"]),
        ("same", []),
    ]
    assert reads == ["/work", "/another-checkout", "/unrelated", "/gone"]
    with pytest.raises(agents.AgentError, match="project"):
        list(agents.peers(None, gone))


def test_owner_jobs_checked_across_projects(monkeypatch):
    from types import SimpleNamespace

    from agentctl import job_queries, pueue

    item = _owner_row()
    session = item["session"].split(":")[1]
    task = SimpleNamespace(terminal=False, group="service", status="Running")
    queue = {
        "kind": "declared-operation",
        "operation": "land_queue",
        "pool": "service",
        "caller": {"session": session},
    }
    monkeypatch.setattr(pueue, "tasks", lambda: {1: task})
    for launch, held in (
        (queue, False),
        (queue | {"operation": "backup_drain"}, True),
        (queue | {"kind": "shell"}, True),
        (queue | {"pool": "disposable"}, True),
        (None, True),
        ({"caller": {"session": session}}, True),
        ({"caller": {"session": "another"}}, False),
    ):
        monkeypatch.setattr(
            job_queries, "read_launch_input", lambda cfg, job, launch=launch: launch
        )
        assert agents.pending_jobs(None, item) is held
    monkeypatch.setattr(job_queries, "read_launch_input", lambda *_: queue)
    for task.status in ("Queued", "Paused", "Stashed"):
        assert agents.pending_jobs(None, item)
    task.terminal = True
    assert not agents.pending_jobs(None, item)


def test_weekly_refusal_survives_duration_and_task_notifications(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "_process_tree", lambda: {})
    owner = _owner_row(identified=True)
    path = _transcript(tmp_path, monkeypatch, "Begin")
    _append(
        path,
        {
            "type": "assistant",
            "isApiErrorMessage": True,
            "error": "rate_limit",
            "message": {"content": [{"text": "You've hit your weekly limit"}]},
        },
    )
    assert agents.state(owner, text="") == "weekly quota"
    _append(
        path,
        {"type": "system", "subtype": "turn_duration"},
        {"type": "user", "origin": {"kind": "task-notification"}},
    )
    assert agents.state(owner, text="") == "weekly quota"
    _append(path, {"type": "assistant", "message": {"content": []}})
    assert agents.state(owner, text="") == "working"


def test_quick_listing_pairs_titles_without_another_read(monkeypatch):
    monkeypatch.setattr(agents, "screen", lambda name: "")
    calls = []

    def read(*args, **kwargs):
        calls.append(args)
        return type(
            "Result",
            (),
            {
                "stdout": '[{"assignee":"owner-fixture","id":"test-1","title":"Measure"}]'
            },
        )

    monkeypatch.setattr(agents.subprocess, "run", read)
    rows = list(
        agents.listing(
            rows=[_owner_row(session=None), _owner_row(session=None, owner="other")],
            quick=True,
        )
    )
    assert rows[0]["claim_titles"] == ["Measure"]
    assert rows[1]["claim_titles"] == []
    assert len(calls) == 1


RULE = "─" * 40


@pytest.mark.parametrize(
    "styled, typed",
    [
        ("\x1b[39m❯\xa0\x1b[2msuggested next step\x1b[0m", False),
        ("\x1b[1m\x1b[39m›\x1b[0m A real draft", True),
        ("\x1b[38;2;1;2;3m❯\x1b[39m typed", True),
        ("› \n" + RULE, False),
        ("no input box", False),
    ],
)
def test_unsent_input_ignores_suggestions(styled, typed):
    assert agents.unsent_input(styled) is typed


def test_choice_dialog_needs_the_operator():
    dialog = "Turn on the option?\n\n› 1. Switch model\n  2. Not now\n\n  enter select · esc back\n"
    assert agents.waiting_prompt(dialog) == "choice"
    # The same words quoted in a transcript are not a live dialog.
    assert agents.waiting_prompt(dialog + RULE + "\n› \n") is None


def test_idle_turn_with_background_work_is_waiting(monkeypatch):
    monkeypatch.setattr(agents, "turn", lambda item: "idle")
    monkeypatch.setattr(agents, "_process_tree", lambda: {})
    owner = _owner_row(identified=True)
    past = f"✻ Worked for 2m · done · 1 shell still running\n{RULE}\n❯ \n{RULE}\n  bypass permissions on"
    assert agents.state(owner, text=past) == "idle"
    assert (
        agents.state(owner, text=past + " · 1 shell · ↓ to manage")
        == "waiting: background work"
    )
    monkeypatch.setattr(agents, "_process_tree", lambda: {owner["pid"]: [(1, 12)]})
    monkeypatch.setattr(
        agents, "_cmdline", lambda pid: ["agentctl", "job", "wait", "7"]
    )
    assert agents.state(owner, text=past) == "waiting for job 7"


def test_claims_distinguish_no_database_from_failure(monkeypatch):
    def fail(message):
        def run(*args, **kwargs):
            raise subprocess.CalledProcessError(1, "bd", output="", stderr=message)

        monkeypatch.setattr(agents.subprocess, "run", run)
        return agents.claims("/work")

    assert fail("Error: no beads database found") == {}
    assert fail("Error: connection refused") is None


def test_listing_names_what_holds_a_finished_owner(monkeypatch):
    monkeypatch.setattr(agents, "state", lambda item, **_: "finished")
    monkeypatch.setattr(agents, "_process_tree", lambda: {})
    monkeypatch.setattr(agents, "claims", lambda cwd: {})
    shown = {"text": "› draft"}
    monkeypatch.setattr(agents, "screen", lambda owner, **_: shown["text"])
    (row,) = agents.listing(rows=[_owner_row(identified=True)])
    assert row["state"] == "finished, not closed: unsent input"
    shown["text"] = "› "
    (row,) = agents.listing(rows=[_owner_row(identified=True)])
    assert row["state"] == "finished"


def test_close_finished_only_retries_signed_off_owners(monkeypatch):
    rows = [_owner_row(owner="done"), _owner_row(owner="busy")]
    monkeypatch.setattr(agents, "inventory", lambda: iter(rows))
    monkeypatch.setattr(
        agents, "turn", lambda item: "finished" if item["owner"] == "done" else "idle"
    )
    monkeypatch.setattr(agents, "retire", lambda config, item: True)
    assert agents.close_finished(None) == ["done"]
