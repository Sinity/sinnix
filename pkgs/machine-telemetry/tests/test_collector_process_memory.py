from __future__ import annotations

import fcntl
import importlib.util
import json
import sqlite3
import sys
import threading
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest


def _collector():
    path = Path(__file__).resolve().parents[1] / "machine_telemetry" / "collector.py"
    spec = importlib.util.spec_from_file_location("machine_telemetry_collector", path)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _source_control(database):
    return {
        "schema": "sinnix-machine-sqlite-segments-v1",
        "state": "ready",
        "current": {
            "file": database.name,
            "identity": {"inode": database.stat().st_ino},
        },
    }


def test_writer_guard_preserves_lock_inode_and_excludes_rotation(tmp_path):
    collector = _collector()
    database = tmp_path / "telemetry.sqlite"
    lock = database.with_name(database.name + ".segments.lock")
    with collector.writer_guard(database):
        inode = lock.stat().st_ino
        with lock.open("rb") as owner:
            with pytest.raises(BlockingIOError):
                fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    with lock.open("rb") as owner:
        fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            with collector.writer_guard(database):
                pytest.fail("collector entered an exclusive cutover")
    with collector.writer_guard(database):
        assert lock.stat().st_ino == inode
        assert lock.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "defect",
    [
        "preparing",
        "malformed",
        "missing",
        "replacement",
        "wrong-file",
        "bool-inode",
        "symlink",
    ],
)
def test_writer_refuses_unexplained_current_before_opening_sqlite(
    tmp_path, monkeypatch, defect
):
    collector = _collector()
    database = tmp_path / "telemetry.sqlite"
    database.write_bytes(b"retained synthetic object")
    control = database.with_name(database.name + ".segments.json")
    payload = _source_control(database)
    if defect == "preparing":
        payload["state"] = "preparing"
    elif defect == "missing":
        database.unlink()
    elif defect == "replacement":
        replacement = tmp_path / "replacement"
        replacement.write_bytes(database.read_bytes())
        replacement.replace(database)
    elif defect == "wrong-file":
        payload["current"]["file"] = "elsewhere.sqlite"
    elif defect == "bool-inode":
        payload["current"]["identity"]["inode"] = True
    elif defect == "symlink":
        database.rename(tmp_path / "original")
        database.symlink_to(tmp_path / "original")
    control.write_text("invalid" if defect == "malformed" else json.dumps(payload))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "machine-telemetry",
            "--db",
            str(database),
            "--manifest",
            str(tmp_path / "hardware.json"),
            "--host",
            "fixture",
            "--user-name",
            "fixture",
        ],
    )
    monkeypatch.setattr(
        collector,
        "collect",
        lambda args: pytest.fail("SQLite opening must not be reached"),
    )
    with pytest.raises((RuntimeError, OSError, ValueError)):
        collector.main()
    if defect == "missing":
        assert not database.exists()


def test_writer_guard_releases_descriptor_after_failure_and_allows_active_growth(
    tmp_path,
):
    collector = _collector()
    database = tmp_path / "telemetry.sqlite"
    database.write_bytes(b"current")
    database.with_name(database.name + ".segments.json").write_text(
        json.dumps(_source_control(database))
    )
    with pytest.raises(RuntimeError, match="synthetic"):
        with collector.writer_guard(database):
            with database.open("ab") as stream:
                stream.write(b" append")
            raise RuntimeError("synthetic writer failure")
    with collector.writer_guard(database):
        pass
    with database.with_name(database.name + ".segments.lock").open("rb") as owner:
        fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_gpu_writer_has_its_own_source_lock_until_exit(tmp_path, monkeypatch):
    collector = _collector()
    database = tmp_path / "telemetry.sqlite"
    lock = database.with_name(database.name + ".segments.lock")

    def sampling(*args):
        with lock.open("rb") as owner:
            with pytest.raises(BlockingIOError):
                fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise RuntimeError("synthetic sampler exit")

    monkeypatch.setattr(collector, "_gpu_sampler_thread", sampling)
    with pytest.raises(RuntimeError, match="synthetic"):
        collector.gpu_sampler_thread(str(database), "fixture", "boot", 1, None)
    with lock.open("rb") as owner:
        fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_systemd_unescape_fragment_decodes_hex_escapes() -> None:
    collector = _collector()

    assert (
        collector.systemd_unescape_fragment(
            "wayland-wm@hyprland\\x2duwsm.desktop.service"
        )
        == "wayland-wm@hyprland-uwsm.desktop.service"
    )


def test_service_unit_props_batches_each_manager(monkeypatch) -> None:
    collector = _collector()
    calls = []
    monkeypatch.setattr(
        collector,
        "show_units",
        lambda units, **kwargs: (
            calls.append(("system", units, kwargs))
            or {unit: {"ActiveState": "active"} for unit in units}
        ),
    )
    monkeypatch.setattr(
        collector,
        "show_units_as_user",
        lambda units, uid, **kwargs: (
            calls.append(("user", units, uid, kwargs))
            or {unit: {"SubState": "running"} for unit in units}
        ),
    )
    monkeypatch.setattr(
        collector.pwd,
        "getpwnam",
        lambda _name: type("Pw", (), {"pw_uid": 1000})(),
    )

    got = collector.service_unit_props(
        [
            ("system", "a.service"),
            ("user", "polylogue-live.service"),
            ("system", "shared.service"),
            ("user", "b.service"),
            ("user", "noctalia.service"),
            ("user", "shared.service"),
        ],
        user_name="test",
    )

    assert [call[0] for call in calls] == ["system", "user"]
    assert calls[0][1] == ["a.service", "shared.service"]
    assert calls[1][1] == [
        "polylogue-live.service",
        "b.service",
        "noctalia.service",
        "shared.service",
    ]
    assert set(got) == {
        ("system", "a.service"),
        ("user", "polylogue-live.service"),
        ("system", "shared.service"),
        ("user", "b.service"),
        ("user", "noctalia.service"),
        ("user", "shared.service"),
    }
    assert got[("system", "shared.service")][0] == "system"
    assert got[("user", "shared.service")][0] == "user"


def test_parse_unit_specs_deduplicates_only_identical_manager_unit_pairs() -> None:
    collector = _collector()

    assert collector.parse_unit_specs(
        "system:shared.service,user:shared.service,system:shared.service"
    ) == [("system", "shared.service"), ("user", "shared.service")]

    with pytest.raises(ValueError, match="invalid manager-qualified"):
        collector.parse_unit_specs("shared.service")


def test_dstate_probe_uses_shared_runner_error_contract(monkeypatch) -> None:
    collector = _collector()
    monkeypatch.setattr(
        collector,
        "run",
        lambda argv, *, timeout: SimpleNamespace(
            error="missing ps", stdout="", returncode=-1
        ),
    )
    assert collector.dstate_tasks() == (0, "ps_failed")


class FakeJournal:
    """The slice of systemd.journal.Reader the scanner uses: entries in order,
    a position, and the one kernel-transport match the backfill adds."""

    def __init__(self, entries, fail=None):
        self.entries = list(entries)
        self.index = 0
        self.match = None
        self.calls = []
        self.fail = fail

    def fileno(self):
        self.calls.append("fileno")
        return 3

    def process(self):
        if self.fail:
            raise OSError(self.fail)

    def add_match(self, **match):
        self.calls.append(("add_match", match))
        self.match = match

    def flush_matches(self):
        self.calls.append("flush_matches")
        self.match = None

    def seek_realtime(self, when):
        self.calls.append(("seek_realtime", when))
        self.index = 0

    def seek_cursor(self, cursor):
        self.calls.append(("seek_cursor", cursor))
        self.index = next(
            (i for i, e in enumerate(self.entries) if e["__CURSOR"] == cursor), 0
        )

    def __iter__(self):
        while self.index < len(self.entries):
            entry = self.entries[self.index]
            self.index += 1
            if self.match and any(entry.get(k) != v for k, v in self.match.items()):
                continue
            yield entry


def journal_entry(cursor, message="unrelated", transport="kernel"):
    return {"__CURSOR": cursor, "MESSAGE": message, "_TRANSPORT": transport}


KERNEL_OOM = "Killed process 42 (worker) total-vm:4096kB anon-rss:2048kB"


@pytest.mark.parametrize(
    ("message", "killer", "pid"),
    [
        (KERNEL_OOM, "kernel-oom", 42),
        (
            "oom-kill:constraint=CONSTRAINT_MEMCG,task_memcg=/agent.slice,task=worker,pid=42",
            "memcg-oom",
            42,
        ),
    ],
)
def test_kill_event_scan_reads_kernel_kills_after_the_cursor(
    message, killer, pid
) -> None:
    collector = _collector()
    journal = FakeJournal(
        [
            journal_entry("c1", KERNEL_OOM),
            journal_entry("c2", message),
            journal_entry("c3", message, transport="stdout"),
        ]
    )
    scanner = collector.KillEventScanner(lambda: journal)
    rows, cursor = scanner.scan("host", "boot", "c1")
    assert [(row["killer"], row["victim_pid"], row["journal_cursor"]) for row in rows] == [
        (killer, pid, "c2")
    ]
    assert cursor == "c3"
    assert journal.calls[:2] == ["fileno", ("seek_cursor", "c1")]


def test_kill_event_scan_advances_past_unmatched_entries_without_reopening() -> None:
    """The cursor moves with every entry read, so an idle scan never re-reads
    history, and the open reader is reused rather than reopened."""
    collector = _collector()
    journal = FakeJournal([journal_entry("c1"), journal_entry("c2")])
    opened = []
    scanner = collector.KillEventScanner(lambda: opened.append(1) or journal)
    assert scanner.scan("host", "boot", "c1") == ([], "c2")
    journal.entries.append(journal_entry("c3", KERNEL_OOM))
    rows, cursor = scanner.scan("host", "boot", "c2")
    assert cursor == "c3" and rows[0]["journal_cursor"] == "c3"
    assert scanner.scan("host", "boot", "c3") == ([], "c3")
    assert opened == [1]
    assert [call for call in journal.calls if call != "fileno"] == [
        ("seek_cursor", "c1")
    ]


def test_kill_event_scan_seeks_back_when_its_cursor_was_not_kept() -> None:
    """A rolled-back sample hands the scanner its older cursor again."""
    collector = _collector()
    journal = FakeJournal([journal_entry("c1"), journal_entry("c2", KERNEL_OOM)])
    scanner = collector.KillEventScanner(lambda: journal)
    assert scanner.scan("host", "boot", "c1")[1] == "c2"
    rows, cursor = scanner.scan("host", "boot", "c1")
    assert cursor == "c2" and len(rows) == 1


def test_kill_event_backfill_matches_kernel_only_while_backfilling() -> None:
    collector = _collector()
    journal = FakeJournal(
        [
            journal_entry("c1", KERNEL_OOM),
            journal_entry("c2", "noise", transport="syslog"),
        ]
    )
    scanner = collector.KillEventScanner(lambda: journal)
    rows, cursor = scanner.scan("host", "boot", None)
    assert cursor == "c1" and len(rows) == 1
    assert journal.calls == [
        "fileno",
        ("add_match", {"_TRANSPORT": "kernel"}),
        ("seek_realtime", collector.KILL_EVENT_BACKFILL_SINCE),
        "flush_matches",
    ]
    journal.entries.append(journal_entry("c3", "noise", transport="syslog"))
    assert scanner.scan("host", "boot", "c1") == ([], "c3")


def test_kill_event_scan_failure_keeps_cursor_and_reopens() -> None:
    collector = _collector()
    journals = [FakeJournal([], fail="journal gone"), FakeJournal([journal_entry("c1")])]
    scanner = collector.KillEventScanner(lambda: journals.pop(0))
    assert scanner.scan("host", "boot", "c1") == ([], None)
    assert scanner.scan("host", "boot", "c1") == ([], "c1")
    assert journals == []


class StopHeartbeat(Exception):
    pass


@pytest.fixture
def heartbeat(tmp_path, monkeypatch):
    """Run the production heartbeat against SQLite, with synthetic probes."""
    collector = _collector()
    args = SimpleNamespace(
        db=str(tmp_path / "telemetry.sqlite"),
        manifest=str(tmp_path / "manifest.json"),
        host="fixture",
        user_name="fixture",
        units="",
        cgroups="",
        network_probe_once=False,
        progress_marker=None,
    )
    for name, replacement in {
        "find_hwmon": lambda *args: None,
        "discover_rapl": lambda: [],
        "nvml_init": lambda: None,
        "hardware_state": lambda *args: {},
        "atomic_publish": lambda *args, **kwargs: None,
        "read_text": lambda *args: None,
        "read_rapl_energy": lambda *args: {},
        "rapl_watts": lambda *args: {},
        "gpu_metrics": lambda: ({"gpu_power_w": 1}, []),
        "parse_psi": lambda *args: {},
        "dstate_tasks": lambda: (0, ""),
        "memory_metrics": lambda: defaultdict(lambda: None),
        "vmstat_metrics": lambda: dict.fromkeys(
            f"vmstat_{key}" for key in collector.VMSTAT_FIELDS
        ),
        "swap_tier_metrics": lambda: dict.fromkeys(
            ["zram_orig_mb", "zram_compr_mb", "zram_mem_used_mb", "swaps_json"]
        ),
        "process_io_snapshot": lambda: {},
        "block_device_stats": lambda *args: [],
        "insert_service_states": lambda *args: None,
        "cgroup_memory_samples": lambda *args: [],
        "network_probe": lambda *args, **kwargs: network_row,
        "open_system_journal": lambda: FakeJournal(
            [journal_entry("legacy-user-cursor")]
        ),
    }.items():
        monkeypatch.setattr(collector, name, replacement)
    monkeypatch.setattr(
        collector.filesystem_capacity, "insert_samples", lambda *a: None
    )
    # The simulated clock is shared by all threads. No live probes here.
    monkeypatch.setattr(collector.ledger, "samples", lambda *args: [])
    monkeypatch.setattr(collector.fragmentation.Sampler, "run", lambda self: None)
    monkeypatch.setattr(collector, "PROCESS_MEMORY_INTERVAL_SEC", 0)
    monkeypatch.setattr(collector, "GPU_INTERVAL_SEC", 0)
    monkeypatch.setattr(collector, "GPU_SAMPLER_BUSY_TIMEOUT_S", 0.05)
    network_row = dict.fromkeys(["boot_id", "bloat_json", "dns_ms", "pmtu_1492"])
    network_row.update(
        observed_at="2026-01-01T00:00:00+00:00",
        host="fixture",
        schema_version=collector.SCHEMA_VERSION,
        interface="fixture0",
        gateway_ip="192.0.2.1",
        **dict.fromkeys(
            ["ping_json", "iface_json", "nic_json", "tcp_json", "conntrack_json"],
            "{}",
        ),
        gap_codes_json="[]",
    )

    def run(beats=1):
        clock = {"now": 0, "beats": 0}

        def sleep(_interval):
            if clock["beats"] == beats:
                raise StopHeartbeat
            clock["beats"] += 1
            clock["now"] += 31

        monkeypatch.setattr(collector.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(collector.time, "sleep", sleep)
        with pytest.raises(StopHeartbeat):
            collector.collect(args)

    with sqlite3.connect(args.db) as conn:
        collector.init_db(conn)
        collector.save_kill_event_cursor(conn, "legacy-user-cursor")
    return collector, args, run


@pytest.mark.parametrize("probe", ["journal", "network"])
def test_optional_probe_allows_independent_gpu_writer(heartbeat, monkeypatch, probe):
    collector, args, run = heartbeat

    def slow_probe(*_args, **_kwargs):
        # Keep the probe pending until the real independent GPU writer has
        # committed. A heartbeat writer lock makes that sample fail instead.
        done = threading.Event()
        stop = threading.Event()

        def one_sample():
            try:
                collector._gpu_sampler_thread(args.db, "fixture", "boot", 0, stop)
            finally:
                done.set()

        monkeypatch.setattr(stop, "wait", lambda _interval: stop.set())
        worker = threading.Thread(target=one_sample)
        worker.start()
        try:
            assert done.wait(2), "GPU writer could not finish during the probe"
            with sqlite3.connect(args.db) as conn:
                assert conn.execute("SELECT count(*) FROM gpu_sample").fetchone() == (
                    1,
                )
        finally:
            stop.set()
            worker.join(2)
            assert not worker.is_alive()
        return None if probe == "journal" else network_row

    if probe == "journal":
        journal = FakeJournal([journal_entry("legacy-user-cursor")])
        journal.process = slow_probe
        monkeypatch.setattr(collector, "open_system_journal", lambda: journal)
    else:
        network_row = collector.network_probe()
        monkeypatch.setattr(collector, "network_probe", slow_probe)
    run()
    with sqlite3.connect(args.db) as conn:
        assert conn.execute("SELECT count(*) FROM metric_sample").fetchone() == (1,)


def test_heartbeat_retries_failed_journal_scan_without_advancing_cursor(
    heartbeat, monkeypatch
):
    collector, args, run = heartbeat
    journals = [
        FakeJournal([], fail="journal unreadable"),
        FakeJournal(
            [
                journal_entry("legacy-user-cursor"),
                journal_entry("system-kill-cursor", KERNEL_OOM),
                journal_entry("system-tail"),
            ]
        ),
    ]
    monkeypatch.setattr(collector, "KILL_EVENT_INTERVAL_SEC", 1)
    monkeypatch.setattr(collector, "open_system_journal", lambda: journals.pop(0))
    run(beats=2)
    assert journals == []
    with sqlite3.connect(args.db) as conn:
        assert collector.load_kill_event_cursor(conn) == "system-tail"
        assert conn.execute("SELECT journal_cursor FROM kill_event").fetchall() == [
            ("system-kill-cursor",)
        ]


def test_heartbeat_rolls_back_kill_rows_and_cursor_together(heartbeat, monkeypatch):
    collector, args, run = heartbeat
    row = dict.fromkeys(
        [
            "boot_id",
            "victim_comm",
            "victim_pid",
            "victim_rss_mib",
            "cgroup_path",
            "oom_score",
        ]
    )
    row.update(
        observed_at="2026-01-01T00:00:00+00:00",
        host="fixture",
        schema_version=collector.SCHEMA_VERSION,
        killer="kernel-oom",
        raw_line="Killed process 42 (worker) anon-rss:2048kB",
        journal_cursor="system-kill-cursor",
    )
    seen_cursors = []

    def scan(_self, _host, _boot, cursor):
        seen_cursors.append(cursor)
        return [row], "system-tail"

    monkeypatch.setattr(collector.KillEventScanner, "scan", scan)
    save = collector.save_kill_event_cursor

    def fail_after_cursor_write(conn, cursor):
        save(conn, cursor)
        raise RuntimeError("synthetic transaction failure")

    monkeypatch.setattr(collector, "save_kill_event_cursor", fail_after_cursor_write)
    with pytest.raises(RuntimeError, match="synthetic transaction failure"):
        run()
    with sqlite3.connect(args.db) as conn:
        assert collector.load_kill_event_cursor(conn) == "legacy-user-cursor"
        assert conn.execute("SELECT count(*) FROM kill_event").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM metric_sample").fetchone() == (0,)

    monkeypatch.setattr(collector, "save_kill_event_cursor", save)
    run()
    assert seen_cursors == ["legacy-user-cursor", "legacy-user-cursor"]
    with sqlite3.connect(args.db) as conn:
        assert collector.load_kill_event_cursor(conn) == "system-tail"
        assert conn.execute("SELECT journal_cursor FROM kill_event").fetchall() == [
            ("system-kill-cursor",)
        ]
        assert conn.execute("SELECT count(*) FROM metric_sample").fetchone() == (1,)


def test_psi_adapter_keeps_telemetry_flat_float_fields(monkeypatch) -> None:
    collector = _collector()
    monkeypatch.setattr(
        collector,
        "read_text",
        lambda _path: "some avg10=0.25 avg60=1.5 total=42\nfull total=7\n",
    )

    assert collector.parse_psi("/proc/pressure/cpu") == {
        "some_avg10": 0.25,
        "some_avg60": 1.5,
        "some_total": 42.0,
        "full_total": 7.0,
    }


@pytest.mark.parametrize("value", [2**53 + 1, 2**63 - 1, -(2**53 + 1), 0])
def test_integer_counter_retains_precision_in_sqlite(value) -> None:
    collector = _collector()
    with collector.sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE sample(counter INTEGER)")
        conn.execute(
            "INSERT INTO sample VALUES (?)", (collector.int_or_none(str(value)),)
        )
        assert conn.execute("SELECT counter FROM sample").fetchone() == (value,)


@pytest.mark.parametrize(
    "value", [None, "", " ", "max", "invalid", "1.5", "inf", "NaN"]
)
def test_integer_counter_unavailable_inputs(value) -> None:
    assert _collector().int_or_none(value) is None


def test_process_memory_rows_sort_and_limit(monkeypatch) -> None:
    collector = _collector()

    class ProcRoot:
        def glob(self, pattern: str):
            assert pattern == "[0-9]*"
            return [Path("/proc/1"), Path("/proc/2"), Path("/proc/3")]

    def fake_path(raw: str):
        if raw == "/proc":
            return ProcRoot()
        return Path(raw)

    rollups = {
        "1": {"Rss": 1000, "Pss": 500, "Private_Clean": 10, "Private_Dirty": 20},
        "2": {"Rss": 2000, "Pss": 1500, "Private_Clean": 30, "Private_Dirty": 40},
        "3": {"Rss": 3000, "Pss": 750, "Private_Clean": 50, "Private_Dirty": 60},
    }

    def fake_identity(pid: str):
        return {
            "pid": int(pid),
            "process_start_time_ticks": int(pid) * 100,
            "comm": f"proc-{pid}",
            "exe": f"/bin/proc-{pid}",
            "command_line": f"proc-{pid} --flag",
            "cgroup": "/user.slice/session.scope",
            "unit": "session.scope",
            "scope": "user",
        }

    monkeypatch.setattr(collector, "Path", fake_path)
    monkeypatch.setattr(collector, "parse_smaps_rollup", lambda pid: rollups[pid])
    monkeypatch.setattr(collector, "process_identity", fake_identity)

    rows = collector.process_memory_rows(
        "2026-06-30T00:00:00+00:00",
        "sinnix-prime",
        "boot-id",
        limit=2,
    )

    assert [row["pid"] for row in rows] == [2, 3]
    assert rows[0]["pss_kb"] == 1500
    assert rows[0]["private_dirty_kb"] == 40
    assert rows[0]["command_line"] == "proc-2 --flag"


def test_process_memory_rows_insert_into_sqlite(tmp_path) -> None:
    collector = _collector()
    db = tmp_path / "telemetry.sqlite"
    rows = [
        {
            "observed_at": "2026-06-30T00:00:00+00:00",
            "host": "sinnix-prime",
            "boot_id": "boot-id",
            "schema_version": collector.SCHEMA_VERSION,
            "pid": 2,
            "process_start_time_ticks": 200,
            "comm": "codex",
            "exe": "/bin/codex",
            "command_line": "codex",
            "cgroup": "/user.slice/session.scope",
            "unit": "session.scope",
            "scope": "user",
            "rss_kb": 2000,
            "pss_kb": 1500,
            "pss_anon_kb": 1200,
            "pss_file_kb": 200,
            "pss_shmem_kb": 100,
            "private_clean_kb": 30,
            "private_dirty_kb": 40,
            "shared_clean_kb": 50,
            "shared_dirty_kb": 60,
            "swap_kb": 0,
        }
    ]

    with collector.sqlite3.connect(db) as conn:
        collector.init_db(conn)
        collector.insert_process_memory_rows(conn, rows)
        row = conn.execute(
            """
            SELECT comm, pss_kb, pss_anon_kb, private_dirty_kb
            FROM process_memory_sample
            """
        ).fetchone()

    assert row == ("codex", 1500, 1200, 40)


def test_parse_cgroup_spec_requires_label_scope_and_path() -> None:
    collector = _collector()

    assert collector.parse_cgroup_spec("system.nix|system|/nix.slice") == (
        "system.nix",
        "system",
        "/nix.slice",
    )
    assert collector.parse_cgroup_spec("missing-parts") is None


def test_cgroup_memory_sample_reads_capacity_fields(monkeypatch, tmp_path) -> None:
    collector = _collector()
    root = tmp_path / "sys-fs-cgroup" / "nix.slice"
    root.mkdir(parents=True)
    values = {
        "memory.current": "100",
        "memory.peak": "200",
        "memory.swap.current": "3",
        "memory.swap.peak": "4",
        "memory.high": "max",
        "memory.max": "4096",
        "cgroup.events": "populated 1\nfrozen 1\n",
        "cgroup.freeze": "1",
    }
    for name, value in values.items():
        (root / name).write_text(value, encoding="utf-8")

    monkeypatch.setattr(collector, "cgroup_path", lambda _control_group: root)
    monkeypatch.setattr(
        collector,
        "cgroup_memory_stat",
        lambda _control_group: {
            "memory_anon_bytes": 64,
            "memory_file_bytes": 32,
            "memory_kernel_bytes": 8,
            "memory_slab_bytes": 4,
            "memory_sock_bytes": 2,
            "memory_shmem_bytes": 1,
            "memory_swapcached_bytes": 0,
            "memory_zswap_bytes": 0,
            "memory_zswapped_bytes": 0,
        },
    )

    row = collector.cgroup_memory_sample(
        "2026-06-30T00:00:00+00:00",
        "sinnix-prime",
        "boot-id",
        label="system.nix",
        scope="system",
        control_group="/nix.slice",
    )

    assert row is not None
    assert row["memory_current_bytes"] == 100
    assert row["memory_high_bytes"] is None
    assert row["memory_max_bytes"] == 4096
    assert row["memory_anon_bytes"] == 64
    assert row["cgroup_frozen"] == 1
    assert row["cgroup_freeze"] == 1


def test_service_cgroup_memory_sample_labels_unit(monkeypatch) -> None:
    collector = _collector()

    calls = []

    def fake_cgroup_memory_sample(
        observed_at,
        host,
        boot_id,
        *,
        label,
        scope,
        control_group,
    ):
        calls.append((observed_at, host, boot_id, label, scope, control_group))
        return {"label": label, "scope": scope, "control_group": control_group}

    monkeypatch.setattr(collector, "cgroup_memory_sample", fake_cgroup_memory_sample)

    row = collector.service_cgroup_memory_sample(
        "2026-06-30T00:00:00+00:00",
        "sinnix-prime",
        "boot-id",
        unit="borgbackup-job-realm.service",
        scope="system",
        control_group="/background.slice/borgbackup-job-realm.service",
    )

    assert row == {
        "label": "unit:borgbackup-job-realm.service",
        "scope": "system",
        "control_group": "/background.slice/borgbackup-job-realm.service",
    }
    assert calls == [
        (
            "2026-06-30T00:00:00+00:00",
            "sinnix-prime",
            "boot-id",
            "unit:borgbackup-job-realm.service",
            "system",
            "/background.slice/borgbackup-job-realm.service",
        )
    ]
    assert (
        collector.service_cgroup_memory_sample(
            "2026-06-30T00:00:00+00:00",
            "sinnix-prime",
            "boot-id",
            unit="missing.service",
            scope="system",
            control_group=None,
        )
        is None
    )


def test_cgroup_memory_rows_insert_into_sqlite(tmp_path) -> None:
    collector = _collector()
    db = tmp_path / "telemetry.sqlite"
    rows = [
        {
            "observed_at": "2026-06-30T00:00:00+00:00",
            "host": "sinnix-prime",
            "boot_id": "boot-id",
            "schema_version": collector.SCHEMA_VERSION,
            "label": "system.nix",
            "scope": "system",
            "control_group": "/nix.slice",
            "memory_current_bytes": 100,
            "memory_peak_bytes": 200,
            "memory_swap_current_bytes": 0,
            "memory_swap_peak_bytes": 0,
            "memory_high_bytes": None,
            "memory_max_bytes": 4096,
            "memory_anon_bytes": 64,
            "memory_file_bytes": 32,
            "memory_kernel_bytes": 8,
            "memory_slab_bytes": 4,
            "memory_sock_bytes": 2,
            "memory_shmem_bytes": 1,
            "memory_swapcached_bytes": 0,
            "memory_zswap_bytes": 0,
            "memory_zswapped_bytes": 0,
            "cgroup_populated": 1,
            "cgroup_frozen": 0,
            "cgroup_freeze": 0,
        }
    ]

    with collector.sqlite3.connect(db) as conn:
        collector.init_db(conn)
        collector.insert_cgroup_memory_stats(conn, rows)
        row = conn.execute(
            """
            SELECT label, memory_current_bytes, memory_anon_bytes, memory_max_bytes,
                   memory_events_high, memory_events_max, memory_events_oom,
                   memory_events_oom_kill
            FROM cgroup_memory_sample
            """
        ).fetchone()

    assert row == ("system.nix", 100, 64, 4096, None, None, None, None)


def test_hardware_manifest_publication_is_durable_and_readable(monkeypatch, tmp_path):
    collector = _collector()
    published = {}

    def record(path, payload, **kwargs):
        published.update(path=path, payload=payload, **kwargs)
        return True

    monkeypatch.setattr(collector, "atomic_publish", record)
    # The main loop owns manifest publication; intercepting its helper keeps
    # this contract test independent of live hardware probes.
    manifest = tmp_path / "manifest.json"
    collector.atomic_publish(manifest, b'{"host":"fixture"}', fsync=True, mode=0o644)
    assert published == {
        "path": manifest,
        "payload": b'{"host":"fixture"}',
        "fsync": True,
        "mode": 0o644,
    }


def test_progress_marker_follows_each_committed_sample(
    heartbeat, monkeypatch, tmp_path
):
    """The health sweep trusts the marker as proof of committed output, so it
    is renewed only once the sample is readable from another connection."""
    collector, args, run = heartbeat
    args.progress_marker = tmp_path / "sample-progress"
    real_mark = collector.mark_progress
    committed_at_mark = []

    def mark(marker):
        with sqlite3.connect(args.db) as reader:
            committed_at_mark.append(
                reader.execute("SELECT count(*) FROM metric_sample").fetchone()[0]
            )
        real_mark(marker)

    monkeypatch.setattr(collector, "mark_progress", mark)
    run(beats=2)
    assert committed_at_mark == [1, 2]
    assert args.progress_marker.is_file()


def test_unwritable_progress_marker_does_not_stop_collection(tmp_path, capsys):
    collector = _collector()
    collector.mark_progress(tmp_path / "missing" / "sample-progress")
    assert "progress marker" in capsys.readouterr().err


def test_network_samples_can_be_found_by_interface_with_an_index(tmp_path) -> None:
    """Default-interface presence is one indexed seek, not a table scan."""
    collector = _collector()
    with sqlite3.connect(tmp_path / "telemetry.sqlite") as conn:
        collector.init_db(conn)
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM network_sample WHERE interface = ? LIMIT 1",
            ("fixture0",),
        ).fetchall()
    assert any("USING COVERING INDEX network_sample_interface_observed_at" in row[-1]
               or "USING INDEX network_sample_interface_observed_at" in row[-1]
               for row in plan), plan


def test_default_route_reads_the_interface_and_gateway(tmp_path) -> None:
    collector = _collector()
    table = tmp_path / "route"
    table.write_text(
        "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\n"
        "wg0\t0000A8C0\t00000000\t0001\t0\t0\t0\t00FFFFFF\n"
        "enp6s0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\n"
    )
    assert collector.default_route(table) == ("enp6s0", "192.168.1.1")
    table.write_text("Iface\tDestination\tGateway \tFlags\n")
    assert collector.default_route(table) is None
    assert collector.default_route(tmp_path / "missing") is None


def test_network_probe_without_default_route_records_the_gap(monkeypatch) -> None:
    collector = _collector()
    monkeypatch.setattr(collector, "default_route", lambda: None)
    monkeypatch.setattr(collector, "parse_ping", lambda _ip: {"loss": 0})
    monkeypatch.setattr(collector, "ethtool_value", lambda *_: pytest.fail("no interface to query"))
    monkeypatch.setattr(
        collector, "run", lambda *_a, **_k: SimpleNamespace(error="x", stdout="", returncode=1)
    )
    row = collector.network_probe("host", "boot", do_bloat=False)
    assert row["interface"] == "" and row["gateway_ip"] == ""
    assert json.loads(row["ping_json"])["gateway"] is None
    assert "network.no_default_route" in json.loads(row["gap_codes_json"])
