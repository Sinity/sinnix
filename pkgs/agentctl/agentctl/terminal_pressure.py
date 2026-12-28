"""Automatic relief for job-controlled commands in the user's desktop scopes."""

import os
import signal
from dataclasses import dataclass
from pathlib import Path

MIB = 1 << 20
# Evidence floors, never limits. Scale the same policy into the VM tests.
RAM = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
LARGE = RAM // 8
GROWTH = LARGE // 32  # bytes per second
SWAPPED = LARGE // 4
FAULTS = 256  # major faults per second


@dataclass(frozen=True)
class Job:
    scope: Path
    pid: int
    start: int
    session: int
    tty: int
    group: int


@dataclass(frozen=True)
class Sample:
    size: int
    faults: int
    swapped: int
    refaults: int


def _stat(proc: Path):
    # comm can contain spaces, closing parentheses, newlines and invalid UTF-8.
    return (proc / "stat").read_bytes().rsplit(b") ", 1)[1].split()


def read_job(scope: Path, pid: int, proc: Path, refaults=0):
    """Match a job to its controlling terminal and session leader.

    A GUI app, a detached service and the terminal session's own group
    (including the shell and recorder) are never job candidates. Both a
    foreground command and one sent to the background can exhaust memory.
    """
    base = proc / str(pid)
    stat = _stat(base)
    group, session, tty = map(int, stat[2:5])
    if not tty or group <= 1 or session <= 1 or group == session or pid == session:
        return None
    leader = _stat(proc / str(session))
    if int(leader[3]) != session or int(leader[4]) != tty:
        return None
    fields = dict(
        line.split(b":", 1)
        for line in (base / "status").read_bytes().splitlines()
        if b":" in line
    )
    if set(map(int, fields[b"Uid"].split())) != {os.getuid()}:
        return None
    swapped = int(fields[b"VmSwap"].split()[0]) * 1024
    size = int(fields[b"RssAnon"].split()[0]) * 1024 + swapped
    job = Job(scope, pid, int(stat[19]), session, tty, group)
    return job, Sample(size, int(stat[9]), swapped, refaults)


def scopes(user: Path):
    # Cover the application and session managers' transient scopes, including
    # app-graphical.slice. Never traverse the agent tree or system services.
    for parent in (user / "app.slice", user / "session.slice"):
        yield from parent.glob("*.scope")
        yield from parent.glob("*.slice/*.scope")


def members(scope: Path):
    return {int(pid) for pid in (scope / "cgroup.procs").read_bytes().split()}


def samples(user: Path, proc: Path = Path("/proc")):
    for scope in scopes(user):
        try:
            # Cheap upper bound. Never attribute a scope's cache or shared
            # memory to a command merely because it runs in the same scope.
            total = sum(
                int((scope / name).read_bytes())
                for name in ("memory.current", "memory.swap.current")
            )
            if total < LARGE // 2:
                continue
            stats = dict(
                line.split()
                for line in (scope / "memory.stat").read_text().splitlines()
            )
            refaults = int(stats.get("workingset_refault_anon", 0))
            pids = members(scope)
        except (OSError, ValueError):
            continue
        for pid in pids:
            try:
                pair = read_job(scope, pid, proc, refaults)
                if pair and pair[0].session in pids:
                    yield pair
            except (OSError, ValueError, IndexError, KeyError):
                continue  # process exited or changed while being observed


def terminate(victim, memory, proc=Path("/proc")) -> bool:
    job, sample, growth, faults = victim
    try:
        # Pin the identity before rechecking membership and start time.
        # A stale PID must never turn into a signal to its new owner.
        fd = os.pidfd_open(job.pid)
        try:
            current = read_job(job.scope, job.pid, proc)
            if not current or current[0] != job or current[1].size < LARGE:
                return False
            if not {job.pid, job.session} <= members(job.scope):
                return False
            signal.pidfd_send_signal(fd, signal.SIGKILL)
        finally:
            os.close(fd)
    except (OSError, ValueError, IndexError, KeyError) as error:
        print(f"terminal job pid={job.pid} not stopped: {error}", flush=True)
        return False
    print(
        f"pressure memory={memory[0]} stopped terminal job pid={job.pid} "
        f"scope={job.scope.name} anon+swap={sample.size // MIB}MiB "
        f"growth={growth / MIB:.1f}MiB/s major_faults={faults:.1f}/s",
        flush=True,
    )
    return True
