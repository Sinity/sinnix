from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping

from .config import GatewayConfig
from .contracts import PRINCIPAL
from .redaction import redact_structure

GENESIS_HASH = "0" * 64

# One writer per process: threads in this process take this lock before
# SQLite's write lock, so they queue here instead of timing out on
# "database is locked" when the disk is slow. busy_timeout still covers
# other processes.
_PROCESS_LOCKS: dict[Path, threading.RLock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _process_lock(path: Path) -> threading.RLock:
    key = path.resolve()
    with _PROCESS_LOCKS_GUARD:
        return _PROCESS_LOCKS.setdefault(key, threading.RLock())


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


class AuditService:
    def __init__(self, config: GatewayConfig):
        self.config = config
        config.initialize_state()
        self.path = config.state_dir / "audit" / "events.sqlite3"
        self._claims: dict[tuple[str, str], int] = {}
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with _process_lock(self.path):
            with self._open() as connection:
                yield connection

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            connection.execute("pragma busy_timeout=30000")
            connection.execute("pragma journal_mode=wal")
            connection.execute("pragma synchronous=full")
            # sqlite3's context manager commits/rolls back; it does not close.
            with connection:
                yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                create table if not exists events (
                  sequence integer primary key autoincrement,
                  event_id text not null unique,
                  occurred_at real not null,
                  profile text not null,
                  operation text not null,
                  outcome text not null,
                  payload_json text not null,
                  previous_hash text not null,
                  entry_hash text not null unique
                )
                """
            )
            connection.execute(
                """
                create table if not exists idempotency (
                  principal text not null,
                  action text not null,
                  idempotency_key text not null,
                  request_sha256 text not null,
                  state text not null,
                  response_json text,
                  receipt_id text,
                  created_at real not null,
                  updated_at real not null,
                  primary key(principal, action, idempotency_key)
                )
                """
            )
        self.path.chmod(0o600)

    def append(
        self, operation: str, outcome: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        event_id = str(uuid.uuid4())
        occurred_at = time.time()
        # Round-trip through JSON first so the stored row is exactly what the
        # hash covers, then redact values, never serialized delimiters.
        clean_payload = redact_structure(
            json.loads(json.dumps(payload or {}, sort_keys=True))
        )
        correlation_id = clean_payload.get("correlation_id") or clean_payload.get(
            "job_id"
        )
        if correlation_id:
            clean_payload["correlation_id"] = str(correlation_id)
        with self._connect() as connection:
            connection.execute("begin immediate")
            previous = connection.execute(
                "select entry_hash from events order by sequence desc limit 1"
            ).fetchone()
            previous_hash = previous[0] if previous else GENESIS_HASH
            body = {
                "event_id": event_id,
                "occurred_at": occurred_at,
                # The hash-chain field name remains stable so existing audit
                # entries verify. Its values are principal names.
                "profile": PRINCIPAL,
                "operation": operation,
                "outcome": outcome,
                "payload": clean_payload,
                "previous_hash": previous_hash,
            }
            entry_hash = hashlib.sha256(
                previous_hash.encode() + _canonical(body)
            ).hexdigest()
            connection.execute(
                "insert into events(event_id, occurred_at, profile, operation, outcome, payload_json, previous_hash, entry_hash) values (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event_id,
                    occurred_at,
                    PRINCIPAL,
                    operation,
                    outcome,
                    json.dumps(clean_payload, sort_keys=True),
                    previous_hash,
                    entry_hash,
                ),
            )
            sequence = connection.execute("select last_insert_rowid()").fetchone()[0]
            connection.execute("commit")
        return {"sequence": sequence, "event_id": event_id, "entry_hash": entry_hash}

    def claim_idempotency(
        self, action: str, idempotency_key: str, request_sha256: str
    ) -> tuple[str, dict[str, Any] | None]:
        """Reserve one response identity; interrupted effects remain uncertain."""
        if not action or not idempotency_key:
            raise ValueError("action and idempotency key are required")
        now = time.time()
        identity = (action, idempotency_key)
        lock_path = self._lock_path(action, idempotency_key)
        descriptor = self._acquire_lock(lock_path)
        try:
            with self._connect() as connection:
                connection.execute("begin immediate")
                row = connection.execute(
                    "select request_sha256,state,response_json from idempotency where principal = ? and action = ? and idempotency_key = ?",
                    (PRINCIPAL, action, idempotency_key),
                ).fetchone()
                if row is None:
                    if descriptor is None:
                        connection.execute("commit")
                        return "pending", None
                    connection.execute(
                        "insert into idempotency(principal,action,idempotency_key,request_sha256,state,response_json,receipt_id,created_at,updated_at) values (?, ?, ?, ?, 'pending', null, null, ?, ?)",
                        (
                            PRINCIPAL,
                            action,
                            idempotency_key,
                            request_sha256,
                            now,
                            now,
                        ),
                    )
                    connection.execute("commit")
                    self._claims[identity] = descriptor
                    descriptor = None
                    return "new", None
                if row[0] != request_sha256:
                    connection.execute("commit")
                    return "conflict", None
                if row[1] != "confirmed" or row[2] is None:
                    # The released process lock proves the caller ended, not
                    # whether its owner accepted the effect. Never rerun here.
                    state = "indeterminate" if descriptor is not None else "pending"
                    if state == "indeterminate":
                        connection.execute(
                            "update idempotency set state = 'indeterminate', updated_at = ? where principal = ? and action = ? and idempotency_key = ?",
                            (now, PRINCIPAL, action, idempotency_key),
                        )
                    connection.execute("commit")
                    return state, None
                try:
                    response = json.loads(row[2])
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        "stored idempotency response is malformed"
                    ) from exc
                connection.execute("commit")
                return "replay", response
        finally:
            if descriptor is not None:
                self._release_lock(lock_path, descriptor)

    def complete_idempotency(
        self,
        action: str,
        idempotency_key: str,
        request_sha256: str,
        response: Mapping[str, Any],
    ) -> dict[str, Any]:
        receipt = response.get("receipt")
        receipt_id = receipt.get("receipt_id") if isinstance(receipt, Mapping) else None
        if not isinstance(receipt_id, str):
            raise ValueError("idempotency response requires a receipt")
        with self._connect() as connection:
            connection.execute("begin immediate")
            updated = connection.execute(
                "update idempotency set state = 'confirmed', response_json = ?, receipt_id = ?, updated_at = ? where principal = ? and action = ? and idempotency_key = ? and request_sha256 = ? and state in ('pending', 'indeterminate')",
                (
                    json.dumps(response, sort_keys=True, separators=(",", ":")),
                    receipt_id,
                    time.time(),
                    PRINCIPAL,
                    action,
                    idempotency_key,
                    request_sha256,
                ),
            ).rowcount
            if updated != 1:
                row = connection.execute(
                    "select response_json from idempotency where principal = ? and action = ? and idempotency_key = ? and request_sha256 = ? and state = 'confirmed'",
                    (PRINCIPAL, action, idempotency_key, request_sha256),
                ).fetchone()
                if row is None or row[0] is None:
                    connection.execute("rollback")
                    raise ValueError("idempotency reservation is unavailable")
                response = json.loads(row[0])
            connection.execute("commit")
        self.release_idempotency(action, idempotency_key)
        return dict(response)

    def abandon_idempotency(self, action: str, idempotency_key: str) -> None:
        """Persist uncertainty after interruption; no lease expiry permits retry."""
        with self._connect() as connection:
            connection.execute(
                "update idempotency set state = 'indeterminate', updated_at = ? where principal = ? and action = ? and idempotency_key = ? and state = 'pending'",
                (time.time(), PRINCIPAL, action, idempotency_key),
            )
        self.release_idempotency(action, idempotency_key)

    def release_idempotency(self, action: str, idempotency_key: str) -> None:
        descriptor = self._claims.pop((action, idempotency_key), None)
        if descriptor is not None:
            self._release_lock(self._lock_path(action, idempotency_key), descriptor)

    @staticmethod
    def _path_names(path: Path, descriptor: int) -> bool:
        try:
            named = os.stat(path)
        except FileNotFoundError:
            return False
        held = os.fstat(descriptor)
        return (named.st_dev, named.st_ino) == (held.st_dev, held.st_ino)

    def _acquire_lock(self, path: Path) -> int | None:
        """Lock the key's lock file; None while another call holds it.

        A release removes the file, so a descriptor opened just before one
        can lock a file the path no longer names. Such a lock proves nothing
        to a reader of the path and is taken again on the current file.
        """
        while True:
            descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(descriptor)
                return None
            except BaseException:
                os.close(descriptor)
                raise
            if self._path_names(path, descriptor):
                return descriptor
            os.close(descriptor)

    def _release_lock(self, path: Path, descriptor: int) -> None:
        """Remove the lock file, then drop its lock.

        Only the holder of the lock on the file the path names removes it, so
        the removal cannot take a file another call has locked. A claimant
        that ended without releasing leaves its file, unlocked.
        """
        try:
            if self._path_names(path, descriptor):
                os.unlink(path)
        finally:
            os.close(descriptor)

    def _lock_path(self, action: str, idempotency_key: str) -> Path:
        lock_name = hashlib.sha256(
            _canonical([PRINCIPAL, action, idempotency_key])
        ).hexdigest()
        return self.path.parent / f"{lock_name}.lock"

    def _claim_is_live(self, action: str, idempotency_key: str) -> bool:
        """Whether the call holding this key's claim is still running."""
        try:
            descriptor = os.open(self._lock_path(action, idempotency_key), os.O_RDWR)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(descriptor)
        return False

    def operation(self, action: str, idempotency_key: str) -> dict[str, Any]:
        """The durable outcome of one mutation, addressed by its own key.

        The caller chose the key before it sent the call, so a response lost
        in transit (a tunnel 502) is still addressable: ``confirmed`` returns
        the complete success or failure response, created ids on success, without
        the request body and without running anything. ``pending`` is still running,
        ``indeterminate`` ended without a confirmed outcome, and ``unknown``
        has no recorded mutation claim for this principal/action/key. A call
        rejected before admission can also be unknown. Reading never changes
        the row.
        """
        with self._connect() as connection:
            row = connection.execute(
                "select request_sha256,state,response_json,receipt_id,created_at,updated_at from idempotency where principal = ? and action = ? and idempotency_key = ?",
                (PRINCIPAL, action, idempotency_key),
            ).fetchone()
        if row is None:
            return {"state": "unknown"}
        state = row[1]
        if state == "confirmed" and row[2] is not None:
            state, response = "confirmed", json.loads(row[2])
        else:
            response = None
            if state == "pending" and not self._claim_is_live(action, idempotency_key):
                # The claimant ended (a restart, a kill) without recording an
                # outcome; the owner may or may not have applied the effect.
                state = "indeterminate"
        return {
            "state": state,
            "request_sha256": row[0],
            "receipt_id": row[3],
            "created_at": row[4],
            "updated_at": row[5],
            "response": response,
        }

    def receipt(self, receipt_id: str) -> dict[str, Any]:
        """Return one principal-scoped audit event as a canonical receipt."""
        try:
            receipt_id = str(uuid.UUID(receipt_id))
        except ValueError as exc:
            raise ValueError("invalid receipt ID") from exc
        with self._connect() as connection:
            row = connection.execute(
                "select sequence,event_id,occurred_at,profile,operation,outcome,payload_json,previous_hash,entry_hash from events where event_id = ?",
                (receipt_id,),
            ).fetchone()
        if row is None:
            raise ValueError("unknown receipt")
        if row[3] != PRINCIPAL:
            raise ValueError("receipt is unavailable to this principal")
        return {
            "schema": "sinnix.gateway-audit-receipt.v1",
            "receipt_id": row[1],
            "sequence": row[0],
            "occurred_at": row[2],
            "principal": row[3],
            "operation": row[4],
            "outcome": row[5],
            "payload": json.loads(row[6]),
            "previous_hash": row[7],
            "entry_hash": row[8],
        }

    def tail(self, limit: int = 100) -> dict[str, Any]:
        limit = max(1, min(limit, 1000))
        with self._connect() as connection:
            rows = connection.execute(
                "select sequence,event_id,occurred_at,profile,operation,outcome,payload_json,previous_hash,entry_hash from events where profile = ? order by sequence desc limit ?",
                (PRINCIPAL, limit),
            ).fetchall()
        events = [
            {
                "sequence": row[0],
                "event_id": row[1],
                "occurred_at": row[2],
                "principal": row[3],
                "operation": row[4],
                "outcome": row[5],
                "payload": json.loads(row[6]),
                "previous_hash": row[7],
                "entry_hash": row[8],
            }
            for row in reversed(rows)
        ]
        return {"events": events}

    def events_since(self, sequence: int, limit: int = 100) -> list[dict[str, Any]]:
        """Read existing audit rows after an opaque sequence position."""
        if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 0:
            raise ValueError("audit sequence must be non-negative")
        limit = max(1, min(limit, 1_000))
        with self._connect() as connection:
            rows = connection.execute(
                "select sequence,event_id,occurred_at,profile,operation,outcome,payload_json,previous_hash,entry_hash from events where profile = ? and sequence > ? order by sequence asc limit ?",
                (PRINCIPAL, sequence, limit),
            ).fetchall()
        return [
            {
                "sequence": row[0],
                "event_id": row[1],
                "occurred_at": row[2],
                "principal": row[3],
                "operation": row[4],
                "outcome": row[5],
                "payload": json.loads(row[6]),
                "previous_hash": row[7],
                "entry_hash": row[8],
            }
            for row in rows
        ]

    def verify(self) -> dict[str, Any]:
        previous_hash = GENESIS_HASH
        checked = 0
        with self._connect() as connection:
            cursor = connection.execute(
                "select sequence,event_id,occurred_at,profile,operation,outcome,payload_json,previous_hash,entry_hash from events order by sequence"
            )
            for row in cursor:
                body = {
                    "event_id": row[1],
                    "occurred_at": row[2],
                    "profile": row[3],
                    "operation": row[4],
                    "outcome": row[5],
                    "payload": json.loads(row[6]),
                    "previous_hash": row[7],
                }
                expected = hashlib.sha256(
                    row[7].encode() + _canonical(body)
                ).hexdigest()
                if row[7] != previous_hash or row[8] != expected:
                    return {"valid": False, "checked": checked, "broken_at": row[0]}
                previous_hash = row[8]
                checked += 1
        return {"valid": True, "checked": checked, "head_hash": previous_hash}
