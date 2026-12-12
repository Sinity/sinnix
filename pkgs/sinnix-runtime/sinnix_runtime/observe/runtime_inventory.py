"""Runtime inventory views the observe collectors join against."""

from __future__ import annotations

from typing import Any

from .. import inventory


def load_inventory() -> dict[str, Any]:
    """The inventory, or an explicit unavailable row a report can carry."""
    value, reason = inventory.load()
    if value is None:
        return {"available": False, "reason": reason}
    return value


def surfaces() -> dict[str, dict[str, Any]]:
    raw = load_inventory().get("units", {})
    return (
        {str(name): value for name, value in raw.items() if isinstance(value, dict)}
        if isinstance(raw, dict)
        else {}
    )


def monitored_mount_paths() -> list[str]:
    """Configured storage entrances, without guessed workstation paths."""
    rows = load_inventory().get("mounts", [])
    if not isinstance(rows, list):
        return []
    paths = [row.get("path") for row in rows if isinstance(row, dict)]
    return list(
        dict.fromkeys(
            path for path in paths if isinstance(path, str) and path.startswith("/")
        )
    )


def polylogue_archive() -> dict[str, Any]:
    value = load_inventory().get("polylogue", {})
    return value if isinstance(value, dict) else {}


def managed_units(manager: str) -> list[str]:
    rows: list[str] = []
    for surface in surfaces().values():
        if surface.get("manager", "system") != manager:
            continue
        # Neither is a unit you can restart: a slice is a cgroup container,
        # and a scope names transient children by prefix.
        if surface.get("kind", "service") in {"slice", "scope"}:
            continue
        unit = surface.get("unit")
        if unit:
            rows.append(str(unit))
    return rows


def observed_slices() -> list[tuple[str, str]]:
    inventory = load_inventory()
    slices = inventory.get("slices", {})
    rows: list[tuple[str, str]] = []
    for manager in ("user", "system"):
        manager_slices = slices.get(manager, {}) if isinstance(slices, dict) else {}
        if not isinstance(manager_slices, dict):
            continue
        for name in manager_slices:
            rows.append((manager, f"{name}.slice"))
    return rows
