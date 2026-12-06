"""Gateway availability and transport status."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict

from ..action import Action, Example, RequestControls
from ..contracts import VerbFamily

if TYPE_CHECKING:
    from ..runtime import Runtime


class GatewayStatus(BaseModel):
    """Owner-shaped status: keys are the observe service's, kept open."""

    model_config = ConfigDict(extra="allow")

    route_preflight: dict[str, Any]


class StatusInput(RequestControls):
    pass


async def _status(runtime: Runtime, inp: StatusInput) -> GatewayStatus:
    manifest = await runtime.tool_manifest()
    status = await runtime.gateway_status(manifest["sha256"])
    status["tool_count"] = len(manifest["tools"])
    return GatewayStatus.model_validate(status)


ACTIONS = (
    Action(
        name="gateway.status",
        family=VerbFamily.STATUS,
        owner="gateway",
        summary="Report the tool manifest hash, tool count and per-route availability.",
        Input=StatusInput,
        Output=GatewayStatus,
        handler=_status,
        examples=(Example(title="Status", input={}),),
    ),
)
