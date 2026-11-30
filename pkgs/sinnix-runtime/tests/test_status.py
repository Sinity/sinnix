"""`sinnix status`: composition, degrade paths, and the folded
session-start outages contract."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from sinnix_runtime import status

UNITS: list[dict[str, Any]] = [
    {
        "unit": "sinnix-capture-kitty-scrollback.service",
        "manager": "user",
        "active_state": "failed",
        "sub_state": "failed",
    },
    {
        "unit": "sinnix-midflight.service",
        "manager": "system",
        "active_state": "activating",
        "sub_state": "start",
    },
]

INVENTORY: dict[str, Any] = {
    "schema": "sinnix-runtime-inventory-v2",
    "units": {
        "sinex": {
            "unit": "sinex.service",
            "expectedDown": "repair in progress (sinnix-abcd, since 2026-07-10)",
        },
        "stt": {
            "unit": "sinnix-stt.service",
            "expectedDown": None,
        },
    },
}

HEALTH_MIXED: dict[str, Any] = {
    "capture:video-resolve": {"status": "stale"},
    "capture:webhistory": {"status": "healthy"},
    "service:user:sinnix-capture-kitty-scrollback.service": {"status": "failed"},
}


def compose(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "list_units": lambda: UNITS,
        "read_health": lambda: HEALTH_MIXED,
        "read_static": lambda _path: INVENTORY,
        "bd_head": lambda: {"available": False},
        "read_delivery": lambda: {},
    }
    arguments.update(overrides)
    return status.compose(static_inventory_path=Path("/nonexistent"), **arguments)


def make_runner(stdout: str, returncode: int = 0):
    def runner(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            args=["bd"], returncode=returncode, stdout=stdout, stderr=""
        )

    return runner


def failing_runner(*_args: Any, **_kwargs: Any):
    raise FileNotFoundError("bd not found")


# --------------------------------------------------------------------------
# pure composition helpers
# --------------------------------------------------------------------------


def test_list_attention_units_reads_both_managers() -> None:
    calls = []

    def runner(argv, **_kwargs):
        calls.append(argv)
        rows = [
            {"unit": "a.service", "active": "failed", "sub": "failed"},
            {"unit": "b.service", "active": "active", "sub": "running"},
        ]
        return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")

    units = status.list_attention_units(runner)
    assert [u["manager"] for u in units] == ["system", "user"]
    assert {u["unit"] for u in units} == {"a.service"}
    assert "--user" in calls[1] and "--user" not in calls[0]


def test_list_attention_units_unavailable_when_no_manager_answers() -> None:
    assert status.list_attention_units(failing_runner) is None


def test_system_verdict_reports_attention_for_bad_units() -> None:
    state, summary = status.system_verdict(UNITS)
    assert state == "attention"
    assert "1 unit failed" in summary
    assert "1 unit stuck activating" in summary


def test_system_verdict_healthy_when_nothing_is_wrong() -> None:
    assert status.system_verdict([]) == ("healthy", "The system is healthy.")


def test_acknowledged_outages_extracts_only_down_true() -> None:
    rows = status.acknowledged_outages(INVENTORY)
    assert rows == [
        {
            "surface": "sinex",
            "unit": "sinex.service",
            "reason": "repair in progress (sinnix-abcd, since 2026-07-10)",
        }
    ]


def test_acknowledged_outages_absent_inventory_is_empty() -> None:
    assert status.acknowledged_outages(None) == []
    assert status.acknowledged_outages({"units": "not-a-dict"}) == []


def test_capture_freshness_counts_and_lists_non_healthy() -> None:
    freshness = status.capture_freshness(HEALTH_MIXED)
    assert freshness["available"] is True
    assert freshness["total"] == 3
    assert freshness["healthy"] == 1
    assert freshness["non_healthy"] == [
        {"key": "capture:video-resolve", "status": "stale"},
        {
            "key": "service:user:sinnix-capture-kitty-scrollback.service",
            "status": "failed",
        },
    ]


def test_capture_freshness_unavailable_when_lanes_missing() -> None:
    assert status.capture_freshness(None) == {"available": False}
    assert status.capture_freshness({}) == {"available": False}


# --------------------------------------------------------------------------
# bd subprocess composition
# --------------------------------------------------------------------------


def test_bd_ready_head_parses_and_truncates() -> None:
    items = [
        {"id": f"sinnix-{i}", "title": f"item {i}", "priority": 3} for i in range(8)
    ]
    result = status.bd_ready_head(runner=make_runner(json.dumps(items)))
    assert result["available"] is True
    assert result["total"] == 8
    assert len(result["ready"]) == 5
    assert result["ready"][0] == {"id": "sinnix-0", "title": "item 0", "priority": 3}


def test_bd_ready_head_absent_on_nonzero_exit() -> None:
    result = status.bd_ready_head(
        runner=make_runner("Error: no beads database found", 1)
    )
    assert result == {"available": False}


def test_bd_ready_head_absent_on_missing_binary() -> None:
    assert status.bd_ready_head(runner=failing_runner) == {"available": False}


def test_bd_ready_head_absent_on_malformed_json() -> None:
    assert status.bd_ready_head(runner=make_runner("not json")) == {
        "available": False
    }


# --------------------------------------------------------------------------
# compose(): the three cases the team asked for
# --------------------------------------------------------------------------


def test_compose_with_units_health_and_beads() -> None:
    data = compose(
        bd_head=lambda: {
            "available": True,
            "total": 1,
            "ready": [{"id": "x", "title": "y", "priority": 1}],
        }
    )
    assert data["schema"] == status.SCHEMA
    assert data["system"]["status"] == "attention"
    assert data["acknowledged_outages"][0]["surface"] == "sinex"
    assert data["capture_freshness"]["healthy"] == 1
    assert data["beads"]["available"] is True


def test_compose_without_systemd_keeps_inventory_and_health() -> None:
    data = compose(list_units=lambda: None)
    assert data["system"]["status"] == "unavailable"
    assert data["acknowledged_outages"][0]["surface"] == "sinex"
    assert data["capture_freshness"]["total"] == 3


def test_compose_no_beads_workspace() -> None:
    data = compose()
    assert data["beads"] == {"available": False}
    # Human rendering must not mention the beads section at all.
    assert "Beads ready" not in status.render_human(data)


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------


def test_render_human_healthy_system_has_no_attention_rows() -> None:
    data = {
        "generated_at": "2026-08-18T00:00:00Z",
        "system": {"status": "healthy", "summary": "The system is healthy."},
        "acknowledged_outages": [],
        "capture_freshness": {
            "available": True,
            "total": 5,
            "healthy": 5,
            "non_healthy": [],
        },
        "beads": {"available": False},
    }
    text = status.render_human(data)
    assert "The system is healthy." in text
    assert "FAILED" not in text
    assert "Acknowledged outages" not in text
    assert "5/5 healthy" in text


def test_render_human_includes_every_populated_section() -> None:
    data = compose(
        bd_head=lambda: {
            "available": True,
            "total": 2,
            "ready": [{"id": "a", "title": "t", "priority": 1}],
        }
    )
    text = status.render_human(data)
    assert "FAILED      sinnix-capture-kitty-scrollback.service (user)" in text
    assert "ACTIVATING  sinnix-midflight.service (system)" in text
    assert "Acknowledged outages (1" in text
    assert "sinex (sinex.service)" in text
    assert "Capture/health lanes: 1/3 healthy" in text
    assert "Beads ready (1 of 2):" in text


# --------------------------------------------------------------------------
# visibility: failed desktop delivery, failing lanes, the attention block
# --------------------------------------------------------------------------


def test_failed_desktop_delivery_is_the_first_line() -> None:
    data = compose(
        read_delivery=lambda: {"status": "failed", "at": "2026-11-08T23:00:00Z"}
    )
    text = status.render_human(data)
    assert text.splitlines()[2].startswith("Desktop notices are not being delivered")


def test_failing_lanes_are_counted_in_the_headline() -> None:
    data = compose()
    assert "2 health lanes failing" in data["system"]["summary"]


def test_attention_block_lists_problems_and_is_empty_when_healthy() -> None:
    data = compose(read_delivery=lambda: {"status": "failed", "at": "t"})
    text = status.render_attention(data)
    assert "desktop notices failing since t" in text
    assert "unit failed: sinnix-capture-kitty-scrollback.service" in text
    assert "health lane stale: capture:video-resolve" in text

    healthy = {
        "system": {"status": "healthy"},
        "capture_freshness": {"available": True, "non_healthy": []},
        "acknowledged_outages": [],
        "desktop_delivery": {"status": "ok"},
    }
    assert status.render_attention(healthy) == ""
