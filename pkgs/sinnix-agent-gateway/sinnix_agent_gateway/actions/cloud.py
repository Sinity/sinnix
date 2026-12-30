"""Hosted Codex and Claude sessions, as AgentCTL's receipts describe them.

Reading them contacts no provider. A launch, a look or a message is an AgentCTL
command. Run it as a job with operations.run, so that it outlives the caller and
leaves a log.
"""

from __future__ import annotations

from typing import Any, Literal

import anyio
from agentctl import cloud_progress, cloud_receipts, cloud_state
from pydantic import Field

from ..action import Action, Example, RequestControls
from ..contracts import VerbFamily
from ..results import ProtocolError
from ..schemas import GatewayModel

Level = Literal["act", "review", "unknown", "working", "settled"]


class HostedLog(GatewayModel):
    state: Literal["captured", "partial", "missing"]
    as_of: str | None
    text: str = Field(description="What is missing and why, as far as it is known.")


class HostedSession(GatewayModel):
    receipt: str
    kind: str = Field(description="submission, adopted or follow_up.")
    provider: str
    session_id: str | None = Field(description="Null if the client never named one.")
    project: str | None
    repository: str
    level: Level
    reason: str
    as_of: str | None = Field(
        description="When the evidence behind the level was seen. It can be old."
    )
    text: str = Field(
        description="The reason in words. It does not repeat client, turn, work and checks, which answer four separate questions."
    )
    client: str | None = Field(
        description="The local client: running, ended, or null for an adopted session."
    )
    turn: str = Field(
        description="unknown is common for Claude, whose client reports no turns."
    )
    work: str = Field(
        description="What was pushed since the last message: new, undated, same, none or unknown."
    )
    branch: str | None
    head: str | None
    pull_request: dict[str, Any] | None
    checks: str = Field(description="Of exactly the commit in head.")
    created_at: str
    follow_ups: int
    log: HostedLog | None = Field(
        description="Whether this machine keeps the conversation. Null if no capture ever ran."
    )
    open: str | None = Field(
        description="With this the user opens the session itself, for example to answer an approval."
    )
    mark: str


class HostedSessions(GatewayModel):
    sessions: list[HostedSession]
    total: int
    counts: dict[str, int]
    logs: dict[str, Any] | None = Field(
        description="How many of all sessions have their conversation kept here, why others have none, and since when a provider could not be read."
    )
    unreadable: list[str]


class ListInput(RequestControls):
    project: str | None = Field(
        default=None, min_length=1, description="Project ID or OWNER/NAME."
    )
    provider: Literal["codex", "claude"] | None = None
    limit: int = Field(default=20, ge=1, le=100)


class GetInput(RequestControls):
    session: str = Field(
        min_length=1,
        description="Receipt ID, session ID, session URL or AgentCTL job ID.",
    )


class HostedReceipt(GatewayModel):
    session: dict[str, Any] = Field(
        description="The receipt with evidence, attention and later messages. Fields: docs/hosted-work.md in Sinnix."
    )


def listing(
    runtime, project: str | None, provider: str | None = None, limit: int = 20
) -> dict[str, Any]:
    """Sessions from receipts, those that need somebody first."""
    try:
        config = runtime.jobs.config
        rows, unreadable = cloud_receipts.sessions(config)
    except (ValueError, OSError) as exc:
        raise ProtocolError("owner_failed", str(exc)) from exc
    logs = cloud_progress.annotate(rows, cloud_progress.load(config))
    found = cloud_state.overview(
        (
            row
            for row in rows
            if provider in (None, row["provider"])
            and (project is None or cloud_receipts.belongs(row, project))
        ),
        limit,
    )
    sessions = [cloud_state.brief(row) for row in found.pop("receipts")]
    return {"sessions": sessions, **found, "logs": logs, "unreadable": unreadable}


async def _list(runtime, inp):
    return HostedSessions.model_validate(
        await anyio.to_thread.run_sync(
            listing, runtime, inp.project, inp.provider, inp.limit
        )
    )


def _find(runtime, selector: str) -> dict[str, Any]:
    try:
        config = runtime.jobs.config
        row = cloud_receipts.find(config, selector)
    except ValueError as exc:
        raise ProtocolError("not_found", str(exc)) from exc
    except OSError as exc:
        raise ProtocolError("owner_failed", str(exc)) from exc
    cloud_progress.annotate([row], cloud_progress.load(config))
    return cloud_state.present(row)


async def _get(runtime, inp):
    row = await anyio.to_thread.run_sync(_find, runtime, inp.session)
    return HostedReceipt(session=row)


ACTIONS = (
    Action(
        name="cloud.list",
        family=VerbFamily.QUERY,
        owner="agentctl",
        summary="List hosted Codex and Claude sessions, those that need the user first, from recorded evidence. Contacts no provider. Check before launching work for a project.",
        Input=ListInput,
        Output=HostedSessions,
        handler=_list,
        documentation='To look now, launch or send a message use operations.run on sinnix with operation cloud and arguments such as ["refresh"], ["codex", "PROJECT", "--brief", "TEXT"] or ["send", "SESSION_ID", "--message", "TEXT"]. A message goes out once, and a repeat returns its receipt.',
        examples=(
            Example(title="What needs the user", input={}),
            Example(title="Sessions of a project", input={"project": "polylogue"}),
        ),
    ),
    Action(
        name="cloud.get",
        family=VerbFamily.GET,
        owner="agentctl",
        summary="Read the full receipt of one hosted session: evidence with times, later messages, branch, checks and reported token counts.",
        Input=GetInput,
        Output=HostedReceipt,
        handler=_get,
        examples=(
            Example(
                title="Inspect one session", input={"session": "session_example0001"}
            ),
        ),
    ),
)
