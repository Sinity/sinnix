"""Public snapshot references survive owner changes and server recreation."""

from __future__ import annotations

import json
from pathlib import Path

import anyio
from conftest import ok
from sinnix_agent_gateway.app import create_server
from sinnix_agent_gateway.config import GatewayConfig, ProjectConfig


def fixture(tmp_path: Path) -> tuple[GatewayConfig, None]:
    project = tmp_path / "project"
    project.mkdir(parents=True)
    config = GatewayConfig(
        state_dir=tmp_path / "state",
        projects={"fixture": ProjectConfig(project_id="fixture", path=project)},
    )
    return config, None


def read_resource(server, reference: str) -> dict:
    async def read():
        result = await server.read_resource(reference)
        return json.loads(list(result)[0].content)

    return anyio.run(read)


def test_context_public_retrieval_after_restart_retains_provenance(
    tmp_path: Path,
) -> None:
    config, _ = fixture(tmp_path)
    server = create_server(config)
    context = ok(
        server,
        "projects.context",
        {"intent": "project.overview", "target": {"project": "fixture"}},
    )
    reference = context["snapshot_ref"]
    restarted = create_server(config)
    stored = ok(restarted, "results.get", {"ref": reference})["envelope"]
    retained = stored["rows"][0]
    assert retained["next_actions"] == context["next_actions"]
    assert retained["project_id"] == context["project_id"]
    assert retained["intent"] == context["intent"]
    assert retained["target_ref"] == context["target_ref"]
    assert retained["component_plan"] == context["component_plan"]
    for original, row in zip(
        context["components"], retained["components"], strict=True
    ):
        assert row["name"] == original["name"]
        assert row["source_revision"] == original["source_revision"]
        assert row.get("source_ref") == original.get("source_ref")
        assert row.get("data") == original.get("data")
        assert row["snapshot_ref"] == reference
    assert read_resource(restarted, reference) == stored
    assert (
        ok(create_server(config), "results.get", {"ref": reference})["envelope"]
        == stored
    )
