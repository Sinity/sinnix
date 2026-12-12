"""Typed MCP broker actions with a fake upstream session."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from sinnix_agent_gateway.actions import mcp_tools
from sinnix_agent_gateway.config import GatewayConfig
from sinnix_agent_gateway.locators import McpToolLocator
from sinnix_agent_gateway.runtime import ProtocolError, Runtime
from sinnix_agent_gateway.server import create_server
from test_actions_machine import call
from test_mcp_broker import FakeSession, FakeTransport, write_stdio_fixture
from test_snapshot_retrieval import read_resource

BY_NAME = {action.name: action for action in mcp_tools.ACTIONS}


@pytest.mark.parametrize("policy", ["per-call", "stateless"])
def test_typed_server_catalog_preserves_session_policy(tmp_path, monkeypatch, policy):
    rt = runtime(tmp_path, monkeypatch)
    rt.config.mcp_broker_servers["fixture"]["sessionPolicy"] = policy
    result = call(rt, "mcp.servers", {"servers": ["fixture"]}, BY_NAME)
    assert result["data"]["servers"][0]["session_policy"] == policy


def test_offline_owner_keeps_stale_contract_in_typed_catalogs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = runtime(tmp_path, monkeypatch)
    call(rt, "mcp.tools", {}, BY_NAME)

    async def failed(*_args: object) -> dict:
        return {"availability": "unavailable", "reason": "fixture offline"}

    monkeypatch.setattr(rt.mcp_broker, "_probe", failed)
    tools = call(rt, "mcp.tools", {"text": "lookup"}, BY_NAME)["data"]
    assert tools["servers_unavailable"]["fixture"] == "fixture offline"
    assert tools["tools"][0]["schema_stale"] is True
    assert tools["tools"][0]["availability"] == "unavailable"
    servers = call(rt, "mcp.servers", {"servers": ["fixture"]}, BY_NAME)["data"]
    assert servers["servers"][0]["last_successful_probe"]
    assert servers["servers"][0]["schema_complete"] is True


class WriteSession(FakeSession):
    async def list_tools(self, *, params: object | None = None) -> object:
        tools = (await super().list_tools(params=params)).tools
        tools.append(
            SimpleNamespace(
                name="refresh",
                description="Fixture refresh",
                inputSchema={"type": "object"},
                annotations=None,
            )
        )
        return SimpleNamespace(tools=tools, next_cursor=None)

    async def call_tool(self, name, arguments):
        return SimpleNamespace(
            model_dump=lambda **_: {
                "content": [{"type": "text", "text": name}],
                "isError": False,
            }
        )


def runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session=WriteSession,
    max_result_bytes: int = 262_144,
) -> Runtime:
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setattr(
        "sinnix_agent_gateway.mcp_broker.stdio_client", lambda _p, **_k: FakeTransport()
    )
    monkeypatch.setattr("sinnix_agent_gateway.mcp_broker.ClientSession", session)
    cfg = GatewayConfig(
        state_dir=tmp_path / "state",
        projects={},
        max_result_bytes=max_result_bytes,
        mcp_broker_servers={
            "fixture": {
                "description": "Fixture",
                "transport": "stdio",
                "tier": "evidence",
                "brokered": True,
                "command": "fixture-mcp",
                "args": [],
                "env": {},
            },
            "blocked": {
                "description": "Excluded",
                "transport": "stdio",
                "tier": "browser",
                "brokered": False,
                "reason": "preserves browser isolation",
            },
        },
    )
    return Runtime.create(cfg)


def test_locator_forms() -> None:
    assert McpToolLocator(server="a", tool="b").resolve() == (
        "a",
        "b",
        "sinnix://mcp/a/tools/b",
    )
    assert McpToolLocator(ref="sinnix://mcp/a/tools/b").resolve() == (
        "a",
        "b",
        "sinnix://mcp/a/tools/b",
    )
    with pytest.raises(ValueError):
        McpToolLocator(server="a")


def test_servers_tools_call_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = runtime(tmp_path, monkeypatch)
    servers = {
        row["name"]: row
        for row in call(rt, "mcp.servers", {}, BY_NAME)["data"]["servers"]
    }
    assert (
        servers["fixture"]["availability"] == "available"
        and servers["fixture"]["tool_count"] == 2
    ), servers["fixture"]
    assert (
        servers["fixture"]["latency_ms"] is not None
        and servers["fixture"]["last_successful_probe"]
    )
    assert (
        servers["blocked"]["availability"] == "unavailable"
        and servers["blocked"]["brokered"] is False
    )
    unknown = call(rt, "mcp.servers", {"servers": ["nope"]}, BY_NAME)
    assert unknown["error"]["code"] == "not_found"

    tools = call(rt, "mcp.tools", {"text": "lookup"}, BY_NAME)["data"]
    assert [row["ref"] for row in tools["tools"]] == [
        "sinnix://mcp/fixture/tools/lookup"
    ]
    assert (
        tools["tools"][0]["effect"] == "read"
        and "query" in tools["tools"][0]["input_schema"]["properties"]
    )
    assert tools["servers_unavailable"] == {"blocked": "preserves browser isolation"}
    assert (
        call(rt, "mcp.tools", {"effect": "change"}, BY_NAME)["data"]["tools"][0]["name"]
        == "refresh"
    )

    read = call(
        rt,
        "mcp.call",
        {
            "target": {"server": "fixture", "tool": "lookup"},
            "arguments": {"query": "x"},
        },
        BY_NAME,
    )
    assert read["data"]["response"]["content"][0]["text"] == "lookup"
    refused = call(
        rt,
        "mcp.call",
        {"target": {"server": "fixture", "tool": "refresh"}, "arguments": {}},
        BY_NAME,
    )
    assert refused["error"]["code"] == "invalid_request"
    missing = call(
        rt,
        "mcp.call",
        {"target": {"server": "fixture", "tool": "absent"}, "arguments": {}},
        BY_NAME,
    )
    assert missing["error"]["code"] == "not_found"
    write = call(
        rt,
        "mcp.change",
        {
            "target": {"ref": "sinnix://mcp/fixture/tools/refresh"},
            "arguments": {},
            "idempotency_key": "refresh-1",
        },
        BY_NAME,
    )
    assert write["result"]["outcome"] == "ok" and write["data"]["mode"] == "write"


def test_tools_filters_complete_server_catalog_before_page_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class LargeCatalogSession(FakeSession):
        async def list_tools(self, *, params: object | None = None) -> object:
            tools = [
                SimpleNamespace(
                    name=f"tool_{index:04d}",
                    description="Fixture catalog entry " + ("x" * 120),
                    inputSchema={"type": "object", "properties": {}},
                    annotations=SimpleNamespace(read_only_hint=True),
                )
                for index in range(120)
            ]
            return SimpleNamespace(tools=tools, next_cursor=None)

    rt = runtime(tmp_path, monkeypatch, LargeCatalogSession, max_result_bytes=4_096)

    result = call(
        rt,
        "mcp.tools",
        {"server": "fixture", "text": "tool_0119"},
        BY_NAME,
    )

    assert result["data"]["total"] == 1
    assert [row["name"] for row in result["data"]["tools"]] == ["tool_0119"]
    assert result["data"]["truncated"] is False

    # This tool is beyond the bounded catalog's visible prefix.
    server = create_server(rt.config)
    ref = "sinnix://mcp/fixture/tools/tool_0119"
    payload = read_resource(server, ref)
    assert payload["ref"] == ref and payload["kind"] == "mcp_tool"
    assert payload["tool"]["name"] == "tool_0119"
    assert payload["tool"]["availability"] == "available"
    assert payload["tool"]["schema_stale"] is False


def test_tool_resource_probes_one_owner_and_discloses_last_good_schema(
    tmp_path, monkeypatch
):
    rt = runtime(tmp_path, monkeypatch)
    rt.config.mcp_broker_servers["unrelated"] = dict(
        rt.config.mcp_broker_servers["fixture"]
    )
    monkeypatch.setattr(Runtime, "create", classmethod(lambda cls, cfg: rt))
    server = create_server(rt.config)
    probes = []
    probe = rt.mcp_broker._probe

    async def observe(config, name, *args):
        probes.append(name)
        if len(probes) == 1:
            return await probe(config, name, *args)
        return {"availability": "unavailable", "reason": "offline"}

    async def aggregate(**kwargs):
        pytest.fail("a resource lookup must not build the aggregate catalog")

    monkeypatch.setattr(rt.mcp_broker, "catalog", aggregate)
    monkeypatch.setattr(rt.mcp_broker, "_probe", observe)
    ref = "sinnix://mcp/fixture/tools/lookup"
    live = read_resource(server, ref)["tool"]
    stale = read_resource(server, ref)["tool"]
    assert probes == ["fixture", "fixture"]
    assert live["server"] == stale["server"] == "fixture"
    assert (
        live["schema_observed_at"]
        and stale["schema_observed_at"] == live["schema_observed_at"]
    )
    assert stale["schema_stale"] and stale["availability"] == "unavailable"
    assert stale["input_schema"] == live["input_schema"]
    rt.config.mcp_broker_servers["fixture"]["brokered"] = False
    for name in ("missing", "blocked", "fixture"):
        with pytest.raises(ProtocolError) as refused:
            anyio.run(mcp_tools.read_tool, rt, name, "lookup")
        assert refused.value.code == "not_found"
    assert probes == ["fixture", "fixture"]


def test_tools_reports_incomplete_upstream_coverage_for_no_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from test_mcp_broker import RepeatingCursorSession

    rt = runtime(tmp_path, monkeypatch, RepeatingCursorSession)
    result = call(
        rt,
        "mcp.tools",
        {"server": "fixture", "text": "absent"},
        BY_NAME,
    )

    assert result["data"]["tools"] == []
    assert result["data"]["truncated"] is True
    assert "fixture" in result["data"]["coverage_incomplete"]


def test_broker_timeout_is_diagnosable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = runtime(tmp_path, monkeypatch)

    class Hanging(FakeSession):
        async def initialize(self) -> None:
            import asyncio

            raise asyncio.TimeoutError

    monkeypatch.setattr("sinnix_agent_gateway.mcp_broker.ClientSession", Hanging)
    row = {
        r["name"]: r
        for r in call(rt, "mcp.servers", {"servers": ["fixture"]}, BY_NAME)["data"][
            "servers"
        ]
    }["fixture"]
    assert row["failure_class"] == "timeout" and row["last_successful_probe"] is None


def test_breaking_input_schema_refreshes_live_and_persisted_catalogs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    version = 1

    class MigratingSession(FakeSession):
        async def list_tools(self, *, params=None):
            result = await super().list_tools(params=params)
            tool = result.tools[0]
            if version == 2:
                tool.description = "Lookup v2 requires an explicit resource identity"
                tool.inputSchema = {
                    "type": "object",
                    "properties": {"resource_id": {"type": "integer"}},
                    "required": ["resource_id"],
                    "additionalProperties": False,
                }
            return result

    rt = runtime(tmp_path, monkeypatch, session=MigratingSession)
    old = call(rt, "mcp.tools", {}, BY_NAME)["data"]["tools"][0]
    assert "query" in old["input_schema"]["properties"]
    version = 2
    migrated = call(rt, "mcp.tools", {}, BY_NAME)["data"]["tools"][0]
    assert migrated["input_schema"]["required"] == ["resource_id"]
    assert "query" not in migrated["input_schema"]["properties"]
    assert migrated["description"].startswith("Lookup v2")
    assert not migrated["schema_stale"]

    # A second broker reads the same persisted catalog; its offline fallback
    # must contain the new required input, never the pre-migration schema.
    restarted = runtime(tmp_path, monkeypatch, session=MigratingSession)

    async def offline(*_args):
        return {"availability": "unavailable", "reason": "offline fixture"}

    monkeypatch.setattr(restarted.mcp_broker, "_probe", offline)
    retained = call(restarted, "mcp.tools", {}, BY_NAME)["data"]["tools"][0]
    assert retained["schema_stale"]
    assert retained["input_schema"] == migrated["input_schema"]
    restarted.config.mcp_broker_servers["fixture"]["brokered"] = False
    restarted.config.mcp_broker_servers["fixture"]["reason"] = "caller visibility"
    hidden = call(restarted, "mcp.tools", {}, BY_NAME)["data"]
    assert hidden["tools"] == []
    assert hidden["servers_unavailable"]["fixture"] == "caller visibility"


def test_server_catalog_preserves_native_owner_metadata(tmp_path, monkeypatch):
    rt = runtime(tmp_path, monkeypatch)
    original = rt.mcp_broker._catalog_server

    async def catalog(name, row):
        result = await original(name, row)
        return {**result, "owner_extension": {"protocol": "fixture-v2"}}

    monkeypatch.setattr(rt.mcp_broker, "_catalog_server", catalog)
    result = call(rt, "mcp.servers", {"servers": ["fixture"]}, BY_NAME)["data"]
    assert result["servers"][0]["owner_extension"] == {"protocol": "fixture-v2"}
    assert result["servers"][0]["session_policy"] == "per-call"


def test_discovered_query_hit_reads_its_exact_message_over_stdio(tmp_path):
    fixture = write_stdio_fixture(
        tmp_path,
        """import json, sys
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if method == "initialize":
        result = {"protocolVersion": request["params"]["protocolVersion"], "capabilities": {"tools": {}}, "serverInfo": {"name": "polylogue", "version": "fixture"}}
    elif method == "tools/list":
        result = {"tools": [
            {"name": name, "description": name, "inputSchema": {"type": "object", "properties": fields, "required": list(fields)}, "annotations": {"readOnlyHint": read}}
            for name, fields, read in [
                ("query", {"query": {"type": "string"}}, True),
                ("read", {"session": {"type": "string"}, "message": {"type": "string"}}, True),
                ("status", {}, True), ("note_add", {}, False)]]}
    elif method == "tools/call":
        params = request["params"]
        if params["name"] == "query":
            assert params["arguments"] == {"query": "messages where written_by:human hydrus"}
            data = {"rows": [{"id": "fixture:m1", "session": "fixture:s1"}], "next": "owner-cursor"}
        else:
            assert params["name"] == "read"
            assert params["arguments"] == {"session": "fixture:s1", "message": "fixture:m1"}
            data = {"text": "Synthetic hydrus prompt", "message_id": "fixture:m1", "next": None}
        result = {"content": [{"type": "text", "text": json.dumps(data)}], "isError": False}
    else:
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
""",
    )
    runtime = Runtime.create(
        GatewayConfig(
            projects={},
            state_dir=tmp_path / "state",
            mcp_broker_servers={
                "polylogue": {
                    "description": "Fixture archive",
                    "transport": "stdio",
                    "tier": "recall",
                    "brokered": True,
                    "command": sys.executable,
                    "args": [str(fixture)],
                    "env": {},
                }
            },
        )
    )
    catalog = call(
        runtime, "mcp.tools", {"server": "polylogue", "effect": "read"}, BY_NAME
    )
    tools = catalog["data"]["tools"]
    assert {tool["name"] for tool in tools} == {"query", "read", "status"}
    query = next(tool for tool in tools if tool["name"] == "query")
    assert query["input_schema"]["required"] == ["query"]
    result = call(
        runtime,
        "mcp.call",
        {
            "target": {"ref": query["ref"]},
            "arguments": {"query": "messages where written_by:human hydrus"},
        },
        BY_NAME,
    )
    response = result["data"]["response"]
    page = json.loads(response["content"][0]["text"])
    assert page["next"] == "owner-cursor"
    hit = page["rows"][0]
    result = call(
        runtime,
        "mcp.call",
        {
            "target": {"server": "polylogue", "tool": "read"},
            "arguments": {"session": hit["session"], "message": hit["id"]},
        },
        BY_NAME,
    )
    message = json.loads(result["data"]["response"]["content"][0]["text"])
    assert message == {
        "text": "Synthetic hydrus prompt",
        "message_id": hit["id"],
        "next": None,
    }
