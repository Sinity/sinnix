"""One turn for work that needs much memory: compilers, large checks, Lean.

  memory-door GIB COMMAND...

A build can reach its peak minutes after it starts, so whoever holds the turn
keeps it until the work has ended. The holder checks available memory after
taking it. On a calm host a lone job may start after a minute regardless.

On 27 December 2026 jobs of 4 to 8 GiB each passed an unlimited queue
together. The host then reread about 1 GB/s of evicted files and pressure
relief killed 52 groups in six hours. Swappiness, memory protection and pinning
the Lean library in RAM did not help; fewer of these jobs at once did.

`scripts/memory-door` runs this file for a foreground command. AgentCTL's job
wrapper (run.py) calls `held` for operations that declare `turn`. The file
uses only the standard library because the script runs without the package.

The locks are `flock`s in the user's runtime directory, so the kernel frees
them when their last holder exits, however it exits:

- `line-research`, `line-landing`, `line-build`: one line per workload, held by
  its longest waiter until that one has the turn. Only these heads go to
  `door`, so starting more processes buys no more turns. `last-class` names the
  line served last; the next waiting one after it is due.
- `door` and `running`: the turn. `running` stays with the foreground command
  if its supervisor dies.
- `turn-ID`: held by each holder. Its ID is the mark that the holder's command
  finds in AGENTCTL_TURN. Work with a mark whose lock is held is inside that
  turn and does not queue. Without that lock the mark means nothing. The file
  says how long the outermost holder waited, for the records of the jobs in it.
- `children-ID`: held by one child of that holder at a time, so two children
  do not compile together.
- `inside`: shared by all children. The next holder waits for it, so a child
  that outlived its parent does not overlap with it.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Callable, Iterator

VARIABLE = "AGENTCTL_TURN"
CLASS_VARIABLE = "MEMORY_DOOR_CLASS"
# When a foreground command was submitted, in seconds since the epoch, if its
# caller kept it in a queue of its own before it came to this door.
SUBMITTED_VARIABLE = "MEMORY_DOOR_SUBMITTED"
LINES = ("research", "landing", "build")
# A stopped waiter can hold a line without ever going to the door. After this
# many handoffs, about a second, a head that runs takes the turn anyway.
HANDOFFS = 20
HANDOFF_SECONDS = 0.05
WAITING = "waiting for the compile turn"
POLL_SECONDS = 1.0
# A holder that waits for work which itself waits for the turn never ends. A job
# blocked by one holder for this long is refused and names it. Research is
# exempt: Lean runs of four hours are normal and start no other jobs.
STUCK_SECONDS = 7200.0
MARK = re.compile(r"[0-9a-f]{32}")
LOCK = "import fcntl,sys; fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX)"


class Stuck(Exception):
    """One holder kept a job waiting for longer than it accepts."""


class Turn:
    """A held turn: its mark, and the files a foreground command inherits."""

    def __init__(self, mark: str, files: list):
        self.mark = mark
        self.files = files


def directory() -> Path:
    if configured := os.environ.get("MEMORY_DOOR_DIR"):
        return Path(configured)
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "memory-door"


def _now(handle, mode: int) -> bool:
    try:
        fcntl.flock(handle, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def wait_lock(
    handle,
    cancelled: Callable[[], bool],
    tick: Callable[[], None],
    *,
    poll_seconds: float | None = None,
) -> bool:
    """Take the lock, waiting in the kernel's line; False if cancelled first."""
    if _now(handle, fcntl.LOCK_EX):
        return True
    # A blocking flock cannot be interrupted here. The helper shares our open
    # file, so a lock it obtains is ours, and ending it leaves the line.
    helper = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", LOCK, str(handle.fileno())],
        pass_fds=(handle.fileno(),),
        stdin=subprocess.DEVNULL,
    )
    try:
        while True:
            tick()
            if cancelled():
                return False
            try:
                status = helper.wait(
                    timeout=POLL_SECONDS if poll_seconds is None else poll_seconds
                )
            except subprocess.TimeoutExpired:
                continue
            if status:
                raise OSError(f"waiting for {handle.name} failed: {status}")
            return True
    finally:
        if helper.poll() is None:
            helper.kill()
            helper.wait()


def workload(operation: str, requested: str = "") -> str:
    """The line for an AgentCTL operation, or for a command outside one."""
    if operation.startswith(("lean_", "lefttosolve_")):
        return "research"
    if operation == "gate_check" or requested == "landing":
        return "landing"
    return "build"


def _due(line: str, root: Path) -> bool:
    """Whether no line that comes before this one has a waiter; holds `door`."""
    try:
        last = (root / "last-class").read_text()
    except FileNotFoundError:
        return True
    if last not in LINES:
        return True
    start = LINES.index(last) + 1
    for other in LINES[start:] + LINES[:start]:
        if other == line:
            break
        with (root / f"line-{other}").open("a") as probe:
            if not _now(probe, fcntl.LOCK_EX):
                return False
    return True


def alive(mark: str | None, root: Path | None = None) -> bool:
    """Whether the holder that gave out this mark still has its turn."""
    if not mark or not MARK.fullmatch(mark):
        return False
    try:
        with ((root or directory()) / f"turn-{mark}").open() as handle:
            return not _now(handle, fcntl.LOCK_SH)
    except FileNotFoundError:
        return False


def entry_wait(mark: str | None, root: Path | None = None) -> float | None:
    """How long the work that has this turn waited for it, from submission."""
    root = root or directory()
    if not alive(mark, root):
        return None
    try:
        return float((root / f"turn-{mark}").read_text())
    except (OSError, ValueError):
        return None  # a holder of the version before this record


def holder(root: Path | None = None) -> dict | None:
    """Who has the turn now, if that holder records itself."""
    root = root or directory()
    try:
        found = json.loads((root / "holder").read_text())
    except (OSError, ValueError):
        return None
    return found if alive(found.get("mark"), root) else None


def waiting_text(root: Path | None = None) -> str:
    if now := holder(root):
        since = time.strftime("%H:%M", time.localtime(now["since"]))
        return f"{WAITING}, held by {now['label']} since {since}"
    return WAITING


def available() -> float:
    source = Path(os.environ.get("MEMORY_DOOR_MEMINFO") or "/proc/meminfo")
    return (
        int(re.search(r"^MemAvailable:\s+(\d+)", source.read_text(), re.M)[1]) / 2**20
    )


def stalled(window: str) -> float:
    source = Path(os.environ.get("MEMORY_DOOR_PSI") or "/proc/pressure/memory")
    return float(re.search(rf"^full .*{window}=([\d.]+)", source.read_text(), re.M)[1])


def reason(need: float, waited: float) -> str | None:
    """Why the entry may start now, or None."""
    if available() >= need and stalled("avg10") < 10:
        return "memory is free"
    alone = float(os.environ.get("MEMORY_DOOR_ALONE") or 60)
    if waited >= alone and stalled("avg60") < 5:
        return "nothing else to wait for"
    return None


@contextmanager
def held(
    need: float,
    label: str,
    *,
    parent: str | None = None,
    line: str = "build",
    cancelled: Callable[[], bool] = lambda: False,
    announce: Callable[[str], None] = lambda _: None,
    stuck_seconds: float | None = None,
    submitted: float | None = None,
    root: Path | None = None,
) -> Iterator[Turn | None]:
    """Hold the turn, or a place inside `parent`'s; None if cancelled first."""
    submitted = submitted or time.time()
    root = root or directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    told = blocker = None
    blocked = 0.0

    def tell(text: str) -> None:
        nonlocal told
        if text != told:
            told = text
            announce(text)

    def tick() -> None:
        nonlocal blocker, blocked
        tell(waiting_text(root))
        now = holder(root)
        if not stuck_seconds or not now or now["line"] == "research":
            return
        # Counted from when this job met this holder: a job that comes late to
        # a long build, or waits for several in a row, is not refused for that.
        if now["mark"] != blocker:
            blocker, blocked = now["mark"], time.monotonic()
        if time.monotonic() - blocked > stuck_seconds:
            raise Stuck(
                f"{now['label']} has held the compile turn for "
                f"{(time.time() - now['since']) / 60:.0f} minutes"
            )

    with ExitStack() as stack:

        def file(name):
            handle = stack.enter_context((root / name).open("a"))
            # A child that a finished command left behind must not keep a lock.
            stack.callback(fcntl.flock, handle, fcntl.LOCK_UN)
            return handle

        def ticket(files: list, waited: float | None) -> Turn:
            mark = uuid.uuid4().hex
            mine = file(f"turn-{mark}")
            stack.callback((root / f"turn-{mark}").unlink, missing_ok=True)
            stack.callback((root / f"children-{mark}").unlink, missing_ok=True)
            fcntl.flock(mine, fcntl.LOCK_EX)
            if waited is not None:
                mine.write(f"{waited:.3f}")
                mine.flush()
            return Turn(mark, [*files, mine])

        if alive(parent, root):
            turn = file(f"children-{parent}")
            if not wait_lock(turn, cancelled, tick):
                yield None
                return
            inside = file("inside")
            # Shared first, then look: a holder that ends in between is
            # followed by one that waits for `inside`.
            if _now(inside, fcntl.LOCK_SH):
                if alive(parent, root):
                    yield ticket([turn, inside], entry_wait(parent, root))
                    return
                fcntl.flock(inside, fcntl.LOCK_UN)
            fcntl.flock(turn, fcntl.LOCK_UN)

        place = file(f"line-{line}")
        door, running, inside = file("door"), file("running"), file("inside")
        if not wait_lock(place, cancelled, tick):
            yield None
            return
        for left in range(HANDOFFS, -1, -1):
            if not wait_lock(door, cancelled, tick):
                yield None
                return
            if not left or _due(line, root):
                break
            # Another line is due. Let its head take the lock.
            fcntl.flock(door, fcntl.LOCK_UN)
            time.sleep(HANDOFF_SECONDS)
        if not wait_lock(running, cancelled, tick):
            yield None
            return
        (root / "last-class").write_text(line)
        fcntl.flock(place, fcntl.LOCK_UN)
        # Before the wait below: the previous holder's children look here.
        (root / "holder").unlink(missing_ok=True)
        if not wait_lock(inside, cancelled, tick):
            yield None
            return
        fcntl.flock(inside, fcntl.LOCK_UN)
        for pattern in ("turn-*", "children-*"):
            for left in root.glob(pattern):
                left.unlink(missing_ok=True)  # of holders that were killed
        first = time.monotonic()
        while not reason(need, time.monotonic() - first):
            tell(f"waiting for {need:g} GiB of free memory")
            if cancelled():
                yield None
                return
            time.sleep(POLL_SECONDS)
        mine = ticket([running], max(0.0, time.time() - submitted))
        written = root / "holder.new"
        written.write_text(
            json.dumps(
                {
                    "mark": mine.mark,
                    "label": label,
                    "line": line,
                    "since": time.time(),
                }
            )
        )
        written.replace(root / "holder")
        yield mine


def main(args: list[str]) -> int:
    if len(args) < 2 or not re.fullmatch(r"\d+(\.\d+)?", args[0]):
        print("\n".join((__doc__ or "").splitlines()[:7]), file=sys.stderr)
        return 2
    need, command = float(args[0]), args[1:]
    began = time.monotonic()

    def announce(text):
        print(f"memory-door: {text}", file=sys.stderr, flush=True)

    label = f"{' '.join(command)[:80]} (pid {os.getpid()})".replace("\n", " ")
    parent = os.environ.get(VARIABLE)
    # The command must not find the class: it is meant for this door alone.
    line = workload(
        os.environ.get("AGENTCTL_OPERATION", ""), os.environ.pop(CLASS_VARIABLE, "")
    )
    try:
        submitted = float(os.environ.pop(SUBMITTED_VARIABLE, ""))
    except ValueError:
        submitted = None
    with held(
        need, label, parent=parent, line=line, announce=announce, submitted=submitted
    ) as turn:
        waited = time.monotonic() - began
        if waited >= 2:
            announce(f"started after {waited:.0f} s ({line})")
        # Pass the turn and any explicitly inherited caller locks through.
        # If this supervisor dies, the foreground job still owns its turn.
        for file in turn.files:
            os.set_inheritable(file.fileno(), True)
        child = subprocess.Popen(
            command, close_fds=False, env={**os.environ, VARIABLE: turn.mark}
        )
        for name in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(name, lambda number, _: child.send_signal(number))
        status = child.wait()
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
