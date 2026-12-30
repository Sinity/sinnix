"""Hosted sessions through the gateway: the same receipts, and no provider."""

import json
from typing import get_args

import pytest
import test_actions_jobs
from agentctl import cloud_progress, cloud_receipts, cloud_state
from conftest import error, ok
from sinnix_agent_gateway.actions import cloud

SESSION = "session_example0001"
THREAD = "019b8d99-6900-7000-8000-000000000001"


@pytest.fixture
def server(tmp_path, monkeypatch):
    # Reading must work without either client, `gh` or a network.
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    published = (*test_actions_jobs.OWNED, *cloud.ACTIONS)
    monkeypatch.setattr(test_actions_jobs, "OWNED", published)
    built, runtime, jobs = test_actions_jobs.make_server(tmp_path, monkeypatch)
    folder = cloud_receipts.directory(jobs.config)

    def receipt(kind, provider, number, **known):
        name = f"cloud-{number:032x}"
        known = {
            "created_at": f"2026-01-05T10:0{number}:00.000+00:00",
            "submitted_at": f"2026-01-05T10:0{number}:00.000+00:00",
            "submission": "submitted",
            "repository": "Example/fixture",
            "client": {"outcome": "exited", "exit_code": 0, "ended_at": None},
            **known,
        }
        record = cloud_receipts.blank(kind, name, provider, **known)
        cloud_receipts.save(jobs.config, record)
        return name

    receipt("submission", "claude", 1, session_id=SESSION, project="fixture")
    receipt("follow_up", "claude", 2, session_id=SESSION, submission="uncertain")
    receipt("submission", "codex", 3, session_id=THREAD, project="fixture")
    receipt("submission", "codex", 4, session_id="other", repository="Example/other")
    built.receipts, built.runtime = folder, runtime
    return built


def test_the_list_puts_first_what_needs_the_user(server):
    found = ok(server, "cloud.list", {"project": "fixture"})
    assert [row["reason"] for row in found["sessions"]] == [
        *("message_uncertain", "stream_lost"),
    ]
    assert (found["total"], found["counts"]["act"]) == (2, 1)
    first = found["sessions"][0]
    assert first["open"] == f"https://claude.ai/code/{SESSION}"
    assert first["follow_ups"] == 1
    # The repository's own name stands for a project ID that nobody recorded.
    assert ok(server, "cloud.list", {"project": "Example/Other"})["total"] == 1
    assert ok(server, "cloud.list", {"provider": "codex", "limit": 1}) | {
        "sessions": []
    } == {
        "sessions": [],
        "total": 2,
        "counts": dict.fromkeys(cloud_state.LEVELS, 0) | {"unknown": 2},
        "logs": None,
        "unreadable": [],
    }
    assert error(server, "cloud.list", {"provider": "other"}) == "invalid_request"


def test_one_session_is_found_by_any_of_its_names(server):
    names = (SESSION, f"https://claude.ai/code/{SESSION}", f"cloud-{2:032x}")
    for name in names:
        row = ok(server, "cloud.get", {"session": name})["session"]
        assert row["id"] == f"cloud-{1:032x}"
        assert row["attention"]["level"] == "act"
        assert set(row["evidence"]) == {"client", "turn", "work", "checks"}
    assert error(server, "cloud.get", {"session": "session_none"}) == "not_found"


def test_a_session_says_whether_its_conversation_is_kept_here(server):
    """This also comes from this machine. Null means that no capture ever ran."""
    found = ok(server, "cloud.list", {})
    assert (found["logs"], {row["log"] for row in found["sessions"]}) == (None, {None})
    log = {"at": "2026-01-05T10:30:00Z", "running": False, "count": 1}
    progress = cloud_progress.Progress(
        as_of="2026-01-05T10:31:00.000+00:00",
        readers={
            "claude": {"off": True},
            "codex": {
                "off": False,
                "reason": "managed_settings",
                "failing_since": "2026-01-05T10:31:00.000+00:00",
                "told": True,
            },
        },
        sessions={f"codex/{THREAD}": {"logs": {"history": log}}},
        searched_at="2026-01-05T10:31:00.000+00:00",
    )
    cloud_progress.save(server.runtime.jobs.config, progress)
    found = ok(server, "cloud.list", {})
    logs = {row["session_id"]: row["log"] for row in found["sessions"]}
    assert logs[THREAD]["state"] == "captured"
    assert (logs[SESSION]["state"], logs["other"]["state"]) == ("missing", "missing")
    assert "no reader for this provider" in logs[SESSION]["text"]
    assert found["logs"]["captured"] == 1
    assert found["logs"]["readers"]["codex"]["reason"] == "managed_settings"
    # One session alone also has the reasons and the gaps in its sources.
    row = ok(server, "cloud.get", {"session": SESSION})["session"]
    assert (row["log"]["reasons"], row["log"]["gaps"]) == (["reader_off"], [])


def test_unreadable_receipts_are_named_and_never_read_as_absent(server):
    path = server.receipts / f"cloud-{9:032x}.json"
    path.write_text("{")
    assert str(path) in ok(server, "cloud.list", {})["unreadable"][0]
    context = ok(server, "projects.context", overview())
    (part,) = [one for one in context["components"] if one["name"] == "hosted"]
    assert (part["status"], part["coverage"]["complete"]) == ("degraded", False)


def overview():
    return {"intent": "project.overview", "target": {"project": "fixture"}}


def test_a_project_overview_shows_hosted_work_beside_jobs_and_owners(server):
    context = ok(server, "projects.context", overview())
    (part,) = [one for one in context["components"] if one["name"] == "hosted"]
    assert part["status"] == "available"
    assert [row["session_id"] for row in part["data"]["sessions"]] == [SESSION, THREAD]
    # What is settled is counted and not listed.
    path = server.receipts / f"cloud-{3:032x}.json"
    record = json.loads(path.read_text())
    row = cloud_receipts.find(server.runtime.jobs.config, THREAD)
    record["acknowledged"] = {
        "at": "2026-01-05T11:00:00.000+00:00",
        "mark": cloud_state.mark(row),
    }
    path.write_text(json.dumps(record))
    context = ok(server, "projects.context", overview())
    (part,) = [one for one in context["components"] if one["name"] == "hosted"]
    assert [row["session_id"] for row in part["data"]["sessions"]] == [SESSION]
    assert part["data"]["counts"]["settled"] == 1


def test_the_published_levels_are_those_of_agentctl():
    assert get_args(cloud.Level) == cloud_state.LEVELS
