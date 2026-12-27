"""agentctl: an in-process CLI over pueue, Git, gh and bd.

Every verb runs to completion in this process, does what it was told, and
reports.

Reads print tables or JSON; native mutations print JSON and a summary line.
Worktree cleanup saves a recovery ref before removing a checkout.

The project is ``--project``, a leading positional that names a configured
project or a checkout path, or else the checkout enclosing the working
directory.

Exit status, the one table for the package:

  0  done
  1  refused (validation, policy, a missing object) or the action failed
  2  usage
  3  a tool agentctl drives failed (pueue, git, gh, bd, systemd)
  4  the waited job (``job wait``, ``job start --wait``) did not succeed
"""

from __future__ import annotations

import argparse
import difflib
import fcntl
import hashlib
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import (
    agents,
    assignments,
    build_output,
    completion,
    devloop_adoption,
    job_queries,
    launch,
    operator_view,
    owners,
    pools,
    pressure,
    pueue,
    resources,
    retention,
    run,
    style,
    worktree_cleanup,
)
from .build_output import BuildOutputError
from .config import (
    Config,
    ConfigError,
    load_config,
    operation_pool,
    resolve_project,
)
from .github import GithubError
from .job_queries import JobError
from .lines import reverse_lines
from .operator_view import (
    DEFAULT_JOB_ROWS,
    DETAIL,
    WRAP,
    Output,
    TaskReadError,
    local_clock,
    table,
)
from .projects import (
    ProjectAdapter,
    ProjectConfigError,
    ProjectEnvironmentError,
    ProjectOperation,
)
from .pueue import PueueError
from .worktree_cleanup import CleanupError
from .worktrees import WorktreeError

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2
EXIT_SUBSTRATE = 3
EXIT_JOB_NOT_SUCCEEDED = 4

DEFAULT_EVENT_LINES = 40
DEFAULT_ARTIFACT_PAGE_BYTES = 65_536
FOLLOW_POLL_SECONDS = 1.0
MAX_EVENT_LINE_BYTES = 1024 * 1024

_REFUSALS = (
    agents.AgentError,
    assignments.AssignmentError,
    ConfigError,
    JobError,
    TaskReadError,
    ProjectConfigError,
    ProjectEnvironmentError,
)
_SUBSTRATE_ERRORS = (
    BuildOutputError,
    CleanupError,
    GithubError,
    PueueError,
    WorktreeError,
)

PROJECT_HELP = "project id or checkout path (default: the checkout enclosing the working directory)"


def _output_arguments(target: argparse.ArgumentParser) -> None:
    """``--json`` after the verb; the root flag sets the default."""
    target.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print the document instead of a table",
    )


def _project_option(target: argparse.ArgumentParser) -> None:
    target.add_argument("--project", help=PROJECT_HELP)


def _job_id_option(target: argparse.ArgumentParser) -> None:
    target.add_argument(
        "--job-id",
        help="require the task ID to name this AgentCTL job",
    )


# Verbs agents reach for, by the command group they typed them in, and the
# verb agentctl has for that. The guess stays an error; the message names
# the command to run instead.
OTHER_SPELLINGS = {
    ("agentctl", "run"): "job start",
    ("agentctl", "op"): "job start",
    ("agentctl", "help"): "-h",
    ("agentctl job", "submit"): "start",
    ("agentctl job", "run"): "start",
    ("agentctl job", "log"): "logs",
    ("agentctl job", "status"): "get",
    ("agentctl job", "show"): "get",
    ("agentctl job", "cancel-all"): "cancel",
    ("agentctl project", "show"): "get",
    ("agentctl project", "ops"): "operations",
}
# Options other tools have, with what this command offers instead.
OTHER_OPTIONS = {
    "--tail": "page from the end with --offset (bytes), e.g. --offset -4096",
    "--follow": "block until it ends with agentctl job wait TASK_ID",
    "-f": "block until it ends with agentctl job wait TASK_ID",
}


class Parser(argparse.ArgumentParser):
    """An argument error that names the command or option to use instead."""

    def _verbs(self) -> list[str]:
        return [
            name
            for action in self._actions
            if isinstance(action, argparse._SubParsersAction)
            for name in action.choices
        ]

    def error(self, message: str):
        hint = ""
        if found := re.search(r"invalid choice: '([^']*)'", message):
            word = found.group(1)
            if instead := OTHER_SPELLINGS.get((self.prog, word)):
                hint = f"use {self.prog} {instead}"
            elif close := difflib.get_close_matches(word, self._verbs(), n=1):
                hint = f"use {self.prog} {close[0]}"
        elif "the following arguments are required" in message and re.search(
            r"required: (COMMAND|\w+_verb|verb|action)$", message
        ):
            # The required argument is the command itself; its internal name
            # means nothing to the reader.
            message = f"choose a command: {', '.join(self._verbs())}"
            hint = f"see {self.prog} -h"
        elif found := re.search(r"unrecognized arguments: (\S+)", message):
            if instead := OTHER_OPTIONS.get(found.group(1)):
                hint = instead
            else:
                hint = f"see {self.prog} -h"
        elif re.search(r"argument task_id: invalid int value", message):
            hint = (
                "TASK_ID is the number agentctl job list shows; "
                "an AgentCTL job ID goes in --job-id"
            )
        if hint:
            message += f"\n  {hint}"
        super().error(message)


def parser() -> argparse.ArgumentParser:
    root = Parser(
        prog="agentctl",
        description="Run engineering owners and jobs by project name. Inspect their terminals, results and checkouts.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Owners (shortcuts for agentctl agent VERB)
  start PROJECT NAME --brief '...'   launch a Claude/Codex owner on a brief
  ls                                 every owner and its state
  peek NAME                          print its screen once
  watch NAME                         follow read-only
  attach NAME                        type into it
                                     Ctrl-b then d leaves watch/attach

Quick start
  agentctl project list
  agentctl project instructions polylogue
  agentctl start polylogue archive --brief 'Unify read paths and verify the result'
  agentctl ls
  agentctl job start sinnix check_focused --wait
  agentctl view sinnix

Every command explains itself: agentctl COMMAND -h. Colour follows the
terminal; NO_COLOR=1 turns it off, FORCE_COLOR=1 forces it on.""",
    )
    root.add_argument(
        "--config", type=Path, help="agentctl.json (default /etc/sinnix/agentctl.json)"
    )
    root.add_argument(
        "--json", action="store_true", help="print the document instead of a table"
    )
    verbs = root.add_subparsers(dest="verb", required=True, title="commands")

    agents.register(verbs, _output_arguments)
    verbs.add_parser(
        "devloop",
        add_help=False,
        help="why a job or test run was slow, and whether it got slower: "
        "profile --task N, trend --task N, history --limit 5; "
        "adoption reports whether agents read this evidence",
    )
    gate = verbs.add_parser(
        "gate", help="check a committed revision in a fresh pinned Nix checkout"
    )
    check = gate.add_subparsers(dest="action", required=True).add_parser(
        "check", help="build and test one commit in a clean pinned checkout"
    )
    check.add_argument("--project", required=True)
    check.add_argument("--commit", required=True)
    check.add_argument(
        "--base",
        help="merge check: lint, build and the tests affected since the merge base with this commit",
    )
    check.add_argument("--fresh", action="store_true")
    _output_arguments(check)
    verbs.add_parser("completion", help="emit shell completion code").add_argument(
        "shell", choices=("bash", "zsh")
    )
    project = verbs.add_parser("project", help="the configured project descriptors")
    project_verbs = project.add_subparsers(dest="project_verb", required=True)
    _output_arguments(
        project_verbs.add_parser("list", help="show project IDs and checkouts")
    )
    path = project_verbs.add_parser(
        "path", help="print the registered checkout, project home or artifact directory"
    )
    path.add_argument("project", help="registered project ID")
    path.add_argument("kind", nargs="?", default="repo", choices=agents.PATH_KINDS)
    _output_arguments(path)
    guide = project_verbs.add_parser(
        "instructions",
        help="read AGENTS.md at fetched origin/master by ID or locally by path",
    )
    guide.add_argument("projects", metavar="PROJECT", nargs="+")
    _output_arguments(guide)
    for name, summary in (
        ("get", "the project's descriptor and operations as JSON"),
        (
            "operations",
            "the declared operations with pool, deadline and expected memory",
        ),
    ):
        one = project_verbs.add_parser(name, help=summary)
        one.add_argument("selector", nargs="?", metavar="project", help=PROJECT_HELP)
        _project_option(one)
        _output_arguments(one)

    owner_report = verbs.add_parser(
        "owners",
        help="each entry under the managed temporary root, the worktree roots "
        "and the compiler cache with the owner that removes it; marks the "
        "unowned and deletes nothing",
    )
    owner_report.add_argument(
        "--sizes", action="store_true", help="also measure each entry with du"
    )
    owner_report.add_argument(
        "--unowned", action="store_true", help="list only the entries with no owner"
    )
    _output_arguments(owner_report)

    worktree = verbs.add_parser(
        "worktree", help="retire completed checkouts, preserving their work"
    )
    worktree_verbs = worktree.add_subparsers(dest="worktree_verb", required=True)
    clean = worktree_verbs.add_parser(
        "clean",
        help="retire the selected published worktrees (--path) or every one of the "
        "project's (--all), or release selected checkouts with branches intact",
    )
    clean.add_argument("selector", nargs="?", metavar="project", help=PROJECT_HELP)
    clean.add_argument(
        "--path",
        action="append",
        type=Path,
        help="select this registered checkout (repeatable)",
    )
    clean.add_argument(
        "--all",
        action="store_true",
        help="consider every registered non-main worktree of the project",
    )
    clean.add_argument(
        "--checkout-only",
        action="store_true",
        help="remove the checkout and its cache while keeping its branch (requires --path)",
    )
    clean.add_argument(
        "--idle-days",
        type=float,
        metavar="N",
        help="also require the checkout to be unused for N days (Git activity, "
        "the checkout directory or its compiler target)",
    )
    _project_option(clean)
    _output_arguments(clean)
    output = worktree_verbs.add_parser(
        "build-output",
        help="what each checkout's build output occupies and when it was last "
        "used; with --expire-idle-days, remove it for idle checkouts",
    )
    output.add_argument(
        "--root",
        type=Path,
        action="append",
        help="examine only the checkouts in this directory instead of the "
        "registered worktree roots and every checkout with a compiler cache "
        "target (repeatable)",
    )
    output.add_argument(
        "--path",
        type=Path,
        action="append",
        help="limit the report and any expiry to this checkout under a worktree "
        "root or with a compiler cache target (repeatable)",
    )
    output.add_argument(
        "--expire-idle-days",
        type=float,
        metavar="N",
        help="select the build output of checkouts unused for N days: never "
        "sources, never the checkout, never one with a live job or process; "
        "a locked checkout loses only a compiler target older than the default "
        "branch's current dependencies",
    )
    output.add_argument(
        "--apply",
        action="store_true",
        help="remove what was selected (default: list it)",
    )
    _output_arguments(output)

    job = verbs.add_parser("job", help="declared operations as pueue tasks")
    job_verbs = job.add_subparsers(dest="job_verb", required=True)
    start = job_verbs.add_parser(
        "start", help="queue a declared operation (optionally wait for it)"
    )
    start.add_argument(
        "target",
        nargs="+",
        metavar="[project] operation [-- args]",
        help="the operation, optionally preceded by its project; "
        "arguments after -- are appended to the declared exec",
    )
    _project_option(start)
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
        "descriptor's bound (e.g. MemoryMax=2G); jobs never swap",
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
    _output_arguments(start)
    listing = job_verbs.add_parser(
        "list", help=f"the newest {DEFAULT_JOB_ROWS} tasks, newest first"
    )
    listing.add_argument("--project", help="filter by project id")
    listing.add_argument("--active", action="store_true", help="only unfinished tasks")
    listing.add_argument(
        "--all", action="store_true", help="every task, not just the newest"
    )
    _output_arguments(listing)
    snapshot = job_verbs.add_parser(
        "snapshot", help="bounded groups and jobs from one pueue status response"
    )
    snapshot.add_argument("--limit", type=int, default=DEFAULT_JOB_ROWS)
    _output_arguments(snapshot)
    for name, summary in (
        ("get", "one job's state: why it waits, how it ended, what failed"),
        ("logs", "a page of the job's output log"),
        ("result", "a page of the job's result artifact"),
        ("cancel", "stop a queued or running job"),
        ("retry", "run a finished job's launch again"),
    ):
        one = job_verbs.add_parser(name, help=summary)
        one.add_argument("task_id", type=int)
        _job_id_option(one)
        if name == "retry":
            one.add_argument(
                "--interrupted-start",
                help="retry only a killed, reboot-retryable attempt with this saved start timestamp",
            )
        if name in {"get", "logs", "result"}:
            one.add_argument(
                "--attempt", type=int, help="execution attempt (latest by default)"
            )
        if name == "cancel":
            one.add_argument(
                "--actor", help="declared requester; defaults to the OS user"
            )
            one.add_argument(
                "--reason", help="reason retained with the cancellation request"
            )
            one.add_argument(
                "--expected-attempt",
                type=int,
                help="refuse if the selected launch has advanced to another attempt",
            )
        if name == "get":
            one.add_argument("--attempt-offset", type=int, default=0)
            one.add_argument("--attempt-limit", type=int, default=100)
        if name in {"logs", "result"}:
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
                help="put the page's exact bytes in page.base64, not page.text"
                if name == "result"
                else "return the page's exact bytes as base64, not text",
            )
        _output_arguments(one)
    clean = job_verbs.add_parser(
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
    _output_arguments(clean)
    wait = job_verbs.add_parser(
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
    _output_arguments(wait)

    assignment = verbs.add_parser(
        "assignment",
        help="record results for the assignments of the job this runs in",
    )
    assignment_verbs = assignment.add_subparsers(dest="assignment_verb", required=True)
    done = assignment_verbs.add_parser(
        "done", help="record a finished assignment; a finished one is never replaced"
    )
    done.add_argument("assignment_id")
    done.add_argument(
        "--result",
        metavar="FILE",
        help="UTF-8 text to keep as the result; - reads standard input",
    )
    failed = assignment_verbs.add_parser(
        "failed", help="record why an assignment did not finish; a retry runs it again"
    )
    failed.add_argument("assignment_id")
    failed.add_argument("--reason", required=True)
    assignment_verbs.add_parser(
        "pending", help="the assignments with no finished result, one per line"
    )
    show = assignment_verbs.add_parser(
        "result", help="the result recorded for a finished assignment"
    )
    show.add_argument("assignment_id")
    for one in assignment_verbs.choices.values():
        one.add_argument(
            "--directory",
            type=Path,
            help="the job's assignment directory "
            f"(default: ${assignments.ENVIRONMENT_VARIABLE}, set inside the job)",
        )
        _output_arguments(one)

    view = verbs.add_parser("view", help="the operator screen")
    view.add_argument("selector", nargs="?", metavar="project", help=PROJECT_HELP)
    _project_option(view)
    _output_arguments(view)

    events = verbs.add_parser(
        "events", help="the event log: started and finished tasks"
    )
    events_verbs = events.add_subparsers(dest="events_verb", required=True)
    tail = events_verbs.add_parser(
        "tail", help="the newest events, optionally following"
    )
    tail.add_argument("--lines", type=int, default=DEFAULT_EVENT_LINES)
    tail.add_argument("--follow", action="store_true")
    tail.add_argument("--project", help="filter by project id")
    _output_arguments(tail)

    pool_commands = verbs.add_parser(
        "pools", help="the declared parallelism of every pueue group"
    )
    pool_verbs = pool_commands.add_subparsers(dest="pools_verb", required=True)
    _output_arguments(
        pool_verbs.add_parser(
            "apply", help="write the declared pool widths into the running pueued"
        )
    )

    _document(root)
    return root


# Worked examples shown under each command group's help.
EXAMPLES = {
    "agentctl project": """Examples
  agentctl project list
  agentctl project operations sinnix
  agentctl project path polylogue analysis
  agentctl project instructions polylogue sinex""",
    "agentctl job": """Examples
  agentctl job start sinnix check_focused --wait
  agentctl job start polylogue focused -- -p polylogue-store
  agentctl job list --active
  agentctl job logs 22382 --offset -4096
  agentctl job wait 22382 --result

Writes (start, cancel, retry, clean) print their JSON document on stdout and
one summary line on stderr; append >/dev/null to read only the summary.""",
    "agentctl worktree": """Examples
  agentctl worktree clean polylogue --all          retire every merged checkout
  agentctl worktree clean sinex --checkout-only --path DIR   keep the branch
  agentctl worktree build-output --expire-idle-days 7        dry run; add --apply""",
    "agentctl events": """Examples
  agentctl events tail --follow --project sinex""",
}


def _document(parser: argparse.ArgumentParser) -> None:
    """Make every level of the command tree explain itself.

    A subcommand's one-line help becomes its description, groups carry
    worked examples. A mistyped command is Parser.error's: Python's own
    suggestion goes by spelling alone ("status" -> "start").
    """
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        action.metavar = action.metavar or "COMMAND"
        summaries = {choice.dest: choice.help for choice in action._choices_actions}
        for name, child in action.choices.items():
            if child.description is None and summaries.get(name):
                child.description = (
                    summaries[name][0].upper() + summaries[name][1:] + "."
                )
            if child.prog in EXAMPLES and child.epilog is None:
                child.formatter_class = argparse.RawDescriptionHelpFormatter
                child.epilog = EXAMPLES[child.prog]
            _document(child)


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


def _select_project(
    config: Config, explicit: str | None, selector: str | None
) -> ProjectAdapter:
    return resolve_project(config, explicit or selector)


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


def _job(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    verb = arguments.job_verb
    if verb == "start":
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
                    "another activation holds the queue: "
                    + launch.announcement_line(row),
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
                _report_failure(
                    config, started, task=observed.task if observed else None
                ),
            )
        if started.get("terminal") or started.get("wait_timed_out"):
            return (
                EXIT_OK
                if started.get("phase") == "succeeded"
                else EXIT_JOB_NOT_SUCCEEDED
            )
        return EXIT_OK
    if verb == "list":
        rows = job_queries.list_jobs(arguments.project)
        if arguments.active:
            rows = [row for row in rows if not row["terminal"]]
        rows.sort(key=lambda row: row["task_id"], reverse=True)
        if not arguments.all:
            rows = rows[:DEFAULT_JOB_ROWS]
        out.read(rows, out.jobs_table(rows))
        return EXIT_OK
    if verb == "snapshot":
        snapshot = job_queries.snapshot_jobs(arguments.limit, config)
        out.read(snapshot, out.jobs_table(snapshot["jobs"]))
        return EXIT_OK
    if verb == "get":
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
    if verb == "logs":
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
                    verb,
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
    if verb == "result":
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
                verb,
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
    if verb == "cancel":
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
    if verb == "clean":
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
    if verb == "retry":
        job = launch.retry(
            config,
            arguments.task_id,
            arguments.job_id,
            interrupted_start=arguments.interrupted_start,
        )
        out.write(job, out.job_line(job))
        return EXIT_OK
    if verb == "wait":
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
    raise AssertionError(verb)


def _wait_result_text(result: Mapping[str, Any], summary: str) -> str:
    page = result["page"]
    if not page["available"]:
        return f"{summary}\nResult unavailable."
    if page["complete"] and len(page["text"].splitlines()) <= 10:
        return f"{summary}\n{page['text']}"
    command = _job_read_command("result", result["task_id"], page, "--json")
    return f"{summary}\nResult page is partial. Read it with `{command}`."


def _event_line(event: Mapping[str, Any]) -> str:
    if event.get("kind") == "event-gap":
        return (
            f"event gap: {event.get('reason', 'unavailable')} ({event.get('record_bytes', 'unknown')} bytes); "
            "project/job attribution unavailable"
        )
    stamp = local_clock(event.get("emitted_at"), seconds=True)
    kind = str(event.get("kind") or "")
    if kind == "queue-task":
        label = str(event.get("label") or "")
        task = f" (task {event['task_id']})" if event.get("task_id") is not None else ""
        if event.get("phase") == "started":
            return f"{stamp} {label} started{task}"
        outcome = str(event.get("outcome") or "")
        exit_code = event.get("exit_code")
        return f"{stamp} {label} finished {outcome}{f' exit {exit_code}' if exit_code not in (None, '', '0', 0) else ''}{task}"
    if kind == "pressure":
        return f"{stamp} pressure {event.get('action')} {event.get('group') or ''}".rstrip()
    detail = " ".join(
        f"{key}={value}"
        for key, value in sorted(event.items())
        if key not in {"kind", "emitted_at", "schema_version"}
        and not isinstance(value, (dict, list))
    )
    return f"{stamp} {kind} {detail}"


def _event_gap(reason: str, record_bytes: int) -> str:
    """A reader disposition, not an invented lifecycle event or project."""
    return json.dumps(
        {
            "schema_version": 1,
            "kind": "event-gap",
            "reason": reason,
            "record_bytes": record_bytes,
            "scope": "unattributed",
        },
        separators=(",", ":"),
    )


def _decode_event_line(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return _event_gap("invalid_utf8", len(raw))


def _last_matching_lines(
    handle: Any, count: int, wanted: Callable[[str], bool]
) -> list[str]:
    """The last ``count`` complete lines accepted by ``wanted``, oldest first.

    Reads the file backwards in fixed blocks, so memory is bounded by
    ``count`` lines plus one block regardless of the file's size.
    """
    if count <= 0:
        return []
    found: list[str] = []
    for raw, size in reverse_lines(handle, max_line=MAX_EVENT_LINE_BYTES):
        if raw is None:
            found.append(_event_gap("oversized_record", size))
        elif wanted(line := _decode_event_line(raw)):
            found.append(line)
        if len(found) == count:
            break
    found.reverse()
    return found


def _events(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    spool = config.event_spool
    project = arguments.project
    follow_lock: int | None = None
    if arguments.follow:
        config.state_dir.mkdir(parents=True, exist_ok=True)
        identity = hashlib.sha256((project or "all").encode()).hexdigest()[:16]
        follow_lock = os.open(
            config.state_dir / f"events-follow-{identity}.lock",
            os.O_CREAT | os.O_RDWR,
            0o600,
        )
        try:
            fcntl.flock(follow_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(follow_lock)
            print(
                "agentctl: an event follow for this project is already running",
                file=sys.stderr,
            )
            return EXIT_REFUSED

    def wanted(line: str) -> bool:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            return True
        if not isinstance(event, Mapping) or event.get("kind") == "event-gap":
            # A rejected record cannot safely be assigned to a project.
            return True
        if project is None:
            return True
        if isinstance(event.get("project"), str):
            return event["project"] == project
        return str(event.get("label") or "").startswith(project + ":")

    def show(line: str) -> None:
        line = line.rstrip("\n")
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            line = _event_gap("invalid_json", len(line.encode("utf-8")))
            event = json.loads(line)
        if not isinstance(event, Mapping):
            line = _event_gap("non_object_record", len(line.encode("utf-8")))
            event = json.loads(line)
        print(line if out.as_json else _event_line(event), flush=True)

    try:
        with spool.open("rb") as handle:
            # The spool is append-only and unbounded; memory stays at the
            # requested line count however large it grows.
            for line in _last_matching_lines(handle, arguments.lines, wanted):
                show(line)
            if not arguments.follow:
                return EXIT_OK
            handle.seek(0, os.SEEK_END)
            pending = b""
            oversized_bytes = 0
            while True:
                chunk = handle.read(64 * 1024)
                if not chunk:
                    time.sleep(FOLLOW_POLL_SECONDS)
                    continue
                for part in chunk.splitlines(keepends=True):
                    if oversized_bytes:
                        oversized_bytes += len(part)
                        if part.endswith(b"\n"):
                            show(_event_gap("oversized_record", oversized_bytes - 1))
                            oversized_bytes = 0
                        continue
                    size = len(pending) + len(part) - int(part.endswith(b"\n"))
                    if size > MAX_EVENT_LINE_BYTES:
                        pending = b""
                        if part.endswith(b"\n"):
                            show(_event_gap("oversized_record", size))
                        else:
                            oversized_bytes = size
                        continue
                    pending += part
                    if pending.endswith(b"\n"):
                        line = _decode_event_line(pending[:-1])
                        pending = b""
                        if wanted(line):
                            show(line)
    except FileNotFoundError:
        print(f"agentctl: no event spool at {spool}", file=sys.stderr)
        return EXIT_REFUSED
    except KeyboardInterrupt:
        return EXIT_OK
    finally:
        if follow_lock is not None:
            os.close(follow_lock)


def _project(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    if arguments.project_verb == "path":
        path = agents.project_path(config, arguments.project, arguments.kind)
        out.read(
            {"project": arguments.project, "kind": arguments.kind, "path": str(path)},
            str(path),
        )
        return EXIT_OK
    if arguments.project_verb == "instructions":
        guides = [
            agents.project_guide(config, selector) for selector in arguments.projects
        ]
        lines = []
        for guide in guides:
            source = guide["path"]
            if "revision" in guide:
                source += f" @ origin/master ({guide['revision']})"
            lines.append(f"== {source} ==\n{guide['content']}")
        out.read(guides, "\n".join(lines))
        return EXIT_OK
    if arguments.project_verb == "list":
        catalog = config.catalog()
        document = {
            "projects": catalog.list(),
            "unavailable": [
                {"root": root, "reason": reason}
                for root, reason in sorted(catalog.unavailable.items())
            ],
        }
        lines = (
            [
                table(
                    ("project", "root"),
                    [(row["id"], row["root"]) for row in document["projects"]],
                    fit={1: DETAIL},
                )
            ]
            if document["projects"]
            else []
        )
        lines.extend(
            f"{'(out of service)':14} {row['root']}: {row['reason']}"
            for row in document["unavailable"]
        )
        out.read(document, "\n".join(lines) or "(no projects configured)")
        return EXIT_OK
    project = _select_project(config, arguments.project, arguments.selector)
    rows = []
    # Measured successes are an estimate, not a limit: a declared operation
    # runs without a deadline.
    histories = resources.histories(
        config, project.project_id, [op.name for op in project.operations]
    )
    for operation in project.operations:
        history = histories[operation.name]
        rows.append(
            {
                **operation.catalog_row(),
                "pool": operation_pool(config, project.project_id, operation.name),
                "median_seconds": history.median_seconds,
                "samples": len(history.durations),
            }
        )
    if arguments.project_verb == "get":
        out.read({**project.catalog_row(), "operations": rows})
        return EXIT_OK
    text = table(
        ("operation", "pool", "result", "median", "description"),
        [
            (
                row["name"],
                row["pool"],
                row["result"],
                f"{row['median_seconds']:.0f}s" if row["samples"] else "unmeasured",
                row["description"],
            )
            for row in rows
        ],
        fit={4: WRAP},
    )
    if rows:
        text += "\n" + style.muted(
            f"commands and unit properties: agentctl project get {project.project_id}"
        )
    out.read(rows, text)
    return EXIT_OK


def _assignment(arguments: argparse.Namespace, out: Output) -> int:
    directory = arguments.directory or (
        Path(value)
        if (value := os.environ.get(assignments.ENVIRONMENT_VARIABLE))
        else None
    )
    if directory is None:
        raise assignments.AssignmentError(
            "no assignment directory: run inside a job started with --assignments "
            "or pass --directory"
        )
    verb = arguments.assignment_verb
    name = getattr(arguments, "assignment_id", None)
    if verb == "done":
        text: str | None = None
        if arguments.result == "-":
            text = sys.stdin.read()
        elif arguments.result is not None:
            try:
                text = Path(arguments.result).read_text()
            except (OSError, UnicodeDecodeError) as error:
                raise assignments.AssignmentError(
                    f"cannot read the result {arguments.result}: {error}"
                ) from error
        assignments.record_done(directory, name, text)
        out.write({"assignment": name, "state": "done"}, f"{name}: done")
        return EXIT_OK
    if verb == "failed":
        assignments.record_failed(directory, name, arguments.reason)
        out.write({"assignment": name, "state": "failed"}, f"{name}: failed")
        return EXIT_OK
    if verb == "pending":
        waiting = assignments.pending(directory)
        out.read({"pending": waiting}, "\n".join(waiting))
        return EXIT_OK
    if verb == "result":
        recorded = assignments.result(directory, name)
        out.read({"assignment": name, "result": recorded}, recorded or "")
        return EXIT_OK
    raise AssertionError(verb)


def _dispatch(arguments: argparse.Namespace, config: Config, out: Output) -> int:
    verb = arguments.verb
    if verb == "gate":
        from . import gate

        receipt = gate.check(config, arguments)
        out.read(
            receipt,
            f"gate {receipt['commit']} {receipt['outcome']} task {receipt['task_id']} job {receipt['job_id']}",
        )
        return EXIT_OK if receipt["verified"] else EXIT_JOB_NOT_SUCCEEDED
    if verb == "agent":
        return agents.dispatch(arguments, config, out)
    if verb == "project":
        return _project(arguments, config, out)
    if verb == "job":
        return _job(arguments, config, out)
    if verb == "worktree":
        if arguments.worktree_verb == "clean":
            project = _select_project(config, arguments.project, arguments.selector)
            cleaned = worktree_cleanup.clean(
                config,
                project,
                paths=arguments.path,
                checkout_only=arguments.checkout_only,
                idle_days=arguments.idle_days,
            )
            kept = [f"{row['branch']}: {row['reason']}" for row in cleaned["kept"]]
            out.write(
                cleaned,
                f"removed {len(cleaned['removed'])} worktree(s)"
                + (f"\nkept: {'; '.join(kept)}" if kept else ""),
            )
            return EXIT_OK
        if arguments.worktree_verb == "build-output":
            if arguments.expire_idle_days is None:
                if arguments.apply:
                    raise JobError("--apply needs --expire-idle-days")
                listing = build_output.report(
                    config, roots=arguments.root, paths=arguments.path
                )
                out.read(listing, build_output.render_report(listing))
                return EXIT_OK

            expired = build_output.expire(
                config,
                idle_days=arguments.expire_idle_days,
                apply=arguments.apply,
                roots=arguments.root,
                paths=arguments.path,
            )
            out.write(expired, build_output.render_expiry(expired))
            return EXIT_OK
        raise AssertionError(arguments.worktree_verb)
    if verb == "owners":
        listing = owners.report(
            config, sizes=arguments.sizes, unowned_only=arguments.unowned
        )
        out.read(listing, owners.render(listing))
        return EXIT_OK
    if verb == "view":
        project = _select_project(config, arguments.project, arguments.selector)
        snapshot = operator_view.collect(config, project, now=out.now)
        out.read(snapshot.to_dict(), operator_view.render(snapshot))
        return EXIT_OK
    if verb == "events":
        return _events(arguments, config, out)
    if verb == "pools":
        if not config.pools:
            raise ConfigError(f"{config.config_path} declares no pools")
        applied = pools.apply(config.pools)
        out.write(
            applied,
            f"pools: created {len(applied['created'])}, "
            f"resized {len(applied['resized'])}, "
            f"unchanged {len(applied['unchanged'])}",
        )
        return EXIT_OK
    raise AssertionError(verb)


def main(argv: Sequence[str] | None = None) -> int:
    words = list(sys.argv[1:] if argv is None else argv)
    if words[:1] == ["__complete"]:
        return completion.complete(parser(), words[1:])
    if words[:1] == ["devloop"]:
        # Its own grammar, and no config: evidence stays readable without it.
        from . import devloop

        return devloop.public_main(words[1:])
    words = completion.expand(words)
    # Job start forwards arguments after a bare `--` to its operation,
    # wherever the options before it ended up. Other verbs reject them.
    extra: list[str] = []
    if "--" in words:
        cut = words.index("--")
        extra, words = words[cut + 1 :], words[:cut]
    command_parser = parser()
    if not words:
        command_parser.print_help()
        return EXIT_OK
    arguments = command_parser.parse_args(words)
    if extra and not (arguments.verb == "job" and arguments.job_verb == "start"):
        command_parser.error("arguments after -- are only supported by job start")
    if (
        arguments.verb == "worktree"
        and arguments.worktree_verb == "clean"
        and arguments.checkout_only
        and not arguments.path
    ):
        command_parser.error("--checkout-only requires at least one --path")
    if (
        arguments.verb == "worktree"
        and arguments.worktree_verb == "clean"
        and bool(arguments.path) == arguments.all
    ):
        command_parser.error(
            "worktree clean needs either --path CHECKOUT or --all, not both"
        )
    arguments.extra = extra
    out = Output(as_json=arguments.json)
    try:
        if arguments.verb == "completion":
            print(completion.script(arguments.shell), end="")
            return EXIT_OK
        if arguments.verb == "assignment":
            # A worker inside a job records results without agentctl's config.
            return _assignment(arguments, out)
        config = load_config(arguments.config)
        return _dispatch(arguments, config, out)
    except _REFUSALS as error:
        _report_error(error, out)
        return EXIT_REFUSED
    except _SUBSTRATE_ERRORS as error:
        _report_error(error, out)
        return EXIT_SUBSTRATE


def _report_error(error: Exception, out: Output) -> None:
    if out.as_json:
        print(json.dumps({"error": str(error)}, sort_keys=True))
        return
    print(
        style.flow(
            f"{style.bad('agentctl:', sys.stderr)} {error}", style.columns(sys.stderr)
        ),
        file=sys.stderr,
    )


if __name__ == "__main__":  # pragma: no cover - console entry point
    raise SystemExit(main())
