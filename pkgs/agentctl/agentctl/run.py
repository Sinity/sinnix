"""The command every queued task runs.

pueue owns the queue, the process, and the terminal result. It knows nothing
about project descriptors, result artifacts, or the event spool, so one
wrapper carries those between agentctl and the command:

    agentctl-run <private-input-path>

The path is the only argument because pueue joins a task's arguments into one
string for its shell; a single unspaced path cannot be re-split whatever the
shell does with it.

That path also names the task's containment: a transient service
``agentctl-<pueue group>-<stem>-<digest of the path>.service`` in the pool's
slice, every part of which a reader recovers from ``pueue status`` alone. The
job is over when its command exits (``ExitType=main``): a process it left
behind does not keep the pool slot or the memory, because stopping the unit
after the wrapper has read its status ends whatever remains in it
(``KillMode=control-group``). Without ``--no-block``,
``systemd-run`` waits for unit startup; ``Type=exec`` makes its successful
return confirm the command was exec'd before releasing the allocation lock.
After that, the main process exiting wakes the wrapper to read systemd's
status. A canceller can stop the unit without this wrapper's help.
RemainAfterExit retains terminal status until the wrapper reads it, then the
wrapper stops and releases its unit.

"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Mapping, Sequence

from sinnix_lib.atomic import atomic_publish
from sinnix_lib.ledger import append_jsonl
from sinnix_lib.secrets import mask_file, secret_values

from . import artifacts, assignments, exclusion, pueue, resources, snapshots
from .config import load_config
from .launch_input import QueueInputError, read_input, secret_environment
from .limits import SYSTEMCTL_TIMEOUT_SECONDS

# Default transport bounds. Captured artifacts are retained in full.
MAX_LOG_BYTES = 8_000_000
MAX_RESULT_BYTES = 64_000

# Exit statuses of the wrapper itself. 124 is timeout(1)'s, 130 is a
# SIGINT-shaped cancellation, 126 a command that could not be observed and
# 121 a unit the out-of-memory killer ended (no common tool exits 121).
TIMEOUT_EXIT_CODE = 124
REFUSED_EXIT_CODE = 125
CANCELLED_EXIT_CODE = 130
VANISHED_EXIT_CODE = 126
OUT_OF_MEMORY_EXIT_CODE = 121
# The command exited 0 but a declared assignment has no finished result.
INCOMPLETE_EXIT_CODE = 122
BUS_CONNECT_RETRY_SECONDS = 10
USER_BUS_CONNECTION_REFUSED = (
    b"Failed to connect to user scope bus via local transport: Connection refused"
)
# Every running job's wrapper polls its unit through the user manager. A fixed
# 50 ms poll is 20 `systemctl show` calls a second per job; with two dozen jobs
# that saturates the manager, which then never dispatches queued unit starts.
# Watch the main process for exit and back off on manager observations.
UNIT_POLL_INITIAL_SECONDS = 0.05
UNIT_POLL_MAX_SECONDS = 2.0


class Outcome(str, Enum):
    """How a run ended, as the result artifact and the finish event record it."""

    SUCCESS = "success"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    VANISHED = "vanished"
    OUT_OF_MEMORY = "out-of-memory"
    INCOMPLETE = "incomplete"


# Pool slices sit under agent-ctl.slice. Unit names keep their own prefix.
POOL_SLICE_PREFIX = "agent-ctl"
UNIT_PREFIX = "agentctl"
# Every pool declared in the host configuration (sinnix.services.agentctl.pools)
# has a slice of its own. Any other pueue group (a fixture, the default group)
# runs under the disposable slice.
DEFAULT_SLICE_POOL = "disposable"
RUN_EXECUTABLE = "agentctl-run"
DESCRIPTION_PREFIX = "agentctl"

# The bytes of a unit name kept for the launch input's own stem. Unit names
# are bounded, and the prefix, the pool and the digest come first.
UNIT_STEM_BYTES = 100

# Git checks around cached commands must remain bounded.
GIT_OBSERVATION_TIMEOUT_SECONDS = 5.0


def unit_pool(group: str | None) -> str | None:
    """A pueue group as a unit name component."""
    if not isinstance(group, str):
        return None
    return re.sub(r"[^a-z0-9-]+", "-", group.strip().lower()).strip("-") or None


def pool_slice(pool: str, declared: Mapping[str, object] | None = None) -> str:
    """The slice carrying a pool's units; undeclared pools share `disposable`."""
    if declared is None:
        declared = load_config().pools
    name = pool if pool in declared else DEFAULT_SLICE_POOL
    return f"{POOL_SLICE_PREFIX}-{name}.slice"


def unit_description(daemon: str, pool: str, task: str) -> str:
    return f"{DESCRIPTION_PREFIX}:{daemon}:{pool}:{task}"


def unit_for(launch_input: object, pool: str) -> str:
    """Name the transient service carrying the task launched from ``launch_input``.

    The digest is of the whole path: a unit name is shorter than a path and
    drops the characters systemd reserves, and two tasks whose inputs differ
    only where the name is lossy must not share one unit.
    """
    text = str(PurePosixPath(str(launch_input)))
    digest = hashlib.sha256(text.encode()).hexdigest()[:12]
    stem = re.sub(r"[^A-Za-z0-9_.-]", "-", PurePosixPath(text).stem).strip("-.")
    stem = stem[:UNIT_STEM_BYTES] or "job"
    return f"{UNIT_PREFIX}-{pool}-{stem}-{digest}.service"


def _sibling(log_path: object, suffix: str) -> Path:
    path = Path(str(log_path))
    stem = path.name[:-4] if path.name.endswith(".log") else path.name
    return path.with_name(stem + suffix)


def cancel_marker_for(log_path: object) -> Path:
    """``<jobs_dir>/<ref>.cancel``: written by the canceller before it stops the unit."""
    return _sibling(log_path, ".cancel")


def _running_work_ends_soon(config: Any) -> bool:
    """Only launched services can delay a measurement, never queued wrappers."""
    patterns = [
        f"{UNIT_PREFIX}-{unit_pool(pool)}-*.service"
        for pool, role in config.pool_measurement.items()
        if role == exclusion.YIELDS
    ]
    if not patterns:
        return True
    raw = _systemctl(
        "show", "-p", "RuntimeMaxUSec,ExecMainStartTimestampMonotonic", *patterns
    )
    if raw is None:
        return False
    horizon = time.monotonic() + exclusion.GATE_HORIZON_SECONDS
    # RuntimeMaxSec is set in whole seconds. systemctl prints a compound span.
    factors = {"s": 1, "min": 60, "h": 3600, "d": 86400, "w": 604800}
    for unit in raw.strip().split("\n\n"):
        fields = dict(line.partition("=")[::2] for line in unit.splitlines())
        start = fields.get("ExecMainStartTimestampMonotonic", "")
        if not start or start == "0":
            continue
        span = fields.get("RuntimeMaxUSec", "")
        if not start.isdecimal() or not span:
            return False
        end = int(start) / 1_000_000
        for token in span.split():
            part = re.fullmatch(r"(\d+)(s|min|h|d|w)", token)
            if part is None:
                return False
            end += int(part[1]) * factors[part[2]]
        if end > horizon:
            return False
    return True


def _marker_targets(marker: Path, attempt: int) -> bool:
    try:
        record = json.loads(marker.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    return isinstance(record, Mapping) and record.get("attempt") == attempt


def _attempt_root_for_marker(marker: Path) -> Path:
    stem = marker.name[:-7] if marker.name.endswith(".cancel") else marker.name
    return marker.parent / f"{stem}.attempts"


def _start_service(
    command: Sequence[str],
    marker: Path,
    attempt: int,
    log: Any,
):
    """Serialize startup with cancellation; retry only a confirmed absent unit."""
    root = _attempt_root_for_marker(marker)
    unit = next(
        (arg.removeprefix("--unit=") for arg in command if arg.startswith("--unit=")),
        None,
    )
    deadline = None
    delay = 0.25

    def note(message: str) -> None:
        if log is None:
            print(message, file=sys.stderr)
        else:
            log.write((message + "\n").encode())
            log.flush()

    while True:
        with (root / ".allocation.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if _marker_targets(marker, attempt):
                return None
            # Keep client diagnostics separate from payload stderr: a payload
            # must never be able to print its way into a startup retry.
            with tempfile.TemporaryFile(dir=root) as errors:
                client = subprocess.run(
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=errors,
                    check=False,
                    # Only the startup client needs a stable diagnostic locale;
                    # the payload environment is declared separately on the unit.
                    env={**systemd_environment(), "LC_ALL": "C"},
                )
                errors.seek(0)
                retryable = (
                    client.returncode != 0
                    and errors.read(512).strip() == USER_BUS_CONNECTION_REFUSED
                    and not errors.read(1)
                )
                errors.seek(0)
                if log is None:
                    while block := errors.read(65536):
                        sys.stderr.write(
                            block.decode("utf-8", errors="backslashreplace")
                        )
                else:
                    shutil.copyfileobj(errors, log)
                    log.flush()
        if not retryable or unit is None:
            return client
        if deadline is None:
            deadline = time.monotonic() + BUS_CONNECT_RETRY_SECONDS
            note(
                "startup connection refused; waiting for confirmed unit absence before retry"
            )
        # Neither backoff nor manager observation may retain the cancellation lock.
        while True:
            if _marker_targets(marker, attempt):
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                note(
                    "startup connection recovery budget exhausted; service not resubmitted"
                )
                return client
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 1.0)
            if _marker_targets(marker, attempt):
                return None
            properties = _unit_snapshot(unit)
            if properties is not None and not _unit_is_absent(properties):
                note("startup unit is not confirmed absent; service not resubmitted")
                return client
            if time.monotonic() < deadline and properties is not None:
                note(
                    "user manager confirms unit absent; retrying the same service identity"
                )
                break


def outcome_path_for(log_path: object) -> Path:
    """``<jobs_dir>/<ref>.outcome``: the wrapper's own record of how the run ended."""
    return _sibling(log_path, ".outcome")


def _git_probe(
    cwd: Path, *arguments: str, allow_empty: bool = False
) -> tuple[str | None, str | None]:
    """Return one read-only Git value and a stable failure token, if any."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(cwd), *arguments],
            capture_output=True,
            text=True,
            timeout=GIT_OBSERVATION_TIMEOUT_SECONDS,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except subprocess.TimeoutExpired:
        return None, "timeout"
    except OSError:
        return None, "unavailable"
    value = (completed.stdout or "").strip()
    if completed.returncode != 0 or (not value and not allow_empty):
        return None, "unavailable"
    return value, None


def content_tree(cwd: Path) -> str | None:
    """Git tree id of the working copy, including untracked nonignored files.

    Built in a throwaway index seeded from the real one, so the real index is
    never written and unchanged files keep their cached stat data. `git add`
    stores blobs for changed files in the object database; Git's own gc
    reclaims them if no commit ever refers to them.
    """
    index, error = _git_probe(cwd, "rev-parse", "--git-path", "index")
    if error is not None or index is None:
        return None
    with tempfile.TemporaryDirectory(prefix="agentctl-tree-") as scratch:
        scratch_index = Path(scratch) / "index"
        real_index = Path(index) if Path(index).is_absolute() else cwd / index
        try:
            shutil.copyfile(real_index, scratch_index)
        except FileNotFoundError:
            pass
        except OSError:
            return None
        environment = {
            **os.environ,
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_INDEX_FILE": str(scratch_index),
        }
        try:
            for arguments in (["add", "-A"], ["write-tree"]):
                completed = subprocess.run(
                    ["git", "-C", str(cwd), *arguments],
                    capture_output=True,
                    text=True,
                    timeout=GIT_OBSERVATION_TIMEOUT_SECONDS * 6,
                    env=environment,
                )
                if completed.returncode != 0:
                    return None
        except (OSError, subprocess.TimeoutExpired):
            return None
        return completed.stdout.strip() or None


def git_observation(cwd: Path, *, observed_at: str | None = None) -> dict[str, Any]:
    """Observe checkout identity at one bounded point in the job.

    The values are retained when available, while ``status`` and ``reason``
    make partial or failed probes explicit. A dirty checkout also records
    ``content_tree``, the tree id of its working copy. Matching start/end
    observations establish only unchanged endpoints; they cannot prove that a
    command did not modify and then restore the checkout between probes.
    """
    head, head_error = _git_probe(cwd, "rev-parse", "HEAD")
    tree, tree_error = _git_probe(cwd, "rev-parse", "HEAD^{tree}")
    dirty_value, dirty_error = _git_probe(
        cwd, "status", "--porcelain=v1", "--untracked-files=all", allow_empty=True
    )
    dirty: bool | None = None if dirty_error else bool(dirty_value)
    errors = [
        name
        for name, error in (
            ("head", head_error),
            ("tree", tree_error),
            ("dirty", dirty_error),
        )
        if error is not None
    ]
    observation: dict[str, Any] = {
        "observed_at": observed_at
        or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "head": head,
        "tree": tree,
        "dirty": dirty,
    }
    if dirty is True:
        observation["content_tree"] = content_tree(cwd)
        if observation["content_tree"] is None:
            errors.append("content")
    observation["status"] = "observed" if not errors else "unavailable"
    observation["reason"] = (
        None if not errors else "git_" + "_".join(errors) + "_unavailable"
    )
    return observation


def execution_receipt(
    start: Mapping[str, Any],
    end: Mapping[str, Any],
    *,
    snapshot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare two endpoint observations.

    In the caller's checkout this cannot claim interval immutability. In a
    snapshot's verification checkout no other writer runs, so unchanged
    endpoints at the snapshot's tree bind the outcome to that tree:
    ``binding`` is then ``snapshot``.
    """
    available = all(
        observation.get("status") == "observed" for observation in (start, end)
    )
    same = all(
        start.get(field) == end.get(field)
        for field in ("head", "tree", "dirty", "content_tree")
    )
    if not available:
        binding = "unavailable"
        reason = "git_observation_unavailable"
    elif not same:
        binding = "changed"
        reason = "checkout_identity_changed_between_observations"
    elif snapshot is not None and (
        start.get("tree") != snapshot.get("tree") or start.get("dirty") is not False
    ):
        binding = "changed"
        reason = "verification_checkout_not_at_snapshot"
    else:
        binding = "snapshot" if snapshot is not None else "unchanged_endpoints"
        reason = None
    receipt: dict[str, Any] = {
        "schema_version": 2,
        "start": dict(start),
        "end": dict(end),
        "binding": binding,
        "reason": reason,
    }
    if snapshot is not None:
        receipt["snapshot"] = {
            key: snapshot.get(key)
            for key in ("commit", "tree", "head", "origin", "origin_dirty")
        }
    return receipt


def _created_here(record: Path, scratch_dir: Path) -> bool:
    """Whether an attempt of this job recorded creating this very directory."""
    try:
        created = json.loads(record.read_text())
        observed = scratch_dir.lstat()
    except (OSError, ValueError):
        return False
    return (
        isinstance(created, dict)
        and created.get("path") == str(scratch_dir)
        and stat.S_ISDIR(observed.st_mode)
        and observed.st_uid == os.getuid()
        and (created.get("dev"), created.get("ino"))
        == (observed.st_dev, observed.st_ino)
    )


def remove_scratch(path: Path | None) -> str | None:
    """Drop owned scratch, reporting failures without hiding command status."""
    if path is None:
        return None
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        # Do not copy a potentially sensitive child filename into the result.
        return f"{type(error).__name__} (errno {error.errno})"
    return None


class _Scratch:
    """One attempt's files may be removed only after its unit stops."""

    def __init__(self) -> None:
        self.path: Path | None = None
        # Whether this attempt made its scratch directory; a failure before
        # that point concerns the unit alone.
        self.created = False
        self.unit: str | None = None
        self.cleaned = False

    def release_unit(self) -> str | None:
        if self.unit is None:
            return None
        if not stop_unit(self.unit):
            return "unit termination unconfirmed; cleanup deferred"
        _systemctl("reset-failed", self.unit)
        self.unit = None
        return None

    def cleanup(self) -> str | None:
        if self.cleaned:
            return None
        self.cleaned = True
        error = self.release_unit()
        if error is not None:
            return error
        path, self.path = self.path, None
        return remove_scratch(path)


def append_event(spool_path: Path | None, event: Mapping[str, Any]) -> None:
    """Append one advisory lifecycle event. The spool is never state authority.

    Every spool writer goes through the shared ledger append, whose lock also
    covers its repair of an interrupted tail line.
    """
    if spool_path is None:
        return
    try:
        append_jsonl(
            spool_path,
            {
                "schema_version": 1,
                "emitted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                **dict(event),
            },
        )
    except OSError:
        return


def systemd_environment() -> dict[str, str]:
    """The wrapper's environment with the user manager reachable.

    pueued exports the `pueue add` client's environment, which the adapter
    scrubs to a few keys; the user bus is found by the runtime directory.
    """
    environment = dict(os.environ)
    environment.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return environment


def _systemctl(
    *arguments: str, timeout_seconds: float = SYSTEMCTL_TIMEOUT_SECONDS
) -> str | None:
    try:
        completed = subprocess.run(
            ["systemctl", "--user", *arguments],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
            env=systemd_environment(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return completed.stdout if completed.returncode == 0 else None


def _unit_snapshot(unit: str) -> dict[str, str] | None:
    """A successful show, including not-found, or None when observation failed."""
    shown = _systemctl(
        "show",
        "-p",
        "LoadState,ActiveState,SubState,Result,MainPID,ExecMainStatus,ExecMainCode,Type,ActiveEnterTimestampMonotonic,Job,MemoryPeak",
        unit,
    )
    if shown is None:
        return None
    return dict(line.partition("=")[::2] for line in shown.splitlines() if "=" in line)


def _unit_is_absent(properties: Mapping[str, str]) -> bool:
    return properties.get("LoadState") == "not-found" and properties.get("Job", "") in {
        "",
        "0",
    }


def stop_unit(unit: str, *, timeout_seconds: float = SYSTEMCTL_TIMEOUT_SECONDS) -> bool:
    """Confirm a stop, including when the service went away before the request."""
    if _systemctl("stop", unit, timeout_seconds=timeout_seconds) is not None:
        return True
    observed = _unit_snapshot(unit) or {}
    # RemainAfterExit can retain a service with descendants even after the
    # main process exits. Its result is available before its cgroup is stopped.
    return _unit_is_absent(observed) or (
        observed.get("ActiveState") in {"inactive", "failed"}
        and _unit_is_terminal(observed)
    )


def unit_properties(unit: str) -> dict[str, str]:
    """The unit's terminal state, empty once systemd no longer knows it."""
    properties = _unit_snapshot(unit)
    return (
        properties
        if properties is not None and properties.get("LoadState") == "loaded"
        else {}
    )


def _unit_is_terminal(properties: Mapping[str, str]) -> bool:
    if properties.get("Job", "") not in {"", "0"}:
        return False
    return properties.get("LoadState") == "loaded" and (
        properties.get("ActiveState") in {"inactive", "failed"}
        or (
            properties.get("ActiveState") == "active"
            and properties.get("SubState") == "exited"
        )
    )


def _wait_for_main_exit(pid: str, delay: float) -> bool | None:
    """Watch for exit within the poll interval, or return None if unavailable."""
    if not pid.isdecimal() or int(pid) == 0 or not hasattr(os, "pidfd_open"):
        return None
    try:
        fd = os.pidfd_open(int(pid))
    except ProcessLookupError:
        # The process may have exited between the snapshot and registration.
        return True
    except OSError:
        return None
    try:
        waiter = select.poll()
        waiter.register(fd, select.POLLIN)
        return bool(waiter.poll(round(delay * 1000)))
    except OSError:
        return None
    finally:
        os.close(fd)


def _wait_for_unit(unit: str) -> dict[str, str]:
    """Observe completion; systemd alone owns the queued command's deadline.

    The launch budget cannot prove an active or stopping unit completed.
    Failed property reads retain ownership until the manager recovers or
    cancellation stops it. Neither elapsed wrapper time nor a query failure
    proves command completion.
    """
    delay = UNIT_POLL_INITIAL_SECONDS
    exited_pid = ""
    while True:
        properties = _unit_snapshot(unit)
        pid = ""
        if properties is not None:
            load_state = properties.get("LoadState")
            if load_state and load_state != "loaded":
                return {}
            if _unit_is_terminal(properties):
                return properties
            pid = properties.get("MainPID", "")
        # A pidfd wakes the snapshot early. If the numeric PID was reused
        # before pidfd_open, the same bounded snapshot interval still applies.
        # The manager can briefly report a dead PID before recording its exit.
        wait = _wait_for_main_exit(pid, delay) if pid != exited_pid else None
        if wait is True:
            exited_pid = pid
            delay = UNIT_POLL_INITIAL_SECONDS
            continue
        if wait is None:
            time.sleep(delay)
        delay = min(delay * 2, UNIT_POLL_MAX_SECONDS)


_EXEC_SAFE_PATH = re.compile(r"/[A-Za-z0-9._/-]+\Z")


def _scratch_removal(path: Path) -> list[str]:
    """The unit's own removal of its scratch, however the unit ends.

    systemd runs ExecStopPost after the unit's processes are gone: when the
    command fails or is killed (out of memory, timeout) and when the wrapper
    stops a unit that exited cleanly. It runs even when the wrapper itself
    died, which a removal in the wrapper alone does not survive. The leading
    `-` keeps a failed removal out of the unit's result; the wrapper's own
    removal afterwards reports it. A path systemd would expand or split is
    left to the wrapper.
    """
    remover = shutil.which("rm")
    if remover is None or _EXEC_SAFE_PATH.fullmatch(str(path)) is None:
        return []
    return [f"ExecStopPost=-{remover} -rf --one-file-system -- {path}"]


def sweep_ended_scratch() -> None:
    """Remove the scratch of jobs that ended without their unit removing it.

    Best effort at each queued job's start: an unreadable queue or a removal
    error leaves the directory for the next start and for `agentctl owners`.
    """
    # Imported here: a run outside the queue never sweeps, and the
    # supervisor's resident size stays small without the owners report.
    from . import owners

    try:
        ended = owners.ended_job_scratch()
    except (pueue.PueueError, OSError):
        return
    for path, inode in ended:
        try:
            # A retry of that job may have made a new directory there since.
            if path.lstat().st_ino != inode:
                continue
        except OSError:
            continue
        remove_scratch(path)


def _service_command(
    launch: Mapping[str, Any],
    *,
    unit: str,
    pool: str,
    description: str,
    argv: Sequence[str],
    environment: Mapping[str, str],
    stdout: Path,
    log_path: Path,
    memory_properties: Sequence[str] = (),
) -> list[str]:
    unit_properties = tuple(launch.get("unit_properties") or ())
    properties = [
        f"RuntimeMaxSec={launch['timeout_seconds'] or 'infinity'}",
        "Type=exec",
        # The job ends with its command; the wrapper's stop of the unit ends
        # any process the command left behind.
        "ExitType=main",
        "KillMode=control-group",
        "RemainAfterExit=yes",
        "IOAccounting=yes",
        # A kernel OOM kill of any process ends the whole unit at once
        # (memory.oom.group), so a job never continues with a killed child.
        "OOMPolicy=kill",
        # When the whole machine runs out, a job dies before an agent CLI
        # (500) and before anything of the operator's (200); the value is
        # agentOomScoreAdjust.work in flake/data/runtime-defaults.nix.
        "OOMScoreAdjust=800",
        *_scratch_removal(Path(launch["scratch"]["path"])),
        f"WorkingDirectory={launch['working_directory']}",
        f"StandardOutput={'append' if stdout == log_path else 'file'}:{stdout}",
        f"StandardError=append:{log_path}",
        *memory_properties,
        *unit_properties,
    ]
    if environment.get("DEVKIT_SCRATCH") == "/dev/shm":
        # Nextest creates ephemeral databases here. The unit's private mount
        # dies with its namespace even on cancellation, timeout and OOM.
        properties.append("TemporaryFileSystem=/dev/shm:mode=1777")
    # systemd applies UnsetEnvironment after assembling the child environment,
    # so remove only names the launch and runner left absent.
    unset = [
        name for name in launch.get("unset_environment", ()) if name not in environment
    ]
    if unset:
        properties.append("UnsetEnvironment=" + " ".join(unset))
    return [
        "systemd-run",
        "--user",
        "--quiet",
        # argv is already final. Only a shell in the command itself may
        # interpret a dollar sign or split a value into more arguments.
        "--expand-environment=no",
        f"--unit={unit}",
        f"--slice={pool_slice(pool)}",
        f"--description={description}",
        *(f"--setenv={key}={value}" for key, value in environment.items()),
        *(argument for value in properties for argument in ("-p", value)),
        "--",
        *argv,
    ]


def _classify(
    cancelled: bool, properties: Mapping[str, str] | None
) -> tuple[Outcome, int]:
    """What the unit's terminal state and cancellation say it did.

    Startup acknowledgement does not report command completion. The retained
    unit must supply its terminal status; a missing unit or failed observation
    leaves the command outcome unresolved.
    """
    if cancelled:
        return Outcome.CANCELLED, CANCELLED_EXIT_CODE
    if properties is None:
        return Outcome.VANISHED, VANISHED_EXIT_CODE
    if not properties or not _unit_is_terminal(properties):
        return Outcome.VANISHED, VANISHED_EXIT_CODE
    if properties.get("Result") == "timeout":
        return Outcome.TIMEOUT, TIMEOUT_EXIT_CODE
    # A kernel OOM kill ends the unit this way.
    if properties.get("Result") == "oom-kill":
        return Outcome.OUT_OF_MEMORY, OUT_OF_MEMORY_EXIT_CODE
    try:
        status = int(properties.get("ExecMainStatus", ""))
    except ValueError:
        return Outcome.VANISHED, VANISHED_EXIT_CODE
    # `show` prints the CLD_* code: 2 killed by a signal, 3 dumped core.
    if properties.get("ExecMainCode") in {"2", "3", "killed", "dumped"}:
        status += 128
    if properties.get("Result") == "success" and status == 0:
        if properties.get("ExecMainCode") not in {"1", "exited"}:
            # A loaded but never-executed unit also reports default zero status.
            return Outcome.VANISHED, VANISHED_EXIT_CODE
        if not _stopped_from_outside(properties):
            return Outcome.SUCCESS, 0
    return Outcome.FAILED, status or 1


STOPPED_FROM_OUTSIDE = "stopped from outside the job"


def _stopped_from_outside(properties: Mapping[str, str]) -> bool:
    """Whether someone other than the job stopped its unit before it finished.

    With RemainAfterExit=yes a command that exits 0 leaves the unit active
    (exited) until the wrapper stops it after this reading, and a failing one
    leaves it failed. An inactive unit with a clean result was stopped by
    `systemctl stop` or an equivalent while the command ran; the command may
    still have exited 0 on the SIGTERM. Cancellation is classified before this.
    Systemd collects such a transient unit at once, so the wrapper usually
    finds it gone and reports the job vanished; this catches the reading
    taken before the collection.
    """
    return (
        properties.get("ActiveState") == "inactive"
        and properties.get("Result") == "success"
        and properties.get("ExecMainCode")
        in {"1", "2", "3", "exited", "killed", "dumped"}
    )


def _run_bare(
    argv: Sequence[str],
    launch: Mapping[str, Any],
    environment: Mapping[str, str],
    stdout: Any,
    log: Any,
) -> tuple[Outcome, int]:
    """Outside the queue there is no group and no unit; only the caller can cancel."""
    process = subprocess.Popen(
        argv,
        cwd=launch["working_directory"],
        env=dict(environment),
        stdout=stdout,
        stderr=log,
        start_new_session=True,
    )
    try:
        status = process.wait(timeout=launch["timeout_seconds"] or None)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        return Outcome.TIMEOUT, TIMEOUT_EXIT_CODE
    except BaseException:
        # The foreground caller also owns an operation without a deadline.
        # Settle its original process group before propagating cancellation.
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # The original group exited between observation and kill.
        process.wait()
        raise
    return (Outcome.SUCCESS, 0) if status == 0 else (Outcome.FAILED, status)


def _mask_logs(paths: Sequence[Path], values: tuple[bytes, ...]) -> None:
    """Replace secret values a command printed, once nothing writes the logs.

    The masks keep each value's length, so recorded byte offsets stay valid.
    A log is retained in full and can be larger than memory; it is masked in
    place a block at a time, so this process never holds a job's output.
    """
    if not values:
        return
    for path in dict.fromkeys(paths):
        try:
            mask_file(path, values)
        except OSError as error:
            # Readers mask what they return as well (job_queries), so the
            # outcome is still worth recording.
            print(f"agentctl: could not mask {path}: {error}", file=sys.stderr)


def run(launch: Mapping[str, Any], *, launch_input: str) -> int:
    """Run one queued command, retaining complete output for this invocation."""
    scratch_owner = _Scratch()
    try:
        # Admit before taking a verification checkout, so a job waiting for
        # memory or a measurement never holds one of the scarce slots.
        declared_log_path = Path(launch["log_path"])
        launch = artifacts.begin(launch, launch_input)
        with (
            exclusion.waiting_state(launch_input) as waiting,
            _admit(launch, cancel_marker_for(declared_log_path), waiting) as admission,
        ):
            checkout = admission.admitted and launch.get("source_snapshot")
            waiting.set("waiting for a verification checkout" if checkout else None)
            with _source(
                launch if checkout else {**launch, "source_snapshot": None}
            ) as source:
                waiting.set(None)
                return _run(
                    source,
                    launch_input=launch_input,
                    scratch_owner=scratch_owner,
                    admission=admission,
                    declared_log_path=declared_log_path,
                )
    finally:
        error = scratch_owner.cleanup()
        if error is not None:
            print(
                f"agentctl: {error}; unit={scratch_owner.unit} scratch={scratch_owner.path}",
                file=sys.stderr,
            )


@dataclass
class _Admission:
    start: float  # monotonic, when the wrapper began
    role: str
    nested: bool
    bounds: Any  # resources.Bounds or None
    admitted: bool


@contextmanager
def _admit(
    launch: Mapping[str, Any], marker: Path, waiting: exclusion.WaitingState
) -> Iterator[_Admission]:
    """Hold this job's memory reservation and measurement share.

    Everything from the wrapper's start until the command starts counts as
    admission, including the checkout taken afterwards.
    """
    start = time.monotonic()
    config = load_config()
    pool = unit_pool(os.environ.get("PUEUE_GROUP")) or unit_pool(launch.get("pool"))
    # How this pool meets a measurement; a job started inside one that holds
    # the shared lock borrows that share while it is live (exclusion).
    role = (
        config.pool_measurement.get(pool, exclusion.YIELDS)
        if pool
        else exclusion.INDEPENDENT
    )
    nested = bool(launch.get("inside_measure_share"))
    bounds = estimate = None
    if role != exclusion.INDEPENDENT:
        # Read at admission, and again while waiting, never frozen at enqueue.
        estimate = resources.estimator(
            config,
            launch["project_id"],
            launch["operation"],
            requested=launch["timeout_seconds"],
            declared=resources.declared_mib(launch.get("unit_properties", ())),
        )
        bounds = estimate()
    log_path = Path(launch["log_path"])
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def announce(text: str) -> None:
        with log_path.open("a") as log:
            log.write(text)
        # Job views show it as waiting, for this, until the command starts.
        waiting.set(text.removeprefix("agentctl: "))

    def cancelled() -> bool:
        return _marker_targets(marker, launch["attempt"])

    reserving = role == exclusion.YIELDS and not nested
    readiness = exclusion.Readiness(bounds.typical_seconds if bounds else 0)
    with (
        contextlib.closing(readiness),
        # A waiting build must not hold a measurement share, nor a memory
        # reservation while a measurement keeps it out: it reserves once it
        # could run. Exclusive measurements already own the host, so never
        # queue them behind reservations.
        resources.reserve(
            estimate if reserving else None,
            cancelled=cancelled,
            announce=announce,
            ready=readiness,
            status=waiting.set,
            host=lambda: resources.host_state(
                config.resource_policy,
                resources.job_slices(config),
                resources.job_slices(config, exclusion.EXCLUSIVE),
            ),
        ) as reserved,
        exclusion.held(
            role if reserved else exclusion.INDEPENDENT,
            cancelled=cancelled,
            announce=announce,
            nested=nested,
            may_gate=lambda: _running_work_ends_soon(config),
            expected_seconds=(
                reserved if isinstance(reserved, resources.Bounds) else bounds
            ).typical_seconds
            if bounds
            else 0,
            readiness=readiness if reserving else None,
        ) as admitted,
    ):
        readiness.close()
        if isinstance(reserved, resources.Bounds):
            bounds = reserved
        yield _Admission(start, role, nested, bounds, bool(admitted and reserved))


@contextmanager
def _source(launch: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """The launch with the directory its command runs in.

    A snapshot job runs in a verification checkout held for its whole run;
    the caller's checkout stays ``origin_working_directory``.
    """
    if not launch.get("source_snapshot"):
        yield launch
        return
    try:
        with snapshots.checked_out(launch, snapshots.worktree_root()) as directory:
            yield {
                **launch,
                "origin_working_directory": launch["working_directory"],
                "working_directory": str(directory),
            }
    except snapshots.SnapshotError as error:
        yield {**launch, "source_error": str(error)}


def _run(
    launch: Mapping[str, Any],
    *,
    launch_input: str,
    scratch_owner: _Scratch,
    admission: _Admission,
    declared_log_path: Path,
) -> int:
    marker = cancel_marker_for(declared_log_path)
    log_path = Path(launch["log_path"])
    spool_path = (
        Path(launch["event_spool_path"]) if launch.get("event_spool_path") else None
    )
    result_path = Path(launch["result_path"]) if launch.get("result_path") else None
    # A typed result is the command's stdout alone; stderr and everything else
    # belongs in the log, or trailing diagnostics would corrupt the document.
    stdout_path = (
        result_path
        if result_path is not None and launch["result_kind"] in {"json", "pytest"}
        else log_path
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)

    event = {
        "kind": "queue-task",
        "job_id": launch["job_id"],
        "attempt": launch["attempt"],
        "task_id": int(os.environ["PUEUE_ID"])
        if os.environ.get("PUEUE_ID", "").isdecimal()
        else launch.get("queue_task_id"),
        "label": launch.get("label", ""),
        "job_kind": launch.get("kind", "declared-operation"),
        "project": launch["project_id"],
        "operation": launch["operation"],
        "pool": launch.get("pool"),
        "unit": None,
        "working_directory": launch["working_directory"],
    }
    # Optional launch facts: older inputs carry neither.
    for key in ("caller", "enqueued_at"):
        if launch.get(key):
            event[key] = launch[key]

    def publish_outcome(record: Mapping[str, Any]) -> None:
        # Inventories stay with the attempt owner. The finish event references
        # the exact published bytes, never the mutable latest-attempt alias.
        payload = json.dumps(record, sort_keys=True).encode()
        path = outcome_path_for(log_path)
        atomic_publish(path, payload, fsync=True, mode=0o600)
        append_event(
            spool_path,
            {
                **event,
                "phase": "finished",
                "outcome": record["outcome"],
                "exit_code": record["exit_code"],
                "outcome_ref": {
                    "path": str(path.absolute()),
                    "sha256": hashlib.sha256(payload).hexdigest(),
                },
            },
        )

    def refused(*, scratch_error: str | None = None) -> int:
        record: dict[str, Any] = {
            "outcome": "refused",
            "exit_code": REFUSED_EXIT_CODE,
            "attempt": launch["attempt"],
        }
        if scratch_owner.unit is not None:
            record["unit"] = scratch_owner.unit
        if scratch_error is not None:
            if not scratch_owner.created:
                record["unit_error"] = scratch_error
            else:
                record["scratch"] = {
                    "path": str(scratch_dir),
                    "cleanup_error": scratch_error,
                }
        request = artifacts.cancellation(declared_log_path, launch["attempt"])
        if request:
            record["cancellation"] = request
        publish_outcome(record)
        return REFUSED_EXIT_CODE

    scratch_dir = Path(launch["scratch"]["path"])
    pool = unit_pool(os.environ.get("PUEUE_GROUP")) or unit_pool(launch.get("pool"))
    unit = unit_for(launch_input, pool) if pool else None
    daemon = pueue.daemon_tag()
    event.update(pool=pool, unit=unit)
    if unit is not None:
        root = _attempt_root_for_marker(marker)
        with (root / ".allocation.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # A retry may find the service left by a dead wrapper. A confirmed
            # absent service needs neither a stop nor a reset of failed state.
            if not _unit_is_absent(_unit_snapshot(unit) or {}):
                scratch_owner.unit = unit
                error = scratch_owner.release_unit()
                if error is not None:
                    log_path.write_text(f"could not stop previous unit {unit}\n")
                    return refused(scratch_error=error)
    if launch.get("source_error"):
        log_path.write_text(
            f"could not check out the source snapshot: {launch['source_error']}\n"
        )
        return refused()
    if not Path(launch["working_directory"]).is_dir():
        log_path.write_text(
            f"working directory is gone: {launch['working_directory']}\n"
        )
        return refused()
    cached = bool(launch.get("source_snapshot")) or (
        launch.get("tree_receipt") is not None
        and launch.get("environment_receipt") is not None
    )
    start_git = git_observation(Path(launch["working_directory"])) if cached else None
    created_record = artifacts.root_for(declared_log_path) / "scratch-created.json"
    if (
        unit is not None
        and launch["attempt"] > 1
        and _created_here(created_record, scratch_dir)
    ):
        # An earlier attempt of this job made exactly this directory, and that
        # attempt's unit has just been stopped above: the scratch dies with it.
        if (error := remove_scratch(scratch_dir)) is not None:
            log_path.write_text(
                f"could not remove the earlier attempt's scratch: {error}\n"
            )
            return refused()
    if os.environ.get("PUEUE_ID"):
        sweep_ended_scratch()
    try:
        scratch_dir.parent.mkdir(parents=True, exist_ok=True)
        # Existing material has not been created by this attempt. Never
        # adopt it, follow its link, or later remove it as owned scratch.
        scratch_dir.mkdir(mode=0o700)
        scratch_owner.path = scratch_dir
        scratch_owner.created = True
        # Evidence a later attempt needs before reclaiming this directory
        # if this wrapper dies without removing it.
        created = scratch_dir.lstat()
        atomic_publish(
            created_record,
            json.dumps(
                {"path": str(scratch_dir), "dev": created.st_dev, "ino": created.st_ino}
            ).encode(),
            fsync=True,
            mode=0o600,
        )
    except OSError as error:
        log_path.write_text(f"could not create the scratch directory: {error}\n")
        return refused()

    # Pass the queue identity to the command so nested calls know they are workers.
    environment = dict(launch["environment"])
    # Secret values join the child's environment only; the launch input and
    # every identity computed from it keep their names alone.
    secrets, lost_secrets = secret_environment(Path(launch_input), launch)
    environment.update(secrets)
    # This attempt supplies its own identity rather than inheriting a parent job.
    for field in (
        "JOB_ID",
        "CORRELATION_ID",
        "PROJECT_ID",
        "OPERATION",
        "CHECKOUT_ID",
        "CHECKOUT_HEAD",
    ):
        environment.pop(f"AGENTCTL_{field}", None)
    environment.update(
        {
            "DEVKIT_JOB_RUNNER": "agentctl",
            "DEVKIT_JOB_ID": str(launch["job_id"]),
            "AGENTCTL_CORRELATION_ID": str(launch["job_id"]),
            "AGENTCTL_JOB_ID": str(launch["job_id"]),
            "AGENTCTL_PROJECT_ID": str(launch["project_id"]),
            "AGENTCTL_OPERATION": str(launch["operation"]),
            "AGENTCTL_QUEUE_WORKER": "1",
        }
    )
    root = launch.get("project_root")
    checkout_path, _ = _git_probe(
        Path(launch["working_directory"]), "rev-parse", "--show-toplevel"
    )
    if isinstance(root, str) and root and checkout_path:
        path = Path(checkout_path).resolve()
        environment["AGENTCTL_CHECKOUT_ID"] = (
            "default"
            if path == Path(root).resolve()
            else "worktree-" + hashlib.sha256(str(path).encode()).hexdigest()[:16]
        )
    head = (
        start_git.get("head")
        if start_git is not None
        else _git_probe(Path(launch["working_directory"]), "rev-parse", "HEAD")[0]
    )
    if isinstance(head, str) and head:
        environment["AGENTCTL_CHECKOUT_HEAD"] = head
    environment["AGENTCTL_SCRATCH"] = str(scratch_dir)
    config = load_config()
    private = (launch["project_id"], launch["operation"]) in config.test_tmpfs
    environment["DEVKIT_SCRATCH"] = "/dev/shm" if private else str(scratch_dir)
    environment["TMPDIR"] = str(scratch_dir)
    assignment_dir = (
        assignments.directory_in(artifacts.root_for(declared_log_path))
        if launch.get("assignments")
        else None
    )
    if assignment_dir is not None:
        try:
            assignments.prepare(assignment_dir, launch["assignments"])
        except OSError as error:
            log_path.write_text(f"could not prepare the assignment record: {error}\n")
            return refused(scratch_error=scratch_owner.cleanup())
        environment[assignments.ENVIRONMENT_VARIABLE] = str(assignment_dir)
    if launch.get("artifact") and launch.get("source_snapshot"):
        environment["AGENTCTL_BUILD_TREE"] = launch["source_snapshot"]["tree"]
        environment["AGENTCTL_BUILD_DIRECTORY"] = str(log_path.parent)
    argv = list(launch["argv"])
    executable = shutil.which(argv[0], path=environment.get("PATH", os.defpath))
    properties: dict[str, str] = {}
    # Both files are appended to, by this process and by systemd alike, so
    # neither writer overwrites what the other put there.
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    # The attempt directory is new; admission may already have logged here.
    log_path.touch()
    stdout_path.touch()

    def announce(text: str) -> None:
        log.write(text.encode())
        log.flush()

    admission_start = admission.start
    role, bounds = admission.role, admission.bounds
    constraints = launch.get("unit_properties", ())
    if role != exclusion.INDEPENDENT:
        launch = {
            **launch,
            "unit_properties": [
                v
                for v in launch.get("unit_properties", ())
                if v.partition("=")[0]
                not in {"MemoryHigh", "MemoryMax", "MemorySwapMax"}
            ],
        }
    if bounds:
        launch = {**launch, "timeout_seconds": bounds.deadline}
    retry = False
    started = None
    if role == exclusion.YIELDS:
        environment[exclusion.SHARE_VARIABLE] = "1"
    with (
        open(log_path, "ab") as log,
        open(stdout_path, "ab") as stdout,
    ):
        admitted = admission.admitted
        if lost_secrets:
            log.write(
                "secret environment no longer held (runtime directory was "
                f"reset): {', '.join(lost_secrets)}\n".encode()
            )
            log.flush()
        # A measurement and the pools that yield exclude each other (exclusion).
        if admitted and pool in config.disposable_pools:
            admitted = exclusion.wait_for_recovery(
                cancelled=lambda: _marker_targets(marker, launch["attempt"]),
                announce=announce,
            )
        if not admitted or _marker_targets(marker, launch["attempt"]):
            outcome, status = Outcome.CANCELLED, CANCELLED_EXIT_CODE
        else:
            if executable is None:
                log.write(
                    f"could not start the command: {argv[0]} not found\n".encode()
                )
                return refused(scratch_error=scratch_owner.cleanup())
            argv[0] = executable
            append_event(spool_path, {**event, "phase": "started"})
            started = time.monotonic()
            admission_seconds = started - admission_start
            try:
                if unit is None or pool is None:
                    outcome, status = _run_bare(argv, launch, environment, stdout, log)
                else:
                    while True:
                        command = _service_command(
                            launch,
                            unit=unit,
                            pool=pool,
                            memory_properties=bounds.properties(retry, constraints)
                            if bounds
                            else (),
                            description=unit_description(
                                daemon,
                                pool,
                                str(event["task_id"])
                                if event["task_id"] is not None
                                else launch_input,
                            ),
                            argv=argv,
                            environment=environment,
                            stdout=stdout_path,
                            log_path=log_path,
                        )
                        # Acceptance can precede a lost startup acknowledgement.
                        scratch_owner.unit = unit
                        client = _start_service(
                            command,
                            marker,
                            launch["attempt"],
                            log,
                        )
                        if client is None:
                            outcome, status = Outcome.CANCELLED, CANCELLED_EXIT_CODE
                        else:
                            return_code = client.returncode
                            if return_code == 0:
                                properties = _wait_for_unit(unit)
                            else:
                                properties = _unit_snapshot(unit)
                                if (
                                    properties is None
                                    or not properties.get("LoadState")
                                    or (
                                        properties.get("LoadState") == "loaded"
                                        and not _unit_is_terminal(properties)
                                    )
                                ):
                                    # An acknowledgement can be lost after acceptance.
                                    # Observe that unit; never resubmit its payload.
                                    properties = _wait_for_unit(unit)
                            outcome, status = _classify(
                                _marker_targets(marker, launch["attempt"]),
                                properties,
                            )
                            # Capture terminal status before releasing this unit.
                            # Stop also ends retained verifier descendants.
                            release_error = scratch_owner.release_unit()
                            if release_error is not None:
                                log.write(
                                    f"could not stop {unit}: {release_error}\n".encode()
                                )
                                outcome, status = (
                                    Outcome.VANISHED,
                                    VANISHED_EXIT_CODE,
                                )
                            elif outcome is Outcome.VANISHED:
                                log.write(
                                    f"unit {unit} vanished (rc {return_code}): systemd no "
                                    "longer knows it, as after a stop from outside the job\n".encode()
                                )
                            elif (
                                outcome is Outcome.FAILED
                                and properties
                                and _stopped_from_outside(properties)
                            ):
                                log.write(
                                    f"failed: unit {unit} was {STOPPED_FROM_OUTSIDE}\n".encode()
                                )
                        if (
                            not bounds
                            or retry
                            or bounds.retry_maximum <= bounds.maximum
                            or outcome != Outcome.OUT_OF_MEMORY
                            or not properties
                            or not resources.hit_bound(properties, bounds)
                        ):
                            break
                        retry = True
                        first_peak = int(properties["MemoryPeak"])
                        announce(
                            f"memory bound {bounds.maximum} MiB reached, retrying once at {bounds.retry_maximum} MiB\n"
                        )
                        # ExecStopPost removes scratch on OOM. Recreate only our
                        # own directory and refresh its inode for crash recovery.
                        if not scratch_dir.exists():
                            scratch_dir.mkdir(mode=0o700)
                            created = scratch_dir.lstat()
                            atomic_publish(
                                created_record,
                                json.dumps(
                                    {
                                        "path": str(scratch_dir),
                                        "dev": created.st_dev,
                                        "ino": created.st_ino,
                                    }
                                ).encode(),
                                fsync=True,
                                mode=0o600,
                            )
                        if stdout_path != log_path:
                            stdout_path.write_bytes(b"")
                        started = time.monotonic()
            except OSError as error:
                action = "control" if scratch_owner.unit is not None else "start"
                log.write(f"could not {action} the command: {error}\n".encode())
                return refused(scratch_error=scratch_owner.cleanup())
            if outcome is Outcome.OUT_OF_MEMORY:
                log.write(b"killed: out of memory (docs/resource-control.md)\n")
            if outcome is Outcome.TIMEOUT:
                message = (
                    f"timed out after {launch['timeout_seconds']} seconds\n"
                    if unit is None or pool is None
                    else "unit runtime deadline expired\n"
                )
                log.write(message.encode())
    with (_attempt_root_for_marker(marker) / ".allocation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if _marker_targets(marker, launch["attempt"]):
            marker.unlink(missing_ok=True)
        fcntl.flock(lock, fcntl.LOCK_UN)
    _mask_logs((log_path, stdout_path), secret_values(secrets))

    # The unit has been stopped and released above, so no process of this
    # job can still record a result: the reconciliation is final for this
    # attempt.
    reconciliation: dict[str, Any] | None = None
    if assignment_dir is not None:
        try:
            reconciliation = assignments.reconcile(assignment_dir)
        except assignments.AssignmentError as error:
            # Without its declaration nothing can be counted done.
            reconciliation = {
                "directory": str(assignment_dir),
                "expected": len(launch["assignments"]),
                "done": [],
                "failed": {},
                "missing": list(launch["assignments"]),
                "error": str(error),
            }
    if reconciliation is not None:
        unfinished = len(reconciliation["missing"]) + len(reconciliation["failed"])
        if unfinished and outcome is Outcome.SUCCESS:
            outcome, status = Outcome.INCOMPLETE, INCOMPLETE_EXIT_CODE
        if unfinished:
            with open(log_path, "ab") as log:
                log.write(
                    f"assignments: {len(reconciliation['done'])} done, "
                    f"{len(reconciliation['failed'])} failed, "
                    f"{len(reconciliation['missing'])} missing of "
                    f"{reconciliation['expected']}\n".encode()
                )

    record: dict[str, Any] = {
        "attempt": launch["attempt"],
        "outcome": outcome.value,
        "exit_code": status,
        "unit": unit,
        "pool": pool,
        "systemd_result": properties.get("Result") if properties is not None else None,
    }
    if started is not None:
        record["duration_seconds"] = round(time.monotonic() - started, 6)
    else:
        admission_seconds = time.monotonic() - admission_start
    record["admission_seconds"] = round(admission_seconds, 6)
    if bounds:
        record["resources"] = {**vars(bounds), "retried": retry}
        if retry:
            record["resources"].update(
                first_peak_bytes=first_peak, retry_maximum=bounds.retry_maximum
            )
    if outcome is Outcome.FAILED and properties and _stopped_from_outside(properties):
        record["reason"] = STOPPED_FROM_OUTSIDE
    if reconciliation is not None:
        record["assignments"] = reconciliation
    peak = (properties or {}).get("MemoryPeak", "")
    if peak.isdigit():
        # Page cache included, as the kernel counts it: what this run's unit
        # held at most.
        record["memory_peak_mib"] = int(peak) // (1024 * 1024)
    if start_git is not None:
        end_git = git_observation(Path(launch["working_directory"]))
        record["execution_receipt"] = execution_receipt(
            start_git, end_git, snapshot=launch.get("source_snapshot")
        )
        record["execution_evidence"] = {
            "environment_identity": hashlib.sha256(
                json.dumps(launch.get("environment") or {}, sort_keys=True).encode()
            ).hexdigest(),
        }
    if outcome is Outcome.SUCCESS and launch.get("artifact") and result_path:
        if record.get("execution_receipt", {}).get("binding") != "snapshot":
            status = INCOMPLETE_EXIT_CODE
            record.update(
                outcome="incomplete", exit_code=status, reason="build tree changed"
            )
    request = artifacts.cancellation(declared_log_path, launch["attempt"])
    if request:
        record["cancellation"] = request
    cleanup_error = scratch_owner.cleanup()
    if cleanup_error is not None:
        record["scratch"] = {
            "path": str(scratch_dir),
            "cleanup_error": cleanup_error,
        }
    publish_outcome(record)
    return status


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=RUN_EXECUTABLE)
    parser.add_argument("launch_input")
    parsed = parser.parse_args(arguments)
    try:
        launch = read_input(Path(parsed.launch_input))
    except QueueInputError as error:
        print(str(error), file=sys.stderr)
        return REFUSED_EXIT_CODE
    # The input stays for `pueue restart`: a retry re-executes this same
    # command line. The path travels on as written: a canceller reads that
    # same string out of the task's command to name the unit this run creates.
    return run(launch, launch_input=parsed.launch_input)


if __name__ == "__main__":  # pragma: no cover - console entry point
    raise SystemExit(main())
