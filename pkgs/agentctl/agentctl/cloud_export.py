"""Write the history of hosted sessions for another tool, such as Polylogue.

The format is `hosted-session/1`, described in docs/hosted-session-exchange.md.
Every line is derived from receipts alone, so the same receipts always give the
same line, and each saved change gives a higher revision. Nothing here contacts
anyone, and no line holds a brief, message, title, credential or local path.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any, Iterable

from sinnix_lib.atomic import atomic_publish
from sinnix_lib.lock import flock

from . import cloud_receipts, cloud_state
from .agents import AgentError
from .config import Config
from .operator_view import parse_stamp

SCHEMA = "hosted-session/1"
# Raise it when the same receipts are written in another way.
LAYOUT = 1

Row = dict[str, Any]


def lines(
    config: Config, wanted: set[str] | None = None, *, new_store: bool = False
) -> tuple[list[str], list[str]]:
    """One line per known session, oldest first, and the unreadable receipts.

    ``wanted`` limits the lines to the sessions of these receipts.
    """
    _settle(config)
    rows, unreadable = cloud_receipts.sessions(config)
    everything = [one for row in rows for one in (row, *row["follow_ups"])]
    store = _store(config, sum(map(_changes, everything)), new_store)
    chosen: dict[tuple[str, str], Row] = {}
    # A session that was launched here and also adopted is one session.
    for row in sorted(rows, key=lambda row: row["kind"] == "adopted"):
        if row["session_id"] and row["kind"] != "follow_up":
            chosen.setdefault((row["provider"], row["session_id"]), row)
    kept = sorted(
        (row for row in chosen.values() if wanted is None or row["id"] in wanted),
        key=lambda row: (row["created_at"], row["id"]),
    )
    return [
        json.dumps(_session(row, store), separators=(",", ":"), allow_nan=False)
        for row in kept
    ], unreadable


def _changes(record: Row) -> int:
    return record.get("revision", 1)


def _settle(config: Config) -> None:
    """Save the end of each lost launcher, which readers otherwise only derive."""
    for row in cloud_receipts.scan(config)[0]:
        if row["launcher"] == "ended" and row["client"]["outcome"] == "lost":
            record = cloud_receipts.load(config, row["id"])
            if record and cloud_receipts.lost(record):
                cloud_receipts.update(config, row["id"], lambda _: None)


def _store(config: Config, changes: int, new: bool) -> str:
    """The random name of this store. A copied or restored one gets a new name.

    A copy of the anchor cannot keep its change time. A restore that leaves the
    anchor alone brings receipts back that had fewer changes.
    """
    directory = cloud_receipts.directory(config)
    anchor, path = directory / "store.anchor", directory / "store.json"
    with flock(directory / "store.lock", timeout=cloud_receipts.LOCK_SECONDS):
        try:
            known = json.loads(path.read_bytes())
            same = (
                known["anchor"] == anchor.stat().st_ctime_ns
                and known["changes"] <= changes
            )
        except (OSError, ValueError, KeyError, TypeError):
            same = False
        if new or not same:
            anchor.unlink(missing_ok=True)
            anchor.touch(mode=0o600)
            known = {"store": uuid.uuid4().hex, "anchor": anchor.stat().st_ctime_ns}
        known["changes"] = changes
        atomic_publish(path, json.dumps(known).encode() + b"\n", fsync=True)
        return known["store"]


def _stamp(text: str) -> str:
    moment = parse_stamp(text)
    if moment is None:
        raise AgentError(f"a cloud receipt holds an unreadable time: {text!r}")
    moment = moment.astimezone(UTC)
    precision = "milliseconds" if moment.microsecond else "seconds"
    return moment.isoformat(timespec=precision).replace("+00:00", "Z")


def _time(text: str | None, source: str = "local") -> Row | None:
    return {"at": _stamp(text), "source": source} if text else None


def _session(row: Row, store: str) -> Row:
    receipts = [row, *row["follow_ups"]]
    codex, adopted = row["provider"] == "codex", row["kind"] == "adopted"
    gaps = {}
    if (created := _created(row)) is None:
        gaps["created"] = "not_reported"
    if row.get("project") is None:
        gaps["project"] = "not_recorded"
    if row["base"] is None:
        gaps["base"] = "external" if adopted else "not_recorded"
    if (activity := _activity(row)) is None:
        gaps["activity"] = "not_observed" if codex else "not_reported"
    if row.get("result_source") == "commit_trailer":
        gaps["deliveries.before"] = "not_observed"
    return {
        "schema": SCHEMA,
        "provider": row["provider"],
        "session_id": row["session_id"],
        "store": store,
        "revision": sum(map(_changes, receipts)) * 1000 + LAYOUT,
        "as_of": max(_stamp(one["updated_at"]) for one in receipts),
        "origin": "adopted" if adopted else "launched",
        "created": created,
        "project": row.get("project"),
        "repository": row["repository"],
        "base": row["base"]
        and {name: row["base"][name] for name in ("branch", "commit")},
        "turns": [_turn(one) for one in _listed(row)],
        "activity": activity,
        "deliveries": [_delivery(row)] if row["result_branch"] else [],
        "gaps": gaps,
    }


def _listed(row: Row) -> Iterable[Row]:
    # What the client refused never reached the session.
    return [
        one for one in cloud_state.submitted(row) if one["submission"] != "rejected"
    ]


def _created(row: Row) -> Row | None:
    """Codex names a thread by a UUID that holds the time of its creation."""
    try:
        name = uuid.UUID(row["session_id"])
        if name.version != 7:
            return None
        moment = datetime.fromtimestamp((name.int >> 80) / 1000, UTC)
    except (ValueError, OverflowError, OSError):
        return None
    return _time(moment.isoformat(), "session_id")


def _activity(row: Row) -> Row | None:
    seen = row.get("activity")
    return seen and {
        "state": seen["state"],
        "reason": None,
        # Only a turn that ended during the look has a known end.
        "turn": seen["turn"],
        "observed": _time(seen["observed_at"]),
        "source": "codex resume --cloud",
    }


def _turn(one: Row) -> Row:
    turn, codex = one["turn"], one["provider"] == "codex"
    outcome = turn["state"] if turn["state"] in ("completed", "failed") else None
    unknown = (
        "not_reported"
        if not codex
        else "running"
        if one["launcher"] == "running" or turn["state"] == "blocked"
        else "stream_lost"
    )
    gaps = {
        "provider_ref": "not_reported",
        "model.observed": "not_reported",
        "effort.observed": "not_reported",
    }
    started = turn.get("started_at")
    if not started:
        # Receipts from before this field know that the turn ran, but not since when.
        old = "started_at" not in turn and turn["state"] != "unobserved"
        gaps["times.started"] = "not_recorded" if old else unknown
    if outcome is None:
        gaps["outcome"] = gaps["times.ended"] = unknown
    accepted = one["submission"] == "submitted"
    if not accepted:
        pending = one["launcher"] == "running"
        gaps["times.accepted"] = "running" if pending else "stream_lost"
    if "launched_by" not in one:
        gaps["launched_by"] = "not_recorded"
    usage = one.get("usage")
    if usage is None:
        old = "usage" not in one and outcome is not None and codex
        gaps["usage"] = "not_recorded" if old else one.get("usage_gap") or unknown
    return {
        "id": one["id"],
        "provider_ref": None,
        "kind": "follow_up" if one["kind"] == "follow_up" else "task",
        "submission": "accepted" if accepted else "uncertain",
        "outcome": outcome,
        "times": {
            "requested": _time(one["created_at"]),
            "accepted": _time(one["submitted_at"] if accepted else None),
            "started": _time(started),
            "ended": _time(turn["observed_at"] if outcome else None),
        },
        "model": {"requested": one["model"], "observed": None},
        "effort": {"requested": one["effort"], "observed": None},
        "launched_by": one.get("launched_by"),
        "usage": usage,
        "amounts": [],
        "gaps": gaps,
    }


def _delivery(row: Row) -> Row:
    look, last = row["delivery"], row["delivered"]
    pull, checks = row.get("pull_request"), row.get("checks")
    source = row.get("result_source") or (
        # Before the source had a field, only the operator attached one later.
        "operator" if row.get("result_tracked_at") else "request"
    )
    return {
        "branch": row["result_branch"],
        "claimed_by": source,
        "before": row["result_before"],
        "head": look and look["head"],
        "changed": look and look["changed"],
        "observed": _time(look and look["observed_at"]),
        "last_change": last
        and {"head": last["head"], "observed": _time(last["observed_at"])},
        "pull_request": pull and {name: pull[name] for name in ("number", "state")},
        "checks": checks
        and {
            "commit": checks["commit"],
            "state": checks["state"],
            "observed": _time(checks["observed_at"]),
        },
    }
