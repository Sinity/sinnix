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

A measurement that finds the host free first lets the yielding jobs already
waiting for it, whose measured median runtime is short (`SHORT_SECONDS`),
start: it keeps the gate, names them in `measure-defer`, and they take the
shared lock past it. It then drains them like any running work. Later or
longer jobs still wait, so back-to-back measurements cannot starve short
work and short work cannot starve measurements.

The locks are `flock`s on files in the user's runtime directory. The kernel
releases them when the wrapper exits however it exits, so nothing has to clean
them up. Waiting polls without blocking so that a cancellation reaches a
waiting wrapper, which then reports a cancelled outcome.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import tempfile
import time
import contextlib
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
# A waiting yielding job whose median runtime is at most this runs before the
# next measurement; at most DEFER_SECONDS pass before the measurement drains.
SHORT_SECONDS = 180.0
DEFER_SECONDS = 30.0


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


def live(root: Path, prefix: str) -> list[tuple[Path, list[str]]]:
    """Contents of live tickets; a ticket whose holder exited is removed."""
    found = []
    for path in root.glob(prefix + "*"):
        try:
            with path.open() as handle:
                if _try(handle.fileno(), fcntl.LOCK_EX):
                    path.unlink(missing_ok=True)
                else:
                    found.append((path, handle.read().split()))
        except (FileNotFoundError, ValueError):
            continue
    return found


@contextmanager
def ticket(root: Path, prefix: str, text: str) -> Iterator[Path]:
    """A file held locked for as long as its holder lives."""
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


def _waiting_name(launch_input: str | os.PathLike) -> str:
    digest = hashlib.sha256(os.fsencode(os.path.abspath(launch_input))).hexdigest()
    return "admitting-" + digest[:32]


class WaitingState:
    """What a wrapper waits for before its command starts, for job views."""

    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def set(self, text: str | None) -> None:
        if text is None:
            self.close()
            return
        if self.handle is None:
            self.handle = self.path.open("a+")
            fcntl.flock(self.handle, fcntl.LOCK_EX)
        self.handle.seek(0)
        self.handle.truncate()
        self.handle.write(text.strip())
        self.handle.flush()

    def close(self) -> None:
        if self.handle is not None:
            self.path.unlink(missing_ok=True)
            self.handle.close()
            self.handle = None


@contextmanager
def waiting_state(launch_input: str | os.PathLike) -> Iterator[WaitingState]:
    root = lock_directory()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = WaitingState(root / _waiting_name(launch_input))
    try:
        yield state
    finally:
        state.close()


def waiting_for(launch_input: str | os.PathLike) -> str | None:
    """What a live wrapper of this launch input still waits for, if anything."""
    try:
        with (lock_directory() / _waiting_name(launch_input)).open() as handle:
            if _try(handle.fileno(), fcntl.LOCK_SH):
                return None  # its wrapper has exited
            return handle.read().strip() or None
    except OSError:
        return None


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
    expected_seconds: float = 0,
    readiness: "Readiness | None" = None,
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
    defer_list = root / "measure-defer"
    # A job let through while it waited for memory keeps that ticket.
    mine: Path | None = readiness.mine if readiness else None
    tickets = contextlib.ExitStack()
    try:
        started = time.monotonic()
        waited = False
        gated = False
        draining = False
        asked: float | None = None
        deferred: set[str] | None = None
        defer_until = 0.0
        while True:
            if measuring:
                now = time.monotonic()
                short = {
                    path.name
                    for path, fields in live(root, "measure-wait-")
                    if fields and 0 < float(fields[0]) <= SHORT_SECONDS
                }
                if deferred and deferred & short and now < defer_until:
                    acquired = False  # deferred short jobs are starting
                else:
                    # Holding the gate keeps new builds out while running ones drain.
                    if not draining and (
                        asked is None or now - asked >= recheck_seconds
                    ):
                        asked = now
                        draining = may_gate()
                    if draining and not gated:
                        gated = _try(gate, fcntl.LOCK_EX)
                    acquired = _try(main, fcntl.LOCK_EX)
                    if acquired and deferred is None and short:
                        # The host is free: the short jobs already waiting go
                        # first, past the gate this measurement now keeps.
                        deferred, defer_until = short, now + DEFER_SECONDS
                        gated = gated or _try(gate, fcntl.LOCK_EX)
                        defer_list.write_text("\n".join(sorted(short)))
                        fcntl.flock(main, fcntl.LOCK_UN)
                        acquired = False
            elif nested:
                acquired = _try(main, fcntl.LOCK_SH)
            else:
                passing = mine is not None and mine.name in _deferred(defer_list)
                acquired = (passing or _try(gate, fcntl.LOCK_SH)) and _try(
                    main, fcntl.LOCK_SH
                )
            if acquired:
                fcntl.flock(gate, fcntl.LOCK_UN)
                break
            if not measuring:
                fcntl.flock(gate, fcntl.LOCK_UN)
                if mine is None and not nested:
                    mine = tickets.enter_context(
                        ticket(root, "measure-wait-", f"{expected_seconds:g}")
                    )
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
        tickets.close()
        if deferred is not None:
            defer_list.unlink(missing_ok=True)
        yield True
    finally:
        tickets.close()
        if measuring and deferred is not None:
            defer_list.unlink(missing_ok=True)
        os.close(main)
        os.close(gate)


class Readiness:
    """Whether a yielding job could take its measurement share right now.

    Memory admission asks this first, so a job never holds a reservation
    while a measurement keeps it out. While it is kept out it holds the same
    waiting ticket as `held`, so a measurement can let it through when short.
    """

    def __init__(self, expected_seconds: float = 0, directory: Path | None = None):
        self.expected = expected_seconds
        self.root = directory or lock_directory()
        self.stack = contextlib.ExitStack()
        self.mine: Path | None = None

    def __call__(self) -> bool:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        gate = os.open(self.root / "measure-gate.lock", os.O_RDWR | os.O_CREAT, 0o600)
        main = os.open(self.root / "measure.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            passing = self.mine is not None and self.mine.name in _deferred(
                self.root / "measure-defer"
            )
            ready = (passing or _try(gate, fcntl.LOCK_SH)) and _try(main, fcntl.LOCK_SH)
        finally:
            os.close(main)
            os.close(gate)
        if not ready and self.mine is None:
            self.mine = self.stack.enter_context(
                ticket(self.root, "measure-wait-", f"{self.expected:g}")
            )
        return ready

    def close(self) -> None:
        self.stack.close()
        self.mine = None


def _deferred(path: Path) -> set[str]:
    try:
        return set(path.read_text().split())
    except OSError:
        return set()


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
