"""Context adapters preserve native owner products and persisted observations."""

from __future__ import annotations

import pytest
from sinnix_agent_gateway.actions.contexts import ComposeInput
from test_actions_jobs import DONE, call, make_server
from test_actions_products import Broker


@pytest.fixture(autouse=True)
def isolated_owner_runtime(tmp_path, monkeypatch):
    # Local runs must not enumerate the operator's terminal sockets.
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))


def test_compose_input_binds_target_to_intent():
    with pytest.raises(ValueError, match="job.review takes job"):
        ComposeInput.model_validate(
            {"intent": "job.review", "project": {"project": "x"}}
        )
    with pytest.raises(ValueError, match="takes project"):
        ComposeInput.model_validate({"intent": "incident", "job": {"task_id": 1}})


@pytest.mark.parametrize("intent", ["project.trajectory", "verification.regression"])
def test_project_context_preserves_native_components_and_unknown_acceptance(
    tmp_path, monkeypatch, intent
):
    server, runtime, fake = make_server(tmp_path, monkeypatch, with_git=True)
    monkeypatch.setattr(
        runtime.beads,
        "task_authority_status",
        lambda p: {"revision": "tasks", "summary": {"closed_issues": 1}},
    )
    fake.responses["job.list"] = {"jobs": [DONE], "truncated": False}
    runtime.mcp_broker = Broker(failure=True)
    snapshots = []
    for _ in range(2):
        response = call(
            server,
            "context.compose",
            {"intent": intent, "project": {"project": "fixture"}},
        )
        assert response["result"]["outcome"] == "ok", response
        value = response["data"]
        parts = {x["name"]: x for x in value["components"]}
        assert parts["beads"]["data"]["summary"]["closed_issues"] == 1
        assert parts["agentctl"]["data"]["jobs"] == [DONE]
        assert parts["acceptance"]["status"] == "unavailable"
        assert value["availability"] == "degraded"
        saved = runtime.results.read(value["snapshot_ref"].rsplit("/", 1)[1])["rows"][0]
        assert saved["components"][2]["data"]["jobs"] == [DONE]
        snapshots.append(value["snapshot_ref"])
    assert len(set(snapshots)) == 2
    assert not runtime.mcp_broker.calls


def test_job_review_preserves_native_receipt_and_incident_uses_observe(
    tmp_path, monkeypatch
):
    server, runtime, fake = make_server(tmp_path, monkeypatch)
    receipt = {
        **DONE,
        "artifacts": {"stdout": "/private/fixture-output"},
        "attempt_count": 2,
        "content": "original result",
        "page": {"next_offset": 10},
    }
    fake.responses["job.result"] = receipt
    review = call(
        server, "context.compose", {"intent": "job.review", "job": {"task_id": 41}}
    )
    assert review["result"]["outcome"] == "ok", review
    assert review["data"]["components"][0]["data"]["data"] == receipt
    assert [entry.operation for entry in fake.calls] == ["job.result"]
    observed = {
        "available": True,
        "gaps": ["history unavailable"],
        "live_pressure": {"memory": 1},
    }
    monkeypatch.setattr(runtime.observe, "machine_query", lambda operation: observed)
    incident = call(
        server,
        "context.compose",
        {"intent": "incident", "project": {"project": "fixture"}},
    )
    assert incident["result"]["outcome"] == "ok", incident
    assert incident["data"]["components"][0]["data"]["data"] == observed


@pytest.mark.parametrize("target", [{"task_id": 41}, {"ref": "sinnix://jobs/41"}])
def test_job_review_passes_both_ids_to_the_reader(tmp_path, monkeypatch, target):
    server, _, fake = make_server(tmp_path, monkeypatch)
    job_id = "fixture-worker-original"

    def observe(args):
        assert args["job_id"] == job_id
        return {
            **DONE,
            "task_id": "41",
            "job_id": job_id,
            "content": "original output",
        }

    fake.responses["job.result"] = observe
    response = call(
        server,
        "context.compose",
        {"intent": "job.review", "job": {**target, "job_id": job_id}},
    )
    assert response["result"]["outcome"] == "ok", response
    assert response["data"]["ref"] == "sinnix://jobs/41"
    assert (
        response["data"]["components"][0]["data"]["data"]["content"]
        == "original output"
    )


def test_job_review_rejects_another_launch(tmp_path, monkeypatch):
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.result"] = {
        **DONE,
        "job_id": "replacement",
        "content": "wrong output",
    }
    response = call(
        server,
        "context.compose",
        {"intent": "job.review", "job": {"task_id": 41, "job_id": "original"}},
    )
    assert response["result"]["outcome"] == "error"
    assert "wrong output" not in str(response)


def test_oversized_native_context_retains_exact_snapshot(tmp_path, monkeypatch):
    server, runtime, fake = make_server(tmp_path, monkeypatch, with_git=True)
    payload = {"jobs": [{"output": "界" * 200000}], "truncated": False}
    fake.responses["job.list"] = payload
    monkeypatch.setattr(
        runtime.beads, "task_authority_status", lambda p: {"revision": "tasks"}
    )
    response = call(
        server,
        "context.compose",
        {"intent": "project.trajectory", "project": {"project": "fixture"}},
    )
    assert response["result"]["outcome"] == "ok", response
    value = response["data"]
    component = next(x for x in value["components"] if x["name"] == "agentctl")
    assert component["data"] is None and component["inline_omitted"]
    assert component["status"] == component["presentation"] == "unavailable"
    saved = runtime.results.read(value["snapshot_ref"].rsplit("/", 1)[1])["rows"][0]
    assert saved["components"][2]["data"] == payload


def test_projects_context_preserves_native_components_and_bounds_large_pages(
    tmp_path, monkeypatch
):
    from functools import partial

    import test_actions_jobs
    from sinnix_agent_gateway import server as server_module
    from sinnix_agent_gateway.actions import projects
    from sinnix_agent_gateway.app import create_server
    from sinnix_agent_gateway.config import GatewayConfig
    from sinnix_agent_gateway.contexts import canonical_bytes
    from test_actions_jobs import OWNED

    monkeypatch.setattr(
        test_actions_jobs,
        "GatewayConfig",
        partial(GatewayConfig, max_result_bytes=16384),
    )
    _, runtime, jobs = make_server(tmp_path, monkeypatch, with_git=True)
    monkeypatch.setattr(
        runtime.beads,
        "task_authority_status",
        lambda project: {"revision": "tasks", "summary": {"total_issues": 2}},
    )
    jobs.responses["job.list"] = {
        "jobs": [{"output": "界" * 100000}],
        "truncated": False,
    }
    runtime.mcp_broker = Broker(failure=True)
    monkeypatch.setattr(server_module, "ALL_ACTIONS", (*OWNED, *projects.ACTIONS))
    server = create_server(runtime.config)
    response = call(server, "projects.context", {"target": {"project": "fixture"}})
    assert response["result"]["outcome"] == "ok", response
    value = response["data"]
    assert value["availability"] == "degraded"
    parts = {part["name"]: part for part in value["components"]}
    assert parts["git"]["status"] == "available"
    assert parts["agentctl"]["inline_omitted"]
    assert parts["agentctl"]["data"] is None
    saved = runtime.results.read(value["snapshot_ref"].rsplit("/", 1)[1])["rows"][0]
    assert saved["components"][2]["data"]["jobs"][0]["output"] == "界" * 100000
    assert value["project_id"] == "fixture"
    assert len(canonical_bytes(value)) <= 16384 - 4096
    assert not runtime.mcp_broker.calls


@pytest.mark.parametrize("available", [True, False])
def test_oversized_context_metadata_spills_complete_original_without_refusal(
    tmp_path, monkeypatch, available
):
    import base64
    import hashlib
    import json
    from functools import partial

    import test_actions_jobs
    from sinnix_agent_gateway.config import GatewayConfig

    monkeypatch.setattr(
        test_actions_jobs,
        "GatewayConfig",
        partial(GatewayConfig, max_result_bytes=16384),
    )
    server, runtime, _ = make_server(tmp_path, monkeypatch, with_git=True)
    reason = "complete metadata 界" * 2000
    observation = {
        "available": available,
        "reason": reason,
        "coverage": {"complete": False},
    }
    monkeypatch.setattr(runtime.observe, "machine_query", lambda operation: observation)
    response = call(
        server,
        "context.compose",
        {"intent": "incident", "project": {"project": "fixture"}},
    )
    assert response["result"]["outcome"] == "ok", response
    assert len(json.dumps(response, ensure_ascii=False).encode()) <= 16384
    artifact = response["data"]["artifact"]
    chunks = []
    offset = 0
    while offset is not None:
        page = runtime.artifacts.read(
            artifact["artifact_id"], offset=offset, max_bytes=4096
        )
        chunks.append(base64.b64decode(page["base64"]))
        offset = page["next_offset"]
    original = b"".join(chunks)
    assert hashlib.sha256(original).hexdigest() == page["sha256"]
    assert len(original) == artifact["bytes"]
    restored = json.loads(original)
    assert restored["availability"] == ("available" if available else "unavailable")
    assert restored["components"][0]["reason"] == reason
    assert restored["components"][0]["data"]["data"] == observation
    saved = runtime.results.read(restored["snapshot_ref"].rsplit("/", 1)[1])["rows"][0]
    assert saved["components"][0]["reason"] == reason


@pytest.mark.parametrize("kind", ["native", "model", "dataclass", "date"])
def test_presentation_size_preserves_typed_defaults_and_any_serialization(kind):
    from dataclasses import dataclass
    from datetime import date

    from pydantic import BaseModel
    from sinnix_agent_gateway.actions.contexts import (
        ComposedContext,
        _presentation_size,
    )
    from sinnix_agent_gateway.contexts import canonical_bytes

    class Model(BaseModel):
        label: str

    @dataclass
    class Record:
        label: str

    data = {
        "native": {"rows": ["界", (True, None)]},
        "model": Model(label="界"),
        "dataclass": Record(label="界"),
        "date": date(2026, 1, 1),
    }[kind]
    context = {
        "ref": "fixture",
        "intent": "project.overview",
        "target_ref": "fixture",
        "snapshot_ref": "snapshot",
        "total_budget_bytes": 4096,
        "components": [
            {
                "name": "fixture",
                "status": "available",
                "snapshot_ref": "snapshot",
                "data": data,
            }
        ],
    }
    expected = len(
        canonical_bytes(ComposedContext.model_validate(context).model_dump())
    )
    assert _presentation_size(context) == expected


def test_context_budget_does_not_copy_complete_native_owner_tree():
    import tracemalloc

    from sinnix_agent_gateway.actions.contexts import _within_budget

    data = {"rows": ["x" * 64] * 100000}
    context = {
        "ref": "fixture",
        "intent": "project.overview",
        "target_ref": "fixture",
        "snapshot_ref": "snapshot",
        "total_budget_bytes": 4096,
        "components": [
            {
                "name": "fixture",
                "status": "available",
                "snapshot_ref": "snapshot",
                "data": data,
            }
        ],
    }
    tracemalloc.start()
    try:
        result = _within_budget(context)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000
    assert result["components"][0]["inline_omitted"]
    assert context["components"][0]["data"] is data
    assert len(data["rows"]) == 100000


@pytest.mark.parametrize("intent", ["project.overview", "project.triage"])
def test_live_project_context_reads_native_owners_without_lynchpin(
    tmp_path, monkeypatch, intent
):
    server, runtime, jobs = make_server(tmp_path, monkeypatch, with_git=True)
    runtime.mcp_broker = Broker(failure=True)
    monkeypatch.setattr(
        runtime.beads,
        "task_authority_status",
        lambda project: {
            "project_id": project,
            "revision": "current-tasks",
            "summary": {"total_issues": 2},
            "attested": True,
        },
    )
    jobs.responses["job.list"] = {
        "jobs": [],
        "snapshot": {"source_revision": "queue-position"},
        "truncated": False,
    }
    response = call(
        server, "context.compose", {"intent": intent, "project": {"project": "fixture"}}
    )
    assert response["result"]["outcome"] == "ok", response
    value = response["data"]
    assert value["availability"] == "available"
    assert value["context_schema"] == "sinnix.native-project-context.v1"
    parts = {part["name"]: part for part in value["components"]}
    assert parts["beads"]["source_revision"] == "current-tasks"
    assert parts["agentctl"]["source_revision"] == "queue-position"
    assert parts["owners"]["data"]["owners"] == []
    assert parts["git"]["data"]["latest_commit"]["id"]
    assert parts["polylogue"]["coverage"]["requested"] is False
    assert not runtime.mcp_broker.calls
    snapshot = runtime.results.read(value["snapshot_ref"].rsplit("/", 1)[1])["rows"][0]
    assert snapshot["components"][1]["data"] == parts["beads"]["data"]


def test_native_context_preserves_available_code_when_tasks_fail(tmp_path, monkeypatch):
    from sinnix_agent_gateway.beads import BeadsError

    server, runtime, jobs = make_server(tmp_path, monkeypatch, with_git=True)

    def unavailable(project):
        raise BeadsError("task authority unavailable")

    monkeypatch.setattr(runtime.beads, "task_authority_status", unavailable)
    jobs.responses["job.list"] = {"jobs": [], "truncated": False}
    response = call(
        server,
        "context.compose",
        {"intent": "project.overview", "project": {"project": "fixture"}},
    )
    value = response["data"]
    assert value["availability"] == "degraded", response
    parts = {part["name"]: part for part in value["components"]}
    assert parts["git"]["status"] == "available"
    assert parts["beads"]["status"] == "unavailable"
    assert parts["beads"]["source_revision"] is None
    assert parts["beads"]["coverage"]["complete"] is False
    assert "unavailable" in parts["beads"]["reason"]


@pytest.mark.parametrize("failure", [False, True])
def test_optional_status_keeps_native_position_and_global_coverage(
    tmp_path, monkeypatch, failure
):
    server, runtime, jobs = make_server(tmp_path, monkeypatch, with_git=True)
    monkeypatch.setattr(
        runtime.beads, "task_authority_status", lambda project: {"revision": "tasks"}
    )
    jobs.responses["job.list"] = {"jobs": [], "truncated": False}
    runtime.mcp_broker = Broker(
        {"outcome": "ok", "value": {"commit_seq": 42, "schema_version": 5}},
        failure=failure,
    )
    response = call(
        server,
        "context.compose",
        {
            "intent": "project.overview",
            "project": {"project": "fixture"},
            "evidence": ["sinex"],
        },
    )
    part = next(p for p in response["data"]["components"] if p["name"] == "sinex")
    if failure:
        assert response["data"]["availability"] == "degraded"
        assert part["status"] == "unavailable"
        assert part["source_revision"] is None
        assert part["coverage"]["requested"] is True
        assert "unavailable" in part["reason"]
        return
    assert part["source_revision"] == "42"
    assert part["revision_kind"] == "owner"
    assert "global" in part["coverage"]["scope"]
    assert part["data"]["data"]["value"]["schema_version"] == 5
    assert part["observed_at"]
    assert [call[:3] for call in runtime.mcp_broker.calls] == [
        (
            "sinex",
            "sinex_read",
            {"operation": "status", "format": "json", "arguments": {}},
        )
    ]


def test_project_context_counts_active_jobs_and_live_owners_separately(
    tmp_path, monkeypatch
):
    """Paged finished jobs are not missing coverage, and interactive owners
    working in a project checkout are visible when no job is active."""
    from agentctl import agents

    server, runtime, jobs = make_server(tmp_path, monkeypatch, with_git=True)
    monkeypatch.setattr(
        runtime.beads, "task_authority_status", lambda project: {"revision": "tasks"}
    )
    jobs.responses["job.list"] = {
        "jobs": [DONE],
        "coverage": {
            "active": {"returned": 0, "total": 0},
            "terminal": {"returned": 1, "total": 243},
        },
        "next_cursor": "more",
        "truncated": True,
    }
    inside = str((tmp_path / "project" / "pkgs").resolve())
    owners = [
        {"owner": "gateway", "cwd": inside, "session": "claude-code:x"},
        {"owner": "elsewhere", "cwd": str(tmp_path / "other"), "session": None},
    ]
    probed = []
    monkeypatch.setattr(agents, "inventory", lambda: iter([dict(o) for o in owners]))

    def read_state(row, **kwargs):
        assert row["owner"] == "gateway"
        return "working"

    monkeypatch.setattr(agents, "state", read_state)
    monkeypatch.setattr(
        agents,
        "claims",
        lambda cwd: probed.append(cwd) or {"owner-gateway": ["fixture-1"]},
    )
    monkeypatch.setattr(agents, "activity_age", lambda row: 5)

    response = call(
        server,
        "context.compose",
        {"intent": "project.overview", "project": {"project": "fixture"}},
    )
    value = response["data"]
    assert value["availability"] == "available", response
    parts = {part["name"]: part for part in value["components"]}
    assert parts["agentctl"]["status"] == "available"
    assert parts["agentctl"]["coverage"]["complete"] is True
    assert parts["agentctl"]["coverage"]["terminal_history"]["total"] == 243
    listed = parts["owners"]["data"]["owners"]
    assert [row["owner"] for row in listed] == ["gateway"]
    assert listed[0]["claims"] == ["fixture-1"]
    assert probed == [inside]


def test_project_context_degrades_when_active_jobs_are_cut_off(tmp_path, monkeypatch):
    server, runtime, jobs = make_server(tmp_path, monkeypatch, with_git=True)
    monkeypatch.setattr(
        runtime.beads, "task_authority_status", lambda project: {"revision": "tasks"}
    )
    jobs.responses["job.list"] = {
        "jobs": [],
        "coverage": {
            "active": {"returned": 20, "total": 25},
            "terminal": {"returned": 0, "total": 0},
        },
        "truncated": True,
    }
    response = call(
        server,
        "context.compose",
        {"intent": "project.triage", "project": {"project": "fixture"}},
    )
    parts = {part["name"]: part for part in response["data"]["components"]}
    assert parts["agentctl"]["status"] == "degraded"
    assert response["data"]["availability"] == "degraded"
