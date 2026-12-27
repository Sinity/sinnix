"""Typed machine actions: observe sections and systemd units."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import anyio
import pytest
from mcp.types import CallToolResult
from sinnix_agent_gateway.action import Action
from sinnix_agent_gateway.actions import machine
from sinnix_agent_gateway.config import GatewayConfig
from sinnix_agent_gateway.locators import UnitLocator
from sinnix_agent_gateway.runtime import Runtime
from sinnix_agent_gateway.tooling import build_tool

BY_NAME = {action.name: action for action in machine.ACTIONS}


@pytest.fixture(autouse=True)
def user_bus(monkeypatch) -> None:
    """User-scoped systemctl needs its bus; the hermetic build has none."""
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")


def call(
    runtime: Runtime, name: str, arguments: dict, actions: dict[str, Action] = BY_NAME
) -> dict:
    tool = build_tool(actions[name], runtime)

    async def invoke():
        return await tool.fn(**arguments)

    result = anyio.run(invoke)
    if isinstance(result, CallToolResult):
        assert result.structured_content is not None
        return result.structured_content
    return result


def script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\nimport json, sys\n{body}")
    path.chmod(0o700)
    return path


UNITS = [
    {
        "unit": "alpha.service",
        "load": "loaded",
        "active": "active",
        "sub": "running",
        "description": "Alpha",
    },
    {
        "unit": "beta.service",
        "load": "loaded",
        "active": "failed",
        "sub": "failed",
        "description": "Beta",
    },
    {
        "unit": "gamma.timer",
        "load": "loaded",
        "active": "active",
        "sub": "waiting",
        "description": "Gamma",
    },
]


def fake_systemctl(tmp_path: Path) -> Path:
    return script(
        tmp_path / "systemctl",
        """
argv = sys.argv[1:]
if "list-units" in argv:
    print(json.dumps(%s)); sys.exit(0)
if "show" in argv:
    unit = [a for a in argv if not a.startswith("-") and a not in ("show", "--user", "--system") and a != "-p"][0]
    props = argv[argv.index("-p") + 1 :: 2]
    if unit == "missing.service":
        print("LoadState=not-found\\nActiveState=inactive\\nSubState=dead\\nMainPID=0\\nControlGroup=")
        sys.exit(0)
    values = {"LoadState": "loaded", "ActiveState": "active", "SubState": "running", "MainPID": str(%d), "ControlGroup": "/user.slice/user-1000.slice/user@1000.service/app.slice/" + unit, "Id": unit, "NRestarts": "2"}
    # systemd 262 prints no line at all for a property the unit type lacks.
    process = {"MainPID", "ExecMainStartTimestamp", "NRestarts", "Restart"}
    cgroup = {"ControlGroup", "CPUUsageNSec", "MemoryCurrent", "MemoryPeak", "Slice", "TasksCurrent"}
    absent = {
        "service": {"NextElapseUSecRealtime"},
        "mount": process | {"NextElapseUSecRealtime"},
        "socket": process | {"NextElapseUSecRealtime", "Type"},
        "timer": process | cgroup | {"Type"},
    }[unit.rpartition(".")[2]]
    for p in props:
        if p not in absent:
            print(f"{p}={values.get(p, '')}")
    sys.exit(0)
sys.exit(2)
"""
        % (json.dumps(UNITS), __import__("os").getpid()),
    )


def fake_journalctl(tmp_path: Path) -> Path:
    return script(
        tmp_path / "journalctl",
        """
Path = __import__("pathlib").Path
Path(sys.argv[0] + ".args").write_text(json.dumps(sys.argv[1:]))
rows = [
    {"MESSAGE": "started", "PRIORITY": "6", "__REALTIME_TIMESTAMP": "1700000000000000", "_PID": "42", "SYSLOG_IDENTIFIER": "alpha", "__CURSOR": "c1"},
    {"MESSAGE": [104, 105], "PRIORITY": "3", "__REALTIME_TIMESTAMP": "1700000001000000", "_PID": "42", "_COMM": "alpha", "__CURSOR": "c2"},
]
for row in rows:
    print(json.dumps(row))
""",
    )


def fake_observe(tmp_path: Path) -> Path:
    report = {
        "schema": "sinnix.observe.v1",
        "generated_at": "2026-08-21T00:00:00Z",
        "window": {},
        "live_pressure": {"cpu": {"some": {"avg10": 0.5}}},
        "storage": {"mounts": [{"path": "/realm"}]},
        "systemd_units": UNITS,
        "resource_slices": [{"slice": "agent.slice"}],
        "blocked_tasks": [],
    }
    return script(
        tmp_path / "observe",
        """
report = %s
section = sys.argv[sys.argv.index("--section") + 1]
key = {"units": "systemd_units", "slices": "resource_slices", "blocked_tasks": "blocked_tasks"}.get(section)
if key:
    cursor = int(sys.argv[sys.argv.index("--cursor") + 1]); limit = int(sys.argv[sys.argv.index("--page-limit") + 1])
    rows = report[key]; page = rows[cursor:cursor + limit]
    report[key] = {"total": len(rows), "cursor": cursor, "next_cursor": cursor + len(page) if cursor + len(page) < len(rows) else None, "rows": page}
print(json.dumps(report))
"""
        % json.dumps(report),
    )


def make_runtime(tmp_path: Path) -> Runtime:
    transitions = tmp_path / "transitions.jsonl"
    transitions.write_text(
        '{"unit":"beta.service","to":"failed"}\n{"unit":"alpha.service","to":"active"}\n'
    )
    cfg = GatewayConfig(
        state_dir=tmp_path / "state",
        projects={},
        systemctl_command=str(fake_systemctl(tmp_path)),
        journalctl_command=str(fake_journalctl(tmp_path)),
        observe_command=str(fake_observe(tmp_path)),
        runtime_transitions=transitions,
    )
    return Runtime.create(cfg)


def test_unit_locator_forms() -> None:
    assert UnitLocator(name="alpha").resolve() == (
        "alpha.service",
        "user",
        "sinnix://machine/units/user/alpha.service",
    )
    assert (
        UnitLocator(name="gamma.timer", scope="system").resolve()[2]
        == "sinnix://machine/units/system/gamma.timer"
    )
    assert UnitLocator(ref="sinnix://machine/units/system/x.service").resolve() == (
        "x.service",
        "system",
        "sinnix://machine/units/system/x.service",
    )


def test_escaped_unit_name_survives_every_reference(
    tmp_path: Path, monkeypatch
) -> None:
    from sinnix_agent_gateway.actions.processes import _unit_ref
    from sinnix_agent_gateway.actions.waits import UnitState, _legacy_target
    from sinnix_agent_gateway.refs import SinnixRef

    native = r"home-example-go\x2dbuild.mount"
    monkeypatch.setitem(UNITS[2], "unit", native)
    runtime = make_runtime(tmp_path)
    row = call(runtime, "machine.units.list", {"scope": "system"})["data"]["units"][2]
    ref = row["ref"]
    assert row["unit"] == native
    assert UnitLocator(name=native, scope="system").resolve() == (native, "system", ref)
    assert UnitLocator(ref=ref).resolve() == (native, "system", ref)
    assert _unit_ref(native, "/system.slice/example") == ref
    waited = UnitState(manager="system", unit=native, state="active")
    assert _legacy_target(runtime, waited)[0] == ref

    manager, segment = SinnixRef.parse(ref).segments[-2:]
    view = runtime._unit_view({"manager": manager, "unit": segment})
    assert view["unit"] == native and view["present"]
    target = {"target": {"ref": ref}}
    assert call(runtime, "machine.units.get", target)["data"]["unit"] == native
    assert call(runtime, "machine.units.logs", target)["data"]["entries"]


def test_units_list_get_logs(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    listing = call(
        runtime, "machine.units.list", {"scope": "user", "pattern": "*.service"}
    )["data"]
    assert [row["unit"] for row in listing["units"]] == [
        "alpha.service",
        "beta.service",
    ]
    assert listing["units"][0]["ref"] == "sinnix://machine/units/user/alpha.service"

    detail = call(runtime, "machine.units.get", {"target": {"name": "alpha"}})["data"]
    assert detail["active"] == "running" or detail["active"] == "active"
    assert detail["main_pid"] == __import__("os").getpid()
    assert detail["process_ref"].startswith("sinnix://processes/")
    assert detail["properties"]["NRestarts"] == "2"

    for name in ("tmp.mount", "dbus.socket", "gamma.timer"):
        unit = call(runtime, "machine.units.get", {"target": {"name": name}})["data"]
        assert unit["active"] == "active"
        assert unit["main_pid"] is None
        assert "MainPID" not in unit["properties"]
        assert (unit["control_group"] is None) == name.endswith(".timer")

    missing = call(runtime, "machine.units.get", {"target": {"name": "missing"}})
    assert missing["error"]["code"] == "not_found"

    logs = call(
        runtime,
        "machine.units.logs",
        {"target": {"name": "alpha"}, "lines": 5, "since": "-1h", "priority": "err"},
    )["data"]
    assert [entry["message"] for entry in logs["entries"]] == ["started", "hi"]
    assert logs["entries"][0]["at"].startswith("2023-11-14T22:13:20")
    assert logs["entries"][1]["identifier"] == "alpha"
    args = json.loads((tmp_path / "journalctl.args").read_text())
    assert args[:6] == ["--user", "-o", "json", "--no-pager", "-u", "alpha.service"]
    assert "--since" in args and "-p" in args


def test_query_sections(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    units = call(
        runtime, "machine.query", {"operation": "units", "cursor": 1, "limit": 1}
    )["data"]
    assert units["available"] and units["total"] == 3 and units["next_cursor"] == 2
    assert units["rows"][0]["unit"] == "beta.service"


def test_snapshot_composes_sections_with_availability(tmp_path: Path) -> None:
    runtime = make_runtime(tmp_path)
    data = call(runtime, "machine.snapshot", {})["data"]
    assert data["load"]["available"] and "1m" in data["load"]["data"]
    assert data["memory"]["data"]["bytes"]["MemTotal"] > 0
    assert data["pressure"]["data"] == {"cpu": {"some": {"avg10": 0.5}}}
    assert data["disks"]["data"] == {"mounts": [{"path": "/realm"}]}
    assert [row["unit"] for row in data["units"]["data"]["notable"]] == ["beta.service"]
    assert data["gpu"]["available"] is False and data["network"]["available"] is False
    assert data["incidents"]["data"][-1] == {"unit": "alpha.service", "to": "active"}


def _env_recording_systemctl(tmp_path: Path) -> Path:
    return script(
        tmp_path / "systemctl",
        """
import os
Path = __import__("pathlib").Path
Path(sys.argv[0] + ".env").write_text(json.dumps(dict(os.environ)))
print(json.dumps(%s))
"""
        % json.dumps(UNITS),
    )


def test_user_scoped_systemctl_receives_the_user_bus(
    tmp_path: Path, monkeypatch
) -> None:
    """--user cannot reach the user manager without its bus in the environment."""
    runtime = make_runtime(tmp_path)
    recorder = _env_recording_systemctl(tmp_path)

    call(runtime, "machine.units.list", {"scope": "user"})
    delivered = json.loads(Path(str(recorder) + ".env").read_text())
    assert delivered["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"
    assert delivered["XDG_RUNTIME_DIR"] == "/run/user/1000"

    call(runtime, "machine.units.list", {"scope": "system"})
    system_env = json.loads(Path(str(recorder) + ".env").read_text())
    assert "DBUS_SESSION_BUS_ADDRESS" not in system_env


def test_missing_user_bus_is_reported_as_environment_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    runtime = make_runtime(tmp_path)
    failure = call(runtime, "machine.units.list", {"scope": "user"})
    assert failure["error"]["code"] == "unavailable"
    assert "DBUS_SESSION_BUS_ADDRESS" in json.dumps(failure["error"])


def test_unit_wait_asks_the_named_manager_and_keeps_absence_distinct(
    tmp_path: Path,
) -> None:
    """A unit outside any inventory page is still found; a failed read is not absence."""
    from sinnix_agent_gateway.actions import waits

    runtime = make_runtime(tmp_path)
    by_name = {action.name: action for action in waits.ACTIONS}

    def wait(unit: str, state: str) -> dict:
        return call(
            runtime,
            "wait.for",
            {
                "condition": {
                    "kind": "unit_state",
                    "unit": unit,
                    "manager": "user",
                    "state": state,
                },
                "timeout_seconds": 1,
                "poll_seconds": 0.05,
            },
            by_name,
        )

    # pueued.service is not among the observer's units; systemctl knows it.
    running = wait("pueued.service", "active")["data"]
    assert running["outcome"] == "satisfied", running
    assert running["evidence"]["unit"]["present"] is True

    absent = wait("missing.service", "active")["data"]
    assert absent["outcome"] == "timeout"
    assert absent["evidence"]["unit"]["present"] is False
    assert absent["evidence"]["unit"]["load"] == "not-found"

    runtime.config = __import__("dataclasses").replace(
        runtime.config,
        systemctl_command=str(script(tmp_path / "broken-systemctl", "sys.exit(1)\n")),
    )
    failed = wait("pueued.service", "active")
    assert failed["error"]["code"] == "unavailable", failed
