"""Private receipts of hosted submissions: what was asked for and what was seen.

One JSON file per submission in ``<state_dir>/cloud``, written before the
provider's client starts, so a launcher that dies leaves evidence that a remote
task may exist. A receipt holds identities, states and times. The brief, the
client's output and the session title stay out of it; the request is only a
digest.

The launcher holds ``<id>.lock`` from before the submission until its client has
ended. The kernel drops that lock with the process, so a free lock under a
record that still says ``submitting`` or ``running`` means the launcher was
lost. Readers derive that state; they never guess at the remote one.

``kind`` separates what AgentCTL did from what it was told: a ``submission`` is
its own launch, an ``adopted`` record names a session that already existed. A
``follow_up`` is a message to a session that has one of these two. It is a
receipt of its own, so it is sent at most once by the same rules. What was seen
later of the session itself is kept in the first receipt.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from sinnix_lib.atomic import atomic_publish
from sinnix_lib.lock import LockBusy, flock

from .agents import AgentError
from .config import Config

SCHEMA_VERSION = 1
ID = re.compile(r"cloud-[0-9a-f]{32}")
CLAUDE_SESSION = re.compile(r"(?:session|cse)_[A-Za-z0-9_-]+")
CODEX_SESSION = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
CLAUDE_URL = re.compile(r"https://claude\.ai/code/([A-Za-z0-9_-]+)/?(?:\?\S*)?")
# Readers and later looks hold the lock for one file operation at most. Only
# `cloud track` keeps it longer, for one bounded look at the remote branch.
LOCK_SECONDS = 2.0


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def new_id(key: str | None) -> str:
    """The same key always names the same receipt."""
    return "cloud-" + (digest("cloud-key", key)[:32] if key else uuid.uuid4().hex)


def canonical(provider: str, session: str | None) -> str | None:
    """Claude names one session `cse_X` inside it and `session_X` everywhere else."""
    if provider == "claude" and session and session.startswith("cse_"):
        return "session_" + session.removeprefix("cse_")
    return session


def session_name(provider: str, text: str) -> str:
    """An existing session as the provider names it; Claude's URL also works."""
    if provider == "claude":
        if match := CLAUDE_URL.fullmatch(text):
            text = match[1]
        pattern, wanted = CLAUDE_SESSION, "session_... or its claude.ai/code URL"
    else:
        pattern, wanted = CODEX_SESSION, "a lowercase thread UUID"
    if not pattern.fullmatch(text):
        raise AgentError(f"not a {provider} session ID: use {wanted}")
    return canonical(provider, text)


# What later looks add about the result branch.
RESULT_LOOKS = ("delivery", "delivered", "pull_request", "checks")


def blank(kind: str, receipt: str, provider: str, **known: Any) -> dict[str, Any]:
    """A record with every field. What nobody has said yet is None."""
    return {
        "schema_version": SCHEMA_VERSION,
        "revision": 0,
        "id": receipt,
        "kind": kind,
        "request": None,
        "provider": provider,
        "project": None,
        "repository": None,
        "remote": None,
        "checkout": None,
        "base": None,
        "environment": None,
        "model": None,
        "effort": None,
        "allowed": None,
        "result_branch": None,
        "result_before": None,
        "result_source": None,
        "job_id": None,
        "launched_by": None,
        "client_version": None,
        "created_at": now(),
        "submission": "submitting",
        "submission_reason": None,
        "session_id": None,
        "submitted_at": None,
        "turn": {"state": "unobserved", "started_at": None, "observed_at": None},
        "client": {
            "outcome": None,
            "exit_code": None,
            "ended_at": None,
            "heard_at": None,
        },
        "usage": None,
        "usage_gap": None,
        "activity": None,
        "looked": {},
        **dict.fromkeys(RESULT_LOOKS),
        "acknowledged": None,
        **known,
    }


def _path(config: Config, name: str) -> Path:
    return config.state_dir / "cloud" / name


def directory(config: Config) -> Path:
    """Where the receipts are, readable only by their owner."""
    path = _path(config, "")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def load(config: Config, receipt: str) -> dict[str, Any] | None:
    """The stored record. An unreadable one is an error, never an absent one."""
    path = _path(config, f"{receipt}.json")
    try:
        record = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise AgentError(f"cannot read the cloud receipt {path}: {error}") from error
    if (
        not isinstance(record, dict)
        or record.get("schema_version") != SCHEMA_VERSION
        or record.get("id") != receipt
    ):
        raise AgentError(f"{path} is not a cloud receipt this version can read")
    record["session_id"] = canonical(record["provider"], record["session_id"])
    return record


def save(config: Config, record: dict[str, Any]) -> None:
    """Replace the record on disk, surviving a crash. The caller has the lock."""
    record["updated_at"] = now()
    # Never reused for other content. Receipts from before it count as one.
    record["revision"] = record.get("revision", 1) + 1
    atomic_publish(
        _path(config, f"{record['id']}.json"),
        json.dumps(record, sort_keys=True).encode() + b"\n",
        fsync=True,
    )


@contextmanager
def exclusive(config: Config, receipt: str) -> Iterator[None]:
    """Own the receipt; `LockBusy` when a live launcher already does."""
    with flock(directory(config) / f"{receipt}.lock", timeout=LOCK_SECONDS):
        yield


def observe(config: Config, receipt: str) -> dict[str, Any] | None:
    """The record as a reader sees it, with the state of its launcher."""
    try:
        lock = _path(config, f"{receipt}.lock").open("rb")
    except FileNotFoundError:
        # A launcher makes the lock first. A copy of the receipts can lack it.
        record = load(config, receipt)
        return record and view(record, live=False)
    with lock:
        try:
            # Shared, so that two readers do not see each other as a launcher.
            # Read under the lock: no launcher can start or end in between.
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            live = False
        except BlockingIOError:
            live = True
        record = load(config, receipt)
    return record and view(record, live=live)


def lost(record: dict[str, Any]) -> dict[str, Any]:
    """What a free lock adds to a record whose launcher could not finish it."""
    if record["kind"] == "adopted" or record["client"]["outcome"] is not None:
        return {}
    ended: dict[str, Any] = {"client": {**record["client"], "outcome": "lost"}}
    if record["submission"] == "submitting":
        ended["submission"] = "uncertain"
    if record["turn"]["state"] == "running":
        ended["turn"] = {**record["turn"], "state": "disconnected"}
    return ended


def view(record: dict[str, Any], *, live: bool) -> dict[str, Any]:
    live = live and record["client"]["outcome"] is None
    return {
        **record,
        **({} if live else lost(record)),
        "launcher": None
        if record["kind"] == "adopted"
        else "running"
        if live
        else "ended",
        "native": native(record["provider"], record["session_id"]),
    }


def native(provider: str, session: str | None) -> dict[str, Any] | None:
    """The provider's own ways back into a session, for the operator to run."""
    if session is None:
        return None
    if provider == "claude":
        return {
            "url": f"https://claude.ai/code/{session}",
            "open": ["claude", "--teleport", session],
            "send": [
                *("claude", "-p", "MESSAGE", "--cloud", session),
                *("--output-format", "json"),
            ],
        }
    return {
        "open": ["codex", "resume", "--cloud", session],
        "send": ["codex", "exec", "resume", "--cloud", session, "MESSAGE"],
    }


def scan(config: Config) -> tuple[list[dict[str, Any]], list[str]]:
    """Every receipt, newest first, and the reasons for any that cannot be read."""
    rows, unreadable = [], []
    for path in _path(config, "").glob("cloud-*.json"):
        try:
            row = observe(config, path.stem)
        except AgentError as error:
            unreadable.append(str(error))
            continue
        if row is not None:
            rows.append(row)
    rows.sort(key=lambda row: (row["created_at"], row["id"]), reverse=True)
    return rows, sorted(unreadable)


def sessions(config: Config) -> tuple[list[dict[str, Any]], list[str]]:
    """One row per session or launch, newest first, with its later messages.

    A launch that named no session has a row of its own.
    """
    rows, unreadable = scan(config)
    first: dict[tuple[str, str], dict[str, Any]] = {}
    messages, shown = [], []
    for row in rows:
        row["follow_ups"] = []
        name = (row["provider"], row["session_id"])
        if row["kind"] == "follow_up":
            messages.append((name, row))
            continue
        shown.append(row)
        # AgentCTL's own launch knows more than an adoption of its session.
        if row["session_id"] and (name not in first or row["kind"] == "submission"):
            first[name] = row
    for name, row in reversed(messages):
        if name in first:
            first[name]["follow_ups"].append(row)
        else:  # the first receipt cannot be read
            shown.append(row)
    return shown, unreadable


def belongs(row: dict[str, Any], project: str) -> bool:
    """Whether a session is about this project ID or OWNER/NAME.

    A receipt can lack the ID, for example after a launch from a plain checkout.
    The repository's own name then stands for it.
    """
    repository = row["repository"].lower()
    names = (row.get("project"), repository, repository.rpartition("/")[2])
    return project.lower() in names


def find(config: Config, selector: str) -> dict[str, Any]:
    """One session by a receipt ID, session ID, session URL or AgentCTL job ID."""
    if match := CLAUDE_URL.fullmatch(selector):
        selector = match[1]
    if ID.fullmatch(selector):
        # An unreadable receipt must not pass for a missing one.
        load(config, selector)
    rows, unreadable = sessions(config)
    names = {selector, canonical("claude", selector)}
    found = [
        row
        for row in rows
        if row["session_id"] in names
        or any(
            selector in (one["id"], one["job_id"]) for one in (row, *row["follow_ups"])
        )
    ]
    if len(found) == 1:
        return found[0]
    if found:
        named = ", ".join(row["id"] for row in found)
        raise AgentError(f"{selector} has {len(found)} cloud receipts: {named}")
    detail = f" ({len(unreadable)} unreadable)" if unreadable else ""
    raise AgentError(f"no cloud receipt for {selector}{detail}")


def update(
    config: Config, receipt: str, change: Callable[[dict[str, Any]], None]
) -> dict[str, Any] | None:
    """Change a stored receipt, unless a launcher is still writing it."""
    try:
        with exclusive(config, receipt):
            record = load(config, receipt)
            if record is None:
                return None
            record.update(lost(record))
            change(record)
            save(config, record)
            return view(record, live=False)
    except LockBusy:
        return None


def deliver(record: dict[str, Any], delivery: dict[str, Any]) -> None:
    record["delivery"] = delivery
    if delivery["changed"]:
        # A merged branch is often deleted. Its last changed tip stays known.
        record["delivered"] = delivery
