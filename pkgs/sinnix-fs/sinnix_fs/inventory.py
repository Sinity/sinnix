#!/usr/bin/env python3

"""Publish coherent filesystem inventories and judgment materializations.

`scan` scans into a private generation. `refresh` reuses retained scans and
refreshes classifications. One atomic pointer publishes a database and a validated manifest.
Authored ledgers remain outside generations.
`status` and `query` inspect one reopened generation; judgments actions read
or append authored definitions directly without scanning payloads.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from compression import zstd
from sinnix_lib.atomic import atomic_text_writer
from sinnix_lib.files import open_regular
from sinnix_lib.judgments import read_judgments

from sinnix_fs import generations as store
from sinnix_fs import judgments, observations

DEFAULT_ROOTS = ["/realm", "/outer-realm", "/mnt/nvme-1tb/development/project"]


# Let DuckDB size its buffer pool and workers. Seekable scan inputs let
# it spill to scratch instead of retaining pipe buffers outside the pool.
DUCKDB_SETTINGS = "SET preserve_insertion_order=false;"
# Outside a managed job, keep large temporary data on the scratch volume.
# Without that volume, use the unpublished generation beside its database.
DUCKDB_SCRATCH_ROOT = Path(
    os.environ.get("SINNIX_TEMPORARY_ROOT", "/mnt/nvme-1tb/development/scratch")
)


def scratch_root(fallback: Path) -> Path:
    """Use the job owner so its cleanup also covers killed writers."""
    for value in (os.environ.get("AGENTCTL_SCRATCH"), DUCKDB_SCRATCH_ROOT):
        if value:
            root = Path(value)
            if root.is_dir() and os.access(root, os.W_OK | os.X_OK):
                return root
    return fallback


def describe_exit(result: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    # SIGKILL alone cannot distinguish F9, pressure relief and kernel OOM.
    # Keep DuckDB's own diagnostics, including its actual buffer limit.
    if result.returncode == -9:
        result.stderr = f"DuckDB was killed (SIGKILL).\n{result.stderr or ''}"
    return result


def run_duckdb_file(
    db: Path, sql: str, script_name: str, producer=None, pass_fds=()
) -> subprocess.CompletedProcess:
    """Execute SQL through a private scratch file beside its staged database."""
    db.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix=f".{script_name}.",
        suffix=".sql",
        dir=db.parent,
        delete=False,
    ) as handle:
        script = Path(handle.name)
        scratch = Path(
            tempfile.mkdtemp(prefix="sinnix-fs-duckdb-", dir=scratch_root(db.parent))
        )
        handle.write(
            f"{DUCKDB_SETTINGS} SET temp_directory={sql_string(scratch)};\n{sql}"
        )
    try:
        command = ["duckdb", "-bail", "-no-init", str(db), "-f", str(script)]
        if producer is None:
            return describe_exit(
                subprocess.run(command, text=True, capture_output=True, check=False)
            )
        # SQL comes from -f; inherited pipe descriptors carry the scan rows.
        # Keep diagnostics in memory, never a second copy of the scan on disk.
        with subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            pass_fds=pass_fds,
        ) as process:
            try:
                producer()
                stdout, stderr = process.communicate()
            except BrokenPipeError:
                # DuckDB stopped reading: its own exit status and stderr say
                # why, and the caller reports them instead of the bare pipe.
                stdout, stderr = process.communicate()
                if process.returncode == 0:
                    raise
            except BaseException:
                process.kill()
                process.communicate()
                raise
            return describe_exit(
                subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            )
    finally:
        script.unlink(missing_ok=True)
        shutil.rmtree(scratch, ignore_errors=True)


def duckdb_query(db: Path, sql: str) -> subprocess.CompletedProcess:
    return describe_exit(
        subprocess.run(
            [
                "duckdb",
                "-readonly",
                "-no-init",
                str(db),
                "-noheader",
                "-list",
                "-c",
                DUCKDB_SETTINGS + "\n" + sql,
            ],
            text=True,
            capture_output=True,
            check=False,
        )
    )


def materialize_database(db: Path, sql: str, table: str) -> str:
    """Write inside the unpublished generation, in one transaction."""
    proc = run_duckdb_file(db, "BEGIN;\n" + sql + "\nCOMMIT;", "materialize")
    if proc.returncode:
        raise SystemExit(f"duckdb failed ({proc.returncode}): {proc.stderr}")
    check = duckdb_query(db, f"SELECT count(*) FROM {table}")
    if check.returncode or not check.stdout.strip().isdigit():
        raise ValueError(f"materialize validation failed: {check.stderr}")
    return check.stdout.strip()


def inventory_materialize(jsonl: Path, db: Path, *, sql_only=False):
    """Scan stream -> DuckDB, with the rolled-up subtree sizes.

    direct_bytes is what a directory holds itself; total_bytes is it plus
    everything under it. The rollup is done here rather than during the walk
    because it needs the whole tree, and doing it in SQL keeps the walk a
    single pass that can be interrupted.
    """
    sql = f"""
DROP TABLE IF EXISTS nodes;
CREATE TABLE nodes AS SELECT * FROM read_json_auto({sql_string(jsonl)}, format='newline_delimited', ignore_errors=false);

-- Recursive rollup: every node accumulates its own bytes plus its descendants'.
--
-- total_bytes used to be silently a FLOOR wherever a permission-denied leaf
-- sat in the subtree: the leaf's own direct_bytes is 0 (its contents were
-- never seen), that 0 gets summed like any other, and nothing on the parent
-- row said the number was incomplete. Measured live: the model store (now /realm/library/model, then /realm/media/model)
-- reported 35G that way while the true size (readable only as root) is 120G
-- -- a 3.4x undercount with no marker distinguishing it from a directory that
-- actually is 35G. subtree_complete/incomplete_reason close that gap: any
-- error anywhere in the subtree flips the root's subtree_complete to false and
-- names one reason, so total_bytes can be read as "at least this much" instead
-- of mistaken for a total.
DROP TABLE IF EXISTS rollup;
CREATE TABLE rollup AS
WITH RECURSIVE descend(root, path, direct_bytes, has_error, error_path) AS (
    SELECT path AS root, path, COALESCE(direct_bytes, 0),
           error IS NOT NULL, CASE WHEN error IS NOT NULL THEN path END
    FROM nodes
    UNION ALL
    SELECT d.root, n.path, COALESCE(n.direct_bytes, 0),
           n.error IS NOT NULL, CASE WHEN n.error IS NOT NULL THEN n.path END
    FROM descend d JOIN nodes n ON n.parent = d.path
)
SELECT root AS path,
       SUM(direct_bytes) AS total_bytes,
       COUNT(*) AS subtree_dirs,
       NOT bool_or(has_error) AS subtree_complete,
       CASE WHEN bool_or(has_error)
            THEN 'unreadable: ' || any_value(error_path) FILTER (WHERE has_error)
       END AS incomplete_reason
FROM descend GROUP BY root;

DROP VIEW IF EXISTS inventory;
CREATE VIEW inventory AS
SELECT n.*, r.total_bytes, r.subtree_dirs, r.subtree_complete, r.incomplete_reason
FROM nodes n LEFT JOIN rollup r USING (path);

"""
    if sql_only:
        return sql
    rows = materialize_database(db, sql, "inventory")
    print(f"sinnix-fs inventory: materialized {rows} rows -> {db}")


CONTENT_COLUMNS = {
    "schema": "VARCHAR",
    "path": "VARCHAR",
    "dir": "VARCHAR",
    "name": "VARCHAR",
    "ext": "VARCHAR",
    "bytes": "BIGINT",
    "mtime": "DOUBLE",
    "sha256": "VARCHAR",
    "sample_sha256": "VARCHAR",
    "fingerprint_kind": "VARCHAR",
    "fingerprint_bytes": "BIGINT",
    "title": "VARCHAR",
    "head": "VARCHAR",
    "magic_type": "VARCHAR",
    "line_count": "BIGINT",
    "error": "VARCHAR",
    "kind": "VARCHAR",
    "symlink_target": "VARCHAR",
    "exclusion_reason": "VARCHAR",
}


def sql_string(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def content_digest_views_sql(*, legacy: bool = False) -> str:
    """Rebuild only derived comparison views. V1 large hashes were samples.

    The source table remains an observation, not a destructive-cleanup plan.
    Legacy sample values are not eligible for exact-content grouping.
    """
    exact = (
        "schema = 'sinnix-fs-content-v1' AND bytes BETWEEN 0 AND 8388608"
        if legacy
        else "fingerprint_kind = 'sha256-full'"
    )
    sampled = "sha256" if legacy else "sample_sha256"
    sample_condition = (
        "schema = 'sinnix-fs-content-v1' AND bytes > 8388608"
        if legacy
        else "fingerprint_kind = 'sha256-head-tail-size-v1'"
    )
    return f"""
CREATE OR REPLACE VIEW duplicates AS
SELECT sha256, count(*) AS copies, sum(bytes) AS total_bytes,
       min(bytes) AS unit_bytes, list(path) AS paths, min(name) AS a_name
FROM files
WHERE error IS NULL AND {exact}
  AND regexp_full_match(sha256, '[0-9a-fA-F]{{64}}')
GROUP BY sha256, bytes HAVING count(*) > 1
ORDER BY (count(*)-1) * min(bytes) DESC;
CREATE OR REPLACE VIEW sampled_duplicate_candidates AS
SELECT {sampled} AS sample_sha256, count(*) AS candidates, min(bytes) AS unit_bytes,
       list(path) AS paths,
       'Sample equality only; full-byte verification and owner review required' AS limitation
FROM files WHERE error IS NULL AND {sample_condition}
  AND regexp_full_match({sampled}, '[0-9a-fA-F]{{64}}')
GROUP BY {sampled}, bytes HAVING count(*) > 1;
"""


def require_regular_index_input(path: Path, operation: str) -> bool:
    """Refuse invalid inputs without collapsing lookup errors into absence."""
    try:
        info = path.stat()
    except FileNotFoundError:
        print(f"sinnix-fs {operation}: missing {path}", file=sys.stderr)
        return False
    except OSError as exc:
        print(f"sinnix-fs {operation}: unavailable {path}: {exc}", file=sys.stderr)
        return False
    if not stat.S_ISREG(info.st_mode):
        print(f"sinnix-fs {operation}: not a regular file: {path}", file=sys.stderr)
        return False
    return True


def content_views_refresh(db: Path) -> int:
    """Repair comparison semantics without rescanning or changing file rows."""
    if not require_regular_index_input(db, "content-views"):
        return 1
    probe = duckdb_query(
        db,
        "SELECT column_name FROM information_schema.columns WHERE table_name='files'",
    )
    if probe.returncode:
        print(probe.stderr, file=sys.stderr)
        return 1
    columns = set(probe.stdout.splitlines())
    if not {"schema", "path", "bytes", "sha256", "error", "name"} <= columns:
        raise ValueError(
            "content files table does not satisfy the observed v1/v2 contract"
        )
    legacy = not {"fingerprint_kind", "sample_sha256"} <= columns
    proc = run_duckdb_file(
        db,
        "BEGIN TRANSACTION;\n" + content_digest_views_sql(legacy=legacy) + "COMMIT;",
        "content-views",
    )
    if proc.returncode:
        print(proc.stderr, file=sys.stderr)
        return 1
    print(
        f"sinnix-fs content-views: corrected {'legacy v1' if legacy else 'typed'} comparison views; source rows and payloads unchanged"
    )
    return 0


def content_materialize(jsonl: Path, db: Path, *, sql_only=False):
    columns = (
        "{"
        + ", ".join(
            sql_string(k) + ": " + sql_string(v) for k, v in CONTENT_COLUMNS.items()
        )
        + "}"
    )
    exact = "regexp_full_match(sha256, '[0-9a-fA-F]{64}') AND error IS NULL AND bytes >= 0 AND ((schema = 'sinnix-fs-content-v2' AND fingerprint_kind = 'sha256-full') OR (schema = 'sinnix-fs-content-v1' AND bytes <= 8388608))"
    sample = "error IS NULL AND bytes > 8388608 AND ((schema = 'sinnix-fs-content-v2' AND fingerprint_kind = 'sha256-head-tail-size-v1' AND regexp_full_match(sample_sha256, '[0-9a-fA-F]{64}')) OR (schema = 'sinnix-fs-content-v1' AND regexp_full_match(sha256, '[0-9a-fA-F]{64}')))"
    sql = f"""
DROP TABLE IF EXISTS files;
CREATE TABLE files AS
SELECT * EXCLUDE (sha256, sample_sha256, fingerprint_kind),
  CASE WHEN {exact} THEN lower(sha256) ELSE NULL END AS sha256,
  CASE WHEN {sample} THEN lower(CASE WHEN schema = 'sinnix-fs-content-v1' THEN sha256 ELSE sample_sha256 END) ELSE NULL END AS sample_sha256,
  CASE WHEN {exact} THEN 'sha256-full' WHEN {sample} THEN 'sha256-head-tail-size-v1' ELSE NULL END AS fingerprint_kind,
  -- Prose a person reads. This is the corpus that enters text embedding and
  -- per-file classification.
  ext IN ('.md','.markdown','.txt','.html','.htm','.pdf','.epub','.rst') AS document_like,
  -- Tabular: classifiable, but not prose. Clusters and embeds differently, so
  -- it stays out of the text corpus by default rather than diluting it.
  ext IN ('.csv','.tsv') AS data_like
FROM read_json({sql_string(jsonl)}, format='newline_delimited', columns={columns}, ignore_errors=false);

-- Full hashes and large-file samples have deliberately separate views.
{content_digest_views_sql()}

-- Same name in many directories: near-duplicates the hash cannot catch,
-- because someone edited one copy.
DROP VIEW IF EXISTS scattered_names;
CREATE VIEW scattered_names AS
SELECT name, count(*) AS copies, count(DISTINCT dir) AS dirs, list(DISTINCT dir) AS where_
FROM files GROUP BY name HAVING count(DISTINCT dir) > 2
ORDER BY count(DISTINCT dir) DESC;

-- The population split, so a coverage query never has to restate the
-- predicate. Structured-data rows (export payloads, archive internals) are
-- neither document_like nor data_like and are characterised at container
-- level, never queued per file.
DROP VIEW IF EXISTS population;
CREATE VIEW population AS
SELECT CASE WHEN document_like THEN 'document'
            WHEN data_like     THEN 'tabular'
            ELSE 'structured-data' END AS population,
       count(*) AS files, sum(bytes) AS bytes
FROM files GROUP BY 1;

"""
    if sql_only:
        return sql
    rows = materialize_database(db, sql, "files")
    print(f"sinnix-fs content: materialized {rows} rows -> {db}")


# =====================================================================
# ledger
# =====================================================================

LEDGER_DOC = """Refresh classifications against one retained scan generation.

Authored judgments remain unchanged. Shared validation and ranking govern direct
lookup and SQL: operator precedence, timestamp ordering, explicit conflicting
ties, component-aware prefixes and full-digest-only joins. Invalid historical
definitions remain in the raw ledger and are excluded from effective results.
The validated database and manifest publish through one atomic pointer.
"""


LEDGER_SQL = r"""
-- JSON readers are supplied by the declared DuckDB runtime. No extension
-- installation or home-directory cache is part of ledger materialization.

DROP TABLE IF EXISTS judgments;
CREATE TABLE judgments AS
SELECT * FROM read_json({judgments_jsonl}, columns={ledger_columns}, ignore_errors=false);
DROP VIEW IF EXISTS resolved_judgments;
CREATE VIEW resolved_judgments AS
SELECT * FROM effective_judgments;

-- A prefix matches its exact address or descendants at a component boundary.
-- Resolve overlapping rules on the small set of lexical boundaries, then
-- map each path to its interval once. Exact digest judgments still outrank
-- prefix inheritance.
DROP VIEW IF EXISTS prefix_judgments;
CREATE VIEW prefix_judgments AS
SELECT target, field, value, confidence, observation, method, evidence, ts,
       substr(target, 8) AS prefix
FROM resolved_judgments
WHERE target LIKE 'prefix:%';

-- All relations resolve against local tables in the published database.
DROP TABLE IF EXISTS all_paths;
CREATE TABLE all_paths AS
-- Directory boundaries and failed directory reads also occur in files.
-- Count their location once, retaining the full hash from a file observation.
-- Conflicting full hashes for one location cannot establish one content ID.
SELECT path,
       CASE WHEN min(sha256) = max(sha256) THEN min(sha256) ELSE NULL END AS sha256
FROM (
    SELECT path, NULL AS sha256 FROM nodes
    UNION ALL
    SELECT path, CASE WHEN error IS NULL AND {exact_clause}
    AND regexp_full_match(sha256, '[0-9a-fA-F]{{64}}') THEN lower(sha256) END AS sha256 FROM files
) GROUP BY path;

-- Only paths that DO match something appear here (an inner join, not a
-- left join): the "no row at all" case is what QUALIFYing against the full
-- path population in `coverage` below is for, and this view stays a clean
-- "here is what governs each classified path" rather than a padded table.
-- sha256 exact matches always outrank the longest prefix match for the
-- same (path, field) -- a specific judgment about one file wins over a
-- general one about its directory.
DROP TABLE IF EXISTS inherited_judgments;
CREATE TABLE inherited_judgments AS
WITH boundaries AS (
    -- A filesystem path cannot contain NUL. [P, P || chr(0)) contains
    -- only the exact path P; [P || '/', P || '0') contains its descendants.
    -- The active rules are constant between successive boundaries.
    SELECT rtrim(prefix, '/') AS boundary FROM prefix_judgments
    UNION SELECT rtrim(prefix, '/') || chr(0) FROM prefix_judgments
    UNION SELECT rtrim(prefix, '/') || '/' FROM prefix_judgments
    UNION SELECT rtrim(prefix, '/') || '0' FROM prefix_judgments
), winners AS (
    SELECT b.boundary, pj.field, pj.value, pj.confidence, pj.observation,
           pj.method, pj.evidence, pj.prefix AS via_prefix
    FROM boundaries b
    JOIN prefix_judgments pj ON
        b.boundary = rtrim(pj.prefix, '/')
        OR starts_with(b.boundary, rtrim(pj.prefix, '/') || '/')
    QUALIFY row_number() OVER (
        PARTITION BY b.boundary, pj.field ORDER BY length(pj.prefix) DESC
    ) = 1
), segments AS (
    -- Join to disjoint half-open ranges. The last boundary ends the last
    -- rule, so paths at or beyond it need no prefix judgment.
    SELECT p.path, p.sha256, r.boundary
    FROM all_paths p
    JOIN (
        SELECT boundary, lead(boundary) OVER (ORDER BY boundary) AS next_boundary
        FROM boundaries
    ) r ON p.path >= r.boundary AND p.path < r.next_boundary
), exact_matches AS (
    SELECT p.path, p.sha256, rj.field, rj.value, rj.confidence, rj.observation,
           rj.method, rj.evidence, NULL::VARCHAR AS via_prefix
    FROM all_paths p
    JOIN resolved_judgments rj ON rj.target = 'sha256:' || p.sha256
    WHERE p.sha256 IS NOT NULL
)
SELECT p.path, p.sha256, w.field, w.value, w.confidence, w.observation,
       w.method, w.evidence, w.via_prefix
FROM segments p JOIN winners w USING (boundary)
ANTI JOIN exact_matches e ON e.path = p.path AND e.field = w.field
UNION ALL
SELECT * FROM exact_matches;

-- Coverage: four disjoint states per (path, field). Built against the
-- 'subject' field, the one the system charter's routing decisions actually
-- key on; other fields (owner, provenance, lifecycle...) can be queried the
-- same way by re-running this view with a different field filter -- kept as
-- one field here rather than a cross-product over all fields, because that
-- cross-product is exactly the kind of premature generality the operating
-- contract warns against and nothing downstream needs it yet.
DROP TABLE IF EXISTS coverage;
CREATE TABLE coverage AS
WITH subject_state AS (
    SELECT p.path,
           CASE
             WHEN ij.field IS NULL THEN 'not_yet_examined'
             WHEN ij.observation = 'not_applicable' OR ij.observation = 'withheld' THEN 'exempt'
             WHEN ij.observation = 'ambiguous' THEN 'ambiguous'
             WHEN ij.observation = 'unknown' THEN 'unclassifiable'
             ELSE 'classified'
           END AS state
    FROM all_paths p
    LEFT JOIN inherited_judgments ij ON ij.path = p.path AND ij.field = 'subject'
)
SELECT state, count(*) AS paths,
       round(100.0 * count(*) / sum(count(*)) OVER (), 1) AS pct
FROM subject_state GROUP BY state ORDER BY paths DESC;
"""

LEDGER_OBJECT_KIND = {
    "resolved_judgments": "VIEW",
    "prefix_judgments": "VIEW",
    "effective_judgments": "TABLE",
    "all_paths": "TABLE",
    "inherited_judgments": "TABLE",
    "coverage": "TABLE",
}


def ledger_run(index_dir: Path, judgments_path: Path | None = None, *, sql_only=False):
    judgments = judgments_path or index_dir / "judgments.jsonl"
    inv_db = index_dir / "inventory.duckdb"
    for p in (judgments,) if sql_only else (judgments, inv_db):
        if not require_regular_index_input(p, "ledger"):
            return 1

    from sinnix_lib.judgments import effective_target_judgments

    ledger = read_judgments(judgments)
    columns = "{target:'VARCHAR', field:'VARCHAR', value:'JSON', confidence:'DOUBLE', observation:'VARCHAR', method:'VARCHAR', evidence:'VARCHAR', ts:'VARCHAR'}"
    effective = index_dir / ".effective.jsonl"
    with atomic_text_writer(effective, fsync=False, mode=0o600) as handle:
        for record in effective_target_judgments(ledger):
            handle.write(json.dumps(record) + "\n")
    # A prior run may have left an object with the same name as a different
    # kind (view vs table) -- DROP ... IF EXISTS does not suppress a type
    # mismatch, only a missing name, so a plain drop-then-create can fail
    # against the catalog's actual current state. Query it and drop each
    # target object precisely as whatever it currently is, before running the
    # real script.
    existing = {}
    if not sql_only:
        catalog_probe = (
            "SELECT table_name, 'TABLE' FROM duckdb_tables() "
            "UNION ALL SELECT view_name, 'VIEW' FROM duckdb_views();"
        )
        probe = subprocess.run(
            [
                "duckdb",
                str(inv_db),
                "-csv",
                "-no-init",
                "-c",
                DUCKDB_SETTINGS + "\n" + catalog_probe,
            ],
            text=True,
            capture_output=True,
        )
        if probe.returncode == 0:
            for line in probe.stdout.splitlines()[1:]:
                if "," not in line:
                    continue
                n, kind = line.rsplit(",", 1)
                existing[n.strip('"')] = kind
    precise_drops = "\n".join(
        f"DROP {existing[name]} IF EXISTS {name};"
        for name in LEDGER_OBJECT_KIND
        if name in existing and existing[name] != LEDGER_OBJECT_KIND[name]
    )

    typed = True
    if not sql_only:
        columns_probe = duckdb_query(
            inv_db,
            "SELECT column_name FROM information_schema.columns WHERE table_name='files'",
        )
        if columns_probe.returncode:
            print(columns_probe.stderr, file=sys.stderr)
            return 1
        typed = "fingerprint_kind" in columns_probe.stdout.splitlines()
    exact_clause = (
        "fingerprint_kind = 'sha256-full'"
        if typed
        else "schema = 'sinnix-fs-content-v1' AND bytes BETWEEN 0 AND 8388608"
    )

    sql = LEDGER_SQL.format(
        judgments_jsonl=sql_string(judgments),
        ledger_columns=columns,
        exact_clause=exact_clause,
    )
    statements = f"""
{precise_drops}
CREATE OR REPLACE TABLE effective_judgments AS
SELECT * FROM read_json({sql_string(effective)}, columns={columns}, ignore_errors=false);
{sql}
"""
    if sql_only:
        return statements
    full_sql = (
        "BEGIN TRANSACTION;\n" + statements + "\nCOMMIT;\nSELECT * FROM coverage;"
    )
    try:
        proc = run_duckdb_file(inv_db, full_sql, ".ledger.sql")
    finally:
        effective.unlink(missing_ok=True)
    if proc.returncode != 0:
        print(f"sinnix-fs ledger: duckdb failed: {proc.stderr}", file=sys.stderr)
        return 1
    print(proc.stdout)
    print(
        f"sinnix-fs ledger: materialized resolved_judgments, prefix_judgments, "
        f"inherited_judgments, coverage in {inv_db}",
        file=sys.stderr,
    )
    return 0


RELATIONS = {
    "inventory.duckdb": (
        "nodes",
        "rollup",
        "inventory",
        "files",
        "duplicates",
        "sampled_duplicate_candidates",
        "scattered_names",
        "population",
        "judgments",
        "resolved_judgments",
        "prefix_judgments",
        "all_paths",
        "inherited_judgments",
        "coverage",
    ),
}


def validate_generation(stage: Path) -> dict:
    counts = {}
    # Every call starts a fresh process, so none can borrow writer attachments.
    for database, relations in RELATIONS.items():
        for relation in relations:
            result = duckdb_query(stage / database, f"SELECT count(*) FROM {relation}")
            if result.returncode or not result.stdout.strip().isdigit():
                raise ValueError(
                    f"reopened {database}.{relation} failed: {result.stderr}"
                )
            counts[database + "." + relation] = int(result.stdout.strip())
    return counts


def source_identity(path: Path) -> dict:
    info = path.stat()
    return {
        "path": str(path),
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "observed_at": dt.datetime.fromtimestamp(
            info.st_mtime, dt.timezone.utc
        ).isoformat(),
    }


def generation_coverage(path: Path) -> dict:
    result = duckdb_query(
        path / "inventory.duckdb",
        "SELECT count(*) FILTER (WHERE error IS NOT NULL) || ',' || count(*) FILTER (WHERE prune_reason IS NOT NULL) FROM nodes",
    )
    if result.returncode:
        raise ValueError(f"coverage check failed: {result.stderr}")
    errors, pruned = map(int, result.stdout.strip().split(","))
    columns = duckdb_query(
        path / "inventory.duckdb",
        "SELECT column_name FROM information_schema.columns WHERE table_name='files'",
    )
    if columns.returncode:
        raise ValueError(f"content coverage schema check failed: {columns.stderr}")
    has_boundaries = "kind" in columns.stdout.splitlines()
    boundary_count = (
        "count(*) FILTER (WHERE kind = 'collection_boundary')"
        if has_boundaries
        else "NULL"
    )
    # Alias targets are deliberately not traversed. Keep their coverage gap
    # visible without diagnosing an intentional boundary as a read failure.
    content = duckdb_query(
        path / "inventory.duckdb",
        f"SELECT count(*) FILTER (WHERE error IS NOT NULL AND error != 'alias not traversed'), {boundary_count}, count(*) FILTER (WHERE error = 'alias not traversed') FROM files",
    )
    if content.returncode:
        raise ValueError(f"content coverage check failed: {content.stderr}")
    observed_errors, observed_boundaries, observed_aliases = (
        content.stdout.strip().split("|")
    )
    content_errors = int(observed_errors)
    content_aliases = int(observed_aliases)
    content_boundaries = int(observed_boundaries) if has_boundaries else None
    return {
        "incomplete": bool(
            errors
            or pruned
            or content_errors
            or content_aliases
            or content_boundaries is None
            or content_boundaries
        ),
        "directory_errors": errors,
        "pruned_directories": pruned,
        "content_errors": content_errors,
        "content_boundaries": content_boundaries,
        "content_aliases_not_traversed": content_aliases,
        "scope": "generic metadata and bounded content scan; native payload coverage remains owner-specific",
    }


def scan_generation(stage: Path, roots: list[str], judgments: Path) -> None:
    """Materialize bounded file-backed scans in one DuckDB transaction.

    DuckDB cannot spill its input buffers when read_json reads a pipe. The
    multi-GB content stream therefore exceeds the service memory boundary
    even when the buffer-manager limit is correct. Seekable scratch files
    allow the parser to stream and spill; they are not published artifacts.
    Zstandard keeps them about a tenth of the plain JSON, so the scratch
    copy no longer doubles the scan's writes; DuckDB detects `.zst` itself.
    The files are discarded with the directory, so they are not fsynced.
    """
    database = stage / "inventory.duckdb"
    try:
        with tempfile.TemporaryDirectory(
            prefix="sinnix-fs-scan-", dir=scratch_root(stage)
        ) as directory:
            nodes = Path(directory) / "nodes.jsonl.zst"
            files = Path(directory) / "files.jsonl.zst"
            with zstd.open(nodes, "wt", encoding="utf-8") as out:
                observations.inventory_scan(roots, -1, out, 2000)
            with zstd.open(files, "wt", encoding="utf-8") as out:
                observations.content_walk(roots, out, 5000)
            sql = "SET wal_autocheckpoint='0B'; BEGIN TRANSACTION;\n"
            sql += inventory_materialize(nodes, database, sql_only=True)
            sql += content_materialize(files, database, sql_only=True)
            sql += ledger_run(stage, judgments, sql_only=True)
            sql += "\nCOMMIT;"
            result = run_duckdb_file(database, sql, "scan")
            if result.returncode:
                raise ValueError(f"scan materialization failed: {result.stderr}")
    finally:
        (stage / ".effective.jsonl").unlink(missing_ok=True)


def publish_generation(
    index_dir: Path, *, roots=None, retained_inputs: Path | None = None
) -> int:
    """Publish one validated derived generation; authored ledgers stay outside."""
    index_dir.mkdir(parents=True, exist_ok=True)
    generations = index_dir / "generations"
    generations.mkdir(mode=0o700, exist_ok=True)
    with open_regular(index_dir / "publication.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        name = (
            dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S")
            + "-"
            + uuid.uuid4().hex[:12]
        )
        stage = generations / (".building-" + name)
        stage.mkdir(mode=0o700)
        try:
            ledger = read_judgments(index_dir / "judgments.jsonl")
            # Freeze the exact reviewed ledger for this build without making it authored state.
            ledger_copy = stage / ".judgments-input.jsonl"
            shutil.copyfile(index_dir / "judgments.jsonl", ledger_copy)
            if read_judgments(ledger_copy)["sha256"] != ledger["sha256"]:
                raise ValueError("judgment ledger changed before build")
            if roots is None:
                previous = retained_inputs or store.resolve_generation(index_dir)[0]
                for filename in store.DERIVED_FILES:
                    source = previous / filename
                    # Reflink retains scan evidence without borrowing mutable DB pages.
                    result = subprocess.run(
                        [
                            "cp",
                            "--reflink=auto",
                            "--preserve=mode,timestamps",
                            str(source),
                            str(stage / filename),
                        ],
                        check=False,
                    )
                    if result.returncode:
                        raise ValueError(f"cannot preserve {source}")
                if (previous / "content.duckdb").is_file():
                    migration = run_duckdb_file(
                        stage / "inventory.duckdb",
                        f"""
ATTACH {sql_string(previous / "content.duckdb")} AS legacy (READ_ONLY);
DROP TABLE IF EXISTS files;
CREATE TABLE files AS SELECT * FROM legacy.files;
CREATE OR REPLACE VIEW scattered_names AS SELECT name, count(*) AS copies, count(DISTINCT dir) AS dirs, list(DISTINCT dir) AS where_ FROM files GROUP BY name HAVING count(DISTINCT dir) > 2 ORDER BY count(DISTINCT dir) DESC;
CREATE OR REPLACE VIEW population AS SELECT CASE WHEN document_like THEN 'document' WHEN data_like THEN 'tabular' ELSE 'structured-data' END AS population, count(*) AS files, sum(bytes) AS bytes FROM files GROUP BY 1;
""",
                        "legacy-import",
                    )
                    if migration.returncode:
                        raise ValueError(migration.stderr)
                prior_manifest = previous / "manifest.json"
                scan = (
                    store.read_json_metadata(prior_manifest)["scan"]
                    if prior_manifest.exists()
                    else {
                        "kind": "retained-inputs",
                        "fresh": False,
                        "inputs": [
                            source_identity(previous / n) for n in store.DERIVED_FILES
                        ],
                        "exclusions": "historical exclusions were not recorded; no fresh coverage claim",
                    }
                )
            else:
                roots = [str(Path(root).absolute()) for root in roots]
                started = dt.datetime.now(dt.timezone.utc).isoformat()
                scan_generation(stage, roots, ledger_copy)
                scan = {
                    "kind": "filesystem-walk",
                    "started_at": started,
                    "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "roots": roots,
                    "content_exclusions": list(observations.CONTENT_EXCLUDE_PREFIXES),
                    "content_collection_boundaries": dict(
                        observations.CONTENT_COLLECTION_BOUNDARIES
                    ),
                    "excluded_components": sorted(
                        observations.CONTENT_EXCLUDE_DIR_PARTS
                    ),
                }
            if roots is None and content_views_refresh(stage / "inventory.duckdb"):
                raise ValueError("content comparison view refresh failed")
            if roots is None and ledger_run(stage, ledger_copy):
                raise ValueError("ledger construction failed")
            ledger_copy.unlink()
            counts = validate_generation(stage)
            manifest = {
                "schema": "sinnix.fs-generation.v1",
                "generation": name,
                "operation": "scan"
                if roots is not None
                else ("restore" if retained_inputs is not None else "refresh"),
                "published_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "scan": scan,
                "ledger_sha256": ledger["sha256"],
                "ledger_records": ledger["records"],
                "invalid_definitions": ledger["issues"],
                "relations": counts,
                "coverage": generation_coverage(stage),
                "artifacts": {
                    n: {**source_identity(stage / n), "path": n}
                    for n in store.DERIVED_FILES
                },
            }
            final = store.publish(stage, manifest)
        except (Exception, SystemExit, KeyboardInterrupt) as exc:
            with atomic_text_writer(
                index_dir / "last-attempt.json", fsync=True, mode=0o600
            ) as handle:
                json.dump(
                    {
                        "status": "failed",
                        "candidate": str(stage),
                        "reason": str(exc) or type(exc).__name__,
                    },
                    handle,
                )
            # Failed candidates remain private, preserving the reason and partial work.
            raise

        # Neither retirement nor writing to a closed pipe can undo the switch.
        with atomic_text_writer(
            index_dir / "last-attempt.json", fsync=True, mode=0o600
        ) as handle:
            json.dump({"status": "published", "generation": name}, handle)
        if retained_inputs is None:
            store.retire_predecessors(final)
        print(json.dumps(manifest))
        return 0


def cmd_ledger(args: argparse.Namespace) -> int:
    return publish_generation(args.index_dir, retained_inputs=args.retained_inputs)


def cmd_run(args: argparse.Namespace) -> int:
    """Build a fresh scan and publish one coherent generation."""
    from .maintenance import admission

    decision = admission(Path("/realm"))
    if not decision["admitted"]:
        print(json.dumps(decision), file=sys.stderr)
        return 1
    return publish_generation(Path(args.out_dir), roots=args.root or DEFAULT_ROOTS)


def cmd_status(args: argparse.Namespace) -> int:
    result = {}
    attempt = args.index_dir / "last-attempt.json"
    try:
        attempt.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        result["last_attempt_error"] = str(exc)
    else:
        try:
            receipt = store.read_json_metadata(attempt)
            if not isinstance(receipt, dict) or receipt.get("status") not in (
                "published",
                "failed",
            ):
                raise ValueError("invalid publication receipt status")
            required = (
                ("generation",)
                if receipt["status"] == "published"
                else ("candidate", "reason")
            )
            if any(
                not isinstance(receipt.get(key), str) or not receipt[key].strip()
                for key in required
            ):
                raise ValueError("invalid publication receipt fields")
            result["last_attempt"] = receipt
        except (OSError, ValueError) as exc:
            result["last_attempt_error"] = str(exc)
    generations = args.index_dir / "generations"
    result["unpublished_candidates"] = []
    try:
        generations.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        result.update(unpublished_candidates=None, candidate_inventory_error=str(exc))
    else:
        try:
            with os.scandir(generations) as entries:
                result["unpublished_candidates"] = sorted(
                    entry.path
                    for entry in entries
                    if entry.name.startswith(".building-")
                    and entry.is_dir(follow_symlinks=False)
                )
        except OSError as exc:
            result.update(
                unpublished_candidates=None, candidate_inventory_error=str(exc)
            )
    lock = args.index_dir / "publication.lock"
    result["publication_in_progress"] = False
    try:
        with open_regular(lock, "r") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                result["publication_in_progress"] = True
    except FileNotFoundError:
        pass
    except OSError as exc:
        # Unknown lock state must not claim that publication is idle.
        result.update(publication_in_progress=None, publication_state_error=str(exc))
    try:
        with store.current_generation(args.index_dir) as (generation, manifest):
            if (
                not isinstance(manifest.get("scan"), dict)
                or not isinstance(manifest.get("invalid_definitions"), list)
                or not isinstance(manifest.get("ledger_sha256"), str)
                or not re.fullmatch(r"[0-9a-fA-F]{64}", manifest["ledger_sha256"])
            ):
                raise ValueError("invalid generation status metadata")
            validate_generation(generation)
            scan = manifest["scan"].copy()
            if scan.get("kind") == "fresh":
                # Historical manifests describe how the observations originated.
                scan["kind"] = "filesystem-walk"
            finished = scan.get("finished_at")
            age = None
            if finished is not None:
                if not isinstance(finished, str):
                    raise ValueError("invalid scan timestamp")
                observed = dt.datetime.fromisoformat(finished)
                if observed.tzinfo is None:
                    raise ValueError("scan timestamp has no timezone")
                age = int((dt.datetime.now(dt.timezone.utc) - observed).total_seconds())
            result.update(
                valid=True,
                published_at=manifest.get("published_at"),
                operation=manifest.get("operation", "unknown"),
                scan_age_seconds=age,
                scan_roots_match_defaults=scan.get("roots") == DEFAULT_ROOTS,
                generation=str(generation),
                scan=scan,
                invalid_definitions=manifest["invalid_definitions"],
                coverage=generation_coverage(generation),
                coverage_limitation="bounded generic inspection; native stores and exclusions require owner evidence",
            )
            try:
                result["classifications_stale"] = (
                    read_judgments(args.index_dir / "judgments.jsonl")["sha256"]
                    != manifest["ledger_sha256"]
                )
            except (OSError, ValueError) as exc:
                result.update(classifications_stale=True, current_ledger_error=str(exc))
    except (OSError, ValueError) as exc:
        result.update(valid=False, reason=str(exc))
    print(json.dumps(result, indent=2))
    return (
        0
        if result["valid"]
        and not result["classifications_stale"]
        and not any(
            key in result
            for key in (
                "publication_state_error",
                "last_attempt_error",
                "candidate_inventory_error",
            )
        )
        else 1
    )


def cmd_query(args: argparse.Namespace) -> int:
    with store.current_generation(args.index_dir) as (generation, _):
        # Read-only databases still permit external COPY writes. Safe mode locks
        # external access off. Apply settings before safe mode locks configuration;
        # never execute caller SQL until safe mode is enabled. Skip user init files.
        proc = subprocess.run(
            [
                "duckdb",
                "-readonly",
                "-no-init",
                "-json",
                str(generation / args.database),
                "-cmd",
                DUCKDB_SETTINGS,
                "-cmd",
                ".safe_mode",
                "-c",
                args.sql,
            ],
            check=False,
        )
        return proc.returncode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="sinnix-fs",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = ap.add_subparsers(dest="command", required=True)

    led = sub.add_parser(
        "refresh",
        description=LEDGER_DOC,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="Materialize the judgment ledger into resolved judgments, prefix inheritance and a coverage report",
    )
    led.add_argument(
        "--index-dir",
        type=Path,
        default=Path("/realm/state/fs-index"),
        help="owner directory containing authored ledgers and the current generation pointer",
    )
    led.add_argument(
        "--retained-inputs",
        type=Path,
        help="Explicit recovery source of dated scan artifacts",
    )
    led.set_defaults(func=cmd_ledger)

    run = sub.add_parser(
        "scan",
        description=cmd_run.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        help="Build and publish one fresh filesystem-index generation",
    )
    run.add_argument(
        "--root",
        action="append",
        default=None,
        help=f"Filesystem root to walk (repeatable). Default: {DEFAULT_ROOTS}",
    )
    run.add_argument("--out-dir", default="/realm/state/fs-index")
    run.set_defaults(func=cmd_run)

    status = sub.add_parser(
        "status",
        help="Validate a reopened generation and distinguish stale classifications or failed publication",
    )
    status.add_argument("--index-dir", type=Path, default=Path("/realm/state/fs-index"))
    status.set_defaults(func=cmd_status)
    query = sub.add_parser(
        "query", help="Run read-only SQL against one resolved generation"
    )
    query.add_argument("--index-dir", type=Path, default=Path("/realm/state/fs-index"))
    query.add_argument(
        "--database", choices=list(RELATIONS), default="inventory.duckdb"
    )
    query.add_argument("sql")
    query.set_defaults(func=cmd_query)
    judgments.register(sub)
    from sinnix_lib.note_links import command as note_links_command

    note_links = sub.add_parser(
        "notes", help="Plan unambiguous legacy Markdown links without writing notes"
    )
    note_links.add_argument("--root", type=Path, action="append", required=True)
    note_links.add_argument("--reference-root", type=Path, action="append", default=[])
    note_links.add_argument("--exclude-component", action="append", default=[])
    note_links.add_argument("--max-files", type=int, default=2000)
    note_links.add_argument("--max-bytes", type=int, default=32 << 20)
    note_links.add_argument("--max-file-bytes", type=int, default=2 << 20)
    note_links.add_argument("--max-depth", type=int, default=12)
    note_links.set_defaults(func=note_links_command)
    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, OSError) as exc:
        if args.command not in ("classify", "notes"):
            raise
        print(f"sinnix-fs {args.command}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
