"""The `agentctl job` commands, each registered beside the function that runs it."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import (
    assignments,
    devloop_adoption,
    job_queries,
    launch,
    pressure,
    pueue,
    retention,
    run,
    style,
)
from .config import Config, resolve_project
from .exits import EXIT_JOB_NOT_SUCCEEDED, EXIT_OK, EXIT_REFUSED
from .job_queries import JobError
from .operator_view import DEFAULT_JOB_ROWS, Output
from .projects import ProjectAdapter, ProjectOperation
from .pueue import PueueError

DEFAULT_ARTIFACT_PAGE_BYTES = 65_536

AddOutput = Callable[[argparse.ArgumentParser], None]


def register(verbs, output: AddOutput, project_option: AddOutput) -> None:
    """Add the family; each command's parser names its function as `run`."""
    job = verbs.add_parser("job", help="declared operations as pueue tasks")
    commands = job.add_subparsers(dest="job_verb", required=True)
    _add_start(commands, output, project_option)
    for add in (
        _add_list,
        _add_snapshot,
        _add_get,
        _add_logs,
        _add_result,
        _add_cancel,
        _add_retry,
        _add_clean,
        _add_wait,
    ):
        add(commands, output)


def _job_id_option(target: argparse.ArgumentParser) -> None:
    target.add_argument(
        "--job-id",
        help="require the task ID to name this AgentCTL job",
    )


def _artifact_options(one: argparse.ArgumentParser, encoding_help: str) -> None:
    one.add_argument(
        "--attempt", type=int, help="execution attempt (latest by default)"
    )
    one.add_argument(
        "--offset",
        type=int,
        default=0,
        help="byte offset in the artifact, e.g. -4096 for the last 4 KiB",
    )
    one.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_ARTIFACT_PAGE_BYTES,
        help="maximum bytes in this page",
    )
    one.add_argument(
        "--base64",
        dest="encoding",
        action="store_const",
        const="base64",
        default="text",
        help=encoding_help,
    )


def _one_job(verbs, name: str, summary: str) -> argparse.ArgumentParser:
    one = verbs.add_parser(name, help=summary)
    one.add_argument("task_id", type=int)
    _job_id_option(one)
    return one


def _is_project(config: Config, token: str) -> bool:
    """A configured project id, or a directory holding a descriptor."""
    if token in {row["id"] for row in config.catalog().list()}:
        return True
    return (Path(token).expanduser() / ".agentctl" / "project.toml").is_file()


def _split_target(
    config: Config, explicit: str | None, target: Sequence[str]
) -> tuple[ProjectAdapter, list[str]]:
    """The project and the remaining positionals.

    ``--project`` wins; else a leading positional that names a project is the
    project; else the checkout enclosing the working directory.
    """
    rest = list(target)
    if explicit is None and rest and _is_project(config, rest[0]):
        explicit = rest.pop(0)
    return resolve_project(config, explicit), rest


def _operation(project: ProjectAdapter, name: str) -> ProjectOperation:
    try:
        return project.operation(name)
    except KeyError as error:
        raise JobError(str(error.args[0])) from error


def _job_read_command(
    verb: str, task_id: int, selected: Mapping[str, Any], *options: str
) -> str:
    command = ["agentctl", "job", verb, str(task_id)]
    if job_id := selected.get("job_id"):
        command.extend(("--job-id", job_id))
    if attempt := selected.get("attempt"):
        command.extend(("--attempt", str(attempt)))
    return shlex.join([*command, *options])


def _report_failure(
    config: Config, job: Mapping[str, Any], *, task: pueue.Task | None = None
) -> list[str]:
    """After a wait, a job that ended without success gets its failure lines
    and log tail on stderr, so the caller needs no second read."""
    if not (job.get("terminal") or job.get("wait_timed_out")):
        return []
    failed = job.get("terminal") and job.get("phase") != "succeeded"
    # A failure is explained at the end of its log, a page from byte 0 is not it.
    options = ("--offset", "-8192") if failed else ()
    command = _job_read_command("logs", job["task_id"], job, *options)
    print(f"  job log: {command}", file=sys.stderr)
    if not failed:
        return []
    attempt = job.get("attempt")
    if attempt == 0:
        return []
    try:
        if task is None:
            task = job_queries.read_task(config, job["task_id"], job.get("job_id"))
            lines = job_queries.failure_excerpt(config, task, attempt=attempt)
        else:
            lines = job_queries.failure_excerpt(config, task, observed=job)
    except (JobError, PueueError) as error:
        print(f"(log unavailable: {error})", file=sys.stderr)
        return []
    for line in lines:
        print(f"  {line}", file=sys.stderr)
    return lines


# Log text is untrusted. Only this exact pointer, with one number, is repeated.
_RUN_POINTER = re.compile(
    r"recorded as run (\d{1,9}); details: "
    r"((?:direnv exec \. )?(?:cargo )?xtask (?:why|history failures)) \1(?!\d)"
)


def _log_step(job: Mapping[str, Any], page: Mapping[str, Any]) -> None:
    """After a page of a failed job's log, name the one read that says more.

    A page that already shows the cause or the pointer needs nothing, and a
    session is told once per attempt.
    """
    if not (
        page["available"]
        and job.get("terminal")
        and job.get("phase") == "failed"
        and page["attempt"]
    ):
        return
    if _RUN_POINTER.search(page["text"]):
        return
    try:
        with open(page["path"], "rb") as log:
            log.seek(max(0, page["size_bytes"] - 16384))
            tail = log.read(16384).decode("utf-8", "replace")
    except OSError:
        return
    pointer = next(reversed(list(_RUN_POINTER.finditer(tail))), None)
    stopped = (job.get("outcome") or {}).get("exit_code") == 137
    if pointer:
        hint = pointer[2].split("xtask ")[1].split()[0]
        reason = "failed tests or errors, and what reruns only those"
        command = f"{pointer[2]} {pointer[1]}"
    elif stopped or not (
        page["complete"] or devloop_adoption.answered(page["text"].splitlines())[0]
    ):
        hint = "wait"
        reason = "why it was killed" if stopped else "first failure, time and memory"
        command = _job_read_command("wait", job["task_id"], page)
    else:
        return
    if devloop_adoption.told(page["job_id"], page["attempt"]):
        return
    print(f"next ({reason}): {command}", file=sys.stderr)
    devloop_adoption.receipt(
        kind="step",
        job=page["job_id"],
        attempt=page["attempt"],
        task=job["task_id"],
        hint=hint,
    )


def _add_start(verbs, output: AddOutput, project_option: AddOutput) -> None:
    start = verbs.add_parser(
        "start", help="queue a declared operation (optionally wait for it)"
    )
    start.add_argument(
        "target",
        nargs="+",
        metavar="[project] operation [-- args]",
        help="the operation, optionally preceded by its project; "
        "arguments after -- are appended to the declared exec",
    )
    project_option(start)
    start.add_argument(
        "--workspace",
        type=Path,
        help="execution cwd only; use --project CHECKOUT to select its descriptor",
    )
    start.add_argument(
        "--wait",
        action="store_true",
        help="block until the job finishes; exit 4 if it fails",
    )
    # How long --wait waits. A declared operation's job has no runtime
    # deadline; a caller cannot add one.
    start.add_argument(
        "--wait-seconds",
        type=int,
        help="how long --wait waits (default: until the job ends)",
    )
    start.add_argument(
        "--idempotency-key",
        help="caller key that makes a repeated launch return the same job",
    )
    start.add_argument(
        "--unit-limit",
        action="append",
        default=[],
        metavar="NAME=SIZE",
        help="cap this job's MemoryMax at a finite size, at most the "
        "descriptor's bound (e.g. MemoryMax=2G, which also disables swap)",
    )
    start.add_argument(
        "--priority",
        type=int,
        choices=range(-100, 101),
        metavar="-100..100",
        help="queue priority for this job instead of the operation's declared one; "
        "higher starts first within the pool",
    )
    start.add_argument(
        "--fresh",
        action="store_true",
        help='run even when an operation declaring cache = "tree+environment" '
        "already has a matching active or successful job",
    )
    timing = start.add_mutually_exclusive_group()
    timing.add_argument(
        "--controlled",
        action="store_const",
        const="controlled",
        dest="timing",
        help="serialize a timing comparison and exclude yielding jobs",
    )
    timing.add_argument(
        "--explore",
        action="store_const",
        const="explore",
        dest="timing",
        help="run a lightweight probe alongside comparisons, with a 30 second deadline",
    )
    start.add_argument(
        "--snapshot",
        action="store_true",
        help="run on a recorded copy of the working copy, in a verification "
        "checkout no other writer touches, so editing can continue meanwhile",
    )
    start.add_argument(
        "--turn",
        action="store_true",
        help="wait for the compile turn first, as compiling operations do; "
        "for a command that needs much memory",
    )
    start.add_argument(
        "--if-idle",
        action="store_true",
        help="start nothing while the same operation is queued or running "
        "(what a timer runs)",
    )
    start.add_argument(
        "--assignments",
        type=Path,
        metavar="FILE",
        help="a JSON array of the assignment ids this job must finish; the job "
        "succeeds only when each has a result recorded with `agentctl assignment done`",
    )
    output(start)
    start.set_defaults(run=_start)


def _start(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    project, rest = _split_target(config, arguments.project, arguments.target)
    if not rest:
        raise JobError("job start needs an operation")
    operation = _operation(project, rest[0])
    # First line: the checkout and revision this job is for.
    where = (arguments.workspace or project.root).resolve()
    revision, _ = run._git_probe(where, "rev-parse", "HEAD")
    print(
        f"{project.project_id}:{operation.name} for {where} at "
        f"{revision or 'no Git revision'}",
        file=sys.stderr,
    )
    # Read before this job is added, so the list names only the others.
    ahead = launch.announced_jobs(config) if operation.announce else []
    started = launch.start_operation(
        config,
        project,
        operation,
        workspace=arguments.workspace,
        idempotency_key=arguments.idempotency_key,
        extra_argv=(*rest[1:], *getattr(arguments, "extra", [])),
        fresh=arguments.fresh,
        timing=arguments.timing,
        priority=arguments.priority,
        unit_limits=arguments.unit_limit,
        assignments=(
            assignments.read_declaration(arguments.assignments)
            if arguments.assignments is not None
            else ()
        ),
        if_idle=arguments.if_idle,
        snapshot=arguments.snapshot,
        take_turn=arguments.turn,
    )
    if started.get("skipped"):
        out.write(
            started,
            f"{started['label']} skipped: task(s) {started['active']} still active",
        )
        return EXIT_OK
    ahead = [row for row in ahead if row["task_id"] != started.get("task_id")]
    if ahead:
        started["announced_ahead"] = ahead
        for row in ahead:
            print(
                "another activation holds the queue: " + launch.announcement_line(row),
                file=sys.stderr,
            )
    report = pressure.WaitReport(config)
    observed = None
    if arguments.wait and not started.get("terminal"):
        observed = job_queries.observe_wait(
            started["task_id"],
            timeout_seconds=arguments.wait_seconds,
            job_id=started.get("job_id"),
            config=config,
            attempt=started.get("attempt") or None,
            report=report.progress,
        )
        started = observed.job
    out.write(started, out.job_line(started))
    if arguments.wait:
        report.finish(
            started,
            _report_failure(config, started, task=observed.task if observed else None),
        )
    if started.get("terminal") or started.get("wait_timed_out"):
        return (
            EXIT_OK if started.get("phase") == "succeeded" else EXIT_JOB_NOT_SUCCEEDED
        )
    return EXIT_OK


def _add_list(verbs, output: AddOutput) -> None:
    listing = verbs.add_parser(
        "list", help=f"the newest {DEFAULT_JOB_ROWS} tasks, newest first"
    )
    listing.add_argument("--project", help="filter by project id")
    listing.add_argument("--active", action="store_true", help="only unfinished tasks")
    listing.add_argument(
        "--all", action="store_true", help="every task, not just the newest"
    )
    output(listing)
    listing.set_defaults(run=_list)


def _list(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    tasks = job_queries.list_tasks(arguments.project)
    if arguments.active:
        tasks = [task for task in tasks if not task.terminal]
    tasks.sort(key=lambda task: task.task_id, reverse=True)
    if not arguments.all:
        tasks = tasks[:DEFAULT_JOB_ROWS]
    rows = [job_queries.job_view(task) for task in tasks]
    out.read(rows, out.jobs_table(rows))
    return EXIT_OK


def _add_snapshot(verbs, output: AddOutput) -> None:
    snapshot = verbs.add_parser(
        "snapshot", help="bounded groups and jobs from one pueue status response"
    )
    snapshot.add_argument("--limit", type=int, default=DEFAULT_JOB_ROWS)
    output(snapshot)
    snapshot.set_defaults(run=_snapshot)


def _snapshot(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    snapshot = job_queries.snapshot_jobs(arguments.limit, config)
    out.read(snapshot, out.jobs_table(snapshot["jobs"]))
    return EXIT_OK


def _add_get(verbs, output: AddOutput) -> None:
    one = _one_job(
        verbs, "get", "one job's state: why it waits, how it ended, what failed"
    )
    one.add_argument(
        "--attempt", type=int, help="execution attempt (latest by default)"
    )
    one.add_argument("--attempt-offset", type=int, default=0)
    one.add_argument("--attempt-limit", type=int, default=100)
    output(one)
    one.set_defaults(run=_get)


def _get(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    job = job_queries.get_job(
        arguments.task_id,
        config,
        arguments.job_id,
        attempt=arguments.attempt,
        attempt_offset=arguments.attempt_offset,
        attempt_limit=arguments.attempt_limit,
    )
    try:
        queue = job_queries.job_queue(config, job)
        if queue is not None:
            job["queue"] = queue
    except PueueError as error:
        job["queue_unavailable"] = str(error)
    out.read(job, out.job_text(job))
    if not out.as_json and job.get("terminal") and job.get("phase") == "failed":
        pressure.WaitReport(config).finish(job, _report_failure(config, job))
    elif not out.as_json and job.get("terminal"):
        pressure.WaitReport(config).explain_slow(job)
    return EXIT_OK


def _add_logs(verbs, output: AddOutput) -> None:
    one = _one_job(verbs, "logs", "a page of the job's output log")
    _artifact_options(one, "return the page's exact bytes as base64, not text")
    output(one)
    one.set_defaults(run=_logs)


def _logs(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    read = job_queries.read_job_artifact(
        config,
        arguments.task_id,
        arguments.job_id,
        attempt=arguments.attempt,
        offset=arguments.offset,
        limit=arguments.limit,
        encoding=arguments.encoding,
    )
    page = read.page
    out.read(page, page[arguments.encoding])
    if not out.as_json:
        next_offset = page["next_offset"]
        if not page["available"] or next_offset is not None:
            message = "Next log page"
            if not page["available"]:
                message = "Log unavailable"
                if page["attempt"] == 0:
                    message += " (no attempt selected)"
            command = _job_read_command(
                "logs",
                arguments.task_id,
                page,
                "--offset",
                str(next_offset if next_offset is not None else arguments.offset),
                "--limit",
                str(arguments.limit),
            )
            print(f"{message}. Run `{command}`.", file=sys.stderr)
        _log_step(read.job, page)
    return EXIT_OK


def _add_result(verbs, output: AddOutput) -> None:
    one = _one_job(verbs, "result", "a page of the job's result artifact")
    _artifact_options(one, "put the page's exact bytes in page.base64, not page.text")
    output(one)
    one.set_defaults(run=_result)


def _result(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    result = job_queries.result(
        config,
        arguments.task_id,
        arguments.job_id,
        attempt=arguments.attempt,
        offset=arguments.offset,
        limit=arguments.limit,
        encoding=arguments.encoding,
    )
    page = result["page"]
    if not out.as_json and page["available"] and not page["complete"]:
        command = _job_read_command(
            "result",
            arguments.task_id,
            page,
            "--offset",
            str(page["offset"]),
            "--limit",
            str(arguments.limit),
            "--json",
        )
        raise JobError(f"Result page is partial. Read it with `{command}`.")
    value = result.get("value")
    text = (
        out.job_text(result)
        if result.get("kind") == "exit"
        else (
            value
            if isinstance(value, str)
            else json.dumps(value, indent=2, sort_keys=True)
        )
    )
    out.read(result, text)
    return EXIT_OK


def _add_cancel(verbs, output: AddOutput) -> None:
    one = _one_job(verbs, "cancel", "stop a queued or running job")
    one.add_argument("--actor", help="declared requester; defaults to the OS user")
    one.add_argument("--reason", help="reason retained with the cancellation request")
    one.add_argument(
        "--expected-attempt",
        type=int,
        help="refuse if the selected launch has advanced to another attempt",
    )
    output(one)
    one.set_defaults(run=_cancel)


def _cancel(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    job = launch.cancel(
        config,
        arguments.task_id,
        job_id=arguments.job_id,
        expected_attempt=arguments.expected_attempt,
        actor=arguments.actor,
        reason=arguments.reason,
    )
    out.write(job, f"{out.job_line(job)}; {job['state']}")
    return EXIT_REFUSED if job["state"] in {"failed", "unresolved"} else EXIT_OK


def _add_retry(verbs, output: AddOutput) -> None:
    one = _one_job(verbs, "retry", "run a finished job's launch again")
    one.add_argument(
        "--interrupted-start",
        help="retry only a killed, reboot-retryable attempt with this saved start timestamp",
    )
    output(one)
    one.set_defaults(run=_retry)


def _retry(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    job = launch.retry(
        config,
        arguments.task_id,
        arguments.job_id,
        interrupted_start=arguments.interrupted_start,
    )
    out.write(job, out.job_line(job))
    return EXIT_OK


def _add_clean(verbs, output: AddOutput) -> None:
    clean = verbs.add_parser(
        "clean", help="remove a terminal queue task, keeping its input and output"
    )
    clean.add_argument("task_id", type=int, nargs="?")
    _job_id_option(clean)
    clean.add_argument(
        "--all-terminal",
        action="store_true",
        help="remove tasks finished more than 24 hours ago",
    )
    clean.add_argument(
        "--archive-records",
        action="store_true",
        help=(
            "with --all-terminal: append the launch and outcome facts of job "
            "records no longer queued to the state directory's history/, then "
            "remove their inputs, logs and results past the bounds below"
        ),
    )
    clean.add_argument(
        "--max-age-days",
        type=float,
        default=14,
        help="archive records untouched for longer (default 14)",
    )
    clean.add_argument(
        "--keep-per-operation",
        type=int,
        default=200,
        help="archive older records beyond this many per operation (default 200)",
    )
    output(clean)
    clean.set_defaults(run=_clean)


def _clean(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    if arguments.all_terminal:
        rows = launch.clean_terminal(config)
        if not arguments.archive_records:
            out.write(rows, f"cleaned {len(rows)} terminal task(s)")
            return EXIT_OK
        report = retention.prune(
            config,
            max_age_days=arguments.max_age_days,
            keep_per_operation=arguments.keep_per_operation,
        )
        out.write(
            {"cleaned": rows, "archive": report},
            f"cleaned {len(rows)} terminal task(s); archived "
            f"{report['archived']} of {report['records']} job record(s), "
            f"{report['archived_bytes']} bytes",
        )
        return EXIT_OK
    if arguments.archive_records:
        raise JobError("--archive-records needs --all-terminal")
    if arguments.task_id is None:
        raise JobError("job clean needs a task id or --all-terminal")
    job = launch.clean(config, arguments.task_id, arguments.job_id)
    out.write(job, f"{out.job_line(job)}; cleaned")
    return EXIT_OK


def _add_wait(verbs, output: AddOutput) -> None:
    wait = verbs.add_parser(
        "wait",
        help="block until a job ends, then its verdict, what failed and what to "
        "run next; returns at once on a finished job; exit 4 without success",
    )
    wait.add_argument("task_id", type=int)
    _job_id_option(wait)
    wait.add_argument(
        "--attempt",
        type=int,
        help="wait for this allocated invocation's own result (requires --job-id)",
    )
    wait.add_argument(
        "--timeout-seconds",
        type=int,
        help="how long to wait (default: until the job ends)",
    )
    wait.add_argument(
        "--result",
        action="store_true",
        help="include the first result page for the observed terminal attempt",
    )
    output(wait)
    wait.set_defaults(run=_wait)


def _wait(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    report = pressure.WaitReport(config)
    observed = job_queries.observe_wait(
        arguments.task_id,
        timeout_seconds=arguments.timeout_seconds,
        job_id=arguments.job_id,
        config=config,
        attempt=arguments.attempt,
        report=report.progress,
    )
    waited = observed.job
    text = out.job_line(waited)
    if waited.get("wait_timed_out"):
        text += " (wait timed out)"
    text = style.flow(text, style.columns())
    if arguments.result and waited["terminal"]:
        waited = job_queries.result_view(
            config, observed.task, waited, limit=DEFAULT_ARTIFACT_PAGE_BYTES
        )
        if not out.as_json:
            text = _wait_result_text(waited, text)
    out.read(waited, text)
    report.finish(waited, _report_failure(config, waited, task=observed.task))
    return EXIT_OK if waited.get("phase") == "succeeded" else EXIT_JOB_NOT_SUCCEEDED


def _wait_result_text(result: Mapping[str, Any], summary: str) -> str:
    page = result["page"]
    if not page["available"]:
        return f"{summary}\nResult unavailable."
    if page["complete"] and len(page["text"].splitlines()) <= 10:
        return f"{summary}\n{page['text']}"
    command = _job_read_command("result", result["task_id"], page, "--json")
    return f"{summary}\nResult page is partial. Read it with `{command}`."
