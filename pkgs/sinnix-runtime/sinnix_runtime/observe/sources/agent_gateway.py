"""Bounded observation of AgentCTL's current queue projection.

Pueue owns the queue. AgentCTL reduces its one full status read before this
observer sees it, so this source neither reads retired job records nor joins
current jobs to historical transcript search.
"""

from __future__ import annotations

import json
import os
from typing import Any

from sinnix_lib.process import run_bounded

MAX_RESPONSE_BYTES = 1_048_576


def _snapshot(limit: int) -> dict[str, Any]:
    command = os.environ.get("AGENTCTL_EXECUTABLE", "agentctl")
    # AgentCTL starts native clients of its own. Stop the entire process
    # group on timeout or excess output, before closing its pipes.
    probe = run_bounded(
        [command, "--json", "job", "snapshot", "--limit", str(limit)],
        timeout=5,
        stdout_limit=MAX_RESPONSE_BYTES,
        stderr_limit=65_536,
    )
    if probe.limited:
        raise RuntimeError(f"{command} response exceeds the protocol bound")
    if probe.error is not None:
        raise RuntimeError(f"{command} is unavailable: {probe.error}")
    if probe.returncode != 0:
        raise RuntimeError(f"{command} rejected the request")
    output = probe.stdout.decode("utf-8", "replace")
    if len(output.encode()) > MAX_RESPONSE_BYTES:
        raise RuntimeError(f"{command} response exceeds the protocol bound")
    try:
        value = json.loads(output)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"{command} returned malformed JSON") from error
    if (
        not isinstance(value, dict)
        or value.get("schema") != "sinnix.agentctl.job-snapshot.v1"
        or not isinstance(value.get("groups"), dict)
        or not isinstance(value.get("jobs"), list)
        or not isinstance(value.get("omitted"), dict)
        or not isinstance(value.get("coverage"), dict)
    ):
        raise RuntimeError("agentctl job snapshot did not print a bounded job document")
    if len(value["jobs"]) > limit or any(
        not isinstance(job, dict) for job in value["jobs"]
    ):
        raise RuntimeError("agentctl job snapshot has invalid job rows")
    return value


def collect_agent_gateway(limit: int = 20) -> dict[str, Any]:
    """Read the owner projection."""
    bounded_limit = max(1, min(limit, 100))
    try:
        snapshot = _snapshot(bounded_limit)
    except RuntimeError as error:
        return {
            "schema": "sinnix-observe-agentctl-v2",
            "available": False,
            "groups": {},
            "jobs": [],
            "omitted": {"total": 0, "active": 0, "terminal": 0},
            "coverage": {},
            "error": str(error),
        }
    return {
        "schema": "sinnix-observe-agentctl-v2",
        "available": True,
        "groups": snapshot["groups"],
        "jobs": snapshot["jobs"],
        "omitted": snapshot["omitted"],
        "coverage": snapshot["coverage"],
        "error": None,
    }
