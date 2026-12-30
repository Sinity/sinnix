"""How far the capture of hosted logs has come, and what that means per session.

`cloud_capture` writes ``<state_dir>/cloud/capture/sessions.json``. It has for
each session which kinds of log are kept, which sources could not be used and why,
the last attempt to read it from its provider and the time of the next one. A
reader that rests has its reason and the time since when it could not read here
once, and not with every session.

`standing` answers from that and from the receipts alone whether the log of a
session is kept. Nothing here asks anybody or looks into a log.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sinnix_lib.atomic import atomic_publish

from . import claude_copies, cloud_state, codex_files, codex_history, codex_streams
from .cloud_archive import private
from .config import Config
from .operator_view import age, parse_stamp

STATES = ("captured", "partial", "missing")
# Which kind of log each way of retrieval gives. Others are no conversation.
KINDS = {
    codex_history.METHOD: "history",
    codex_files.METHOD: "export",
    codex_streams.METHOD: "stream",
    codex_streams.FROM_OUTPUT: "stream",
    claude_copies.METHOD: "copy",
}
# The kinds that a reader of `cloud_capture` gives, by provider.
READ = {"codex": "history", "claude": "copy"}

REASONS = {
    "was_running": "A turn was still running when it was read.",
    "went_on": "The session went on since.",
    "rendered": "Only an export as text is kept, which can lack the tool calls.",
    "own_turns": "Only turns that AgentCTL followed are kept.",
    "copied": "A copy by Claude's client can lack messages without saying so.",
    "compacted": "Every copy starts at a compaction, without what was summarized.",
    "messages_missing": "Confirmed messages that are in no copy: {absent}.",
    "mid_turn": "The last copy ends within a turn.",
    "followed": "Its client still follows the first turn.",
    "not_read": "It was not read yet.",
    "not_searched": "The local copies were not all looked at yet.",
    "reader_off": "This machine has no log of it, and no reader for this provider "
    "is turned on.",
    "not_found": "The provider does not know this session.",
    "no_history": "The provider has no entry for this session.",
    "no_local_checkout": "This machine has no checkout of its repository, in which "
    "Claude's client could copy it.",
    "names_another_session": "The copy that Claude's client made names another one.",
}
# What stands in the way of a whole reader, where its name does not say enough.
OBSTACLES = {
    "clients_held_back": "a cutover holds agent clients back",
    "client_asks_something": "the client asks something first, which nobody answers "
    "for you. Start it once yourself",
    "model_was_used": "the last copy shows the use of a model, so no other is made "
    "until you name a session to capture",
}

# What each kind of log lacks from the start, the best kind first.
LACKS = {
    "history": [],
    "export": ["rendered"],
    "stream": ["own_turns"],
    "copy": ["copied"],
}

Session = Mapping[str, Any]


@dataclass
class Progress:
    as_of: str | None = None
    # By provider: `off`, or `read_at`, `reason`, `failing_since`, `failures`,
    # `again_at` and whether somebody was `told`.
    readers: dict[str, dict[str, Any]] = field(default_factory=dict)
    # By provider and session ID: `logs`, `gaps`, the last `read`, `again_at`, and
    # `passed_at` for one that made its reader stop.
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    # When all local copies of Claude sessions were last looked at.
    searched_at: str | None = None


def name(provider: str, session: str) -> str:
    return f"{provider}/{session}"


def folder(config: Config) -> Path:
    return config.state_dir / "cloud" / "capture"


def load(config: Config) -> Progress | None:
    """What the last run left, or None if there was none that can be read."""
    try:
        return Progress(**json.loads((folder(config) / "sessions.json").read_bytes()))
    except (OSError, ValueError, TypeError):
        return None


def save(config: Config, progress: Progress) -> None:
    write(config, "sessions.json", vars(progress))


def write(config: Config, file: str, value: Mapping[str, Any]) -> None:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    path = private(folder(config)) / file
    if not path.exists() or path.read_bytes() != raw + b"\n":
        atomic_publish(path, raw + b"\n", fsync=True)


def kept(descriptions: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """The newest log of each kind among these descriptions, oldest first."""
    found: dict[str, dict[str, Any]] = {}
    for about in descriptions:
        if kind := KINDS.get(about.get("method")):
            before = found.get(kind, {"count": 0, "compacted": True})
            start = (about.get("completeness") or {}).get("start")
            found[kind] = {
                "at": about["retrieved_at"],
                "running": about.get("running") is True,
                "count": before["count"] + 1,
            }
            if kind == "copy":
                compacted = before["compacted"] and start == "missing"
                found[kind]["compacted"] = compacted
    return found


@dataclass(frozen=True)
class Look:
    """The last moment for which a session's stored log is known."""

    at: datetime
    running: bool
    last: datetime | None = None  # the newest entry in it, if that is known


def looked(provider: str, known: Mapping[str, Any]) -> Look | None:
    """What the newest log that a reader gave is good for.

    A later read without news leaves no new log, and it counts all the same.
    """
    newest, read = known.get("logs", {}).get(READ[provider]), known.get("read")
    if newest is None:
        return None
    # A description has whole seconds only, so it can be that much newer.
    at, running = parse_stamp(newest["at"]) + timedelta(seconds=1), newest["running"]
    if read and not read["reason"]:
        done = parse_stamp(read["at"])
        if done + timedelta(seconds=1) >= at:
            at, running = done, read["running"]
    if provider == "claude":  # only the copies themselves can say it
        running = newest.get("ended") is False
        at = parse_stamp(newest.get("made")) or at
        at = max(filter(None, (at, parse_stamp(newest.get("seen")))))
    return Look(at, running, parse_stamp(newest.get("last")))


def stirred(session: Session) -> datetime | None:
    """The newest known moment at which this session had something to say."""
    stamps = []
    for one in cloud_state.submitted(session):
        stamps += [one["submitted_at"], one["turn"]["observed_at"]]
    seen = session.get("activity")
    if seen and seen["state"] != "idle":
        stamps.append(seen["observed_at"])
    moments = [parse_stamp(stamp) for stamp in stamps]
    if work := session["delivered"]:
        # The commit has its author's time, which can be any.
        looked, made = (
            parse_stamp(work.get(name)) for name in ("observed_at", "committed_at")
        )
        moments.append(min(made, looked) if made and looked else looked)
    return max(filter(None, moments), default=None)


def followed(session: Session) -> bool:
    """Whether a client of AgentCTL still hears what this session does."""
    return any(one["launcher"] == "running" for one in cloud_state.submitted(session))


def standing(session: Session, progress: Progress | None) -> dict[str, Any] | None:
    """Whether the log of this session is kept, and what is known to be missing.

    None as long as no capture ever ran on this machine.
    """
    provider, native = session["provider"], session["session_id"]
    if progress is None or native is None:
        return None
    known = progress.sessions.get(name(provider, native), {})
    logs, read = known.get("logs", {}), known.get("read") or {}
    trouble, look = read.get("reason"), looked(provider, known)
    state, as_of, reasons = "missing", None, []
    absent = logs.get("copy", {}).get("absent")
    if kind := next((one for one in LACKS if one in logs), None):
        newest = logs[kind]
        reasons += LACKS[kind]
        if newest.get("compacted"):
            reasons.append("compacted")
        if kind == "copy" and absent:
            reasons.append("messages_missing")
        if look is None:
            look = Look(parse_stamp(newest["at"]), newest["running"])
        if look.running:
            reasons.append("mid_turn" if kind == "copy" else "was_running")
        if (last := stirred(session)) and last > look.at:
            reasons.append("went_on")
        as_of = look.at.isoformat(timespec="milliseconds")
        state = "partial" if reasons else "captured"
    elif provider == "claude" and not progress.searched_at:
        reasons.append("not_searched")
    elif trouble:
        reasons.append(trouble)
    elif followed(session):
        reasons.append("followed")
    elif progress.readers.get(provider, {}).get("off"):
        reasons.append("reader_off")
    else:
        reasons.append("not_read")
    return {
        "state": state,
        "reasons": reasons,
        "as_of": as_of,
        "text": " ".join(said(one, absent) for one in reasons)
        or "Its whole stored history is kept.",
        "gaps": known.get("gaps", []),
        "tried_at": read.get("at"),
        "trouble": trouble,
        "again_at": known.get("again_at"),
    }


def said(reason: str, absent: int | None = None) -> str:
    text = REASONS.get(reason)
    if text is None:
        return f"It could not be read: {reason.replace('_', ' ')}."
    return text.replace("{absent}", str(absent))


def reader_text(reader: Mapping[str, Any], now: datetime) -> str:
    """Whether the logs of this provider can be read, and since when they cannot."""
    if reader.get("off"):
        return "no reader is turned on"
    if reason := reader.get("reason"):
        text = f"nothing could be read for {age(reader['failing_since'], now)}"
        text += f": {OBSTACLES.get(reason, reason.replace('_', ' '))}"
        if reader.get("read_at"):
            text += f"; the last read was {age(reader['read_at'], now)} ago"
        return text
    if at := reader.get("read_at"):
        return f"last read {age(at, now)} ago"
    return "nothing was read yet"


def totals(
    standings: Iterable[dict[str, Any] | None], progress: Progress | None
) -> dict[str, Any] | None:
    """How many sessions have their log, why others have none, and each reader."""
    if progress is None:
        return None
    found = [one for one in standings if one]
    states = Counter(one["state"] for one in found)
    return {
        "as_of": progress.as_of,
        **{state: states[state] for state in STATES},
        "missing_because": dict(
            Counter(one["reasons"][0] for one in found if one["state"] == "missing")
        ),
        "readers": {
            provider: {name: value for name, value in reader.items() if name != "told"}
            for provider, reader in progress.readers.items()
        },
    }


def totals_text(found: Mapping[str, Any], now: datetime) -> str:
    """The same for a person: first the numbers, then what stands in the way."""
    lines = [f"logs: {', '.join(f'{found[state]} {state}' for state in STATES)}"]
    for reason, count in found["missing_because"].items():
        lines.append(f"  {count} missing: {said(reason)}")
    for provider, reader in found["readers"].items():
        lines.append(f"  {provider}: {reader_text(reader, now)}")
    return "\n".join(lines)


def annotate(
    sessions: Sequence[dict[str, Any]], progress: Progress | None
) -> dict[str, Any] | None:
    """Put the standing of its log into each session, and give the totals."""
    for session in sessions:
        session["log"] = standing(session, progress)
    return totals((session["log"] for session in sessions), progress)
