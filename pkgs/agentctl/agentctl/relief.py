"""One pressure decision per interval. F9 stops one disposable group."""

import json
import os
import sys
import time
from pathlib import Path

from . import terminal_pressure as terminal

MIB = 1 << 20
SEVERE = 30  # host full memory PSI, both avg10 and the latest interval
REASSESS = 10
MIN_BUILD = terminal.LARGE // 8


def full(path: Path) -> tuple[float, int]:
    """Full stalls as the kernel's ten-second average and cumulative µs."""
    for line in path.read_text().splitlines():
        if line.startswith("full "):
            fields = dict(item.split("=") for item in line.split()[1:])
            return float(fields["avg10"]), int(fields["total"])
    raise ValueError(f"no full pressure in {path}")


def pool_path(agent: Path, pool: str) -> Path:
    # systemd encodes parents in the unit name, e.g. shell-quick is
    # under agent-ctl-shell.slice.
    name = "agent-ctl"
    path = agent / f"{name}.slice"
    for part in pool.split("-"):
        name += "-" + part
        path /= f"{name}.slice"
    return path


def candidates(agent: Path, pools: frozenset[str]):
    # Only immediate units, never an intermediate slice which might also
    # contain a non-disposable pool. The kernel handles nested processes.
    for parent in [agent / "agent-tool.slice", *(pool_path(agent, p) for p in pools)]:
        try:
            for child in parent.iterdir():
                if child.suffix in {".service", ".scope"}:
                    yield child
        except FileNotFoundError:
            continue
    yield agent / "sccache.service"


def sample_build(path: Path) -> terminal.Sample:
    # Shared memory is already in file. Count it once, excluding ordinary cache.
    stats = dict(
        line.split() for line in (path / "memory.stat").read_text().splitlines()
    )
    try:
        swapped = int((path / "memory.swap.current").read_text())
    except (OSError, ValueError):
        swapped = 0
    return terminal.Sample(
        int(stats["anon"]) + int(stats["shmem"]) + swapped,
        int(stats.get("pgmajfault", 0)),
        swapped,
        int(stats.get("workingset_refault_anon", 0)),
    )


def builds(agent: Path, pools: frozenset[str]):
    for path in candidates(agent, pools):
        try:
            identity = path.stat().st_ino
            if "populated 1" not in (path / "cgroup.events").read_text():
                continue
            if (
                path.name == "sccache.service"
                and len((path / "cgroup.procs").read_text().split()) <= 1
            ):
                continue
            yield (path, identity), sample_build(path)
        except (OSError, KeyError, ValueError):
            continue  # transient units can disappear mid-sample


def stop(group, size, reason):
    path, inode = group
    try:
        # Open the kill file first. A replacement unit cannot inherit this fd.
        with (path / "cgroup.kill").open("w") as kill:
            if path.stat().st_ino != inode or sample_build(path).size < MIN_BUILD:
                return False
            kill.write("1")
    except (OSError, ValueError, KeyError) as error:
        print(f"{reason} could not stop {path.name}: {error}", flush=True)
        return False
    # Keep stop_evidence's exact-unit journal contract without logging argv.
    print(f"{reason}\n  stopped {path.name} {size // MIB} MiB", flush=True)
    return True


def manual(user, pools):
    # No escalation or kill-all. A fresh key press makes a fresh selection.
    current = {g: s.size for g, s in builds(user / "agent.slice", pools)}
    group = max(current, key=current.get, default=None)
    if group is None or current[group] < MIN_BUILD:
        print("No large disposable work")
        return True
    return stop(group, current[group], "manual")


def choose(current, old, dt):
    best = None
    rank = (False, 0, 0)
    for job, sample in current.items():
        prior = old.get(job)
        interactive = isinstance(job, terminal.Job)
        if (
            sample.size < (terminal.LARGE if interactive else MIN_BUILD)
            or prior is None
        ):
            continue
        growth = (sample.size - prior.size) / dt
        faults = (sample.faults - prior.faults) / dt
        # A build under severe pressure can make only a few MiB/s of
        # progress. Do not require runaway terminal speed from disposable work.
        growing = growth >= (terminal.GROWTH if interactive else MIB)
        # A job can churn through its swapped heap without growing any
        # more. File reads alone also cause major faults. Require evidence
        # of anonymous refaults in this same scope over the same interval.
        if not growing and (
            sample.swapped < terminal.SWAPPED
            or faults < terminal.FAULTS
            or (sample.refaults - prior.refaults) / dt < terminal.FAULTS
        ):
            continue
        score = (growing, growth if growing else faults, sample.size)
        if score > rank:
            rank = score
            best = job, sample, growth, faults
    return best


class Pressure:
    def __init__(self):
        self.previous = None
        self.next_action = 0.0

    def tick(self, user, pools, now, memory):
        avg, total = memory
        if avg < 10:
            self.previous = None
            return
        current = dict(terminal.samples(user))
        current.update(builds(user / "agent.slice", pools))
        previous = self.previous
        self.previous = now, total, current
        if not previous or now < self.next_action or avg < SEVERE:
            return
        then, before, old = previous
        dt = now - then
        if not 0 < dt <= 5 or total - before < SEVERE * dt * 10_000:
            return

        victim = choose(current, old, dt)
        if not victim:
            return
        group, sample, growth, faults = victim
        if isinstance(group, terminal.Job):
            terminal.terminate(victim, memory)
        else:
            stop(
                group,
                sample.size,
                f"pressure memory={avg} growth={growth / MIB:.1f}MiB/s major_faults={faults:.1f}/s",
            )
        self.next_action = now + REASSESS


def watch(user, pools):
    pressure = Pressure()
    while True:
        time.sleep(1)
        pressure.tick(
            user, pools, time.monotonic(), full(Path("/proc/pressure/memory"))
        )


def main():
    from .config import DEFAULT_CONFIG_PATH, _pools

    if sys.argv[1:] not in ([], ["--watch"]):
        sys.exit("usage: nuke-builds [--watch]")
    uid = os.getuid()
    user = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service")
    _, _, pools = _pools(json.loads(DEFAULT_CONFIG_PATH.read_text())["pools"])
    if sys.argv[1:]:
        watch(user, pools)
    return 0 if manual(user, pools) else 1
