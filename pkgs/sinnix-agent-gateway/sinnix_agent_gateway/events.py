from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Generator, Iterable, Mapping

from .audit import AuditService
from .beads import BeadsService
from .contracts import PRINCIPAL
from .projects import ProjectService
from .results import derive_cursor_key

MAX_CURSOR_BYTES = 4_096
MAX_RESPONSE_BYTES = 262_144
# A cursor carries two independent owner revisions per selected project. The
# authenticated token is deliberately capped at 4 KiB, so the event scope is
# tighter than the registry-wide project bound.
MAX_EVENT_PROJECTS = 16
MAX_OWNER_REVISIONS = MAX_EVENT_PROJECTS * 2
MAX_RUNTIME_ROW_BYTES = 1_048_576
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
# Job observation uses a fixed owner page so changing the event `limit`
# cannot fabricate a domain transition, and incompleteness lives on the
# jobs source rather than the event cursor.
JOB_OBSERVATION_LIMIT = 100


class EventCursorError(ValueError):
    pass


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), default=str
    ).encode()


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


class OpaqueEventCursor:
    """A scope-bound cursor. It carries positions, never normalized event rows."""

    def __init__(self, *, cursor_key: bytes) -> None:
        self._key = derive_cursor_key(cursor_key, "events", PRINCIPAL)

    def _scope(self, projects: list[str]) -> str:
        return _digest({"principal": PRINCIPAL, "projects": sorted(projects)})

    @staticmethod
    def _initial_state() -> dict[str, Any]:
        return {
            "audit_sequence": 0,
            "runtime_offset": 0,
            "runtime_generation": None,
            "owner_revisions": {},
            "job_revision": None,
            "source_turn": 0,
            "project_offset": 0,
        }

    def encode(self, state: Mapping[str, Any], projects: list[str]) -> str:
        body = {
            "v": 3,
            "scope": self._scope(projects),
            "state": {**self._initial_state(), **state},
        }
        payload = base64.urlsafe_b64encode(_canonical(body)).decode().rstrip("=")
        mac = hmac.new(self._key, payload.encode(), hashlib.sha256).hexdigest()
        value = f"{payload}.{mac}"
        if len(value.encode()) > MAX_CURSOR_BYTES:
            raise EventCursorError("event cursor exceeds its size bound")
        return value

    def decode(self, value: str | None, projects: list[str]) -> dict[str, Any]:
        if value is None:
            return self._initial_state()
        if (
            not isinstance(value, str)
            or len(value.encode()) > MAX_CURSOR_BYTES
            or "." not in value
        ):
            raise EventCursorError("event cursor is malformed or too large")
        payload, mac = value.rsplit(".", 1)
        expected = hmac.new(self._key, payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(mac, expected):
            raise EventCursorError("event cursor authentication failed")
        try:
            padded = payload + "=" * (-len(payload) % 4)
            body = json.loads(base64.urlsafe_b64decode(padded).decode())
        except (
            ValueError,
            json.JSONDecodeError,
            binascii.Error,
            UnicodeDecodeError,
        ) as exc:
            raise EventCursorError("event cursor is not valid JSON") from exc
        if (
            not isinstance(body, Mapping)
            or body.get("v") not in {1, 2, 3}
            or body.get("scope") != self._scope(projects)
        ):
            raise EventCursorError(
                "event cursor scope is stale or belongs to another principal"
            )
        state = body.get("state")
        if not isinstance(state, Mapping):
            raise EventCursorError("event cursor state is malformed")
        if body.get("v") == 1:
            raise EventCursorError("legacy event cursor is stale; restart continuation")
        expected_fields = {
            "audit_sequence",
            "runtime_offset",
            "runtime_generation",
            "owner_revisions",
            "job_revision",
        }
        if body["v"] == 3:
            expected_fields |= {"source_turn", "project_offset"}
        if set(state) != expected_fields:
            raise EventCursorError("event cursor state is malformed")
        if body["v"] == 2:
            state = {**state, "source_turn": 0, "project_offset": 0}
        if any(
            not isinstance(state[key], int)
            or isinstance(state[key], bool)
            or state[key] < 0
            for key in ("audit_sequence", "runtime_offset")
        ):
            raise EventCursorError("event cursor position is malformed")
        runtime_generation = state["runtime_generation"]
        if runtime_generation is not None and (
            not isinstance(runtime_generation, str) or len(runtime_generation) > 256
        ):
            raise EventCursorError("event cursor runtime generation is malformed")
        owner_revisions = state["owner_revisions"]
        if (
            not isinstance(owner_revisions, Mapping)
            or len(owner_revisions) > MAX_OWNER_REVISIONS
        ):
            raise EventCursorError("event cursor owner state is too large")
        if any(
            not isinstance(key, str)
            or not isinstance(revision, str)
            or len(revision) > 256
            for key, revision in owner_revisions.items()
        ):
            raise EventCursorError("event cursor owner state is malformed")
        job_revision = state["job_revision"]
        if job_revision is not None and (
            not isinstance(job_revision, str) or len(job_revision) > 256
        ):
            raise EventCursorError("event cursor job state is malformed")
        if (
            not isinstance(state["source_turn"], int)
            or isinstance(state["source_turn"], bool)
            or not 0 <= state["source_turn"] < 5
            or not isinstance(state["project_offset"], int)
            or isinstance(state["project_offset"], bool)
            or not 0 <= state["project_offset"] < len(projects)
        ):
            raise EventCursorError("event cursor source position is malformed")
        return dict(state)


@dataclass(frozen=True, slots=True)
class Step:
    """One event of a source, and the cursor position once it is emitted.

    A step without an event only moves the position, past a row that cannot
    be reported. An ordered source has one position, so nothing behind an
    event that did not fit may be emitted before it.
    """

    event: dict[str, Any] | None
    position: Mapping[str, Any] = field(default_factory=dict)
    owner_revisions: Mapping[str, str] = field(default_factory=dict)
    ordered: bool = True


Source = Generator[Step, None, None]


def merge_events(
    streams: Iterable[Source],
    state: Mapping[str, Any],
    accept: Callable[[dict[str, Any]], bool],
) -> tuple[dict[str, Any], bool]:
    """Take events source by source; return the next state and if any remain.

    The state moves past an event only when `accept` took it, so a later page
    neither loses a refused event nor repeats an emitted one.
    """
    reached = {**state, "owner_revisions": dict(state["owner_revisions"])}
    pending = False
    for stream in streams:
        with closing(stream):
            for step in stream:
                if step.event is not None and not accept(step.event):
                    pending = True
                    if step.ordered:
                        break
                    continue
                reached.update(step.position)
                reached["owner_revisions"].update(step.owner_revisions)
    return reached, pending


class NormalizedEventService:
    """Normalize owner evidence without creating a second event database."""

    def __init__(
        self,
        *,
        cursor_key: bytes,
        projects: ProjectService,
        beads: BeadsService,
        audit: AuditService,
        transitions_path: Path,
        jobs: Callable[[int, str | None], Mapping[str, Any]] | None = None,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self.projects = projects
        self.beads = beads
        self.audit = audit
        self.transitions_path = transitions_path
        self.jobs = jobs
        if not 16_384 <= max_response_bytes <= MAX_RESPONSE_BYTES:
            raise ValueError("event response bound is outside the supported range")
        self.max_response_bytes = max_response_bytes
        self.cursor = OpaqueEventCursor(cursor_key=cursor_key)

    def _event(
        self,
        *,
        event_id: str,
        kind: str,
        source: str,
        source_revision: str,
        data: Mapping[str, Any],
        exact: bool,
        subject_ref: str | None = None,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "schema": "sinnix.gateway-event.v1",
            "principal": PRINCIPAL,
            "event_id": event_id,
            "kind": kind,
            "source": source,
            "source_revision": source_revision,
            "exact": exact,
            "observed_at": time.time(),
            "data": dict(data),
        }
        if subject_ref is not None:
            row["subject_ref"] = subject_ref
        return row

    def _bounded_event(self, event: dict[str, Any]) -> dict[str, Any]:
        if len(_canonical(event)) <= min(self.max_response_bytes // 2, 65_536):
            return event
        compact = dict(event)
        compact["data"] = {
            "truncated": True,
            "original_bytes": len(_canonical(event.get("data", {}))),
            "original_digest": _digest(event.get("data", {})),
        }
        return compact

    def _fits(
        self, events: list[dict[str, Any]], sources: Mapping[str, Any], limit: int
    ) -> bool:
        payload = {
            "schema": "sinnix.gateway-events.v1",
            "principal": PRINCIPAL,
            "events": events,
            "sources": sources,
            "limit": limit,
            "truncated": True,
            "next_cursor": "x" * MAX_CURSOR_BYTES,
        }
        return len(_canonical(payload)) <= self.max_response_bytes

    def _accept(
        self,
        events: list[dict[str, Any]],
        sources: Mapping[str, Any],
        event: dict[str, Any],
        limit: int,
    ) -> bool:
        if len(events) >= limit:
            return False
        candidate = self._bounded_event(event)
        if not self._fits([*events, candidate], sources, limit):
            return False
        events.append(candidate)
        return True

    @staticmethod
    def _read_runtime_row(handle: Any) -> tuple[bytes | None, int, bool]:
        chunks: list[bytes] = []
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = handle.readline(65_536)
            if not chunk:
                return None, total, False
            total += len(chunk)
            digest.update(chunk)
            if total <= MAX_RUNTIME_ROW_BYTES:
                chunks.append(chunk)
            if chunk.endswith(b"\n"):
                if total > MAX_RUNTIME_ROW_BYTES:
                    marker = json.dumps(
                        {
                            "truncated": True,
                            "bytes": total,
                            "sha256": digest.hexdigest(),
                        }
                    ).encode()
                    return marker, total, True
                return b"".join(chunks), total, True

    # ---------------------------------------------------------------- sources
    # Each reads one owner from the cursor's position and reports how that went
    # in `sources`. None of them knows about pages or the other sources.

    def _audit_events(
        self, state: Mapping[str, Any], sources: dict[str, Any], limit: int
    ) -> Source:
        sources["gateway.audit"] = {"availability": "available"}
        for row in self.audit.events_since(state["audit_sequence"], limit):
            payload = row.get("payload", {})
            event = self._event(
                event_id=str(row["event_id"]),
                kind="gateway_receipt",
                source="gateway.audit",
                source_revision=str(row["entry_hash"]),
                data=row,
                exact=True,
                subject_ref=(
                    payload.get("target_refs", [None])[0]
                    if isinstance(payload, Mapping) and payload.get("target_refs")
                    else None
                ),
            )
            event.update(
                {key: row[key] for key in ("operation", "outcome", "sequence")}
            )
            yield Step(event, {"audit_sequence": int(row["sequence"])})

    def _git_events(
        self, state: Mapping[str, Any], sources: dict[str, Any], projects: list[str]
    ) -> Source:
        for project_id in projects:
            key = f"git:{project_id}"
            try:
                summary = self.projects.summary(project_id)
                revision = _digest(summary)
            except Exception as exc:
                sources[key] = {"availability": "unavailable", "reason": str(exc)}
                continue
            sources[key] = {"availability": "available", "revision": revision}
            if state["owner_revisions"].get(key) == revision:
                continue
            event = self._event(
                event_id=f"git:{project_id}:{revision}",
                kind="git_revision",
                source="git.project",
                source_revision=revision,
                data={
                    "project_id": project_id,
                    "latest_commit": summary.get("latest_commit"),
                    "changes": summary.get("changes"),
                },
                exact=False,
                subject_ref=f"sinnix://projects/{project_id}",
            )
            yield Step(event, owner_revisions={key: revision}, ordered=False)

    def _beads_events(
        self, state: Mapping[str, Any], sources: dict[str, Any], projects: list[str]
    ) -> Source:
        for project_id in projects:
            key = f"beads:{project_id}"
            try:
                authority = self.beads.task_authority_status(project_id)
                revision = str(authority["revision"])
            except Exception as exc:
                sources[key] = {"availability": "unavailable", "reason": str(exc)}
                continue
            sources[key] = {"availability": "available", "revision": revision}
            if state["owner_revisions"].get(key) == revision:
                continue
            event = self._event(
                event_id=f"beads:{project_id}:{revision}",
                kind="owner_revision",
                source="beads.owner",
                source_revision=revision,
                data={
                    "project_id": project_id,
                    "revision": revision,
                    "diff": authority.get("diff"),
                    "change": "owner revision changed",
                },
                exact=False,
                subject_ref=f"sinnix://projects/{project_id}/task-authority",
            )
            yield Step(event, owner_revisions={key: revision}, ordered=False)

    def _job_events(self, state: Mapping[str, Any], sources: dict[str, Any]) -> Source:
        if self.jobs is None:
            return
        try:
            page = self.jobs(JOB_OBSERVATION_LIMIT, None)
            observed, source = self._job_observation(page)
        except Exception as exc:
            sources["jobs"] = {"availability": "unavailable", "reason": str(exc)}
            return
        sources["jobs"] = source
        revision = source["revision"]
        if state["job_revision"] == revision:
            return
        event = self._event(
            event_id=f"jobs:{revision}",
            kind="job_state",
            source="jobs",
            source_revision=revision,
            data={
                "snapshot": page.get("snapshot"),
                "jobs": observed,
                "identity_incomplete": source["identity_incomplete"],
            },
            exact=False,
            subject_ref="sinnix://jobs",
        )
        yield Step(event, {"job_revision": revision})

    @staticmethod
    def _job_observation(
        page: Mapping[str, Any],
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        jobs = [
            {key: job.get(key) for key in ("task_id", "job_id", "attempt", "state")}
            for job in page.get("jobs", [])
            if isinstance(job, Mapping) and isinstance(job.get("task_id"), str)
        ]
        # Owner page order is incidental; queue position remains an
        # observation, while launch and attempt identify the work.
        jobs.sort(key=lambda job: (job["task_id"], _digest(job)))
        omitted = page.get("omitted")
        source: dict[str, Any] = {
            "availability": "available",
            "count": len(jobs),
            "identity_incomplete": any(
                not isinstance(job["job_id"], str)
                or not job["job_id"]
                or type(job["attempt"]) is not int
                or job["attempt"] < 1
                for job in jobs
            ),
            "revision": _digest({"jobs": jobs}),
            "incomplete": bool(
                page.get("next_cursor")
                or (
                    isinstance(omitted, Mapping) and int(omitted.get("active") or 0) > 0
                )
            ),
        }
        for key in ("coverage", "omitted"):
            if isinstance(page.get(key), Mapping):
                source[key] = dict(page[key])
        if page.get("next_cursor"):
            source["next_cursor"] = page["next_cursor"]
        return jobs, source

    def _runtime_events(
        self, state: Mapping[str, Any], sources: dict[str, Any]
    ) -> Source:
        offset, generation = state["runtime_offset"], state["runtime_generation"]
        try:
            with self.transitions_path.open("rb") as handle:
                stat = os.fstat(handle.fileno())
                try:
                    boot_id = BOOT_ID_PATH.read_text().strip()
                except OSError as exc:
                    raise EventCursorError(
                        "runtime ledger boot identity is unavailable"
                    ) from exc
                opened_generation = f"{boot_id}:{stat.st_dev}:{stat.st_ino}"
                if generation is not None and generation != opened_generation:
                    raise EventCursorError(
                        "runtime event cursor is stale; restart continuation"
                    )
                if offset > stat.st_size:
                    raise EventCursorError(
                        "runtime event cursor is stale; offset is beyond the ledger"
                    )
                if offset:
                    handle.seek(offset - 1)
                    if handle.read(1) != b"\n":
                        raise EventCursorError(
                            "runtime event cursor is stale; offset is not at a row boundary"
                        )
                sources["health.transitions"] = {"availability": "available"}
                yield Step(None, {"runtime_generation": opened_generation})
                while True:
                    start = handle.tell()
                    raw, _, complete = self._read_runtime_row(handle)
                    if not complete or raw is None:
                        return
                    position = {"runtime_offset": handle.tell()}
                    try:
                        row = json.loads(raw)
                    except json.JSONDecodeError:
                        row = None
                    if not isinstance(row, Mapping):
                        yield Step(None, position)
                        continue
                    event = self._event(
                        event_id=str(row.get("event_id") or f"offset:{start}"),
                        kind="runtime_transition",
                        source="health.transitions",
                        source_revision=_digest(row),
                        data=row,
                        exact=row.get("schema") == "sinnix-health-transition-v1",
                    )
                    yield Step(event, position)
        except EventCursorError:
            raise
        except OSError as exc:
            sources["health.transitions"] = {
                "availability": "unavailable",
                "reason": str(exc),
            }

    def read(
        self,
        *,
        limit: int = 100,
        cursor: str | None = None,
        project_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= 1_000
        ):
            raise ValueError("event limit must be 1-1000")
        selected = sorted(project_ids or self.projects.config.projects)
        if not selected or len(selected) > MAX_EVENT_PROJECTS:
            raise ValueError(
                f"event project scope must contain 1-{MAX_EVENT_PROJECTS} projects"
            )
        if any(
            project_id not in self.projects.config.projects for project_id in selected
        ):
            raise ValueError("event project scope contains an unknown project")
        state = self.cursor.decode(cursor, selected)
        events: list[dict[str, Any]] = []
        sources: dict[str, dict[str, Any]] = {}
        turn, offset = state["source_turn"], state["project_offset"]
        projects = selected[offset:] + selected[:offset]
        streams = (
            self._audit_events(state, sources, limit),
            self._git_events(state, sources, projects),
            self._beads_events(state, sources, projects),
            self._job_events(state, sources),
            self._runtime_events(state, sources),
        )
        # A busy source can fill any page. Start the next page at the next
        # source, while keeping each owner's position until its event emits.
        next_state, pending = merge_events(
            streams[turn:] + streams[:turn],
            state,
            lambda event: self._accept(events, sources, event, limit),
        )
        next_state["source_turn"] = (turn + 1) % len(streams)
        if turn == 1:
            next_state["project_offset"] = (offset + 1) % len(selected)
        sources["gateway.audit"]["last_sequence"] = next_state["audit_sequence"]
        if sources["health.transitions"]["availability"] == "available":
            sources["health.transitions"]["offset"] = next_state["runtime_offset"]

        next_cursor = self.cursor.encode(next_state, selected)
        response = {
            "schema": "sinnix.gateway-events.v1",
            "principal": PRINCIPAL,
            "events": events,
            "sources": sources,
            "next_cursor": next_cursor,
            "truncated": pending or len(events) >= limit,
        }
        if len(_canonical(response)) > self.max_response_bytes:
            raise EventCursorError("event response exceeds its size bound")
        return response
