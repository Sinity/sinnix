"""Independent, user-steerable engineering terminals owned by AgentCTL."""

from __future__ import annotations

import subprocess
from functools import partial
from typing import Literal

import anyio
from agentctl import agents
from pydantic import Field

from ..action import Action, Example, MutationControls, RequestControls
from ..contracts import VerbFamily
from ..results import ProtocolError
from ..schemas import GatewayModel


class Terminal(GatewayModel):
    owner: str
    harness: str
    pid: int
    attached: int
    session: str | None
    identified: bool
    scope: str
    effort: str | None = None
    cwd: str
    created: int | None = None
    state: str | None = None
    activity_age_seconds: int | None = None
    progress_age_seconds: int | None = None
    progress_kind: str | None = None
    claims: list[str] | None = None


class Terminals(GatewayModel):
    agents: list[Terminal]


class ListInput(RequestControls):
    pass


class PeekInput(RequestControls):
    name: str = Field(
        pattern=r"^[a-z][a-z0-9_-]{0,35}$",
        description="Live owner name from agents.list",
    )


class Screen(GatewayModel):
    owner: str
    screen: str


class StartInput(MutationControls):
    project: str = Field(
        min_length=1,
        description="Registered project ID. The owner starts in its canonical checkout.",
    )
    name: str = Field(
        pattern=r"^[a-z][a-z0-9_-]{0,35}$",
        description="Choose a distinct short name for agentctl attach NAME.",
    )
    brief: str = Field(
        min_length=1,
        max_length=16000,
        description="Operator-agreed outcome, boundaries, acceptance and stopping point. No ongoing supervision.",
    )
    harness: Literal["codex", "claude"] = "claude"
    model: str | None = None
    effort: str | None = Field(
        default=None,
        description="Reasoning effort: "
        + "; ".join(
            f"{cli} {', '.join(levels)}" for cli, levels in agents.EFFORTS.items()
        )
        + ". Omitted leaves the CLI's own setting.",
    )
    bead: str | None = Field(default=None, description="Claim one Beads issue.")
    label: str | None = Field(
        default=None, description="Pull ready unassigned issues in this label."
    )
    parent: str | None = Field(
        default=None, description="Pull ready children of this issue."
    )


async def _call(fn, *args):
    try:
        return await anyio.to_thread.run_sync(fn, *args)
    except agents.LaunchError as exc:
        # The owner may be live. Preserve the gateway's uncertain-write receipt.
        raise ProtocolError("owner_failed", str(exc)) from exc
    except (ValueError, KeyError) as exc:
        raise ProtocolError("invalid_request", str(exc)) from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ProtocolError(
            "owner_failed", f"Owner terminal unavailable ({type(exc).__name__})"
        ) from exc


async def _list(runtime, inp):
    return Terminals(agents=await _call(lambda: list(agents.listing())))


async def _peek(runtime, inp):
    return Screen(owner=inp.name, screen=await _call(agents.screen, inp.name))


async def _start(runtime, inp):
    root = await _call(lambda: runtime.jobs.config.catalog().get(inp.project).root)
    rows = await _call(
        partial(
            agents.start,
            root,
            [inp.name],
            project=inp.project,
            harness=inp.harness,
            model=inp.model,
            effort=inp.effort,
            bead=inp.bead,
            label=inp.label,
            parent=inp.parent,
            brief=inp.brief,
        )
    )
    return Terminal.model_validate(rows[0])


ACTIONS = (
    Action(
        name="agents.list",
        family=VerbFamily.QUERY,
        owner="agentctl",
        summary="List live engineering owners and their terminal names, scopes and native sessions. Check before starting or retrying.",
        Input=ListInput,
        Output=Terminals,
        handler=_list,
        examples=(Example(title="List live CLI owners", input={}),),
    ),
    Action(
        name="agents.peek",
        family=VerbFamily.GET,
        owner="agentctl",
        summary="Read one live owner's current terminal screen. The user can steer it with agentctl attach NAME.",
        Input=PeekInput,
        Output=Screen,
        handler=_peek,
        examples=(Example(title="Inspect a running owner", input={"name": "archive"}),),
    ),
    Action(
        name="agents.start",
        family=VerbFamily.RUN,
        owner="agentctl",
        summary="Launch one independent interactive Claude or Codex engineering owner by project ID after agreeing scope with the user. Reads project AGENTS.md. No automatic restart. Use operations.run for finite commands.",
        Input=StartInput,
        Output=Terminal,
        handler=_start,
        examples=(
            Example(
                title="Launch a scoped engineering owner",
                input={
                    "project": "polylogue",
                    "name": "archive",
                    "brief": "Consolidate archive read paths, verify and publish. Stop after delivery.",
                    "idempotency_key": "archive-read-paths-1",
                },
            ),
        ),
    ),
)
