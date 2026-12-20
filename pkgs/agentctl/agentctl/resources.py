"""Measured history: estimates and progress use command time, never queue age.

History informs; it never limits. A job's runtime deadline is only one its
caller or operation states explicitly: one operation name covers commands
whose runtimes differ by orders of magnitude (every gateway shell command,
every package's tests), so no past run can bound the next one. Memory is not
budgeted or reserved either. A job's peak is recorded as information; its
unit gets no swap and only a memory limit its caller declares, and the kernel
OOM killer and systemd-oomd remain the backstop.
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

    @property
    def median_seconds(self) -> float:
        """The usual command time, 0 when unmeasured."""
        return statistics.median(self.durations) if self.durations else 0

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
    """Successes, newest first: one backward spool read per selection,
    verifying immutable receipts."""
    samples = {name: ([], []) for name in operations}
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
                        or event.get("outcome") != "success"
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
                    if record["outcome"] != "success":
                        continue
                    seconds = record.get("duration_seconds")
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
    return {key: History(tuple(p), tuple(d)) for key, (p, d) in samples.items()}
