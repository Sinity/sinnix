"""Gateway requests use the same project selection and terminal state as the CLI."""

from types import SimpleNamespace
from unittest.mock import Mock

from agentctl import agents
from conftest import call, error, ok
from sinnix_agent_gateway.app import create_server
from test_actions_projects import fixture


def owner_server(tmp_path):
    config, repo, _ = fixture(tmp_path)
    server = create_server(config)
    runtime = server._sinnix_revision_publisher.runtime
    catalog = {"fixture": SimpleNamespace(root=repo)}
    runtime.jobs._config = SimpleNamespace(
        catalog=lambda: SimpleNamespace(get=catalog.__getitem__)
    )
    return server, repo


def test_owner_roundtrip(tmp_path, monkeypatch):
    server, repo = owner_server(tmp_path)
    sessions = []
    monkeypatch.setattr(agents, "claims", lambda cwd: None)

    def launch(owner, root, selection, brief, harness, model, effort, resume, project):
        assert project == "fixture"
        assert root == repo and owner == "archive" and selection == "label=work"
        assert brief == "Consolidate read paths" and harness == "codex"
        assert model is resume is None and effort == "high"
        row = {
            "owner": "archive",
            "harness": "codex",
            "pid": 111,
            "attached": 0,
            "session": None,
            "identified": False,
            "scope": "label=work",
            "effort": effort,
            "cwd": str(root),
        }
        sessions.append(row)
        return row

    def check_beads(argv, **kwargs):
        assert argv == ["bd", "where"] and kwargs["cwd"] == repo

    monkeypatch.setattr(
        agents, "subprocess", Mock(wraps=agents.subprocess, run=check_beads)
    )
    monkeypatch.setattr(agents, "launch", launch)
    monkeypatch.setattr(agents, "inventory", lambda: iter(sessions))
    monkeypatch.setattr(agents, "screen", lambda name: "owner " + name)
    assert ok(server, "agents.list", {}) == {"agents": []}
    req = {
        "project": "fixture",
        "name": "archive",
        "label": "work",
        "brief": "Consolidate read paths",
        "harness": "codex",
        "effort": "high",
        "idempotency_key": "owner-1",
    }
    first = ok(server, "agents.start", req)
    assert first == ok(server, "agents.start", req)
    assert first["owner"] == "archive" and len(sessions) == 1
    assert first["effort"] == "high"
    sessions[0].update(
        identified=True, progress_kind="tool_result", last_event="2026-01-01T00:00:00Z"
    )
    monkeypatch.setattr(agents, "turn", lambda row: "active")
    monkeypatch.setattr(agents, "_process_tree", lambda: {})
    (listed,) = ok(server, "agents.list", {})["agents"]
    assert listed["owner"] == first["owner"] and listed["state"] == "working"
    assert (
        listed["progress_kind"] == "tool_result" and listed["progress_age_seconds"] >= 0
    )
    assert ok(server, "agents.peek", {"name": "archive"})["screen"] == "owner archive"
    for k, bad in enumerate(
        ({"brief": " "}, {"parent": "issue-2"}, {"project": "/tmp"})
    ):
        assert (
            error(
                server,
                "agents.start",
                {**req, "name": "other", **bad, "idempotency_key": f"invalid-{k}"},
            )
            == "invalid_request"
        )
    assert len(sessions) == 1


def test_unconfirmed_launch_cannot_be_replayed(tmp_path, monkeypatch):
    server, _ = owner_server(tmp_path)
    launches = []

    def interrupted(owner, root, **kwargs):
        launches.append(owner)
        raise RuntimeError("waiting at a trust prompt")

    monkeypatch.setattr(agents, "inventory", lambda: iter(()))
    monkeypatch.setattr(agents, "launch", interrupted)
    request = {
        "project": "fixture",
        "name": "archive",
        "brief": "Review",
        "idempotency_key": "uncertain",
    }
    first = call(server, "agents.start", request)["error"]
    assert first["code"] == "owner_failed"
    assert "trust prompt" in first["message"]
    assert first["details"]["mutation_outcome"] == "indeterminate"
    assert first["details"]["retry_safe"] is False
    assert error(server, "agents.start", request) == "indeterminate"
    assert launches == ["archive"]
