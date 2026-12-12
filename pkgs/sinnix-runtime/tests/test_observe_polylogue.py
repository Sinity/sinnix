"""Exercise the installed client's status envelope at the subprocess boundary."""

import json
import subprocess

import pytest

from sinnix_runtime.observe.sources import polylogue

PRIVATE = "fixture-private-detail"
STATUS = {
    "pid": 4242,
    "uptime_seconds": 60,
    "busy": True,
    "caught_up": False,
    "full_scans": 3,
    "headline": {"state": "problem", "words": PRIVATE, "problems": [PRIVATE]},
    "archive": f"/fixture/{PRIVATE}",
    "last_report": {
        "inputs_changed": 2,
        "messages_written": 5,
        "seconds": 0.5,
        "unreadable_roots": [f"/fixture/{PRIVATE}"],
        "errors": [{"subject": PRIVATE, "message": PRIVATE}],
    },
    "store": {
        "sessions": 7,
        "messages": 70,
        "parse_states": {"done": 3, PRIVATE: 1},
        "search_pending": 5,
        "search_pending_is_minimum": True,
        "unused": [[PRIVATE, 1]],
    },
    "running": {"sessions": [{"cwd": f"/fixture/{PRIVATE}"}]},
}


def fake_polylogue(tmp_path, monkeypatch, body: str, code: int = 0):
    script = tmp_path / "polylogue"
    script.write_text(
        f"#!/bin/sh\n"
        f'[ "$*" = "status --json" ] || exit 2\n'
        f"printf '%s\\n' '{body}'\nprintf '%s\\n' '{PRIVATE}' >&2\nexit {code}\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("SINNIX_OBSERVE_POLYLOGUE", str(script))


@pytest.mark.parametrize(("outcome", "code"), [("ok", 0), ("degraded", 5)])
def test_status_retains_aggregates_without_private_fields(
    tmp_path, monkeypatch, outcome, code
):
    answer = {"outcome": outcome, "value": STATUS, "notes": [PRIVATE]}
    if outcome == "degraded":
        answer["missing"] = [PRIVATE]
    fake_polylogue(tmp_path, monkeypatch, json.dumps(answer), code)

    result = polylogue.collect_polylogue_status()

    assert result == {
        "unit": "polylogue-live.service",
        "available": True,
        "outcome": outcome,
        "pid": 4242,
        "uptime_seconds": 60,
        "busy": True,
        "caught_up": False,
        "full_scans": 3,
        "store": {
            "sessions": 7,
            "messages": 70,
            "parse_states": {"done": 3},
            "search_pending": 5,
            "search_pending_is_minimum": True,
        },
        "last_report": {
            "inputs_changed": 2,
            "messages_written": 5,
            "seconds": 0.5,
            "error_count": 1,
        },
        **({"gaps": ["polylogue.status.degraded"]} if code == 5 else {}),
    }


def test_starting_daemon_can_report_degraded_before_store_totals(tmp_path, monkeypatch):
    status = {
        **STATUS,
        "totals_error": PRIVATE,
        "last_report": {
            "inputs_changed": True,
            "messages_written": PRIVATE,
            "bytes_read": -1,
            "seconds": float("nan"),
            "errors": [],
        },
    }
    del status["store"]
    answer = {"outcome": "degraded", "value": status, "missing": [PRIVATE]}
    fake_polylogue(tmp_path, monkeypatch, json.dumps(answer), 5)

    result = polylogue.collect_polylogue_status()

    assert result["outcome"] == "degraded"
    assert result["available"] is True
    assert "store" not in result
    assert result["last_report"] == {"error_count": 0}
    assert PRIVATE not in json.dumps(result)


def test_failed_client_never_returns_stdout_or_stderr(tmp_path, monkeypatch):
    answer = {"outcome": "error", "error": {"kind": "not_running", "message": PRIVATE}}
    fake_polylogue(tmp_path, monkeypatch, json.dumps(answer), 6)

    assert polylogue.collect_polylogue_status() == {
        "unit": "polylogue-live.service",
        "available": False,
        "outcome": "unavailable",
        "gaps": ["polylogue.status.failed"],
        "returncode": 6,
    }


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (PRIVATE, 0),
        ("[]", 0),
        (json.dumps(STATUS), 0),
        (json.dumps({"outcome": "degraded", "value": []}), 5),
        (json.dumps({"outcome": "degraded", "value": {}}), 5),
        (json.dumps({"outcome": "degraded", "value": STATUS}), 0),
    ],
)
def test_unreadable_answer_is_a_gap(tmp_path, monkeypatch, body, code):
    fake_polylogue(tmp_path, monkeypatch, body, code)

    assert polylogue.collect_polylogue_status() == {
        "unit": "polylogue-live.service",
        "available": False,
        "outcome": "unavailable",
        "gaps": ["polylogue.status.unreadable"],
    }


def test_timed_out_status_is_a_gap_without_partial_output(monkeypatch):
    def timed_out(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"], output=PRIVATE)

    monkeypatch.setenv("SINNIX_OBSERVE_POLYLOGUE", "polylogue")
    monkeypatch.setattr(polylogue.subprocess, "run", timed_out)

    assert polylogue.collect_polylogue_status() == {
        "unit": "polylogue-live.service",
        "available": False,
        "outcome": "unavailable",
        "gaps": ["polylogue.status.unreachable"],
    }
