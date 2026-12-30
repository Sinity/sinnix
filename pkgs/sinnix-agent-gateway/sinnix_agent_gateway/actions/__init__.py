"""Every typed gateway action, validated once at import."""

from __future__ import annotations

from ..action import Action, validate_actions
from . import (
    agents,
    artifacts,
    audit,
    beads,
    browser,
    cloud,
    desktop,
    files,
    gateway,
    jobs,
    machine,
    mcp_tools,
    processes,
    products,
    projects,
    terminals,
    waits,
)

REVISION = "v3-typed-actions"

ALL_ACTIONS: tuple[Action, ...] = validate_actions(
    (
        *gateway.ACTIONS,
        *agents.ACTIONS,
        *cloud.ACTIONS,
        *files.ACTIONS,
        *projects.ACTIONS,
        *beads.ACTIONS,
        *jobs.ACTIONS,
        *waits.ACTIONS,
        *desktop.ACTIONS,
        *terminals.ACTIONS,
        *browser.ACTIONS,
        *machine.ACTIONS,
        *processes.ACTIONS,
        *mcp_tools.ACTIONS,
        *artifacts.ACTIONS,
        *products.ACTIONS,
        *audit.ACTIONS,
    ),
)

BY_NAME: dict[str, Action] = {action.name: action for action in ALL_ACTIONS}
