"""Host pressure and a job's memory, as `agentctl job wait` reports them.

A waiting caller sees whether the host is why a job is slow: memory and I/O
pressure stall averages from PSI, and the job unit's current memory. Every
reading is best effort; an unavailable one is reported as such.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping

from .run import _systemctl, unit_for, unit_pool

# Names another PSI directory, for tests.
DIRECTORY_VARIABLE = "AGENTCTL_PSI_DIR"
RESOURCES = ("memory", "io")


def _directory() -> Path:
    return Path(os.environ.get(DIRECTORY_VARIABLE) or "/proc/pressure")


def host_pressure() -> dict[str, dict[str, float]]:
    """avg10 of `some` and `full` stall for each resource that could be read."""
    readings: dict[str, dict[str, float]] = {}
    for resource in RESOURCES:
        try:
            text = (_directory() / resource).read_text()
        except OSError:
            continue
        values = {}
        for line in text.splitlines():
            kind, _, fields = line.partition(" ")
            for field in fields.split():
                name, _, value = field.partition("=")
                if name == "avg10":
                    try:
                        values[kind] = float(value)
                    except ValueError:
                        pass
        if values:
            readings[resource] = values
    return readings


def job_unit(view: Mapping[str, Any]) -> str | None:
    pool = unit_pool(view.get("group"))
    path = view.get("input_path")
    return unit_for(path, pool) if pool and isinstance(path, str) else None


def unit_memory(unit: str) -> int | None:
    shown = _systemctl("show", "--value", "-p", "MemoryCurrent", unit)
    value = (shown or "").strip()
    return int(value) if value.isdecimal() else None


def interval_line(view: Mapping[str, Any]) -> str:
    readings = host_pressure()
    parts = [
        f"{resource} some {readings[resource].get('some', 0.0):.1f}% "
        f"full {readings[resource].get('full', 0.0):.1f}%"
        if resource in readings
        else f"{resource} unavailable"
        for resource in RESOURCES
    ]
    unit = job_unit(view) if view.get("phase") == "running" else None
    memory = unit_memory(unit) if unit else None
    job = (
        f"job memory {memory // 2**20} MiB"
        if memory is not None
        else "job memory unavailable"
    )
    return f"waiting: pressure {', '.join(parts)}; {job}"


def peak_line(view: Mapping[str, Any]) -> str | None:
    peak = (view.get("outcome") or {}).get("memory_peak_mib")
    return f"job peak memory {peak} MiB" if isinstance(peak, int) else None
