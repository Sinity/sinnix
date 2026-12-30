"""Brokered MCP: server health, the admitted tool catalog, read calls and write calls."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field

from ..action import (
    Action,
    Example,
    MutationControls,
    RequestControls,
)
from ..catalog import search_rows
from ..contracts import VerbFamily
from ..locators import ARTIFACT_REF_PREFIX, McpToolLocator
from ..mcp_broker import (
    McpBrokerDeadlineError,
    McpBrokerError,
    McpBrokerTimeoutError,
    McpEnvironmentError,
)
from ..payloads import canonical_size
from ..results import ProtocolError
from ..schemas import GatewayModel

if TYPE_CHECKING:
    from ..runtime import Runtime


class ServersInput(RequestControls):
    servers: list[str] = Field(
        default_factory=list,
        max_length=32,
        description="Probe only these configured servers; empty probes all.",
    )


class Servers(GatewayModel):
    servers: list[dict[str, Any]]
    next_actions: list[str] = Field(default_factory=list)


async def _servers(runtime: Runtime, inp: ServersInput) -> Servers:
    configured = runtime.config.mcp_broker_servers
    unknown = sorted(set(inp.servers) - set(configured))
    if unknown:
        raise ProtocolError(
            "not_found", "MCP server is not configured", details={"unknown": unknown}
        )
    names = sorted(inp.servers or configured)

    async def timed(name: str) -> dict[str, Any]:
        started = time.monotonic()
        probed_at = datetime.now(tz=timezone.utc).isoformat()
        row = configured[name]
        probe = (
            await runtime.mcp_broker._catalog_server(name, row)
            if isinstance(row, dict)
            else {"availability": "unavailable", "reason": "malformed configuration"}
        )
        artifact_id = probe.get("diagnostic_artifact_id")
        return {
            **probe,
            "name": name,
            "latency_ms": int((time.monotonic() - started) * 1000)
            if probe.get("brokered")
            else None,
            "probed_at": probed_at,
            "diagnostic_artifact_ref": f"{ARTIFACT_REF_PREFIX}{artifact_id}"
            if isinstance(artifact_id, str)
            else None,
        }

    rows = await asyncio.gather(*(timed(name) for name in names))
    return Servers(
        servers=list(rows), next_actions=["mcp.tools", "mcp.call", "artifacts.read"]
    )


# ----------------------------------------------------------------------- tools


class ToolRow(GatewayModel):
    ref: str
    server: str
    name: str
    description: str | None = None
    effect: Literal["read", "change"]
    input_schema: dict[str, Any]
    input_schema_artifact: dict[str, Any] | None = None
    input_schema_bytes: int | None = None
    availability: Literal["available", "unavailable"] = "available"


class ToolsInput(RequestControls):
    server: str | None = Field(default=None, max_length=128)
    text: str | None = Field(
        default=None,
        max_length=512,
        description="Terms matched against name, description and server.",
    )
    effect: Literal["any", "read", "change"] = "any"
    include_schema: bool = True
    limit: int = Field(default=200, ge=1, le=2_000)


class Tools(GatewayModel):
    tools: list[ToolRow]
    total: int
    truncated: bool
    servers_unavailable: dict[str, str] = Field(
        default_factory=dict,
        description="Server name to reason for servers that disclosed no tools.",
    )
    coverage_incomplete: dict[str, str] = Field(
        default_factory=dict,
        description="Server name to reason when upstream tools/list did not finish.",
    )
    catalog_artifact: dict[str, Any] | None = None
    next_actions: list[str] = Field(default_factory=list)


def _tool_row(server: dict[str, Any], tool: dict[str, Any]) -> dict[str, Any]:
    return {
        **tool,
        "server": server["name"],
        "availability": server.get("availability", "unavailable"),
    }


async def read_tool(runtime: Runtime, name: str, tool_name: str) -> dict[str, Any]:
    """A canonical tool lookup needs only the owning server."""
    row = runtime.config.mcp_broker_servers.get(name)
    if isinstance(row, dict) and row.get("brokered") is True:
        server = await runtime.mcp_broker._catalog_server(name, row)
        if server.get("name") == name:
            for tool in server.get("tools", []):
                if tool.get("name") == tool_name:
                    return _tool_row(server, tool)
    raise ProtocolError("not_found", "MCP tool is not in the current admitted catalog")


async def _tools(runtime: Runtime, inp: ToolsInput) -> Tools:
    configured = runtime.config.mcp_broker_servers
    if inp.server is not None and inp.server not in configured:
        raise ProtocolError(
            "not_found",
            "MCP server is not configured",
            details={"unknown": [inp.server]},
        )
    try:
        catalog = await runtime.mcp_broker.catalog(
            server_names={inp.server} if inp.server is not None else None,
        )
    except McpBrokerError as exc:
        raise ProtocolError("unavailable", str(exc)) from exc
    artifact = None
    if canonical_size(catalog) > runtime.config.max_result_bytes:
        artifact = runtime.artifacts.register_json(
            catalog,
            kind="mcp-catalog",
            owner_id="mcp-broker",
            source="mcp-catalog",
            target={"owner": "mcp-broker"},
        )
    rows: list[dict[str, Any]] = []
    unavailable: dict[str, str] = {}
    incomplete: dict[str, str] = {}
    for server in catalog.get("servers", []):
        if inp.server is not None and server.get("name") != inp.server:
            continue
        if server.get("availability") != "available":
            unavailable[server["name"]] = (
                server.get("reason") or server.get("failure_class") or "unavailable"
            )
        if server.get("coverage_complete") is False:
            incomplete[server["name"]] = server.get("reason") or "incomplete tools/list"
        rows.extend(_tool_row(server, tool) for tool in server.get("tools", []))
    if inp.effect != "any":
        rows = [row for row in rows if row["effect"] == inp.effect]
    rows = search_rows(rows, inp.text, ("name", "description", "server"))
    typed = [
        ToolRow.model_validate(
            dict(row)
            if inp.include_schema
            else {**row, "input_schema": {}, "input_schema_artifact": None}
        )
        for row in rows[: inp.limit]
    ]
    return Tools(
        tools=typed,
        total=len(rows),
        truncated=len(rows) > inp.limit or bool(incomplete),
        servers_unavailable=unavailable,
        coverage_incomplete=incomplete,
        catalog_artifact=artifact,
        next_actions=["mcp.call", "mcp.change", "mcp.servers"],
    )


# ------------------------------------------------------------------ call/change


class CallInput(RequestControls):
    target: McpToolLocator
    arguments: dict[str, Any] = Field(
        default_factory=dict,
        description="Arguments matching the tool's input_schema from mcp.tools.",
    )


class ChangeInput(MutationControls):
    target: McpToolLocator
    arguments: dict[str, Any] = Field(default_factory=dict)


class CallResult(GatewayModel):
    ref: str
    server: str
    tool: str
    mode: Literal["read", "write"]
    response: dict[str, Any] | None = None
    truncated: bool
    artifact: dict[str, Any] | None = None
    artifact_id: str | None = None
    next_actions: list[str] = Field(default_factory=list)


async def _invoke(
    runtime: Runtime,
    target: McpToolLocator,
    arguments: dict[str, Any],
    *,
    write: bool,
    deadline_at: float | None = None,
) -> CallResult:
    server, tool, ref = target.resolve()
    if server not in runtime.config.mcp_broker_servers:
        raise ProtocolError(
            "not_found", "MCP server is not configured", details={"server": server}
        )
    try:
        result = await runtime.mcp_broker.call(
            server, tool, dict(arguments), write=write, deadline_at=deadline_at
        )
    except McpEnvironmentError as exc:
        raise ProtocolError("unavailable", str(exc)) from exc
    except McpBrokerDeadlineError as exc:
        raise ProtocolError("deadline", str(exc)) from exc
    except McpBrokerTimeoutError as exc:
        raise ProtocolError("unavailable", str(exc)) from exc
    except McpBrokerError as exc:
        message = str(exc)
        if "does not expose tool" in message:
            raise ProtocolError("not_found", message) from exc
        if "unavailable" in message:
            raise ProtocolError("unavailable", message) from exc
        raise ProtocolError("invalid_request", message) from exc
    return CallResult(
        ref=ref,
        **result,
        next_actions=(
            ["artifacts.read", "mcp.tools"]
            if result.get("truncated")
            else ["mcp.tools"]
        ),
    )


async def _call(runtime: Runtime, inp: CallInput) -> CallResult:
    return await _invoke(
        runtime,
        inp.target,
        inp.arguments,
        write=False,
        deadline_at=inp.deadline_at,
    )


async def _change(runtime: Runtime, inp: ChangeInput) -> CallResult:
    return await _invoke(
        runtime,
        inp.target,
        inp.arguments,
        write=True,
        deadline_at=inp.deadline_at,
    )


ACTIONS: tuple[Action, ...] = (
    Action(
        name="mcp.servers",
        family=VerbFamily.STATUS,
        owner="mcp-broker",
        summary="Probe brokered MCP servers: availability, failure class, latency, tool counts, diagnostic artifact on timeout.",
        Input=ServersInput,
        Output=Servers,
        handler=_servers,
        documentation="Each probe runs initialize + tools/list within the configured call timeout, capped at 30 seconds. A timeout stores the upstream stderr as an artifact and returns its ref.",
        examples=(
            Example(title="Probe one server", input={"servers": ["polylogue"]}),
            Example(title="Probe all", input={}),
        ),
    ),
    Action(
        name="mcp.tools",
        family=VerbFamily.CATALOG,
        owner="mcp-broker",
        summary="List upstream MCP tools with their input schemas, availability and allowed effects.",
        Input=ToolsInput,
        Output=Tools,
        handler=_tools,
        examples=(
            Example(
                title="Read tools mentioning search",
                input={"text": "search", "effect": "read"},
            ),
        ),
    ),
    Action(
        name="mcp.call",
        family=VerbFamily.QUERY,
        owner="mcp-broker",
        summary="Invoke an upstream read admitted by owner annotation or trusted registry selectors.",
        Input=CallInput,
        Output=CallResult,
        handler=_call,
        documentation="Reads require an owner read-only annotation or an exact match to trusted registry selectors. Other requests require mcp.change. Call typed gateway tools by their own names.",
        examples=(
            Example(
                title="Call by server and tool",
                input={
                    "target": {"server": "polylogue", "tool": "polylogue_read"},
                    "arguments": {
                        "operation": "rows",
                        "arguments": {"selection": "sessions where since:1d | limit 2"},
                    },
                },
            ),
        ),
    ),
    Action(
        name="mcp.change",
        family=VerbFamily.CHANGE,
        owner="mcp-broker",
        summary="Invoke an upstream request not admitted as read-only by annotation or trusted registry selectors.",
        Input=ChangeInput,
        Output=CallResult,
        handler=_change,
        examples=(
            Example(
                title="Preview a session tag with Polylogue",
                input={
                    "target": {"ref": "sinnix://mcp/polylogue/tools/polylogue_write"},
                    "arguments": {
                        "arguments": {
                            "selection": "session:claude-code:s1",
                            "steps": [{"verb": "tag", "name": "review"}],
                            "dry_run": True,
                        }
                    },
                    "idempotency_key": "preview-session-tag",
                },
            ),
        ),
    ),
)
