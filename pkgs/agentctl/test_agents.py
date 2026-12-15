"""Interactive CLI affordances using separate temporary project homes."""

import json
from dataclasses import replace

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
