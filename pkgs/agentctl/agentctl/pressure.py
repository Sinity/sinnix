"""Host pressure and a job's memory, as `agentctl job wait` reports them.

A waiting caller sees whether the host is why a job is slow: memory and I/O
pressure stall averages from PSI, and the job unit's current memory. Every
reading is best effort; an unavailable one is reported as such.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping

from .run import _systemctl, unit_for, unit_pool
from .stop_evidence import pressure_stop

# Names another PSI directory, for tests.
DIRECTORY_VARIABLE = "AGENTCTL_PSI_DIR"
RESOURCES = ("memory", "io")


def _directory() -> Path:
    return Path(os.environ.get(DIRECTORY_VARIABLE) or "/proc/pressure")


def host_pressure() -> dict[str, dict[str, float]]:
    """avg10 of `some` and `full` stall for each resource that could be read."""
    readings: dict[str, dict[str, float]] = {}
    for resource in RESOURCES:
        try:
            text = (_directory() / resource).read_text()
        except OSError:
            continue
        values = {}
        for line in text.splitlines():
            kind, _, fields = line.partition(" ")
            for field in fields.split():
                name, _, value = field.partition("=")
                if name == "avg10":
                    try:
                        values[kind] = float(value)
                    except ValueError:
                        pass
        if values:
            readings[resource] = values
    return readings


def job_unit(view: Mapping[str, Any]) -> str | None:
    pool = unit_pool(view.get("group"))
    path = view.get("input_path")
    return unit_for(path, pool) if pool and isinstance(path, str) else None


def unit_memory(unit: str) -> int | None:
    shown = _systemctl("show", "--value", "-p", "MemoryCurrent", unit)
    value = (shown or "").strip()
    return int(value) if value.isdecimal() else None


def command_elapsed(unit):
    import time

    raw = (
        _systemctl("show", "--value", "-p", "ExecMainStartTimestampMonotonic", unit)
        or ""
    ).strip()
    if not raw.isdecimal() or not int(raw):
        return None
    return max(0, time.monotonic() - int(raw) / 1_000_000)


def interval_line(view: Mapping[str, Any]) -> str:
    readings = host_pressure()
    parts = [
        f"{resource} some {readings[resource].get('some', 0.0):.1f}% "
        f"full {readings[resource].get('full', 0.0):.1f}%"
        if resource in readings
        else f"{resource} unavailable"
        for resource in RESOURCES
    ]
    unit = job_unit(view) if view.get("phase") == "running" else None
    memory = unit_memory(unit) if unit else None
    job = (
        f"job memory {memory // 2**20} MiB"
        if memory is not None
        else "job memory unavailable"
    )
    return f"waiting: pressure {', '.join(parts)}; {job}"


def peak_line(view: Mapping[str, Any]) -> str | None:
    peak = (view.get("outcome") or {}).get("memory_peak_mib")
    return f"job peak memory {peak} MiB" if isinstance(peak, int) else None


def _fold(line: str) -> str:
    """Fold a stderr report at its clauses, then its comma lists, to fit."""
    import sys

    from . import style

    width = style.columns(sys.stderr)
    return "\n".join(
        style.flow(part, width, separator=", ", indent="    ")
        for part in style.flow(line, width).split("\n")
    )


class WaitReport:
    """One baseline per wait. Reserve output space for errors and the verdict."""

    def __init__(self, config):
        self.config = config
        self.history = None
        self.lines = 0

    def baseline(self, job):
        from . import resources

        if self.history is None:
            op = job.get("operation")
            self.history = (
                resources.histories(
                    self.config,
                    job.get("project"),
                    [op],
                    exclude=job.get("job_id"),
                    advisory=True,
                )[op]
                if op and self.config
                else resources.History()
            )
        return self.history

    def progress(self, job):
        import statistics
        import sys
        import time

        from .operator_view import parse_stamp

        if self.lines >= 4:
            return
        self.lines += 1
        if job.get("phase") in {"queued", "waiting"}:
            # Host pressure and the usual runtime say nothing about a job
            # whose command has not started.
            reason = job.get("waiting_for") or "queued"
            line = f"not started: {reason}"
            if self.lines == 1:
                line += f"; next: agentctl job get {job['task_id']}"
            print(_fold(line), file=sys.stderr)
            return
        baseline = self.baseline(job)
        start = parse_stamp(job.get("started_at"))
        line = interval_line(job)
        elapsed = max(0, time.time() - start.timestamp()) if start else None
        unit = job_unit(job) if job.get("phase") == "running" else None
        if unit and baseline.durations:
            runtime = command_elapsed(unit)
            if runtime is None and elapsed is not None:
                line += f", {elapsed:.0f}s since dispatch, command start unobserved"
            elapsed = runtime
        if elapsed is not None and baseline.durations:
            usual = statistics.median(baseline.durations)
            line += f", {elapsed:.0f}s elapsed, {elapsed / usual:.1f}× median, "
            line += (
                f"about {usual - elapsed:.0f}s left"
                if elapsed < usual
                else f"{elapsed - usual:.0f}s over median"
            )
        print(_fold(line), file=sys.stderr)

    def finish(self, job, lines=()):
        import sys

        from .devloop_adoption import answer_receipt, answered
        from .lines import FAILURE_LINE
        from .operator_view import parse_stamp

        outcome = job.get("outcome") or {}
        start = parse_stamp(job.get("started_at"))
        end = parse_stamp(job.get("ended_at"))
        queued = parse_stamp(job.get("enqueued_at"))
        seconds = outcome.get("duration_seconds")
        if (
            seconds is None
            and start
            and end
            and "admission_seconds" not in outcome
            and "resources" not in outcome
        ):
            seconds = max(0, (end - start).total_seconds())
        queue = (
            f"{max(0, (start - queued).total_seconds()):.1f}s"
            if start and queued
            else "unknown"
        )
        if "admission_seconds" in outcome:
            queue += f", waited {outcome['admission_seconds']:.1f}s"
            if (turn := outcome.get("turn_seconds") or 0) >= 1:
                queue += f" (compile turn {turn:.1f}s)"
        # Before this job existed: the script that started it had to wait.
        if (entry := outcome.get("entry_wait_seconds") or 0) >= 1:
            queue += f", its script waited {entry:.1f}s before"
        summary = self.baseline(job).comparison(seconds, outcome.get("memory_peak_mib"))
        state = (
            "wait timed out"
            if job.get("wait_timed_out")
            else outcome.get("outcome") or job.get("phase")
        )
        stopped = bool(end and pressure_stop(outcome, end.timestamp()))
        if stopped:
            state = "stopped by host memory pressure (retry when pressure clears)"
        first = next((line for line in lines if FAILURE_LINE.search(line)), None)
        detail = f", first failure {first.strip()[:200]}" if first else ""
        sys.stdout.flush()
        print(
            _fold(f"verdict {state}{detail}, queue {queue}, {summary}"), file=sys.stderr
        )
        if stopped:
            print(f"next: agentctl job retry {job['task_id']}", file=sys.stderr)
        elif job.get("phase") == "succeeded":
            self.explain_slow(job, seconds)
            return
        diagnostic, hint = answered(lines)
        # Lines that could not be read say nothing about what the log held.
        answer_receipt(job, diagnostic if lines else None, "retry" if stopped else hint)

    def explain_slow(self, job, seconds=None):
        """Name the drilldown for an unusually slow success, else say nothing."""
        import sys

        from .devloop_adoption import answer_receipt
        from .devloop_analysis import command

        if seconds is None:
            seconds = (job.get("outcome") or {}).get("duration_seconds")
        # Under a minute nothing qualifies, so do not read the history for it.
        if job.get("phase") != "succeeded" or not seconds or seconds <= 60:
            return
        slow = self.baseline(job).unusually_slow(seconds)
        answer_receipt(job, None, "profile" if slow else None)
        if slow:
            print(
                "next (unusually slow; phases, cache, overlap): "
                + command("profile", "--task", job["task_id"]),
                file=sys.stderr,
            )
