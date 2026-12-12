"""Aggregate the live daemon's `polylogue status --json` answer."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

POLYLOGUE_UNIT = "polylogue-live.service"
STATUS_OUTCOMES = {0: "ok", 5: "degraded"}
STORE_COUNTERS = (
    "sessions",
    "messages",
    "inputs",
    "revisions",
    "stored_bytes",
    "search_pending",
    "summaries_pending",
)
PARSE_STATES = (
    "parsing",
    "repeated",
    "no_parser",
    "done",
    "waiting",
    "refused",
    "failed",
)
REPORT_COUNTERS = ("inputs_seen", "inputs_changed", "bytes_read", "messages_written")


def _counters(value: Any, keys: tuple[str, ...]) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    return {
        key: count
        for key in keys
        if type(count := value.get(key)) is int and count >= 0
    }


def collect_polylogue_status(timeout: float = 20.0) -> dict[str, Any]:
    """Keep typed aggregates and omit the client's free-text diagnostics."""
    source: dict[str, Any] = {
        "unit": POLYLOGUE_UNIT,
        "available": False,
        "outcome": "unavailable",
    }
    executable = os.environ.get("SINNIX_OBSERVE_POLYLOGUE") or shutil.which("polylogue")
    if not executable:
        return {**source, "gaps": ["polylogue.status.no_executable"]}
    try:
        done = subprocess.run(
            [executable, "status", "--json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {**source, "gaps": ["polylogue.status.unreachable"]}

    outcome = STATUS_OUTCOMES.get(done.returncode)
    if outcome is None:
        return {
            **source,
            "gaps": ["polylogue.status.failed"],
            "returncode": done.returncode,
        }
    unreadable = {**source, "gaps": ["polylogue.status.unreadable"]}
    try:
        answer = json.loads(done.stdout)
    except (UnicodeDecodeError, ValueError):
        return unreadable
    if not isinstance(answer, dict) or answer.get("outcome") != outcome:
        return unreadable
    status = answer.get("value")
    if not isinstance(status, dict):
        return unreadable
    runtime = _counters(status, ("pid", "uptime_seconds", "full_scans"))
    if (
        not runtime.get("pid")
        or "uptime_seconds" not in runtime
        or type(status.get("busy")) is not bool
        or type(status.get("caught_up")) is not bool
    ):
        return unreadable

    source.update(
        available=True,
        outcome=outcome,
        busy=status["busy"],
        caught_up=status["caught_up"],
        **runtime,
    )
    if outcome == "degraded":
        source["gaps"] = ["polylogue.status.degraded"]

    store = status.get("store")
    if isinstance(store, dict):
        totals: dict[str, Any] = _counters(store, STORE_COUNTERS)
        if isinstance(store.get("parse_states"), dict):
            totals["parse_states"] = _counters(store["parse_states"], PARSE_STATES)
        if type(store.get("search_pending_is_minimum")) is bool:
            totals["search_pending_is_minimum"] = store["search_pending_is_minimum"]
        source["store"] = totals

    report = status.get("last_report")
    if isinstance(report, dict):
        last_report: dict[str, Any] = _counters(report, REPORT_COUNTERS)
        seconds = report.get("seconds")
        if type(seconds) in (int, float) and 0 <= seconds < float("inf"):
            last_report["seconds"] = seconds
        if isinstance(report.get("errors"), list):
            last_report["error_count"] = len(report["errors"])
        source["last_report"] = last_report
    return source
