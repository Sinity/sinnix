"""The format of a telemetry database: its version, tables and rows.

Nothing here reads a sensor. A row is a mapping from column names to values,
as a producer observed it. A reading that is missing is None and stays NULL,
so that a gap is never mistaken for a zero.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Mapping, Sequence

SCHEMA_VERSION = 6


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS metric_sample (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          host TEXT NOT NULL,
          boot_id TEXT,
          schema_version INTEGER NOT NULL,
          interval_s REAL NOT NULL,
          latency_oversleep_ms REAL,
          collector_duration_ms REAL,
          cpu_package_w REAL,
          cpu_core_w REAL,
          cpu_pkg_c REAL,
          cpu_max_core_c REAL,
          ddr5_1_c REAL,
          ddr5_2_c REAL,
          nvme_1_c REAL,
          nvme_2_c REAL,
          motherboard_temps_json TEXT NOT NULL DEFAULT '[]',
          gpu_temp_c REAL,
          gpu_power_w REAL,
          gpu_power_limit_w REAL,
          gpu_fan_pct REAL,
          gpu_util_pct REAL,
          gpu_mem_util_pct REAL,
          gpu_clock_mhz REAL,
          gpu_mem_clock_mhz REAL,
          gpu_pstate TEXT,
          gpu_pcie_gen INTEGER,
          gpu_pcie_width INTEGER,
          load_1m REAL,
          load_5m REAL,
          mem_total_mb INTEGER,
          mem_used_mb INTEGER,
          mem_avail_mb INTEGER,
          mem_anon_mb INTEGER,
          mem_file_cache_mb INTEGER,
          mem_slab_reclaimable_mb INTEGER,
          mem_slab_unreclaimable_mb INTEGER,
          mem_dirty_mb INTEGER,
          mem_writeback_mb INTEGER,
          mem_shmem_mb INTEGER,
          swap_used_mb INTEGER,
          cpu_psi_some_avg10 REAL,
          cpu_psi_some_avg60 REAL,
          cpu_psi_some_avg300 REAL,
          cpu_psi_some_total_us REAL,
          io_psi_some_avg10 REAL,
          io_psi_some_avg60 REAL,
          io_psi_some_avg300 REAL,
          io_psi_some_total_us REAL,
          io_psi_full_avg10 REAL,
          io_psi_full_avg60 REAL,
          io_psi_full_avg300 REAL,
          io_psi_full_total_us REAL,
          memory_psi_some_avg10 REAL,
          memory_psi_some_avg60 REAL,
          memory_psi_some_avg300 REAL,
          memory_psi_some_total_us REAL,
          memory_psi_full_avg10 REAL,
          memory_psi_full_avg60 REAL,
          memory_psi_full_avg300 REAL,
          memory_psi_full_total_us REAL,
          dstate_task_count INTEGER,
          dstate_wchan_summary TEXT,
          gap_codes_json TEXT NOT NULL DEFAULT '[]',
          vmstat_workingset_refault_file INTEGER,
          vmstat_workingset_refault_anon INTEGER,
          vmstat_workingset_activate_file INTEGER,
          vmstat_workingset_activate_anon INTEGER,
          vmstat_pgscan_kswapd INTEGER,
          vmstat_pgscan_direct INTEGER,
          vmstat_pgsteal_kswapd INTEGER,
          vmstat_pgsteal_direct INTEGER,
          vmstat_pswpin INTEGER,
          vmstat_pswpout INTEGER,
          vmstat_allocstall_normal INTEGER,
          vmstat_allocstall_movable INTEGER,
          vmstat_oom_kill INTEGER
        );
        CREATE INDEX IF NOT EXISTS metric_sample_observed_at ON metric_sample(observed_at);
        CREATE TABLE IF NOT EXISTS hardware_state (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          captured_at TEXT NOT NULL,
          host TEXT NOT NULL,
          boot_id TEXT,
          schema_version INTEGER NOT NULL,
          payload_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS hardware_state_captured_at ON hardware_state(captured_at);
        CREATE TABLE IF NOT EXISTS gpu_sample (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          host TEXT NOT NULL,
          boot_id TEXT,
          gpu_power_w REAL,
          gpu_power_limit_w REAL,
          gpu_temp_c REAL,
          gpu_fan_pct REAL,
          gpu_util_pct REAL,
          gpu_mem_util_pct REAL,
          gpu_clock_mhz REAL,
          gpu_mem_clock_mhz REAL,
          gpu_pstate TEXT,
          gpu_pcie_gen INTEGER,
          gpu_pcie_width INTEGER
        );
        CREATE INDEX IF NOT EXISTS gpu_sample_observed_at ON gpu_sample(observed_at);
        CREATE TABLE IF NOT EXISTS service_state (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          host TEXT NOT NULL,
          boot_id TEXT,
          unit TEXT NOT NULL,
          scope TEXT NOT NULL,
          active_state TEXT,
          sub_state TEXT,
          main_pid INTEGER,
          control_group TEXT,
          memory_current_bytes INTEGER,
          memory_anon_bytes INTEGER,
          memory_file_bytes INTEGER,
          memory_kernel_bytes INTEGER,
          memory_slab_bytes INTEGER,
          memory_sock_bytes INTEGER,
          memory_shmem_bytes INTEGER,
          memory_swapcached_bytes INTEGER,
          memory_zswap_bytes INTEGER,
          memory_zswapped_bytes INTEGER,
          cpu_usage_nsec INTEGER,
          io_read_bytes INTEGER,
          io_write_bytes INTEGER
        );
        CREATE INDEX IF NOT EXISTS service_state_unit_time ON service_state(unit, observed_at);
        CREATE TABLE IF NOT EXISTS block_device_sample (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          host TEXT NOT NULL,
          boot_id TEXT,
          schema_version INTEGER NOT NULL,
          major INTEGER,
          minor INTEGER,
          device TEXT NOT NULL,
          reads_completed INTEGER,
          reads_merged INTEGER,
          sectors_read INTEGER,
          read_time_ms INTEGER,
          writes_completed INTEGER,
          writes_merged INTEGER,
          sectors_written INTEGER,
          write_time_ms INTEGER,
          ios_in_progress INTEGER,
          io_time_ms INTEGER,
          weighted_io_time_ms INTEGER,
          discards_completed INTEGER,
          discards_merged INTEGER,
          sectors_discarded INTEGER,
          discard_time_ms INTEGER,
          flushes_completed INTEGER,
          flush_time_ms INTEGER
        );
        CREATE INDEX IF NOT EXISTS block_device_sample_device_time ON block_device_sample(device, observed_at);
        CREATE INDEX IF NOT EXISTS block_device_sample_observed_at ON block_device_sample(observed_at);
        CREATE TABLE IF NOT EXISTS service_cgroup_io_sample (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          host TEXT NOT NULL,
          boot_id TEXT,
          schema_version INTEGER NOT NULL,
          unit TEXT NOT NULL,
          scope TEXT NOT NULL,
          control_group TEXT,
          major INTEGER,
          minor INTEGER,
          rbytes INTEGER,
          wbytes INTEGER,
          rios INTEGER,
          wios INTEGER,
          dbytes INTEGER,
          dios INTEGER
        );
        CREATE INDEX IF NOT EXISTS service_cgroup_io_sample_unit_time ON service_cgroup_io_sample(unit, observed_at);
        CREATE INDEX IF NOT EXISTS service_cgroup_io_sample_device_time ON service_cgroup_io_sample(major, minor, observed_at);
        CREATE TABLE IF NOT EXISTS service_cgroup_pressure_sample (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          host TEXT NOT NULL,
          boot_id TEXT,
          schema_version INTEGER NOT NULL,
          unit TEXT NOT NULL,
          scope TEXT NOT NULL,
          control_group TEXT,
          cpu_some_avg10 REAL,
          cpu_some_avg60 REAL,
          cpu_some_avg300 REAL,
          cpu_some_total_us REAL,
          io_some_avg10 REAL,
          io_some_avg60 REAL,
          io_some_avg300 REAL,
          io_some_total_us REAL,
          io_full_avg10 REAL,
          io_full_avg60 REAL,
          io_full_avg300 REAL,
          io_full_total_us REAL,
          memory_some_avg10 REAL,
          memory_some_avg60 REAL,
          memory_some_avg300 REAL,
          memory_some_total_us REAL,
          memory_full_avg10 REAL,
          memory_full_avg60 REAL,
          memory_full_avg300 REAL,
          memory_full_total_us REAL
        );
        CREATE INDEX IF NOT EXISTS service_cgroup_pressure_sample_unit_time ON service_cgroup_pressure_sample(unit, observed_at);
        CREATE TABLE IF NOT EXISTS cgroup_memory_sample (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          host TEXT NOT NULL,
          boot_id TEXT,
          schema_version INTEGER NOT NULL,
          label TEXT NOT NULL,
          scope TEXT NOT NULL,
          control_group TEXT NOT NULL,
          memory_current_bytes INTEGER,
          memory_peak_bytes INTEGER,
          memory_swap_current_bytes INTEGER,
          memory_swap_peak_bytes INTEGER,
          memory_high_bytes INTEGER,
          memory_max_bytes INTEGER,
          memory_anon_bytes INTEGER,
          memory_file_bytes INTEGER,
          memory_kernel_bytes INTEGER,
          memory_slab_bytes INTEGER,
          memory_sock_bytes INTEGER,
          memory_shmem_bytes INTEGER,
          memory_swapcached_bytes INTEGER,
          memory_zswap_bytes INTEGER,
          memory_zswapped_bytes INTEGER,
          cgroup_populated INTEGER,
          cgroup_frozen INTEGER,
          cgroup_freeze INTEGER,
          memory_events_high INTEGER,
          memory_events_max INTEGER,
          memory_events_oom INTEGER,
          memory_events_oom_kill INTEGER
        );
        CREATE INDEX IF NOT EXISTS cgroup_memory_sample_label_time ON cgroup_memory_sample(label, observed_at);
        CREATE INDEX IF NOT EXISTS cgroup_memory_sample_scope_time ON cgroup_memory_sample(scope, observed_at);
        CREATE TABLE IF NOT EXISTS kill_event (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          host TEXT NOT NULL,
          boot_id TEXT,
          schema_version INTEGER NOT NULL,
          killer TEXT NOT NULL,
          victim_comm TEXT,
          victim_pid INTEGER,
          victim_rss_mib INTEGER,
          cgroup_path TEXT,
          oom_score INTEGER,
          raw_line TEXT NOT NULL,
          journal_cursor TEXT
        );
        CREATE INDEX IF NOT EXISTS kill_event_observed_at ON kill_event(observed_at);
        CREATE INDEX IF NOT EXISTS kill_event_killer_time ON kill_event(killer, observed_at);
        CREATE TABLE IF NOT EXISTS process_io_delta_sample (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          host TEXT NOT NULL,
          boot_id TEXT,
          schema_version INTEGER NOT NULL,
          interval_s REAL NOT NULL,
          pid INTEGER NOT NULL,
          process_start_time_ticks INTEGER NOT NULL,
          comm TEXT,
          exe TEXT,
          command_line TEXT,
          cgroup TEXT,
          unit TEXT,
          scope TEXT,
          read_bytes_delta INTEGER NOT NULL,
          write_bytes_delta INTEGER NOT NULL,
          cancelled_write_bytes_delta INTEGER NOT NULL,
          read_chars_delta INTEGER NOT NULL,
          write_chars_delta INTEGER NOT NULL,
          read_syscalls_delta INTEGER NOT NULL,
          write_syscalls_delta INTEGER NOT NULL,
          total_bytes_delta INTEGER NOT NULL,
          total_syscalls_delta INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS process_io_delta_sample_observed_at ON process_io_delta_sample(observed_at);
        CREATE INDEX IF NOT EXISTS process_io_delta_sample_unit_time ON process_io_delta_sample(unit, observed_at);
        CREATE INDEX IF NOT EXISTS process_io_delta_sample_process_time ON process_io_delta_sample(pid, process_start_time_ticks, observed_at);
        CREATE TABLE IF NOT EXISTS process_memory_sample (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          host TEXT NOT NULL,
          boot_id TEXT,
          schema_version INTEGER NOT NULL,
          pid INTEGER NOT NULL,
          process_start_time_ticks INTEGER NOT NULL,
          comm TEXT,
          exe TEXT,
          command_line TEXT,
          cgroup TEXT,
          unit TEXT,
          scope TEXT,
          rss_kb INTEGER NOT NULL,
          pss_kb INTEGER NOT NULL,
          pss_anon_kb INTEGER,
          pss_file_kb INTEGER,
          pss_shmem_kb INTEGER,
          private_clean_kb INTEGER NOT NULL,
          private_dirty_kb INTEGER NOT NULL,
          shared_clean_kb INTEGER NOT NULL,
          shared_dirty_kb INTEGER NOT NULL,
          swap_kb INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS process_memory_sample_observed_at ON process_memory_sample(observed_at);
        CREATE INDEX IF NOT EXISTS process_memory_sample_unit_time ON process_memory_sample(unit, observed_at);
        CREATE INDEX IF NOT EXISTS process_memory_sample_process_time ON process_memory_sample(pid, process_start_time_ticks, observed_at);
        CREATE TABLE IF NOT EXISTS source_status (
          source TEXT PRIMARY KEY,
          checked_at TEXT NOT NULL,
          status TEXT NOT NULL,
          reason TEXT,
          payload_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS network_sample (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL,
          host TEXT NOT NULL,
          boot_id TEXT,
          schema_version INTEGER NOT NULL,
          interface TEXT NOT NULL,
          gateway_ip TEXT NOT NULL,
          ping_json TEXT NOT NULL DEFAULT '{}',
          bloat_json TEXT,
          iface_json TEXT NOT NULL DEFAULT '{}',
          nic_json TEXT NOT NULL DEFAULT '{}',
          tcp_json TEXT NOT NULL DEFAULT '{}',
          dns_ms INTEGER,
          pmtu_1492 INTEGER,
          conntrack_json TEXT NOT NULL DEFAULT '{}',
          gap_codes_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE UNIQUE INDEX IF NOT EXISTS network_sample_host_observed_at ON network_sample(host, observed_at);
        CREATE INDEX IF NOT EXISTS network_sample_observed_at ON network_sample(observed_at);
        -- Readers ask whether the default-route interface has any sample
        -- with one LIMIT 1 seek; without this they must scan or decline.
        CREATE INDEX IF NOT EXISTS network_sample_interface_observed_at ON network_sample(interface, observed_at);
        CREATE TABLE IF NOT EXISTS filesystem_capacity_sample (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          observed_at TEXT NOT NULL, host TEXT NOT NULL, boot_id TEXT,
          path TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
          mount_id INTEGER, device INTEGER, mount_root TEXT, filesystem_type TEXT,
          source TEXT, filesystem_uuid TEXT,
          f_blocks INTEGER, f_bfree INTEGER, f_bavail INTEGER, f_frsize INTEGER
        );
        CREATE INDEX IF NOT EXISTS filesystem_capacity_observed
          ON filesystem_capacity_sample(observed_at);
        CREATE TABLE IF NOT EXISTS fragmentation_sample (
          id INTEGER PRIMARY KEY,
          observed_at TEXT NOT NULL, host TEXT NOT NULL, boot_id TEXT,
          kind TEXT NOT NULL, data TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS fragmentation_time
          ON fragmentation_sample(kind, observed_at);
        CREATE TABLE IF NOT EXISTS pressure_sample (
          id INTEGER PRIMARY KEY,
          observed_at TEXT NOT NULL, host TEXT NOT NULL, boot_id TEXT,
          incident TEXT NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS pressure_time ON pressure_sample(observed_at);
        CREATE INDEX IF NOT EXISTS pressure_incident
          ON pressure_sample(incident, observed_at);
        """
    )
    ensure_columns(
        conn,
        "metric_sample",
        {
            "cpu_psi_some_avg60": "REAL",
            "cpu_psi_some_avg300": "REAL",
            "cpu_psi_some_total_us": "REAL",
            "io_psi_some_avg60": "REAL",
            "io_psi_some_avg300": "REAL",
            "io_psi_some_total_us": "REAL",
            "io_psi_full_avg60": "REAL",
            "io_psi_full_avg300": "REAL",
            "io_psi_full_total_us": "REAL",
            "memory_psi_some_avg60": "REAL",
            "memory_psi_some_avg300": "REAL",
            "memory_psi_some_total_us": "REAL",
            "memory_psi_full_avg60": "REAL",
            "memory_psi_full_avg300": "REAL",
            "memory_psi_full_total_us": "REAL",
            "mem_total_mb": "INTEGER",
            "mem_anon_mb": "INTEGER",
            "mem_file_cache_mb": "INTEGER",
            "mem_slab_reclaimable_mb": "INTEGER",
            "mem_slab_unreclaimable_mb": "INTEGER",
            "mem_dirty_mb": "INTEGER",
            "mem_writeback_mb": "INTEGER",
            "mem_shmem_mb": "INTEGER",
            "vmstat_workingset_refault_file": "INTEGER",
            "vmstat_workingset_refault_anon": "INTEGER",
            "vmstat_workingset_activate_file": "INTEGER",
            "vmstat_workingset_activate_anon": "INTEGER",
            "vmstat_pgscan_kswapd": "INTEGER",
            "vmstat_pgscan_direct": "INTEGER",
            "vmstat_pgsteal_kswapd": "INTEGER",
            "vmstat_pgsteal_direct": "INTEGER",
            "vmstat_pswpin": "INTEGER",
            "vmstat_pswpout": "INTEGER",
            "vmstat_allocstall_normal": "INTEGER",
            "vmstat_allocstall_movable": "INTEGER",
            "vmstat_oom_kill": "INTEGER",
            "zram_orig_mb": "INTEGER",
            "zram_compr_mb": "INTEGER",
            "zram_mem_used_mb": "INTEGER",
            "swaps_json": "TEXT",
        },
    )
    ensure_columns(
        conn,
        "cgroup_memory_sample",
        {
            "memory_events_high": "INTEGER",
            "memory_events_max": "INTEGER",
            "memory_events_oom": "INTEGER",
            "memory_events_oom_kill": "INTEGER",
        },
    )
    ensure_columns(
        conn,
        "service_state",
        {
            "memory_swap_current_bytes": "INTEGER",
            "restart_count": "INTEGER",
            "memory_anon_bytes": "INTEGER",
            "memory_file_bytes": "INTEGER",
            "memory_kernel_bytes": "INTEGER",
            "memory_slab_bytes": "INTEGER",
            "memory_sock_bytes": "INTEGER",
            "memory_shmem_bytes": "INTEGER",
            "memory_swapcached_bytes": "INTEGER",
            "memory_zswap_bytes": "INTEGER",
            "memory_zswapped_bytes": "INTEGER",
        },
    )
    ensure_columns(
        conn,
        "process_io_delta_sample",
        {
            "command_line": "TEXT",
        },
    )


def ensure_columns(
    conn: sqlite3.Connection, table: str, columns: dict[str, str]
) -> None:
    existing = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, column_type in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {column_type}")


def insert(
    conn: sqlite3.Connection,
    table: str,
    rows: Sequence[Mapping[str, object]],
    *,
    existing: str = "ABORT",
) -> int:
    """Adds rows that all have the same columns; returns how many were added.
    ``existing`` is SQLite's conflict clause for a row already there."""
    if not rows:
        return 0
    columns = list(rows[0])
    return conn.executemany(
        f"INSERT OR {existing} INTO {table} ({', '.join(columns)})"
        f" VALUES ({', '.join(f':{column}' for column in columns)})",
        rows,
    ).rowcount


def set_status(
    conn: sqlite3.Connection, source: str, checked_at: str, payload: object
) -> None:
    """Records that a source was checked and is fine."""
    row = {
        "source": source,
        "checked_at": checked_at,
        "status": "ok",
        "reason": None,
        "payload_json": json.dumps(payload),
    }
    insert(conn, "source_status", [row], existing="REPLACE")
