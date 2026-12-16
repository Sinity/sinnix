"""Interactive CLI affordances using separate temporary project homes."""

import json
from dataclasses import replace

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


def test_complete(config, monkeypatch):
    monkeypatch.setattr(completion, "load_config", lambda *_: config)
    monkeypatch.setattr(agents, "inventory", lambda: iter([{"owner": "archive"}]))

    def options(*args):
        return completion.candidates(cli.parser(), [*args, ""])

    assert "start" in options()
    assert "archive" in options("attach")
    assert "analysis" in options("project", "path", "fixture")
    assert "fixture" in options("agent", "start")
    assert "codex" in options("start", "fixture", "owner", "--harness")
    assert "check" in options("job", "start", "fixture")
    assert not options("job", "start", "fixture", "check", "--")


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
    monkeypatch.setattr(agents, "screen", lambda owner: trust)
    monkeypatch.setattr(
        agents.subprocess, "run", lambda *a, **k: sent.append(a) or None
    )
    with pytest.raises(RuntimeError, match="waiting at a trust prompt"):
        agents.acknowledge(_owner_row(), deadline=5, poll=0)
    assert sent == []  # no keys were sent to the terminal


def test_start_is_acknowledged_by_the_brief_in_the_transcript(tmp_path, monkeypatch):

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
    assert agents.state(_owner_row(identified=True), now=9_999, text="> ") == "working"
