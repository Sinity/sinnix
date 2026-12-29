"""Bounded waits on owner facts and the normalized event stream.

``wait.for`` polls one owner until a condition holds or the deadline passes;
it never starts work. ``events.tail`` reads the normalized event stream with
an opaque, scope-bound cursor.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import anyio
from pydantic import Field

from ..action import Action, Example, RequestControls
from ..contracts import PRINCIPAL, VerbFamily
from ..locators import (
    BeadLocator,
    FileLocator,
    JobLocator,
    ProjectLocator,
    decode_file_ref,
    project_ref,
    unit_from_segment,
    unit_ref,
)
from ..payloads import source_revision
from ..registry import REGISTRY
from ..results import ProtocolError
from ..schemas import GatewayModel
from .jobs import JobView, _job_view, _wait_job
from .machine import _unit_show

if TYPE_CHECKING:
    from ..runtime import Runtime


# ------------------------------------------------------------ conditions


class JobTerminal(GatewayModel):
    kind: Literal["job_terminal"] = "job_terminal"
    target: JobLocator


class BeadStatus(GatewayModel):
    kind: Literal["bead_status"] = "bead_status"
    bead: BeadLocator
    status: str = Field(
        min_length=1, max_length=64, description="e.g. open, in_progress, closed"
    )


class BeadRevision(GatewayModel):
    kind: Literal["bead_revision"] = "bead_revision"
    bead: BeadLocator
    revision: str = Field(
        min_length=1,
        max_length=256,
        description="The bead's revision token (beads.get `bead.revision`) to wait for.",
    )


class UnitState(GatewayModel):
    kind: Literal["unit_state"] = "unit_state"
    unit: str = Field(
        min_length=1,
        max_length=256,
        description="systemd unit name, e.g. pueued.service",
    )
    manager: Literal["system", "user"] = "system"
    state: str = Field(
        min_length=1,
        max_length=32,
        description="active, inactive, failed, activating, ...",
    )


class FileHash(GatewayModel):
    kind: Literal["file_hash"] = "file_hash"
    target: FileLocator
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


class FileExists(GatewayModel):
    kind: Literal["file_exists"] = "file_exists"
    target: FileLocator
    exists: bool = Field(
        default=True, description="False waits for the path to disappear."
    )


class CaptureFreshness(GatewayModel):
    kind: Literal["capture_freshness"] = "capture_freshness"
    lane: str = Field(min_length=1, max_length=128, description="Capture lane name.")
    max_age_seconds: float = Field(gt=0, le=86_400)


class ReceiptAppearance(GatewayModel):
    kind: Literal["receipt_appearance"] = "receipt_appearance"
    receipt_id: str = Field(min_length=1, max_length=256)


class TerminalOutput(GatewayModel):
    kind: Literal["terminal_output"] = "terminal_output"
    match: str = Field(
        min_length=1,
        max_length=512,
        description="kitty window match, e.g. id:3 or title:build",
    )
    pattern: str = Field(
        min_length=1, max_length=512, description="Regex searched in the captured text."
    )
    extent: Literal["last_cmd_output", "screen", "all"] = "screen"


Condition = (
    JobTerminal
    | BeadStatus
    | BeadRevision
    | UnitState
    | FileHash
    | FileExists
    | CaptureFreshness
    | ReceiptAppearance
    | TerminalOutput
)


class WaitInput(RequestControls):
    condition: Condition = Field(discriminator="kind")
    timeout_seconds: int = Field(default=30, ge=1, le=300)
    poll_seconds: float = Field(default=0.25, ge=0.01, le=5)


class WaitResult(GatewayModel):
    kind: str
    ref: str = Field(description="Canonical ref of the waited resource.")
    outcome: Literal["satisfied", "timeout", "cancelled"]
    timed_out: bool
    polls: int = 0
    evidence: dict[str, Any] = Field(default_factory=dict)
    source_revision: str | None = None
    continuation: str | None = Field(
        default=None,
        description="Stable token for the unsatisfied state; None once satisfied.",
    )
    job: JobView | None = Field(default=None, description="Set for job_terminal.")
    next_actions: list[str] = Field(default_factory=list)


def _target(runtime: Runtime, condition: Condition) -> tuple[str, dict[str, Any]]:
    """Canonical reference and the expected state bound into a continuation."""
    if isinstance(condition, FileExists):
        return condition.target.resolve()[1], {}
    if isinstance(condition, TerminalOutput):
        return f"sinnix://terminals/{condition.match}", {}
    if isinstance(condition, (BeadStatus, BeadRevision)):
        _, _, ref = condition.bead.resolve(runtime)
        if isinstance(condition, BeadStatus):
            return ref, {"status": condition.status}
        return ref, {"revision": condition.revision}
    if isinstance(condition, UnitState):
        return (
            unit_ref(condition.manager, condition.unit),
            {"state": condition.state},
        )
    if isinstance(condition, FileHash):
        return condition.target.resolve()[1], {"sha256": condition.sha256}
    if isinstance(condition, CaptureFreshness):
        return f"sinnix://captures/{condition.lane}", {
            "max_age_seconds": condition.max_age_seconds
        }
    assert isinstance(condition, ReceiptAppearance)
    return f"sinnix://receipts/{condition.receipt_id}", {}


def _capture_text(capture: Any) -> str:
    """The captured terminal text alone, never the wrapper's metadata.

    The owner answers ``{"operation": "capture", "result": <text>}``; matching
    over every string in that object let an empty capture satisfy a pattern
    such as ``capture`` from the operation name.
    """
    text = capture.get("result") if isinstance(capture, dict) else None
    if not isinstance(text, str):
        raise ProtocolError(
            "owner_failed", "terminal capture returned no text", details={}
        )
    return text


def _probe(
    runtime: Runtime,
    condition: Condition,
    ref: str,
    values: dict[str, str],
    scratch: dict[str, Any],
) -> tuple[bool, dict[str, Any], str]:
    if isinstance(condition, FileExists):
        path, _ = condition.target.resolve()
        present = Path(path).exists()
        return (
            present == condition.exists,
            {"path": path, "exists": present},
            source_revision({"path": path, "exists": present}),
        )
    if isinstance(condition, TerminalOutput):
        text = _capture_text(
            runtime.terminals.read(
                "capture", {"match": condition.match, "extent": condition.extent}
            )
        )
        found = re.search(condition.pattern, text)
        evidence = {
            "matched": found is not None,
            "excerpt": text[max(0, found.start() - 200) : found.end() + 200]
            if found
            else text[-800:],
        }
        return found is not None, evidence, source_revision(text)
    if isinstance(condition, (BeadStatus, BeadRevision)):
        bead = runtime.beads.get(values["project_id"], values["bead_id"])
        if isinstance(condition, BeadStatus):
            current, wanted = bead.get("status"), condition.status
        else:
            current, wanted = bead.get("revision"), condition.revision
        return (
            current == wanted,
            {"current": current, "bead": bead},
            str(bead.get("revision") or source_revision(bead)),
        )
    if isinstance(condition, UnitState):
        name = unit_from_segment(values["unit"])
        shown = _unit_show(
            runtime, name, condition.manager, ("LoadState", "ActiveState", "SubState")
        )
        load, state = shown.get("LoadState"), shown.get("ActiveState")
        if not load or not state:
            raise ProtocolError("unavailable", "systemctl show returned no unit state")
        # A missing unit is an observation. A failed read is not.
        unit = {
            "unit": name,
            "manager": condition.manager,
            "load": load,
            "present": load != "not-found",
            "active_state": state,
            "sub": shown.get("SubState"),
        }
        return (
            state == condition.state,
            {"state": state, "unit": unit},
            source_revision(unit),
        )
    if isinstance(condition, FileHash):
        # Only reuse an unchanged file's digest within this wait.
        file, scratch["file"] = runtime.files.digest(
            decode_file_ref(ref), scratch.get("file")
        )
        return file["sha256"] == condition.sha256, file, str(file["sha256"])
    if isinstance(condition, CaptureFreshness):
        lane = runtime.captures.lane(values["lane"])
        progress = runtime.captures.freshness(values["lane"])
        if not progress.get("available"):
            evidence = {"lane": lane, **progress, "age_seconds": None}
            return False, evidence, source_revision(evidence)
        age = max(0.0, time.time() - progress["mtime"])
        return (
            age <= condition.max_age_seconds,
            {"lane": lane, **progress, "age_seconds": age},
            source_revision(
                {
                    "lane": lane.get("name"),
                    "progress_path": progress.get("progress_path"),
                    "mtime_ns": progress.get("mtime_ns"),
                    "size": progress.get("size"),
                }
            ),
        )
    assert isinstance(condition, ReceiptAppearance)
    try:
        receipt = runtime.audit.receipt(values["receipt_id"])
    except ValueError:
        return False, {"available": False, "ref": ref}, "missing"
    return True, {"available": True, "receipt": receipt}, str(receipt["entry_hash"])


async def _poll(runtime: Runtime, inp: WaitInput) -> WaitResult:
    """Bound each observation by the remaining budget and keep the last evidence."""
    condition = inp.condition
    ref, expected = _target(runtime, condition)
    local = isinstance(condition, (FileExists, TerminalOutput))
    values: dict[str, str] = {}
    if not local:
        if len(ref) > 2048:
            raise ProtocolError("invalid_request", "wait ref is malformed")
        _, values = REGISTRY.resolve(ref)
    scratch: dict[str, Any] = {}
    deadline = time.monotonic() + inp.timeout_seconds
    polls = 0
    evidence: dict[str, Any] = {}
    revision = "unobserved"

    def timeout() -> WaitResult:
        token = (
            {"ref": ref, "revision": revision}
            if local
            else {
                "target": condition.kind,
                "reference": ref,
                "expected": expected,
                "source_revision": revision,
            }
        )
        return WaitResult(
            kind=condition.kind,
            ref=ref,
            outcome="timeout",
            timed_out=True,
            polls=polls,
            evidence=evidence,
            source_revision=revision,
            continuation=source_revision(token),
            next_actions=["wait.for"],
        )

    while True:
        observed = None
        with anyio.move_on_after(max(0.0, deadline - time.monotonic())):
            observed = await anyio.to_thread.run_sync(
                _probe,
                runtime,
                condition,
                ref,
                values,
                scratch,
                abandon_on_cancel=True,
            )
        if observed is None:
            return timeout()
        satisfied, evidence, revision = observed
        if time.monotonic() > deadline:
            evidence = {**evidence, "observed_after_deadline": True}
            if not local:
                evidence["observed_satisfied"] = satisfied
            return timeout()
        if satisfied:
            return WaitResult(
                kind=condition.kind,
                ref=ref,
                outcome="satisfied",
                timed_out=False,
                polls=polls,
                evidence=evidence,
                source_revision=revision,
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return timeout()
        await anyio.sleep(min(inp.poll_seconds, remaining))
        polls += 1


async def _wait_for(runtime: Runtime, inp: WaitInput) -> WaitResult:
    condition = inp.condition
    if not isinstance(condition, JobTerminal):
        try:
            return await _poll(runtime, inp)
        except ProtocolError:
            raise
        except ValueError as exc:
            raise ProtocolError("invalid_request", str(exc)) from exc

    raw = await _wait_job(runtime, condition.target, inp.timeout_seconds)
    view = _job_view(raw)
    # "outcome" belongs to the job attempt, even for an unsuccessful job.
    timed_out = bool(raw.get("timed_out"))
    state = view.state.model_dump()
    return WaitResult(
        kind=condition.kind,
        ref=view.ref,
        outcome="timeout" if timed_out else "satisfied",
        timed_out=timed_out,
        evidence=state,
        source_revision=source_revision(state),
        continuation=source_revision({"ref": view.ref, "state": state})
        if timed_out
        else None,
        job=view,
        next_actions=["wait.for", "jobs.cancel"]
        if timed_out
        else ["jobs.get", "jobs.logs"],
    )


# ---------------------------------------------------------------- events


class EventsInput(RequestControls):
    limit: int = Field(default=100, ge=1, le=1_000)
    cursor: str | None = Field(
        default=None,
        min_length=1,
        max_length=4_096,
        description="next_cursor from the previous page.",
    )
    projects: list[ProjectLocator] | None = Field(
        default=None,
        max_length=16,
        description="Scope; defaults to every configured project.",
    )


class EventPage(GatewayModel):
    event_schema: str | None = None
    principal: str
    events: list[dict[str, Any]]
    sources: dict[str, Any] = Field(default_factory=dict)
    next_cursor: str
    truncated: bool
    project_refs: list[str] = Field(default_factory=list)
    next_actions: list[str] = Field(default_factory=list)


def _events(runtime: Runtime, inp: EventsInput) -> EventPage:
    project_ids = (
        sorted({locator.resolve(runtime) for locator in inp.projects})
        if inp.projects
        else None
    )
    page = runtime.recent_events(inp.limit, inp.cursor, project_ids)
    return EventPage(
        event_schema=page.get("schema"),
        principal=str(page.get("principal") or PRINCIPAL),
        events=[dict(row) for row in page.get("events") or []],
        sources=dict(page.get("sources") or {}),
        next_cursor=str(page["next_cursor"]),
        truncated=bool(page.get("truncated")),
        project_refs=[
            project_ref(p) for p in (project_ids or sorted(runtime.config.projects))
        ],
        next_actions=["events.tail"],
    )


ACTIONS: tuple[Action, ...] = (
    Action(
        name="wait.for",
        remote_wait_field="timeout_seconds",
        family=VerbFamily.WAIT,
        owner="waits",
        summary="Poll one owner fact until it holds or the bounded timeout passes; never starts work.",
        Input=WaitInput,
        Output=WaitResult,
        handler=_wait_for,
        documentation="Conditions: job_terminal, bead_status, bead_revision, unit_state, file_hash, file_exists, capture_freshness, receipt_appearance, terminal_output. A timeout returns the current evidence and a continuation token.",
        examples=(
            Example(
                title="Wait for a job",
                input={
                    "condition": {"kind": "job_terminal", "target": {"task_id": 41}},
                    "timeout_seconds": 120,
                },
            ),
            Example(
                title="Wait for a bead to close",
                input={
                    "condition": {
                        "kind": "bead_status",
                        "bead": {"id": "sinnix-abc1"},
                        "status": "closed",
                    }
                },
            ),
            Example(
                title="Wait for a file to appear",
                input={
                    "condition": {
                        "kind": "file_exists",
                        "target": {"path": "/mnt/nvme-1tb/development/scratch/out.png"},
                    }
                },
            ),
            Example(
                title="Wait for a unit to be active",
                input={
                    "condition": {
                        "kind": "unit_state",
                        "unit": "pueued.service",
                        "manager": "user",
                        "state": "active",
                    }
                },
            ),
        ),
    ),
    Action(
        name="events.tail",
        family=VerbFamily.EVENTS,
        owner="events",
        summary="Read normalized gateway, git, beads, job and runtime events with a resumable cursor.",
        Input=EventsInput,
        Output=EventPage,
        handler=_events,
        documentation="Pass next_cursor back to continue; a cursor from another project scope fails stale_cursor.",
        examples=(
            Example(title="Latest events", input={"limit": 50}),
            Example(
                title="One project",
                input={"projects": [{"project": "sinnix"}], "limit": 100},
            ),
        ),
    ),
)
