"""Keep measurements apart from builds and tests.

A measurement is only valid on an otherwise quiet host, and pool widths alone
do not give that: the measure pool runs one job at a time, but the build pools
beside it keep running. So the wrapper of a job in a building pool holds a
shared lock for as long as its command runs, and the wrapper of a measure job
holds it exclusively. A measure job therefore starts once running builds have
drained, and no build starts while it runs.

Waiting prefers the measurement. A second lock, the gate, is taken
exclusively by a waiting measure job and briefly shared by a starting build,
so a steady stream of builds cannot starve a measurement: once a measure job
waits, new builds wait behind it.

The locks are `flock`s on files in the user's runtime directory. The kernel
releases them when the wrapper exits however it exits, so nothing has to clean
them up. Waiting polls without blocking so that a cancellation reaches a
waiting wrapper, which then reports a cancelled outcome.
"""

from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

MEASURE_POOLS = frozenset({"measure"})
BUILD_POOLS = frozenset({"compile", "bulk", "normal"})
POLL_SECONDS = 1.0


# Names another lock directory, for wrappers that must not meet the host's
# jobs: the test suite's own pueued and its wrappers.
DIRECTORY_VARIABLE = "AGENTCTL_EXCLUSION_DIR"


def lock_directory() -> Path:
    if configured := os.environ.get(DIRECTORY_VARIABLE):
        return Path(configured)
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "agentctl"


def _try(handle: int, mode: int) -> bool:
    try:
        fcntl.flock(handle, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextmanager
def held(
    pool: str | None,
    *,
    cancelled: Callable[[], bool],
    announce: Callable[[str], None],
    directory: Path | None = None,
    poll_seconds: float = POLL_SECONDS,
) -> Iterator[bool]:
    """Hold the pool's side of the measurement lock; yield False if cancelled first."""
    if pool not in MEASURE_POOLS and pool not in BUILD_POOLS:
        yield True
        return
    measuring = pool in MEASURE_POOLS
    root = directory or lock_directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    gate = os.open(root / "measure-gate.lock", os.O_RDWR | os.O_CREAT, 0o600)
    main = os.open(root / "measure.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        started = time.monotonic()
        waited = False
        while True:
            if measuring:
                # Holding the gate keeps new builds out while running ones drain.
                acquired = _try(gate, fcntl.LOCK_EX) and _try(main, fcntl.LOCK_EX)
            else:
                acquired = _try(gate, fcntl.LOCK_SH) and _try(main, fcntl.LOCK_SH)
            if acquired:
                fcntl.flock(gate, fcntl.LOCK_UN)
                break
            if not measuring:
                fcntl.flock(gate, fcntl.LOCK_UN)
            if not waited:
                waited = True
                announce(
                    "agentctl: waiting for running builds and tests to finish before measuring\n"
                    if measuring
                    else "agentctl: waiting for a measurement to finish\n"
                )
            if cancelled():
                yield False
                return
            time.sleep(poll_seconds)
        if waited:
            announce(f"agentctl: started after waiting {time.monotonic() - started:.0f}s\n")
        yield True
    finally:
        os.close(main)
        os.close(gate)
