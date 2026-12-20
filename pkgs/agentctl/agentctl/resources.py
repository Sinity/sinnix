"""Measured history: deadlines and progress use command time, never queue age.

Memory is not budgeted or reserved. A job's peak is recorded as information;
its unit gets no swap and only a memory limit its caller declares, and the
kernel OOM killer and systemd-oomd remain the backstop.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import statistics
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import retention


@dataclass(frozen=True)
class History:
    peaks: tuple[int, ...] = ()
    durations: tuple[float, ...] = ()
    timeout_seconds: float = 0

    def comparison(self, seconds, peak):
        def compare(value, samples, unit):
            if value is None:
                return "unknown"
            text = f"{value:g}{unit}"
            if samples:
                usual = statistics.median(samples)
                text += f" ({value / usual:.1f}× median {usual:g}{unit})"
            else:
                text += " (no history)"
            return text

        return f"runtime {compare(seconds, self.durations, 's')}, peak {compare(peak, self.peaks, ' MiB')}"


def histories(config, project, operations, *, exclude=None):
    """Read the spool backwards once per selection, verifying immutable receipts."""
    samples = {name: ([], []) for name in operations}
    timeouts = {}
    wanted = set(samples)
    archive = None
    needle = b'"project":' + json.dumps(project).encode()
    try:
        stream = config.event_spool.open("rb")
    except OSError:
        return {key: History() for key in samples}
    with stream:
        position = stream.seek(0, os.SEEK_END)
        carry = b""
        while position and wanted:
            size = min(position, 2**20)
            position -= size
            stream.seek(position)
            lines = (stream.read(size) + carry).split(b"\n")
            carry = lines.pop(0) if position else b""
            for raw in reversed(lines):
                if needle not in raw and b'"project": ' not in raw:
                    continue
                try:
                    event = json.loads(raw)
                    operation = event["operation"]
                    if (
                        operation not in wanted
                        or event["project"] != project
                        or event.get("outcome") not in {"success", "timeout"}
                    ):
                        continue
                    job = event["job_id"]
                    if job == exclude:
                        continue
                    ref = event["outcome_ref"]
                    path = Path(ref["path"])
                    if (
                        Path(job).name != job
                        or path
                        != config.jobs_dir
                        / f"{job}.attempts"
                        / str(int(event["attempt"]))
                        / "output.outcome"
                    ):
                        continue
                    elapsed = None
                    try:
                        data = path.read_bytes()
                    except FileNotFoundError:
                        # Retention moved the record into the compact history.
                        if archive is None:
                            archive = retention.archived_outcomes(config, project)
                        data, elapsed = archive[(job, int(event["attempt"]))]
                    if hashlib.sha256(data).hexdigest() != ref["sha256"]:
                        continue
                    record = json.loads(data)
                    if record["outcome"] != event["outcome"]:
                        continue
                    seconds = record.get("duration_seconds")
                    if record["outcome"] == "timeout":
                        # Newest first. Only measured command time since the
                        # last success can raise the next invocation's deadline.
                        if (
                            not samples[operation][0]
                            and seconds
                            and seconds > 0
                            and math.isfinite(seconds)
                        ):
                            timeouts[operation] = max(
                                timeouts.get(operation, 0), seconds
                            )
                        continue
                    if seconds is None and elapsed is not None:
                        seconds = elapsed
                    if seconds is None:
                        started = json.loads(
                            path.with_name("attempt.json").read_bytes()
                        )["started_at"]
                        seconds = (
                            path.stat().st_mtime
                            - datetime.fromisoformat(started).timestamp()
                        )
                    peak = record["memory_peak_mib"]
                    if peak < 0 or seconds <= 0 or not math.isfinite(seconds):
                        continue
                    peaks, durations = samples[operation]
                    peaks.append(max(1, peak))
                    durations.append(seconds)
                    if len(peaks) == 200:
                        wanted.remove(operation)
                except (OSError, ValueError, KeyError, TypeError, OverflowError):
                    continue
    return {
        key: History(tuple(p), tuple(d), timeouts.get(key, 0))
        for key, (p, d) in samples.items()
    }


@dataclass(frozen=True)
class Deadline:
    deadline: int  # seconds, 0 for none
    reason: str
    samples: int = 0
    typical_seconds: float = 0  # median measured runtime, 0 when unmeasured


def derive(policy, history, *, requested=0):
    """Twice the longest measured runtime (or timeout since the last success),
    capped by a caller's deadline; with no history only the caller's applies."""
    if not history.durations:
        return Deadline(
            requested,
            "no measured runs, "
            + (f"caller deadline {requested}s" if requested else "no deadline"),
        )
    factor = policy["headroom"]
    longest = max(history.durations)
    deadline = math.ceil(max(longest, history.timeout_seconds) * factor)
    if requested:
        deadline = min(deadline, requested)
    return Deadline(
        deadline,
        f"deadline {deadline}s ({factor}× longest {longest:.2f}s over "
        f"{len(history.durations)} successes)"
        + (
            f", timed out after {history.timeout_seconds:.2f}s since last success"
            if history.timeout_seconds > longest
            else ""
        )
        + (f", caller deadline {requested}s" if requested else ""),
        len(history.durations),
        statistics.median(history.durations),
    )
