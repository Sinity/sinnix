"""Bounded observation of AgentCTL's current queue projection.

Pueue owns the queue. AgentCTL reduces its one full status read before this
observer sees it, so this source neither reads retired job records nor joins
current jobs to historical transcript search.
"""

from __future__ import annotations

import os
from typing import Any

from ...agent_jobs import AgentCtlClient


def _snapshot(limit: int) -> dict[str, Any]:
    # The shared client streams under the response bound, ends the whole
    # process group on timeout and validates the owner document.
    command = os.environ.get("AGENTCTL_EXECUTABLE", "agentctl")
    return AgentCtlClient(command).snapshot(limit)


def collect_agent_gateway(
    limit: int = 20, below: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Read the owner projection. `below` remains caller-compatible input."""
    _ = below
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
