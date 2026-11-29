"""Memory admission across pools: a job starts when the host has room for it.

Each pueue group admits its own jobs, so groups alone let several large builds
start together and overrun the memory the host has free, where the kernel or
systemd-oomd kills one of them. A job with a memory reservation is therefore
added to pueue stashed and released into its group only when

- its group is running and has a free slot, so a released job starts at once
  and never waits inside a slot it occupies, and
- the memory free at this moment covers the reservation.

A job reserves its operation's ``admission.memory_mib``, else its pool's
``memory_mib``; zero (agent pools) reserves nothing.

Free memory is the host's ``MemAvailable`` less ``MARGIN_MIB`` for the
desktop and the live services to grow into, less the growth still
expected from jobs already admitted: for a running job, its reservation less
what it holds now that reclaim cannot free; for a released job that has not
started, its whole reservation. When swap cannot take that growth without passing
systemd-oomd's ``SwapUsedLimit``, free memory must also stay above oomd's
memory line (the same fraction of ``MemTotal``), where it would start
killing jobs. When the job plane has a ``MemoryMax``, the plane's own room
under it (ceiling less current use less the same growth) bounds free memory
too. A held job larger than free memory starts anyway when waiting cannot
help: when what every running job holds (any pool, reserved or not, by its
unit's current memory), the growth still expected from admitted jobs and
what the Nix builders hold come to less than ``WAIT_HELPS_MIB``. Watcher jobs that hold a few MiB for days do
not keep it waiting; a running build does.

Held jobs are released in pueue's order (priority, then task id) across all
pools. A smaller job may pass one that does not fit, until that one has
waited ``HEAD_OF_LINE_SECONDS``; from then on nothing passes it.

There is no daemon. A pass runs, under one lock, when a job is added or
retried, when a job's wrapper finishes, when a job is cancelled, and from the
``agentctl-admit`` timer; every pass recomputes from pueue's state, the launch
inputs, ``/proc/meminfo`` and the plane's cgroup, so no pass depends on
another having run.
"""

from __future__ import annotations

import fcntl
import os
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping

from . import pueue
from .config import Config
from .launch_input import write_input
from .limits import SYSTEMCTL_TIMEOUT_SECONDS
from .pueue import PueueError, Status, Task
from .run import POOL_SLICE_PREFIX, append_event, systemd_environment

PLANE_SLICE = f"{POOL_SLICE_PREFIX}.slice"
CGROUP_ROOT = Path("/sys/fs/cgroup")
BUILDERS_CGROUP = CGROUP_ROOT / "nix.slice" / "nix-build.slice"
MEMINFO = Path("/proc/meminfo")
OOMD_CONFIG = Path("/etc/systemd/oomd.conf")
# systemd-oomd's own default for SwapUsedLimit.
DEFAULT_SWAP_USED_LIMIT = 0.9
# How long a held job that does not fit may be passed by smaller ones. Long
# enough that a type check slips in beside a running build, short enough that
# a full check is not starved by a stream of small jobs.
HEAD_OF_LINE_SECONDS = 600
MIB = 1024 * 1024
# Free memory left for the desktop and the live services to grow into while
# a newly started job climbs to its peak (95% of jobs reach 90% of their peak
# within 314 s). Measured with below on 27-29 November 2026, two days at one
# sample a second: over any five minutes, memory outside agent work rose by
# at most 3,559 MiB in 99% of windows (median 839, maximum 7,143).
MARGIN_MIB = 3584
# How long a running job is charged its unused reservation: the same five
# minutes. Of the 68 job units that ran longer (27-29 November), 59 grew by
# less than 1 GiB afterwards; no operation grew late in most of its runs.
GROWTH_SECONDS = 300
# Below this much memory held by every running job and the Nix builders
# together, waiting cannot free enough to matter, so a held job larger than
# free memory starts. Over 30 days of job records, watcher jobs (the landing
# queue, archive waits) peaked at 14 MiB and the landing queue holds 1 MiB
# now; the smallest real builds and tests peak at 280 MiB (polylogue:compile,
# 5th percentile) and 350 MiB (focused tests). Idle builders hold 50 MiB.
WAIT_HELPS_MIB = 256
_HOLDING_STATES = frozenset({"Running", "Paused"})


@dataclass(frozen=True)
class Plane:
    """The host's free memory and the job plane's ceiling and usage."""

    ceiling_mib: int | None
    used_mib: int
    # Non-reclaimable memory of each job unit in the plane, by unit name.
    units_mib: Mapping[str, int] = field(default_factory=dict)
    # The host's MemAvailable at the moment of the read.
    available_mib: int | None = None
    # MemTotal, SwapTotal and swap in use, for systemd-oomd's swap rule.
    total_mib: int = 0
    swap_total_mib: int = 0
    swap_used_mib: int = 0
    # What the Nix daemon's builders hold now: builders a job started run
    # outside its unit.
    builders_mib: int = 0
    # oomd's SwapUsedLimit as a fraction.
    swap_limit: float = DEFAULT_SWAP_USED_LIMIT


def _meminfo(meminfo: Path = MEMINFO) -> dict[str, int]:
    """``/proc/meminfo`` in MiB; empty when unreadable."""
    values: dict[str, int] = {}
    try:
        for line in meminfo.read_text().splitlines():
            name, _, rest = line.partition(":")
            fields = rest.split()
            if fields and fields[0].isdigit():
                values[name] = int(fields[0]) // 1024
    except OSError:
        return {}
    return values


def _available_mib(meminfo: Path = MEMINFO) -> int | None:
    """``MemAvailable``: free memory plus what reclaim can free without swap."""
    return _meminfo(meminfo).get("MemAvailable")


def _swap_used_limit(config: Path = OOMD_CONFIG) -> float:
    """systemd-oomd's ``SwapUsedLimit``: it kills agent work when both memory
    and swap are more than this fraction used."""
    try:
        for line in config.read_text().splitlines():
            name, _, value = line.strip().partition("=")
            if name.strip() == "SwapUsedLimit" and value.strip().endswith("%"):
                return float(value.strip()[:-1]) / 100
    except (OSError, ValueError):
        pass
    return DEFAULT_SWAP_USED_LIMIT


def _unreclaimable_mib(cgroup: Path) -> int | None:
    """``memory.current`` less clean page cache; tmpfs (shmem) stays counted."""
    try:
        current = int((cgroup / "memory.current").read_text())
        stat = {
            key: int(value)
            for key, _, value in (
                line.partition(" ")
                for line in (cgroup / "memory.stat").read_text().splitlines()
            )
            if value.strip().isdigit()
        }
    except (OSError, ValueError):
        return None
    reclaimable = stat.get("file", 0) - stat.get("shmem", 0)
    return max(0, current - max(0, reclaimable)) // MIB


def read_plane() -> Plane | None:
    """Free host memory and the plane's ``MemoryMax`` and usage, or None when
    neither the kernel nor systemd can say.

    A plane without a ceiling (``infinity``) is bounded by host memory alone.
    """
    memory = _meminfo()
    host = {
        "available_mib": memory.get("MemAvailable"),
        "total_mib": memory.get("MemTotal", 0),
        "swap_total_mib": memory.get("SwapTotal", 0),
        "swap_used_mib": memory.get("SwapTotal", 0) - memory.get("SwapFree", 0),
        "swap_limit": _swap_used_limit(),
        "builders_mib": _unreclaimable_mib(BUILDERS_CGROUP) or 0,
    }
    available = host["available_mib"]
    try:
        completed = subprocess.run(
            [
                "systemctl",
                "--user",
                "show",
                "-p",
                "ControlGroup,MemoryMax",
                PLANE_SLICE,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=SYSTEMCTL_TIMEOUT_SECONDS,
            env=systemd_environment(),
        )
    except (OSError, subprocess.SubprocessError):
        completed = None
    if completed is None or completed.returncode != 0:
        return Plane(None, 0, {}, **host) if available is not None else None
    properties = dict(
        line.partition("=")[::2]
        for line in completed.stdout.splitlines()
        if "=" in line
    )
    maximum = properties.get("MemoryMax", "")
    ceiling = int(maximum) // MIB if maximum.isdigit() else None
    group = properties.get("ControlGroup", "")
    if not group:
        return Plane(ceiling, 0, {}, **host)
    root = CGROUP_ROOT / group.lstrip("/")
    units: dict[str, int] = {}
    for directory, children, _ in os.walk(root):
        for child in children:
            if child.endswith(".service"):
                if (used := _unreclaimable_mib(Path(directory) / child)) is not None:
                    units[child] = used
        children[:] = [child for child in children if child.endswith(".slice")]
    return Plane(ceiling, _unreclaimable_mib(root) or 0, units, **host)


def reservation(document: Mapping[str, Any] | None) -> int:
    """The MiB a launch input reserves; zero for a job admitted by slots alone."""
    admission = (document or {}).get("admission")
    value = admission.get("memory_mib") if isinstance(admission, Mapping) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def is_held(document: Mapping[str, Any] | None) -> bool:
    """Whether agentctl, not an operator, stashed this job until it fits."""
    admission = (document or {}).get("admission")
    return isinstance(admission, Mapping) and admission.get("held") is True


def hold(document: Mapping[str, Any]) -> dict[str, Any]:
    """The launch input marked as waiting for admission from now."""
    admission = dict(document.get("admission") or {})
    admission["held"] = True
    admission["held_since"] = datetime.now(UTC).isoformat(timespec="seconds")
    return {**document, "admission": admission}


def _seconds_since(stamp: object, now: datetime) -> float:
    if not isinstance(stamp, str):
        return 0.0
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (now - moment).total_seconds())


def _deferred(document: Mapping[str, Any], now: datetime) -> bool:
    deferred = document.get("deferred")
    until = deferred.get("until") if isinstance(deferred, Mapping) else None
    if not isinstance(until, str):
        return False
    try:
        moment = datetime.fromisoformat(until)
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment > now


@dataclass
class Plan:
    """What one pass releases and why every other held job waits."""

    release: list[Task]
    waits: dict[int, dict[str, Any]]
    # Memory free after this pass's releases; None without any reading.
    free_mib: int | None
    documents: dict[int, dict[str, Any]]


def _free(
    plane: Plane | None, margin: int, growth: int, need: int = 0
) -> tuple[int | None, str]:
    """Free memory and which bound sets it: the host, the host near
    systemd-oomd's swap rule, or the plane's ceiling.

    oomd kills agent work once memory and swap are both more than
    ``swap_limit`` used. While swap can take the new growth without passing
    that line, the kernel can make room by swapping; once it cannot, the
    desktop's and services' growth (the margin) has to fit above oomd's
    memory line too.
    """
    bounds: list[tuple[int, str]] = []
    if plane is not None and plane.available_mib is not None:
        host = plane.available_mib - margin - growth
        swap_room = plane.swap_limit * plane.swap_total_mib - plane.swap_used_mib
        if plane.swap_total_mib and swap_room < growth + need:
            line = int((1 - plane.swap_limit) * plane.total_mib)
            bounds.append((host - line, "swap"))
        else:
            bounds.append((host, "host"))
    if plane is not None and plane.ceiling_mib is not None:
        bounds.append((plane.ceiling_mib - plane.used_mib - growth, "ceiling"))
    if not bounds:
        return None, "none"
    return min(bounds)


def plan(
    config: Config,
    live: Status,
    plane: Plane | None,
    *,
    exclude: int | None = None,
    now: datetime | None = None,
) -> Plan:
    """Decide which held jobs start now, from one queue snapshot and memory read.

    ``exclude`` is a task whose wrapper is finishing: its unit is gone, so it
    holds neither memory nor, a moment from now, its slot.
    """
    from .job_queries import job_id_of, read_launch_input, unit_of

    moment = now or datetime.now(UTC)
    tasks = {
        task_id: task for task_id, task in live.tasks.items() if task_id != exclude
    }
    documents = {
        task_id: document
        for task_id, task in tasks.items()
        if (document := read_launch_input(config, task)) is not None
    }
    units = plane.units_mib if plane is not None else {}
    margin = MARGIN_MIB
    # Growth still expected from admitted jobs. What they hold now is already
    # missing from MemAvailable and counted in the plane's usage.
    growth = 0
    # What running jobs hold now (every pool, reserved or not); with the
    # growth still expected from admitted jobs and what the builders hold,
    # it is what waiting could free.
    holding: list[dict[str, Any]] = []
    occupied: dict[str, int] = {}
    for task_id, task in tasks.items():
        reserved = reservation(documents.get(task_id))
        if task.status in _HOLDING_STATES:
            occupied[task.group] = occupied.get(task.group, 0) + 1
            holding.append(
                {
                    "task_id": task.task_id,
                    "label": task.label,
                    "holds_mib": units.get(unit_of(task) or "", 0),
                }
            )
            if reserved:
                # A job that has run GROWTH_SECONDS has shown what it uses:
                # what it holds is already missing from MemAvailable. Later
                # growth is met by the margin, swap and the OOM killer.
                if _seconds_since(task.started_at, moment) < GROWTH_SECONDS:
                    used = units.get(unit_of(task) or "", 0)
                    growth += max(0, reserved - used)
        elif task.status == "Queued" and not any(
            dependency in live.tasks for dependency in task.dependencies
        ):
            # About to start: it takes a slot and its whole reservation.
            occupied[task.group] = occupied.get(task.group, 0) + 1
            if reserved:
                growth += reserved
    builders = plane.builders_mib if plane is not None else 0
    holding.sort(key=lambda row: -row["holds_mib"])

    def held_now() -> int:
        return sum(row["holds_mib"] for row in holding) + builders + growth

    held = sorted(
        (
            task
            for task_id, task in tasks.items()
            if task.status == "Stashed" and is_held(documents.get(task_id))
        ),
        key=lambda task: (-task.priority, task.task_id),
    )
    release: list[Task] = []
    waits: dict[int, dict[str, Any]] = {}
    blocking: Task | None = None
    for task in held:
        document = documents[task.task_id]
        need = reservation(document)
        detail = live.groups.get(task.group) or {}
        width = int(detail.get("parallel_tasks") or 0)
        if str(detail.get("status") or "") == "Paused":
            waits[task.task_id] = {"reason": "group-paused"}
            continue
        if _deferred(document, moment):
            waits[task.task_id] = {"reason": "deferred"}
            continue
        if width and occupied.get(task.group, 0) >= width:
            waits[task.task_id] = {"reason": "pool-full"}
            continue
        free, bound = _free(plane, margin, growth, need)
        memory = {
            "reason": "memory",
            "memory_mib": need,
            "free_mib": max(0, free) if free is not None else None,
            "bound": bound,
            # What waiting is for: the running jobs and builders that may
            # give memory back.
            "running": [row for row in holding if row["holds_mib"]],
            "builders_mib": builders,
        }
        if blocking is not None:
            waits[task.task_id] = {
                **memory,
                "behind": {
                    "task_id": blocking.task_id,
                    "label": blocking.label,
                    "job_id": job_id_of(blocking),
                },
            }
            continue
        if free is None or need <= free or held_now() < WAIT_HELPS_MIB:
            release.append(task)
            growth += need
            occupied[task.group] = occupied.get(task.group, 0) + 1
            continue
        waits[task.task_id] = memory
        admission = document.get("admission") or {}
        waited = _seconds_since(
            admission.get("held_since") or document.get("enqueued_at"), moment
        )
        if waited >= HEAD_OF_LINE_SECONDS:
            blocking = task
    free, _ = _free(plane, margin, growth)
    return Plan(release, waits, free, documents)


def _lock_path(config: Config) -> Path:
    return config.state_dir / "admission.lock"


def admit(config: Config, *, exclude: int | None = None) -> dict[str, Any]:
    """Release every held job that fits now; return what was released and why
    the rest wait. Concurrent passes take turns on one lock."""
    from .job_queries import launch_input_path

    config.state_dir.mkdir(parents=True, exist_ok=True)
    with _lock_path(config).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        live = pueue.live()
        decided = plan(config, live, read_plane(), exclude=exclude)
        released: list[dict[str, Any]] = []
        for task in decided.release:
            try:
                pueue.enqueue(task.task_id)
            except PueueError:
                # Cancelled or removed since the snapshot; the next pass sees it.
                continue
            document = decided.documents[task.task_id]
            path = launch_input_path(task)
            admission = {
                key: value
                for key, value in (document.get("admission") or {}).items()
                if key not in {"held", "held_since"}
            }
            if path is not None:
                write_input(path, {**document, "admission": admission})
            row = {
                "task_id": task.task_id,
                "job_id": document.get("job_id"),
                "label": task.label,
                "group": task.group,
                "memory_mib": reservation(document),
            }
            released.append(row)
            append_event(
                config.event_spool,
                {
                    "kind": "admission",
                    "phase": "released",
                    **row,
                    "free_mib": decided.free_mib,
                },
            )
    return {
        "released": released,
        "waiting": [
            {"task_id": task_id, **wait}
            for task_id, wait in sorted(decided.waits.items())
        ],
        "free_mib": decided.free_mib,
    }


def held_waits(
    config: Config, live: Status, plane: Plane | None = None
) -> dict[int, dict[str, Any]]:
    """Why each held job waits, without releasing anything. Empty when no job
    is held, so readers read the plane only when there is a reason to give."""
    from .job_queries import read_launch_input

    if not any(
        task.status == "Stashed" and is_held(read_launch_input(config, task))
        for task in live.tasks.values()
    ):
        return {}
    return plan(config, live, plane if plane is not None else read_plane()).waits


def wait_line(wait: Mapping[str, Any]) -> str:
    """One line for a held job's reason, as `job start` and `job wait` print it."""
    if wait.get("reason") != "memory":
        return f"waiting: {wait.get('reason')}"
    line = f"waiting for memory: needs {wait.get('memory_mib')} MiB"
    if wait.get("free_mib") is not None:
        line += f", {wait['free_mib']} MiB free"
        if wait.get("bound") == "ceiling":
            line += " under the job plane's ceiling"
        elif wait.get("bound") == "swap":
            line += " above the out-of-memory line (swap nearly full)"
    running = [row for row in wait.get("running") or () if isinstance(row, Mapping)]
    if running or wait.get("builders_mib"):
        parts = [f"{row.get('label')} {row.get('holds_mib')} MiB" for row in running[:3]]
        if len(running) > 3:
            parts.append(f"{len(running) - 3} more")
        if wait.get("builders_mib"):
            parts.append(f"Nix builders {wait['builders_mib']} MiB")
        line += "; held by " + ", ".join(parts)
    if isinstance(behind := wait.get("behind"), Mapping):
        line += f", behind {behind.get('label')} (task {behind.get('task_id')})"
    return line
