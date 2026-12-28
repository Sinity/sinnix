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
its own launch, an ``adopted`` record names a session that already existed.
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
from typing import Any, Iterator

from sinnix_lib.atomic import atomic_publish
from sinnix_lib.lock import LockBusy, flock

from .agents import AgentError
from .config import Config

SCHEMA_VERSION = 1
ID = re.compile(r"cloud-[0-9a-f]{32}")
CLAUDE_SESSION = re.compile(r"(?:session|cse)_[A-Za-z0-9_-]+")
CODEX_SESSION = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
CLAUDE_URL = re.compile(r"https://claude\.ai/code/([A-Za-z0-9_-]+)/?(?:\?\S*)?")
# Readers and `cloud check` hold the lock for one file operation at most. Only
# `cloud track` keeps it longer, for one bounded look at the remote branch.
LOCK_SECONDS = 2.0


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def new_id(key: str | None) -> str:
    """The same key always names the same receipt."""
    return "cloud-" + (digest("cloud-key", key)[:32] if key else uuid.uuid4().hex)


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
    return text


def _path(config: Config, name: str) -> Path:
    return config.state_dir / "cloud" / name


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
    return record


def save(config: Config, record: dict[str, Any]) -> None:
    """Replace the record on disk, surviving a crash. The caller has the lock."""
    record["updated_at"] = now()
    atomic_publish(
        _path(config, f"{record['id']}.json"),
        json.dumps(record, sort_keys=True).encode() + b"\n",
        fsync=True,
    )


@contextmanager
def exclusive(config: Config, receipt: str) -> Iterator[None]:
    """Own the receipt; `LockBusy` when a live launcher already does."""
    path = _path(config, f"{receipt}.lock")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    with flock(path, timeout=LOCK_SECONDS):
        yield


def observe(config: Config, receipt: str) -> dict[str, Any] | None:
    """The record as a reader sees it, with the state of its launcher."""
    try:
        lock = _path(config, f"{receipt}.lock").open("rb")
    except FileNotFoundError:
        return None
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


def view(record: dict[str, Any], *, live: bool) -> dict[str, Any]:
    live = live and record["client"]["outcome"] is None
    shown = {
        **record,
        "client": dict(record["client"]),
        "turn": dict(record["turn"]),
        "launcher": None
        if record["kind"] == "adopted"
        else "running"
        if live
        else "ended",
        "native": native(record["provider"], record["session_id"]),
    }
    if not live and record["kind"] == "submission":
        if shown["submission"] == "submitting":
            shown["submission"] = "uncertain"
        if shown["turn"]["state"] == "running":
            shown["turn"]["state"] = "disconnected"
        shown["client"]["outcome"] = shown["client"]["outcome"] or "lost"
    return shown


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


def find(config: Config, selector: str) -> dict[str, Any]:
    """One receipt by its ID, session ID, session URL or AgentCTL job ID."""
    if ID.fullmatch(selector):
        if row := observe(config, selector):
            return row
        raise AgentError(f"no cloud receipt {selector}")
    if match := CLAUDE_URL.fullmatch(selector):
        selector = match[1]
    rows, unreadable = scan(config)
    found = [row for row in rows if selector in (row["session_id"], row["job_id"])]
    if len(found) == 1:
        return found[0]
    if found:
        names = ", ".join(row["id"] for row in found)
        raise AgentError(f"{selector} has {len(found)} cloud receipts: {names}")
    detail = f" ({len(unreadable)} unreadable)" if unreadable else ""
    raise AgentError(f"no cloud receipt for {selector}{detail}")


def record_delivery(
    config: Config, receipt: str, delivery: dict[str, Any]
) -> dict[str, Any] | None:
    """Keep a later look at the result branch, unless a launcher is still writing."""
    try:
        with exclusive(config, receipt):
            record = load(config, receipt)
            if record is None:
                return None
            deliver(record, delivery)
            save(config, record)
            return view(record, live=False)
    except LockBusy:
        return None


def deliver(record: dict[str, Any], delivery: dict[str, Any]) -> None:
    record["delivery"] = delivery
    if delivery["changed"]:
        # A merged branch is often deleted. Its last changed tip stays known.
        record["delivered"] = delivery
