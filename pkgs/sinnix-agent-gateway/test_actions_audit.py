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
            hub_socket_path=tmp_path / "hub.sock",
        )
    )


def test_verify_and_receipt(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    first = call(rt, "audit.verify", {}, BY_NAME)
    assert first["data"]["valid"] is True
    receipt_id = first["receipt"]["receipt_id"]
    receipt = call(rt, "audit.receipt", {"receipt_id": receipt_id}, BY_NAME)["data"]
    assert (
        receipt["ref"] == f"sinnix://receipts/{receipt_id}"
        and receipt["operation"] == "audit.verify"
    )
    assert receipt["schema_name"] == "sinnix.gateway-audit-receipt.v1"
    again = call(rt, "audit.verify", {}, BY_NAME)["data"]
    assert again["checked"] >= 2 and again["head_hash"]
    missing = call(
        rt,
        "audit.receipt",
        {"ref": "sinnix://receipts/00000000-0000-0000-0000-000000000000"},
        BY_NAME,
    )
    assert missing["error"]["code"] == "not_found"


def test_results_get(tmp_path: Path) -> None:
    rt = runtime(tmp_path)
    missing = call(rt, "results.get", {"result_id": "nope"}, BY_NAME)
    assert missing["error"]["code"] == "not_found"

