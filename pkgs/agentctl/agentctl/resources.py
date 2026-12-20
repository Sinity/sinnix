"""Admission and progress use measured command time, never queue age."""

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

from . import exclusion, retention


@dataclass(frozen=True)
class History:
    peaks: tuple[int, ...] = ()
    durations: tuple[float, ...] = ()
    timeout_seconds: float = 0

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


def histories(config, project, operations, *, exclude=None):
    """Read the spool backwards once per selection, verifying immutable receipts."""
    samples = {name: ([], []) for name in operations}
    timeouts = {}
    wanted = set(samples)
    archive = None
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
                        or event.get("outcome") not in {"success", "timeout"}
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
                    elapsed = None
                    try:
                        data = path.read_bytes()
                    except FileNotFoundError:
                        # Retention moved the record into the compact history.
                        if archive is None:
                            archive = retention.archived_outcomes(config, project)
                        data, elapsed = archive[(job, int(event["attempt"]))]
                    if hashlib.sha256(data).hexdigest() != ref["sha256"]:
                        continue
                    record = json.loads(data)
                    if record["outcome"] != event["outcome"]:
                        continue
                    seconds = record.get("duration_seconds")
                    if record["outcome"] == "timeout":
                        # Newest first. Only measured command time since the
                        # last success can raise the next invocation's deadline.
                        if (
                            not samples[operation][0]
                            and seconds
                            and seconds > 0
                            and math.isfinite(seconds)
                        ):
                            timeouts[operation] = max(
                                timeouts.get(operation, 0), seconds
                            )
                        continue
                    if seconds is None and elapsed is not None:
                        seconds = elapsed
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
    return {
        key: History(tuple(p), tuple(d), timeouts.get(key, 0))
        for key, (p, d) in samples.items()
    }


def budget(policy):
    physical = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**20
    available = math.floor(physical * (1 - policy["reserve"])) - policy["protected_mib"]
    if available <= 0:
        raise ValueError("no memory left after protection and reserve")
    return available


# What a command without a measured success reserves unless its caller
# declares less. Its unit bound stays the whole budget, so the first run
# records its real peak instead of being killed while finding it.
FIRST_RUN_MIB = 2048
# A waiting reservation this old has its demand held as room: later arrivals
# are admitted only where they cannot delay it (EASY backfilling), so light
# work flows past a heavy one without starving it.
AGING_SECONDS = 300
# Memory "some" stall (avg10, percent) at which nothing new is admitted
# beside already reserved work; pressure relief acts on harder stalls.
STALL_PERCENT = 10.0


@dataclass(frozen=True)
class Bounds:
    budget: int
    expected: int
    maximum: int
    deadline: int
    reason: str
    samples: int = 0

    def properties(self, retry=False, constraints=()):
        maximum = self.maximum * (2 if retry else 1)
        from .launch_input import _memory_limit_bytes

        limits = {
            "MemoryHigh": min(maximum, self.budget),
            "MemoryMax": maximum,
            # An unmeasured command may use the budget in RAM, not in swap.
            "MemorySwapMax": min(self.budget, max(0, maximum - self.expected))
            if self.samples
            else 0,
        }
        properties = {name: f"{amount}M" for name, amount in limits.items()}
        for setting in constraints:
            name, _, size = setting.partition("=")
            if (
                name in limits
                and size != "infinity"
                and _memory_limit_bytes(size) <= _memory_limit_bytes(properties[name])
            ):
                properties[name] = size
        if _memory_limit_bytes(properties["MemoryHigh"]) > _memory_limit_bytes(
            properties["MemoryMax"]
        ):
            properties["MemoryHigh"] = properties["MemoryMax"]
        return tuple(f"{name}={size}" for name, size in properties.items())


def declared_mib(constraints):
    """The smallest finite MemoryHigh/MemoryMax a caller declared, in MiB."""
    from .launch_input import _memory_limit_bytes

    sizes = [
        _memory_limit_bytes(size)
        for name, _, size in (c.partition("=") for c in constraints)
        if name in {"MemoryHigh", "MemoryMax"} and size != "infinity"
    ]
    return max(1, math.ceil(min(sizes) / 2**20)) if sizes else 0


def derive(policy, history, *, requested=0, declared=0):
    available = budget(policy)
    factor = policy["headroom"]
    if not history.peaks:
        expected = min(available, declared or FIRST_RUN_MIB)
        return Bounds(
            available,
            expected,
            available,
            requested,
            f"first run reserves {expected} MiB "
            + ("as declared" if declared else "by default")
            + f", bound {available} MiB budget, "
            + (f"caller deadline {requested}s" if requested else "no deadline"),
        )
    expected = min(available, math.ceil(statistics.median(history.peaks)))
    largest = max(history.peaks)
    longest = max(history.durations)
    maximum = math.ceil(largest * factor)
    deadline = math.ceil(max(longest, history.timeout_seconds) * factor)
    if requested:
        deadline = min(deadline, requested)
    return Bounds(
        available,
        expected,
        maximum,
        deadline,
        f"expects {expected} MiB of {available} MiB, bound {maximum} MiB, "
        f"deadline {deadline}s ({factor}× maxima {largest} MiB, {longest:.2f}s "
        f"over {len(history.peaks)} successes)"
        + (
            f", timed out after {history.timeout_seconds:.2f}s since last success"
            if history.timeout_seconds > longest
            else ""
        )
        + (f", caller deadline {requested}s" if requested else ""),
        len(history.peaks),
    )


def estimator(config, project, operation, *, requested=0, declared=0):
    """Current bounds, re-read only when a new outcome reached the spool."""
    seen = [None, None]

    def estimate():
        try:
            stat = config.event_spool.stat()
            key = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            key = None
        if seen[1] is None or key != seen[0]:
            history = histories(config, project, [operation])[operation]
            seen[:] = [key, derive(
                config.resource_policy, history, requested=requested, declared=declared
            )]
        return seen[1]

    return estimate


@dataclass(frozen=True)
class Host:
    available_mib: int  # MemAvailable
    stalled: float  # memory "some" avg10, percent
    jobs_mib: int  # current memory of the reserving job slices
    margin_mib: int  # physical memory kept free
    exclusive_mib: int = 0  # memory of running exclusive measurements


def _cgroup_mib(slices):
    used = 0
    for path in slices:
        try:
            used += int(Path(path, "memory.current").read_text()) // 2**20
        except (OSError, ValueError):
            continue
    return used


def host_state(policy, slices=(), exclusive=()):
    """Actual capacity, or None when the kernel's view cannot be read."""
    from .pressure import host_pressure

    try:
        meminfo = Path("/proc/meminfo").read_text()
        available = next(
            int(line.split()[1]) // 1024
            for line in meminfo.splitlines()
            if line.startswith("MemAvailable:")
        )
    except (OSError, StopIteration, ValueError, IndexError):
        return None
    used = _cgroup_mib(slices)
    physical = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**20
    stalled = host_pressure().get("memory", {}).get("some", 0.0)
    return Host(
        available,
        stalled,
        used,
        math.floor(physical * policy["reserve"]),
        _cgroup_mib(exclusive),
    )


def job_slices(config, role=exclusion.YIELDS):
    """Cgroups of the pools that meet a measurement in ``role``: those that
    reserve memory at admission, or the exclusive measurements."""
    uid = os.getuid()
    root = Path(
        f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service"
        "/agent.slice/agent-ctl.slice"
    )
    return tuple(
        root / f"agent-ctl-{pool}.slice"
        for pool in config.pools
        if config.pool_measurement.get(pool, exclusion.YIELDS) == role
    )


def fits(demand, reserved, bounds, host, *, held=0):
    """Admit while the host can hold this demand and every admitted job's
    remaining growth to its reservation; with no reading, keep to the budget.

    ``held`` is an aged waiter's demand. Then the arrival is admitted only if
    the waiter still fits beside it once running exclusive measurements end,
    so backfilling never delays it. Without one, a demand alone on the host
    is always admitted, so none starves.
    """
    if not reserved and not held:
        return True
    if host is None:
        return reserved + demand + held <= bounds.budget
    growth = max(0, reserved - host.jobs_mib)
    room = host.available_mib - host.margin_mib - growth
    return (
        host.stalled < STALL_PERCENT
        and demand <= room
        and demand + held <= room + host.exclusive_mib
    )


def _live(root, prefix):
    """Contents of live tickets; a ticket whose holder exited is removed."""
    found = []
    for path in root.glob(prefix + "*"):
        try:
            with path.open() as handle:
                if exclusion._try(handle.fileno(), fcntl.LOCK_EX):
                    path.unlink(missing_ok=True)
                else:
                    found.append((path, handle.read().split()))
        except (FileNotFoundError, ValueError):
            continue
    return found


@contextmanager
def _ticket(root, prefix, text):
    # Publish under the scanned prefix only once locked and written, so no
    # scan can mistake a ticket being created for one whose holder exited.
    with tempfile.NamedTemporaryFile(
        dir=root, prefix=".new-", mode="w", delete=False
    ) as slot:
        fcntl.flock(slot, fcntl.LOCK_EX)
        slot.write(text)
        slot.flush()
        path = root / (prefix + Path(slot.name).name.removeprefix(".new-"))
        os.rename(slot.name, path)
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)


@contextmanager
def reserve(estimate, *, cancelled, announce, host=lambda: None):
    """Reserve memory for one command until the wrapper exits.

    Yields the bounds admitted with, True when nothing is reserved, or False
    when cancelled. The estimate is re-read on every attempt, so history
    gained while waiting counts. Kernel locks release tickets on any exit.
    """
    if estimate is None:
        yield True
        return
    root = exclusion.lock_directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    arrival = time.time()
    announced = None
    with (
        (root / "admission.lock").open("a") as gate,
        _ticket(root, "waiting-", f"{arrival} 0") as waiting,
    ):
        while True:
            bounds = estimate()
            demand = bounds.expected
            # Publish the current demand for later arrivals to leave room for.
            waiting.write_text(f"{arrival} {demand}")
            # The gate covers only this decision, never a wait.
            fcntl.flock(gate, fcntl.LOCK_EX)
            reserved = sum(int(f[0]) for _, f in _live(root, "reservation-") if f)
            now = time.time()
            # The oldest waiter past the aging limit, if older than this one.
            aged = min(
                (
                    (float(f[0]), int(f[1]))
                    for path, f in _live(root, "waiting-")
                    if len(f) == 2
                    and path != waiting
                    and float(f[0]) < arrival
                    and now - float(f[0]) >= AGING_SECONDS
                ),
                default=None,
            )
            held = aged[1] if aged else 0
            state = host()
            if fits(demand, reserved, bounds, state, held=held):
                break
            fcntl.flock(gate, fcntl.LOCK_UN)
            if cancelled():
                yield False
                return
            reason = f"{reserved} MiB reserved" + (
                f", {state.available_mib} MiB available, "
                f"memory stall {state.stalled:.1f}%"
                if state
                else f" of {bounds.budget} MiB"
            )
            if held:
                reason += f", {held} MiB held for an older waiting job"
            if announced != (demand, held):
                announce(f"waiting for {demand} MiB: {reason}\n")
                announced = (demand, held)
            time.sleep(exclusion.POLL_SECONDS)
        with _ticket(root, "reservation-", str(demand)):
            fcntl.flock(gate, fcntl.LOCK_UN)
            waiting.unlink(missing_ok=True)
            yield bounds


def hit_bound(properties, bounds):
    # A host OOM or external pressure kill below the unit limit is not a
    # reason to increase it. Allow one page of kernel accounting granularity.
    peak = properties.get("MemoryPeak", "")
    return (
        peak.isdecimal()
        and int(peak) + os.sysconf("SC_PAGE_SIZE") >= bounds.maximum * 2**20
    )
