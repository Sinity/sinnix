"""Typed audit and results actions."""

from __future__ import annotations

from pathlib import Path

from sinnix_agent_gateway.actions import audit
from sinnix_agent_gateway.config import GatewayConfig
from sinnix_agent_gateway.runtime import Runtime
from test_actions_machine import call

BY_NAME = {action.name: action for action in audit.ACTIONS}


def runtime(tmp_path: Path) -> Runtime:
    return Runtime.create(
        GatewayConfig(
            state_dir=tmp_path / "state",
            projects={},
        )
    )


def test_verify(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    first = call(rt, "audit.verify", {}, BY_NAME)
    assert first["data"]["valid"] is True
    again = call(rt, "audit.verify", {}, BY_NAME)["data"]
    assert again["checked"] == 1 and again["head_hash"]


def test_results_get(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    missing = call(rt, "results.get", {"result_id": "nope"}, BY_NAME)
    assert missing["error"]["code"] == "not_found"
