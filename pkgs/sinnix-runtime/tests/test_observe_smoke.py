"""Per-module smoke tests: imports + one happy-path call per module."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess

import pytest
from sinnix_lib.process import Result
from sinnix_runtime.observe import cli, joins, render, runtime_inventory, util
from sinnix_runtime.observe.sources import (
    agent_gateway,
    below,
    chrome,
    pressure,
    proc,
    storage,
    systemd,
)


def test_util_happy_path() -> None:
    assert util.float_or_zero("1.5") == 1.5
    assert util.float_or_zero(None) == 0.0
    assert util.words("a b  c") == ["a", "b", "c"]
    assert util.words(None) == []
    assert util.parse_counts('{"a": 1}') == {"a": 1}
    assert util.parse_counts(None) == {}
    assert util.split_props("A=1\nB=2") == {"A": "1", "B": "2"}


def test_proc_parsers_handle_missing(tmp_path) -> None:
    missing = tmp_path / "missing"
    assert proc.parse_proc_io(missing) == {}
    assert proc.parse_proc_status(missing) == {}
    assert proc.parse_proc_cgroup(missing) is None

    io_file = tmp_path / "io"
    io_file.write_text("rchar: 1\nwchar: 2\n")
    assert proc.parse_proc_io(io_file) == {"rchar": 1, "wchar": 2}

    status_file = tmp_path / "status"
    status_file.write_text("State:\tR\nPid:\t1\n")
    assert proc.parse_proc_status(status_file)["State"] == "R"

    cgroup_file = tmp_path / "cgroup"
    cgroup_file.write_text("0::/user.slice/test\n")
    assert proc.parse_proc_cgroup(cgroup_file) == "/user.slice/test"


def test_pressure_offline_returns_marker() -> None:
    assert pressure.collect_pressure(offline=True) == {"offline": True}
    assert pressure.collect_blocked_tasks(offline=True) == []
    parsed = pressure.parse_psi("/nonexistent/psi/path")
    assert parsed == {"raw": ""}


def test_blocked_process_rows_distinguish_pipe_wait_from_unknown_d_state(
    monkeypatch,
) -> None:
    class PsResult:
        stdout = (
            "STAT PID PPID ELAPSED %CPU %MEM RSS WCHAN COMMAND\n"
            "DN 10 1 600 0.0 0.1 1000 anon_pipe_read capture-stream capture-stream\n"
            "D 11 1 30 1.0 0.2 2000 wait_on_page_bit worker worker\n"
            "S 12 1 900 0.0 0.1 1000 anon_pipe_read idle-reader idle-reader\n"
        )

    monkeypatch.setattr(pressure, "run", lambda *args, **kwargs: PsResult())

    rows = pressure.collect_blocked_tasks(offline=False)

    assert [(row["pid"], row["wait_kind"]) for row in rows] == [
        (10, "pipe_read"),
        (11, "unclassified_d_state"),
    ]
    assert rows[0]["stat"] == "DN"
    assert rows[0]["wchan"] == "anon_pipe_read"


def test_pressure_rendering_does_not_claim_d_state_proves_storage_blockage() -> None:
    report = {
        "generated_at": "fixture",
        "window": {"since": "fixture"},
        "blocked_tasks": [
            {
                "stat": "DN",
                "wait_kind": "pipe_read",
                "pid": 10,
                "ppid": 1,
                "elapsed_secs": 600,
                "cpu_pct": 0.0,
                "rss_kb": 1000,
                "wchan": "anon_pipe_read",
                "cmdline": "capture-stream",
            }
        ],
        "storage": {},
    }

    rendered = render.render_human(report)

    assert "uninterruptible process waits (D state)" in rendered
    assert "clues, not proof of storage blockage" in rendered
    assert "pipe_read" in rendered


def test_systemd_offline_returns_empty() -> None:
    assert systemd.collect_systemd_units(offline=True) == []
    assert systemd.collect_resource_slices(offline=True) == []
    assert systemd.collect_runtime_inventory(offline=True) == {"offline": True}
    row = systemd.unit_row("x.service", "system", {"ActiveState": "active"})
    assert row["unit"] == "x.service"
    assert row["active_state"] == "active"


@pytest.mark.parametrize("collect", ["units", "slices"])
def test_an_unanswering_manager_leaves_its_units_unknown(monkeypatch, collect) -> None:
    def show(units, *, user, properties, timeout):
        if user:
            raise subprocess.TimeoutExpired("systemctl", timeout)
        # The system manager answers for one of its two units.
        return {units[0]: {"Id": units[0], "LoadState": "loaded"}}

    monkeypatch.setattr(systemd, "show_units", show)
    names = {"system": ["b.unit", "a.unit"], "user": ["noctalia.service"]}
    monkeypatch.setattr(systemd, "managed_units", names.get)
    monkeypatch.setattr(
        systemd,
        "observed_slices",
        lambda: [(manager, unit) for manager, units in names.items() for unit in units],
    )
    monkeypatch.setattr(systemd, "collect_noctalia_health", lambda: {"status": "x"})
    collector = {
        "units": systemd.collect_systemd_units,
        "slices": systemd.collect_resource_slices,
    }[collect]
    assert [
        (row["manager"], row["unit"], row["load_state"], row["health"])
        for row in collector(offline=False)
    ] == [
        ("system", "b.unit", "loaded", None),
        ("system", "a.unit", "unknown", None),
        ("user", "noctalia.service", "unknown", {"status": "x"}),
    ]


def test_systemd_collectors_batch_each_manager(monkeypatch) -> None:
    calls = []

    def show(units, *, user, properties, timeout):
        calls.append((tuple(units), user, tuple(properties), timeout))
        return {
            unit: {
                "Id": unit,
                "LoadState": "not-found" if unit == "gone.service" else "loaded",
            }
            for unit in units
        }

    monkeypatch.setattr(systemd, "show_units", show)
    monkeypatch.setattr(
        systemd,
        "managed_units",
        lambda manager: [f"{manager}.service", "gone.service"],
    )
    monkeypatch.setattr(
        systemd,
        "observed_slices",
        lambda: [("system", "system.slice"), ("user", "user.slice")],
    )

    units = systemd.collect_systemd_units(offline=False)
    slices = systemd.collect_resource_slices(offline=False)

    assert {(row["manager"], row["unit"]) for row in units} == {
        ("system", "system.service"),
        ("user", "user.service"),
    }
    assert {(row["manager"], row["unit"]) for row in slices} == {
        ("system", "system.slice"),
        ("user", "user.slice"),
    }
    assert [(units, user) for units, user, _properties, _timeout in calls] == [
        (("system.service", "gone.service"), False),
        (("user.service", "gone.service"), True),
        (("system.slice",), False),
        (("user.slice",), True),
    ]
    assert all(
        properties == systemd.UNIT_PROPERTIES and timeout == 3
        for _, _, properties, timeout in calls
    )


def test_noctalia_health_fixture(monkeypatch) -> None:
    validated = Result(("noctalia",), 0, "Config is valid", "")
    monkeypatch.setattr(systemd, "run", lambda *_args, **_kwargs: validated)
    health = systemd.collect_noctalia_health()
    assert health == {
        "status": "healthy",
        "config_warning_count": 0,
        "plugin_compatibility": "compatible",
    }
    row = systemd.unit_row(
        "noctalia.service",
        "user",
        {"ActiveState": "active", "MemorySwapCurrent": "7", "NRestarts": "2"},
    )
    assert row["policy"]["memory_swap_current"] == "7"
    assert row["policy"]["restart_count"] == "2"
    assert row["health"]["plugin_compatibility"] == "compatible"


def test_runtime_inventory_missing_is_explicitly_unavailable(monkeypatch) -> None:
    monkeypatch.setenv("SINNIX_RUNTIME_INVENTORY_FILE", "/does/not/exist")
    inventory = runtime_inventory.load_inventory()
    assert inventory == {
        "available": False,
        "reason": "runtime inventory missing",
    }
    assert runtime_inventory.observed_slices() == []


def test_runtime_inventory_malformed_is_explicitly_unavailable(
    monkeypatch, tmp_path
) -> None:
    inventory_path = tmp_path / "runtime-inventory.json"
    inventory_path.write_text("{")
    monkeypatch.setenv("SINNIX_RUNTIME_INVENTORY_FILE", str(inventory_path))
    assert runtime_inventory.load_inventory() == {
        "available": False,
        "reason": "runtime inventory malformed",
    }


def test_storage_offline_returns_marker() -> None:
    out = storage.collect_storage(offline=True)
    assert out == {"offline": True, "mounts": [], "discard_queues": []}


def test_chrome_offline_returns_marker() -> None:
    out = chrome.collect_chrome_io(offline=True, below={}, limit=10)
    assert out["offline"] is True
    assert out["available"] is False
    assert chrome.is_chrome_process("chrome", "google-chrome --foo") is True
    assert chrome.is_chrome_process("bash", "echo hi") is False


def test_below_offline_reports_gap() -> None:
    out = below.collect_below("10 min ago", "10 min", 10, offline=True)
    assert out["gaps"] == ["below.history.unavailable_offline"]
    assert below.parse_below_tsv("a\tb\nc\td\n") == [["a", "b"], ["c", "d"]]


def test_joins_classifiers() -> None:
    assert joins.project_for_unit("sinex-nats.service") == "sinex"
    assert joins.project_for_unit("polylogue-live.service") == "polylogue"
    assert joins.project_for_unit("btrbk.service") == "backup"
    assert joins.project_for_unit("unknown.service") is None
    assert joins.project_for_text("running xtask check") == "sinex"
    matched = joins.match_below(
        "polylogue-live.service",
        "/polylogue",
        {"cgroup_peaks": [{"cgroup": "/polylogue/x"}], "process_peaks": []},
    )
    assert matched["cgroup_peaks"]


def test_workload_rows_keep_unit_and_cgroup_placement() -> None:
    cgroup = "/user.slice/desktop.slice/desktop-shell.slice/shell.service"
    unit = systemd.unit_row(
        "shell.service",
        "user",
        {
            "ControlGroup": cgroup,
            "Slice": "desktop-shell.slice",
            "TimeoutStopUSec": "10s",
        },
    )
    managed, child, other, missing = joins.build_workload_rows(
        systemd_units=[unit],
        polylogue={"available": False},
        below={
            "process_peaks": [
                {"pid": 1, "cgroup": f"{cgroup}/child.scope"},
                {"pid": 2, "cgroup": "/system.slice/other-shell.service"},
                {"pid": 3},
            ]
        },
    )
    assert managed["unit_scope"] == "user"
    assert managed["metrics"]["policy"]["timeout_stop"] == "10s"
    assert managed["slice"] == child["slice"] == "desktop-shell.slice"
    assert child["unit"] == "shell.service"
    assert child["cgroup"] == f"{cgroup}/child.scope"
    assert other["unit"] == "other-shell.service" and other["slice"] == "system.slice"
    assert missing["unit"] is None and missing["slice"] is None
    assert missing["gaps"] == ["below.process.lacks_cgroup"]


def test_render_human_minimal() -> None:
    report = {
        "schema": "sinnix-observe-v1",
        "generated_at": "2026-05-19T00:00:00+00:00",
        "window": {"since": "10 min ago", "duration": "10 min"},
        "live_pressure": {"cpu": {"raw": ""}, "memory": {"raw": ""}, "io": {"raw": ""}},
        "blocked_tasks": [],
        "storage": {
            "mounts": [],
            "discard_queues": [],
            "fstrim_timer": {},
            "fstrim_service": {},
        },
        "systemd_units": [],
        "resource_slices": [],
        "chrome_io": {},
        "polylogue_status": {"unit": "polylogue-live.service", "available": False},
        "below": {"cgroup_peaks": [], "process_peaks": []},
        "workload_rows": [],
        "gaps_summary": {},
    }
    out = render.render_human(report)
    assert "live pressure" in out
    assert "below hint" in out


def test_cli_parse_args_defaults() -> None:
    args = cli.parse_args([])
    assert args.format == "human"
    assert args.offline is False
    args = cli.parse_args(["--offline", "--format", "json", "--limit", "3"])
    assert args.offline is True
    assert args.format == "json"
    assert args.limit == 3


def test_cli_section_collects_only_its_requested_owner(monkeypatch) -> None:
    args = argparse.Namespace(
        offline=True,
        limit=2,
        since="10 min ago",
        duration="10 min",
        format="json",
        section="pressure",
    )
    calls = []
    monkeypatch.setattr(
        cli,
        "collect_pressure",
        lambda offline: calls.append(("pressure", offline)) or {"available": True},
    )
    monkeypatch.setattr(
        cli,
        "collect_storage",
        lambda _offline: pytest.fail("unrequested storage collector ran"),
    )

    report = cli.collect_report(args)

    assert calls == [("pressure", True)]
    assert report["live_pressure"] == {"available": True}
    assert set(report) == {"schema", "generated_at", "window", "live_pressure"}


def test_cli_section_pages_rows_at_the_owner(monkeypatch) -> None:
    args = argparse.Namespace(
        offline=True,
        limit=20,
        since="10 min ago",
        duration="10 min",
        format="json",
        section="units",
        cursor=1,
        page_limit=2,
    )
    monkeypatch.setattr(
        cli,
        "collect_systemd_units",
        lambda _offline: [{"unit": f"fixture-{index}.service"} for index in range(4)],
    )

    report = cli.collect_report(args)

    assert report["systemd_units"] == {
        "total": 4,
        "cursor": 1,
        "next_cursor": 3,
        "rows": [
            {"unit": "fixture-1.service"},
            {"unit": "fixture-2.service"},
        ],
    }


def test_cli_collect_report_offline() -> None:
    args = argparse.Namespace(
        offline=True, limit=2, since="10 min ago", duration="10 min", format="json"
    )
    report = cli.collect_report(args)
    assert report["agent_gateway"]["schema"] == "sinnix-observe-agentctl-v2"
    assert report["schema"] == "sinnix-observe-v1"
    assert report["live_pressure"] == {"offline": True}
    assert isinstance(report["workload_rows"], list)
    assert "gaps_summary" in report


def test_agent_gateway_reads_the_bounded_agentctl_projection(monkeypatch) -> None:
    monkeypatch.setattr(
        agent_gateway,
        "_snapshot",
        lambda limit: {
            "schema": "sinnix.agentctl.job-snapshot.v1",
            "groups": {"agent": {"running": 1}},
            "jobs": [
                {
                    "task_id": 7,
                    "label": "sinnix:worker:run",
                    "project": "sinnix",
                    "kind": "attested-agent",
                    "phase": "running",
                    "group": "agent",
                }
            ],
            "omitted": {"total": 1, "active": 0, "terminal": 1},
            "coverage": {"active": {"total": 1, "returned": 1}},
        },
    )
    out = agent_gateway.collect_agent_gateway()
    assert out["schema"] == "sinnix-observe-agentctl-v2"
    assert out["available"] is True
    assert out["groups"]["agent"]["running"] == 1
    assert out["jobs"][0]["task_id"] == 7
    assert out["omitted"]["terminal"] == 1


def test_agent_gateway_keeps_owner_failure_visible(monkeypatch) -> None:
    monkeypatch.setattr(
        agent_gateway,
        "_snapshot",
        lambda _limit: (_ for _ in ()).throw(RuntimeError("socket unavailable")),
    )
    out = agent_gateway.collect_agent_gateway()
    assert out["available"] is False
    assert out["jobs"] == []
    assert out["error"] == "socket unavailable"


def test_human_render_reports_owner_queue_omissions() -> None:
    rendered = render.render_human(
        {
            "generated_at": "2026-09-12T00:00:00Z",
            "window": {"since": "10 min ago"},
            "agent_gateway": {
                "available": True,
                "jobs": [
                    {
                        "task_id": 7,
                        "label": "sinnix:worker",
                        "phase": "running",
                        "group": "agent",
                    }
                ],
                "omitted": {"total": 50},
                "error": None,
            },
        }
    )
    assert "jobs=1 omitted=50" in rendered
    assert "7 sinnix:worker running group=agent" in rendered


def test_gateway_rows_use_agentctl_snapshot_fields() -> None:
    rows = joins.build_gateway_rows(
        {
            "jobs": [
                {
                    "task_id": 7,
                    "label": "sinnix:worker:run",
                    "project": "sinnix",
                    "kind": "attested-agent",
                    "phase": "running",
                    "group": "agent",
                }
            ],
            "available": True,
        },
        {},
    )
    assert rows[0]["source"] == "agentctl"
    assert rows[0]["project"] == "sinnix"
    assert rows[0]["metrics"]["group"] == "agent"


def test_gateway_failure_surfaces_as_a_gap_category() -> None:
    rows = joins.build_gateway_rows(
        {
            "jobs": [{"task_id": "j", "phase": "running"}],
            "available": False,
        },
        {},
    )
    assert rows[0]["gaps"] == ["agentctl.unavailable"]


def test_report_header_stamps_one_utc_grammar_through_the_shared_helper(
    monkeypatch,
) -> None:
    args = argparse.Namespace(since="10 min ago", duration="10 min")
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z",
        cli._report_header(args)["generated_at"],
    )

    monkeypatch.setattr(cli, "utc_ts", lambda: "SENTINEL-UTC-TS")
    assert cli._report_header(args)["generated_at"] == "SENTINEL-UTC-TS"


def test_below_live_path_returns_the_report_dict(monkeypatch) -> None:
    """The live path must not lose the report to the subprocess result.
    Mutation: assigning `run(...)` to `result` fails this with TypeError."""
    from sinnix_runtime.observe.sources import below as below_module

    class Dump:
        ok = True
        stdout = "2026-09-06 00:00:00\tname\t/sys/fs/cgroup/x.slice\t1\t2\t3\t4\t5\n"

    monkeypatch.delenv("SINNIX_OBSERVE_BELOW_CGROUP_TSV", raising=False)
    monkeypatch.delenv("SINNIX_OBSERVE_BELOW_PROCESS_TSV", raising=False)
    monkeypatch.setattr(below_module, "run", lambda *a, **k: Dump())
    out = below_module.collect_below("10 min ago", "10 min", 10, offline=False)
    assert out["available"] is True
    assert out["cgroup_peaks"][0]["cgroup"] == "/sys/fs/cgroup/x.slice"


def test_current_profile_never_fans_out_expensive_collectors(monkeypatch):
    for name in (
        "collect_below",
        "collect_system_generation",
        "collect_chrome_io",
        "collect_storage",
        "collect_blocked_tasks",
        "collect_systemd_units",
        "collect_resource_slices",
        "collect_polylogue_status",
        "collect_agent_gateway",
    ):
        monkeypatch.setattr(
            cli, name, lambda *a, **k: pytest.fail("expensive background collector")
        )
    monkeypatch.setattr(cli, "collect_pressure", lambda _: {"memory": 5})
    monkeypatch.setattr(
        cli,
        "collect_current_units",
        lambda _: (_ for _ in ()).throw(RuntimeError("manager down")),
    )
    monkeypatch.setattr(cli, "collect_runtime_inventory", lambda _: {"units": {}})
    report = cli.collect_report(
        cli.parse_args(["--format", "json", "--section", "current"])
    )
    assert report["live_pressure"] == {"memory": 5}
    assert report["sections"]["live_pressure"]["available"] is True
    assert report["sections"]["systemd_units"]["available"] is False
    assert report["runtime_inventory"] == {"units": {}}


def test_storage_includes_declared_mounts_without_duplicate_or_empty_paths(
    tmp_path, monkeypatch
):
    inventory = tmp_path / "runtime.json"
    inventory.write_text(
        json.dumps(
            {
                "mounts": [
                    {"path": "/fixture-backup"},
                    {"path": "/fixture-media"},
                    {"path": "/realm"},
                    {"path": ""},
                    {"path": None},
                    "invalid",
                ]
            }
        )
    )
    monkeypatch.setenv("SINNIX_RUNTIME_INVENTORY_FILE", str(inventory))
    monkeypatch.setenv("SINNIX_OBSERVE_IOSTAT", "0")
    monkeypatch.setattr(storage, "polylogue_archive", lambda: {})
    monkeypatch.setattr(storage.glob, "glob", lambda pattern: [])
    monkeypatch.setattr(storage, "systemctl_show", lambda unit: {})
    probed = []

    def findmnt(argv, **kwargs):
        assert argv[0] == "findmnt"
        path = argv[2]
        probed.append(path)
        return Result(
            tuple(argv),
            0,
            json.dumps(
                {
                    "filesystems": [
                        {
                            "target": path,
                            "source": "/dev/fixture",
                            "fstype": "btrfs",
                            "options": "rw",
                        }
                    ]
                }
            ),
            "",
        )

    monkeypatch.setattr(storage, "run", findmnt)
    result = storage.collect_storage(offline=False)
    paths = [row["path"] for row in result["mounts"]]
    assert "/fixture-backup" in paths
    assert "/fixture-media" in paths
    assert paths.count("/realm") == 1
    assert "" not in probed
    assert paths == probed


def test_storage_selects_visible_mount_above_automount(monkeypatch):
    monkeypatch.setenv("SINNIX_OBSERVE_IOSTAT", "0")
    monkeypatch.setattr(storage, "polylogue_archive", lambda: {})
    monkeypatch.setattr(storage, "monitored_mount_paths", lambda: ["/fixture-disk"])
    monkeypatch.setattr(storage.glob, "glob", lambda pattern: [])
    monkeypatch.setattr(storage, "systemctl_show", lambda unit: {})

    def findmnt(argv, **kwargs):
        path = argv[2]
        visible = {
            "target": path,
            "source": "/dev/fixture",
            "fstype": "btrfs",
            "options": "rw,noatime",
        }
        if "-d" in argv and argv[argv.index("-d") + 1] == "backward" and "-f" in argv:
            entries = [visible]
        else:
            entries = [
                {
                    "target": path,
                    "source": "systemd-1",
                    "fstype": "autofs",
                    "options": "rw",
                },
                visible,
            ]
        output = json.dumps({"filesystems": entries})
        return Result(tuple(argv), 0, output, "")

    monkeypatch.setattr(storage, "run", findmnt)
    result = storage.collect_storage(offline=False)
    mount = next(row for row in result["mounts"] if row["path"] == "/fixture-disk")
    assert mount["source"] == "/dev/fixture"
    assert mount["fstype"] == "btrfs"
    assert mount["options"] == "rw,noatime"


def test_runtime_inventory_invalid_utf8_is_explicitly_unavailable(
    tmp_path, monkeypatch
):
    inventory = tmp_path / "runtime.json"
    inventory.write_bytes(b'{"mounts": []}\xff')
    monkeypatch.setenv("SINNIX_RUNTIME_INVENTORY_FILE", str(inventory))
    assert runtime_inventory.load_inventory() == {
        "available": False,
        "reason": "runtime inventory malformed",
    }
    assert runtime_inventory.monitored_mount_paths() == []


def test_storage_mount_json_preserves_spaces_and_provider_failures(monkeypatch):
    monkeypatch.setenv("SINNIX_OBSERVE_IOSTAT", "0")
    monkeypatch.setattr(storage, "polylogue_archive", lambda: {})
    monkeypatch.setattr(
        storage, "monitored_mount_paths", lambda: ["/fixture with space"]
    )
    monkeypatch.setattr(storage.glob, "glob", lambda pattern: [])
    monkeypatch.setattr(storage, "systemctl_show", lambda unit: {})
    expected = {
        "target": "/fixture with space",
        "source": "/dev/fixture[/source with space]",
        "fstype": "btrfs",
        "options": "rw,noatime",
    }

    def findmnt_printing(text):
        def findmnt(argv, **kwargs):
            return Result(tuple(argv), 0, text, "")

        return findmnt

    output = json.dumps({"filesystems": [expected]})
    monkeypatch.setattr(storage, "run", findmnt_printing(output))
    result = storage.collect_storage(offline=False)
    mount = next(
        row for row in result["mounts"] if row["path"] == "/fixture with space"
    )
    assert mount == {"path": "/fixture with space", **expected}
    for output in ("{", "[]", '{"filesystems": []}', '{"filesystems": [null]}'):
        monkeypatch.setattr(storage, "run", findmnt_printing(output))
        result = storage.collect_storage(offline=False)
        mount = next(
            row for row in result["mounts"] if row["path"] == "/fixture with space"
        )
        assert mount == {"path": "/fixture with space", "unresolved": True}


def test_chrome_partial_counters_preserve_unknown_and_measured_subtotals():
    processes = [
        {"cgroup": "group", "rss_kb": 1024, "io": {"read_bytes": 0, "write_bytes": 0}},
        {"cgroup": "group", "rss_kb": None, "io": {"write_bytes": 0}},
    ]
    row = chrome.group_process_counters(processes)[0]
    assert row["rss_kb"] is None
    assert row["read_bytes"] is None
    assert row["write_bytes"] == 0
    assert row["counter_coverage"]["rss_kb"] == {
        "measured": 1,
        "missing": 1,
        "measured_sum": 1024,
    }
    assert row["counter_coverage"]["read_bytes"] == {
        "measured": 1,
        "missing": 1,
        "measured_sum": 0,
    }
    assert chrome.is_chrome_process("chrome", "")


def test_chrome_complete_counters_preserve_totals():
    row = chrome.group_process_counters(
        [
            {
                "cgroup": "group",
                "rss_kb": 10,
                "io": {"read_bytes": 20, "write_bytes": 30},
            },
            {
                "cgroup": "group",
                "rss_kb": 40,
                "io": {"read_bytes": 50, "write_bytes": 60},
            },
        ]
    )[0]
    assert (row["rss_kb"], row["read_bytes"], row["write_bytes"]) == (50, 70, 90)
    assert row["counter_coverage"]["read_bytes"]["missing"] == 0


def test_chrome_render_distinguishes_unknown_from_measured_zero():
    process = {
        "pid": 1,
        "cgroup": "group",
        "comm": "chrome",
        "rss_kb": None,
        "io": {"write_bytes": 0},
    }
    report = {
        "generated_at": "synthetic",
        "window": {"since": "synthetic"},
        "chrome_io": {
            "available": True,
            "by_cgroup": chrome.group_process_counters([process]),
            "processes": [process],
        },
    }
    text = render.render_human(report)
    assert "rss_MiB=unknown read_MiB=unknown write_MiB=0.0" in text


def test_chrome_collector_retains_counter_gaps_before_process_limit(
    tmp_path, monkeypatch
):
    for pid in ("1", "2"):
        directory = tmp_path / pid
        directory.mkdir()
        (directory / "comm").write_text("chrome\n")
        (directory / "cgroup").write_text("0::/group\n")
    (tmp_path / "1/status").write_text("VmRSS: 1024 kB\n")
    (tmp_path / "1/io").write_text("read_bytes: 1024\nwrite_bytes: 0\n")
    # The second process remains identifiable when cmdline/status/io are unreadable.
    monkeypatch.setattr(chrome, "chrome_profile_candidates", lambda: [])
    monkeypatch.setattr(
        chrome, "Path", lambda path: tmp_path if path == "/proc" else None
    )
    result = chrome.collect_chrome_io(False, {}, 1)
    assert len(result["processes"]) == 1
    group = result["by_cgroup"][0]
    assert group["processes"] == 2
    assert group["read_bytes"] is None
    assert group["counter_coverage"]["read_bytes"] == {
        "measured": 1,
        "missing": 1,
        "measured_sum": 1024,
    }


def test_missing_peak_counters_render_unknown_instead_of_crashing():
    peak = {"max_rw_bps": None, "max_rss_bytes": None, "max_cpu_pct": None}
    report = {
        "generated_at": "synthetic",
        "window": {"since": "synthetic"},
        "chrome_io": {"available": True, "below_process_peaks": [peak]},
        "below": {"process_peaks": [peak]},
    }
    text = render.render_human(report)
    assert "rw_Bps=unknown rss_MiB=unknown" in text
    assert "cpu=unknown" in text


@pytest.mark.parametrize(
    "failure,status",
    [
        (PermissionError("synthetic denial"), "denied"),
        (OSError("synthetic lookup error"), "inaccessible"),
    ],
)
def test_chrome_path_lookup_failure_is_unknown_not_missing(
    tmp_path, monkeypatch, failure, status
):
    path = tmp_path / "profile"
    original = type(path).lstat

    def observed(self, *args, **kwargs):
        if self == path:
            raise failure
        return original(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "lstat", observed)
    row = chrome.chrome_path_row(path)
    assert row["exists"] is None
    assert row["status"] == status
    assert "du_bytes" not in row


def test_chrome_collection_retains_unavailable_profiles_and_text_diagnosis(
    tmp_path, monkeypatch
):
    path = tmp_path / "profile"
    row = {
        "path": str(path),
        "exists": None,
        "status": "denied",
        "error": "synthetic denial",
    }
    monkeypatch.setattr(chrome, "chrome_profile_candidates", lambda: [path])
    monkeypatch.setattr(chrome, "chrome_path_row", lambda *args, **kwargs: dict(row))
    monkeypatch.setattr(chrome.Path, "glob", lambda *args, **kwargs: [])
    result = chrome.collect_chrome_io(False, {}, 1)
    assert not result["available"]
    assert result["profiles"][0]["status"] == "denied"
    assert result["gaps"] == ["chrome_io.profile_unavailable"]
    text = render.render_human(
        {
            "generated_at": "synthetic",
            "window": {"since": "synthetic"},
            "chrome_io": result,
        }
    )
    assert "status=denied" in text and "synthetic denial" in text


def test_chrome_profile_file_is_explicitly_wrong_type(tmp_path, monkeypatch):
    path = tmp_path / "profile"
    path.write_text("neutral")
    monkeypatch.setattr(chrome, "chrome_profile_candidates", lambda: [path])
    monkeypatch.setattr(chrome, "find_mount_for_path", lambda path: {})
    monkeypatch.setattr(chrome.Path, "glob", lambda *args, **kwargs: [])
    result = chrome.collect_chrome_io(False, {}, 1)
    assert not result["available"]
    assert result["profiles"][0]["status"] == "wrong-type"


def test_chrome_dangling_profile_link_is_not_an_absent_candidate(tmp_path, monkeypatch):
    path = tmp_path / "profile"
    path.symlink_to(tmp_path / "missing-target")
    row = chrome.chrome_path_row(path)
    assert row["exists"] is False
    assert row["is_symlink"] is True
    assert row["status"] == "dangling-link"
    monkeypatch.setattr(chrome, "chrome_profile_candidates", lambda: [path])
    monkeypatch.setattr(chrome.Path, "glob", lambda *args, **kwargs: [])
    result = chrome.collect_chrome_io(False, {}, 1)
    assert not result["available"]
    assert result["profiles"][0]["status"] == "dangling-link"


def test_chrome_profile_discovery_uses_config_home_and_preserves_explicit_override(
    tmp_path, monkeypatch
):
    configured = tmp_path / "configured-home"
    override = tmp_path / "selected-profile"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(configured))
    monkeypatch.setenv("SINNIX_CHROME_PROFILE", str(override))
    monkeypatch.setattr(chrome.glob, "glob", lambda pattern: [])
    assert chrome.chrome_profile_candidates() == [override, configured / "chrome-ws"]


def test_compiler_cache_counts_targets_and_sizes_them(tmp_path):
    """Breaks if marker-only entries count as targets or sizes go unreported."""
    base = tmp_path / str(os.getuid())
    for name, with_target in (
        ("a" * 32, True),
        ("b" * 32, False),
        (".evicting." + "c" * 32, True),
    ):
        (base / name).mkdir(parents=True)
        (base / name / "checkout").write_text("/fixture\n")
        if with_target:
            (base / name / "target").mkdir()
            (base / name / "target" / "artifact").write_bytes(b"x" * 8192)
    (base / "sccache").mkdir()
    out = storage.compiler_cache(tmp_path)
    assert out["available"] and out["targets"] == 1
    assert out["target_bytes"] >= 8192 and out["sccache_bytes"] is not None
    assert storage.compiler_cache(tmp_path / "absent")["available"] is False


def test_agent_gateway_bounds_the_owner_response_while_reading(
    monkeypatch, tmp_path
) -> None:
    # An oversized answer is refused by the shared streaming client rather
    # than buffered in full and measured afterwards.
    flood = tmp_path / "agentctl"
    flood.write_text("#!/bin/sh\nexec head -c 4194304 /dev/zero\n")
    flood.chmod(0o755)
    monkeypatch.setenv("AGENTCTL_EXECUTABLE", str(flood))
    out = agent_gateway.collect_agent_gateway(limit=5)
    assert out["available"] is False
    assert "protocol bound" in out["error"]


def test_overview_is_composed_of_its_sections_and_reports_late_probes(
    monkeypatch,
) -> None:
    """Breaks if the overview runs unrelated collectors, waits on the compiler
    cache walk, or hides a probe that the caller's deadline cut off."""
    for name in (
        "compiler_cache",
        "collect_systemd_units",
        "collect_resource_slices",
        "collect_polylogue_status",
        "collect_agent_gateway",
        "collect_chrome_io",
        "collect_blocked_tasks",
    ):
        monkeypatch.setattr(
            cli, name, lambda *a, name=name, **k: pytest.fail(f"overview ran {name}")
        )
    deadlines = []
    monkeypatch.setattr(cli, "collect_pressure", lambda _offline: {"memory": 1})
    monkeypatch.setattr(cli, "collect_system_generation", lambda: {"status": "ok"})
    monkeypatch.setattr(
        cli,
        "collect_storage",
        lambda _offline, deadline: deadlines.append(deadline) or {"mounts": []},
    )

    monkeypatch.setattr(
        cli, "collect_below", lambda *_a: {"available": True, "cgroup_peaks": []}
    )
    args = cli.parse_args(
        ["--format", "json", "--section", "overview", "--deadline", "4102444800"]
    )

    report = cli.collect_report(args)

    assert deadlines == [4102444800.0]
    assert set(report) == {
        "schema",
        "generated_at",
        "window",
        "sections",
        "live_pressure",
        "system_generation",
        "storage",
        "below",
    }
    assert all(entry["available"] for entry in report["sections"].values())

    late = cli.collect_report(
        cli.parse_args(["--format", "json", "--section", "overview", "--deadline", "1"])
    )
    assert "live_pressure" not in late and "below" not in late
    assert late["sections"]["below"] == {
        "available": False,
        "observed_at": None,
        "degradation": "omitted: caller deadline reached",
    }


def test_optional_probes_get_only_the_remaining_time(monkeypatch) -> None:
    monkeypatch.delenv("SINNIX_OBSERVE_BELOW_CGROUP_TSV", raising=False)
    monkeypatch.delenv("SINNIX_OBSERVE_BELOW_PROCESS_TSV", raising=False)
    timeouts = []

    class Dump:
        ok = True
        stdout = ""

    monkeypatch.setattr(
        below, "run", lambda _argv, timeout: timeouts.append(timeout) or Dump()
    )
    soon = util.time.time() + 3
    out = below.collect_below("10 min ago", "10 min", 5, False, soon)
    assert len(timeouts) == 2 and all(0 < t < 3 for t in timeouts)
    assert "omitted" not in out

    timeouts.clear()
    out = below.collect_below("10 min ago", "10 min", 5, False, 1.0)
    assert timeouts == []
    assert out["omitted"] == ["cgroup", "process"]
    assert out["gaps"] == [
        "below.history.cgroup.omitted",
        "below.history.process.omitted",
    ]
    assert util.probe_timeout(4, None) == 4


def test_gateway_section_reads_only_the_agentctl_snapshot(monkeypatch) -> None:
    monkeypatch.setattr(
        cli, "collect_below", lambda *a, **k: pytest.fail("below history read")
    )
    monkeypatch.setattr(
        cli, "collect_agent_gateway", lambda limit: {"available": True, "limit": limit}
    )
    report = cli.collect_report(
        cli.parse_args(["--format", "json", "--section", "gateway", "--limit", "3"])
    )
    assert report["agent_gateway"] == {"available": True, "limit": 3}


def test_compiler_cache_is_its_own_section(monkeypatch) -> None:
    monkeypatch.setattr(
        cli, "compiler_cache", lambda: {"available": True, "targets": 2}
    )
    monkeypatch.setattr(
        cli, "collect_storage", lambda *a, **k: pytest.fail("storage collected")
    )
    report = cli.collect_report(
        cli.parse_args(["--format", "json", "--section", "compiler_cache"])
    )
    assert report["compiler_cache"] == {"available": True, "targets": 2}
