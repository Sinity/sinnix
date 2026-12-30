"""Synthetic counterexamples for digest identity and taxonomy inheritance.

These use the real DuckDB CLI over tiny isolated fixtures, never the host index.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from sinnix_fs import inventory as fs
from sinnix_fs import observations

HOST_BOUNDARIES = observations.CONTENT_COLLECTION_BOUNDARIES


@pytest.fixture(autouse=True)
def synthetic_roots(monkeypatch):
    # Synthetic roots can themselves be inside managed scratch.
    monkeypatch.setattr(observations, "CONTENT_COLLECTION_BOUNDARIES", {})


def sql(db, query):
    assert shutil.which("duckdb"), "DuckDB is required for the owner integration tests"
    proc = subprocess.run(
        ["duckdb", str(db), "-json", "-c", query],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout) if proc.stdout.strip() else []


def row(path, size=4, digest=None, **extra):
    return {
        "schema": "sinnix-fs-content-v1",
        "path": path,
        "dir": str(Path(path).parent),
        "name": Path(path).name,
        "ext": ".md",
        "bytes": size,
        "mtime": 0,
        "sha256": digest or hashlib.sha256(b"test").hexdigest(),
        "title": None,
        "head": None,
        "magic_type": None,
        "line_count": None,
        "error": None,
        **extra,
    }


def materialize(fs, root, rows):
    source = root / "files.jsonl"
    source.write_text("".join(json.dumps(r) + "\n" for r in rows))
    fs.content_materialize(source, root / "inventory.duckdb")
    return root / "inventory.duckdb"


def test_full_digest_is_hash_of_all_bytes_and_empty_files_are_kept(tmp_path):
    p = tmp_path / "note.md"
    p.write_bytes(b"hello")
    result = observations.content_fingerprint(p, p.stat().st_size)
    assert result["sha256"] == hashlib.sha256(b"hello").hexdigest()
    assert (
        result["sample_sha256"] is None and result["fingerprint_kind"] == "sha256-full"
    )
    assert result["fingerprint_bytes"] == 5
    p.write_bytes(b"")
    assert observations.content_walk([str(tmp_path)], tmp_path / "out.jsonl", 0) == 1
    result = json.loads((tmp_path / "out.jsonl").read_text())
    assert result["bytes"] == 0 and result["sha256"] == hashlib.sha256(b"").hexdigest()


def test_same_head_tail_size_different_middle_are_not_exact_duplicates(tmp_path):
    a = tmp_path / "a.md"
    b = tmp_path / "b.md"
    data = b"A" * (9 << 20)
    a.write_bytes(data)
    b.write_bytes(data[: 4 << 20] + b"B" + data[(4 << 20) + 1 :])
    assert (
        hashlib.sha256(a.read_bytes()).digest()
        != hashlib.sha256(b.read_bytes()).digest()
    )
    fa = observations.content_fingerprint(a, a.stat().st_size)
    fb = observations.content_fingerprint(b, b.stat().st_size)
    assert fa["sample_sha256"] == fb["sample_sha256"]
    assert fa["sha256"] is fb["sha256"] is None
    assert fa["fingerprint_bytes"] == 2 << 20
    rows = [
        row(str(p), p.stat().st_size, schema=observations.CONTENT_SCHEMA, **f)
        for p, f in [(a, fa), (b, fb)]
    ]
    # row()'s compatibility default cannot replace explicit NULL digest.
    for r in rows:
        r["sha256"] = None
    db = materialize(fs, tmp_path, rows)
    assert sql(db, "SELECT count(*) AS n FROM duplicates")[0]["n"] == 0
    assert (
        sql(db, "SELECT candidates FROM sampled_duplicate_candidates")[0]["candidates"]
        == 2
    )


def test_v1_large_digest_is_demoted_but_small_full_digests_remain(tmp_path):
    db = materialize(
        fs, tmp_path, [row("/a", 9 << 20), row("/b", 9 << 20), row("/c"), row("/d")]
    )
    assert sql(db, "SELECT copies,unit_bytes FROM duplicates") == [
        {"copies": 2, "unit_bytes": 4}
    ]
    large = sql(
        db,
        "SELECT sha256,sample_sha256,fingerprint_kind FROM files WHERE bytes>8388608",
    )
    assert all(
        x["sha256"] is None
        and x["sample_sha256"]
        and x["fingerprint_kind"] == "sha256-head-tail-size-v1"
        for x in large
    )


def test_unknown_schema_and_errored_records_do_not_become_content_identity(tmp_path):
    db = materialize(
        fs,
        tmp_path,
        [row("/unknown", schema="other"), row("/bad", error="read failed"), row("/ok")],
    )
    assert sql(db, "SELECT count(sha256) AS n FROM files") == [{"n": 1}]
    assert sql(db, "SELECT count(*) AS n FROM duplicates") == [{"n": 0}]


def test_legacy_view_repair_changes_no_source_rows_and_is_repeatable(tmp_path):
    db = tmp_path / "inventory.duckdb"
    digest = "a" * 64
    sql(
        db,
        "CREATE TABLE files(schema VARCHAR,path VARCHAR,bytes BIGINT,sha256 VARCHAR,error VARCHAR,name VARCHAR);"
        f"INSERT INTO files VALUES ('sinnix-fs-content-v1','/one',9437184,'{digest}',NULL,'one'),"
        f"('sinnix-fs-content-v1','/two',9437184,'{digest}',NULL,'two');"
        "CREATE VIEW duplicates AS SELECT sha256,count(*) AS copies FROM files GROUP BY sha256;",
    )
    before = sql(db, "SELECT * FROM files ORDER BY path")
    assert fs.content_views_refresh(db) == 0
    assert fs.content_views_refresh(db) == 0
    assert sql(db, "SELECT * FROM files ORDER BY path") == before
    assert sql(db, "SELECT count(*) AS n FROM duplicates") == [{"n": 0}]
    assert sql(db, "SELECT candidates FROM sampled_duplicate_candidates") == [
        {"candidates": 2}
    ]


def test_broken_json_never_replaces_previous_materializations(tmp_path):
    source = tmp_path / "bad.jsonl"
    source.write_text("{not json}\n")
    db = tmp_path / "inventory.duckdb"
    db.write_bytes(b"old database")
    with pytest.raises(SystemExit):
        fs.content_materialize(source, db)
    assert db.read_bytes() == b"old database"


def test_aliases_and_special_files_are_not_opened_as_payloads(tmp_path, monkeypatch):
    p = tmp_path / "note.md"
    p.write_text("data")
    alias = tmp_path / "alias.md"
    alias.symlink_to(p)
    fifo = tmp_path / "fifo.md"
    os.mkfifo(fifo)
    original = os.open

    def guarded(path, *args, **kwargs):
        assert Path(path) not in (alias, fifo), "attempted alias or FIFO open"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(fs.os, "open", guarded)
    for q in [alias, fifo]:
        assert observations.content_fingerprint(q, q.lstat().st_size)["sha256"] is None
    assert observations.content_walk([str(tmp_path)], tmp_path / "out.jsonl", 0) == 3
    rows = {
        r["name"]: r
        for r in map(json.loads, (tmp_path / "out.jsonl").read_text().splitlines())
    }
    assert rows["alias.md"]["sha256"] is None and rows["fifo.md"]["sha256"] is None


def test_changed_observed_version_has_no_fingerprint(tmp_path):
    p = tmp_path / "file"
    p.write_bytes(b"old")
    before = p.stat()
    p.write_bytes(b"new")
    got = observations.content_fingerprint(p, 3, expected=before)
    assert got["sha256"] is None and got["error"] == "changed before fingerprint"


def test_missing_and_symlink_roots_are_explicit_inventory_rows(tmp_path):
    missing = tmp_path / "missing"
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    out = tmp_path / "nodes.jsonl"
    assert observations.inventory_scan([str(missing), str(alias)], -1, out, 0) == 2
    rows = list(map(json.loads, out.read_text().splitlines()))
    assert {r["path"] for r in rows} == {str(missing), str(alias)}
    assert all(r["error"] for r in rows)


def test_breadth_first_directory_order_is_preserved(tmp_path):
    root = tmp_path / "root"
    (root / "a" / "deep").mkdir(parents=True)
    (root / "b").mkdir()
    out = tmp_path / "nodes.jsonl"
    observations.inventory_scan([str(root)], -1, out, 0)
    depths = [r["depth"] for r in map(json.loads, out.read_text().splitlines())]
    assert depths == [0, 1, 1, 2]


def test_component_prefix_and_legacy_sha_judgments_are_not_overextended(
    tmp_path, monkeypatch
):
    # Neither a per-user extension cache nor a network install is necessary.
    home = tmp_path / "nonexistent-home"
    monkeypatch.setenv("HOME", str(home))
    assert not home.exists()
    db = tmp_path / "inventory.duckdb"
    ctn = tmp_path / "inventory.duckdb"
    sql(
        db,
        "CREATE TABLE nodes(path VARCHAR); INSERT INTO nodes VALUES ('/foo'),('/foo/child'),('/foobar'),('/slash'),('/slash/child'),('/slashish');",
    )
    large = "a" * 64
    sql(
        ctn,
        "CREATE TABLE files(schema VARCHAR,path VARCHAR,bytes BIGINT,sha256 VARCHAR,error VARCHAR);"
        f"INSERT INTO files VALUES ('sinnix-fs-content-v1','/large',9437184,'{large}',NULL);",
    )
    judgments = []
    for target, value in [
        ("prefix:/foo", "foo"),
        ("prefix:/slash/", "slash"),
        ("sha256:" + large, "must-not-inherit-sample"),
    ]:
        judgments.append(
            {
                "target": target,
                "field": "subject",
                "value": value,
                "confidence": 1.0,
                "observation": "known",
                "method": "operator",
                "evidence": "fixture",
                "ts": "2026-01-01T00:00:00Z",
            }
        )
    (tmp_path / "judgments.jsonl").write_text(
        "".join(json.dumps(j) + "\n" for j in judgments)
    )
    assert fs.ledger_run(tmp_path) == 0
    actual = sql(db, "SELECT path,value FROM inherited_judgments ORDER BY path")
    assert actual == [
        {"path": "/foo", "value": "foo"},
        {"path": "/foo/child", "value": "foo"},
        {"path": "/slash", "value": "slash"},
        {"path": "/slash/child", "value": "slash"},
    ]


def test_nested_prefix_ledger_completes_with_a_bounded_buffer(tmp_path, monkeypatch):
    db = tmp_path / "inventory.duckdb"
    ctn = tmp_path / "inventory.duckdb"
    sql(
        db,
        "CREATE TABLE nodes AS SELECT '/scope/' || repeat('branch/', 8) "
        "|| 'dir-' || i::VARCHAR AS path FROM range(30000) r(i)",
    )
    sql(
        ctn,
        "CREATE TABLE files AS SELECT 'sinnix-fs-content-v2' AS schema, "
        "'/scope/' || repeat('branch/', 8) || 'file-' || i::VARCHAR AS path, "
        "4 AS bytes, repeat('a', 64) AS sha256, 'sha256-full' AS fingerprint_kind, "
        "NULL::VARCHAR AS error FROM range(30000) r(i)",
    )
    judgments = [
        {
            "target": "prefix:/scope/" + "branch/" * depth,
            "field": field,
            "value": f"depth-{depth}",
            "confidence": 1.0,
            "observation": "known",
            "method": "operator",
            "evidence": "bounded memory fixture",
            "ts": "2026-01-01T00:00:00Z",
        }
        for depth in range(9)
        for field in ["subject", "owner", "lifecycle", "role", "topic", "preservation"]
    ]
    (tmp_path / "judgments.jsonl").write_text(
        "".join(json.dumps(j) + "\n" for j in judgments)
    )
    monkeypatch.setattr(
        fs,
        "DUCKDB_SETTINGS",
        "SET memory_limit='256MiB'; SET threads=2; " + fs.DUCKDB_SETTINGS,
    )
    assert fs.ledger_run(tmp_path) == 0
    assert sql(db, "SELECT count(*) AS n FROM inherited_judgments") == [{"n": 360000}]
    assert sql(db, "SELECT DISTINCT value FROM inherited_judgments") == [
        {"value": "depth-8"}
    ]
    assert sql(db, "SELECT state,paths FROM coverage") == [
        {"state": "classified", "paths": 60000}
    ]


def test_missing_content_root_is_an_unavailable_row_not_an_empty_result(tmp_path):
    out = tmp_path / "files.jsonl"
    root = tmp_path / "gone"
    assert observations.content_walk([str(root)], out, 0) == 1
    result = json.loads(out.read_text())
    assert (
        result["path"] == str(root)
        and result["kind"] == "directory"
        and result["error"]
    )


def test_materialization_accepts_quoted_filesystem_paths(tmp_path):
    root = tmp_path / "quote's directory"
    root.mkdir()
    db = materialize(fs, root, [row("/note")])
    assert sql(db, "SELECT count(*) AS n FROM files") == [{"n": 1}]


def test_mutation_during_hash_read_discards_the_result(tmp_path, monkeypatch):
    p = tmp_path / "mutable"
    p.write_bytes(b"old")
    real = hashlib.sha256

    class MutatingHash:
        def __init__(self):
            self.h = real()

        def update(self, data):
            self.h.update(data)
            p.write_bytes(b"new")

        def hexdigest(self):
            return self.h.hexdigest()

    monkeypatch.setattr(observations.hashlib, "sha256", MutatingHash)
    result = observations.content_fingerprint(p, 3)
    assert (
        result["sha256"] is None and result["error"] == "changed while fingerprinting"
    )


def test_native_collection_boundary_does_not_read_or_enumerate_its_payloads(
    tmp_path, monkeypatch
):
    root = tmp_path / "root"
    native = root / "native"
    native.mkdir(parents=True)
    (native / "must-not-read.md").write_text("private payload")
    (root / "ordinary.md").write_text("ordinary")
    monkeypatch.setattr(
        observations, "CONTENT_COLLECTION_BOUNDARIES", {str(native): "native owner"}
    )
    real_scandir = os.scandir

    def guarded_scandir(path):
        assert isinstance(path, int) or Path(path) != native, (
            "native collection was enumerated"
        )
        return real_scandir(path)

    monkeypatch.setattr(fs.os, "scandir", guarded_scandir)
    out = tmp_path / "files.jsonl"
    assert observations.content_walk([str(root)], out, 0) == 2
    rows = {r["path"]: r for r in map(json.loads, out.read_text().splitlines())}
    assert rows[str(native)]["kind"] == "collection_boundary"
    assert rows[str(native)]["exclusion_reason"] == "native owner"
    assert rows[str(native)]["sha256"] is None and rows[str(native)]["error"] is None
    assert str(native / "must-not-read.md") not in rows
    db = tmp_path / "inventory.duckdb"
    fs.content_materialize(out, db)
    assert sql(
        db,
        "SELECT count(*) AS n FROM files WHERE kind='collection_boundary' AND exclusion_reason='native owner'",
    ) == [{"n": 1}]


def test_explicitly_requested_excluded_root_is_still_visible_without_walk(
    tmp_path, monkeypatch
):
    root = tmp_path / "native"
    root.mkdir()
    monkeypatch.setattr(
        observations, "CONTENT_COLLECTION_BOUNDARIES", {str(root): "native owner"}
    )

    def forbidden(*a, **k):
        raise AssertionError("walked explicitly excluded root")

    monkeypatch.setattr(fs.os, "walk", forbidden)
    out = tmp_path / "out.jsonl"
    assert observations.content_walk([str(root)], out, 0) == 1
    assert json.loads(out.read_text())["kind"] == "collection_boundary"


def test_scan_exclusion_is_a_component_boundary_not_a_lexical_prefix(monkeypatch):
    monkeypatch.setattr(observations, "CONTENT_COLLECTION_BOUNDARIES", HOST_BOUNDARIES)
    assert observations.content_excluded("/realm/state/polylogue")
    assert observations.content_excluded("/realm/state/polylogue/inside")
    assert observations.content_excluded("/realm/state/polylogue-report") is None
    assert observations.content_excluded(
        "/mnt/nvme-1tb/state/polylogue/data/polylogue/index/index.db"
    )
    assert observations.content_excluded("/realm/tmp")
    assert observations.content_excluded("/mnt/nvme-1tb/development/scratch/anything")
    assert observations.content_excluded("/realm/tmp-other") is None
    assert observations.content_excluded("/realm/library/image")
    assert observations.content_excluded("/realm/library/image-extra") is None


def test_generated_directory_exclusion_keeps_a_boundary_record(tmp_path):
    root = tmp_path / "root"
    cache = root / "node_modules"
    cache.mkdir(parents=True)
    (cache / "package.json").write_text("{}")
    out = tmp_path / "out.jsonl"
    observations.content_walk([str(root)], out, 0)
    rows = list(map(json.loads, out.read_text().splitlines()))
    assert len(rows) == 1 and rows[0]["kind"] == "collection_boundary"
    assert rows[0]["exclusion_reason"] == "inside node_modules"


@pytest.mark.parametrize("address", [".", "../native", "../native/../ordinary"])
def test_root_spellings_obey_physical_collection_boundary(
    tmp_path, monkeypatch, address
):
    native = tmp_path / "native"
    native.mkdir()
    (native / "note.md").write_text("Synthetic native payload")
    ordinary = tmp_path / "ordinary"
    ordinary.mkdir()
    (ordinary / "note.md").write_text("Ordinary fixture")
    monkeypatch.chdir(native)
    monkeypatch.setattr(
        observations,
        "CONTENT_COLLECTION_BOUNDARIES",
        {str(native): "synthetic native owner"},
    )
    original_walk = fs.os.walk

    def guarded_walk(path, *args, **kwargs):
        assert Path(path).resolve() != native, (
            "entered native root through an alternate spelling"
        )
        return original_walk(path, *args, **kwargs)

    monkeypatch.setattr(fs.os, "walk", guarded_walk)
    output = tmp_path / "files.jsonl"
    observations.content_walk([address], output, 0)
    rows = list(map(json.loads, output.read_text().splitlines()))
    if address == "../native/../ordinary":
        assert rows[0]["path"] == str(ordinary / "note.md")
        assert rows[0]["sha256"]
    else:
        assert len(rows) == 1 and rows[0]["path"] == str(native)
        assert rows[0]["kind"] == "collection_boundary"
        assert rows[0]["exclusion_reason"] == "synthetic native owner"


def test_relative_inventory_paths_are_absolute_and_joinable(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "child").mkdir(parents=True)
    monkeypatch.chdir(root)
    output = tmp_path / "nodes.jsonl"
    observations.inventory_scan(["."], -1, output, 0)
    rows = {
        row["path"]: row for row in map(json.loads, output.read_text().splitlines())
    }
    assert set(rows) == {str(root), str(root / "child")}
    assert rows[str(root / "child")]["parent"] == str(root)
    index = tmp_path / "index"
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
    assert fs.publish_generation(index, roots=["."]) == 0
    generation = fs.store.resolve_generation(index)[0]
    manifest = json.loads((generation / "manifest.json").read_text())
    assert manifest["scan"]["roots"] == [str(root)]
    assert sql(
        generation / "inventory.duckdb",
        "SELECT path, value FROM inherited_judgments WHERE field='topic' ORDER BY path",
    ) == [
        {"path": str(root), "value": "fixture"},
        {"path": str(root / "child"), "value": "fixture"},
    ]


def test_native_boundary_through_parent_alias_is_still_not_walked(
    tmp_path, monkeypatch
):
    native = tmp_path / "physical" / "native"
    native.mkdir(parents=True)
    (native / "note.md").write_text("Synthetic native payload")
    alias = tmp_path / "alias"
    alias.symlink_to(native.parent, target_is_directory=True)
    monkeypatch.setattr(
        observations,
        "CONTENT_COLLECTION_BOUNDARIES",
        {str(native): "synthetic native owner"},
    )

    def forbidden(*a, **k):
        raise AssertionError("walked native root through an ancestor alias")

    monkeypatch.setattr(fs.os, "walk", forbidden)
    output = tmp_path / "files.jsonl"
    observations.content_walk([str(alias / "native")], output, 0)
    assert json.loads(output.read_text())["path"] == str(native)


def test_directory_alias_keeps_an_explicit_boundary_observation(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    destination = tmp_path / "outside"
    destination.mkdir()
    (destination / "note.md").write_text("Outside the selected scope")
    alias = root / "alias"
    alias.symlink_to(destination, target_is_directory=True)
    output = tmp_path / "files.jsonl"
    observations.content_walk([str(root)], output, 0)
    rows = list(map(json.loads, output.read_text().splitlines()))
    assert len(rows) == 1 and rows[0]["path"] == str(alias)
    assert rows[0]["kind"] == "collection_boundary"
    assert rows[0]["exclusion_reason"] == "directory alias not traversed"
    assert rows[0]["sha256"] is None


def test_content_type_accepts_a_relative_option_shaped_filename(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = Path("-report.md")
    source.write_text("Ordinary text\n")
    assert observations.content_magic_types([source]) == ["text/plain"]


def test_direct_root_alias_remains_an_error_without_enumeration(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(target, target_is_directory=True)

    def forbidden(*a, **k):
        raise AssertionError("enumerated a direct root alias")

    monkeypatch.setattr(fs.os, "walk", forbidden)
    monkeypatch.setattr(fs.os, "scandir", forbidden)
    for scan, name in (
        (observations.content_walk, "files.jsonl"),
        (observations.inventory_scan, "nodes.jsonl"),
    ):
        output = tmp_path / name
        if scan is observations.inventory_scan:
            scan([str(alias)], -1, output, 0)
        else:
            scan([str(alias)], output, 0)
        observed = json.loads(output.read_text())
        assert observed["path"] == str(alias) and observed["error"]


def test_repeated_physical_root_spellings_are_not_counted_twice(tmp_path, monkeypatch):
    root = tmp_path / "root"
    (root / "child").mkdir(parents=True)
    (root / "note.md").write_text("One observed file")
    monkeypatch.chdir(root)
    roots = [".", "../root"]
    inventory = tmp_path / "nodes.jsonl"
    assert observations.inventory_scan(roots, -1, inventory, 0) == 2
    rows = list(map(json.loads, inventory.read_text().splitlines()))
    assert len({row["path"] for row in rows}) == 2
    content = tmp_path / "files.jsonl"
    assert observations.content_walk(roots, content, 0) == 1
    assert json.loads(content.read_text())["path"] == str(root / "note.md")


def test_internal_duckdb_sessions_use_the_engine_resource_defaults(tmp_path):
    db = tmp_path / "defaults.duckdb"
    query = "SELECT current_setting('memory_limit'), current_setting('threads')"
    writer = fs.run_duckdb_file(db, "CREATE TABLE proof AS " + query, "budget")
    assert writer.returncode == 0, writer.stderr
    reader = fs.duckdb_query(db, query)
    assert reader.returncode == 0, reader.stderr
    default = subprocess.check_output(
        ["duckdb", "-no-init", "-noheader", "-list", ":memory:", "-c", query],
        text=True,
    )
    assert reader.stdout.strip() == default.strip()
    # The write/materialization route must apply the same policy as readers.
    stored = fs.duckdb_query(db, "SELECT * FROM proof")
    assert stored.returncode == 0, stored.stderr
    assert stored.stdout.strip() == reader.stdout.strip()


@pytest.mark.parametrize("owner_kind", ["directory", "missing", "file", None])
def test_writers_spill_to_a_scratch_directory_removed_afterwards(
    tmp_path, monkeypatch, owner_kind
):
    """Managed writers stay within their owner's cleanup; manual runs fall back."""
    scratch_root = tmp_path / "scratch"
    scratch_root.mkdir()
    monkeypatch.setattr(fs, "DUCKDB_SCRATCH_ROOT", scratch_root)
    owner_root = tmp_path / "job-scratch"
    if owner_kind == "directory":
        owner_root.mkdir()
    elif owner_kind == "file":
        owner_root.write_text("not a directory")
    if owner_kind is None:
        monkeypatch.delenv("AGENTCTL_SCRATCH", raising=False)
    else:
        monkeypatch.setenv("AGENTCTL_SCRATCH", str(owner_root))
    expected_root = owner_root if owner_kind == "directory" else scratch_root
    db = tmp_path / "generation" / "spill.duckdb"
    writer = fs.run_duckdb_file(
        db,
        "CREATE TABLE proof AS SELECT current_setting('temp_directory') AS spill",
        "spill",
    )
    assert writer.returncode == 0, writer.stderr
    spill = Path(fs.duckdb_query(db, "SELECT spill FROM proof").stdout.strip())
    assert spill.parent == expected_root
    assert spill.name.startswith("sinnix-fs-duckdb-")
    assert list(expected_root.iterdir()) == []
    assert list(scratch_root.iterdir()) == []
    # Without a usable owner or scratch volume, spill beside the database.
    monkeypatch.delenv("AGENTCTL_SCRATCH", raising=False)
    monkeypatch.setattr(fs, "DUCKDB_SCRATCH_ROOT", tmp_path / "absent")
    fallback = fs.run_duckdb_file(
        db,
        "CREATE OR REPLACE TABLE proof AS "
        "SELECT current_setting('temp_directory') AS spill",
        "spill",
    )
    assert fallback.returncode == 0, fallback.stderr
    spill = Path(fs.duckdb_query(db, "SELECT spill FROM proof").stdout.strip())
    assert spill.parent == db.parent
    assert sorted(path.name for path in db.parent.iterdir()) == ["spill.duckdb"]


def test_duckdb_diagnostics_distinguish_exhaustion_from_external_kill(
    tmp_path, monkeypatch
):
    """Fails if DuckDB running out of memory reads as an unexplained failure."""
    monkeypatch.setattr(fs, "DUCKDB_SCRATCH_ROOT", tmp_path / "absent")
    monkeypatch.setattr(
        fs, "DUCKDB_SETTINGS", "SET memory_limit='16MiB'; SET threads=1;"
    )
    db = tmp_path / "small.duckdb"
    # One list holding every row cannot be spilled.
    exhausted = fs.run_duckdb_file(
        db,
        "CREATE TABLE big AS SELECT list(i::VARCHAR || repeat('x', 64)) AS rows "
        "FROM range(2000000) r(i)",
        "exhaust",
    )
    assert exhausted.returncode != 0
    assert "Out of Memory Error" in exhausted.stderr
    assert "MiB" in exhausted.stderr

    killed = fs.describe_exit(
        subprocess.CompletedProcess(["duckdb"], -9, "", "details")
    )
    assert killed.stderr == "DuckDB was killed (SIGKILL).\ndetails"
    unrelated = fs.describe_exit(
        subprocess.CompletedProcess(["duckdb"], 1, "", "Parser Error: syntax")
    )
    assert unrelated.stderr == "Parser Error: syntax"


@pytest.mark.parametrize("stage", ["classification", "stat"])
@pytest.mark.parametrize("failure", [PermissionError, FileNotFoundError, OSError])
def test_inventory_entry_errors_make_ancestor_totals_incomplete(
    tmp_path, monkeypatch, stage, failure
):
    from contextlib import contextmanager

    root = tmp_path / "source"
    child = root / "child"
    child.mkdir(parents=True)
    (child / "readable.txt").write_bytes(b"seen")
    (child / "unavailable.txt").write_bytes(b"unknown")
    original = fs.os.scandir

    class Entry:
        def __init__(self, entry):
            self.entry = entry

        def __getattr__(self, name):
            return getattr(self.entry, name)

        def is_symlink(self):
            if stage == "classification":
                raise failure("synthetic metadata failure")
            return self.entry.is_symlink()

        def stat(self, **kwargs):
            raise failure("synthetic metadata failure")

    @contextmanager
    def scan(path):
        with original(path) as entries:
            yield iter(
                [
                    Entry(e)
                    if Path(path) == child and e.name == "unavailable.txt"
                    else e
                    for e in entries
                ]
            )

    monkeypatch.setattr(fs.os, "scandir", scan)
    source = tmp_path / "nodes.jsonl"
    assert observations.inventory_scan([str(root)], -1, source, 0) == 2
    monkeypatch.setattr(fs.os, "scandir", original)
    nodes = {r["path"]: r for r in map(json.loads, source.read_text().splitlines())}
    assert nodes[str(child)]["error"] is not None
    assert "unavailable.txt" in nodes[str(child)]["error"]
    assert failure.__name__ in nodes[str(child)]["error"]
    assert nodes[str(child)]["direct_bytes"] == 4
    db = tmp_path / "inventory.duckdb"
    fs.inventory_materialize(source, db)
    rows = sql(
        db,
        "SELECT total_bytes::BIGINT AS total_bytes, subtree_complete FROM inventory ORDER BY depth",
    )
    assert rows == [{"total_bytes": 4, "subtree_complete": False}] * 2


def test_magic_batch_checks_names_and_recovers_partial_response(tmp_path, monkeypatch):
    paths = [tmp_path / name for name in ("a\nb.txt", "x\udcff.txt", "-note.md")]
    for path, data in zip(paths, [b"hello\n", b"", b"%PDF-1.6\n"], strict=True):
        path.write_bytes(data)
    expected = [
        subprocess.check_output(["file", "-b", "--mime-type", "--", p]).decode().strip()
        for p in paths
    ]
    run = subprocess.run
    calls = []

    def recording(argv, **kwargs):
        calls.append(argv)
        result = run(argv, **kwargs)
        if len(calls) == 2:
            result.stdout = result.stdout.replace(os.fsencode(paths[0]), b"wrong")
        return result

    monkeypatch.setattr(subprocess, "run", recording)
    assert observations.content_magic_types(paths) == expected
    assert len(calls) == 1
    assert observations.content_magic_types(paths) == expected
    assert len(calls) == 4


def test_walk_batches_across_directories_and_rechecks_version(tmp_path, monkeypatch):
    root = tmp_path / "input"
    root.mkdir()
    for i in range(5):
        folder = root / str(i)
        folder.mkdir()
        (folder / "test.md").write_text("# Title\nBody")
    calls = []

    def probe(paths):
        calls.append(len(paths))
        if len(calls) == 1:
            paths[0].write_text("replacement")
        return ["text/plain"] * len(paths)

    monkeypatch.setattr(observations, "MAGIC_BATCH_SIZE", 3)
    monkeypatch.setattr(observations, "content_magic_types", probe)
    output = tmp_path / "files.jsonl"
    assert observations.content_walk([str(root)], output, 0) == 5
    rows = list(map(json.loads, output.read_text().splitlines()))
    assert calls == [3, 2]
    assert rows[0]["error"] == "changed before fingerprint"
    assert all(rows[0][key] is None for key in ("sha256", "head", "magic_type"))
    for row in rows[1:]:
        assert row["title"] == "Title" and row["line_count"] == 2
        assert row["sha256"] == hashlib.sha256(b"# Title\nBody").hexdigest()
