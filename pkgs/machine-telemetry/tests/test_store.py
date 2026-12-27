"""A recorded segment reads back as it was written, through every reader."""

import json
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest
from machine_telemetry import capacity, collector, ledger, resources, segments, store

# Two rows per table: one with every reading, one with only what a row must
# have. Written once for format version 6; a change here is a format change.
ROWS = json.loads((Path(__file__).parent / "segment-v6.json").read_text())
FIRST, SECOND = "2026-01-05T00:05:10+00:00", "2026-01-05T00:05:20+00:00"
BOOT = datetime.fromisoformat("2026-01-05T00:00:00+00:00").timestamp()


def write(connection: sqlite3.Connection, beat: int) -> None:
    for table, rows in ROWS.items():
        store.insert(connection, table, [rows[beat]])
    connection.commit()


def read(database: Path) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = {table: [] for table in ROWS}

    def visit(connection: sqlite3.Connection, _segment: str, _active: bool) -> None:
        for table, rows in found.items():
            rows += (dict(row) for row in connection.execute(f"SELECT * FROM {table}"))

    segments.visit_history(database, visit)
    for table, rows in found.items():
        # The row id is the database's own, not a reading.
        if "id" not in ROWS[table][0]:
            for row in rows:
                row.pop("id", None)
    return found


def test_the_fixture_covers_every_table_and_column() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        store.init_db(connection)
        tables = {
            name: {row[1] for row in connection.execute(f"PRAGMA table_info({name})")}
            - {"id"}
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
                " AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
    assert {table: set(rows[0]) for table, rows in ROWS.items()} == tables
    assert store.SCHEMA_VERSION == 6


def test_a_sealed_segment_replays_through_the_readers(tmp_path: Path) -> None:
    database = tmp_path / "telemetry.sqlite"
    with (
        collector.writer_guard(database),
        closing(sqlite3.connect(database)) as connection,
    ):
        store.init_db(connection)
        write(connection, 0)
        write(connection, 1)
    segments.seal(
        database,
        store.init_db,
        stamp="20260105T010000Z",
        immutable=lambda path: None,
        holders=lambda path: [],
    )
    found = read(database)
    # A new active file starts with the statuses of the one before.
    found["source_status"] = found["source_status"][:2]
    assert found == ROWS

    metrics, owners, _ = resources.history(database, "boot", BOOT, BOOT + 600)
    assert [row["observed_at"] for row in metrics[0]] == [FIRST, SECOND]
    # The second row has no reading, which is neither zero nor a rate.
    assert metrics[0][1]["vmstat_pswpin"] is None
    assert set(resources.window_rates(metrics[0]).values()) == {None}
    assert list(owners) == [("user.demo", "user", "/demo.slice")]
    history = capacity.read_history(database, FIRST)["rows"]
    assert [row["f_bavail"] for row in history] == [
        ROWS["filesystem_capacity_sample"][0]["f_bavail"],
        None,
    ]
    assert ledger.earlier(database, FIRST) == (None, {})


@pytest.mark.parametrize("kept", [0.0, 0.5, 0.99])
def test_an_interrupted_write_leaves_whole_beats(tmp_path: Path, kept: float) -> None:
    database = tmp_path / "writer" / "telemetry.sqlite"
    log = Path(f"{database}-wal")
    after = tmp_path / "after" / "telemetry.sqlite"
    database.parent.mkdir()
    after.parent.mkdir()
    with closing(sqlite3.connect(database)) as connection:
        store.init_db(connection)
        write(connection, 0)
        whole = log.stat().st_size
        write(connection, 1)
        cut = whole + int((log.stat().st_size - whole) * kept)
        shutil.copy(database, after)
        Path(f"{after}-wal").write_bytes(log.read_bytes()[:cut])
    with collector.writer_guard(after):
        pass
    assert read(after) == {table: rows[:1] for table, rows in ROWS.items()}


def test_a_row_must_state_a_reading_it_lacks() -> None:
    with closing(sqlite3.connect(":memory:")) as connection:
        store.init_db(connection)
        rows = [dict(row) for row in ROWS["kill_event"]]
        del rows[1]["victim_pid"]
        with pytest.raises(sqlite3.Error, match="victim_pid"):
            store.insert(connection, "kill_event", rows)
        with pytest.raises(sqlite3.Error, match="no_such_column"):
            store.insert(connection, "kill_event", [rows[0] | {"no_such_column": 1}])
