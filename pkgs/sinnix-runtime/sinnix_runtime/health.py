"""Inventory-driven health transitions: the sweep that watches every attested
runtime surface for staleness, failure, and recovery.

`sinnix-health sweep` runs once a minute as a user oneshot
(sinnix-health-sweep.timer, modules/runtime.nix), with a deduplicated
transition ledger plus desktop and phone notifications. `sinnix-health
emit-failure` is what each notified unit's OnFailure= and ExecStopPost= hooks
run. Two properties that follow from running as the operator rather than as a
root oneshot:

  * The sweep runs IN the operator's session. A root process with no session bus
    would have to bridge every user-manager query and every liveness probe
    back into the session through sudo -- the kind of bridge that silently
    broke the PipeWire coverage probe (root cannot reach the user's pw-dump).
    Here the probes and `systemctl --user` are simply native.
  * The OnFailure fast path and the sweep share one state store by
    construction. When they kept separate keys the same unit re-notified on
    every failure and its recovery never paired with the outage
    (borgbackup-status.service, 2026-08-14).

Preserved exactly, because they are contracts other things read:
  * the ledger schema `sinnix-health-transition-v1` and its `k=v;k=v` evidence
    strings, at /run/sinnix/health-transitions.jsonl. The schema is open over
    the `status` value and every reader treats it that way (`sinnix status`
    lists anything that is not "healthy"), so a new status is an additive change under the same name. The
    `capture_stale` statuses are `healthy`, `stale`, and -- added 2026-08-18 --
    `unproduced`, which means the lane's path holds no file at all: it has
    never produced, as opposed to having produced and stopped. That third
    state used to be reported as `stale`, which made a newly-declared lane and
    a dead one indistinguishable in both the ledger and the notification;
  * the state file shape at /var/lib/sinnix/health-state.json --
    `{key: {status, since?, pending?, streak?, pending_since?, notified_at?}}`,
    keyed `service:<manager>:<unit>`,
    `capture:<name>`, `payload:<name>`,
    `producer:<name>`, `publisher:<name>`, `mount:<path>`;
  * confirm-2 debounce, the prune that only the full sweep may run, and the
    notification rules (recovery only if the outage was
    announced, everything else critical, an unresolved failure repeated daily).

The sweep only observes; it restarts nothing.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sinnix_lib.atomic_json import modify_json, read_json, write_json_atomic
from sinnix_lib.capture_checkpoint import committed_envelope_time
from sinnix_lib.ledger import append_jsonl, utc_ts
from sinnix_lib.notify import notify_desktop, notify_phone
from sinnix_lib.paths import persistent_dir, runtime_dir
from sinnix_lib.systemd import show_units

from . import inventory as runtime_inventory

SCHEMA = "sinnix-health-transition-v1"
APP_NAME = "sinnix-health"

# How many consecutive sweeps must agree before a change is believed. The sweep
# samples on a fixed clock against a live machine, so a single disagreeing
# sample is as likely to be a race as a fault: a capture lane rotating its
# output file, an audio device between stream attachments, a publisher that has
# not finished registering since login. Every one of those self-clears within a
# sweep and none is worth a critical desktop notification. Requiring two
# agreeing samples costs one interval of latency on a real fault -- irrelevant
# for anything a human then has to go look at -- and removes the entire class.
CONFIRM_SAMPLES = 2

# Statuses that are not "healthy" but are also not a fault: the operator should
# be told once, calmly, and not paged. A lane that has never produced is either
# newly declared or has a producer that never ran -- both are worth a look and
# neither is an outage, and treating them as critical is what made the sweep's
# widening to budget-less lanes (2026-08-16) surface five simultaneous
# criticals for a condition that had been true for weeks.
CALM_STATUSES = frozenset({"unproduced"})

# A failure that stays failed is announced again once a day. One notification
# per outage let a backup fail nightly for a month unnoticed, and NixOS
# activation runs `reset-failed` on every unit, so `systemctl --failed` cannot
# be the reminder.
REMIND_AFTER_SECONDS = 24 * 3600

# How long a fault must stay cleared before its recovery is believed. A unit
# in a crash loop, a lane whose producer stalls every few minutes, or a gauge
# hovering at its threshold otherwise announces a new outage and a new
# recovery on every swing; holding the recovery makes the whole episode one
# outage with one notice, a daily reminder while it lasts, and one recovery
# once it has really held.
RECOVERY_HOLD_SECONDS = 15 * 60

PAYLOAD_SAMPLE_SIZE = 50
PAYLOAD_MIN_SAMPLES = 5
SERVICE_PROPERTIES = (
    "Id",
    "ActiveState",
    "MainPID",
    "Type",
    "Result",
    "WantedBy",
    "ExecMainCode",
    "ExecMainStatus",
    "SuccessExitStatus",
)
SWEEP_INTERVAL_SECONDS = 60.0


def state_path() -> Path:
    """Durable, unlike the ledger: a reboot must not restart every outage's
    `since` clock or forget which outages were announced."""
    return persistent_dir() / "health-state.json"


def ledger_path() -> Path:
    return runtime_dir() / "health-transitions.jsonl"


def delivery_path() -> Path:
    """Outcome of the last desktop notice: `sinnix status` shows a failed one
    first, so a broken notifier is never silent."""
    return runtime_dir() / "desktop-delivery.json"


def record_delivery(delivered: bool, path: Path | None = None) -> None:
    """Best-effort, like the notice itself: an unwritable runtime directory
    must not turn a notification into a sweep failure."""
    try:
        with modify_json(path or delivery_path(), {}, mode=0o664) as document:
            document["status"] = "ok" if delivered else "failed"
            document["at"] = utc_ts()
    except OSError:
        pass


# --------------------------------------------------------------------------
# evidence and phrasing
# --------------------------------------------------------------------------


def evidence_field(evidence: str, key: str) -> str:
    """Evidence is a ";"-joined key=value list; pull one value out of it."""
    for part in evidence.split(";"):
        name, separator, value = part.partition("=")
        if separator and name == key:
            return value
    return ""


def humanize_duration(seconds: Any) -> str:
    try:
        value = int(seconds)
    except (TypeError, ValueError):
        return "0s"
    if value < 60:
        return f"{value}s"
    if value < 3600:
        return f"{value // 60}m"
    if value < 86400:
        return f"{value // 3600}h {(value % 3600) // 60}m"
    return f"{value // 86400}d {(value % 86400) // 3600}h"


def describe(
    type_: str, unit: str, status: str, evidence: str, previous: str = ""
) -> tuple[str, str]:
    """(title, body) a human can act on.

    The raw evidence string is a debugging aid -- "manager=user;
    active_state=failed;type=oneshot;result=timeout;wanted_by=" tells you
    nothing at a glance about what broke or where to look -- so it stays in the
    JSONL ledger and out of the notification.

    *previous* is the status being left behind, which some phrasings need in
    order not to lie: a lane leaving `unproduced` is producing for the FIRST
    time, and calling that "recording again" tells the operator it recovered
    from an outage that never happened.
    """
    manager = evidence_field(evidence, "manager")
    key = f"{type_}:{status}"

    if key == "service_failure:healthy":
        return f"{unit} is running again", "Recovered on its own; nothing to do."
    if key == "service_failure:failed":
        result = evidence_field(evidence, "result")
        body = {
            "timeout": "Its last run hit the unit's time limit and was killed.",
            "exit-code": "Its last run exited with an error.",
            "oom-kill": "It was killed for running out of memory.",
            "signal": "It was killed by a signal.",
            "core-dump": "It was killed by a signal.",
        }.get(result, "It is not running and was not meant to be stopped.")
        scope = "--user " if manager == "user" else ""
        return (
            f"{unit} stopped working",
            f"{body}\nLook: journalctl {scope}-u {unit} -e",
        )
    if key == "service_failure:unknown":
        return (
            f"Cannot tell whether {unit} is healthy",
            "The sweep could not read its state, so this is neither a pass nor "
            "a failure.",
        )
    if key == "capture_stale:healthy":
        age = evidence_field(evidence, "age_seconds")
        if evidence_field(evidence, "freshness_witness") == "committed-envelope":
            return (
                f"{unit} has a committed observation",
                f"Latest confirmed envelope is {humanize_duration(age or 0)} old.",
            )
        if previous == "unproduced":
            return (
                f"{unit} lane has produced for the first time",
                f"It was declared but empty; there is now a file in it, "
                f"{humanize_duration(age or 0)} old.",
            )
        return (
            f"{unit} lane is recording again",
            f"Newest file is {humanize_duration(age or 0)} old.",
        )
    if key == "capture_stale:unproduced":
        if evidence_field(evidence, "freshness_witness") == "committed-envelope":
            return (
                f"{unit} has no committed observations yet",
                "Path: " + evidence_field(evidence, "path"),
            )
        return (
            f"{unit} lane has never produced anything",
            "Its path holds no file at all, so this is not a quiet spell -- "
            "either the lane is newly declared and its producer has not run "
            "yet, or the producer has never once written.\nPath: "
            + evidence_field(evidence, "path"),
        )
    if key == "capture_stale:stale":
        age = evidence_field(evidence, "age_seconds")
        budget = evidence_field(evidence, "stale_after_seconds")
        body = f"Nothing written for {humanize_duration(age)}"
        if budget and budget != "null":
            body += f", past its {humanize_duration(budget)} budget"
        body += "."
        return (
            f"{unit} lane has gone quiet",
            body + "\nPath: " + evidence_field(evidence, "path"),
        )
    if key == "capture_stale:unknown":
        return (
            f"Cannot tell whether {unit} lane is fresh",
            "The bounded scan did not find enough evidence to decide. This is "
            "neither a healthy result nor proof that the lane is empty or stale.\n"
            "Path: " + evidence_field(evidence, "path"),
        )
    if key == "capture_attempt:failed":
        return (
            f"{unit} capture attempt failed",
            f"Producer outcome: {evidence_field(evidence, 'outcome')}.",
        )
    if key == "capture_attempt:healthy":
        return (
            f"{unit} capture attempts recovered",
            "The producer completed an attempt.",
        )
    if key == "capture_payload:degenerate":
        return (
            f"{unit} lane is writing empty records",
            "It is producing files on schedule, but the fields it promises to "
            "fill are null in every recent record -- a broken producer, not a "
            "quiet hour.",
        )
    if key == "capture_payload:healthy":
        return (
            f"{unit} lane is writing real data again",
            "Recent records carry the fields the lane declares.",
        )
    if key == "publisher_liveness:healthy":
        return (
            f"{unit} lane has its source back",
            "The thing this lane observes is publishing again.",
        )
    if key == "publisher_liveness:publisher-absent":
        return (
            f"Nothing is publishing to the {unit} lane",
            "The lane and its unit are fine; the source it watches is not there, "
            "so it will stay silent until that returns.",
        )
    if key == "publisher_liveness:unknown":
        return (
            f"The {unit} liveness check could not answer",
            "The probe itself failed (exit "
            f"{evidence_field(evidence, 'probe_exit') or '?'}), so this says "
            "nothing about the lane. Fix the probe before reading anything into it.",
        )
    if type_ == "rollout_capacity":
        if status == "healthy":
            return (
                "Codex rollout growth settled",
                "Recent sessions are below warning levels.",
            )
        return (
            "Codex session files are growing large",
            f"Largest active file: {evidence_field(evidence, 'largest_mib')} MiB. "
            f"Net growth: {evidence_field(evidence, 'mib_per_min')} MiB/min. "
            "Check for repeated inline media. Continue in fresh contexts with text references.",
        )
    if type_ == "mount_capacity":
        if status == "unknown":
            return (
                f"Cannot check capacity for {unit}",
                "The df probe did not return a usable reading, so this is "
                "neither a capacity warning nor a pass.",
            )
        if status == "healthy":
            return (
                f"{unit} has room again",
                f"Now at {evidence_field(evidence, 'usage_percent')}% used.",
            )
        usage = evidence_field(evidence, "usage_percent")
        warn = evidence_field(evidence, "warn_percent")
        fail = evidence_field(evidence, "fail_percent")
        body = (
            f"Past the {fail}% line where writes start to be at risk."
            if status == "failed"
            else f"Past the {warn}% warning line (fails at {fail}%)."
        )
        return f"{unit} is {usage}% full", body
    return f"{unit}: {status}", type_


# --------------------------------------------------------------------------
# the deduplicated emitter
# --------------------------------------------------------------------------


def _is_quiet(status: str, type_: str) -> bool:
    return (
        status == "healthy"
        or status in CALM_STATUSES
        or (type_ == "capture_stale" and status == "unknown")
        or (
            type_ == "capture_attempt"
            and status in {"display-unavailable", "throttled", "unknown"}
        )
    )


def _was_announced(status: str, type_: str) -> bool:
    """Whether entering this status sent a notice, so leaving it is news."""
    return not _is_quiet(status, type_) or status in CALM_STATUSES


def _needs_reminder(status: str, type_: str, notified_at: Any) -> bool:
    if _is_quiet(status, type_):
        return False
    if not isinstance(notified_at, (int, float)):
        return False
    return time.time() - notified_at >= REMIND_AFTER_SECONDS


class Emitter:
    """Confirm-2 debounce, the transition ledger, and the notification rules.

    One instance per sweep; the state file is the durable part and is opened
    under a lock for every mutation, so the OnFailure fast path can write the
    same keys from another process without either side losing an update.
    """

    def __init__(
        self,
        state: Path | None = None,
        ledger: Path | None = None,
        notifier: Callable[[str, str, str], None] | None = None,
        confirm_samples: int = CONFIRM_SAMPLES,
    ) -> None:
        self.state = state or state_path()
        self.ledger = ledger or ledger_path()
        self.confirm_samples = confirm_samples
        self.notifier = notifier or self._notify
        # Every key emit() is called with, whether or not its status changed:
        # the full sweep uses this to prune keys it no longer emits, which
        # emit() alone can never do since it only touches keys it currently
        # sees.
        self.emitted_keys: list[str] = []

    @staticmethod
    def _notify(urgency: str, title: str, body: str) -> None:
        notify_phone(title, body, key=f"health:{title}:{body}")
        record_delivery(notify_desktop(title, body, urgency=urgency, app_name=APP_NAME))

    def observe(self, key: str) -> None:
        """Register a key without judging it (mid-transition units).

        Skipping the key entirely would prune it, which resets a genuine
        "failed" memory to empty and makes a crash-looping unit re-notify on
        every restart.
        """
        self.emitted_keys.append(key)

    def emit(
        self,
        key: str,
        type_: str,
        unit: str,
        status: str,
        evidence: str,
        *,
        force_confirm: bool = False,
    ) -> None:
        self.emitted_keys.append(key)
        transition: tuple[str, str] | None = None
        reminder = False
        with modify_json(self.state, {}, mode=0o664) as document:
            entry = document.get(key)
            # Older state files hold a bare status string; read both shapes.
            if isinstance(entry, dict):
                confirmed = str(entry.get("status") or "")
                pending = str(entry.get("pending") or "")
                streak = int(entry.get("streak") or 0)
                pending_since = entry.get("pending_since")
            else:
                confirmed = str(entry or "")
                pending = ""
                streak = 0
                pending_since = None

            notified_at = entry.get("notified_at") if isinstance(entry, dict) else None
            # When the confirmed status began: the first sample of the run of
            # agreeing samples that confirmed it, so not the debounce's
            # confirmation and not a daily reminder.
            since = entry.get("since") if isinstance(entry, dict) else None
            if status == confirmed:
                # Agrees with what we believe. Drop any half-accumulated
                # candidate: a fault must be witnessed on CONSECUTIVE sweeps,
                # not merely twice ever, or a lane that blips once an hour
                # eventually pages anyway.
                kept: dict[str, Any] = {"status": status}
                if since is not None:
                    kept["since"] = since
                if notified_at is not None:
                    kept["notified_at"] = notified_at
                elif not _is_quiet(status, type_):
                    # Confirmed before reminders existed: start its clock.
                    kept["notified_at"] = time.time()
                if _needs_reminder(status, type_, notified_at):
                    kept["notified_at"] = time.time()
                    reminder = True
                if pending or kept.get("notified_at") != notified_at:
                    document[key] = kept
                if not reminder:
                    return
            else:
                streak = streak + 1 if status == pending else 1
                # A key we have never seen settling into "healthy" is startup, not
                # a recovery: believe it at once and say nothing.
                if not confirmed and status == "healthy":
                    streak = self.confirm_samples
                if force_confirm:
                    streak = self.confirm_samples

                now = time.time()
                if status != pending or not isinstance(pending_since, (int, float)):
                    pending_since = now
                recovering = (
                    status == "healthy"
                    and bool(confirmed)
                    and not _is_quiet(confirmed, type_)
                )
                held = not recovering or now - pending_since >= RECOVERY_HOLD_SECONDS

                if streak < self.confirm_samples or not held:
                    kept_pending: dict[str, Any] = {
                        "status": confirmed,
                        "pending": status,
                        "streak": streak,
                        "pending_since": pending_since,
                    }
                    if since is not None:
                        kept_pending["since"] = since
                    if notified_at is not None:
                        kept_pending["notified_at"] = notified_at
                    document[key] = kept_pending
                    return

                # Evidence first: an append failure must not confirm debounce, and
                # a later cache-publish failure may duplicate the ledger line.
                append_jsonl(
                    self.ledger,
                    {
                        "schema": SCHEMA,
                        "ts": utc_ts(),
                        "type": type_,
                        "unit": unit,
                        "status": status,
                        "ok": status == "healthy",
                        "evidence": evidence,
                        "confirmed_after_samples": self.confirm_samples,
                    },
                    mode=0o664,
                )
                document[key] = {"status": status, "since": pending_since}
                if not _is_quiet(status, type_):
                    document[key]["notified_at"] = time.time()
                transition = (confirmed, status)

        if reminder:
            title, body = describe(type_, unit, status, evidence, status)
            self.notifier("critical", title, f"Still failing. {body}")
            return
        if transition is None:
            return
        confirmed, status = transition
        title, body = describe(type_, unit, status, evidence, confirmed)
        if status == "healthy":
            # A recovery is news only when it closes an outage the operator
            # was told about: not startup (empty `confirmed`) and not the end
            # of a quiet status that never paged.
            if confirmed and _was_announced(confirmed, type_):
                self.notifier("normal", title, body)
            return
        if _is_quiet(status, type_) and status not in CALM_STATUSES:
            return
        calm = status in CALM_STATUSES
        self.notifier("normal" if calm else "critical", title, body)

    def prune(self, observed: dict[str, Any] | None = None) -> None:
        """Drop any state key this run did not emit.

        Only the full sweep knows the complete current emission-key universe,
        so pruning is safe there and only there -- pruning after the OnFailure
        fast path would wipe every other lane's state on its next comparison,
        turning one failure event into a spurious transition storm.
        """
        keep = set(self.emitted_keys)
        with modify_json(self.state, {}, mode=0o664) as document:
            for key in [key for key in document if key not in keep]:
                # A key added or changed after the sweep observed state (the
                # OnFailure hook reporting during probes) is not this sweep's
                # to judge; it survives until a later sweep sees it.
                if observed is not None and (
                    key not in observed or observed[key] != document[key]
                ):
                    continue
                del document[key]


# --------------------------------------------------------------------------
# the sweeps
# --------------------------------------------------------------------------


PROBE_STAT_BUDGET = 512


@dataclass(frozen=True)
class MtimeObservation:
    """What a bounded newest-file probe witnessed, including what it missed."""

    newest_mtime: float | None
    complete: bool
    reason: str | None = None
    directory_mtime: float | None = None


def newest_mtime(path: Path, budget: int = PROBE_STAT_BUDGET) -> MtimeObservation:
    """Probe newest file evidence without turning an unfinished scan into absence.

    Lane roots are time-partitioned trees with hundreds of thousands of
    files; an exhaustive walk ran past the service watchdog. Visiting the
    most recently modified entry of each directory first reaches the newest
    file within a handful of stats, and the budget bounds the cost when a
    tree is not partitioned that way. *path* may be a single file: marker
    and ledger lanes point at files. The result distinguishes a complete
    empty scan from an unreadable or budget-limited prefix.
    """
    if budget <= 0:
        return MtimeObservation(None, False, "budget")
    try:
        root = path.stat()
    except FileNotFoundError:
        return MtimeObservation(None, True, "missing")
    except PermissionError:
        # A receipt published by replacing a link into a private directory
        # (Sinex's latest-complete.json): the sweep may see the link but not
        # its target, and the link's own time is when it was published.
        try:
            link = path.lstat()
        except OSError:
            return MtimeObservation(None, False, "stat-error")
        if stat.S_ISLNK(link.st_mode):
            return MtimeObservation(link.st_mtime, True)
        return MtimeObservation(None, False, "stat-error")
    except OSError:
        return MtimeObservation(None, False, "stat-error")
    if stat.S_ISREG(root.st_mode):
        return MtimeObservation(root.st_mtime, True)
    if not stat.S_ISDIR(root.st_mode):
        return MtimeObservation(None, False, "not-file-or-directory")

    newest: float | None = None
    remaining = budget - 1  # The root stat is part of the caller's total bound.
    stack = [path]
    reason: str | None = None
    while stack:
        directory = stack.pop()
        entries: list[tuple[float, os.DirEntry[str]]] = []
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    if remaining <= 0:
                        reason = "budget"
                        break
                    remaining -= 1
                    try:
                        entries.append(
                            (entry.stat(follow_symlinks=False).st_mtime, entry)
                        )
                    except OSError:
                        reason = reason or "entry-stat-error"
                        continue
        except OSError:
            reason = reason or "read-error"
            continue
        entries.sort(key=lambda item: item[0])
        for stamp, entry in entries:
            if entry.is_file(follow_symlinks=False) and (
                newest is None or stamp > newest
            ):
                newest = stamp
        # Newest subdirectory is pushed last so it is descended first.
        for _stamp, entry in entries:
            if entry.is_dir(follow_symlinks=False):
                stack.append(Path(entry.path))
        if reason is not None:
            # A permission or stat error makes the negative result unknown,
            # even if the remaining work would fit the budget.
            break
    return MtimeObservation(
        newest,
        reason is None,
        reason,
        directory_mtime=root.st_mtime,
    )


def progress_mtime(path: object) -> tuple[float | None, str | None]:
    """Read one producer-owned progress marker without following directories."""
    if not isinstance(path, str) or not path:
        return None, "marker-not-declared"
    try:
        value = Path(path).lstat()
    except FileNotFoundError:
        return None, "marker-missing"
    except OSError:
        return None, "marker-stat-error"
    if not stat.S_ISREG(value.st_mode):
        return None, "marker-not-file"
    return value.st_mtime, None


def _capture_is_fresh(stamp: float | None, now: float, limits: Sequence[float]) -> bool:
    return stamp is not None and not any(
        int(now) - int(stamp) > limit for limit in limits
    )


def _capture_limits(cadence: object, stale_after: object) -> list[float]:
    # The lane's declared budget takes precedence over the cadence fallback.
    if isinstance(stale_after, (int, float)):
        return [stale_after]
    if isinstance(cadence, (int, float)):
        return [cadence * 2]
    return []


def _sweep_committed_envelopes(
    path: str, name: str, lane: dict[str, Any], emitter: Emitter, now: float
) -> None:
    stamp, reason = committed_envelope_time(Path(path), name)
    if stamp is not None and stamp > now:
        stamp, reason = None, "envelope-time-in-future"
    status = "unknown"
    if reason == "committed":
        limits = _capture_limits(
            lane.get("expectedCadenceSeconds"), lane.get("expectedStaleAfterSeconds")
        )
        status = "healthy" if _capture_is_fresh(stamp, now, limits) else "stale"
    elif reason == "no-envelope":
        status = "unproduced"
    age = "" if stamp is None else int(now) - int(stamp)
    emitter.emit(
        f"capture:{name}",
        "capture_stale",
        name,
        status,
        f"path={path};age_seconds={age};reason={reason};"
        f"stale_after_seconds={lane.get('expectedStaleAfterSeconds', 'null')};"
        "freshness_witness=committed-envelope",
    )


def sweep_capture_attempts(
    captures: Iterable[dict[str, Any]], emitter: Emitter, now: float
) -> None:
    for lane in captures:
        declaration = lane.get("producerOutcome")
        if not isinstance(declaration, dict):
            continue
        path, max_age = declaration.get("path"), declaration.get("maxAgeSeconds")
        name = str(lane.get("name") or "")
        if not isinstance(path, str) or not isinstance(max_age, int):
            continue
        try:
            reading = read_json(path)
        except OSError:
            reading = None
        outcome = "unknown"
        age = None
        if isinstance(reading, dict):
            ts = reading.get("ts")
            if type(ts) in (int, float) and now - max_age <= ts <= now:
                age = int(now - ts)
                outcome = reading.get("outcome")
        status = "unknown"
        if outcome in ("published", "unchanged"):
            status = "healthy"
        elif outcome in ("display-unavailable", "throttled"):
            status = outcome
        elif outcome in (
            "compositor-environment-failed",
            "compositor-connection-failed",
            "monitor-query-failed",
            "screencopy-failed",
            "frame-validation-failed",
            "publication-failed",
            "capture-io-failed",
            "event-stream-failed",
        ):
            status = "failed"
        else:
            outcome = "unknown"
        emitter.emit(
            f"producer:{name}",
            "capture_attempt",
            name,
            status,
            f"outcome={outcome};age_seconds={'' if age is None else age}",
        )


def sweep_captures(
    captures: Iterable[dict[str, Any]], emitter: Emitter, now: float
) -> None:
    """Every declared lane, including those with neither a cadence nor a budget.

    Those used to be filtered out, which meant the MOST broken state a lane can
    be in -- declared, wired, and never having produced a single file -- was the
    one state that raised nothing. Five lanes were in exactly that state on
    2026-08-16, four with a path that did not exist at all. An age-based verdict
    still needs a budget; "has this lane ever produced anything" needs none.

    Four outcomes, because a lane's silence can have four causes and only one
    of them is a fault:

      * `unproduced` -- the path holds no file. The lane has never produced, so
        there is no age to judge and no budget that could have been exceeded.
        Calm: newly-declared lanes pass through this state on their way to
        working, and a producer that has never run is a wiring question rather
        than an outage.
      * `stale` -- it produced before and has now been idle past its budget.
        This is the fault case: something that was working stopped.
      * `unknown` -- the bounded scan stopped before it could establish whether
        the lane is empty or stale. It is not evidence for either claim.
      * `healthy` -- it produced recently enough, or it is an event-driven lane
        inside a generous budget with nothing to say. Indistinguishable from
        `unproduced` before this split, which is why a correctly-wired
        event-driven lane that had simply never had anything to record read
        as a dead one.
    """
    for lane in captures:
        path = str(lane.get("path") or "")
        name = str(lane.get("name") or "")
        if not path:
            continue
        if lane.get("committedEnvelope") is True:
            _sweep_committed_envelopes(path, name, lane, emitter, now)
            continue
        marker_path = lane.get("producerProgressPath")
        scan_budget = PROBE_STAT_BUDGET - int(
            isinstance(marker_path, str) and bool(marker_path)
        )
        observation = newest_mtime(Path(path), budget=scan_budget)
        newest = observation.newest_mtime
        if newest is None and observation.complete:
            emitter.emit(
                f"capture:{name}",
                "capture_stale",
                name,
                "unproduced",
                f"path={path};reason=no-file;"
                f"path_exists={'false' if observation.reason == 'missing' else 'true'}",
            )
            continue
        cadence = lane.get("expectedCadenceSeconds")
        stale_after = lane.get("expectedStaleAfterSeconds")
        # A declared stale budget is the lane's own statement of how long a
        # gap may last; the cadence-derived limit only stands in when no
        # budget is declared. Applying both let a 20 s cadence override a
        # 30 min budget, so a phone that batches uploads read as stale
        # every few minutes.
        limits = _capture_limits(cadence, stale_after)

        marker_stamp: float | None = None
        marker_reason: str | None = None
        if isinstance(marker_path, str) and marker_path:
            marker_stamp, marker_reason = progress_mtime(marker_path)
        marker_consistent = (
            marker_stamp is not None
            and observation.directory_mtime is not None
            and observation.directory_mtime <= marker_stamp
            and observation.reason in {None, "budget"}
        )
        progress_stamp = marker_stamp if marker_consistent else None

        if (
            not observation.complete
            and not _capture_is_fresh(newest, now, limits)
            and progress_stamp is None
        ):
            if observation.reason == "budget":
                # The bounded scan ran out before it could see the newest file
                # (usually a busy disk). That is no evidence about the lane, so
                # hold the previous verdict, as for a unit mid-transition.
                emitter.observe(f"capture:{name}")
                continue
            if marker_stamp is None:
                marker_state = marker_reason or "marker-not-declared"
            else:
                marker_state = "directory-changed-after-marker"
            emitter.emit(
                f"capture:{name}",
                "capture_stale",
                name,
                "unknown",
                f"path={path};scan_complete=false;reason={observation.reason or 'incomplete'};"
                f"newest_age_seconds={'' if newest is None else int(now) - int(newest)};"
                f"progress={marker_state}",
            )
            continue

        freshness_stamp = max(
            stamp for stamp in (newest, progress_stamp) if stamp is not None
        )
        age = int(now) - int(freshness_stamp) if freshness_stamp is not None else 0
        stale = not _capture_is_fresh(freshness_stamp, now, limits)
        evidence = (
            f"path={path};age_seconds={age};"
            f"cadence_seconds={'null' if cadence is None else cadence};"
            f"stale_after_seconds={'null' if stale_after is None else stale_after};"
            f"scan_complete={'true' if observation.complete else 'false'};"
            f"reason={observation.reason or 'none'};"
            f"freshness_witness={'producer-marker' if progress_stamp is not None and progress_stamp >= (newest or 0) else 'file'}"
        )
        emitter.emit(
            f"capture:{name}",
            "capture_stale",
            name,
            "stale" if stale else "healthy",
            evidence,
        )


def leaf(record: Any, dotted: str) -> Any:
    value = record
    for part in dotted.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def degenerate(value: Any) -> bool:
    return value is None or value == "" or value == {} or value == []


def _payload_sample(path: Path) -> list[str]:
    with path.open("rb") as source:
        offset = source.seek(0, os.SEEK_END)
        blocks: list[bytes] = []
        separators = 0
        # One extra separator covers a trailing newline and a partial record
        # at the start of the first block.
        while offset and separators <= PAYLOAD_SAMPLE_SIZE:
            size = min(offset, 16 * 1024)
            offset -= size
            source.seek(offset)
            block = source.read(size)
            blocks.append(block)
            separators += block.count(b"\n")
    if offset:
        blocks[-1] = blocks[-1].partition(b"\n")[2]
    sample = b"".join(reversed(blocks)).decode("utf-8")
    return sample.splitlines()[-PAYLOAD_SAMPLE_SIZE:]


def sweep_payloads(captures: Iterable[dict[str, Any]], emitter: Emitter) -> None:
    """A lane can write at full cadence forever with every meaningful field
    null, and every staleness check calls it healthy. A field that is
    null/empty in EVERY sampled record is the signature of a broken producer,
    not of a quiet hour -- and this is deliberately all-or-nothing, so a
    legitimately-sometimes-null field can never raise a false alarm.
    """
    for lane in captures:
        fields = lane.get("requiredPayloadFields")
        path = str(lane.get("path") or "")
        name = str(lane.get("name") or "")
        if not path or not isinstance(fields, list) or not fields:
            continue
        candidates = [
            entry
            for entry in Path(path).glob("*.jsonl")
            if entry.is_file() and not entry.name.endswith("-index.jsonl")
        ]
        if not candidates:
            continue
        newest = max(candidates, key=lambda entry: entry.stat().st_mtime)
        try:
            lines = _payload_sample(newest)
        except OSError:
            continue
        payloads = []
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                # A record with no payload at all counts as a sampled payload
                # of null -- a producer emitting envelopes with nothing in them
                # is exactly the fault this check exists for.
                payloads.append(record.get("payload"))
        # No records yet, or too few to judge: say nothing. "Lane produced
        # nothing" is the staleness check's job on this same path.
        if len(payloads) < PAYLOAD_MIN_SAMPLES:
            continue
        dead = [
            field
            for field in fields
            if all(degenerate(leaf(payload, str(field))) for payload in payloads)
        ]
        if dead:
            emitter.emit(
                f"payload:{name}",
                "capture_payload",
                name,
                "degenerate",
                f"file={newest};samples={len(payloads)};always_empty={','.join(map(str, dead))}",
            )
        else:
            emitter.emit(
                f"payload:{name}",
                "capture_payload",
                name,
                "healthy",
                f"file={newest};samples={len(payloads)}",
            )


def run_probe(command: str, timeout: float) -> int:
    """A lane's own answer to "is the thing I observe actually present?".

    Exit 0 means present, 1 means confirmed absent, anything else -- including
    timeout's 124 -- means the probe itself could not answer, which is reported
    as unknown and never silently as healthy. Run directly in the operator's
    session: every lane declaring a probe observes a session publisher
    (PipeWire, AT-SPI), which is exactly what the sentinel's root context could
    not reach.
    """
    try:
        return subprocess.run(
            ["bash", "-c", command],
            check=False,
            capture_output=True,
            timeout=timeout,
        ).returncode
    except subprocess.TimeoutExpired:
        return 124
    except OSError:
        return 3


def sweep_probes(captures: Iterable[dict[str, Any]], emitter: Emitter) -> None:
    for lane in captures:
        probe = lane.get("livenessProbe")
        if not isinstance(probe, dict) or not probe.get("command"):
            continue
        name = str(lane.get("name") or "")
        path = str(lane.get("path") or "")
        code = run_probe(str(probe["command"]), float(probe.get("timeoutSeconds") or 5))
        if code == 0:
            emitter.emit(
                f"publisher:{name}",
                "publisher_liveness",
                name,
                "healthy",
                f"path={path}",
            )
        elif code == 1:
            emitter.emit(
                f"publisher:{name}",
                "publisher_liveness",
                name,
                "publisher-absent",
                f"path={path};probe_exit={code}",
            )
        else:
            emitter.emit(
                f"publisher:{name}",
                "publisher_liveness",
                name,
                "unknown",
                f"path={path};probe_exit={code}",
            )


def mount_usage_percent(path: str) -> int | None:
    """df's own percentage, not a recomputation of it: the warn/fail lines were
    set against what df reports, reserved blocks and all."""
    # df otherwise measures the parent filesystem when a drive is absent.
    if not os.path.ismount(path):
        return None
    try:
        result = subprocess.run(
            ["df", "-P", path], check=False, capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    lines = result.stdout.splitlines()
    if len(lines) < 2:
        return None
    fields = lines[1].split()
    if len(fields) < 5:
        return None
    try:
        return int(fields[4].rstrip("%"))
    except ValueError:
        return None


def sweep_rollouts(emitter: Emitter, now: float) -> None:
    """Sample recent start dates only. Never open a rollout or retain its name."""
    root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    key = "capacity:codex-rollouts"
    sample = emitter.ledger.with_name("rollout-sizes.json")
    today = datetime.fromtimestamp(now).date()
    totals: dict[str, int] = {}
    largest = 0
    try:
        for date in (today, today - timedelta(days=1)):
            day = date.strftime("%Y/%m/%d")
            totals[day] = 0
            try:
                entries = os.scandir(root / day)
            except FileNotFoundError:
                continue
            with entries:
                for index, entry in enumerate(entries):
                    if index >= 2048:
                        # A partial aggregate cannot establish growth or recovery.
                        emitter.observe(key)
                        return
                    if not (
                        entry.name.startswith("rollout-")
                        and entry.name.endswith(".jsonl")
                    ):
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(info.st_mode):
                        totals[day] += info.st_size
                        if now - 300 <= info.st_mtime <= now:
                            largest = max(largest, info.st_size)
        previous = read_json(sample, {})
        write_json_atomic(sample, {"time": now, "bytes": totals}, mode=0o600)
    except OSError:
        emitter.observe(key)
        return

    rate = 0
    # Compare overlapping dates across midnight and count the new day from zero.
    if isinstance(previous, dict) and isinstance(previous.get("time"), (float, int)):
        elapsed = now - previous["time"]
        before = previous.get("bytes")
        if (
            30 <= elapsed <= 180
            and isinstance(before, dict)
            and all(isinstance(before.get(day, 0), int) for day in totals)
        ):
            growth = sum(size - before.get(day, 0) for day, size in totals.items())
            rate = int(max(0, growth) * 60 / elapsed / 2**20)
    size = largest // 2**20
    emitter.emit(
        key,
        "rollout_capacity",
        "codex-rollouts",
        "warning" if size >= 512 or rate >= 128 else "healthy",
        f"largest_mib={size};mib_per_min={rate}",
    )


def sweep_mounts(mounts: Iterable[dict[str, Any]], emitter: Emitter) -> None:
    for mount in mounts:
        path = str(mount.get("path") or "")
        if not path:
            continue
        warn = int(mount.get("warnPct") or 100)
        fail = int(mount.get("failPct") or 100)
        usage = mount_usage_percent(path)
        if usage is None:
            status = "unknown"
            evidence = f"usage_percent=unknown;warn_percent={warn};fail_percent={fail};probe=unavailable"
        else:
            status = "healthy"
            if usage >= warn:
                status = "warning"
            if usage >= fail:
                status = "failed"
            evidence = f"usage_percent={usage};warn_percent={warn};fail_percent={fail}"
        emitter.emit(
            f"mount:{path}",
            "mount_capacity",
            path,
            status,
            evidence,
        )


def unit_properties(
    services: Sequence[dict[str, Any]],
    prober: Callable[[Sequence[str], bool], dict[str, dict[str, str]]] | None = None,
) -> dict[tuple[str, str], dict[str, str]]:
    """One batched `systemctl show` per manager, keyed (manager, unit).

    Batched because each per-unit query used to cost three PAM journal lines
    through sudo, ~120 records a sweep on a one-minute clock -- which made the
    sentinel the second-loudest journal producer on a wear-limited disk. The
    sudo bridge is gone (this runs in the session), the batching stays.
    """
    probe = prober or (
        lambda units, user: show_units(units, user=user, properties=SERVICE_PROPERTIES)
    )
    found: dict[tuple[str, str], dict[str, str]] = {}
    for manager in ("system", "user"):
        units = [
            str(entry["unit"])
            for entry in services
            if entry.get("unit") and str(entry.get("manager") or "system") == manager
        ]
        if not units:
            continue
        for unit, properties in probe(units, manager == "user").items():
            found[(manager, unit)] = properties
    return found


def _retained_exit_failed(info: dict[str, str]) -> bool:
    # reset-failed clears Result without clearing the last main-process exit.
    # Respect systemd's accepted exit codes and clean daemon stop signals.
    try:
        code = int(info.get("ExecMainCode", "0"))
        status = int(info.get("ExecMainStatus", "0"))
    except ValueError:
        return False
    accepted = set(info.get("SuccessExitStatus", "").split())
    if code == 1:  # CLD_EXITED
        return status != 0 and str(status) not in accepted
    if code in {2, 3}:  # CLD_KILLED / CLD_DUMPED
        if info.get("Type") != "oneshot":
            accepted.update({"SIGHUP", "SIGINT", "SIGPIPE", "SIGTERM"})
        try:
            name = signal.Signals(status).name
        except ValueError:
            return True
        return name not in accepted
    return False


def sweep_services(
    services: Sequence[dict[str, Any]],
    properties: dict[tuple[str, str], dict[str, str]],
    emitter: Emitter,
) -> None:
    """Resting-state expectation derived from what systemd itself reports,
    never from a hardcoded unit list, which would rot the moment a new oneshot
    or on-demand backend is added:

      - a oneshot is SUPPOSED to go inactive once it finishes. Result and the
        retained process exit must both be clean; reset-failed alone is not
        evidence that the process succeeded;
      - a unit nothing pulls in at boot/login (WantedBy empty) is on-demand by
        design, as is a declared socket-proxy backend; inactive is its correct
        resting state. "On-demand" excuses being inactive, not having crashed,
        so the result and retained exit must both be clean;
      - anything else that isn't active is a daemon that IS supposed to be
        running and isn't.
    """
    for entry in services:
        unit = str(entry.get("unit") or "")
        if not unit:
            continue
        manager = str(entry.get("manager") or "system")
        activation_mode = str(entry.get("activationMode") or "direct")
        info = properties.get((manager, unit), {})
        active_state = info.get("ActiveState", "")
        unit_type = info.get("Type", "")
        result = info.get("Result", "")
        wanted_by = info.get("WantedBy", "")
        clean_exit = result == "success" and not _retained_exit_failed(info)
        exit_evidence = (
            f"exec_main_code={info.get('ExecMainCode', '')};"
            f"exec_main_status={info.get('ExecMainStatus', '')};"
            f"success_exit_status={info.get('SuccessExitStatus', '')}"
        )
        key = f"service:{manager}:{unit}"

        if not active_state:
            status, evidence = "unknown", f"manager={manager};probe=unreachable"
        elif active_state == "active":
            status, evidence = (
                "healthy",
                f"manager={manager};active_state={active_state}",
            )
        elif active_state == "inactive" and unit_type == "oneshot":
            status = "healthy" if clean_exit else "failed"
            evidence = (
                f"manager={manager};active_state={active_state};type=oneshot;"
                f"result={result};{exit_evidence}"
            )
        elif active_state == "inactive" and (
            activation_mode == "socket-proxy" or not wanted_by
        ):
            status = "healthy" if clean_exit else "failed"
            evidence = (
                f"manager={manager};active_state={active_state};"
                f"activation_mode={activation_mode};wanted_by=;on-demand;result={result};{exit_evidence}"
            )
        elif active_state in {"inactive", "failed"}:
            status = "failed"
            evidence = (
                f"manager={manager};active_state={active_state};type={unit_type};"
                f"result={result};wanted_by={wanted_by}"
            )
        elif active_state in {"activating", "deactivating", "reloading", "maintenance"}:
            # Mid-transition is not a verdict. Every timer-driven oneshot spends
            # its entire run in "activating", so scoring this state makes
            # ordinary work indistinguishable from an outage. Hold the previous
            # verdict: register the key so the prune keeps it, emit nothing.
            emitter.observe(key)
            continue
        else:
            status, evidence = (
                "unknown",
                f"manager={manager};active_state={active_state}",
            )

        emitter.emit(key, "service_failure", unit, status, evidence)


# --------------------------------------------------------------------------
# the whole sweep, and the OnFailure fast path
# --------------------------------------------------------------------------


def observed(inventory: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    rows = inventory.get("observedServices")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict) and row.get("kind") == kind]


def captures_of(inventory: dict[str, Any]) -> list[dict[str, Any]]:
    rows = inventory.get("captures")
    return (
        [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    )


def mounts_of(inventory: dict[str, Any]) -> list[dict[str, Any]]:
    rows = inventory.get("mounts")
    return (
        [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    )


def sweep(
    inventory: dict[str, Any],
    emitter: Emitter,
    now: float | None = None,
    prober: Callable[[Sequence[str], bool], dict[str, dict[str, str]]] | None = None,
) -> Emitter:
    """Check current inventory and record confirmed health transitions."""
    captures = captures_of(inventory)
    baseline = current_state(emitter.state)
    services = [
        *observed(inventory, "service"),
        *reported_failures_outside(inventory, emitter.state),
    ]
    properties = unit_properties(services, prober)
    now = time.time() if now is None else now
    sweep_captures(captures, emitter, now)
    sweep_capture_attempts(captures, emitter, now)
    sweep_payloads(captures, emitter)
    sweep_probes(captures, emitter)
    sweep_mounts(mounts_of(inventory), emitter)
    sweep_rollouts(emitter, now)
    sweep_services(services, properties, emitter)
    emitter.prune(baseline)
    # This timer always observes itself mid-activation. Only its actual main
    # process reaching the end of the sweep witnesses a completed pass.
    unit = "sinnix-health-sweep.service"
    own = properties.get(("user", unit), {})
    if own.get("ActiveState") == "activating" and own.get("MainPID") == str(
        os.getpid()
    ):
        emitter.emit(
            f"service:user:{unit}",
            "service_failure",
            unit,
            "healthy",
            "manager=user;source=completed-sweep",
        )
    return emitter


MANAGERS = frozenset({"user", "system"})


def validated_manager(value: object) -> str:
    if not isinstance(value, str) or value not in MANAGERS:
        raise ValueError(f"manager must be 'user' or 'system', not {value!r}")
    return value


def emit_failure(
    unit: str,
    result: str,
    inventory: dict[str, Any],
    emitter: Emitter | None = None,
    *,
    manager: str | None = None,
) -> None:
    """The OnFailure hook's event: systemd REPORTING a failure rather than the
    sweep sampling for one.

    An OnFailure= hook fires exactly once, so requiring a second agreeing
    observation would discard the most authoritative signal there is -- hence
    force_confirm. The key is the sweep's own key, not a private one: when they
    differed, the sweep's prune deleted the fast path's key on its next run, so
    the same unit failing again always looked like a first-ever transition and
    notified again, while the recovery -- recorded by the sweep under its own
    key -- never paired with the outage the operator was told about.
    """
    if "." not in unit:
        unit = f"{unit}.service"
    if manager is not None:
        manager = validated_manager(manager)
    else:
        manager = "system"
        for entry in observed(inventory, "service"):
            if entry.get("unit") == unit:
                manager = str(entry.get("manager") or "system")
                break
    (emitter or Emitter()).emit(
        f"service:{manager}:{unit}",
        "service_failure",
        unit,
        "failed",
        f"manager={manager};source=onfailure;result={result or 'unknown'}",
        force_confirm=True,
    )


def reported_failures_outside(
    inventory: dict[str, Any], state: Path
) -> list[dict[str, Any]]:
    """Units the OnFailure hook reported failed that the inventory does not
    list. The sweep judges them like inventory services until they recover, so
    a failing timer unit keeps its record (and its reminder) instead of being
    pruned on the next sweep and paging as new on its next failure; once it
    succeeds the healthy verdict pairs with the outage and the key retires."""
    listed = {
        (str(entry.get("manager") or "system"), str(entry.get("unit") or ""))
        for entry in observed(inventory, "service")
    }
    found: list[dict[str, Any]] = []
    for key, entry in current_state(state).items():
        if not key.startswith("service:"):
            continue
        _, manager, unit = key.split(":", 2)
        status = entry.get("status") if isinstance(entry, dict) else entry
        if status in (None, "", "healthy") or (manager, unit) in listed:
            continue
        if manager in MANAGERS:
            found.append({"unit": unit, "manager": manager})
    return found


def current_state(state: Path | None = None) -> dict[str, Any]:
    value = read_json(state or state_path(), {})
    return value if isinstance(value, dict) else {}


def shutdown_stop(result: str) -> bool:
    """Only excuse SIGTERM when systemd confirms a shutdown transaction."""
    status = os.environ.get("EXIT_STATUS") or os.environ.get("MONITOR_EXIT_STATUS")
    if result != "signal" or status != "TERM":
        return False
    try:
        # Even a normal shutdown has a nonzero exit from is-system-running.
        state = subprocess.run(
            ["systemctl", "is-system-running"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return state.stdout.strip() == "stopping"


def main(argv: Sequence[str] | None = None) -> int:
    """`sinnix-health sweep` (the minute timer) and `sinnix-health
    emit-failure` (each notified unit's failure hooks)."""
    parser = argparse.ArgumentParser(prog="sinnix-health")
    parser.add_argument(
        "--inventory", type=Path, default=runtime_inventory.default_path()
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sweep", help="judge every inventory surface once")
    failure = commands.add_parser(
        "emit-failure", help="record and announce one unit's failure"
    )
    failure.add_argument("--unit", required=True)
    failure.add_argument("--result", default="unknown")
    failure.add_argument("--manager", choices=sorted(MANAGERS))
    args = parser.parse_args(argv)
    inventory, error = runtime_inventory.load(args.inventory)
    if args.command == "sweep":
        if inventory is None:
            print(f"sinnix-health: {error}", file=sys.stderr)
            return 1
        sweep(inventory, Emitter())
        return 0
    if shutdown_stop(args.result):
        print(f"sinnix-health: {args.unit} stopped by SIGTERM during shutdown")
        return 0
    # The journal line: the hook's own unit logs which unit failed and how.
    print(
        f"sinnix-health: {args.unit} ({args.manager or 'system'}) failed: result={args.result}",
        file=sys.stderr,
    )
    emit_failure(args.unit, args.result, inventory or {}, manager=args.manager)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
