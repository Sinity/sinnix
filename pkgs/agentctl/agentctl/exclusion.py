"""Keep measurements apart from builds and tests.

A measurement is only valid on an otherwise quiet host, and pool widths alone
do not give that: the measure pool runs one job at a time, but the pools
beside it keep running. Each declared pool says how it meets a measurement
(`measurement` in sinnix.services.agentctl.pools): the wrapper of a job in a
pool that `yields` first reserves memory, then holds a shared lock for as long as its command runs, and
the wrapper of a job in an `exclusive` pool holds it exclusively. A
measurement therefore starts once running work has drained, and no such work
starts while it runs. An `independent` pool (the landing queues, whose work
runs as jobs of its own) and an undeclared group take no lock.

A yielding job started from inside a job that holds the shared lock is
`nested`: it takes the shared lock without the gate. Taking the gate behind a
waiting measurement would deadlock a parent that waits for it, while the
shared lock itself is granted at once as long as the parent's share is live.
Once the parent has ended (a detached child, a later retry), a running
measurement holds the lock exclusively and the nested job waits like any
other; its own pool role still decides whether it locks at all.

Waiting prefers the measurement, within a bound. A second lock, the gate, is
taken exclusively by a waiting measure job and briefly shared by a starting
build, so a steady stream of builds cannot starve a measurement: once a
measure job holds the gate, new builds wait behind it. It takes the gate only
when every running yielding job is due to end soon (`may_gate`, judged by
the actual unit deadlines): behind a job that may run for hours (a Borg seed,
a corpus rebuild, anything without a deadline) the measurement waits without
the gate, takes the host whenever it is clear, and the other pools keep
admitting work. Otherwise one waiting measurement would hold every new build
and test for as long as the longest running job.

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

EXCLUSIVE = "exclusive"
YIELDS = "yields"
INDEPENDENT = "independent"
ROLES = frozenset({EXCLUSIVE, YIELDS, INDEPENDENT})
# Set in the environment of a command whose wrapper holds the shared lock.
SHARE_VARIABLE = "AGENTCTL_MEASURE_SHARE"
POLL_SECONDS = 1.0
# How long a waiting measurement may keep new builds out while the running
# ones drain; and how often, before then, it asks whether they will.
GATE_HORIZON_SECONDS = 1800
GATE_RECHECK_SECONDS = 60.0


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
    role: str,
    *,
    cancelled: Callable[[], bool],
    announce: Callable[[str], None],
    directory: Path | None = None,
    poll_seconds: float = POLL_SECONDS,
    nested: bool = False,
    may_gate: Callable[[], bool] = lambda: True,
    recheck_seconds: float = GATE_RECHECK_SECONDS,
) -> Iterator[bool]:
    """Hold the role's side of the measurement lock; yield False if cancelled first.

    A measurement takes the gate once `may_gate()` says the running work will
    drain soon; until then it takes the main lock only when nothing holds it.
    """
    if role not in (EXCLUSIVE, YIELDS):
        yield True
        return
    measuring = role == EXCLUSIVE
    root = directory or lock_directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    gate = os.open(root / "measure-gate.lock", os.O_RDWR | os.O_CREAT, 0o600)
    main = os.open(root / "measure.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        started = time.monotonic()
        waited = False
        gated = False
        draining = False
        asked: float | None = None
        while True:
            if measuring:
                # Holding the gate keeps new builds out while running ones drain.
                now = time.monotonic()
                if not draining and (asked is None or now - asked >= recheck_seconds):
                    asked = now
                    draining = may_gate()
                if draining and not gated:
                    gated = _try(gate, fcntl.LOCK_EX)
                acquired = _try(main, fcntl.LOCK_EX)
            elif nested:
                acquired = _try(main, fcntl.LOCK_SH)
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
            announce(
                f"agentctl: started after waiting {time.monotonic() - started:.0f}s\n"
            )
        yield True
    finally:
        os.close(main)
        os.close(gate)


def recovery_gate():
    """Only the pressure handler holds this lock beyond admission."""
    root = lock_directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return (root / "recovery.lock").open("a")


def wait_for_recovery(
    *, cancelled: Callable[[], bool], announce: Callable[[str], None]
) -> bool:
    with recovery_gate() as gate:
        waiting = False
        while not _try(gate.fileno(), fcntl.LOCK_SH):
            if cancelled():
                return False
            if not waiting:
                announce("agentctl: waiting for desktop pressure relief\n")
                waiting = True
            time.sleep(POLL_SECONDS)
    return True
