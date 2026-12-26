"""Gateway requests use the same project selection and terminal state as the CLI."""

from types import SimpleNamespace

from agentctl import agents
from conftest import error, ok
from sinnix_agent_gateway.app import create_server
from test_actions_projects import fixture


def test_owner_roundtrip(tmp_path, monkeypatch):
    config, repo, _ = fixture(tmp_path)
    server = create_server(config)
    runtime = server._sinnix_revision_publisher.runtime
    catalog = {"fixture": SimpleNamespace(root=repo)}
    runtime.jobs._config = SimpleNamespace(
        catalog=lambda: SimpleNamespace(get=catalog.__getitem__)
    )
    sessions = []
    monkeypatch.setattr(agents, "claims", lambda cwd: None)

    def launch(args, root):
        assert root == repo and args.names == ["archive"] and args.label == "work"
        assert args.brief == "Consolidate read paths"
        row = {
            "owner": "archive",
            "harness": "codex",
            "pid": 111,
            "attached": 0,
            "session": None,
            "identified": False,
            "scope": "label=work",
            "cwd": str(root),
        }
        sessions.append(row)
        return [row]

    monkeypatch.setattr(agents, "start", launch)
    monkeypatch.setattr(agents, "inventory", lambda: iter(sessions))
    monkeypatch.setattr(agents, "screen", lambda name: "owner " + name)
    assert ok(server, "agents.list", {}) == {"agents": []}
    req = {
        "project": "fixture",
        "name": "archive",
        "label": "work",
        "brief": "Consolidate read paths",
        "harness": "codex",
        "idempotency_key": "owner-1",
    }
    first = ok(server, "agents.start", req)
    assert first == ok(server, "agents.start", req)
    assert first["owner"] == "archive" and len(sessions) == 1
    sessions[0].update(identified=True, progress_kind="tool_result", last_event="2026-01-01T00:00:00Z")
    monkeypatch.setattr(agents, "turn", lambda row: "active")
    monkeypatch.setattr(agents, "_process_tree", lambda: {})
    listed, = ok(server, "agents.list", {})["agents"]
    assert listed["owner"] == first["owner"] and listed["state"] == "working"
    assert listed["progress_kind"] == "tool_result" and listed["progress_age_seconds"] >= 0
    assert ok(server, "agents.peek", {"name": "archive"})["screen"] == "owner archive"
    for k, bad in enumerate(
        ({"brief": " "}, {"parent": "issue-2"}, {"project": "/tmp"})
    ):
        assert (
            error(
                server,
                "agents.start",
                {**req, **bad, "idempotency_key": f"invalid-{k}"},
            )
            == "invalid_request"
        )
    assert len(sessions) == 1
