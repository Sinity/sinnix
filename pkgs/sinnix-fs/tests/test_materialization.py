"""Failure preservation for the filesystem index's derived artifacts."""

from __future__ import annotations

import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace

import pytest
from sinnix_fs import observations

SCRIPT = Path(__import__("sinnix_fs.inventory", fromlist=["__file__"]).__file__)


@pytest.fixture(autouse=True)
def synthetic_roots(monkeypatch):
    # Synthetic roots can themselves be inside managed scratch.
    monkeypatch.setattr(observations, "CONTENT_COLLECTION_BOUNDARIES", {})


def load_script():
    module = SourceFileLoader("sinnix_inventory", str(SCRIPT)).load_module()
    return module


def test_ledger_view_normalizes_role_without_changing_raw_evidence(tmp_path):
    import json

    fs = load_script()
    fs.run_duckdb_file(
        tmp_path / "inventory.duckdb",
        "CREATE TABLE nodes(path VARCHAR); INSERT INTO nodes VALUES ('/sample');",
        "fixture",
    )
    fs.run_duckdb_file(
        tmp_path / "inventory.duckdb",
        "CREATE TABLE files(schema VARCHAR, path VARCHAR, bytes BIGINT, sha256 VARCHAR, error VARCHAR);",
        "fixture",
    )
    source = tmp_path / "judgments.jsonl"
    source.write_text(
        json.dumps(
            {
                "target": "prefix:/sample",
                "field": "role",
                "value": "capture",
                "method": "operator",
                "evidence": "synthetic",
                "ts": "2026-01-01T00:00:00Z",
            }
        )
        + "\n"
    )
    assert fs.ledger_run(tmp_path) == 0
    result = fs.duckdb_query(
        tmp_path / "inventory.duckdb",
        "SELECT value FROM resolved_judgments; SELECT value FROM judgments;",
    )
    assert result.returncode == 0, result.stderr
    assert '"source"' in result.stdout
    assert '"capture"' in result.stdout


def test_coverage_counts_locations_once_and_preserves_content_identity(tmp_path):
    import json

    fs = load_script()
    db = tmp_path / "inventory.duckdb"
    fs.run_duckdb_file(
        db,
        "CREATE TABLE nodes(path VARCHAR); INSERT INTO nodes VALUES ('/scope'), ('/scope/boundary'), ('/scope/file');",
        "fixture",
    )
    fs.run_duckdb_file(
        tmp_path / "inventory.duckdb",
        "CREATE TABLE files(schema VARCHAR, path VARCHAR, bytes BIGINT, sha256 VARCHAR, fingerprint_kind VARCHAR, error VARCHAR); INSERT INTO files VALUES ('sinnix-fs-content-v2', '/scope/boundary', NULL, NULL, NULL, NULL), ('sinnix-fs-content-v2', '/scope/file', 4, repeat('a', 64), 'sha256-full', NULL);",
        "fixture",
    )
    (tmp_path / "judgments.jsonl").write_text(
        json.dumps(
            {
                "target": "sha256:" + "a" * 64,
                "field": "subject",
                "value": "exact",
                "method": "operator",
                "evidence": "synthetic",
                "ts": "2026-01-01T00:00:00Z",
            }
        )
        + "\n"
    )
    assert fs.ledger_run(tmp_path) == 0
    result = fs.duckdb_query(
        db,
        "SELECT count(*) FROM all_paths; SELECT sum(paths) FROM coverage; SELECT value FROM inherited_judgments WHERE path='/scope/file'; SELECT count(*) FROM files;",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["3", "3", '"exact"', "2"]
    fs.run_duckdb_file(
        tmp_path / "inventory.duckdb",
        "INSERT INTO files VALUES ('sinnix-fs-content-v2', '/scope/file', 4, repeat('b', 64), 'sha256-full', NULL);",
        "fixture",
    )
    assert fs.ledger_run(tmp_path) == 0
    result = fs.duckdb_query(
        db,
        "SELECT count(*) FROM all_paths; SELECT sum(paths) FROM coverage; SELECT count(*) FROM inherited_judgments; SELECT count(*) FROM files;",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["3", "3", "0", "3"]


@pytest.mark.parametrize(
    "failure",
    ["ledger", "pointer", "schema", "malformed", "memory", "disk", "interrupted"],
)
def test_failed_generation_preserves_one_reader_generation(
    tmp_path, monkeypatch, capsys, failure
):
    import json

    fs = load_script()
    root = tmp_path / "input"
    root.mkdir()
    (root / "note.md").write_text("# Synthetic note")
    index = tmp_path / "index'quoted"
    index.mkdir()
    (index / "judgments.jsonl").write_text(
        json.dumps(
            {
                "target": "prefix:" + str(root),
                "field": "topic",
                "value": "fixture",
                "method": "operator",
                "evidence": "synthetic",
                "ts": "2026-01-01T00:00:00Z",
            }
        )
        + "\n"
    )
    assert fs.publish_generation(index, roots=[str(root)]) == 0
    original = fs.store.resolve_generation(index)[0]
    assert fs.validate_generation(original)
    capsys.readouterr()
    with monkeypatch.context() as faults:
        if failure == "ledger":
            faults.setattr(fs, "ledger_run", lambda *args: 1)
        elif failure == "pointer":
            replace = fs.os.replace

            def fail_pointer(source, destination, **kwargs):
                if Path(destination) == index / "current":
                    raise OSError("injected pointer publication failure")
                return replace(source, destination, **kwargs)

            faults.setattr(fs.os, "replace", fail_pointer)
        elif failure == "malformed":
            with (index / "judgments.jsonl").open("a") as handle:
                handle.write("{broken JSON\n")
        else:
            errors = {
                "schema": ValueError("injected schema failure"),
                "memory": MemoryError("injected memory exhaustion"),
                "disk": OSError(28, "injected disk exhaustion"),
                "interrupted": KeyboardInterrupt(),
            }

            def fail(*args):
                raise errors[failure]

            faults.setattr(
                fs, "validate_generation" if failure == "schema" else "ledger_run", fail
            )
        with pytest.raises((ValueError, OSError, MemoryError, KeyboardInterrupt)):
            fs.publish_generation(index)
    assert fs.store.resolve_generation(index)[0] == original
    assert fs.validate_generation(original)
    receipt = json.loads((index / "last-attempt.json").read_text())
    assert receipt["status"] == "failed"
    assert Path(receipt["candidate"]).is_dir()
    assert not list(index.glob(".current-*"))
    capsys.readouterr()
    assert fs.cmd_status(SimpleNamespace(index_dir=index)) == (
        1 if failure == "malformed" else 0
    )
    status = json.loads(capsys.readouterr().out)
    assert status["valid"] is True
    assert status["publication_in_progress"] is False
    if failure == "malformed":
        assert (
            status["classifications_stale"] is True and status["current_ledger_error"]
        )


def test_status_exposes_interrupted_and_active_candidates(
    tmp_path, monkeypatch, capsys
):
    import fcntl
    import json

    fs = load_script()
    index = tmp_path / "index"
    candidate = index / "generations/.building-interrupted"
    candidate.mkdir(parents=True)
    assert fs.cmd_status(SimpleNamespace(index_dir=index)) == 1
    status = json.loads(capsys.readouterr().out)
    assert status["unpublished_candidates"] == [str(candidate)]
    assert status["publication_in_progress"] is False
    with (index / "publication.lock").open("w") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        assert fs.cmd_status(SimpleNamespace(index_dir=index)) == 1
        assert json.loads(capsys.readouterr().out)["publication_in_progress"] is True


def test_sql_and_direct_resolution_share_time_ambiguity_unknown_and_invalid(tmp_path):
    import json

    from sinnix_lib.judgments import read_judgments, resolve_judgments

    fs = load_script()
    fs.run_duckdb_file(
        tmp_path / "inventory.duckdb",
        "CREATE TABLE nodes(path VARCHAR); INSERT INTO nodes VALUES ('/scope'), ('/scope/child'), ('/scope/unknown');",
        "fixture",
    )
    fs.run_duckdb_file(
        tmp_path / "inventory.duckdb",
        "CREATE TABLE files(schema VARCHAR, path VARCHAR, bytes BIGINT, sha256 VARCHAR, error VARCHAR);",
        "fixture",
    )

    def row(path, value, ts, observation="known"):
        return {
            "target": "prefix:" + path,
            "field": "topic",
            "value": value,
            "ts": ts,
            "observation": observation,
            "method": "operator",
            "evidence": "synthetic",
        }

    records = [
        row("/scope", "earlier", "2026-01-01T12:00:00+02:00"),
        row("/scope", "later", "2026-01-01T11:00:00Z"),
        row("/scope/child", "one", "2026-01-01T11:00:00Z"),
        row("/scope/child", "two", "2026-01-01T12:00:00+01:00"),
        row("/scope/unknown", None, "2026-01-01T11:00:00Z", "unknown"),
        row("/scope", "invalid", "2027-01-01"),
    ]
    ledger_path = tmp_path / "judgments.jsonl"
    ledger_path.write_text("".join(json.dumps(r) + "\n" for r in records))
    ledger = read_judgments(ledger_path)
    assert len(ledger["issues"]) == 1
    assert fs.ledger_run(tmp_path) == 0
    import subprocess

    result = subprocess.run(
        [
            "duckdb",
            str(tmp_path / "inventory.duckdb"),
            "-json",
            "-c",
            "SELECT path,value,observation FROM inherited_judgments ORDER BY path",
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    for row in json.loads(result.stdout):
        direct = resolve_judgments(ledger, row["path"])["topic"]
        assert row["observation"] == direct["status"]
        assert row["value"] == direct.get("value")


def test_public_query_cannot_write_outside_its_read_only_database(tmp_path):
    import hashlib
    import json

    fs = load_script()
    index = tmp_path / "index"
    generation = index / "generations/synthetic"
    generation.mkdir(parents=True)
    (generation / "manifest.json").write_text(
        json.dumps(
            {
                "schema": "sinnix.fs-generation.v1",
                "generation": "synthetic",
            }
        )
    )
    (index / "current").symlink_to("generations/synthetic", target_is_directory=True)
    db = generation / "inventory.duckdb"
    build = fs.run_duckdb_file(
        db, "CREATE TABLE protected AS SELECT 1 AS value", "fixture"
    )
    assert build.returncode == 0, build.stderr
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    args = SimpleNamespace(
        index_dir=index, database="inventory.duckdb", sql="SELECT * FROM protected"
    )
    assert fs.cmd_query(args) == 0
    external = tmp_path / "external.csv"
    copy = f"COPY (SELECT * FROM protected) TO {fs.sql_string(external)}"
    for sql in (
        copy,
        "SET enable_external_access=true; " + copy,
        "INSERT INTO protected VALUES (2)",
    ):
        args.sql = sql
        assert fs.cmd_query(args) != 0
        assert not external.exists()
        assert hashlib.sha256(db.read_bytes()).hexdigest() == before


@pytest.mark.parametrize("omission", ["none", "denied", "boundary", "alias"])
def test_generation_and_status_include_content_failures(
    tmp_path, monkeypatch, capsys, omission
):
    import json

    fs = load_script()
    root = tmp_path / "input"
    root.mkdir()
    source = root / "note.md"
    source.write_text("Synthetic content")
    if omission == "alias":
        (root / "alias.md").symlink_to(source)
    index = tmp_path / "index"
    index.mkdir()
    (index / "judgments.jsonl").write_text("")
    if omission == "denied":
        source.chmod(0)
    if omission == "boundary":
        monkeypatch.setattr(
            observations,
            "CONTENT_COLLECTION_BOUNDARIES",
            {str(root): "synthetic native owner"},
        )
    try:
        assert fs.publish_generation(index, roots=[str(root)]) == 0
        generation = fs.store.resolve_generation(index)[0]
        observed = fs.duckdb_query(
            generation / "inventory.duckdb",
            "SELECT count(*) FROM files WHERE error IS NOT NULL",
        )
        assert observed.returncode == 0 and int(observed.stdout.strip()) == int(
            omission in {"denied", "alias"}
        )
        manifest = json.loads((generation / "manifest.json").read_text())
        coverage = manifest["coverage"]
        assert coverage["directory_errors"] == coverage["pruned_directories"] == 0
        assert coverage["incomplete"] is (omission != "none")
        assert coverage["content_errors"] == int(omission == "denied")
        assert coverage["content_aliases_not_traversed"] == int(omission == "alias")
        assert coverage["content_boundaries"] == int(omission == "boundary")
        if omission == "boundary":
            assert manifest["scan"]["content_collection_boundaries"] == {
                str(root): "synthetic native owner"
            }
        capsys.readouterr()
        assert fs.cmd_status(SimpleNamespace(index_dir=index)) == 0
        status = json.loads(capsys.readouterr().out)
        assert status["valid"] is True and status["coverage"] == coverage
        assert status["operation"] == "scan"
        assert status["scan_roots_match_defaults"] is False
        assert status["published_at"] == manifest["published_at"]
        if omission == "none":
            manifest["scan"]["kind"] = "fresh"
            manifest["scan"]["finished_at"] = "2001-01-01T00:00:00+00:00"
            (generation / "manifest.json").write_text(json.dumps(manifest))
            assert fs.publish_generation(index) == 0
            capsys.readouterr()
            assert fs.cmd_status(SimpleNamespace(index_dir=index)) == 0
            refreshed = json.loads(capsys.readouterr().out)
            assert refreshed["operation"] == "refresh"
            assert refreshed["scan"]["kind"] == "filesystem-walk"
            assert refreshed["scan_age_seconds"] > 20 * 365 * 86400
            assert refreshed["classifications_stale"] is False
    finally:
        source.chmod(0o600)


def test_legacy_content_without_boundary_records_reports_unknown_coverage(tmp_path):
    fs = load_script()
    assert (
        fs.run_duckdb_file(
            tmp_path / "inventory.duckdb",
            "CREATE TABLE nodes(error VARCHAR, prune_reason VARCHAR)",
            "fixture",
        ).returncode
        == 0
    )
    assert (
        fs.run_duckdb_file(
            tmp_path / "inventory.duckdb",
            "CREATE TABLE files(error VARCHAR)",
            "fixture",
        ).returncode
        == 0
    )
    coverage = fs.generation_coverage(tmp_path)
    assert coverage["incomplete"] is True
    assert coverage["content_errors"] == 0
    assert coverage["content_boundaries"] is None


@pytest.mark.parametrize(
    "manifest",
    [
        [],
        {"schema": "sinnix.fs-generation.v1", "generation": "synthetic"},
        {
            "schema": "sinnix.fs-generation.v1",
            "generation": "synthetic",
            "scan": [],
            "invalid_definitions": [],
            "ledger_sha256": "a" * 64,
        },
        {
            "schema": "sinnix.fs-generation.v1",
            "generation": "synthetic",
            "scan": {},
            "invalid_definitions": {},
            "ledger_sha256": "a" * 64,
        },
        {
            "schema": "sinnix.fs-generation.v1",
            "generation": "synthetic",
            "scan": {},
            "invalid_definitions": [],
            "ledger_sha256": "sampled",
        },
    ],
)
def test_status_reports_invalid_manifest_without_probing_databases(
    tmp_path, monkeypatch, capsys, manifest
):
    import json

    fs = load_script()
    index = tmp_path / "index"
    generation = index / "generations/synthetic"
    generation.mkdir(parents=True)
    source = generation / "manifest.json"
    source.write_text(json.dumps(manifest))
    before = source.read_bytes()
    (index / "current").symlink_to("generations/synthetic", target_is_directory=True)

    def unexpected_validation(*args):
        raise AssertionError(
            "invalid metadata must be rejected before database validation"
        )

    monkeypatch.setattr(fs, "validate_generation", unexpected_validation)
    assert fs.cmd_status(SimpleNamespace(index_dir=index)) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["valid"] is False
    assert "invalid generation" in report["reason"]
    assert source.read_bytes() == before


@pytest.mark.parametrize("valid_generation", [False, True])
def test_status_reports_unreadable_publication_lock(
    tmp_path, monkeypatch, capsys, valid_generation
):
    """A wrong-type lock must not erase the generation diagnosis."""
    import json

    fs = load_script()
    (tmp_path / "publication.lock").mkdir()
    if valid_generation:
        generation = tmp_path / "generation"
        generation.mkdir()
        (generation / "manifest.json").write_text(
            json.dumps(
                {
                    "scan": {},
                    "invalid_definitions": [],
                    "ledger_sha256": "a" * 64,
                }
            )
        )
        monkeypatch.setattr(
            fs.store,
            "resolve_generation",
            lambda _index: (
                generation,
                json.loads((generation / "manifest.json").read_text()),
            ),
        )
        monkeypatch.setattr(fs, "validate_generation", lambda _generation: {})
        monkeypatch.setattr(fs, "generation_coverage", lambda _generation: {})
        monkeypatch.setattr(fs, "read_judgments", lambda _path: {"sha256": "a" * 64})
    assert fs.cmd_status(SimpleNamespace(index_dir=tmp_path)) == 1
    status = json.loads(capsys.readouterr().out)
    assert status["publication_in_progress"] is None
    assert status["publication_state_error"]
    assert status["valid"] is valid_generation
    if valid_generation:
        assert status["classifications_stale"] is False
    else:
        assert "no published generation" in status["reason"]


@pytest.mark.parametrize(
    "failure",
    [
        "missing",
        "receipt-directory",
        "receipt-denied",
        "receipt-malformed",
        "candidates-denied",
        "candidates-file",
    ],
)
def test_status_preserves_unknown_publication_observations(
    tmp_path, monkeypatch, capsys, failure
):
    import json

    fs = load_script()
    generation = tmp_path / "selected"
    generation.mkdir()
    manifest = generation / "manifest.json"
    manifest.write_text(
        json.dumps({"scan": {}, "invalid_definitions": [], "ledger_sha256": "a" * 64})
    )
    before = manifest.read_bytes()
    monkeypatch.setattr(
        fs.store,
        "resolve_generation",
        lambda _index: (
            generation,
            json.loads((generation / "manifest.json").read_text()),
        ),
    )
    monkeypatch.setattr(fs, "validate_generation", lambda _generation: {})
    monkeypatch.setattr(fs, "generation_coverage", lambda _generation: {})
    monkeypatch.setattr(fs, "read_judgments", lambda _path: {"sha256": "a" * 64})
    receipt = tmp_path / "last-attempt.json"
    candidates = tmp_path / "generations"
    if failure == "receipt-directory":
        receipt.mkdir()
    elif failure in ("receipt-denied", "receipt-malformed"):
        receipt.write_text("not-json")
        if failure == "receipt-denied":
            original = fs.os.open

            def open_file(path, *args, **kwargs):
                if Path(path) == receipt:
                    raise PermissionError("synthetic receipt denied")
                return original(path, *args, **kwargs)

            monkeypatch.setattr(fs.os, "open", open_file)
    elif failure == "candidates-denied":
        candidates.mkdir()
        (candidates / ".building-retained").mkdir()
        original = fs.os.scandir

        def scandir(path):
            if Path(path) == candidates:
                raise PermissionError("synthetic candidate inventory denied")
            return original(path)

        monkeypatch.setattr(fs.os, "scandir", scandir)
    elif failure == "candidates-file":
        candidates.write_text("retained wrong-type source")
    assert fs.cmd_status(SimpleNamespace(index_dir=tmp_path)) == (
        0 if failure == "missing" else 1
    )
    status = json.loads(capsys.readouterr().out)
    assert status["valid"] is True and status["classifications_stale"] is False
    if failure.startswith("receipt-"):
        assert status["last_attempt_error"]
        if failure == "receipt-denied":
            assert "synthetic receipt denied" in status["last_attempt_error"]
    elif failure.startswith("candidates-"):
        assert (
            status["unpublished_candidates"] is None
            and status["candidate_inventory_error"]
        )
    else:
        assert status["unpublished_candidates"] == []
    assert manifest.read_bytes() == before


@pytest.mark.parametrize("special", ["receipt", "lock", "manifest"])
def test_status_refuses_fifo_metadata_without_waiting(tmp_path, special):
    import json
    import os
    import subprocess

    generation = tmp_path / "generations/selected"
    generation.mkdir(parents=True)
    (tmp_path / "current").symlink_to("generations/selected")
    manifest = generation / "manifest.json"
    paths = {
        "receipt": tmp_path / "last-attempt.json",
        "lock": tmp_path / "publication.lock",
        "manifest": manifest,
    }
    manifest.write_text(
        json.dumps(
            {
                "schema": "sinnix.fs-generation.v1",
                "generation": "selected",
                "scan": {},
                "invalid_definitions": [],
                "ledger_sha256": "a" * 64,
            }
        )
    )
    if special == "manifest":
        manifest.unlink()
    os.mkfifo(paths[special])
    # Only database validation is synthetic. The metadata paths, reader and
    # FIFO are real; the child deadline makes a blocking open a test failure.
    code = r"""
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
import sys
fs = SourceFileLoader("fs_fifo_probe", sys.argv[1]).load_module()
fs.validate_generation = lambda _path: {}
fs.generation_coverage = lambda _path: {}
fs.read_judgments = lambda _path: {"sha256": "a" * 64}
raise SystemExit(fs.cmd_status(SimpleNamespace(index_dir=Path(sys.argv[2]))))
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(SCRIPT), str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=3,
    )
    assert result.returncode == 1, result.stderr
    report = json.loads(result.stdout)
    error = {
        "receipt": "last_attempt_error",
        "lock": "publication_state_error",
        "manifest": "reason",
    }[special]
    assert "regular file" in report[error]
    assert report["valid"] is (special != "manifest")
    assert paths[special].is_fifo()


@pytest.mark.parametrize(
    "receipt",
    [
        None,
        [],
        "published",
        1,
        {},
        {"status": "unknown", "generation": "selected"},
        {"status": "published"},
        {"status": "published", "generation": []},
        {"status": "published", "generation": "  "},
        {"status": "failed", "candidate": "retained"},
        {"status": "failed", "candidate": [], "reason": "interrupted"},
        {"status": "failed", "candidate": "retained", "reason": None},
    ],
)
def test_status_rejects_invalid_receipt_shape_without_invalidating_generation(
    tmp_path, monkeypatch, capsys, receipt
):
    import json

    fs = load_script()
    generation = tmp_path / "selected"
    generation.mkdir()
    (generation / "manifest.json").write_text(
        json.dumps(
            {
                "scan": {},
                "invalid_definitions": [],
                "ledger_sha256": "a" * 64,
            }
        )
    )
    monkeypatch.setattr(
        fs.store,
        "resolve_generation",
        lambda _index: (
            generation,
            json.loads((generation / "manifest.json").read_text()),
        ),
    )
    monkeypatch.setattr(fs, "validate_generation", lambda _generation: {})
    monkeypatch.setattr(fs, "generation_coverage", lambda _generation: {})
    monkeypatch.setattr(fs, "read_judgments", lambda _path: {"sha256": "a" * 64})
    source = tmp_path / "last-attempt.json"
    source.write_text(json.dumps(receipt))
    before = source.read_bytes()
    assert fs.cmd_status(SimpleNamespace(index_dir=tmp_path)) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["valid"] is True and report["classifications_stale"] is False
    assert "invalid publication receipt" in report["last_attempt_error"]
    assert "last_attempt" not in report
    assert source.read_bytes() == before


@pytest.mark.parametrize("failure", ["denied", "io", "file", "directory"])
def test_generation_pointer_errors_are_not_reported_as_absent(
    tmp_path, monkeypatch, failure
):
    fs = load_script()
    pointer = tmp_path / "current"
    if failure in ("denied", "io"):
        original = fs.Path.lstat
        error = (
            PermissionError("synthetic pointer denied")
            if failure == "denied"
            else OSError("synthetic pointer IO failure")
        )

        def lstat(path, *args, **kwargs):
            if path == pointer:
                raise error
            return original(path, *args, **kwargs)

        monkeypatch.setattr(fs.Path, "lstat", lstat)
        with pytest.raises(type(error), match="synthetic pointer"):
            fs.store.resolve_generation(tmp_path)
    else:
        if failure == "file":
            pointer.write_text("retained wrong-type pointer")
        else:
            pointer.mkdir()
        with pytest.raises(ValueError, match="not a symbolic link"):
            fs.store.resolve_generation(tmp_path)
        assert pointer.exists()


@pytest.mark.parametrize("operation", ["content-views", "ledger"])
@pytest.mark.parametrize(
    "failure", ["denied", "io", "wrong-parent", "directory", "fifo", "missing"]
)
def test_index_input_failures_keep_their_reason(
    tmp_path, monkeypatch, capsys, operation, failure
):
    import errno
    import os

    fs = load_script()
    target = tmp_path / (
        "inventory.duckdb" if operation == "content-views" else "judgments.jsonl"
    )
    if failure == "directory":
        target.mkdir()
    elif failure == "fifo":
        os.mkfifo(target)
    elif failure != "missing":
        target.write_text("retained input")
    if failure in ("denied", "io", "wrong-parent"):
        original = fs.Path.stat
        code = {"denied": errno.EACCES, "io": errno.EIO, "wrong-parent": errno.ENOTDIR}[
            failure
        ]

        def stat_input(path, *args, **kwargs):
            if path == target:
                raise OSError(code, "synthetic input failure", str(target))
            return original(path, *args, **kwargs)

        monkeypatch.setattr(fs.Path, "stat", stat_input)
    monkeypatch.setattr(
        fs,
        "duckdb_query",
        lambda *args: pytest.fail("must refuse before database access"),
    )
    monkeypatch.setattr(
        fs,
        "read_judgments",
        lambda *args: pytest.fail("must refuse before reading ledger"),
    )
    rc = (
        fs.content_views_refresh(target)
        if operation == "content-views"
        else fs.ledger_run(tmp_path)
    )
    assert rc == 1
    error = capsys.readouterr().err
    if failure in ("denied", "io", "wrong-parent"):
        assert "unavailable" in error and "synthetic input failure" in error
        assert "missing" not in error and "absent" not in error
    elif failure in ("directory", "fifo"):
        assert "not a regular file" in error
    else:
        assert "missing" in error or "absent" in error
    assert not (tmp_path / ".effective.jsonl").exists()


def test_file_backed_scan_matches_tables_and_cleans_scratch(tmp_path, monkeypatch):
    """Require seekable scan inputs and identical logical tables."""
    fs = load_script()
    monkeypatch.setattr(observations, "CONTENT_COLLECTION_BOUNDARIES", {})
    root = tmp_path / "tree"
    root.mkdir()
    # Distinct names and payloads exercise hashes, extension histograms, rollups
    # and content views without relying on the operator's filesystem.
    for i in range(6000):
        directory = root / f"group-{i % 20}"
        directory.mkdir(exist_ok=True)
        (directory / f"note-{i:05d}.txt").write_text(f"Synthetic note {i}\n")
    expected = tmp_path / "expected"
    expected.mkdir()
    nodes = expected / "nodes.jsonl"
    files = expected / "files.jsonl"
    observations.inventory_scan([str(root)], -1, nodes, 0)
    observations.content_walk([str(root)], files, 0)
    expected_db = expected / "inventory.duckdb"
    fs.inventory_materialize(nodes, expected_db)
    fs.content_materialize(files, expected_db)
    index = tmp_path / "index"
    index.mkdir()
    (index / "judgments.jsonl").write_text("")

    scratch = tmp_path / "scan-scratch"
    scratch.mkdir()
    monkeypatch.setenv("AGENTCTL_SCRATCH", str(scratch))
    execute = fs.run_duckdb_file
    checked = []

    def inspect_inputs(db, sql, name, producer=None, pass_fds=()):
        if name == "scan":
            assert producer is None and not pass_fds
            inputs = list(scratch.glob("sinnix-fs-scan-*/*"))
            assert {p.name for p in inputs} == {"nodes.jsonl.zst", "files.jsonl.zst"}
            for path in inputs:
                assert path.is_file() and path.read_bytes()[:4] == b"\x28\xb5\x2f\xfd"
                # The scratch copy must stay far below the plain JSON it replaces.
                plain = expected / path.name.removesuffix(".zst")
                assert path.stat().st_size * 4 < plain.stat().st_size
            checked.extend(inputs)
        return execute(db, sql, name, producer, pass_fds)

    monkeypatch.setattr(fs, "run_duckdb_file", inspect_inputs)
    assert fs.publish_generation(index, roots=[str(root)]) == 0
    generation = fs.store.resolve_generation(index)[0]
    assert len(checked) == 2
    assert not list(scratch.iterdir())
    assert {path.name for path in generation.iterdir()} == {
        "inventory.duckdb",
        "manifest.json",
    }
    # atime can change during fingerprinting, so compare stable scan facts.
    for relation, columns in [
        ("nodes", "path,parent,direct_bytes,direct_files,error,prune_reason"),
        ("inventory", "path,total_bytes,subtree_dirs,subtree_complete"),
        ("files", "path,bytes,sha256,sample_sha256,fingerprint_kind,error"),
        ("population", "*"),
        ("duplicates", "*"),
    ]:
        query = f"SELECT {columns} FROM {relation} ORDER BY 1"
        observed = fs.duckdb_query(generation / "inventory.duckdb", query)
        expected_rows = fs.duckdb_query(expected_db, query)
        assert observed.returncode == expected_rows.returncode == 0
        assert observed.stdout == expected_rows.stdout
    abandoned = index / "generations/.building-dead"
    abandoned.mkdir()
    (abandoned / "partial").write_text("partial")
    assert fs.publish_generation(index) == 0
    assert not generation.exists() and not abandoned.exists()
    assert list((index / "generations").iterdir()) == [
        fs.store.resolve_generation(index)[0]
    ]


def test_failed_materialization_rolls_back_existing_table(tmp_path):
    fs = load_script()
    db = tmp_path / "inventory.duckdb"
    assert (
        fs.run_duckdb_file(
            db, "CREATE TABLE files AS SELECT 1 AS value", "fixture"
        ).returncode
        == 0
    )
    with pytest.raises(SystemExit, match="duckdb failed"):
        fs.materialize_database(
            db,
            "DROP TABLE files; CREATE TABLE files AS SELECT * FROM missing_source;",
            "files",
        )
    result = fs.duckdb_query(db, "SELECT * FROM files")
    assert result.returncode == 0 and result.stdout.strip() == "1"


def test_refresh_imports_legacy_split_database_without_rescanning(
    tmp_path, monkeypatch
):
    import json
    import shutil

    fs = load_script()
    monkeypatch.setattr(observations, "CONTENT_COLLECTION_BOUNDARIES", {})
    root = tmp_path / "tree"
    root.mkdir()
    (root / "note.txt").write_text("synthetic")
    index = tmp_path / "index"
    index.mkdir()
    ledger = index / "judgments.jsonl"
    ledger.write_text("")
    assert fs.publish_generation(index, roots=[str(root)]) == 0
    previous = fs.store.resolve_generation(index)[0]
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    shutil.copyfile(previous / "inventory.duckdb", legacy / "inventory.duckdb")
    shutil.copyfile(previous / "inventory.duckdb", legacy / "content.duckdb")
    shutil.copyfile(previous / "manifest.json", legacy / "manifest.json")
    result = fs.run_duckdb_file(
        legacy / "inventory.duckdb",
        """
CREATE TEMP TABLE projection AS SELECT path,sha256 FROM files;
DROP TABLE files;
CREATE TABLE files AS SELECT * FROM projection;
""",
        "fixture",
    )
    assert result.returncode == 0, result.stderr
    monkeypatch.setattr(
        observations,
        "content_walk",
        lambda *args: pytest.fail("refresh must reuse scans"),
    )
    assert fs.publish_generation(index, retained_inputs=legacy) == 0
    assert previous.is_dir() and legacy.is_dir()
    generation = fs.store.resolve_generation(index)[0]
    assert fs.validate_generation(generation)
    result = fs.duckdb_query(generation / "inventory.duckdb", "SELECT name FROM files")
    assert result.returncode == 0 and result.stdout.strip() == "note.txt"
    assert (
        json.loads((generation / "manifest.json").read_text())["scan"]
        == json.loads((legacy / "manifest.json").read_text())["scan"]
    )
    assert ledger.read_text() == ""


def test_failed_scan_preserves_current_without_leaking_scratch(tmp_path, monkeypatch):
    fs = load_script()
    root = tmp_path / "tree"
    root.mkdir()
    (root / "note.txt").write_text("synthetic")
    index = tmp_path / "index"
    index.mkdir()
    (index / "judgments.jsonl").write_text("")
    assert fs.publish_generation(index, roots=[str(root)]) == 0
    previous = fs.store.resolve_generation(index)[0]
    descriptors = set(Path("/proc/self/fd").iterdir())
    scratch = tmp_path / "scan-scratch"
    scratch.mkdir()
    monkeypatch.setenv("AGENTCTL_SCRATCH", str(scratch))

    def fail(*_args):
        raise RuntimeError("synthetic scan producer failure")

    monkeypatch.setattr(observations, "content_walk", fail)
    with pytest.raises(RuntimeError, match="synthetic scan producer failure"):
        fs.publish_generation(index, roots=[str(root)])
    assert set(Path("/proc/self/fd").iterdir()) == descriptors
    assert not list(scratch.iterdir())
    assert fs.store.resolve_generation(index)[0] == previous
    assert fs.validate_generation(previous)


def test_a_reader_that_stops_reports_its_own_error(tmp_path):
    import os

    fs = load_script()
    reader, writer = os.pipe()

    def produce():
        os.close(reader)
        with os.fdopen(writer, "w", encoding="utf-8") as stream:
            for _ in range(100_000):
                stream.write("x" * 1024 + "\n")

    result = fs.run_duckdb_file(
        tmp_path / "inventory.duckdb",
        "SELECT * FROM no_such_table;",
        "fixture",
        produce,
        pass_fds=(reader,),
    )
    assert result.returncode != 0
    assert "no_such_table" in result.stderr


@pytest.mark.parametrize("root_rule", [False, True])
def test_prefix_segment_join_matches_component_aware_rule(tmp_path, root_rule):
    """Segments preserve exact paths and descendants, never similarly named siblings."""
    import json

    from sinnix_lib.judgments import read_judgments, resolve_judgments

    fs = load_script()
    db = tmp_path / "inventory.duckdb"
    paths = [
        "/",
        "/realm",
        "/realm/a",
        "/realm/a/",
        "/realm/a/child",
        "/realm/a/é",
        "/realm/a/中",
        "/realm/a0",
        "/realm/ab",
        "/realm/a-old",
        "/realm/a.b",
        "/realm/a/b",
        "/realm/a/b/c",
        "/realm/a/bc",
        "/realm/Ω",
        "/other",
    ]
    # Use normalized stored paths, exactly as native inventory does.
    paths = [p for p in paths if p == "/" or not p.endswith("/")]
    values = ", ".join(f"({fs.sql_string(p)})" for p in paths)
    assert (
        fs.run_duckdb_file(
            db,
            "CREATE TABLE nodes(path VARCHAR); INSERT INTO nodes VALUES "
            + values
            + "; CREATE TABLE files(path VARCHAR,sha256 VARCHAR,error VARCHAR,fingerprint_kind VARCHAR);",
            "fixture",
        ).returncode
        == 0
    )
    rows = [
        {
            "target": "prefix:" + p,
            "field": "topic",
            "value": v,
            "method": "operator",
            "evidence": "fixture",
            "ts": "2026-01-01T00:00:00Z",
        }
        for p, v in [
            ("/", "root"),
            ("/realm", "realm"),
            ("/realm/a", "a"),
            ("/realm/a/b", "b"),
            ("/realm/Ω", "omega"),
        ]
        if root_rule or p != "/"
    ]
    ledger_path = tmp_path / "judgments.jsonl"
    ledger_path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert fs.ledger_run(tmp_path) == 0
    result = fs.duckdb_query(
        db, "SELECT path, value FROM inherited_judgments WHERE field='topic'"
    )
    assert result.returncode == 0, result.stderr
    import subprocess

    result = subprocess.run(
        [
            "duckdb",
            str(db),
            "-json",
            "-c",
            "SELECT path,value FROM inherited_judgments WHERE field='topic'",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    actual = {r["path"]: r["value"] for r in json.loads(result.stdout)}
    ledger = read_judgments(ledger_path)
    expected = {}
    for path in paths:
        topic = resolve_judgments(ledger, path).get("topic")
        if topic is not None:
            expected[path] = topic["value"]
    assert actual == expected


def published_fixture(tmp_path):
    """One published generation of a small tree with one operator judgment."""
    import json

    fs = load_script()
    root = tmp_path / "tree"
    (root / "first").mkdir(parents=True)
    (root / "second").mkdir()
    (root / "first/note.md").write_text("# Original note")
    index = tmp_path / "index"
    index.mkdir()
    judgment = {
        "target": "prefix:" + str(root),
        "field": "topic",
        "value": "fixture",
        "method": "operator",
        "evidence": "synthetic",
        "ts": "2026-01-01T00:00:00Z",
    }
    (index / "judgments.jsonl").write_text(json.dumps(judgment) + "\n")
    assert fs.publish_generation(index, roots=[str(root)]) == 0
    return fs, root, index, judgment


def test_killed_scan_leaves_one_generation_and_every_judgment(tmp_path, capsys):
    """SIGKILL runs no cleanup, unlike every injected failure above."""
    import json
    import os
    import signal

    fs, root, index, judgment = published_fixture(tmp_path)
    original = fs.store.resolve_generation(index)[0]
    incoming = tmp_path / "incoming.jsonl"
    incoming.write_text(json.dumps(judgment | {"field": "owner", "value": "a"}) + "\n")
    replay = SimpleNamespace(index_dir=index, action="import", observations=incoming)
    assert fs.judgments.cmd_judgments(replay) == 0
    ledger = (index / "judgments.jsonl").read_bytes()

    reached, announce = os.pipe()
    child = os.fork()
    if child == 0:
        try:
            owner_of, seen = observations.owner_of, []

            def pause_inside_second_directory(info):
                seen.append(info)
                if len(seen) == 2:
                    os.write(announce, b"x")
                    signal.pause()
                return owner_of(info)

            observations.owner_of = pause_inside_second_directory
            fs.publish_generation(index, roots=[str(root)])
        finally:
            os._exit(1)
    os.close(announce)
    assert os.read(reached, 1) == b"x"
    os.close(reached)
    os.kill(child, signal.SIGKILL)
    assert os.WTERMSIG(os.waitpid(child, 0)[1]) == signal.SIGKILL

    assert fs.store.resolve_generation(index)[0] == original
    assert fs.validate_generation(original)
    capsys.readouterr()
    for _repeat in range(2):
        assert fs.judgments.cmd_judgments(replay) == 0
        assert json.loads(capsys.readouterr().out)["added"] == 0
    assert (index / "judgments.jsonl").read_bytes() == ledger
    fs.cmd_status(SimpleNamespace(index_dir=index))
    status = json.loads(capsys.readouterr().out)
    assert status["valid"] is True
    assert status["publication_in_progress"] is False
    assert len(status["unpublished_candidates"]) == 1

    assert fs.publish_generation(index, roots=[str(root)]) == 0
    current = fs.store.resolve_generation(index)[0]
    assert current != original
    assert list((index / "generations").iterdir()) == [current]
    assert (index / "judgments.jsonl").read_bytes() == ledger
    counted = fs.duckdb_query(
        current / "inventory.duckdb", "SELECT count(*) FROM nodes"
    )
    assert counted.stdout.strip() == "3"


def test_source_changed_after_the_walk_is_published_as_observed(tmp_path, monkeypatch):
    """The generation describes one walk and says when that walk ended."""
    import datetime
    import json

    fs, root, index, _judgment = published_fixture(tmp_path)
    ledger = (index / "judgments.jsonl").read_bytes()
    note = root / "first/note.md"
    observed_bytes = note.stat().st_size
    validate = fs.validate_generation
    changed = []

    def change_source_then_validate(stage):
        if not changed:
            note.write_text("# Replaced after the walk with something longer")
            (root / "second/added.md").write_text("# Added")
            changed.append(datetime.datetime.now(datetime.timezone.utc))
        return validate(stage)

    monkeypatch.setattr(fs, "validate_generation", change_source_then_validate)
    assert fs.publish_generation(index, roots=[str(root)]) == 0
    generation = fs.store.resolve_generation(index)[0]
    rows = fs.duckdb_query(
        generation / "inventory.duckdb",
        "SELECT (SELECT sum(direct_files) FROM nodes) || ',' || "
        "(SELECT sum(direct_bytes) FROM nodes) || ',' || "
        "(SELECT count(*) FROM files) || ',' || (SELECT sum(bytes) FROM files)",
    )
    assert rows.stdout.strip() == f"1,{observed_bytes},1,{observed_bytes}"
    scan = json.loads((generation / "manifest.json").read_text())["scan"]
    assert datetime.datetime.fromisoformat(scan["finished_at"]) <= changed[0]
    assert (index / "judgments.jsonl").read_bytes() == ledger


def test_retirement_error_cannot_reverse_publication(tmp_path, monkeypatch):
    import json

    fs, _, index, _ = published_fixture(tmp_path)
    previous, _ = fs.store.resolve_generation(index)

    def fail_retirement(final):
        assert final != previous
        raise OSError("retirement refused")

    monkeypatch.setattr(fs.store, "retire_predecessors", fail_retirement)
    with pytest.raises(OSError, match="retirement refused"):
        fs.publish_generation(index)
    current, _ = fs.store.resolve_generation(index)
    assert previous.is_dir() and current != previous
    assert json.loads((index / "last-attempt.json").read_text()) == {
        "status": "published",
        "generation": current.name,
    }
