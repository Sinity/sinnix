"""Shared fakes: an in-memory pueue and a Beads reader over fixture beads.

Tests drive job execution by mutating task state directly instead of
shelling out to a real pueued. The `live_pueue` fixture is the exception:
contracts that only a real daemon can settle run against a private one.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Sequence

import pytest
from agentctl import pueue as pueue_module
from agentctl.config import Config
from agentctl.pueue import PueueError, PueueGroupError, PueueTimeout, Status, Task
from sinnix_lib.secrets import env_name_is_secret

# What a test's child process may inherit: the variables a child needs to run
# here and the fixtures' own settings. Anything else in the caller's
# environment, notably credentials, never reaches a child or its failure output.
CHILD_ENVIRONMENT = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "LANG",
        "LC_ALL",
        "LOCALE_ARCHIVE",
        "TZ",
        "TZDIR",
        "TMPDIR",
        "PYTHONPATH",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_RUNTIME_DIR",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "SSL_CERT_FILE",
        "NIX_SSL_CERT_FILE",
    }
)
CHILD_ENVIRONMENT_PREFIXES = (
    "AGENTCTL_",
    "SINNIX_",
    "GIT_",
    "PUEUE_",
    "CARGO_",
    "MEMORY_DOOR_",
)


def child_environment(**extra: str) -> dict[str, str]:
    """An allow-listed environment for a test's subprocess, plus `extra`."""
    inherited = {
        name: value
        for name, value in os.environ.items()
        if (name in CHILD_ENVIRONMENT or name.startswith(CHILD_ENVIRONMENT_PREFIXES))
        and not env_name_is_secret(name)
    }
    return {**inherited, **extra}


@pytest.fixture(autouse=True)
def _private_state(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep evidence receipts, from this process or a child, off the host's own."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))


@pytest.fixture(autouse=True)
def _private_measurement_lock(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep test wrappers, in process or spawned, off the host's measurement lock."""
    from agentctl import exclusion

    directory = tmp_path_factory.mktemp("measurement-lock")
    (directory / "fixture.json").write_text("{}")
    monkeypatch.setenv("AGENTCTL_CONFIG", str(directory / "fixture.json"))
    monkeypatch.setenv(exclusion.DIRECTORY_VARIABLE, str(directory))
    # The compile turn as well: this suite can itself run inside one.
    monkeypatch.setenv("MEMORY_DOOR_DIR", str(directory / "turn"))
    monkeypatch.delenv("AGENTCTL_TURN", raising=False)


@dataclass
class FakePueue:
    """An in-memory pueue daemon: enough surface for the launch route."""

    next_id: int = 1
    _tasks: dict[int, Task] = field(default_factory=dict)
    added: list[dict[str, Any]] = field(default_factory=list)
    killed: list[int] = field(default_factory=list)
    restarted: list[int] = field(default_factory=list)
    removed: list[int] = field(default_factory=list)
    resized: list[tuple[str, int, int]] = field(default_factory=list)
    waited: list[int] = field(default_factory=list)
    enqueued: list[int] = field(default_factory=list)
    started: list[int] = field(default_factory=list)
    _logs: dict[int, str] = field(default_factory=dict)
    _on_wait: dict[int, Callable[["FakePueue"], None]] = field(default_factory=dict)
    groups: dict[str, int] = field(
        # The groups the deployed pueued creates. A pool outside this set is
        # a configuration defect and the launch must refuse, exactly as it
        # does on the machine.
        default_factory=lambda: {
            "disposable": 1,
            "default": 1,
            "agent": 6,
            "interactive": 1,
            "normal": 1,
            "pytest": 1,
            "bulk": 1,
        }
    )
    paused: set[str] = field(default_factory=set)
    fail_add: bool = False
    fail_tasks: bool = False
    # Seconds a `wait` that never saw its task finish has consumed.
    clock: float = 0.0

    def add(
        self,
        *,
        group: str,
        label: str,
        command: Sequence[str],
        working_directory: Path,
        after: Sequence[int] = (),
        stashed: bool = False,
        priority: int = 0,
        path: str | None = None,
    ) -> int:
        if self.fail_add:
            raise PueueError("fixture pueue add failed")
        if group not in self.groups:
            raise PueueGroupError(group)
        task_id = self.next_id
        self.next_id += 1
        # An idle group starts a task with no dependencies at once; one queued
        # behind others waits for them, and a stashed one waits to be enqueued.
        status = "Stashed" if stashed else "Queued" if after else "Running"
        self._tasks[task_id] = Task(
            task_id=task_id,
            label=label,
            group=group,
            status=status,
            result=None,
            exit_code=None,
            path=str(working_directory),
            dependencies=tuple(after),
            command=" ".join(command),
            priority=priority or 0,
            enqueued_at=None if status == "Stashed" else "2026-09-03T08:00:00+00:00",
            started_at="2026-09-03T08:00:01+00:00" if status == "Running" else None,
        )
        self.added.append(
            {
                "task_id": task_id,
                "group": group,
                "label": label,
                "priority": priority,
                "command": tuple(command),
                "working_directory": working_directory,
                "after": tuple(after),
                "stashed": stashed,
                "path": path,
            }
        )
        return task_id

    def enqueue(self, task_id: int) -> None:
        task = self._tasks[task_id]
        if task.status == "Stashed":
            self._tasks[task_id] = replace(task, status="Queued")
        self.enqueued.append(task_id)

    def group_add(self, name: str, parallel: int) -> None:
        self.groups.setdefault(name, parallel)

    def set_parallel(self, group: str, parallel: int) -> None:
        self.resized.append((group, self.groups[group], parallel))
        self.groups[group] = parallel

    def tasks(self) -> dict[int, Task]:
        if self.fail_tasks:
            raise PueueError("fixture pueue status failed")
        return dict(self._tasks)

    def task(self, task_id: int) -> Task | None:
        return self._tasks.get(task_id)

    def tasks_by_ids(self, task_ids: Sequence[int]) -> dict[int, Task]:
        return {key: self._tasks[key] for key in task_ids if key in self._tasks}

    def status(self) -> Status:
        return Status(
            self.tasks(),
            {
                name: {
                    "status": "Paused" if name in self.paused else "Running",
                    "parallel_tasks": width,
                }
                for name, width in self.groups.items()
            },
        )

    def live(self) -> Status:
        queue = self.status()
        return Status(
            {
                task_id: task
                for task_id, task in queue.tasks.items()
                if not task.terminal
            },
            queue.groups,
        )

    def kill(self, task_id: int) -> None:
        task = self._tasks.get(task_id)
        # pueued kills a process; asked to kill a task that has none it fails
        # the request and leaves the task queued, to run later.
        if task is not None and task.started_at is None:
            raise PueueError(f"The command failed for tasks: {task_id}")
        self.killed.append(task_id)
        if task is not None and not task.terminal:
            self._tasks[task_id] = replace(
                task, status="Done", result="Killed", exit_code=None
            )

    def restart(self, task_id: int) -> None:
        self.restarted.append(task_id)
        task = self._tasks[task_id]
        self._tasks[task_id] = replace(
            task,
            status="Queued",
            result=None,
            exit_code=None,
            started_at=None,
            ended_at=None,
        )

    def reset_state(self) -> None:
        """pueued restarted without its state file: no tasks, ids from one again.

        Every id a manifest recorded then names nothing, or the next task the
        daemon hands that id to. Groups survive: `pools apply` writes them
        into the running daemon, which is a different loss.
        """
        self._tasks.clear()
        self.next_id = 1

    def remove(self, task_ids: Sequence[int]) -> None:
        for task_id in task_ids:
            self._tasks.pop(task_id, None)
        self.removed.extend(task_ids)

    def wait(self, task_id: int, *, timeout_seconds: float) -> Task:
        """The registered transition runs, else the whole timeout elapses.

        A caller slices its wait, so a task left unfinished here is waited
        for again: a test whose task never finishes keeps it `Running`, where
        one slice covers the whole deadline.
        """
        self.waited.append(task_id)
        transition = self._on_wait.pop(task_id, None)
        if transition is not None:
            transition(self)
        task = self._tasks.get(task_id)
        if task is None or not task.terminal:
            self.clock += timeout_seconds
            raise PueueTimeout(f"fixture task {task_id} did not finish in time")
        return task

    def switch(self, first: int, second: int) -> None:
        """`pueue switch`: two queued tasks exchange their ids, as 4.0.4 does.

        The daemon refuses any other state, so a test cannot move a task the
        real queue would have left where it was.
        """
        one, other = self._tasks[first], self._tasks[second]
        if not {one.status, other.status} <= {"Queued", "Stashed"}:
            raise PueueError("Tasks have to be either queued or stashed.")
        self._tasks[first] = replace(other, task_id=first)
        self._tasks[second] = replace(one, task_id=second)

    def finish_when_waited(
        self, task_id: int, transition: Callable[["FakePueue"], None]
    ) -> None:
        self._on_wait[task_id] = transition

    def groups_status(self) -> dict[str, str]:
        return {
            name: "Paused" if name in self.paused else "Running" for name in self.groups
        }

    def pause(self, group: str) -> None:
        self.paused.add(group)

    def resume(self, group: str) -> None:
        self.paused.discard(group)

    def running(self, task_id: int) -> None:
        self._set(task_id, status="Running")

    def queue(self, task_id: int) -> None:
        self._set(task_id, status="Queued", started_at=None)

    def succeed(self, task_id: int, *, exit_code: int = 0) -> None:
        self._set(
            task_id,
            status="Done",
            result="Success",
            exit_code=exit_code,
            ended_at=datetime.now(UTC).isoformat(),
        )

    def fail(self, task_id: int, *, exit_code: int) -> None:
        self._set(
            task_id,
            status="Done",
            result="Failed",
            exit_code=exit_code,
            ended_at=datetime.now(UTC).isoformat(),
        )

    def dependency_fail(self, task_id: int) -> None:
        self._set(task_id, status="Done", result="DependencyFailed")

    def fail_to_spawn(self, task_id: int) -> None:
        self._set(task_id, status="Done", result="FailedToSpawn")

    def kill_directly(self, task_id: int) -> None:
        self._set(task_id, status="Done", result="Killed")

    def set_log(self, task_id: int, output: str) -> None:
        self._logs[task_id] = output

    def log(self, task_id: int) -> str:
        return self._logs.get(task_id, "")

    def _set(self, task_id: int, **fields: Any) -> None:
        self._tasks[task_id] = replace(self._tasks[task_id], **fields)


@pytest.fixture
def live_pueue(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A private pueued: the adapter's parsing proven against the real daemon.

    The runtime directory is overridden so this daemon never touches the
    operator's socket or pid file. Only socket files use a short private /tmp
    directory because managed scratch can exceed the Unix socket path limit.
    """
    root = Path(tempfile.mkdtemp(prefix="pq", dir=tempfile.gettempdir()))
    runtime = None
    daemon = None
    try:
        # Only socket/pid files use tmpfs. State and output stay in managed scratch.
        runtime = Path(tempfile.mkdtemp(prefix="pqr", dir="/tmp"))
        home = root / "h"
        (home / ".config" / "pueue").mkdir(parents=True)
        (home / ".config" / "pueue" / "pueue.yml").write_text(
            "shared:\n"
            f"  pueue_directory: {root / 'd'}\n"
            f"  runtime_directory: {runtime}\n"
            "  use_unix_socket: true\n"
            "daemon:\n"
            "  default_parallel_tasks: 2\n"
        )
        (root / "d").mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
        monkeypatch.delenv("PUEUE_CONFIG_PATH", raising=False)
        monkeypatch.delenv("PUEUE_PROFILE", raising=False)
        environment = {"HOME": str(home), "PATH": os.environ["PATH"]}
        # Every call below must reach this daemon and no other. A config or runtime
        # directory inherited from the invoking user resolves to the operator's
        # live socket, where `shutdown` stops the machine's real queue.
        resolved = subprocess.run(
            ["pueue", "status", "--json"],
            env=environment,
            capture_output=True,
            text=True,
        )
        assert resolved.returncode != 0, (
            "a daemon answered before this fixture started one: the environment "
            "still points at someone else's pueued"
        )
        # Own the foreground process. Shutdown acknowledges the request before
        # its final state write, so removing the directory must wait for exit.
        with open(root / "daemon.log", "w") as daemon_log:
            daemon = subprocess.Popen(
                ["pueued"],
                env=environment,
                stdout=daemon_log,
                stderr=subprocess.STDOUT,
            )
        deadline = time.monotonic() + 30
        while True:
            probe = subprocess.run(
                ["pueue", "status", "--json"], env=environment, capture_output=True
            )
            if probe.returncode == 0:
                break
            if daemon.poll() is not None or time.monotonic() > deadline:
                raise AssertionError(f"pueued did not start: {probe.stderr!r}")
            time.sleep(0.1)
        yield str(home)
    finally:
        try:
            if daemon is not None and daemon.poll() is None:
                try:
                    subprocess.run(
                        ["pueue", "shutdown"],
                        env=environment,
                        capture_output=True,
                        timeout=30,
                        check=True,
                    )
                    daemon.wait(timeout=30)
                finally:
                    if daemon.poll() is None:
                        daemon.kill()
                        daemon.wait()
        finally:
            try:
                shutil.rmtree(root)
            finally:
                if runtime is not None:
                    shutil.rmtree(runtime)


@pytest.fixture
def fake_pueue(monkeypatch: pytest.MonkeyPatch) -> FakePueue:
    fake = FakePueue()
    for name in (
        "add",
        "tasks",
        "status",
        "task",
        "tasks_by_ids",
        "live",
        "kill",
        "restart",
        "remove",
        "wait",
        "groups_status",
        "enqueue",
        "group_add",
        "set_parallel",
        "pause",
        "resume",
        "log",
    ):
        monkeypatch.setattr(pueue_module, name, getattr(fake, name))
    monkeypatch.setattr(pueue_module, "wait_for_completion", fake.wait)
    monkeypatch.setattr(pueue_module, "groups", lambda: dict(fake.groups))
    return fake


@pytest.fixture(autouse=True)
def secret_env_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where this test's secret launch environment values are held."""
    directory = tmp_path / "secret-env"
    monkeypatch.setenv("AGENTCTL_SECRET_ENV_DIR", str(directory))
    return directory


@pytest.fixture(autouse=True)
def scratch_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Where this test's jobs own their scratch; never the host's roots."""
    roots = {"nvme": tmp_path / "nvme"}
    monkeypatch.setenv("AGENTCTL_NVME_SCRATCH_ROOT", str(roots["nvme"]))
    return roots


@pytest.fixture(autouse=True)
def _no_inherited_queue_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite must not inherit the group of a pueue task that runs it.

    `PUEUE_GROUP` is what the wrapper containerises by, so a suite run from
    inside a queued task would otherwise scope every fixture launch for real.
    """
    monkeypatch.delenv("PUEUE_GROUP", raising=False)
    monkeypatch.delenv("PUEUE_ID", raising=False)


@pytest.fixture(autouse=True)
def _no_inherited_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the test caller independent of its enclosing job."""
    monkeypatch.delenv("AGENTCTL_PRINCIPAL", raising=False)
    # A suite run as a yielding job must not mark its fixture launches.
    monkeypatch.delenv("AGENTCTL_MEASURE_SHARE", raising=False)
    # The agent session running this suite must not appear as a job's caller.
    for variable in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture
def recording_systemctl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], list[list[str]]]:
    """A systemctl on PATH recording its argv; returns a reader for the calls.

    The reap's real argv is the contract, so this replaces the executable rather
    than the function that runs it.
    """
    directory = tmp_path / "systemctl-bin"
    directory.mkdir(exist_ok=True)
    ledger = directory / "calls"
    script = directory / "systemctl"
    # systemd refuses to stop a unit that was never created; a fake that
    # reported success would hide a reap that reached nothing.
    script.write_text(
        f'#!/bin/sh\nprintf "systemctl %s\\n" "$*" >> {ledger}\n'
        'case "$*" in *show*) echo "LoadState=not-found" ;; *stop*) exit 1 ;; *is-active*) exit 3 ;; esac\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{directory}{os.pathsep}{os.environ['PATH']}")

    def calls() -> list[list[str]]:
        if not ledger.exists():
            return []
        return [line.split() for line in ledger.read_text().splitlines()]

    return calls


DESCRIPTOR = """schema = 1

[project]
id = "fixture"
display_name = "Fixture"
root_markers = ["marker"]

[environment]
kind = "plain"
command = ["env"]
inherit = ["PATH"]

[workspace]
root = "{worktrees}"
default_base = "origin/master"
[operations.check]
description = "Fixture check"
exec = ["true"]
result = "exit"

[operations.verify_quick]
description = "Fixture quick verification"
exec = ["fixture-verify-quick"]
result = "exit"

[operations.verify]
description = "Fixture typed verification"
exec = ["fixture-verify"]
result = "json"

[operations.nightly]
description = "Fixture nightly corpus"
exec = ["fixture-nightly"]
"""


def write_project(root: Path, *, worktrees: Path | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "marker").write_text("")
    (root / ".agentctl").mkdir(exist_ok=True)
    (root / ".agentctl" / "project.toml").write_text(
        DESCRIPTOR.format(worktrees=worktrees or root.parent / "worktrees")
    )
    return root


@pytest.fixture
def project_root(tmp_path: Path) -> Path:
    return write_project(tmp_path / "fixture")


@pytest.fixture
def config(tmp_path: Path, project_root: Path) -> Config:
    return Config(
        project_roots=(project_root,),
        event_spool=tmp_path / "events.jsonl",
        state_dir=tmp_path / "state",
        agentctl_executable="/fixture/agentctl",
    )


def read_launch(config: Config, task: Task) -> dict[str, Any]:
    """The launch input a fake task's command names."""
    _, _, path = task.command.partition(" ")
    return json.loads(Path(path).read_text())


def launched_environment(config: Config, task: Task) -> dict[str, str]:
    """The environment the task's command receives: the input plus held secrets."""
    from agentctl.launch_input import secret_environment

    _, _, path = task.command.partition(" ")
    value = read_launch(config, task)
    return {**value["environment"], **secret_environment(Path(path), value)[0]}


def begin_attempt(config: Config, reference: str) -> None:
    """Allocate attempt 1 for a job, so its ``<ref>.log|outcome|result`` aliases
    point into ``<ref>.attempts/1`` and fixture writes land where agentctl reads."""
    from agentctl import artifacts

    config.jobs_dir.mkdir(parents=True, exist_ok=True)
    artifacts.begin(
        {
            "log_path": str(config.jobs_dir / f"{reference}.log"),
            "result_path": str(config.jobs_dir / f"{reference}.result"),
        },
        "fixture-input",
    )
