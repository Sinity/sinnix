"""Exact filesystem observations and read-only access through the segment owner."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from sinnix_lib.mounts import observe_capacity

from . import segments

INTERVAL_SECONDS = 300
VOLUMES = (
    Path("/realm"),
    Path("/outer-realm"),
    Path("/neo-outer-realm"),
    Path("/mnt/nvme-1tb"),
)
COLUMNS = (
    "observed_at",
    "host",
    "boot_id",
    "path",
    "status",
    "reason",
    "mount_id",
    "device",
    "mount_root",
    "filesystem_type",
    "source",
    "filesystem_uuid",
    "f_blocks",
    "f_bfree",
    "f_bavail",
    "f_frsize",
)


def init_db(connection: sqlite3.Connection) -> None:
    connection.executescript("""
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
    """)


def insert_samples(connection, observed_at, host, boot_id, *, volumes=VOLUMES):
    for path in volumes:
        try:
            row = observe_capacity(path)
        except (OSError, ValueError) as error:
            row = {"path": str(path), "status": "unavailable", "reason": str(error)}
        row.update(observed_at=observed_at, host=host, boot_id=boot_id)
        connection.execute(
            f"INSERT INTO filesystem_capacity_sample ({','.join(COLUMNS)})"
            f" VALUES ({','.join('?' for _ in COLUMNS)})",
            [row.get(column) for column in COLUMNS],
        )


def read_history(database: Path, since: str) -> dict:
    rows, absent = [], []

    def collect(connection: sqlite3.Connection, segment_id: str, active: bool):
        columns = [
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(filesystem_capacity_sample)"
            )
        ]
        if not columns:
            if active:
                raise ValueError("active telemetry has no capacity schema")
            absent.append(segment_id)
        elif columns != ["id", *COLUMNS]:
            raise ValueError(f"invalid capacity schema in {segment_id}")
        else:
            selected = connection.execute(
                "SELECT * FROM filesystem_capacity_sample WHERE observed_at >= ?"
                " ORDER BY observed_at, id LIMIT 100001",
                (since,),
            ).fetchall()
            if len(selected) > 100000:
                raise ValueError("capacity history exceeds the bounded reader")
            rows.extend({**dict(row), "segment_id": segment_id} for row in selected)

    generation = segments.visit_history(database, collect)
    return {
        "schema": "sinnix.capacity-history.v1",
        "status": "observed",
        "rows": sorted(rows, key=lambda row: (row["observed_at"], row["id"])),
        "pre_feature_segments": absent,
        "generation": generation,
    }
