"""Every typed gateway action, validated once at import."""

from __future__ import annotations

from ..action import Action, validate_actions
from . import (
    activity,
    agents,
    artifacts,
    audit,
    beads,
    browser,
    cloud,
    contexts,
    desktop,
    files,
    gateway,
    jobs,
    machine,
    mcp_tools,
    organization,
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
        *organization.ACTIONS,
        *projects.ACTIONS,
        *beads.ACTIONS,
        *jobs.ACTIONS,
        *waits.ACTIONS,
        *contexts.ACTIONS,
        *desktop.ACTIONS,
        *terminals.ACTIONS,
        *browser.ACTIONS,
        *machine.ACTIONS,
        *processes.ACTIONS,
        *mcp_tools.ACTIONS,
        *artifacts.ACTIONS,
        *activity.ACTIONS,
        *products.ACTIONS,
        *audit.ACTIONS,
    ),
)

BY_NAME: dict[str, Action] = {action.name: action for action in ALL_ACTIONS}
