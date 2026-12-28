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
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import (
    agents,
    assignments,
    build_output,
    cloud,
    completion,
    job_commands,
    operator_view,
    owners,
    pools,
    resources,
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
from .exits import EXIT_JOB_NOT_SUCCEEDED, EXIT_OK, EXIT_REFUSED, EXIT_SUBSTRATE
from .github import GithubError
from .job_queries import JobError
from .lines import reverse_lines
from .operator_view import (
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
)
from .pueue import PueueError
from .worktree_cleanup import CleanupError
from .worktrees import WorktreeError

DEFAULT_EVENT_LINES = 40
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
    cloud.register(verbs, _output_arguments)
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

    job_commands.register(verbs, _output_arguments, _project_option)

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


def _select_project(
    config: Config, explicit: str | None, selector: str | None
) -> ProjectAdapter:
    return resolve_project(config, explicit or selector)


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
    if verb == "cloud":
        return cloud.dispatch(arguments, config, out)
    if verb == "agent":
        return agents.dispatch(arguments, config, out)
    if verb == "project":
        return _project(arguments, config, out)
    if verb == "job":
        return arguments.run(arguments, config, out)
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
