"""Job creation, cancellation, retry and queue cleanup.

Pueue and systemd own execution state; artifacts owns invocation storage.
Job reads belong to job_queries.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import pwd
import re
import sys
import time
import uuid
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from itertools import batched
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from sinnix_lib.atomic import atomic_publish

from . import (
    artifacts,
    exclusion,
    gitcmd,
    job_queries,
    pueue,
    retention,
    snapshots,
    turn,
)
from .config import Config, operation_pool, turn_memory
from .launch_input import (
    QueueInputError,
    invocation_unit_limits,
    scratch_path,
    write_input,
)
from .limits import CALL_TIMEOUT_SECONDS, SHORT_ID
from .projects import (
    ProjectAdapter,
    ProjectConfigError,
    ProjectOperation,
    load_project_adapter,
)
from .pueue import PueueError, PueueGroupError, PueueTimeout, Task
from .run import cancel_marker_for, stop_unit

# Give the wrapper time to save output after its unit stops.
CANCEL_FINISH_SECONDS = 15.0
# Bound the number of allocation locks held and the size of each native request.
CLEAN_BATCH_SIZE = 128


class EnqueueUncertain(job_queries.JobError):
    """Pueue may have accepted a launch whose acknowledgement was lost."""

    def __init__(self, job_id: str, error: PueueError) -> None:
        self.job_id = job_id
        self.error = error
        super().__init__(f"pueue acceptance is unknown for launch {job_id}: {error}")


def label_for(project_id: str, operation: str) -> str:
    return f"{project_id}:{operation}"


def _new_job_id(label: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-") or "job"
    return f"{safe}-{uuid.uuid4().hex[:SHORT_ID]}"


def _git(path: Path, *arguments: str) -> str:
    return gitcmd.git(path, *arguments, error=job_queries.JobError)


def _tree_receipt(path: Path) -> dict[str, Any]:
    head = _git(path, "rev-parse", "HEAD")
    tree = _git(path, "rev-parse", "HEAD^{tree}")
    dirty = bool(_git(path, "status", "--porcelain=v1", "--untracked-files=all"))
    return {"head": head, "tree": tree, "dirty": dirty}


def _environment_receipt(
    project: ProjectAdapter,
    operation: ProjectOperation,
    environment: Mapping[str, str],
    extra_argv: Sequence[str],
    unit_limits: Mapping[str, int],
) -> dict[str, str]:
    payload = {
        "descriptor": project.digest,
        "kind": project.environment.kind,
        "command": list(project.environment.command),
        "cache_inputs": list(project.environment.cache_inputs),
        "operation": operation.name,
        "argv": [*operation.command, *extra_argv],
        "environment": sorted(environment.items()),
    }
    if unset := project.environment.unit_unset:
        # A result from before the runner applied these names may have used
        # values from the service manager that do not appear in the map.
        payload["unset_environment"] = list(unset)
    if unit_limits:
        payload["unit_limits"] = unit_limits
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return {"digest": "sha256:" + hashlib.sha256(encoded).hexdigest()}


def _same_tree(recorded: object, requested: Mapping[str, Any]) -> bool:
    return (
        isinstance(recorded, Mapping)
        and recorded.get("dirty") is False
        and requested.get("dirty") is False
        and isinstance(recorded.get("tree"), str)
        and recorded.get("tree") == requested.get("tree")
    )


def _matching_job(
    config: Config,
    project: ProjectAdapter,
    operation: ProjectOperation,
    tree_receipt: Mapping[str, Any],
    environment_receipt: Mapping[str, str],
) -> dict[str, Any] | None:
    # The key is the content tree, not the checkout or the commit: another
    # worktree, or another commit with the same tree, builds the same thing.
    label = label_for(project.project_id, operation.name)
    queued = pueue.tasks().values()
    for task in sorted(queued, key=lambda item: item.task_id):
        if task.label != label:
            continue
        launch_input = job_queries.read_launch_input(config, task)
        if launch_input is None:
            continue
        if not _same_tree(
            launch_input.get("tree_receipt"), tree_receipt
        ) or launch_input.get("environment_receipt") != dict(environment_receipt):
            continue
        if not task.terminal:
            return _cached_job(job_queries.job_detail(config, task), launch_input)
        if cached := successful_cached_attempt(
            config, task, tree_receipt, environment_receipt
        ):
            return cached
    queued_jobs = {job_queries.job_id_of(task) for task in queued}
    return _retained_match(
        config, label, tree_receipt, environment_receipt, queued_jobs
    )


def _cached_job(
    view: Mapping[str, Any], launch_input: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        **view,
        "reused": True,
        **{
            key: launch_input[key]
            for key in ("tree_receipt", "environment_receipt")
            if key in launch_input
        },
    }


def _result_key_path(
    config: Config,
    label: str,
    tree_receipt: Mapping[str, Any],
    environment_receipt: Mapping[str, str],
) -> Path:
    key = json.dumps(
        [label, tree_receipt.get("tree"), environment_receipt.get("digest")]
    ).encode()
    return config.state_dir / "results" / hashlib.sha256(key).hexdigest()


def _record_result_key(
    config: Config,
    label: str,
    tree_receipt: Mapping[str, Any],
    environment_receipt: Mapping[str, str],
    job_id: str,
) -> None:
    """Point the request key at its newest job, so a later identical request
    finds the job after its queue entry is cleaned."""
    path = _result_key_path(config, label, tree_receipt, environment_receipt)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_publish(path, job_id.encode(), fsync=False, mode=0o600)


def _retained_match(
    config: Config,
    label: str,
    tree_receipt: Mapping[str, Any],
    environment_receipt: Mapping[str, str],
    queued_jobs: set[str | None],
) -> dict[str, Any] | None:
    path = _result_key_path(config, label, tree_receipt, environment_receipt)
    raw = job_queries.read_bounded(path, 256)
    job_id = raw.decode("ascii", errors="replace").strip() if raw else ""
    if not job_queries.JOB_ID.fullmatch(job_id) or job_id in queued_jobs:
        return None
    try:
        task = job_queries.read_task(config, -1, job_id)
    except job_queries.JobError:
        return None
    if task.label != label:
        return None
    return successful_cached_attempt(config, task, tree_receipt, environment_receipt)


def successful_cached_attempt(
    config: Config,
    task: Task,
    tree_receipt: Mapping[str, Any],
    environment_receipt: Mapping[str, str] | None,
) -> dict[str, Any] | None:
    """Resolve a successful task only when its pinned execution matches its key.

    The enqueue-time tree and environment describe what was requested. The
    attempt receipt describes what the wrapper observed around execution; both
    must agree before a terminal task can satisfy a cached request. A job whose
    queue entry was cleaned is judged by its retained outcome alone.
    """
    launch_path = job_queries.launch_input_path(task)
    launch_input = job_queries.read_launch_input(config, task)
    if (
        launch_path is None
        or launch_input is None
        or (
            environment_receipt is not None
            and (
                not _same_tree(launch_input.get("tree_receipt"), tree_receipt)
                or launch_input.get("environment_receipt") != dict(environment_receipt)
            )
        )
    ):
        return None
    view = job_queries.job_detail(config, task)
    if view["phase"] != "succeeded" or view["attempt"] < 1:
        return None
    outcome = view.get("outcome", {})
    number = view["attempt"]
    if outcome.get("attempt") != number or outcome.get("outcome") != "success":
        return None
    # The cache additionally requires evidence tying this exact execution to
    # the requested launch input, environment and clean tree.
    metadata = artifacts.attempt_metadata(
        Path(view["artifacts"]["outcome"]).parent, number
    )
    if metadata is None or metadata.get("launch_input") != str(launch_path):
        return None
    expected_environment = hashlib.sha256(
        json.dumps(launch_input.get("environment") or {}, sort_keys=True).encode()
    ).hexdigest()
    execution = outcome.get("execution_receipt")
    evidence = outcome.get("execution_evidence")
    if (
        not isinstance(execution, Mapping)
        or execution.get("binding") not in {"unchanged_endpoints", "snapshot"}
        or not isinstance(evidence, Mapping)
        or evidence.get("environment_identity") != expected_environment
    ):
        return None
    if all(
        isinstance(observation, Mapping)
        and observation.get("status") == "observed"
        and observation.get("tree") == tree_receipt.get("tree")
        and observation.get("dirty") is False
        for observation in (execution.get("start"), execution.get("end"))
    ):
        return _cached_job(view, launch_input)
    return None


def enqueue(
    config: Config,
    *,
    project: ProjectAdapter,
    operation: str,
    label: str,
    group: str,
    argv: Sequence[str],
    working_directory: Path,
    timeout_seconds: int,
    result_kind: str,
    environment: Mapping[str, str],
    kind: str = "declared-operation",
    scratch: str = "nvme",
    artifact: str | None = None,
    after: Sequence[int] = (),
    stashed: bool = False,
    unit_properties: Sequence[str] = (),
    tree_receipt: Mapping[str, Any] | None = None,
    environment_receipt: Mapping[str, str] | None = None,
    source_snapshot: Mapping[str, Any] | None = None,
    binding: Mapping[str, Any] | None = None,
    job_id: str | None = None,
    before_enqueue: Callable[[str], None] | None = None,
    idempotency_key: str | None = None,
    request_digest: str | None = None,
    priority: int = 0,
    announce: bool = False,
    retry_after_reboot: bool = False,
    singleton: bool = False,
    assignments: Sequence[str] = (),
    turn_gib: float | None = None,
    turn_line: str | None = None,
) -> dict[str, Any]:
    """Write the launch input, add the pueue task, return the job view.

    ``announce`` records the checkout's commit, so a later caller of an
    announced operation can be told what this one activates.

    ``binding`` is what the caller ties the task to (the gateway's call
    identity); it is stored as written and read back on ``job get``. ``scratch`` names
    the tier of the job-owned directory the wrapper creates and removes; every
    job has one.
    """
    job_id = job_id or _new_job_id(label)
    if not job_queries.JOB_ID.fullmatch(job_id):
        raise job_queries.JobError(f"invalid job id: {job_id!r}")
    log_path = config.jobs_dir / f"{job_id}.log"
    environment = dict(environment)
    if config.config_path is not None:
        # A queued task may call agentctl again; without the config it would
        # read the default one and answer about another state directory.
        environment["AGENTCTL_CONFIG"] = str(config.config_path)
    launch: dict[str, Any] = {
        "job_id": job_id,
        "project_id": project.project_id,
        "project_root": str(project.root),
        "descriptor_path": str(project.descriptor),
        "operation": operation,
        "pool": group,
        "kind": kind,
        "label": label,
        "argv": list(argv),
        "environment": environment,
        "working_directory": str(working_directory),
        "timeout_seconds": timeout_seconds,
        "result_kind": result_kind,
        "log_path": str(log_path),
        "event_spool_path": str(config.event_spool),
        "enqueued_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if artifact:
        launch["artifact"] = artifact
    if caller := caller_from_environment():
        launch["caller"] = caller
    # Started from a job that holds the measurement share (exclusion.py).
    if os.environ.get(exclusion.SHARE_VARIABLE) == "1":
        launch["inside_measure_share"] = True
    # Recorded now, so a job queued by an older version keeps its behaviour.
    if turn_gib is not None:
        launch["turn_gib"] = turn_gib
        if turn_line is not None:
            launch["turn_line"] = turn_line
    # Started from inside a held turn (turn.py), whether or not this job takes
    # a turn: what it starts in its place must find the mark.
    if mark := os.environ.get(turn.VARIABLE):
        launch["inside_turn"] = mark
    if announce:
        launch["announce"] = True
        if (revision := _revision(working_directory)) is not None:
            launch["revision"] = revision
    if retry_after_reboot:
        launch["retry_after_reboot"] = True
    if singleton:
        launch["singleton"] = True
    if assignments:
        launch["assignments"] = list(assignments)
    if idempotency_key is not None:
        launch["idempotency_key"] = idempotency_key
        launch["request_digest"] = request_digest
    if unit_properties:
        launch["unit_properties"] = list(unit_properties)
    if unset := project.environment.unit_unset:
        launch["unset_environment"] = list(unset)
    if tree_receipt is not None:
        launch["tree_receipt"] = dict(tree_receipt)
    if environment_receipt is not None:
        launch["environment_receipt"] = dict(environment_receipt)
    if source_snapshot is not None:
        launch["source_snapshot"] = dict(source_snapshot)
    if binding:
        launch["binding"] = dict(binding)
    launch["scratch"] = {"kind": scratch, "path": str(scratch_path(scratch, job_id))}
    if result_kind != "exit":
        launch["result_path"] = str(config.jobs_dir / f"{job_id}.result")
    input_path = config.inputs_dir / f"{job_id}.json"
    prepare_started = time.monotonic()
    try:
        write_input(input_path, launch, submission=True)
    except QueueInputError as error:
        raise job_queries.JobError(str(error)) from error
    prepared = time.monotonic()
    if before_enqueue is not None:
        before_enqueue(job_id)
    queue_started = time.monotonic()
    try:
        task_id = pueue.add(
            group=group,
            label=label,
            command=(job_queries.QUEUE_RUN_EXECUTABLE, str(input_path)),
            working_directory=working_directory,
            after=after,
            stashed=stashed,
            priority=priority,
            path=pueue.queued_path(job_queries.QUEUE_RUN_EXECUTABLE),
        )
    except PueueGroupError:
        if not (idempotency_key is not None and after):
            input_path.unlink(missing_ok=True)
        raise
    except PueueError as error:
        raise EnqueueUncertain(job_id, error) from error
    queued = time.monotonic()
    _acknowledge_launch(config, input_path, task_id)
    acknowledged = time.monotonic()
    if acknowledged - prepare_started >= 5:
        logging.getLogger(__name__).warning(
            "Slow launch %s: input %.2fs, preparation %.2fs, queue %.2fs, acknowledgement %.2fs",
            job_id,
            prepared - prepare_started,
            queue_started - prepared,
            queued - queue_started,
            acknowledged - queued,
        )
    task = pueue.task(task_id)
    view = (
        job_queries.job_view(task)
        if task is not None
        else job_queries.get_job(task_id, config, job_id)
    )
    view.update(job_queries.launch_selection(launch))
    return view


def _revision(path: Path) -> dict[str, Any] | None:
    """The commit a checkout stands on, and whether it has uncommitted changes."""
    try:
        return {
            "commit": _git(path, "rev-parse", "HEAD"),
            "dirty": bool(
                _git(path, "status", "--porcelain=v1", "--untracked-files=no")
            ),
        }
    except job_queries.JobError:
        return None


def announced_jobs(config: Config) -> list[dict[str, Any]]:
    """Unfinished jobs of announced operations: who asked, since when, which commit.

    The queue already runs them one after another. This is what a caller is
    shown when it asks for another one.
    """
    rows = []
    for task in sorted(pueue.tasks().values(), key=lambda task: task.task_id):
        if task.terminal:
            continue
        document = job_queries.read_launch_input(config, task) or {}
        if document.get("announce") is not True:
            continue
        rows.append(
            {
                "task_id": task.task_id,
                "job_id": document.get("job_id"),
                "label": task.label,
                "phase": job_queries.phase_of(task),
                "since": task.started_at
                or document.get("enqueued_at")
                or task.enqueued_at,
                "caller": document.get("caller") or {},
                "revision": document.get("revision"),
                "working_directory": document.get("working_directory"),
            }
        )
    return rows


def announcement_line(row: Mapping[str, Any]) -> str:
    caller = row.get("caller") or {}
    who = (
        f"{caller.get('harness', 'agent')} session {str(caller['session'])[:8]}"
        if caller.get("session")
        else str(caller.get("principal") or "a caller that recorded no session")
    )
    if caller.get("bead"):
        who += f" (task {caller['bead']})"
    revision = row.get("revision") or {}
    commit = (
        f"commit {str(revision['commit'])[:9]}"
        + (" with uncommitted changes" if revision.get("dirty") else "")
        if revision.get("commit")
        else "commit not recorded"
    )
    return (
        f"{row['label']} #{row['task_id']} is {row['phase']} since {row.get('since')}, "
        f"for {who}, {commit}, in {row.get('working_directory')}"
    )


# The harness variables that name the agent session a job was started from.
CALLER_SESSION_VARIABLES = (
    ("claude", "CLAUDE_CODE_SESSION_ID"),
    ("codex", "CODEX_THREAD_ID"),
)


def _checks_landing(operation: str, arguments: Sequence[str]) -> bool:
    """Whether this is the landing queue's own check of a group's prefixes.

    After `gate_check` the queue starts this second compiling job as an `exec`
    of its own xtask (devkit, land/prefix.rs). It belongs to the same landing.
    """
    return (
        operation == "exec"
        and len(arguments) > 3
        and Path(arguments[0]).is_absolute()
        and Path(arguments[0]).name == "xtask"
        and list(arguments[1:3]) == ["land", "--prefixes"]
    )


def caller_from_environment(
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Who started this job, as far as the launching process can say.

    The operator view reads it to answer "for whom is this running": the agent
    session and routing principal.
    """
    environ = os.environ if environ is None else environ
    caller: dict[str, str] = {}
    for harness, variable in CALLER_SESSION_VARIABLES:
        if session := environ.get(variable, "").strip():
            caller["harness"] = harness
            caller["session"] = session[:128]
            break
    if principal := environ.get("AGENTCTL_PRINCIPAL", "").strip():
        caller["principal"] = principal[:128]
    return caller


def _idempotent_job_id(key: str) -> str:
    if not isinstance(key, str) or not key or len(key) > 4096:
        raise job_queries.JobError(
            "idempotency_key must be a nonempty string of at most 4096 characters"
        )
    return "request-" + hashlib.sha256(key.encode()).hexdigest()


def _retained_launch(path: Path) -> dict[str, Any] | None:
    raw = job_queries.read_bounded(path, job_queries.MAX_LAUNCH_INPUT_BYTES)
    if raw is None:
        if path.exists():
            raise job_queries.JobError(f"unreadable launch {path.stem}")
        return None
    try:
        document = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as error:
        raise job_queries.JobError(f"invalid launch {path.stem}") from error
    if not isinstance(document, dict):
        raise job_queries.JobError(f"invalid launch {path.stem}")
    return document


def _acknowledge_launch(config: Config, path: Path, task_id: int) -> dict[str, Any]:
    """Bind the accepted queue entry without overwriting a terminal observation."""
    log = config.jobs_dir / f"{path.stem}.log"
    root = artifacts.root_for(log)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / ".allocation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = _retained_launch(path)
        if (
            current is None
            or current.get("job_id") != path.stem
            or current.get("log_path") != str(log)
        ):
            raise job_queries.JobError(
                f"cannot acknowledge retained launch {path.stem}"
            )
        if "queue_task_id" not in current:
            current["queue_task_id"] = task_id
            write_input(path, current)
    return current


def lookup_operation_request(
    config: Config, idempotency_key: str, request_digest: str | None = None
) -> dict[str, Any] | None:
    """Reconcile the idempotency key against retained input and pueue; never submit.

    An input without a queue acknowledgement or execution evidence represents
    an uncertain submission. An absent queue row alone cannot prove rejection.
    """
    job_id = _idempotent_job_id(idempotency_key)
    path = config.inputs_dir / f"{job_id}.json"
    document = _retained_launch(path)
    if document is None:
        # A request answered long ago stays answered after retention.
        entry = retention.archived(config, job_id)
        launch_facts = (entry or {}).get("launch") or {}
        if launch_facts.get("idempotency_key") != idempotency_key:
            return None
        if (
            request_digest is not None
            and launch_facts.get("request_digest") != request_digest
        ):
            raise job_queries.JobError(
                f"idempotent launch identity mismatch for {job_id}"
            )
        return {**retention.archived_view(entry), "reused": True}
    if document.get("idempotency_key") != idempotency_key or (
        request_digest is not None and document.get("request_digest") != request_digest
    ):
        raise job_queries.JobError(f"idempotent launch identity mismatch for {job_id}")
    task_id = document.get("queue_task_id")
    if "queue_task_id" not in document:
        task = next(
            (
                entry
                for entry in pueue.tasks().values()
                if job_queries.job_id_of(entry) == job_id
            ),
            None,
        )
        if task is not None:
            task_id = task.task_id
            document = _acknowledge_launch(config, path, task_id)
        else:
            # Cleanup may have removed the task after the first input read.
            document = _retained_launch(path) or document
    else:
        task = pueue.task(task_id) if isinstance(task_id, int) else None
    if task is not None and job_queries.job_id_of(task) != job_id:
        raise job_queries.JobError(f"task {task_id} does not match job {job_id}")
    if task is not None:
        return {**job_queries.get_job(task.task_id, config, job_id), "reused": True}
    if document.get("queue_task_id") is not None or artifacts.attempts(document):
        return {
            **job_queries.get_job(document.get("queue_task_id", -1), config, job_id),
            "reused": True,
        }
    raise EnqueueUncertain(
        job_id, PueueError("retained launch has no acknowledged queue task")
    )


def enqueue_request(
    config: Config,
    *,
    idempotency_key: str,
    request_digest: str,
    **arguments: Any,
) -> dict[str, Any]:
    """Submit one keyed job, or read its exact retained launch under the key lock."""
    job_id = _idempotent_job_id(idempotency_key)
    config.inputs_dir.mkdir(parents=True, exist_ok=True)
    with (config.inputs_dir / f"{job_id}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = lookup_operation_request(config, idempotency_key, request_digest)
        if existing is not None:
            return existing
        return enqueue(
            config,
            job_id=job_id,
            idempotency_key=idempotency_key,
            request_digest=request_digest,
            **arguments,
        )


def start_operation(
    config: Config,
    project: ProjectAdapter,
    operation: ProjectOperation,
    *,
    workspace: Path | None = None,
    extra_argv: Sequence[str] = (),
    binding: Mapping[str, Any] | None = None,
    idempotency_key: str | None = None,
    timing: str | None = None,
    fresh: bool = False,
    priority: int = 0,
    assignments: Sequence[str] = (),
    unit_limits: Sequence[str] = (),
    if_idle: bool = False,
    snapshot: bool = False,
    take_turn: bool = False,
) -> dict[str, Any]:
    """Launch an operation; an idempotency key makes a repeated launch return the same job.

    Admission is owned here, so every caller (CLI, gateway) inherits it: an
    exact keyed replay is answered first; then a singleton operation is
    refused, and an `if_idle` request returns a `skipped` record, while
    another task of the operation is unfinished. The check and the queue
    addition are serialized per operation label.

    `assignments` are the ids the job must finish; it succeeds only when each
    has a recorded result.

    `fresh` runs a cached operation even when a matching job exists; its
    receipts still serve later requests. `priority` is this job's pueue
    priority: within its pool a higher one starts first.
    `unit_limits` adds or lowers memory ceilings for this invocation.
    `snapshot` runs it on a recorded copy of the working copy (snapshots.py),
    as `source = "snapshot"` on the operation does. `take_turn` makes it take
    the compile turn (turn.py) even if its declaration does not.
    """
    try:
        limits = invocation_unit_limits(operation.unit_properties, unit_limits)
    except QueueInputError as error:
        raise job_queries.JobError(str(error)) from error
    if timing:
        if operation_pool(config, project.project_id, operation.name) != "disposable":
            raise job_queries.JobError("timing options require a disposable operation")
        if timing == "controlled":
            if config.pool_measurement.get("measurement") != "exclusive":
                raise job_queries.JobError("no exclusive measurement pool configured")
            if os.environ.get("AGENTCTL_MEASURE_SHARE"):
                raise job_queries.JobError("cannot drain a parent job holding a share")
            if turn.alive(os.environ.get(turn.VARIABLE)):
                # Work it waits for can itself be waiting for this turn.
                raise job_queries.JobError(
                    "a controlled measurement cannot start inside a held compile "
                    "turn; start it on its own, it already keeps builds out"
                )
            if take_turn:
                raise job_queries.JobError("a controlled measurement takes no turn")
        elif timing != "explore":
            raise job_queries.JobError("unknown timing mode")
    if snapshot:
        operation = replace(operation, source="snapshot")

    def submit(request_digest: str | None = None) -> dict[str, Any]:
        with _admission(config, project, operation, if_idle=if_idle) as skipped:
            if skipped is not None:
                return skipped
            return _start_operation(
                config,
                project,
                operation,
                workspace=workspace,
                extra_argv=extra_argv,
                unit_limits=limits,
                timing=timing,
                binding=binding,
                idempotency_key=idempotency_key,
                request_digest=request_digest,
                fresh=fresh,
                priority=priority,
                assignments=assignments,
                take_turn=take_turn,
            )

    if idempotency_key is None:
        return submit()
    job_id = _idempotent_job_id(idempotency_key)
    config.inputs_dir.mkdir(parents=True, exist_ok=True)
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "project": project.project_id,
                "operation": operation.name,
                "workspace": str((workspace or project.root).resolve()),
                "extra_argv": list(extra_argv),
                "descriptor": project.digest,
                "assignments": list(assignments),
                **({"timing": timing} if timing else {}),
                **({"unit_limits": limits} if limits else {}),
                **(
                    {"source": operation.source}
                    if operation.source != "checkout"
                    else {}
                ),
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    with (config.inputs_dir / f"{job_id}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = config.inputs_dir / f"{job_id}.json"
        previous = _retained_launch(path)
        if previous is not None and previous.get("request_digest") != fingerprint:
            raise job_queries.JobError(
                "idempotency_key was already used for a different launch request"
            )
        existing = lookup_operation_request(config, idempotency_key)
        if existing is not None:
            return existing
        return submit(fingerprint)


def _label_lock(config: Config, label: str) -> Path:
    config.inputs_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(label.encode()).hexdigest()[:32]
    return config.inputs_dir / f"admission-{digest}.lock"


@contextmanager
def _admission(
    config: Config,
    project: ProjectAdapter,
    operation: ProjectOperation,
    *,
    if_idle: bool,
) -> Iterator[dict[str, Any] | None]:
    """Hold the label's admission lock across the idle check and queue addition.

    Yields a `skipped` record for an `if_idle` request that finds other
    unfinished tasks; raises for a busy singleton; otherwise yields None.
    """
    if not (if_idle or operation.singleton):
        yield None
        return
    label = label_for(project.project_id, operation.name)
    with _label_lock(config, label).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        active = active_tasks(project, operation)
        if active and if_idle:
            yield {"skipped": True, "label": label, "active": active}
            return
        if active:
            raise job_queries.JobError(
                f"{label} is a singleton and task(s) {active} are still active"
            )
        yield None


def _start_operation(
    config: Config,
    project: ProjectAdapter,
    operation: ProjectOperation,
    *,
    workspace: Path | None,
    extra_argv: Sequence[str],
    unit_limits: Mapping[str, int],
    binding: Mapping[str, Any] | None = None,
    idempotency_key: str | None = None,
    request_digest: str | None = None,
    timing: str | None = None,
    fresh: bool = False,
    priority: int = 0,
    assignments: Sequence[str] = (),
    take_turn: bool = False,
) -> dict[str, Any]:
    working_directory = (workspace or project.root).resolve()
    if operation.arguments == "required" and not any(
        argument.strip() for argument in extra_argv
    ):
        raise job_queries.JobError(
            f'{project.project_id}.{operation.name} declares arguments = "required" '
            "but no arguments were supplied"
        )
    if not working_directory.is_dir():
        raise job_queries.JobError(
            f"working directory does not exist: {working_directory}"
        )
    environment = project.environment.values(
        host_values=config.inherited_environment,
        operation_values=dict(operation.environment),
    )
    if principal := os.environ.get("AGENTCTL_PRINCIPAL"):
        environment["AGENTCTL_PRINCIPAL"] = principal
    tree_receipt = None
    environment_receipt = None
    source_snapshot = None
    if operation.source == "snapshot":
        try:
            source_snapshot = snapshots.capture(working_directory)
        except snapshots.SnapshotError as error:
            raise job_queries.JobError(str(error)) from error
    # A declared assignment set is work of its own; a cached job never stands in.
    if (
        timing is None
        and operation.cache == "tree+environment"
        and idempotency_key is None
        and not assignments
    ):
        # A snapshot is an exact tree even when the checkout it came from is dirty.
        tree_receipt = (
            snapshots.tree_receipt(source_snapshot)
            if source_snapshot is not None
            else _tree_receipt(working_directory)
        )
        if tree_receipt["dirty"]:
            tree_receipt = None
        else:
            environment_receipt = _environment_receipt(
                project, operation, environment, extra_argv, unit_limits
            )
            existing = (
                None
                if fresh
                else _matching_job(
                    config,
                    project,
                    operation,
                    tree_receipt,
                    environment_receipt,
                )
            )
            if existing is not None:
                return existing
    job_id = (
        _idempotent_job_id(idempotency_key)
        if idempotency_key is not None
        else _new_job_id(label_for(project.project_id, operation.name))
    )
    command = (*operation.command, *extra_argv)
    if operation.artifact == "rust-binary":
        command = (
            sys.executable,
            "-I",
            str(Path(__file__).with_name("build_receipt.py")),
            *command,
        )
    started = enqueue(
        config,
        project=project,
        operation=operation.name,
        label=label_for(project.project_id, operation.name),
        group="measurement"
        if timing == "controlled"
        else operation_pool(config, project.project_id, operation.name),
        argv=project.environment.command_for(command),
        working_directory=working_directory,
        timeout_seconds=30 if timing == "explore" else 0,
        result_kind=operation.result,
        environment=environment,
        scratch=operation.scratch,
        artifact=operation.artifact,
        unit_properties=(
            *(
                setting
                for setting in operation.unit_properties
                if setting.partition("=")[0] not in unit_limits
            ),
            *(f"{name}={amount}" for name, amount in sorted(unit_limits.items())),
        ),
        priority=priority,
        job_id=job_id,
        binding=binding,
        idempotency_key=idempotency_key,
        request_digest=request_digest,
        tree_receipt=tree_receipt,
        environment_receipt=environment_receipt,
        source_snapshot=source_snapshot,
        announce=operation.announce,
        retry_after_reboot=operation.retry_after_reboot,
        singleton=operation.singleton,
        assignments=assignments,
        turn_gib=None
        if timing == "controlled"
        else turn_memory(
            config,
            project.project_id,
            operation.name,
            snapshot=source_snapshot is not None,
            requested=take_turn,
            arguments=tuple(extra_argv),
        ),
        turn_line="landing" if _checks_landing(operation.name, extra_argv) else None,
    )
    if tree_receipt is not None:
        started["tree_receipt"] = tree_receipt
    if environment_receipt is not None:
        started["environment_receipt"] = environment_receipt
    if tree_receipt is not None and environment_receipt is not None:
        _record_result_key(
            config,
            label_for(project.project_id, operation.name),
            tree_receipt,
            environment_receipt,
            started["job_id"],
        )
    return started


def active_tasks(project: ProjectAdapter, operation: ProjectOperation) -> list[int]:
    """Unfinished tasks of this operation; `job start --if-idle` skips while any exist."""
    return _unfinished(label_for(project.project_id, operation.name))


def _unfinished(label: str) -> list[int]:
    return [
        task.task_id
        for task in pueue.tasks().values()
        if task.label == label and not task.terminal
    ]


def _stop_unit(unit: str) -> None:
    if not stop_unit(unit, timeout_seconds=CALL_TIMEOUT_SECONDS):
        raise job_queries.JobError(f"could not stop {unit}")


def cancel(
    config: Config,
    task_id: int,
    *,
    job_id: str | None = None,
    expected_attempt: int | None = None,
    actor: str | None = None,
    reason: str | None = None,
    finish_seconds: float = CANCEL_FINISH_SECONDS,
) -> dict[str, Any]:
    """Stop the job's service before removing or killing its queue task."""
    actor = actor if actor is not None else pwd.getpwuid(os.getuid()).pw_name
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 256:
        raise job_queries.JobError(
            "cancellation actor must be nonempty and at most 256 characters"
        )
    if reason is not None and (not isinstance(reason, str) or len(reason) > 4096):
        raise job_queries.JobError(
            "cancellation reason must be at most 4096 characters"
        )
    if expected_attempt is not None and job_id is None:
        raise job_queries.JobError("expected_attempt requires a job id")
    task = job_queries.task_by_id(task_id, job_id)
    job_id = job_id or job_queries.job_id_of(task)
    unit = job_queries.unit_of(task)
    document = job_queries.read_launch_input(config, task) or {}
    log = document.get("log_path")
    if log is not None and not job_queries.owns_path(config, task, Path(log)):
        raise job_queries.JobError("cannot read the job's launch input")
    if log is None and job_id is not None:
        log = str(config.jobs_dir / f"{job_id}.log")
        document = {**document, "log_path": log}
    if log is None:
        if expected_attempt is not None:
            raise job_queries.JobError("cannot verify the job's execution attempt")
        if not task.terminal:
            if task.started_at is None:
                pueue.remove([task_id])
            else:
                pueue.kill(task_id)
        return {
            **job_queries.job_view(pueue.task(task_id) or task),
            "state": "terminal"
            if task.terminal
            else "removed"
            if task.started_at is None
            else "stopped",
            "unit": None,
            "already_terminal": task.terminal,
        }
    root = artifacts.root_for(Path(log))
    root.mkdir(parents=True, exist_ok=True)
    removed = False
    with (root / ".allocation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        task = job_queries.task_by_id(task_id, job_id)
        number = artifacts.attempt_for_start(document, task.started_at)
        current = number if task.started_at is not None else 0
        if expected_attempt is not None and current != expected_attempt:
            raise job_queries.JobError(
                f"execution attempt changed: expected {expected_attempt}, found {current}; "
                f"agentctl job get {task_id} shows the current attempt"
            )
        if task.terminal:
            if unit is not None:
                _stop_unit(unit)
            return {
                **job_queries.job_view(task),
                "state": "terminal",
                "unit": unit,
                "already_terminal": True,
            }
        unfinished = job_queries.unfinished_attempt(config, task)
        started = task.started_at is not None or unfinished
        request = _record_cancellation(
            document,
            number if task.started_at is not None else 0,
            {
                "actor": actor.strip(),
                "uid": os.getuid(),
                "reason": reason,
                "requested_at": datetime.now(UTC).isoformat(),
                "started": started,
            },
        )
        write_input(cancel_marker_for(log), {"attempt": number})
        if unit is not None:
            _stop_unit(unit)
        request = _record_cancellation(
            document, request["attempt"], {**request, "stopped": True}
        )
        selected = job_queries.task_by_id(task_id, job_id)
        if not selected.terminal and selected.started_at is None:
            try:
                pueue.remove([task_id])
                removed = True
            except PueueError:
                selected = job_queries.task_by_id(task_id, job_id)
                if not selected.terminal and selected.started_at is None:
                    raise
                if not selected.terminal:
                    pueue.kill(task_id)
        task = selected
    if not removed and not task.terminal:
        try:
            pueue.wait_for_completion(task_id, timeout_seconds=finish_seconds)
        except PueueTimeout:
            with (root / ".allocation.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                selected = job_queries.task_by_id(task_id, job_id)
                if selected.started_at != task.started_at or any(
                    record["attempt"] > number
                    for record in artifacts.attempts(document)
                ):
                    raise job_queries.JobError(
                        "execution attempt changed during cancellation"
                    ) from None
                if not selected.terminal:
                    if selected.started_at is None:
                        pueue.remove([task_id])
                        removed = True
                    else:
                        pueue.kill(task_id)
    return {
        **job_queries.get_job(task_id, config, job_id),
        "state": "removed" if removed else "stopped",
        "unit": unit,
        "already_terminal": False,
        "cancellation": request,
    }


def _record_cancellation(
    document: Mapping[str, Any], attempt: int, request: Mapping[str, Any]
) -> dict[str, Any]:
    record = {**request, "attempt": attempt}
    try:
        path = artifacts.cancellation_path(Path(document["log_path"]), attempt)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_input(path, record)
    except OSError as error:
        raise job_queries.JobError(
            f"cannot record cancellation requester: {error}"
        ) from error
    return record


def clean(config: Config, task_id: int, job_id: str | None = None) -> dict[str, Any]:
    """Remove a terminal queue entry, keeping its input and output."""
    task = job_queries.read_task(config, task_id, job_id)
    job_id = job_queries.job_id_of(task)
    path = job_queries.launch_input_path(task)
    document = job_queries.read_launch_input(config, task)
    log = document.get("log_path") if document else None
    root = (
        artifacts.root_for(Path(log))
        if log and job_queries.owns_path(config, task, Path(log))
        else None
    )
    if root is not None:
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (root / ".allocation.lock").open("a") if root else nullcontext() as lock:
        if lock is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        task = job_queries.read_task(config, task_id, job_id)
        if task.status != "Archived" and not task.terminal:
            raise job_queries.JobError(
                f"task {task_id} is still {task.status.lower()}; cancel it first"
            )
        view = job_queries.job_detail(config, task)
        if task.status != "Archived":
            if path is not None and (
                document := job_queries.read_launch_input(config, task)
            ):
                _retain_terminal(path, document, view)
            pueue.remove([task_id])
    return {**view, "cleaned": True, "removed": [], "retained": True}


def _retain_terminal(
    path: Path, document: Mapping[str, Any], view: Mapping[str, Any]
) -> None:
    retained = dict(document)
    # The live terminal entry proves which task was submitted even if the
    # submitting client lost its acknowledgement.
    retained.setdefault("queue_task_id", view["task_id"])
    observed = {
        key: view[key]
        for key in (
            "phase",
            "terminal",
            "exit_code",
            "result",
            "started_at",
            "ended_at",
        )
    }
    if view["attempt"] == 0:
        # The queue is the only owner of this terminal observation.
        retained["terminal_without_attempt"] = observed
    else:
        retained.pop("terminal_without_attempt", None)
    if view["attempt"] and "outcome" not in view:
        # The wrapper allocated this attempt but published no outcome; the
        # queue's end of the wrapper is the strongest remaining evidence.
        retained["terminal_without_outcome"] = {"attempt": view["attempt"], **observed}
    if retained != document:
        write_input(path, retained)


def _clean_terminal_batch(
    config: Config, candidates: Sequence[Task]
) -> list[dict[str, Any]]:
    with ExitStack() as locks:
        locked = {}
        for task in candidates:
            document = job_queries.read_launch_input(config, task) or {}
            log = document.get("log_path")
            if (
                not isinstance(log, str)
                or not log
                or not job_queries.owns_path(config, task, Path(log))
            ):
                continue
            root = artifacts.root_for(Path(log))
            root.mkdir(parents=True, mode=0o700, exist_ok=True)
            lock = locks.enter_context((root / ".allocation.lock").open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock.close()
                continue
            locked[task.task_id] = (task, log)

        current = pueue.tasks_by_ids(tuple(locked))
        prepared = {}
        for task_id, (task, log) in locked.items():
            if current.get(task_id) != task:
                continue
            path = job_queries.launch_input_path(task)
            document = job_queries.read_launch_input(config, task) or {}
            if (
                path is None
                or document.get("job_id") != path.stem
                or document.get("log_path") != log
                or document.get("queue_task_id", task_id) != task_id
            ):
                continue
            view = job_queries.job_detail(config, task)
            _retain_terminal(path, document, view)
            prepared[task_id] = view

        # Retry, launch acknowledgement and runner allocation share these locks.
        # Direct Pueue changes bypass them, so recheck after the disk writes too.
        current = pueue.tasks_by_ids(tuple(prepared))
        selected = [
            task_id
            for task_id in prepared
            if current.get(task_id) == locked[task_id][0]
        ]
        if not selected:
            return []
        pueue.remove(selected)
        # Pueue can accept only part of a removal request, e.g. when a new
        # dependent prevents one of the selected rows from being removed.
        remaining = pueue.tasks_by_ids(selected)
        return [
            {**prepared[task_id], "cleaned": True, "removed": [], "retained": True}
            for task_id in selected
            if task_id not in remaining
        ]


def clean_terminal(
    config: Config, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Remove finished jobs past their time in the queue; keep the newest ID.

    Pueue rewrites its whole state when a job is added, starts and ends, so
    every kept row adds to the cost of each later job. Gateway shell commands
    are most of the rows, and the gateway reads them by both IDs.
    """
    moment = now or datetime.now(UTC)
    tasks = pueue.tasks()
    newest = max(tasks, default=None)
    dependencies = {
        dependency
        for task in tasks.values()
        if not task.terminal
        for dependency in task.dependencies
    }
    candidates = []
    for task_id, task in sorted(tasks.items()):
        if (
            not task.terminal
            or not task.ended_at
            or task_id == newest  # Pueue counts on from its highest row
            or task_id in dependencies
            or job_queries.launch_input_path(task) is None
        ):
            continue
        try:
            ended = datetime.fromisoformat(task.ended_at)
        except ValueError:
            continue
        if ended.tzinfo is None:
            ended = ended.replace(tzinfo=UTC)
        hours = 1 if task.label.endswith(":shell") else 24
        if (moment - ended).total_seconds() > hours * 60 * 60:
            candidates.append(task)
    return [
        view
        for batch in batched(candidates, CLEAN_BATCH_SIZE)
        for view in _clean_terminal_batch(config, batch)
    ]


def _check_reboot_retry(
    config: Config, task: Task, document: Mapping[str, Any], start: str
) -> None:
    if task.result != "Killed" or task.started_at != start:
        raise job_queries.JobError(
            "the captured attempt is no longer a killed queue task"
        )
    if document.get("retry_after_reboot") is not True:
        raise job_queries.JobError("the launch did not declare retry_after_reboot")
    log = Path(document["log_path"])
    attempt = artifacts.attempt_for_start(document, start)
    if cancel_marker_for(log).exists() or any(
        artifacts.cancellation_path(log, number).exists() for number in (0, attempt)
    ):
        raise job_queries.JobError("the captured attempt was cancelled explicitly")
    outcome = job_queries.job_detail(config, task).get("outcome")
    if outcome and outcome.get("outcome") == "success":
        raise job_queries.JobError(
            "the captured attempt already completed successfully"
        )
    if (
        document.get("secret_environment")
        or not Path(document["working_directory"]).is_dir()
    ):
        raise job_queries.JobError(
            "the launch needs fresh credentials or its checkout disappeared"
        )
    try:
        descriptor = Path(document["descriptor_path"])
        project = load_project_adapter(descriptor.parent.parent)
        operation = project.operation(document["operation"])
        declared = (
            project.descriptor == descriptor
            and project.project_id == document["project_id"]
            and operation.retry_after_reboot
        )
    except (KeyError, OSError, ProjectConfigError, ValueError):
        declared = False
    if not declared:
        raise job_queries.JobError(
            "the current descriptor does not allow a reboot retry"
        )


def retry(
    config: Config,
    task_id: int,
    job_id: str | None = None,
    *,
    interrupted_start: str | None = None,
) -> dict[str, Any]:
    """Restart a terminal task in place, after any cancellation finishes."""
    if interrupted_start is not None and not job_id:
        raise job_queries.JobError("a reboot retry requires the saved job id")
    task = job_queries.task_by_id(task_id, job_id)
    document = job_queries.read_launch_input(config, task) or {}
    with ExitStack() as admitted:
        if document.get("singleton") is True:
            # A retry is another unfinished job of the operation; it takes
            # the same admission as a start.
            lock = admitted.enter_context(_label_lock(config, task.label).open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
            active = [other for other in _unfinished(task.label) if other != task_id]
            if active:
                raise job_queries.JobError(
                    f"{task.label} is a singleton and task(s) {active} are still active"
                )
        return _retry(config, task_id, job_id, task, document, interrupted_start)


def _retry(
    config: Config,
    task_id: int,
    job_id: str | None,
    task: Task,
    document: Mapping[str, Any],
    interrupted_start: str | None,
) -> dict[str, Any]:
    log = document.get("log_path")
    if interrupted_start is not None and not log:
        raise job_queries.JobError("the captured launch input is unavailable")
    if log:
        if not job_queries.owns_path(config, task, Path(log)):
            raise job_queries.JobError("cannot read the job's launch input")
        root = artifacts.root_for(Path(log))
        root.mkdir(parents=True, exist_ok=True)
        with (root / ".allocation.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            task = job_queries.task_by_id(task_id, job_id)
            if not task.terminal:
                raise job_queries.JobError(
                    f"task {task_id} is still {task.status.lower()}"
                )
            if interrupted_start is not None:
                _check_reboot_retry(config, task, document, interrupted_start)
            artifacts.cancellation_path(Path(log), 0).unlink(missing_ok=True)
            next_number = artifacts.attempt_for_start(document, None)
            artifacts.cancellation_path(Path(log), next_number).unlink(missing_ok=True)
            cancel_marker_for(log).unlink(missing_ok=True)
            path = job_queries.launch_input_path(task)
            if path is not None and (
                current := job_queries.read_launch_input(config, task)
            ):
                if "terminal_without_attempt" in current:
                    del current["terminal_without_attempt"]
                    write_input(path, current)
            pueue.restart(task_id)
    else:
        if not task.terminal:
            raise job_queries.JobError(f"task {task_id} is still {task.status.lower()}")
        pueue.restart(task_id)
    return job_queries.get_job(task_id, config, job_id)
