"""`sinnix status`: composition, degrade paths, and the folded
session-start outages contract."""

from __future__ import annotations

import json
import subprocess
import threading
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

HEALTH_MIXED: dict[str, Any] = {
    "capture:mpris": {"status": "stale", "since": 86_400.0},
    "capture:webhistory": {"status": "healthy"},
    "service:user:sinnix-capture-kitty-scrollback.service": {"status": "failed"},
}


def compose(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "list_units": lambda: {"missing": [], "units": UNITS},
        "read_health": lambda: HEALTH_MIXED,
        "bd_head": lambda: {"available": False},
        "read_delivery": lambda: {},
    }
    arguments.update(overrides)
    return status.compose(**arguments)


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


def test_list_failed_units_reads_both_managers_concurrently() -> None:
    calls = []
    both_started = threading.Barrier(2, timeout=5)

    def runner(argv, **_kwargs):
        calls.append(argv)
        # Neither manager waits for the other: each read only returns once
        # both have started.
        both_started.wait()
        rows = [
            {"unit": "a.service", "active": "failed", "sub": "failed"},
            {"unit": "b.service", "active": "activating", "sub": "start"},
        ]
        return subprocess.CompletedProcess(argv, 0, json.dumps(rows), "")

    read = status.list_failed_units(runner)
    assert read["missing"] == []
    assert [u["manager"] for u in read["units"]] == ["system", "user"]
    assert {u["unit"] for u in read["units"]} == {"a.service"}
    assert sum("--user" in argv for argv in calls) == 1


def test_list_failed_units_names_the_manager_that_did_not_answer() -> None:
    def runner(argv, **_kwargs):
        if "--user" in argv:
            raise subprocess.TimeoutExpired(argv, status.SYSTEMCTL_TIMEOUT)
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    assert status.list_failed_units(runner) == {"missing": ["user"], "units": []}
    assert status.list_failed_units(failing_runner)["missing"] == ["system", "user"]


def test_one_silent_manager_is_partial_never_healthy() -> None:
    data = compose(
        list_units=lambda: {"missing": ["user"], "units": []},
        read_health=lambda: {"capture:webhistory": {"status": "healthy"}},
    )
    assert data["system"]["status"] == "partial"
    assert "user systemd manager did not answer" in data["system"]["summary"]
    assert "healthy" not in data["system"]["summary"]
    assert status.render_attention(data) == (
        "Machine needs attention (`sinnix status` for detail):\n"
        "- systemd user manager did not answer; its failed units are unknown\n"
    )


def test_system_verdict_reports_attention_for_bad_units() -> None:
    state, summary = status.system_verdict(UNITS)
    assert state == "attention"
    assert "1 unit failed" in summary
    assert "activating" not in summary
    assert status.system_verdict(UNITS[1:])[0] == "healthy"


def test_system_verdict_healthy_when_nothing_is_wrong() -> None:
    assert status.system_verdict([]) == ("healthy", "The system is healthy.")


def test_capture_freshness_counts_and_lists_non_healthy() -> None:
    freshness = status.capture_freshness(HEALTH_MIXED)
    assert freshness["available"] is True
    assert freshness["total"] == 3
    assert freshness["healthy"] == 1
    assert freshness["non_healthy"] == [
        {"key": "capture:mpris", "status": "stale", "since": "1970-01-02T00:00:00Z"},
        {
            "key": "service:user:sinnix-capture-kitty-scrollback.service",
            "status": "failed",
            "since": None,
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
    assert status.bd_ready_head(runner=make_runner("not json")) == {"available": False}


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
    assert data["capture_freshness"]["healthy"] == 1
    assert data["beads"]["available"] is True


def test_compose_without_systemd_keeps_health() -> None:
    data = compose(
        list_units=lambda: {"missing": ["system", "user"], "units": []},
        read_health=lambda: {"capture:webhistory": {"status": "healthy"}},
    )
    assert data["system"]["status"] == "unavailable"
    assert data["capture_freshness"]["total"] == 1
    # Failing lanes still decide the verdict when systemd is silent.
    data = compose(list_units=lambda: {"missing": ["system", "user"], "units": []})
    assert data["system"]["status"] == "attention"
    assert "2 health lanes failing" in data["system"]["summary"]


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
    assert "health lane stale: capture:mpris (since 1970-01-02T00:00:00Z)" in text
    assert (
        "health lane failed: service:user:sinnix-capture-kitty-scrollback.service\n"
        in text
    )

    healthy = {
        "system": {"status": "healthy"},
        "capture_freshness": {"available": True, "non_healthy": []},
        "desktop_delivery": {"status": "ok"},
    }
    assert status.render_attention(healthy) == ""


def test_attention_writes_recorded_evidence_before_reading_systemd(
    monkeypatch, capsys
) -> None:
    """A caller that stops waiting on a slow systemd keeps the stored
    health evidence, because it was written first."""
    monkeypatch.setattr(status, "current_state", lambda: HEALTH_MIXED)
    monkeypatch.setattr(status, "desktop_delivery", lambda: {})

    def slow_systemd():
        assert "health lane stale: capture:mpris" in capsys.readouterr().out
        return {"missing": ["system"], "units": []}

    monkeypatch.setattr(status, "list_failed_units", slow_systemd)
    assert status.main(["--attention"]) == 0
    out = capsys.readouterr().out
    assert "Machine needs attention" not in out
    assert out == (
        "- systemd system manager did not answer; its failed units are unknown\n"
    )
