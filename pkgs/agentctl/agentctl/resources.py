"""Admission and progress use the same successful attempts, never queue age."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import statistics
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import exclusion


@dataclass(frozen=True)
class History:
    peaks: tuple[int, ...] = ()
    durations: tuple[float, ...] = ()

    def comparison(self, seconds, peak):
        def compare(value, samples, unit):
            if value is None:
                return "unknown"
            text = f"{value:g}{unit}"
            if samples:
                usual = statistics.median(samples)
                text += f" ({value / usual:.1f}× median {usual:g}{unit})"
            else:
                text += " (no history)"
            return text

        return f"runtime {compare(seconds, self.durations, 's')}, peak {compare(peak, self.peaks, ' MiB')}"


def successes(config, project, operations, *, exclude=None):
    """Read the spool backwards once per selection, verifying immutable receipts."""
    samples = {name: ([], []) for name in operations}
    wanted = set(operations)
    needle = b'"project":' + json.dumps(project).encode()
    try:
        stream = config.event_spool.open("rb")
    except OSError:
        return {key: History() for key in samples}
    with stream:
        position = stream.seek(0, os.SEEK_END)
        carry = b""
        while position and wanted:
            size = min(position, 2**20)
            position -= size
            stream.seek(position)
            lines = (stream.read(size) + carry).split(b"\n")
            carry = lines.pop(0) if position else b""
            for raw in reversed(lines):
                if needle not in raw and b'"project": ' not in raw:
                    continue
                try:
                    event = json.loads(raw)
                    operation = event["operation"]
                    if (
                        operation not in wanted
                        or event["project"] != project
                        or event.get("outcome") != "success"
                    ):
                        continue
                    job = event["job_id"]
                    if job == exclude:
                        continue
                    ref = event["outcome_ref"]
                    path = Path(ref["path"])
                    if (
                        Path(job).name != job
                        or path
                        != config.jobs_dir
                        / f"{job}.attempts"
                        / str(int(event["attempt"]))
                        / "output.outcome"
                    ):
                        continue
                    data = path.read_bytes()
                    if hashlib.sha256(data).hexdigest() != ref["sha256"]:
                        continue
                    record = json.loads(data)
                    if record["outcome"] != "success":
                        continue
                    seconds = record.get("duration_seconds")
                    if seconds is None:
                        started = json.loads(
                            path.with_name("attempt.json").read_bytes()
                        )["started_at"]
                        seconds = (
                            path.stat().st_mtime
                            - datetime.fromisoformat(started).timestamp()
                        )
                    peak = record["memory_peak_mib"]
                    if peak < 0 or seconds <= 0 or not math.isfinite(seconds):
                        continue
                    peaks, durations = samples[operation]
                    peaks.append(max(1, peak))
                    durations.append(seconds)
                    if len(peaks) == 200:
                        wanted.remove(operation)
                except (OSError, ValueError, KeyError, TypeError, OverflowError):
                    continue
    return {key: History(tuple(p), tuple(d)) for key, (p, d) in samples.items()}


def budget(policy):
    physical = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**20
    available = math.floor(physical * (1 - policy["reserve"])) - policy["protected_mib"]
    if available <= 0:
        raise ValueError("no memory left after protection and reserve")
    return available


@dataclass(frozen=True)
class Bounds:
    budget: int
    expected: int
    maximum: int
    deadline: int
    reason: str

    def properties(self, retry=False, constraints=()):
        maximum = self.maximum * (2 if retry else 1)
        from .launch_input import _memory_limit_bytes

        limits = {
            "MemoryHigh": min(maximum, self.budget),
            "MemoryMax": maximum,
            "MemorySwapMax": min(self.budget, max(0, maximum - self.expected)),
        }
        properties = {name: f"{amount}M" for name, amount in limits.items()}
        for setting in constraints:
            name, _, size = setting.partition("=")
            if (
                name in limits
                and size != "infinity"
                and _memory_limit_bytes(size) < limits[name] * 2**20
            ):
                properties[name] = size
        return tuple(f"{name}={size}" for name, size in properties.items())


def derive(policy, history, *, cold=False):
    available = budget(policy)
    factor = policy["headroom"]
    if cold or not history.peaks:
        reason = "cold Nix shell" if cold else "first run"
        return Bounds(
            available,
            available,
            available,
            0,
            f"{reason} alone, budget {available} MiB, no deadline",
        )
    expected = min(available, math.ceil(statistics.median(history.peaks)))
    largest = max(history.peaks)
    longest = max(history.durations)
    maximum = math.ceil(largest * factor)
    deadline = math.ceil(longest * factor)
    return Bounds(
        available,
        expected,
        maximum,
        deadline,
        f"expects {expected} MiB of {available} MiB, bound {maximum} MiB, "
        f"deadline {deadline}s ({factor}× maxima {largest} MiB, {longest:.2f}s "
        f"over {len(history.peaks)} successes)",
    )


@contextmanager
def reserve(bounds, *, cancelled, announce):
    """Serialize admission only. Each wrapper holds a kernel lock until exit."""
    if bounds is None:
        yield True
        return
    root = exclusion.lock_directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    demand = bounds.expected
    waiting = False
    with (root / "admission.lock").open("a") as gate:
        # Keep our place while admitted units drain. Otherwise a steady
        # stream of smaller jobs can starve the first cold realization.
        while not exclusion._try(gate.fileno(), fcntl.LOCK_EX):
            if cancelled():
                yield False
                return
            if not waiting:
                announce("waiting for memory admission\n")
                waiting = True
            time.sleep(exclusion.POLL_SECONDS)
        waiting = False
        while True:
            used = 0
            for path in root.glob("reservation-*"):
                try:
                    with path.open() as handle:
                        if exclusion._try(handle.fileno(), fcntl.LOCK_EX):
                            path.unlink(missing_ok=True)
                        else:
                            used += int(handle.read())
                except FileNotFoundError:
                    continue
            if used + demand <= bounds.budget:
                break
            if cancelled():
                yield False
                return
            if not waiting:
                announce(
                    f"waiting for {demand} MiB, {used} of {bounds.budget} MiB reserved\n"
                )
                waiting = True
            time.sleep(exclusion.POLL_SECONDS)
        with tempfile.NamedTemporaryFile(
            dir=root, prefix="reservation-", mode="w", delete=False
        ) as slot:
            fcntl.flock(slot, fcntl.LOCK_EX)
            slot.write(str(demand))
            slot.flush()
            fcntl.flock(gate, fcntl.LOCK_UN)
            try:
                yield True
            finally:
                Path(slot.name).unlink(missing_ok=True)


def hit_bound(properties, bounds):
    # A host OOM or external pressure kill below the unit limit is not a
    # reason to increase it. Allow one page of kernel accounting granularity.
    peak = properties.get("MemoryPeak", "")
    return (
        peak.isdecimal()
        and int(peak) + os.sysconf("SC_PAGE_SIZE") >= bounds.maximum * 2**20
    )
