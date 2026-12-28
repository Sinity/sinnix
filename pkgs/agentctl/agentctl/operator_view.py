"""What the operator reads: the one screen, and the CLI's output.

Assembled from `pueue status --json` and `bd ready --json`, each read from
its owner on every call; rendered as text in local time. Nothing in this
module dispatches.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import job_queries, pueue, style
from .config import Config
from .job_queries import job_view
from .limits import CALL_TIMEOUT_SECONDS
from .projects import ProjectAdapter
from .pueue import PueueError, Task

MAX_READY_SHOWN = 8
MAX_FAILED_SHOWN = 6
# A failure older than this has been seen; the screen shows recent ones.
ATTENTION_SECONDS = 6 * 3_600
# Bead types the ready list leaves out: neither is a unit of work.
UNREADY_TYPES = frozenset({"epic", "decision"})
DEFAULT_JOB_ROWS = 40


class TaskReadError(ValueError):
    """`bd ready` failed or returned something other than a list of beads."""


def ready_beads(root: Path, executable: str = "bd") -> list[Mapping[str, Any]]:
    """Beads' ready list for the project; `bd` finds its database from the cwd."""
    try:
        result = subprocess.run(
            [executable, "ready", "--limit", "0", "--json"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
            timeout=CALL_TIMEOUT_SECONDS,
        )
        value = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError) as error:
        raise TaskReadError(f"bd ready failed in {root}") from error
    except json.JSONDecodeError as error:
        raise TaskReadError("bd ready returned invalid JSON") from error
    if not isinstance(value, list) or any(
        not isinstance(item, Mapping) for item in value
    ):
        raise TaskReadError("bd ready returned an invalid bead list")
    return value


# ---------------------------------------------------------------- screen


@dataclass(frozen=True)
class Snapshot:
    project_id: str
    now: datetime
    tasks: tuple[Task, ...]
    groups: Mapping[str, str]
    ready: tuple[Mapping[str, Any], ...]
    errors: tuple[str, ...] = field(default_factory=tuple)
    # Whether `tasks` is the queue's answer.
    queue_read: bool = True
    # Global active counts and nominal width from the same queue response.
    # Missing metadata is unknown, never inferred from project-only tasks.
    global_groups: Mapping[str, Mapping[str, int | None]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "sinnix.agentctl.view.v4",
            "project": self.project_id,
            "at": self.now.isoformat(),
            "queue_read": self.queue_read,
            "groups": {
                name: {
                    "status": status,
                    "scope": "project",
                    **_group_counts(self.tasks, name),
                    "global": self.global_groups.get(name) if self.queue_read else None,
                }
                for name, status in sorted(self.groups.items())
            },
            "jobs": [job_view(task) for task in self.tasks],
            "ready": [
                {
                    "id": bead.get("id"),
                    "title": bead.get("title"),
                    "type": bead.get("issue_type"),
                }
                for bead in self.ready
            ],
            "errors": list(self.errors),
        }


def recent(stamp: str | None, now: datetime) -> bool:
    """Whether ``stamp`` lies within the attention window before ``now``."""
    moment = parse_stamp(stamp)
    return moment is not None and (now - moment).total_seconds() <= ATTENTION_SECONDS


def parse_stamp(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        value = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def age(stamp: str | None, now: datetime) -> str:
    moment = parse_stamp(stamp)
    if moment is None:
        return "?"
    return span((now - moment).total_seconds())


def span(value: float) -> str:
    seconds = max(int(value), 0)
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60}m"
    if seconds < 172800:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}"
    return f"{seconds // 86400}d"


# Phases whose output says what went wrong.
FAILED_PHASES = frozenset(
    {
        "failed",
        "timeout",
        "out-of-memory",
        "vanished",
        "refused",
        "launch-failed",
        "incomplete",
    }
)


def _time_split(job: Mapping[str, Any]) -> str:
    """Where a finished job's time went: in the queue, waiting in its wrapper
    for the host (the compile turn, a measurement) and running its command,
    after the wait of the script that started it. Empty when it only ran."""
    outcome = job.get("outcome")
    if not isinstance(outcome, Mapping):
        return ""
    queued_at, started_at = (
        parse_stamp(job.get("enqueued_at")),
        parse_stamp(job.get("started_at")),
    )
    queued = (started_at - queued_at).total_seconds() if queued_at and started_at else 0
    waited = outcome.get("admission_seconds") or 0
    ran = outcome.get("duration_seconds")
    entry = outcome.get("entry_wait_seconds") or 0
    if ran is None or max(queued, waited, entry) < 1:
        return ""
    parts = [f"script waited {span(entry)}"] if entry >= 1 else []
    if queued >= 1:
        parts.append(f"queued {span(queued)}")
    if waited >= 1:
        parts.append(f"waited {span(waited)}")
    return ", ".join([*parts, f"ran {span(ran)}"])


def local_clock(stamp: str | None, *, seconds: bool = False) -> str:
    moment = parse_stamp(stamp)
    if moment is None:
        return "?"
    return moment.astimezone().strftime("%H:%M:%S" if seconds else "%H:%M")


def _group_counts(
    tasks: Sequence[Task],
    group: str,
) -> dict[str, int]:
    counts = Counter(
        task.status.lower()
        for task in tasks
        if task.group == group and not task.terminal
    )
    return {
        "running": counts.get("running", 0),
        "queued": counts.get("queued", 0),
        "paused": counts.get("paused", 0),
        "stashed": counts.get("stashed", 0),
    }


def collect(
    config: Config, project: ProjectAdapter, *, now: datetime | None = None
) -> Snapshot:
    errors: list[str] = []
    prefix = f"{project.project_id}:"
    queue_read = True
    try:
        queue = pueue.status()
        every = tuple(sorted(queue.tasks.values(), key=lambda item: item.task_id))
        groups = {
            name: str(detail.get("status") or "")
            for name, detail in queue.groups.items()
        }
        global_groups: dict[str, dict[str, int | None]] = {}
        for name, detail in queue.groups.items():
            parallel = detail.get("parallel_tasks")
            global_groups[name] = {
                **_group_counts(every, name),
                "parallel": parallel
                if isinstance(parallel, int) and not isinstance(parallel, bool)
                else None,
            }
        tasks = tuple(task for task in every if task.label.startswith(prefix))
    except PueueError as error:
        tasks, groups, queue_read = (), {}, False
        global_groups = {}
        errors.append(f"pueue: {error}")
    try:
        ready = tuple(
            bead
            for bead in ready_beads(project.root)
            if str(bead.get("issue_type") or "") not in UNREADY_TYPES
        )
    except TaskReadError as error:
        ready = ()
        errors.append(f"bd: {error}")
    return Snapshot(
        project_id=project.project_id,
        now=now or datetime.now(UTC),
        tasks=tasks,
        groups=groups,
        ready=ready,
        errors=tuple(errors),
        queue_read=queue_read,
        global_groups=global_groups,
    )


def accent(value: str) -> str:
    return style.heading(value)


# How a column gives way when a table is wider than the terminal.
KEEP = "keep"  # always a column, never cut
WRAP = "wrap"  # prose: continues on aligned lines, or under the row if too narrow
DETAIL = "detail"  # an exact reference: a labelled, whole line under its row
TERMINAL: Any = object()  # width sentinel: measure stdout
# Past this many lines a wrapped cell reads as a ragged strip; the column
# moves under its row instead.
MAX_WRAP_LINES = 4
MIN_WRAP_WIDTH = 24
BELOW = "    "


def table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    paint: Mapping[int, Callable[[str], str]] | None = None,
    *,
    fit: Mapping[int, str] | None = None,
    width: int | None = TERMINAL,
) -> str:
    """Aligned columns within ``width`` cells; the last column is never padded.

    ``paint`` colours the cells of the given column indexes; widths count
    only visible cells, so painted columns stay aligned. Without a width
    (a pipe) every row stays on one line. When the natural layout is too
    wide, ``fit`` decides how columns give way: DETAIL columns move, from
    the right, to labelled lines under their row, whole and copyable; then
    WRAP columns share the squeeze and continue on aligned lines; one
    that still cannot fit, or would need more than MAX_WRAP_LINES, moves
    under its row as indented text, labelled unless it is the table's last
    column. KEEP columns (the default) never move or get cut.
    """
    if width is TERMINAL:
        width = style.columns()
    paint = paint or {}
    fit = fit or {}
    cells = [[str(value) for value in row] for row in rows]
    widths = [style.width(header) for header in headers]
    for row in cells:
        for index, value in enumerate(row):
            widths[index] = max(widths[index], style.width(value))
    shown = list(range(len(headers)))
    below: list[int] = []

    def total() -> int:
        return sum(widths[index] for index in shown) + 2 * (len(shown) - 1)

    if width is not None:
        for index in reversed(range(len(headers))):
            if total() <= width:
                break
            if fit.get(index) == DETAIL and len(shown) > 1:
                shown.remove(index)
                below.insert(0, index)
        natural = list(widths)
        wrapping = [index for index in shown if fit.get(index) == WRAP]
        floors = {
            index: max(
                [style.width(headers[index])]
                + [style.width(word) for row in cells for word in row[index].split(" ")]
            )
            for index in wrapping
        }
        while wrapping and total() > width:
            for index in wrapping:
                widths[index] = natural[index]
            excess = total() - width
            # Narrow the widest wrapping column a cell at a time, so the
            # squeeze is shared rather than one column taking all of it.
            while excess > 0:
                open_ = [i for i in wrapping if widths[i] > floors[i]]
                if not open_:
                    break
                widest = max(open_, key=lambda i: widths[i])
                widths[widest] -= 1
                excess -= 1
            height = {
                i: max((len(style.wrap(row[i], widths[i])) for row in cells), default=1)
                for i in wrapping
            }
            if excess <= 0 and max(height.values()) <= MAX_WRAP_LINES:
                break
            victim = (
                max(wrapping, key=lambda i: natural[i])
                if excess > 0
                else max(wrapping, key=lambda i: height[i])
            )
            wrapping.remove(victim)
            widths[victim] = natural[victim]
            if len(shown) > 1:
                shown.remove(victim)
                below.append(victim)
        below.sort()

    def piece(index: int, value: str, limit: int) -> list[str]:
        lines = style.wrap(value, limit) if style.width(value) > limit else [value]
        if index not in paint:
            return lines
        painted = paint[index](value)
        if len(lines) == 1:
            return [painted]
        return [style.repaint(painted, value, line) for line in lines]

    last = shown[-1]
    references = [index for index in below if fit.get(index) == DETAIL]
    label_width = max((style.width(headers[i]) for i in references), default=0)

    def present(row: Sequence[str]) -> list[int]:
        return [i for i in references if row[i] not in ("", "-")]

    def joined(row: Sequence[str]) -> str:
        return BELOW + "  ".join(f"{headers[i]} {row[i]}" for i in present(row))

    # One line of references per row only if every row's fits, so the
    # rows below read alike.
    one_line = width is None or all(style.width(joined(row)) <= width for row in cells)

    def under(row: Sequence[str]) -> list[str]:
        out: list[str] = []

        def labelled(index: int, pad: int) -> str:
            value = paint[index](row[index]) if index in paint else row[index]
            return f"{style.muted(headers[index].ljust(pad))} {value}"

        if present(row) and one_line:
            out.append(BELOW + "  ".join(labelled(i, 0) for i in present(row)))
        else:
            out.extend(BELOW + labelled(i, label_width) for i in present(row))
        for index in below:
            if fit.get(index) == WRAP and row[index] not in ("", "-"):
                label = "" if index == len(headers) - 1 else headers[index] + " "
                limit = max((width or 0) - len(BELOW) - len(label), MIN_WRAP_WIDTH)
                lines = piece(index, row[index], limit)
                out.append(BELOW + style.muted(label) + lines[0])
                out.extend(BELOW + " " * len(label) + line for line in lines[1:])
        return out

    def emit(row: Sequence[str], header: bool = False) -> list[str]:
        columns = {
            index: [row[index]] if header else piece(index, row[index], widths[index])
            for index in shown
        }
        out = []
        for line in range(max(len(lines) for lines in columns.values())):
            parts = []
            for index in shown:
                lines = columns[index]
                value = lines[line] if line < len(lines) else ""
                if index != last:
                    value += " " * (widths[index] - style.width(value))
                parts.append(value)
            out.append("  ".join(parts).rstrip())
        return out if header else out + under(row)

    lines = [accent(emit(list(headers), header=True)[0])]
    for row in cells:
        lines.extend(emit(row))
    return "\n".join(lines)


def render(snapshot: Snapshot, width: int | None = TERMINAL) -> str:
    if width is TERMINAL:
        width = style.columns()
    inner = None if width is None else max(width - 2, 20)
    now = snapshot.now
    lines = [
        style.heading(
            f"== {snapshot.project_id} at {now.astimezone().strftime('%Y-%m-%d %H:%M')}"
        )
    ]
    lines.extend(style.bad(f"  ! {error}") for error in snapshot.errors)

    group_rows = []
    for group, status in sorted(snapshot.groups.items()):
        counts = _group_counts(snapshot.tasks, group)
        detail = " ".join(
            f"{count} {state}" for state, count in counts.items() if count
        )
        global_counts = (
            snapshot.global_groups.get(group) if snapshot.queue_read else None
        )
        if global_counts is None:
            global_detail = "unknown"
        else:
            global_detail = (
                " ".join(
                    f"{global_counts[state]} {state}"
                    for state in ("running", "queued", "paused", "stashed")
                    if global_counts.get(state)
                )
                or "idle"
            )
            parallel = global_counts.get("parallel")
            global_detail += f", parallel {parallel if parallel is not None else '?'}"
        group_rows.append(
            (
                group,
                global_detail,
                f"{detail or 'idle'}{' PAUSED' if status == 'Paused' else ''}",
            )
        )
    if group_rows:
        lines.append(style.heading("== queue"))
        lines.append(
            _indented(
                table(
                    ("pool", "global", snapshot.project_id),
                    group_rows,
                    fit={1: WRAP, 2: WRAP},
                    width=inner,
                )
            )
        )
    else:
        lines.append(style.heading("== queue: ") + "pueue unavailable")

    failed = [
        task
        for task in snapshot.tasks
        if task.terminal
        and not task.succeeded
        and task.result != "Killed"
        and recent(task.ended_at, now)
    ]
    failed.sort(key=lambda task: task.ended_at or "", reverse=True)
    if failed:
        lines.append(style.bad("== needs attention"))
        for task in failed[:MAX_FAILED_SHOWN]:
            exit_text = f" exit {task.exit_code}" if task.exit_code is not None else ""
            lines.append(
                f"  {style.bad('!')} job {task.task_id} {task.label} {style.state(job_queries.phase_of(task))}{exit_text}"
                f" at {local_clock(task.ended_at)} ({age(task.ended_at, now)} ago)"
            )
    else:
        lines.append(style.good("== nothing needs attention"))

    active = [task for task in snapshot.tasks if not task.terminal]
    lines.append(style.heading(f"== jobs: {len(active)} active"))
    if active:
        lines.append(
            table(
                ("id", "label", "state", "started", "elapsed"),
                [
                    (
                        task.task_id,
                        task.label,
                        job_queries.waiting_for(task) or task.status.lower(),
                        local_clock(task.started_at or task.enqueued_at),
                        age(task.started_at or task.enqueued_at, now),
                    )
                    for task in active
                ],
                {2: style.state},
                width=inner,
            )
            .replace("\n", "\n  ")
            .join(("  ", ""))
        )

    lines.append(style.heading(f"== ready: {len(snapshot.ready)} beads"))
    if snapshot.ready:
        lines.append(
            _indented(
                table(
                    ("bead", "type", "title"),
                    [
                        (
                            str(bead.get("id") or ""),
                            str(bead.get("issue_type") or ""),
                            str(bead.get("title") or ""),
                        )
                        for bead in snapshot.ready[:MAX_READY_SHOWN]
                    ],
                    fit={2: WRAP},
                    width=inner,
                )
            )
        )
        if len(snapshot.ready) > MAX_READY_SHOWN:
            lines.append(
                style.muted(f"  {len(snapshot.ready) - MAX_READY_SHOWN} more: bd ready")
            )
    return "\n".join(lines)


def _indented(text: str) -> str:
    return "\n".join("  " + line if line else line for line in text.split("\n"))


# ---------------------------------------------------------------- CLI output


class Output:
    """One place that decides what stdout and stderr carry."""

    def __init__(self, *, as_json: bool) -> None:
        self.as_json = as_json
        self.now = datetime.now(UTC)

    def read(self, document: Any, text: str | None = None) -> None:
        """A read: the table a person reads, or the document with ``--json``."""
        if self.as_json or text is None:
            print(json.dumps(document, indent=2, sort_keys=True))
        else:
            print(text)

    def write(self, document: Any, summary: str) -> None:
        """A write: the document on stdout, one summary line on stderr.

        Off a terminal the document is one line: timer units send stdout to
        the journal, where each indented line became its own entry.
        """
        indent = 2 if sys.stdout.isatty() else None
        print(json.dumps(document, indent=indent, sort_keys=True))
        print(style.flow(summary, style.columns(sys.stderr)), file=sys.stderr)

    def clock(self, stamp: str | None) -> str:
        """Local clock, with the date when the moment is not today."""
        moment = parse_stamp(stamp)
        if moment is None:
            return "?"
        local = moment.astimezone()
        if local.date() == self.now.astimezone().date():
            return local.strftime("%H:%M")
        return local.strftime("%m-%d %H:%M")

    def job_text(self, job: Mapping[str, Any]) -> str:
        """The job line folded at its clauses to fit the terminal."""
        return style.flow(self.job_line(job), style.columns())

    def job_line(self, job: Mapping[str, Any]) -> str:
        # A blocking wait can outlive the command-start snapshot.
        now = datetime.now(UTC)
        started = job.get("started_at") or job.get("enqueued_at")
        ended = job.get("ended_at")
        when = (
            f"finished {local_clock(ended)} after {age(started, parse_stamp(ended) or now)}"
            if ended
            else f"since {local_clock(started)} ({age(started, now)})"
        )
        if ended and (split := _time_split(job)):
            when += f" ({split})"
        exit_text = (
            f" exit {job['exit_code']}" if job.get("exit_code") not in (None, 0) else ""
        )
        scratch = job.get("scratch")
        scratch_text = ""
        if isinstance(scratch, Mapping) and (error := scratch.get("cleanup_error")):
            scratch_text = f"; scratch cleanup failed at {scratch['path']}: {error}"
        selection_text = ""
        if any(
            key in job
            for key in (
                "descriptor_path",
                "project_root",
                "working_directory",
                "timeout_seconds",
            )
        ):
            timeout = job.get("timeout_seconds")
            budget = (
                "no runtime deadline"
                if timeout == 0
                else f"{timeout}s"
                if timeout is not None
                else "unknown"
            )
            # Name each distinct path once: the project root, then the
            # descriptor and workspace only where they differ from it.
            root = job.get("project_root", "unknown")
            descriptor = job.get("descriptor_path", "unknown")
            workspace = job.get("working_directory", "unknown")
            selection_text = f"; project {root}"
            if descriptor != f"{root}/.agentctl/project.toml":
                selection_text += f"; descriptor {descriptor}"
            if workspace != root:
                selection_text += f"; workspace {workspace}"
            selection_text += f"; timeout {budget}"
        queue_text = ""
        queue = job.get("queue")
        if isinstance(queue, Mapping):
            queue_text = (
                f"; pool {queue['group']}: {queue.get('reason', queue.get('status'))}"
            )
            entries = list(queue.get("occupied_by") or [])
            ahead = set(queue.get("ahead") or [])
            entries.extend(
                entry
                for entry in queue.get("queued") or []
                if entry["task_id"] in ahead
            )
            if entries:
                queue_text += "; waiting behind " + ", ".join(
                    f"job {entry['task_id']} {entry.get('job_id') or entry.get('label')} priority {entry.get('priority', 0)} "
                    f"({entry.get('project', '')} {entry.get('working_directory', '')})"
                    for entry in entries
                )
            if queue.get("waiting_for"):
                queue_text += "; dependencies " + ", ".join(
                    map(str, queue["waiting_for"])
                )
        if job.get("waiting_for"):
            queue_text += f"; {job['waiting_for']}"
        failure_text = (
            f"; output: agentctl job logs {job['task_id']}"
            if job.get("terminal") and job["phase"] in FAILED_PHASES
            else ""
        )
        return (
            f"job {job['task_id']} {job['label']} {job['phase']}{exit_text} "
            f"{when}{failure_text}{scratch_text}{selection_text}{queue_text}"
        )

    def jobs_table(self, rows: Sequence[Mapping[str, Any]]) -> str:
        if not rows:
            return "(no jobs)"
        return table(
            ("id", "label", "pool", "phase", "since", "age", "exit", "cwd"),
            [
                (
                    row["task_id"],
                    row["label"],
                    row.get("group", ""),
                    row.get("waiting_for") or row["phase"],
                    self.clock(row.get("started_at") or row.get("enqueued_at")),
                    age(
                        row.get("started_at") or row.get("enqueued_at"),
                        parse_stamp(row.get("ended_at")) or self.now,
                    ),
                    "" if row.get("exit_code") is None else row["exit_code"],
                    row.get("path", ""),
                )
                for row in rows
            ],
            {
                3: style.state,
                6: lambda code: code if code in ("", "0") else style.bad(code),
                7: style.muted,
            },
            # A start on another day carries its date and may wrap below its time.
            fit={4: WRAP, 7: DETAIL},
        )
