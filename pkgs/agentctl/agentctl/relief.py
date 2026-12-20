"""Desktop pressure relief. The decision and the kill need no service IPC."""

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from sinnix_lib.secrets import mask_secret_values, secret_values

from . import exclusion
from .config import DEFAULT_CONFIG_PATH, _pools

MIB = 1 << 20
REASSESS = 10
COOLDOWN = 20
# A first F9 never stops a group this small: an agent's shell command, an
# idle tool. A second press within the window stops everything.
SMALL = 64 * MIB
SECOND_PRESS = 30
# Between escalation steps of a first press, how long the stalls are measured.
SETTLE = 3
# How long a signalled group may stay populated (pages in swap, a process in
# D state) before it is a candidate again.
DYING_GRACE = 120
COMMAND_LIMIT = 200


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
        averages, totals = zip(memory, app_io, app_memory, strict=False)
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
        recent = [
            (a - b) / (elapsed * 10_000) for a, b in zip(totals, old, strict=False)
        ]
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
    """Resident anonymous and shared memory plus what the group has in swap.

    A runaway that has already been pushed into swap is still the cause of
    the stalls: counting only resident pages would hide the group that is
    thrashing behind the ones that are not.
    """
    stats = dict(
        line.split() for line in (path / "memory.stat").read_text().splitlines()
    )
    try:
        swapped = int((path / "memory.swap.current").read_text())
    except (OSError, ValueError):
        swapped = 0
    return int(stats["anon"]) + int(stats["shmem"]) + swapped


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


def subtree_pids(path: Path) -> list[str]:
    pids = []
    for directory in [path, *(p for p in path.rglob("*") if p.is_dir())]:
        try:
            pids.extend((directory / "cgroup.procs").read_text().split())
        except OSError:
            continue
    return pids


def command(path: Path, proc: Path = Path("/proc")) -> str:
    """The command line of the group's largest process, with secrets masked.

    A unit name (run-p…-i….scope) says nothing about what was stopped. Values
    of the process's secret-named environment entries are masked, and the
    line is cut short.
    """
    best: tuple[int, str] | None = None
    for pid in subtree_pids(path):
        try:
            fields = dict(
                line.split(":", 1)
                for line in (proc / pid / "status").read_text().splitlines()
                if ":" in line
            )
            size = sum(
                int(fields.get(key, "0 kB").split()[0]) for key in ("VmRSS", "VmSwap")
            )
        except (OSError, ValueError):
            continue
        if best is None or size > best[0]:
            best = (size, pid)
    if best is None:
        return "?"
    pid = best[1]
    try:
        with (proc / pid / "cmdline").open("rb") as handle:
            raw = handle.read(4096)
    except OSError:
        return "?"
    try:
        with (proc / pid / "environ").open("rb") as handle:
            environ = dict(
                entry.decode(errors="replace").split("=", 1)
                for entry in handle.read(65536).split(b"\0")
                if b"=" in entry
            )
        raw = mask_secret_values(raw, secret_values(environ))
    except OSError:
        pass
    text = raw.rstrip(b"\0").replace(b"\0", b" ").decode(errors="replace")
    if len(text) > COMMAND_LIMIT:
        text = text[: COMMAND_LIMIT - 1] + "…"
    return text or "?"


class Dying:
    """Groups already signalled that have not emptied yet.

    cgroup.kill reaches every process at once, but one stuck in D state or
    faulting its pages back from swap can take tens of seconds to exit.
    Signalling it again achieves nothing and hides the next real target.
    """

    def __init__(self):
        self.groups: dict[Path, tuple[int, float]] = {}

    def add(self, path: Path, identity: int, now: float):
        self.groups[path] = (identity, now)

    def __contains__(self, path: Path) -> bool:
        entry = self.groups.get(path)
        if entry is None:
            return False
        identity, since = entry
        try:
            same = path.stat().st_ino == identity
            populated = "populated 1" in (path / "cgroup.events").read_text()
        except OSError:
            same = populated = False
        if same and populated and time.monotonic() - since < DYING_GRACE:
            return True
        del self.groups[path]
        return False


def targets(
    agent: Path,
    pools: frozenset[str],
    manual: bool,
    *,
    daemon: Path | None = None,
    dying: Dying | None = None,
):
    active = []
    for path in candidates(agent, pools):
        if dying is not None and path in dying:
            continue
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


def shed(victims, reason: str, dying: Dying | None = None) -> bool:
    """Issue every kill before waiting. A new instance is not a survivor.

    A group still populated after the wait was signalled and is dying; only
    a kill that could not be issued is a failure.
    """
    pending = {}
    errors = []
    described = []
    for size, path in victims:
        # Read before the kill: afterwards the processes are gone.
        described.append(f"{path.name} {size // MIB} MiB: {command(path)}")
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
    if dying is not None:
        now = time.monotonic()
        for path, identity in pending.items():
            dying.add(path, identity, now)
    print(
        f"{reason} requested={count} dying={[p.name for p in pending]} errors={errors}",
        flush=True,
    )
    for line in described:
        print(f"  stopped {line}", flush=True)
    return not errors


def press(marker: Path, now: float) -> bool:
    """Record a manual request; True when it follows another within the window."""
    try:
        previous = float(marker.read_text())
    except (OSError, ValueError):
        previous = None
    try:
        marker.write_text(repr(now))
    except OSError:
        pass
    return previous is not None and 0 <= now - previous <= SECOND_PRESS


def stall_sample(user: Path):
    """Cumulative full stalls (µs) for the machine's memory and the apps."""
    app = user / "app.slice"
    try:
        return time.monotonic(), (
            full(Path("/proc/pressure/memory"))[1],
            full(app / "io.pressure")[1],
            full(app / "memory.pressure")[1],
        )
    except (OSError, ValueError):
        return None


def still_stalled(before, after) -> bool:
    if before is None or after is None:
        return False
    elapsed = after[0] - before[0]
    if elapsed <= 0:
        return False
    recent = [
        (b - a) / (elapsed * 10_000) for a, b in zip(before[1], after[1], strict=False)
    ]
    return distressed(*recent)


def escalate(
    victims, reason: str, dying: Dying, sample, *, settle=None, sleep=None
) -> tuple[bool, int]:
    """A first F9: stop the largest group, then the next while stalls go on.

    Groups under SMALL are left alone; the second press takes them too.
    """
    settle = SETTLE if settle is None else settle
    sleep = time.sleep if sleep is None else sleep
    ok = True
    stopped = 0
    for size, path in victims:
        if size < SMALL:
            break
        before = sample()
        ok = shed([(size, path)], reason, dying) and ok
        stopped += 1
        sleep(settle)
        if not still_stalled(before, sample()):
            break
    return ok, stopped


def consume(request: Path) -> bool:
    try:
        request.unlink()
        return True
    except FileNotFoundError:
        return False


def notify(ok: bool, count: int, *, everything: bool = True):
    if not ok:
        message = "Some work could not be stopped. Check the sinnix-pressure journal."
    elif count and everything:
        message = f"Stopped {count} work groups. New background jobs wait {COOLDOWN}s."
    elif count:
        message = (
            f"Stopped the {count} largest work group(s). "
            f"Press F9 again within {SECOND_PRESS}s to stop everything."
        )
    else:
        message = (
            f"No work group over {SMALL // MIB} MiB. "
            f"Press F9 again within {SECOND_PRESS}s to stop everything."
            if not everything
            else "No active builds or tools found."
        )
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
    dying = Dying()
    marker = request.with_name(request.name + ".last")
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
            everything = manual and press(marker, time.time())
            if manual:
                reason += " second press" if everything else " first press"
            victims = targets(
                agent,
                pools,
                manual,
                daemon=daemon,
                dying=None if everything else dying,
            )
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
            if manual and not everything:
                ok, count = escalate(victims, reason, dying, lambda: stall_sample(user))
            else:
                ok, count = shed(victims, reason, dying), len(victims)
            if report and (manual or not ok):
                report(ok, count, everything=everything or not manual)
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
