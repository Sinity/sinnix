"""Audit chain verification, receipts and result snapshots."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, model_validator

from ..action import Action, Example, RequestControls
from ..contexts import ContextSnapshotStore
from ..contracts import VerbFamily
from ..results import ProtocolError, ResultError
from ..schemas import GatewayModel
from .jobs import (
    KEYED_LAUNCHES,
    JobLocator,
    JobState,
    JobView,
    LaunchEvidence,
    launch_evidence,
)

if TYPE_CHECKING:
    from ..runtime import Runtime


class VerifyInput(RequestControls):
    pass


class Verification(GatewayModel):
    valid: bool
    checked: int
    head_hash: str | None = None
    broken_at: int | None = None
    next_actions: list[str] = Field(default_factory=list)


def _verify(runtime: Runtime, _inp: VerifyInput) -> Verification:
    return Verification(
        **runtime.audit.verify(), next_actions=["audit.receipt", "events.tail"]
    )


class ReceiptInput(RequestControls):
    ref: str | None = Field(
        default=None, pattern=r"^sinnix://receipts/[0-9a-fA-F-]{36}$"
    )
    receipt_id: str | None = Field(default=None, min_length=36, max_length=36)

    @model_validator(mode="after")
    def exactly_one(self) -> ReceiptInput:
        if (self.ref is None) == (self.receipt_id is None):
            raise ValueError("give exactly one of ref or receipt_id")
        return self


class Receipt(GatewayModel):
    ref: str
    receipt_id: str
    sequence: int
    occurred_at: float
    principal: str
    operation: str
    outcome: str
    payload: dict[str, Any]
    previous_hash: str
    entry_hash: str
    schema_name: str


def _receipt(runtime: Runtime, inp: ReceiptInput) -> Receipt:
    receipt_id = inp.receipt_id or (inp.ref or "").rsplit("/", 1)[1]
    try:
        raw = runtime.audit.receipt(receipt_id)
    except ValueError as exc:
        message = str(exc)
        raise ProtocolError(
            "policy_denied" if "principal" in message else "not_found", message
        ) from exc
    raw["schema_name"] = raw.pop("schema")
    return Receipt(ref=f"sinnix://receipts/{raw['receipt_id']}", **raw)


class OperationInput(RequestControls):
    action: str = Field(
        min_length=3,
        max_length=128,
        description="The mutating action that was called, e.g. beads.changeset.",
    )
    key: str = Field(
        min_length=1,
        max_length=256,
        description="The idempotency_key that call carried: the operation's handle.",
    )


class ReadCall(GatewayModel):
    """One read action and the input to send it."""

    action: str
    input: dict[str, Any]


class LaunchedJob(GatewayModel):
    """The job an interrupted launch created, without its command or output."""

    ref: str
    task_id: int
    job_id: str
    project_id: str | None = None
    operation: str | None = None
    group: str | None = None
    state: JobState
    attempt: int | None = None
    attempt_count: int | None = None
    enqueued_at: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    reads: list[ReadCall] = Field(
        description="Calls that read this exact job: its result and log once "
        "terminal, a bounded wait before that, its summary once archived."
    )


class Operation(GatewayModel):
    action: str
    idempotency_key: str
    state: Literal["unknown", "pending", "confirmed", "indeterminate"] = Field(
        description=(
            "unknown: no mutation claim is recorded for this principal, action and key. "
            "pending: it is still running; read again. confirmed: execution finished "
            "and response contains its success or refusal. indeterminate: "
            "it ended without a confirmed outcome; check the owner before any "
            "new effect."
        )
    )
    response: dict[str, Any] | None = Field(
        default=None,
        description="The confirmed response envelope, including failures and created ids on success.",
    )
    launch_evidence: LaunchEvidence | None = Field(
        default=None,
        description=(
            "Set for an indeterminate operations.run or shell.run: what AgentCTL "
            "retains now for this call's launch identity. matched: job is the one "
            "this call launched. missing: no launch record. unacknowledged: a "
            "launch record without proof that the queue accepted it. conflicting: "
            "the record is unreadable, names another request or predates this "
            "call. unavailable: the owner could not be read; read again. None of "
            "them changes state or permits another launch."
        ),
    )
    job: LaunchedJob | None = Field(
        default=None,
        description="The matched job as its owner reports it now, not the lost response.",
    )
    receipt_ref: str | None = None
    request_sha256: str | None = None
    created_at: float | None = None
    updated_at: float | None = None
    next_actions: list[str] = Field(default_factory=list)


def _launched_job(view: JobView) -> LaunchedJob:
    reads: list[ReadCall] = []
    # A launch the queue never acknowledged can be cleaned with no task ID;
    # job reads need one.
    if view.task_id >= 0:
        target = JobLocator(task_id=view.task_id, job_id=view.job_id).model_dump(
            exclude_none=True
        )
        if view.queue_present is None:
            # Archived by retention: only the job's facts are left to read.
            reads = [ReadCall(action="jobs.get", input={"target": target})]
        elif view.state.terminal or not view.queue_present:
            reads = [
                ReadCall(
                    action="jobs.get", input={"target": target, "projection": "result"}
                ),
                ReadCall(action="jobs.logs", input={"target": target}),
            ]
        else:
            reads = [
                ReadCall(action="jobs.wait", input={"target": target}),
                ReadCall(action="jobs.get", input={"target": target}),
            ]
    return LaunchedJob(
        **view.model_dump(include=LaunchedJob.model_fields.keys() - {"reads"}),
        reads=reads,
    )


def _operation(runtime: Runtime, inp: OperationInput) -> Operation:
    row = runtime.audit.operation(inp.action, inp.key)
    receipt_id = row.pop("receipt_id", None)
    if row["state"] == "indeterminate" and inp.action in KEYED_LAUNCHES:
        evidence, view = launch_evidence(
            runtime, inp.action, inp.key, row["created_at"]
        )
        job = _launched_job(view) if view is not None else None
        return Operation(
            action=inp.action,
            idempotency_key=inp.key,
            launch_evidence=evidence,
            job=job,
            next_actions=(
                [read.action for read in job.reads]
                if job is not None
                else ["audit.operation"]
                if evidence == "unavailable"
                else []
            ),
            **row,
        )
    return Operation(
        action=inp.action,
        idempotency_key=inp.key,
        receipt_ref=f"sinnix://receipts/{receipt_id}" if receipt_id else None,
        next_actions=["audit.receipt"] if receipt_id else [],
        **row,
    )


class ResultInput(RequestControls):
    ref: str | None = Field(
        default=None, pattern=r"^sinnix://(?:results|contexts)/[^/]{1,128}$"
    )
    result_id: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def exactly_one(self) -> ResultInput:
        if (self.ref is None) == (self.result_id is None):
            raise ValueError("give exactly one of ref or result_id")
        return self


class ResultSnapshot(GatewayModel):
    ref: str
    envelope: dict[str, Any] = Field(
        description="The immutable V2 envelope, row snapshot, or historical context."
    )


def _result(runtime: Runtime, inp: ResultInput) -> ResultSnapshot:
    result_id = inp.result_id or (inp.ref or "").rsplit("/", 1)[1]
    try:
        if inp.ref and inp.ref.startswith("sinnix://contexts/"):
            envelope = ContextSnapshotStore(runtime.config.state_dir).get(result_id)
        else:
            envelope = runtime.results.read(result_id)
    except (ResultError, KeyError) as exc:
        raise ProtocolError("not_found", str(exc)) from exc
    return ResultSnapshot(
        ref=inp.ref or f"sinnix://results/{result_id}", envelope=envelope
    )


ACTIONS: tuple[Action, ...] = (
    Action(
        name="audit.verify",
        family=VerbFamily.STATUS,
        owner="audit",
        summary="Verify the tamper-evident audit hash chain end to end.",
        Input=VerifyInput,
        Output=Verification,
        handler=_verify,
        examples=(Example(title="Verify", input={}),),
    ),
    Action(
        name="audit.receipt",
        family=VerbFamily.GET,
        owner="audit",
        summary="Read one audit receipt by ref or id.",
        Input=ReceiptInput,
        Output=Receipt,
        handler=_receipt,
        examples=(
            Example(
                title="By ref",
                input={"ref": "sinnix://receipts/00000000-0000-0000-0000-000000000000"},
            ),
        ),
    ),
    Action(
        name="audit.operation",
        family=VerbFamily.GET,
        owner="audit",
        summary="Read one mutation's durable outcome by its action and idempotency key.",
        documentation=(
            "Every change, operate or run call is addressed by the "
            "idempotency_key its caller chose before sending it. When the "
            "response was lost (a tunnel 502 or deadline), read the outcome "
            "here instead of sending the mutation again: a confirmed "
            "operation returns its success or failure response, including created "
            "ids on success, "
            "and nothing runs twice. An operations.run or shell.run call that a "
            "gateway or host restart cut off stays indeterminate, and "
            "launch_evidence reports what AgentCTL retains for it. When that is "
            "matched, job names the exact job and job.reads holds the jobs.* "
            "calls that read its result, log or progress."
        ),
        Input=OperationInput,
        Output=Operation,
        handler=_operation,
        examples=(
            Example(
                title="After a lost response",
                input={
                    "action": "beads.changeset",
                    "key": "curation-2026-09-29-creates",
                },
            ),
            Example(
                title="Find the job of a shell.run a restart cut off",
                input={"action": "shell.run", "key": "status-1"},
            ),
        ),
    ),
    Action(
        name="results.get",
        family=VerbFamily.GET,
        owner="results",
        summary="Read one immutable stored response snapshot by ref or id.",
        Input=ResultInput,
        Output=ResultSnapshot,
        handler=_result,
        examples=(Example(title="By id", input={"result_id": "example-result"}),),
    ),
)
