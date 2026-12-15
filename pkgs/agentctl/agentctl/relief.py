"""Desktop pressure relief. The decision and the kill need no service IPC."""

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import exclusion
from .config import DEFAULT_CONFIG_PATH, _pools

MIB = 1 << 20
REASSESS = 10
COOLDOWN = 20


def full(path: Path) -> tuple[float, int]:
    """Full stalls as the kernel's ten-second average and cumulative µs."""
    for line in path.read_text().splitlines():
        if line.startswith("full "):
            fields = dict(item.split("=") for item in line.split()[1:])
            return float(fields["avg10"]), int(fields["total"])
    raise ValueError(f"no full pressure in {path}")


def distressed(memory: float, app_io: float, app_memory: float) -> bool:
    return memory >= 10 and (app_io >= 25 or app_memory >= 25)


class Pressure:
    def __init__(self):
        self.previous = None
        self.next_action = 0

    def due(self, now: float, memory, app_io, app_memory) -> bool:
        averages, totals = zip(memory, app_io, app_memory)
        previous = self.previous
        self.previous = now, totals
        if previous is None or now < self.next_action or not distressed(*averages):
            return False
        then, old = previous
        elapsed = now - then
        if not 0 < elapsed <= 5:
            return False
        # avg10 already smooths bursts. Require matching stalls in the
        # latest interval so a fading average cannot kill new work.
        recent = [(a - b) / (elapsed * 10_000) for a, b in zip(totals, old)]
        if not distressed(*recent):
            return False
        self.next_action = now + REASSESS
        return True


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


def footprint(path: Path) -> int:
    stats = dict(
        line.split() for line in (path / "memory.stat").read_text().splitlines()
    )
    return int(stats["anon"]) + int(stats["shmem"])


def nix_build(path: Path, proc: Path = Path("/proc")) -> bool:
    # A small Nix client can be keeping many builders alive. Inspect only
    # known disposable units, and never send signals to individual PIDs.
    try:
        pids = (path / "cgroup.procs").read_text().splitlines()
    except FileNotFoundError:
        return False
    for pid in pids:
        try:
            if (proc / pid / "comm").read_text().strip() != "nix":
                continue
            with (proc / pid / "cmdline").open("rb") as cmd:
                if cmd.read(512).split(b"\0", 2)[1:2] == [b"build"]:
                    return True
        except OSError:
            continue
    return False


def targets(
    agent: Path, pools: frozenset[str], manual: bool, *, daemon: Path | None = None
):
    active = []
    for path in candidates(agent, pools):
        try:
            if "populated 1" not in (path / "cgroup.events").read_text():
                continue
            size = footprint(path)
            # An idle cache server is no help. Misses fork compilers here.
            if path.name == "sccache.service" and size < 512 * MIB:
                if len((path / "cgroup.procs").read_text().splitlines()) <= 1:
                    continue
            active.append((size, path))
        except FileNotFoundError:
            continue
    active.sort(reverse=True)
    if manual or not active:
        return active
    # Nix charges its builders to the system daemon. Its total is a signal,
    # not attributable to any one client. Withdraw one disposable request
    # and reassess before doing anything else. Never target the daemon.
    if daemon is not None:
        try:
            builders = footprint(daemon)
        except OSError:
            builders = 0
        if builders >= 512 * MIB and builders > active[0][0]:
            for size, path in active:
                if path.name != "sccache.service" and nix_build(path):
                    print(
                        f"Nix daemon {builders // MIB} MiB, withdrawing {path.name}",
                        flush=True,
                    )
                    return [(size, path)]
    # Do not pick off small tools for unrelated desktop pressure.
    return active[:1] if active[0][0] >= 512 * MIB else []


def shed(victims, reason: str) -> bool:
    """Issue every kill before waiting. A new instance is not a survivor."""
    pending = {}
    errors = []
    for _size, path in victims:
        try:
            identity = path.stat().st_ino
            (path / "cgroup.kill").write_text("1")
            pending[path] = identity
        except FileNotFoundError:
            continue
        except OSError as error:
            errors.append(str(error))
    count = len(pending)
    deadline = time.monotonic() + 2
    while pending:
        for path, identity in list(pending.items()):
            try:
                if (
                    path.stat().st_ino == identity
                    and "populated 1" in (path / "cgroup.events").read_text()
                ):
                    continue
            except FileNotFoundError:
                pass
            except OSError as error:
                errors.append(str(error))
            del pending[path]
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    print(
        f"{reason} requested={count} remaining={[p.name for p in pending]} "
        f"errors={errors} targets={[(p.name, n // MIB) for n, p in victims]} MiB",
        flush=True,
    )
    return not (errors or pending)


def consume(request: Path) -> bool:
    try:
        request.unlink()
        return True
    except FileNotFoundError:
        return False


def notify(ok: bool, count: int):
    if not ok:
        message = "Some work could not be stopped. Check the sinnix-pressure journal."
    elif count:
        message = f"Stopped {count} work groups. New background jobs wait {COOLDOWN}s."
    else:
        message = "No active builds or tools found."
    # Never depend on the session bus in order to release memory.
    try:
        subprocess.run(
            ["notify-send", "Emergency recovery", message], timeout=2, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def run(
    user: Path,
    pools: frozenset[str],
    request: Path,
    mode: str,
    *,
    report=None,
    daemon: Path | None = None,
) -> int:
    agent = user / "agent.slice"
    app = user / "app.slice"
    watch = mode == "--watch"
    pressure = Pressure()
    if mode == "--pending":
        # Give the resident handler the first chance to take the request.
        time.sleep(1.5)
    release = 0
    with exclusion.recovery_gate() as gate:
        while True:
            now = time.monotonic()
            if release and now >= release:
                fcntl.flock(gate, fcntl.LOCK_UN)
                release = 0
            manual = mode == "manual" or consume(request)
            if manual:
                reason = "manual"
                pressure = Pressure()
            elif not watch:
                return 0
            else:
                time.sleep(1)
                try:
                    memory = full(Path("/proc/pressure/memory"))
                    app_io = full(app / "io.pressure")
                    app_memory = full(app / "memory.pressure")
                except FileNotFoundError:
                    pressure = Pressure()
                    continue
                if not pressure.due(time.monotonic(), memory, app_io, app_memory):
                    continue
                reason = f"pressure memory={memory[0]} app_io={app_io[0]} app_memory={app_memory[0]}"
            victims = targets(agent, pools, manual, daemon=daemon)
            if not victims and not manual:
                continue
            # New disposable jobs wait at admission. The lock is released
            # automatically on exit, including a failed or restarted handler.
            try:
                fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                release = time.monotonic() + COOLDOWN
            except BlockingIOError:
                # Another handler already holds the gate. F9 still works.
                pass
            ok = shed(victims, reason)
            if report and (manual or not ok):
                report(ok, len(victims))
            if not watch:
                if release:
                    time.sleep(max(0, release - time.monotonic()))
                return 0 if ok else 1


def main():
    if sys.argv[1:] not in ([], ["--watch"], ["--pending"]):
        sys.exit("usage: nuke-builds [--watch | --pending]")
    mode = sys.argv[1] if len(sys.argv) > 1 else "manual"
    uid = os.getuid()
    user = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service")
    request = Path(f"/run/user/{uid}/sinnix-shed")
    # Do not require the project catalog, Pueue, D-Bus or root to respond.
    _, _, pools = _pools(json.loads(DEFAULT_CONFIG_PATH.read_text())["pools"])
    return run(
        user,
        pools,
        request,
        mode,
        report=notify,
        daemon=Path("/sys/fs/cgroup/system.slice/nix-daemon.service"),
    )
