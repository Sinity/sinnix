from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from sinnix_agent_gateway.captures import CaptureService, capture_lanes
from sinnix_agent_gateway.config import GatewayConfig
from sinnix_lib.layout import ACTIVITY_LANES, capture_lane_path


def make_inventory(tmp_path: Path) -> tuple[Path, dict[str, Path]]:
    activity_root = tmp_path / "activity"
    machine_root = tmp_path / "machine"
    lane_paths = {
        "mpris": capture_lane_path(activity_root, "mpris"),
        "clipboard": capture_lane_path(activity_root, "clipboard"),
        "router": machine_root / "router",
    }
    for lane, path in lane_paths.items():
        path.mkdir(parents=True)
        (path / f"{lane}-index.jsonl").write_text('{"ts":1,"seq":1}\n')
    inventory = tmp_path / "runtime-inventory.json"
    inventory.write_text(
        json.dumps(
            {
                "captures": [
                    {"name": lane, "path": str(path)}
                    for lane, path in lane_paths.items()
                ]
            }
        )
    )
    return inventory, lane_paths


def config(tmp_path: Path) -> tuple[GatewayConfig, dict[str, Path]]:
    inventory, lane_paths = make_inventory(tmp_path)
    return (
        GatewayConfig(
            state_dir=tmp_path / "state",
            projects={},
            runtime_inventory=inventory,
        ),
        lane_paths,
    )


def test_freshness_uses_sidecar_progress_when_directory_mtime_is_stale(
    tmp_path: Path,
) -> None:
    gateway_config, lane_paths = config(tmp_path)
    lane = lane_paths["mpris"]
    old = time.time() - 3_600
    os.utime(lane, (old, old))
    index = lane / "mpris-index.jsonl"
    with index.open("a") as handle:
        handle.write('{"ts":2,"seq":2}\n')

    service = CaptureService(gateway_config)
    evidence = service.freshness("mpris")

    assert evidence["available"] is True
    assert evidence["progress_path"] == str(index)
    assert evidence["mtime"] > old


def test_freshness_uses_declared_file_and_reports_missing_directory_progress(
    tmp_path: Path,
) -> None:
    inventory = tmp_path / "runtime-inventory.json"
    direct_file = tmp_path / "machine" / "telemetry.jsonl"
    directory = tmp_path / "machine" / "empty-lane"
    direct_file.parent.mkdir(parents=True)
    directory.mkdir()
    direct_file.write_text("record\n")
    inventory.write_text(
        json.dumps(
            {
                "captures": [
                    {"name": "telemetry", "path": str(direct_file)},
                    {"name": "empty", "path": str(directory)},
                ]
            }
        )
    )
    service = CaptureService(
        GatewayConfig(
            state_dir=tmp_path / "state",
            projects={},
            runtime_inventory=inventory,
        ),
    )

    assert service.freshness("telemetry")["progress_path"] == str(direct_file)
    assert service.freshness("empty") == {
        "available": False,
        "reason": "capture lane has no admitted progress record",
        "lane": "empty",
    }


@pytest.mark.parametrize("payload", ["{", "[]", "{}", '{"captures":null}'])
def test_unusable_inventory_is_not_measured_as_zero_lanes(tmp_path, payload):
    from sinnix_agent_gateway.captures import CaptureInventoryUnavailableError

    gateway_config, _ = config(tmp_path)
    gateway_config.runtime_inventory.write_text(payload)
    with pytest.raises(CaptureInventoryUnavailableError):
        capture_lanes(gateway_config.runtime_inventory)


def test_missing_and_denied_inventory_are_not_empty(tmp_path, monkeypatch):
    from sinnix_agent_gateway.captures import CaptureInventoryUnavailableError

    gateway_config, _ = config(tmp_path)
    gateway_config.runtime_inventory.unlink()
    with pytest.raises(CaptureInventoryUnavailableError, match="unavailable"):
        capture_lanes(gateway_config.runtime_inventory)

    def denied(*args, **kwargs):
        raise PermissionError("synthetic denied inventory")

    monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(CaptureInventoryUnavailableError, match="denied inventory"):
        capture_lanes(gateway_config.runtime_inventory)


def test_accessible_empty_inventory_is_valid(tmp_path):
    gateway_config, _ = config(tmp_path)
    gateway_config.runtime_inventory.write_text('{"captures": []}')
    assert capture_lanes(gateway_config.runtime_inventory) == {}


def test_undeclared_capture_lanes_are_refused(tmp_path: Path) -> None:
    cfg, _ = config(tmp_path)
    service = CaptureService(cfg)
    for operation in (
        lambda lanes: service.lane(lanes[0]),
        lambda lanes: service.freshness(lanes[0]),
    ):
        with pytest.raises(ValueError, match="not declared"):
            operation(["future"])


@pytest.mark.parametrize("identity", ACTIVITY_LANES)
def test_managed_lane_contract_round_trips_shared_layout(
    tmp_path: Path, identity: str
) -> None:
    root = tmp_path / "custom-capture-root"
    path = capture_lane_path(root, identity)
    path.mkdir(parents=True)
    index = path / f"{identity}-index.jsonl"
    index.write_text('{"ts":1,"seq":1}\n')
    inventory = tmp_path / "inventory.json"
    inventory.write_text(
        json.dumps({"captures": [{"name": "display-name", "path": str(path)}]})
    )
    service = CaptureService(
        GatewayConfig(
            state_dir=tmp_path / "state", projects={}, runtime_inventory=inventory
        ),
    )
    lane = service.lane("display-name")
    assert lane["native_lane"] == identity
    assert lane["capture_root"] == str(root)
    assert service.freshness("display-name")["progress_path"] == str(index)


def test_retired_flat_managed_lane_is_not_admitted_as_empty(tmp_path: Path) -> None:
    lane = tmp_path / "activity" / "mpris"
    lane.mkdir(parents=True)
    (lane / "mpris-index.jsonl").write_text('{"ts":1,"seq":1}\n')
    inventory = tmp_path / "inventory.json"
    inventory.write_text(
        json.dumps({"captures": [{"name": "mpris", "path": str(lane)}]})
    )
    service = CaptureService(
        GatewayConfig(
            state_dir=tmp_path / "state", projects={}, runtime_inventory=inventory
        ),
    )
    assert not service.freshness("mpris")["available"]
