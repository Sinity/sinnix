from __future__ import annotations

import inspect
import json
from contextlib import asynccontextmanager
from typing import Any

import anyio
from mcp.server import MCPServer
from mcp.server.subscriptions import InMemorySubscriptionBus

from . import calllog
from .actions import ALL_ACTIONS
from .config import GatewayConfig
from .registry import REGISTRY
from .results import ProtocolError
from .runtime import RESOURCE_READERS, Runtime, canonical_manifest
from .subscriptions import (
    EVENTS_RESOURCE_URI,
    DemandAwareSubscriptionBus,
    EventSpoolPublisher,
    OwnerRevisionPublisher,
)
from .tooling import REMOTE_TRANSPORT, build_tool


def _bounded_resource_json(runtime: Runtime, payload: Any, kind: str) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    if len(encoded) <= runtime.config.max_result_bytes:
        return encoded.decode()
    artifact = runtime.artifacts.register_json(
        payload,
        kind=f"gateway-{kind}",
        owner_id="gateway",
        source="gateway-resource",
        target={"resource": kind},
    )
    envelope = {
        "schema": "sinnix.gateway-resource-artifact.v1",
        "resource": kind,
        "truncated": True,
        "artifact": artifact,
    }
    encoded_envelope = json.dumps(
        envelope, sort_keys=True, separators=(",", ":")
    ).encode()
    if len(encoded_envelope) > runtime.config.max_result_bytes:
        return json.dumps(
            {"artifact_id": artifact["artifact_id"], "truncated": True},
            sort_keys=True,
            separators=(",", ":"),
        )
    return encoded_envelope.decode()


def create_server(config: GatewayConfig, transport: str = "stdio") -> MCPServer:
    runtime = Runtime.create(config)
    runtime.transport = transport
    subscription_bus = DemandAwareSubscriptionBus(InMemorySubscriptionBus())
    revision_publisher = OwnerRevisionPublisher(runtime, subscription_bus)
    event_publisher = EventSpoolPublisher(config.event_spool, subscription_bus)
    runtime.publisher_status = lambda: {
        "owner_revisions": revision_publisher.status(),
        "event_spool": event_publisher.status(),
    }

    @asynccontextmanager
    async def gateway_lifespan(_server: MCPServer):
        async with runtime.mcp_broker.lifespan():
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(revision_publisher.run, 1.0)
                task_group.start_soon(event_publisher.run, 1.0)
                if runtime.transport == REMOTE_TRANSPORT:
                    task_group.start_soon(calllog.watch_event_loop)
                yield {}
                task_group.cancel_scope.cancel()

    instructions = (
        "Use the named tools in tools/list. "
        "mcp.tools lists tools from connected services such as Polylogue and Sinex. "
        "Wait for jobs with jobs.wait, using the returned target and output offset. "
        "For an uncertain change, read its receipt with audit.operation before retrying."
    )

    mcp = MCPServer(
        name="sinnix-agent-gateway",
        tools=[build_tool(action, runtime) for action in ALL_ACTIONS],
        title="Sinnix Agent Gateway",
        description="Project, machine, and job control plane.",
        instructions=instructions,
        version="0.3.0",
        subscriptions=subscription_bus,
        lifespan=gateway_lifespan,
    )
    mcp._sinnix_revision_publisher = revision_publisher

    async def tool_manifest() -> dict[str, Any]:
        return canonical_manifest(await mcp.list_tools())

    runtime.tool_manifest = tool_manifest
    mcp._sinnix_event_publisher = event_publisher

    @mcp.resource(EVENTS_RESOURCE_URI)
    def gateway_events() -> str:
        """Return the bounded event page signalled by completion pushes."""
        return _bounded_resource_json(runtime, runtime.recent_events(100), "events")

    @mcp.resource("sinnix://results/{result_id}")
    def gateway_result(result_id: str) -> str:
        """Return one immutable result snapshot."""
        return _bounded_resource_json(
            runtime, runtime.results.read(result_id), "result"
        )

    @mcp.resource("sinnix://receipts/{receipt_id}")
    def gateway_receipt(receipt_id: str) -> str:
        """Return one audit receipt behind its canonical ref."""
        return _bounded_resource_json(
            runtime, runtime.audit.receipt(receipt_id), "receipt"
        )

    def register_canonical_templates() -> None:
        """Publish the templates that have a reader.

        `result` and `receipt` are registered above; every other kind is read
        through the action `RESOURCE_READERS` names, so a kind without one is
        not published rather than published and refused.
        """
        for resource in REGISTRY.resources:
            if resource.kind not in RESOURCE_READERS and resource.kind != "mcp_tool":
                continue
            variables = resource.ref_template.variables

            async def read_template(_resource=resource, **values: str) -> str:
                reference = str(_resource.ref_template.format(values))
                if _resource.kind == "mcp_tool":
                    catalog = await runtime.mcp_broker.catalog()
                    match = next(
                        (
                            tool
                            for server in catalog.get("servers", [])
                            if server.get("name") == values["server"]
                            for tool in server.get("tools", [])
                            if tool.get("name") == values["tool"]
                        ),
                        None,
                    )
                    if match is None:
                        raise ProtocolError(
                            "not_found",
                            "MCP tool is not in the current admitted catalog",
                        )
                    payload = {"ref": reference, "kind": "mcp_tool", "tool": match}
                else:
                    payload = await runtime.read_ref(reference)
                return _bounded_resource_json(runtime, payload, _resource.kind)

            # MCPServer validates template parameters with inspect.signature.
            # A kwargs closure keeps registration compact while exposing the
            # exact URI variable names to the SDK.
            read_template.__signature__ = inspect.Signature(
                [
                    inspect.Parameter(name, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                    for name in variables
                ]
            )
            mcp.resource(
                resource.ref_template.template,
                name=f"{resource.kind}-resource",
                description=f"Canonical {resource.kind} owner resource.",
                mime_type="application/json",
            )(read_template)

    register_canonical_templates()

    return mcp
