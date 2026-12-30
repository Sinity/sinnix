"""Measured history: estimates and progress use command time, never queue age.

History informs; it never limits. A job's runtime deadline is only one its
caller or operation states explicitly: one operation name covers commands
whose runtimes differ by orders of magnitude (every gateway shell command,
every package's tests), so no past run can bound the next one. Memory is not
budgeted or reserved either. A job's peak is recorded as information; its
unit gets only the memory ceiling its caller declares, and the kernel
OOM killer and desktop pressure handler remain the backstop.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import retention
from .lines import reverse_lines

# Runs a report compares with, newest first, as `devloop trend` does. A longer
# window keeps calling a job fast after its operation was made faster.
RECENT = 60


@dataclass(frozen=True)
class History:
    peaks: tuple[int, ...] = ()
    durations: tuple[float, ...] = ()
    incomplete: bool = False

    @property
    def median_seconds(self) -> float:
        """The usual command time, 0 when unmeasured."""
        return statistics.median(self.durations) if self.durations else 0

    def unusually_slow(self, seconds) -> bool:
        """Whether a run is worth a look: above p90, half again the median and
        a minute over it. Widely spread times mean the operation runs
        unrelated commands, for which the median is no baseline."""
        recent = sorted(self.durations[:RECENT])
        if seconds is None or len(recent) < 5:
            return False
        usual = statistics.median(recent)
        p90 = recent[math.ceil(0.9 * len(recent)) - 1]
        return p90 <= 4 * usual and seconds > max(p90, 1.5 * usual, usual + 60)

    def comparison(self, seconds, peak):
        def compare(value, samples, unit):
            if value is None:
                return "unknown"
            text = f"{value:g}{unit}"
            if samples:
                usual = statistics.median(samples[:RECENT])
                text += f" ({value / usual:.1f}× median {usual:g}{unit})"
            elif self.incomplete:
                text += " (history lookup cut short)"
            else:
                text += " (no history)"
            return text

        return f"runtime {compare(seconds, self.durations, 's')}, peak {compare(peak, self.peaks, ' MiB')}"


def histories(config, project, operations, *, exclude=None, advisory=False):
    """Successes, newest first: one backward spool read per selection,
    verifying immutable receipts."""
    # An optional comparison must not make an already finished job wait
    # for cold storage. Stop between reads and never infer a baseline from
    # an incomplete window. Catalog and scheduling queries keep full history.
    until = time.monotonic() + 0.25 if advisory else None
    samples = {name: ([], []) for name in operations}
    wanted = set(samples)
    if not wanted:
        return {}
    archive = None
    needle = b'"project":' + json.dumps(project).encode()
    try:
        stream = config.event_spool.open("rb")
    except OSError:
        return {key: History() for key in samples}
    with stream:
        for raw, _ in reverse_lines(stream):
            if until is not None and time.monotonic() >= until:
                return {key: History(incomplete=True) for key in samples}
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
                        try:
                            archive = retention.archived_outcomes(
                                config, project, until=until
                            )
                        except TimeoutError:
                            return {key: History(incomplete=True) for key in samples}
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
                    started = json.loads(path.with_name("attempt.json").read_bytes())[
                        "started_at"
                    ]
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
                if len(peaks) == (RECENT if advisory else 200):
                    wanted.remove(operation)
                    if not wanted:
                        break
            except (OSError, ValueError, KeyError, TypeError, OverflowError):
                continue
    return {key: History(tuple(p), tuple(d)) for key, (p, d) in samples.items()}
