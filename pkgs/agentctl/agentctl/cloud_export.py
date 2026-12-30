"""Write the history of hosted sessions for another tool, such as Polylogue.

The format is `hosted-session/1`, described in docs/hosted-session-exchange.md.
Every line is derived from receipts alone, so the same receipts always give the
same line, and each saved change gives a higher revision. A revision never comes
back with other content under the same store name: the directory gets a new name
as soon as its receipts did not simply go on from the last export. Nothing here
contacts anyone, and no line holds a brief, message, title, credential or local
path.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

from sinnix_lib.atomic import atomic_publish
from sinnix_lib.lock import LockBusy, flock

from . import cloud_receipts, cloud_state
from .agents import AgentError
from .config import Config
from .operator_view import parse_stamp

SCHEMA = "hosted-session/1"
# Raise it when the same receipts are written in another way.
LAYOUT = 1

# How long one export waits for another. Each takes far less.
WAIT_SECONDS = 10.0

Row = dict[str, Any]
Name = tuple[str, str]  # provider and session ID


def lines(
    config: Config, wanted: set[str] | None = None, *, new_store: bool = False
) -> tuple[list[str], list[str]]:
    """One line per known session, oldest first, and what is missing here.

    ``wanted`` limits the lines to the sessions of these receipts.
    """
    directory = cloud_receipts.directory(config)
    try:
        # Reading and comparing are one step. An export that read before another
        # one and compared after it would find receipts that went back.
        with flock(directory / "store.lock", timeout=WAIT_SECONDS):
            rows, missing = _read(config)
            receipts = [one for row in rows for one in (row, *row["follow_ups"])]
            store, cut = _store(directory, receipts, new_store)
    except LockBusy:
        raise AgentError("another export is still running") from None
    named: dict[Name, list[Row]] = defaultdict(list)
    for one in receipts:
        named[one["provider"], one["session_id"]].append(one)
    chosen: dict[Name, Row] = {}
    # A session that was launched here and also adopted is one session.
    for row in sorted(rows, key=lambda row: row["kind"] == "adopted"):
        if row["session_id"] and row["kind"] != "follow_up":
            chosen.setdefault((row["provider"], row["session_id"]), row)
    kept = [
        name
        for name, row in chosen.items()
        if name not in cut and (wanted is None or row["id"] in wanted)
    ]
    kept.sort(key=lambda name: (chosen[name]["created_at"], chosen[name]["id"]))
    missing += [
        f"{provider} {session}, because one of its receipts cannot be read"
        for provider, session in sorted(cut)
    ]
    return [
        json.dumps(
            _session(chosen[name], named[name], store),
            separators=(",", ":"),
            allow_nan=False,
        )
        for name in kept
    ], missing


def _read(config: Config) -> tuple[list[Row], list[str]]:
    """Every session, once each receipt holds all that a line says of it.

    Readers only derive the end of a lost launcher. It is saved first, so that
    no revision stands for two states.
    """
    while True:
        rows, unreadable = cloud_receipts.sessions(config)
        open_ends = [
            one["id"]
            for row in rows
            for one in (row, *row["follow_ups"])
            if one["client"]["outcome"] == "lost"
            and (record := cloud_receipts.load(config, one["id"]))
            and cloud_receipts.lost(record)
        ]
        if not open_ends:
            return rows, unreadable
        for receipt in open_ends:
            cloud_receipts.update(config, receipt, lambda _: None)


def _changes(record: Row) -> int:
    return record.get("revision", 1)


def _place(record: Row) -> list[Any]:
    """What must not go back between two exports, as JSON keeps it."""
    return [
        *(_changes(record), record["updated_at"]),
        *(record["provider"], record["session_id"]),
    ]


def _goes_on(old: list[Any], new: list[Any] | None) -> bool:
    if new is None:  # removed
        return False
    # The same number at another time is another change.
    return (new[0] > old[0] or new[:2] == old[:2]) and old[3] in (None, new[3])


def _store(directory: Path, receipts: list[Row], new: bool) -> tuple[str, set[Name]]:
    """The random name of this store, and the sessions it cannot tell whole.

    `store.json` holds the place of every receipt at the last export, and the
    anchor holds the change time of that file, which no copy or restore keeps.
    A receipt that cannot be read stays where it was. A line without it could
    replace a better one, so its session has to wait.
    """
    anchor, path = directory / "store.anchor", directory / "store.json"
    places = {one["id"]: _place(one) for one in receipts}
    cut: set[Name] = set()
    try:
        known = json.loads(path.read_bytes())
        for receipt, old in known["receipts"].items():
            if receipt not in places and (directory / f"{receipt}.json").exists():
                places[receipt] = old
                if old[3] is not None:
                    cut.add((old[2], old[3]))
        same = anchor.read_text() == str(path.stat().st_ctime_ns) and all(
            _goes_on(old, places.get(receipt))
            for receipt, old in known["receipts"].items()
        )
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        same = False
    if new or not same:
        # Nobody has a line of this name yet, so no session has to wait.
        places, cut = {one["id"]: _place(one) for one in receipts}, set()
        known = {"store": uuid.uuid4().hex, "receipts": None}
    if known["receipts"] != places:
        known["receipts"] = places
        atomic_publish(path, json.dumps(known).encode() + b"\n", fsync=True)
        changed = str(path.stat().st_ctime_ns)
        atomic_publish(anchor, changed.encode(), fsync=True)
    return known["store"], cut


def _stamp(text: str) -> str:
    moment = parse_stamp(text)
    if moment is None:
        raise AgentError(f"a cloud receipt holds an unreadable time: {text!r}")
    moment = moment.astimezone(UTC)
    precision = "milliseconds" if moment.microsecond else "seconds"
    return moment.isoformat(timespec=precision).replace("+00:00", "Z")


def _time(text: str | None, source: str = "local") -> Row | None:
    return {"at": _stamp(text), "source": source} if text else None


def _session(row: Row, receipts: list[Row], store: str) -> Row:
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
