from __future__ import annotations

import os
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPT = (
    Path(os.environ["SINNIX_SQLITE_BACKUP"])
    if "SINNIX_SQLITE_BACKUP" in os.environ
    else Path(__file__).parents[3] / "scripts" / "sinnix-sqlite-backup"
)
# The packaged wrapper fixes PATH. Dependency-fault injection executes its
# exact declared Python payload, while ordinary CLI tests exercise the wrapper.
SCRIPT_MODULE = Path(os.environ.get("SINNIX_SQLITE_BACKUP_MODULE", SCRIPT))


def read_receipt(stdout: str) -> dict[str, str]:
    """Parse the one line a run publishes for the journal to hold."""
    lines = [
        line
        for line in stdout.splitlines()
        if line.startswith("sqlite-backup receipt:")
    ]
    assert len(lines) == 1, stdout
    fields = lines[0].removeprefix("sqlite-backup receipt:").split()
    return dict(field.split("=", 1) for field in fields)


def seed_large_database(path: Path) -> None:
    """A snapshot over FULL_INTEGRITY_PAGE_LIMIT, so it takes the quick_check
    route the live 38 GB database takes. One blob's overflow chain reaches the
    page count cheaply; walking it costs almost nothing."""
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA page_size=512")
        connection.execute("VACUUM")
        connection.execute("CREATE TABLE samples (value BLOB NOT NULL)")
        connection.execute("INSERT INTO samples VALUES (zeroblob(52000000))")
        assert connection.execute("PRAGMA page_count").fetchone()[0] > 100_000


@pytest.fixture(scope="module")
def slow_walk_database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A snapshot whose quick_check spends ~0.2s scanning, an order longer than
    CHECK_POLL_SECONDS, so a deadline or a signal lands inside the walk rather
    than after it. The scan's cost tracks cells rather than pages, which is why
    this is a million narrow rows and not the cheap overflow chain above. Built
    once and only ever opened read-only."""
    path = tmp_path_factory.mktemp("slow-walk") / "telemetry.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA page_size=512")
        connection.execute("VACUUM")
        connection.execute(
            "CREATE TABLE samples (id INTEGER PRIMARY KEY, unit TEXT, value TEXT)"
        )
        connection.executemany(
            "INSERT INTO samples(unit, value) VALUES (?, ?)",
            (
                (f"unit-{index % 97}", f"value-{index}-{'payload' * 6}")
                for index in range(1_000_000)
            ),
        )
        connection.execute("CREATE INDEX samples_unit ON samples(unit, id)")
        assert connection.execute("PRAGMA page_count").fetchone()[0] > 100_000
    return path


def seed_database(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "CREATE TABLE samples (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO samples(value) VALUES (?)",
            ((f"value-{index}",) for index in range(1000)),
        )


def test_backup_completes_against_active_writer_and_decompresses_cleanly(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.sqlite"
    output = tmp_path / "backup.sqlite.zst"
    seed_database(source)
    stop = threading.Event()

    def writer() -> None:
        while not stop.is_set():
            with sqlite3.connect(source, timeout=5) as connection:
                connection.execute("INSERT INTO samples(value) VALUES ('live')")
            time.sleep(0.002)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        result = subprocess.run(
            [str(SCRIPT), str(source), str(output)],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        stop.set()
        thread.join(timeout=5)
    assert result.returncode == 0, result.stderr
    assert output.exists()
    restored = tmp_path / "restored.sqlite"
    subprocess.run(
        ["zstd", "-q", "-d", "-f", str(output), "-o", str(restored)], check=True
    )
    with sqlite3.connect(restored) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("SELECT count(*) FROM samples").fetchone()[0] >= 1000
    assert not list(tmp_path.glob("*.tmp*"))


def test_failed_backup_removes_all_temporary_sidecars(tmp_path: Path) -> None:
    source = tmp_path
    output = tmp_path / "backup.sqlite.zst"
    result = subprocess.run(
        [str(SCRIPT), str(source), str(output)],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert not list(tmp_path.glob("*.tmp*"))


def test_backup_preserves_other_invocations_sidecars(
    tmp_path: Path,
) -> None:
    # Age cannot establish that another invocation is terminal. Even old
    # scratch belongs to its creator, not to this publication.
    source = tmp_path / "source.sqlite"
    output = tmp_path / "telemetry-later.sqlite.zst"
    seed_database(source)
    orphan = tmp_path / "telemetry-earlier.sqlite.tmp-journal"
    orphan.write_bytes(b"stale")
    old = time.time() - 7200
    os.utime(orphan, (old, old))

    result = subprocess.run(
        [str(SCRIPT), str(source), str(output)],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert output.exists()
    assert orphan.read_bytes() == b"stale"


def test_backup_of_a_parked_walless_database_succeeds(tmp_path: Path) -> None:
    """Native acquisition supports a checkpointed source without sidecars."""
    source = tmp_path / "parked.sqlite"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE t (x INTEGER)")
        connection.execute("INSERT INTO t VALUES (1)")
    assert not Path(f"{source}-wal").exists()
    output = tmp_path / "parked.sqlite.zst"
    result = subprocess.run(
        [str(SCRIPT), str(source), str(output)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert output.exists() and output.stat().st_size > 0


def test_immutable_snapshot_source_is_compressed_without_copy(tmp_path: Path) -> None:
    source = tmp_path / "snapshot" / "telemetry.sqlite"
    source.parent.mkdir()
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE t (x INTEGER)")
        connection.execute("INSERT INTO t VALUES (1)")
    output = tmp_path / "snapshot.sqlite.zst"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    cp = fake_bin / "cp"
    cp.write_text("#!/bin/sh\nexit 99\n")
    cp.chmod(0o755)
    result = subprocess.run(
        [str(SCRIPT), "--immutable-source", str(source), str(output)],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"},
    )
    assert result.returncode == 0, result.stderr
    assert output.exists()
    receipt = read_receipt(result.stdout)
    assert receipt["check"] == "integrity_check"
    assert receipt["verdict"] == "ok"
    assert receipt["archive_check"] == "zstd-t:ok"
    assert receipt["restore_check"] == "zstd-t:ok"
    assert receipt["source_open"] == "integrity_check:ok"
    assert receipt["structural_check"] == "ok"
    assert receipt["archive"] == str(output)
    assert int(receipt["archive_bytes"]) == output.stat().st_size
    assert not list(tmp_path.glob("*.tmp*"))


def test_immutable_snapshot_source_rejects_wal_sidecar(tmp_path: Path) -> None:
    source = tmp_path / "telemetry.sqlite"
    seed_database(source)
    with sqlite3.connect(source) as connection:
        connection.execute("INSERT INTO samples(value) VALUES ('uncheckpointed')")
    assert Path(f"{source}-wal").exists()
    result = subprocess.run(
        [str(SCRIPT), "--immutable-source", str(source), str(tmp_path / "out.zst")],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "must not have a WAL" in result.stderr


def test_immutable_snapshot_source_accepts_empty_wal_sidecar(tmp_path: Path) -> None:
    source = tmp_path / "telemetry.sqlite"
    seed_database(source)
    Path(f"{source}-wal").write_bytes(b"")

    result = subprocess.run(
        [str(SCRIPT), "--immutable-source", str(source), str(tmp_path / "out.zst")],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_immutable_large_snapshot_rejects_corruption(tmp_path: Path) -> None:
    """A corrupt page must stop publication, not merely be noted.

    Mutation: replacing quick_check with schema_version accepts the corrupt
    overflow page, because page one, which stores the schema, is intact.
    """
    source = tmp_path / "telemetry.sqlite"
    seed_large_database(source)
    output = tmp_path / "out.zst"

    # Page three is part of the BLOB's overflow chain. Point it at itself while
    # preserving the schema page, so schema_version succeeds but quick_check
    # reports the malformed chain.
    with source.open("r+b") as database:
        database.seek(2 * 512)
        database.write((3).to_bytes(4, byteorder="big"))

    result = subprocess.run(
        [str(SCRIPT), "--immutable-source", str(source), str(output)],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode != 0
    assert "quick_check(1) failed" in result.stderr
    assert not output.exists()
    assert not list(tmp_path.glob("*.tmp*"))


def test_header_mode_publishes_a_qualified_backup_without_a_page_walk(
    tmp_path: Path,
) -> None:
    source = tmp_path / "telemetry.sqlite"
    seed_large_database(source)
    output = tmp_path / "out.zst"
    # The header and schema remain readable while an overflow page is corrupt.
    # Header mode may preserve those bytes, but must not claim page integrity.
    with source.open("r+b") as database:
        database.seek(2 * 512)
        database.write((3).to_bytes(4, byteorder="big"))

    result = subprocess.run(
        [
            str(SCRIPT),
            "--immutable-source",
            "--check-mode",
            "header",
            str(source),
            str(output),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    receipt = read_receipt(result.stdout)
    assert receipt["check"] == "schema_header"
    assert receipt["verdict"] == "limited"
    assert receipt["archive_check"] == "zstd-t:ok"
    assert receipt["restore_check"] == "zstd-t:ok"
    assert receipt["source_open"] == "schema_header:limited"
    assert receipt["structural_check"] == "not_run"
    assert output.is_file()


def test_independent_check_reports_corruption_without_changing_daily_artifact(
    tmp_path: Path,
) -> None:
    """The independent walk must fail on damage a daily header check accepts."""
    source = tmp_path / "telemetry.sqlite"
    seed_large_database(source)
    output = tmp_path / "daily.zst"
    with source.open("r+b") as database:
        database.seek(2 * 512)
        database.write((3).to_bytes(4, byteorder="big"))
    daily = subprocess.run(
        [
            str(SCRIPT),
            "--immutable-source",
            "--check-mode",
            "header",
            str(source),
            str(output),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert daily.returncode == 0, daily.stderr
    original = output.read_bytes()

    verification = subprocess.run(
        [
            str(SCRIPT),
            "--immutable-source",
            "--verify-only",
            "--check-budget-seconds",
            "60",
            str(source),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert verification.returncode == 1
    assert "quick_check(1) failed" in verification.stderr
    assert output.read_bytes() == original
    assert not list(tmp_path.glob("*.tmp*"))


def test_independent_check_emits_structural_receipt_without_new_backup(
    tmp_path: Path,
) -> None:
    """A valid frozen source exercises the verification-only success path."""
    source = tmp_path / "telemetry.sqlite"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE samples (value INTEGER)")
        connection.execute("INSERT INTO samples VALUES (1)")
    result = subprocess.run(
        [
            str(SCRIPT),
            "--immutable-source",
            "--verify-only",
            "--check-budget-seconds",
            "60",
            str(source),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "check=integrity_check verdict=ok" in result.stdout
    assert "structural_check=ok" in result.stdout
    assert sorted(tmp_path.iterdir()) == [source]


def test_copied_large_database_rejects_corruption(tmp_path: Path) -> None:
    """The copying route walks the copy before publishing, like the immutable route.

    Mutation: reading schema_version instead of walking the copy accepts the
    corrupt overflow page, because page one is intact.
    """
    source = tmp_path / "source.db"
    seed_large_database(source)
    output = tmp_path / "out.zst"
    with source.open("r+b") as database:
        database.seek(2 * 512)
        database.write((3).to_bytes(4, byteorder="big"))

    result = subprocess.run(
        [str(SCRIPT), str(source), str(output)],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode != 0
    assert "quick_check(1) failed" in result.stderr
    assert not output.exists()
    assert not list(tmp_path.glob("*.tmp*"))


def test_integrity_walk_stops_when_it_outlasts_its_budget(
    tmp_path: Path, slow_walk_database: Path
) -> None:
    """The walk is bounded, and exhausting the bound publishes nothing.

    This also pins the mechanism: dropping either the watchdog's deadline arm
    or its connection.interrupt() call lets the walk run to completion and
    publish, because a progress handler cannot end a scan in flight.
    """
    source = slow_walk_database
    output = tmp_path / "out.zst"

    result = subprocess.run(
        [
            str(SCRIPT),
            "--immutable-source",
            "--check-budget-seconds",
            "0.01",
            str(source),
            str(output),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 1
    assert "exceeded its integrity budget" in result.stderr
    assert not output.exists()
    assert not list(tmp_path.glob("*.tmp*"))


def test_run_answers_sigterm_once_the_walk_has_started(
    tmp_path: Path, slow_walk_database: Path
) -> None:
    """Signalling after the walk announces itself must end the run cleanly.

    Waiting for that line is what makes this deterministic: it is printed after
    the signal handlers are installed, so the run cancels rather than dying on
    the default SIGTERM disposition.
    """
    source = slow_walk_database
    output = tmp_path / "out.zst"

    process = subprocess.Popen(
        [str(SCRIPT), "--immutable-source", str(source), str(output)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout
    assert "quick_check(1)" in process.stdout.readline()
    process.send_signal(signal.SIGTERM)
    _, errors = process.communicate(timeout=30)

    assert process.returncode == 143, errors
    assert "cancelled" in errors
    assert not output.exists()
    assert not list(tmp_path.glob("*.tmp*"))


def test_run_check_interrupts_a_native_sqlite_statement_on_sigterm(
    tmp_path: Path,
) -> None:
    """The wakeup fd interrupts SQLite while Python is blocked in execute()."""
    helper = tmp_path / "interrupt.py"
    helper.write_text(
        f"""import runpy, signal, sqlite3
module = runpy.run_path({str(SCRIPT_MODULE)!r})
signal.signal(signal.SIGTERM, module["request_cancel"])
with module["cancellation_wakeup"]():
    connection = sqlite3.connect(":memory:")
    print("ready", flush=True)
    try:
        module["run_check"](
            connection,
            "WITH RECURSIVE numbers(value) AS ("
            "SELECT 0 UNION ALL SELECT value + 1 FROM numbers "
            "WHERE value < 2000000000) SELECT sum(value) FROM numbers",
            None,
        )
    except module["BackupCancelled"]:
        print("cancelled", flush=True)
        raise SystemExit(143)
    raise SystemExit("query unexpectedly completed")
"""
    )
    process = subprocess.Popen(
        ["python3", str(helper)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout
        assert select.select([process.stdout], [], [], 10)[0], "helper did not start"
        assert process.stdout.readline().strip() == "ready"
        time.sleep(0.05)
        process.send_signal(signal.SIGTERM)
        output, errors = process.communicate(timeout=10)

        assert process.returncode == 143, (output, errors)
        assert "cancelled" in output
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


def test_cancellation_during_compression_leaves_no_partial_artifact(
    tmp_path: Path,
) -> None:
    """Cancellation removes this invocation's partially compressed scratch."""
    source = tmp_path / "telemetry.sqlite"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE samples (value TEXT NOT NULL)")
    output = tmp_path / "out.zst"
    partial = tmp_path / "compression-ready"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    zstd = fake_bin / "zstd"
    # exec so the sleeping compressor is the direct child holding the pipes,
    # as the real zstd is; otherwise an orphan outlives the cancelled run and
    # the test waits on it rather than on the run.
    zstd.write_text(
        f'#!/bin/sh\nfor arg do target="$arg"; done\nprintf partial > "$target"\ntouch "{partial}"\nexec sleep 60\n'
    )
    zstd.chmod(0o755)

    process = subprocess.Popen(
        [str(SCRIPT_MODULE), "--immutable-source", str(source), str(output)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"},
    )
    deadline = time.time() + 15
    while not partial.exists() and time.time() < deadline:
        time.sleep(0.02)
    assert partial.exists(), "compression stub never started"
    process.send_signal(signal.SIGTERM)
    _, errors = process.communicate(timeout=15)

    assert process.returncode == 143, errors
    assert not output.exists()
    assert not list(tmp_path.glob(".sqlite-backup-*"))


def test_publication_requires_the_archive_to_decompress(tmp_path: Path) -> None:
    """zstd exiting zero is not proof the artifact restores.

    The stub compresses for real and then flips a byte, so only an explicit
    test of the frame catches it. Mutation: dropping the `zstd -t` call
    publishes the corrupted archive.
    """
    source = tmp_path / "telemetry.sqlite"
    seed_database(source)
    with sqlite3.connect(source) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    Path(f"{source}-wal").unlink(missing_ok=True)
    output = tmp_path / "out.zst"
    real_zstd = shutil.which("zstd")
    assert real_zstd
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    zstd = fake_bin / "zstd"
    zstd.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = "-t" ]; then exec {real_zstd} "$@"; fi\n'
        f'{real_zstd} "$@" || exit $?\n'
        'out=""; prev=""\n'
        'for arg in "$@"; do\n'
        '  if [ "$prev" = "-o" ]; then out="$arg"; fi\n'
        '  prev="$arg"\n'
        "done\n"
        "printf '\\377' | dd of=\"$out\" bs=1 "
        'seek="$(( $(stat -c %s "$out") / 2 ))" conv=notrunc status=none\n'
    )
    zstd.chmod(0o755)

    result = subprocess.run(
        [str(SCRIPT_MODULE), "--immutable-source", str(source), str(output)],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"},
        timeout=60,
    )

    assert result.returncode != 0
    assert not output.exists()
    assert not list(tmp_path.glob("*.tmp*"))


def test_large_snapshot_receipt_records_the_quick_check_verdict(tmp_path: Path) -> None:
    """One live run must be readable back from the journal.

    Mutation: dropping the receipt line, or recording a check the run did not
    perform, fails this.
    """
    source = tmp_path / "telemetry.sqlite"
    seed_large_database(source)
    output = tmp_path / "out.zst"

    result = subprocess.run(
        [str(SCRIPT), "--immutable-source", str(source), str(output)],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    receipt = read_receipt(result.stdout)
    assert receipt["check"] == "quick_check(1)"
    assert receipt["verdict"] == "ok"
    assert receipt["archive_check"] == "zstd-t:ok"
    assert receipt["source"] == str(source)
    assert int(receipt["source_bytes"]) == source.stat().st_size
    assert int(receipt["archive_bytes"]) == output.stat().st_size
    assert float(receipt["check_seconds"]) >= 0
    assert float(receipt["compress_seconds"]) >= 0


def test_immutable_snapshot_does_not_publish_when_compression_fails(
    tmp_path: Path,
) -> None:
    source = tmp_path / "telemetry.sqlite"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE samples (value TEXT NOT NULL)")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    zstd = fake_bin / "zstd"
    zstd.write_text("#!/bin/sh\nexit 99\n")
    zstd.chmod(0o755)
    output = tmp_path / "out.zst"

    result = subprocess.run(
        [str(SCRIPT_MODULE), "--immutable-source", str(source), str(output)],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"},
    )

    assert result.returncode != 0
    assert not output.exists()


def test_live_backup_keeps_native_selected_cut(tmp_path: Path, monkeypatch) -> None:
    import runpy

    helper = runpy.run_path(str(SCRIPT_MODULE))
    source = tmp_path / "source.sqlite"
    writer = sqlite3.connect(source)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE t(value)")
    writer.executemany("INSERT INTO t VALUES (?)", [("a",), ("b",)])
    writer.commit()
    original_connect = sqlite3.connect

    class CutConnection(sqlite3.Connection):
        def backup(self, target, **kwargs):
            writer.execute("INSERT INTO t VALUES ('later')")
            writer.commit()
            return super().backup(target, **kwargs)

    def connect(database, *args, **kwargs):
        if database == source.as_uri() + "?mode=ro":
            kwargs["factory"] = CutConnection
        return original_connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", connect)
    output = tmp_path / "selected.sqlite.zst"
    try:
        helper["backup_database"](source, output)
        restored = tmp_path / "restored.sqlite"
        subprocess.run(
            ["zstd", "-q", "-d", str(output), "-o", str(restored)], check=True
        )
        with original_connect(restored) as connection:
            assert connection.execute("SELECT value FROM t").fetchall() == [
                ("a",),
                ("b",),
            ]
            assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert writer.execute("SELECT count(*) FROM t").fetchone() == (3,)
    finally:
        writer.close()


def test_immutable_uri_checks_the_actual_archived_object(tmp_path: Path) -> None:
    prefix = tmp_path / "source"
    seed_database(prefix)
    actual = tmp_path / "source#? with space.sqlite"
    seed_database(actual)
    connection = sqlite3.connect(actual)
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.close()
    output = tmp_path / "archive.zst"
    result = subprocess.run(
        [str(SCRIPT), str(actual), str(output), "--immutable-source"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    restored = tmp_path / "restored.sqlite"
    subprocess.run(["zstd", "-q", "-d", str(output), "-o", str(restored)], check=True)
    with sqlite3.connect(restored) as connection:
        assert connection.execute("SELECT count(*) FROM samples").fetchone() == (1000,)
    retained = output.read_bytes()
    actual.write_bytes(b"not a SQLite database")
    for args in (
        [str(output), "--immutable-source"],
        ["--immutable-source", "--verify-only", "--check-budget-seconds", "10"],
    ):
        result = subprocess.run(
            [str(SCRIPT), str(actual), *args], capture_output=True, text=True
        )
        assert result.returncode != 0
        assert output.read_bytes() == retained


def test_overlapping_backup_cleanup_keeps_outer_scratch(tmp_path: Path) -> None:
    import runpy

    helper = runpy.run_path(str(SCRIPT_MODULE))
    source = tmp_path / "source.sqlite"
    seed_database(source)
    output = tmp_path / "shared.sqlite.zst"
    backup = helper["backup_database"]
    globals_ = backup.__globals__
    original_compress = globals_["compress"]
    nested = False

    def compress_with_overlap(raw, compressed):
        nonlocal nested
        if not nested:
            nested = True
            backup(source, output)
            assert raw.is_file()
            assert raw.parent.is_dir()
        original_compress(raw, compressed)

    globals_["compress"] = compress_with_overlap
    backup(source, output)
    assert output.is_file()
    assert not list(tmp_path.glob(".sqlite-backup-*"))


def test_acquisition_failure_preserves_selected_archive(tmp_path: Path) -> None:
    import runpy

    helper = runpy.run_path(str(SCRIPT_MODULE))
    source = tmp_path / "source.sqlite"
    seed_database(source)
    output = tmp_path / "archive.zst"
    output.write_bytes(b"previous archive")
    with pytest.raises(RuntimeError, match="acquisition exceeded"):
        helper["backup_database"](source, output, acquire_budget_seconds=1e-12)
    assert output.read_bytes() == b"previous archive"
    assert not list(tmp_path.glob(".sqlite-backup-*"))


@pytest.mark.parametrize("budget", ["nan", "inf", "-inf", "-1"])
@pytest.mark.parametrize("verify_only", [False, True])
def test_invalid_check_budget_refused_before_source_access(
    tmp_path, budget, verify_only
):
    command = [
        str(SCRIPT),
        str(tmp_path / "absent.sqlite"),
        "--immutable-source",
        f"--check-budget-seconds={budget}",
    ]
    command += ["--verify-only"] if verify_only else [str(tmp_path / "output.zst")]
    result = subprocess.run(command, capture_output=True, text=True, timeout=5)
    assert result.returncode == 2
    assert "--check-budget-seconds must be finite and nonnegative" in result.stderr
    assert not (tmp_path / "output.zst").exists()


@pytest.mark.parametrize("failure", [None, "frame", "sqlite", "limit"])
def test_compressed_restore_checks_real_frame_and_sqlite(tmp_path, failure):
    source = tmp_path / "source.sqlite"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE sample(value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('retained payload')")
    if failure == "sqlite":
        data = bytearray(source.read_bytes())
        with sqlite3.connect(source) as connection:
            page_size = connection.execute("PRAGMA page_size").fetchone()[0]
            rootpage = connection.execute(
                "SELECT rootpage FROM sqlite_master WHERE name='sample'"
            ).fetchone()[0]
        # Damage the real table b-tree while retaining the valid SQLite header.
        data[(rootpage - 1) * page_size] = 0xFF
        assert data[:16] == b"SQLite format 3\x00"
        source.write_bytes(data)
    before = source.read_bytes()
    archive = tmp_path / "source.zst"
    subprocess.run(["zstd", "-q", str(source), "-o", str(archive)], check=True)
    if failure == "frame":
        data = bytearray(archive.read_bytes())
        data[-1] ^= 1
        archive.write_bytes(data)
    archive_before = archive.read_bytes()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    result = subprocess.run(
        [
            str(SCRIPT),
            str(archive),
            "--immutable-source",
            "--verify-only",
            "--compressed-source",
            "--max-restore-bytes",
            str(1 if failure == "limit" else 1024 * 1024),
            "--check-budget-seconds",
            "10",
        ],
        env={**os.environ, "TMPDIR": str(scratch)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert source.read_bytes() == before and archive.read_bytes() == archive_before
    assert list(scratch.iterdir()) == []
    if failure is None:
        import hashlib

        assert result.returncode == 0, result.stderr
        assert "structural_check=ok" in result.stdout
        assert (
            f"archive_sha256={hashlib.sha256(archive_before).hexdigest()}"
            in result.stdout
        )
        assert f"restored_bytes={len(before)}" in result.stdout
        assert f"restored_sha256={hashlib.sha256(before).hexdigest()}" in result.stdout
    else:
        assert result.returncode != 0
        assert "sqlite-backup restore receipt:" not in result.stdout


@pytest.mark.parametrize("stop", ["cancel", "deadline"])
@pytest.mark.parametrize("close_stdout", [False, True])
@pytest.mark.parametrize("ignore_term", [False, True])
def test_compressed_restore_stops_its_decoder(
    tmp_path, stop, close_stdout, ignore_term
):
    archive = tmp_path / "retained.zst"
    archive.write_bytes(b"unchanged archive")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    pidfile = tmp_path / "decoder.pid"
    decoder = tmp_path / "zstd"
    decoder.write_text(
        f"#!{sys.executable}\nimport os, signal, time\nfrom pathlib import Path\n"
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignore_term else "")
        + "os.write(1, b'x')\n"
        + ("os.close(1)\n" if close_stdout else "")
        + f"Path({str(pidfile)!r}).write_text(str(os.getpid()))\n"
        + "time.sleep(30)\n"
    )
    decoder.chmod(0o700)
    process = subprocess.Popen(
        [
            str(SCRIPT_MODULE),
            str(archive),
            "--immutable-source",
            "--verify-only",
            "--compressed-source",
            "--max-restore-bytes",
            "1048576",
            "--acquire-budget-seconds",
            "0.5" if stop == "deadline" else "10",
            "--check-budget-seconds",
            "10",
        ],
        env={
            **os.environ,
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "TMPDIR": str(scratch),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        until = time.monotonic() + 5
        while (
            not pidfile.exists() and process.poll() is None and time.monotonic() < until
        ):
            time.sleep(0.01)
        assert pidfile.exists(), (
            process.communicate(timeout=5)
            if process.poll() is not None
            else "decoder did not report startup within five seconds"
        )
        if stop == "cancel":
            if close_stdout:
                time.sleep(0.1)
            process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=5)
        assert process.returncode == (143 if stop == "cancel" else 1), stderr
        with pytest.raises(ProcessLookupError):
            os.kill(int(pidfile.read_text()), 0)
        assert list(scratch.iterdir()) == []
        assert archive.read_bytes() == b"unchanged archive"
        assert "sqlite-backup restore receipt:" not in stdout
    finally:
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            try:
                process.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)


def test_structural_walk_disables_mmap_read_amplification(tmp_path, monkeypatch):
    import runpy

    helper = runpy.run_path(str(SCRIPT_MODULE))
    path = tmp_path / "scattered.sqlite"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE sample(value INTEGER)")
        connection.execute("INSERT INTO sample VALUES (1)")
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA mmap_size=1048576").fetchone()[0] > 0
        original = helper["run_check"]

        def check_without_mapping(connection, statement, deadline):
            assert connection.execute("PRAGMA mmap_size").fetchone()[0] == 0
            return original(connection, statement, deadline)

        monkeypatch.setitem(
            helper["check_immutable_snapshot"].__globals__,
            "run_check",
            check_without_mapping,
        )
        assert helper["check_immutable_snapshot"](
            connection, None, mode="structural"
        ) == ("integrity_check", "ok")


@pytest.mark.parametrize("route", ["backup", "verify"])
@pytest.mark.parametrize("kind", ["fifo", "dangling_link", "empty_link"])
def test_immutable_source_rejects_nonregular_wal(tmp_path, route, kind):
    import runpy

    helper = runpy.run_path(str(SCRIPT_MODULE))
    source = tmp_path / "source.sqlite"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE sample(value INTEGER)")
    sidecar = Path(f"{source}-wal")
    if kind == "fifo":
        os.mkfifo(sidecar)
    else:
        target = tmp_path / "sidecar-target"
        if kind == "empty_link":
            target.touch()
        sidecar.symlink_to(target)
    output = tmp_path / "backup.zst"
    before = source.read_bytes()
    with pytest.raises(RuntimeError, match="must not have a WAL"):
        if route == "backup":
            helper["backup_database"](source, output, immutable_source=True)
        else:
            helper["verify_immutable_source"](source, 1)
    assert not output.exists()
    assert source.read_bytes() == before


@pytest.mark.parametrize("route", ["backup", "verify"])
def test_immutable_source_reports_unavailable_wal(tmp_path, monkeypatch, route):
    import runpy

    helper = runpy.run_path(str(SCRIPT_MODULE))
    source = tmp_path / "source.sqlite"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE sample(value INTEGER)")
    sidecar = Path(f"{source}-wal")
    output = tmp_path / "backup.zst"
    for name in ("stat", "lstat"):
        original = getattr(os, name)

        def guarded(path, *args, _original=original, **kwargs):
            if not isinstance(path, int) and Path(path) == sidecar:
                raise PermissionError(13, "sidecar unavailable", str(sidecar))
            return _original(path, *args, **kwargs)

        monkeypatch.setattr(os, name, guarded)
    with pytest.raises(PermissionError, match="sidecar unavailable"):
        if route == "backup":
            helper["backup_database"](source, output, immutable_source=True)
        else:
            helper["verify_immutable_source"](source, 1)
    assert not output.exists()


@pytest.mark.parametrize("route", ["verify", "immutable_backup", "live_backup"])
@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_backup_rejects_nonregular_source_before_open(tmp_path, route, kind):
    source = tmp_path / "source.sqlite"
    if kind == "fifo":
        os.mkfifo(source)
    else:
        source.mkdir()
    before = source.stat()
    output = tmp_path / "output.zst"
    args = [str(SCRIPT), "--check-budget-seconds", "0.1"]
    if route != "live_backup":
        args.append("--immutable-source")
    if route == "verify":
        args.extend(["--verify-only", str(source)])
    else:
        args.extend([str(source), str(output)])
    result = subprocess.run(args, capture_output=True, text=True, timeout=5)
    assert result.returncode == 1, result.stderr
    assert "source must be a regular file" in result.stderr
    assert "receipt:" not in result.stdout
    assert not output.exists()
    after = source.stat()
    assert (before.st_ino, before.st_mode, before.st_size, before.st_mtime_ns) == (
        after.st_ino,
        after.st_mode,
        after.st_size,
        after.st_mtime_ns,
    )


@pytest.mark.parametrize("mode", ["structural", "header"])
def test_walk_read_advice_is_scoped_to_open_main_database(tmp_path, monkeypatch, mode):
    import runpy

    helper = runpy.run_path(str(SCRIPT_MODULE))
    main = tmp_path / "sample.sqlite"
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other = other_dir / "sample.sqlite"
    for path in (main, other):
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE sample(value TEXT)")
            connection.execute("INSERT INTO sample VALUES ('synthetic')")
        connection.close()
    before = {path: path.read_bytes() for path in (main, other)}
    advised = []
    original = os.posix_fadvise

    def observe(fd, offset, length, advice):
        info = os.fstat(fd)
        advised.append((info.st_dev, info.st_ino, offset, length, advice))
        return original(fd, offset, length, advice)

    monkeypatch.setattr(os, "posix_fadvise", observe)
    with sqlite3.connect(main) as connection:
        connection.execute("ATTACH DATABASE ? AS unrelated", (str(other),))
        check, verdict = helper["check_immutable_snapshot"](connection, None, mode=mode)
    connection.close()
    assert verdict == ("ok" if mode == "structural" else "limited")
    if mode == "structural":
        identity = main.stat()
        assert advised == [
            (identity.st_dev, identity.st_ino, 0, 0, os.POSIX_FADV_RANDOM)
        ]
        assert check == "integrity_check"
    else:
        assert advised == []
    assert {path: path.read_bytes() for path in before} == before


def test_unsupported_read_advice_does_not_hide_integrity_verdict(
    tmp_path, monkeypatch, capsys
):
    import errno
    import runpy

    helper = runpy.run_path(str(SCRIPT_MODULE))
    main = tmp_path / "sample.sqlite"
    with sqlite3.connect(main) as connection:
        connection.execute("CREATE TABLE sample(value TEXT)")
    connection.close()
    before = main.read_bytes()

    def unsupported(*_args):
        raise OSError(errno.EOPNOTSUPP, "synthetic unsupported advice")

    monkeypatch.setattr(os, "posix_fadvise", unsupported)
    with sqlite3.connect(main) as connection:
        assert helper["check_immutable_snapshot"](
            connection, None, mode="structural"
        ) == ("integrity_check", "ok")
    connection.close()
    assert "read advice unavailable" in capsys.readouterr().err
    assert main.read_bytes() == before


def receipt_fixture(tmp_path):
    import runpy

    helper = runpy.run_path(str(SCRIPT_MODULE))
    source = tmp_path / "source.sqlite"
    with sqlite3.connect(source) as connection:
        connection.execute("CREATE TABLE sample(value INTEGER)")
    return helper, source, tmp_path / "proof.json"


def test_verification_receipt_binds_exact_bytes_privately(tmp_path):
    import hashlib
    import json

    helper, source, receipt = receipt_fixture(tmp_path)
    before = source.read_bytes()
    helper["verify_immutable_source"](source, 5, receipt)
    proof = json.loads(receipt.read_text())
    assert proof["schema"] == "sinnix-sqlite-verification-v1"
    assert proof["source_sha256"] == hashlib.sha256(before).hexdigest()
    assert proof["source_bytes"] == len(before)
    assert proof["source_observation"]["ino"] == source.stat().st_ino
    assert proof["check"] == "integrity_check"
    assert proof["verdict"] == proof["structural_check"] == "ok"
    assert receipt.stat().st_mode & 0o777 == 0o600
    assert source.read_bytes() == before


@pytest.mark.parametrize("kind", ["source", "hardlink", "symlink", "directory"])
def test_verification_receipt_refuses_source_alias_and_nonregular_output(
    tmp_path, kind
):
    helper, source, receipt = receipt_fixture(tmp_path)
    before = source.read_bytes()
    if kind == "source":
        receipt = source
    elif kind == "hardlink":
        receipt.hardlink_to(source)
    elif kind == "symlink":
        receipt.symlink_to(source)
    else:
        receipt.mkdir()
    with pytest.raises(RuntimeError, match="receipt must"):
        helper["verify_immutable_source"](source, 5, receipt)
    assert source.read_bytes() == before


@pytest.mark.parametrize(
    "failure", ["corruption", "mutation", "cancel", "deadline", "publish"]
)
def test_verification_receipt_failure_preserves_previous(
    tmp_path, monkeypatch, failure
):
    helper, source, receipt = receipt_fixture(tmp_path)
    receipt.write_text("previous verified proof\n")
    scope = helper["verify_immutable_source"].__globals__
    if failure == "corruption":
        source.write_bytes(b"not a database")
        expected = sqlite3.DatabaseError
    elif failure == "publish":

        def refuse(*args):
            raise OSError("publication refused")

        monkeypatch.setattr(os, "replace", refuse)
        expected = OSError
    else:
        original = helper["check_immutable_snapshot"]

        def after_check(*args, **kwargs):
            result = original(*args, **kwargs)
            if failure == "mutation":
                with source.open("ab") as stream:
                    stream.write(b"changed")
            elif failure == "cancel":
                scope["cancel_requested"] = True
            else:
                monkeypatch.setattr(time, "monotonic", lambda: float("inf"))
            return result

        monkeypatch.setitem(scope, "check_immutable_snapshot", after_check)
        expected = helper["BackupCancelled"] if failure == "cancel" else RuntimeError
    with pytest.raises(expected):
        helper["verify_immutable_source"](source, 5, receipt)
    assert receipt.read_text() == "previous verified proof\n"
    assert not list(tmp_path.glob(".sqlite-verification-*"))


def test_verification_receipt_cli_requires_raw_verify_mode(tmp_path):
    helper, source, receipt = receipt_fixture(tmp_path)
    result = subprocess.run(
        [
            str(SCRIPT),
            str(source),
            str(tmp_path / "backup.zst"),
            "--verification-receipt",
            str(receipt),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "requires raw --verify-only" in result.stderr
    assert not receipt.exists()


@pytest.mark.parametrize("failure", ["cancel", "deadline"])
def test_verification_receipt_interrupts_digest_without_publication(
    tmp_path, monkeypatch, failure
):
    helper, source, receipt = receipt_fixture(tmp_path)
    scope = helper["verify_immutable_source"].__globals__
    real_digest = scope["hashlib"].sha256

    class InterruptingDigest:
        def __init__(self):
            self.digest = real_digest()

        def update(self, block):
            self.digest.update(block)
            if failure == "cancel":
                scope["cancel_requested"] = True
            else:
                monkeypatch.setattr(time, "monotonic", lambda: float("inf"))

        def hexdigest(self):
            return self.digest.hexdigest()

    monkeypatch.setattr(scope["hashlib"], "sha256", InterruptingDigest)
    expected = helper["BackupCancelled"] if failure == "cancel" else RuntimeError
    with pytest.raises(expected):
        helper["verify_immutable_source"](source, 5, receipt)
    assert not receipt.exists()


def test_verification_receipt_cli_publishes_success(tmp_path):
    import json

    _, source, receipt = receipt_fixture(tmp_path)
    result = subprocess.run(
        [
            str(SCRIPT),
            str(source),
            "--immutable-source",
            "--verify-only",
            "--check-budget-seconds",
            "5",
            "--verification-receipt",
            str(receipt),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(receipt.read_text())["structural_check"] == "ok"


def test_verify_only_without_a_budget_runs_to_completion(tmp_path: Path) -> None:
    source = tmp_path / "sealed.sqlite"
    with sqlite3.connect(source) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("CREATE TABLE sample(value INTEGER)")
        connection.execute("INSERT INTO sample VALUES (1)")
    connection.close()
    result = subprocess.run(
        [str(SCRIPT), str(source), "--immutable-source", "--verify-only"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "structural_check=ok" in result.stdout


@pytest.mark.parametrize("immutable", [False, True])
@pytest.mark.parametrize("kind", ["source", "wal", "journal", "hardlink", "symlink"])
def test_archive_publication_refuses_to_replace_its_source(tmp_path, immutable, kind):
    source = tmp_path / "source.sqlite"
    with sqlite3.connect(source) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("CREATE TABLE sample(value INTEGER)")
        connection.execute("INSERT INTO sample VALUES (1)")
    before = source.read_bytes()
    output = tmp_path / "archive.sqlite.zst"
    if kind == "source":
        output = source
    elif kind == "wal":
        output = tmp_path / "source.sqlite-wal"
    elif kind == "journal":
        output = tmp_path / "source.sqlite-journal"
    elif kind == "hardlink":
        output.hardlink_to(source)
    else:
        output.symlink_to(source)
    result = subprocess.run(
        [
            str(SCRIPT),
            *(["--immutable-source"] if immutable else []),
            str(source),
            str(output),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, result.stderr
    assert (
        "must not replace its source" in result.stderr
        or "separate regular file" in result.stderr
    )
    assert source.read_bytes() == before
    assert not (tmp_path / "source.sqlite-wal").exists() or kind != "wal"
