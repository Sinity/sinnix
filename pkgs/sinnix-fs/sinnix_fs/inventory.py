#!/usr/bin/env python3

"""Publish coherent filesystem inventories and judgment materializations.

`run` scans into a private generation. `ledger` reuses retained scans and
refreshes classifications. One atomic pointer publishes a database and a validated manifest.
Authored ledgers remain outside generations.
`status` and `query` inspect one reopened generation; judgments actions read
or append authored definitions directly without scanning payloads.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import grp
import hashlib
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter, deque
from contextlib import nullcontext
from pathlib import Path

from sinnix_lib.atomic import atomic_text_writer
from sinnix_lib.files import open_regular
from sinnix_lib.judgments import (
    JUDGMENT_FACETS,
    JUDGMENT_LIMIT_BYTES,
    ROLE_VOCABULARY,
    ROLE_VOCABULARY_VERSION,
    effective_role_audit,
    read_judgments,
    resolve_judgments,
    resolve_judgments_many,
    validate_role_decisions,
)

DEFAULT_ROOTS = ["/realm", "/outer-realm", "/mnt/nvme-1tb/development/project"]


def safe(value):
    """Filenames on this system are not all valid UTF-8.

    os.scandir hands back surrogate escapes for undecodable bytes, and
    json.dumps then refuses to encode them -- killing a whole-filesystem walk
    over one badly-named file. Replace the unencodable parts rather than skip
    the entry: the name is degraded, the record survives.
    """
    if isinstance(value, str):
        return value.encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {safe(k): safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [safe(v) for v in value]
    return value


# DuckDB otherwise sizes buffers and workers from the whole host, even inside
# the unit's memory boundary. The fs_index_scan and fs_index_restore
# operations run in a 3G envelope with no swap (unit_properties in
# .agentctl/project.toml). Give the buffer manager 1 GiB
# so the remaining envelope covers allocations outside that manager, the
# scanning Python process and file metadata; the buffer limit is not a
# bound on the complete process working set.
#
# A bounded buffer manager is not sufficient for pipe input: DuckDB retains
# its pipe-read buffers outside spillable memory. Use seekable temporary
# scan files (the retained October scan was measured to fit with file input).
DUCKDB_MEMORY_LIMIT = "1GiB"
DUCKDB_SETTINGS = f"SET memory_limit='{DUCKDB_MEMORY_LIMIT}'; SET threads=2; SET preserve_insertion_order=false;"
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


def name_memory_limit(
    result: subprocess.CompletedProcess,
) -> subprocess.CompletedProcess:
    """Make a memory failure say which limit was hit and where it is set."""
    if result.returncode == -9:
        reason = (
            "DuckDB was killed (SIGKILL), most likely by the memory limit of the "
            f"unit running it; its own limit is {DUCKDB_MEMORY_LIMIT}"
        )
    elif result.returncode and "Out of Memory Error" in (result.stderr or ""):
        reason = f"DuckDB exceeded its memory limit of {DUCKDB_MEMORY_LIMIT}"
    else:
        return result
    result.stderr = (
        f"{reason} (DUCKDB_MEMORY_LIMIT in sinnix_fs/inventory.py, sized to the "
        f"MemoryMax of the fs_index_scan operation).\n{result.stderr or ''}"
    )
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
            return name_memory_limit(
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
            return name_memory_limit(
                subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            )
    finally:
        script.unlink(missing_ok=True)
        shutil.rmtree(scratch, ignore_errors=True)


def duckdb_query(db: Path, sql: str) -> subprocess.CompletedProcess:
    return name_memory_limit(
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


def _fsync_file(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def materialize_database(db: Path, sql: str, table: str) -> str:
    """Write inside the unpublished generation, in one transaction."""
    proc = run_duckdb_file(db, "BEGIN;\n" + sql + "\nCOMMIT;", "materialize")
    if proc.returncode:
        raise SystemExit(f"duckdb failed ({proc.returncode}): {proc.stderr}")
    check = duckdb_query(db, f"SELECT count(*) FROM {table}")
    if check.returncode or not check.stdout.strip().isdigit():
        raise ValueError(f"materialize validation failed: {check.stderr}")
    return check.stdout.strip()


# =====================================================================
# inventory
# =====================================================================

INVENTORY_DOC = """A queryable index of what is on this machine's disks.

This system has ~4 TB across /realm and /outer-realm and no way to answer
"what is this, who writes it, is it a copy of something else" without walking
it by hand every time. This builds the index once and makes it a dataset.

Two layers, deliberately:

  MECHANICAL (this subcommand)  one row per directory: sizes, counts, mtime
                             range, owners, an extension histogram and a
                             sample of names. Cheap, exhaustive, re-runnable.
  CHARACTERISED (agents)     prose per directory: what it actually is, who
                             writes it, whether it duplicates something else.
                             Written into a separate table so a re-scan never
                             destroys it.

Keeping those apart is the whole design. A scan must be free to re-run nightly;
a judgement about what a directory is for costs real attention and must
survive. They join on the path.

Scan rows stream into one DuckDB database. Only authored judgments are
retained as JSONL; derived scan tables are regenerable caches.

Directories are the unit. A file-level index of this system would be tens of
millions of rows to answer questions that are all really about directories;
per-directory aggregates plus a sample answers them at a thousandth the size.
"""

INVENTORY_SCHEMA = "sinnix-fs-inventory-v1"

# Pruned: opaque by construction (a borg repo is deduplicated chunks, a .git
# object store is content-addressed blobs), or someone else's index already
# describes them better than a walk could. Recorded as a single node with
# prune_reason set, never silently skipped -- an absent directory and a
# deliberately-unwalked one must not look the same.
INVENTORY_PRUNE_NAMES = {
    # btrfs snapshot root. Snapshots reflink the same extents, so walking it
    # counts the system once per snapshot: measured 29.3 TB across 1.18M
    # directories on a filesystem holding 2.8 TB, which is 69% of every
    # directory on the machine and none of it distinct content.
    ".btrfs",
    ".git",
    "node_modules",
    ".direnv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "target",  # rust build output; size recorded, contents meaningless
    ".cargo",
    "venv",
    ".venv",
}

INVENTORY_SAMPLE_NAMES = 12
INVENTORY_TOP_EXTENSIONS = 15


def is_borg_repo(entries: list[os.DirEntry]) -> bool:
    names = {e.name for e in entries}
    return (
        "config" in names
        and "data" in names
        and any(n.startswith("index.") for n in names)
    )


def owner_of(st: os.stat_result) -> tuple[str, str]:
    try:
        user = pwd.getpwuid(st.st_uid).pw_name
    except KeyError:
        user = str(st.st_uid)
    try:
        group = grp.getgrgid(st.st_gid).gr_name
    except KeyError:
        group = str(st.st_gid)
    return user, group


def inspect_scan_root(root: str) -> tuple[str, os.stat_result]:
    """Use physical absolute directory paths while preserving root-link refusal."""
    path = Path(root).absolute()
    observed = path.lstat()
    if stat.S_ISDIR(observed.st_mode):
        path = path.resolve(strict=True)
    return str(path), observed


def inventory_scan(
    roots: list[str], max_depth: int, out_path: Path, progress_every: int
) -> int:
    """Breadth-first walk, one JSONL record per directory.

    BFS rather than DFS so a truncated run still describes the shallow
    structure completely -- the part a reader needs first -- instead of one
    deep spur and nothing else.
    """
    if isinstance(out_path, Path):
        out_path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    started = time.monotonic()

    with (
        atomic_text_writer(out_path, fsync=True, mode=0o600)
        if isinstance(out_path, Path)
        else nullcontext(out_path)
    ) as out:
        root_paths: set[str] = set()
        queue = deque((str(Path(r).absolute()), 0) for r in roots)
        while queue:
            path, depth = queue.popleft()
            # error rows MUST carry "parent" like ordinary rows do -- without
            # it, the rollup's recursive join (n.parent = d.path) never links
            # an error row to its ancestors, has_error never propagates, and
            # subtree_complete reads true for a subtree that was never fully
            # seen. Found by testing against a real permission wall
            # (/realm/library/model/ollama/blobs -- then /realm/media/model -- root:root 0700): the flag came
            # back true until this was added.
            parent = os.path.dirname(path) if depth else None
            try:
                if depth == 0:
                    path, st = inspect_scan_root(path)
                else:
                    st = os.lstat(path)
            except OSError as exc:
                out.write(
                    json.dumps(
                        {
                            "schema": INVENTORY_SCHEMA,
                            "path": path,
                            "parent": parent,
                            "depth": depth,
                            "error": str(exc),
                        }
                    )
                    + "\n"
                )
                written += 1
                continue

            if not stat.S_ISDIR(st.st_mode):
                out.write(
                    json.dumps(
                        safe(
                            {
                                "schema": INVENTORY_SCHEMA,
                                "path": path,
                                "parent": parent,
                                "depth": depth,
                                "error": "not a directory (root symlinks are not followed)",
                            }
                        )
                    )
                    + "\n"
                )
                written += 1
                continue
            if depth == 0:
                if path in root_paths:
                    continue
                root_paths.add(path)
            try:
                with os.scandir(path) as it:
                    entries = list(it)
            except PermissionError:
                out.write(
                    json.dumps(
                        {
                            "schema": INVENTORY_SCHEMA,
                            "path": path,
                            "parent": parent,
                            "depth": depth,
                            "error": "permission denied",
                        }
                    )
                    + "\n"
                )
                written += 1
                continue
            except OSError as exc:
                out.write(
                    json.dumps(
                        {
                            "schema": INVENTORY_SCHEMA,
                            "path": path,
                            "parent": parent,
                            "depth": depth,
                            "error": str(exc),
                        }
                    )
                    + "\n"
                )
                written += 1
                continue

            files: list[os.DirEntry] = []
            dirs: list[os.DirEntry] = []
            links = 0
            entry_errors = 0
            first_entry_error = None

            def record_entry_error(entry, error):
                nonlocal entry_errors, first_entry_error
                entry_errors += 1
                # A large unreadable directory must not accumulate a second
                # unbounded list of failures. Keep the count and first reason.
                if first_entry_error is None:
                    first_entry_error = f"{entry.name}: {error.__class__.__name__}"

            for e in entries:
                try:
                    if e.is_symlink():
                        links += 1
                    elif e.is_dir(follow_symlinks=False):
                        dirs.append(e)
                    else:
                        files.append(e)
                except OSError as exc:
                    record_entry_error(e, exc)
                    continue

            direct_bytes = 0
            mtimes: list[float] = []
            ext_counter: Counter[str] = Counter()
            biggest: list[tuple[int, str]] = []
            for e in files:
                try:
                    est = e.stat(follow_symlinks=False)
                except OSError as exc:
                    record_entry_error(e, exc)
                    continue
                direct_bytes += est.st_size
                mtimes.append(est.st_mtime)
                ext = Path(e.name).suffix.lower() or "(none)"
                ext_counter[ext] += 1
                biggest.append((est.st_size, e.name))
            biggest.sort(reverse=True)

            user, group = owner_of(st)
            prune_reason = None
            if is_borg_repo(files + dirs):
                prune_reason = "borg repository (deduplicated chunks)"
            elif os.path.basename(path) in INVENTORY_PRUNE_NAMES and depth > 0:
                prune_reason = f"pruned by name: {os.path.basename(path)}"
            elif max_depth >= 0 and depth >= max_depth:
                prune_reason = f"max depth {max_depth}"

            record = {
                "schema": INVENTORY_SCHEMA,
                "path": path,
                "parent": os.path.dirname(path) if depth else None,
                "name": os.path.basename(path) or path,
                "depth": depth,
                "direct_files": len(files),
                "direct_dirs": len(dirs),
                "direct_symlinks": links,
                "direct_bytes": direct_bytes,
                "mtime_min": min(mtimes) if mtimes else None,
                "mtime_max": max(mtimes) if mtimes else None,
                "dir_mtime": st.st_mtime,
                "mode": stat.filemode(st.st_mode),
                "owner": user,
                "group": group,
                "extensions": dict(ext_counter.most_common(INVENTORY_TOP_EXTENSIONS)),
                "sample_names": [e.name for e in files[:INVENTORY_SAMPLE_NAMES]],
                "biggest_files": [{"bytes": b, "name": n} for b, n in biggest[:5]],
                "child_dirs": [e.name for e in dirs[:40]],
                "prune_reason": prune_reason,
                # Counts/bytes describe only observed entries. Reuse the
                # existing error contract so rollup and coverage mark the
                # directory and every ancestor incomplete.
                "error": (
                    f"entry metadata unavailable ({entry_errors} entries): {first_entry_error}"
                    if entry_errors
                    else None
                ),
            }
            out.write(json.dumps(safe(record), ensure_ascii=False) + "\n")
            written += 1

            if progress_every and written % progress_every == 0:
                print(
                    f"  {written} dirs, {time.monotonic() - started:.0f}s, at depth {depth}",
                    file=sys.stderr,
                )

            if prune_reason is None:
                for e in dirs:
                    queue.append((os.path.join(path, e.name), depth + 1))

    print(
        f"sinnix-fs inventory: {written} directories in {time.monotonic() - started:.0f}s "
        f"-> {out_path}"
    )
    return written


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


# =====================================================================
# content
# =====================================================================

CONTENT_DOC = """File-level index of the things a person wrote or collected.

The directory inventory answers "how big is this and who owns it". It cannot
answer the question that actually matters for reorganising a system: *which
files belong together but are not stored together*. That is a content
question, and it needs content.

Scope is deliberately narrow. There are tens of millions of files on this
machine and almost all of them are uninteresting in bulk -- capture stream
records, media blobs, build output, package trees. What is interesting is the
~60k documents: markdown notes, text dumps, PDFs, spreadsheets, the debris of
years of half-finished organisation. Those are the ones that turn up in six
places at once, and there are few enough to index individually.

Three things per file make the strewn-ness visible:

  sha256    full-file digest for bounded small files; never a sampled hash.
  sample_sha256  large-file head/tail/size fingerprint; candidate grouping
            only. Equal samples do NOT establish equal contents. Neither
            group authorizes deletion or ignores native provenance.
  title     for markdown/HTML, the first heading; for the rest, the filename.
            Lets near-duplicates and topic clusters surface by name.
  head      the first few hundred characters, so a later pass can classify
            what a thing IS without re-reading 60k files off disk.

Excluded on purpose, with the reason recorded rather than silently dropped:
anything inside a capture lane (those are streams, described by their lane),
media, build output, and VCS internals.
"""

CONTENT_SCHEMA = "sinnix-fs-content-v2"
CONTENT_FULL_HASH_LIMIT = 8 << 20
CONTENT_SAMPLE_BYTES = 1 << 20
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


CONTENT_EXTS = {
    ".md",
    ".markdown",
    ".txt",
    ".org",
    ".rst",
    ".adoc",
    ".pdf",
    ".docx",
    ".odt",
    ".rtf",
    ".epub",
    ".csv",
    ".tsv",
    ".tex",
    ".bib",
    ".html",
    ".htm",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".conf",
}

# Streams and blobs, not documents. A capture lane's contents are described by
# the lane; indexing each record would drown the signal in telemetry.
CONTENT_EXCLUDE_DIR_PARTS = {
    ".git",
    "node_modules",
    "target",
    ".venv",
    "venv",
    "__pycache__",
    ".direnv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".cargo",
    "site-packages",
    ".cache",
    "share/doc",
}
CONTENT_EXCLUDE_PREFIXES = (
    # btrfs snapshot root. Every snapshot mirrors the whole system, so without
    # this the index is mostly copies of itself: measured 3.85M of 4.43M files
    # and 203 GB of 263 GB. It also produces phantom findings — a stray-file
    # search over the polluted index reported 821 hits where 8 were real.
    "/realm/.btrfs/",
    "/realm/activity/",
    "/realm/library/image/",
    "/realm/library/video/",
    "/realm/library/game/",
    "/realm/library/model/",
    "/realm/library/dataset/",
    "/realm/state/cache/",
    "/realm/state/fs-index/",
    "/realm/tmp/shell/",
    "/mnt/nvme-1tb/development/worktree/",
    "/nix/store/",
)

# Above this bound, omit the content excerpt without inferring the file
# is disposable or generated. Fingerprint scope is recorded separately.
CONTENT_MAX_READ_BYTES = 2 << 20
CONTENT_HEAD_CHARS = 400

CONTENT_H1 = re.compile(r"^\s{0,3}#\s+(.+?)\s*$", re.M)
CONTENT_TITLE_TAG = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
CONTENT_YAML_TITLE = re.compile(r"^title:\s*(.+?)\s*$", re.M)


# This is a content-inspection boundary, never a deletion or backup exclusion.
# The directory inventory remains independent; native owners remain queryable.
# Scratch does not become durable just because a generic text scanner sees it.
CONTENT_COLLECTION_BOUNDARIES = {
    "/realm/tmp": "temporary execution workspace; promote retained artifacts before cataloging",
    "/mnt/nvme-1tb/development/scratch": "temporary execution workspace; promote retained artifacts before cataloging",
    "/realm/state/polylogue": "Polylogue owns archive contents and native querying",
    "/realm/state/polylogue-live": "Polylogue owns the live archive and its native querying",
    "/realm/state/polylogue-census": "preserved Polylogue archive copy",
    "/realm/state/polylogue-preserved": "preserved Polylogue archive copy",
    "/realm/state/polylogue-prewipe": "preserved Polylogue archive copy",
    "/realm/project/polylogue/history/old-home": "preserved native Polylogue recovery collection",
    "/realm/state/stashbox": "Stashbox owns media catalog and derived resources",
}


def content_excluded(path: str) -> str | None:
    normalized = path.rstrip("/") or "/"
    for boundary, reason in CONTENT_COLLECTION_BOUNDARIES.items():
        if normalized == boundary or normalized.startswith(boundary + "/"):
            return reason
    if any(
        normalized == prefix.rstrip("/") or normalized.startswith(prefix)
        for prefix in CONTENT_EXCLUDE_PREFIXES
    ):
        return "bulk lane (stream, media, cache or build)"
    parts = set(Path(path).parts)
    hit = parts & CONTENT_EXCLUDE_DIR_PARTS
    if hit:
        return f"inside {sorted(hit)[0]}"
    return None


def content_magic_type(path: Path) -> str | None:
    """Real content type from `file -b --mime-type`, independent of extension.

    Extension-based classification is what this scanner otherwise relies on
    (CONTENT_EXTS), and extensions lie: a renamed archive, a misnamed export,
    a script saved as .txt. magic_type is the cheap cross-check -- one
    subprocess call, no new library dependency, and it is what would have
    caught this system's own mismatched-build-system class of bug earlier if
    it had existed on the file layer rather than only the config layer.
    """
    try:
        out = subprocess.run(
            ["file", "-b", "--mime-type", "--", str(path)],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def content_extract(
    path: Path, size: int, ext: str
) -> tuple[str | None, str | None, int | None, str | None]:
    """(title, head, line_count, error) with a bounded, non-stream read.

    Returns the reason in the fourth slot instead of swallowing it. A file that
    could not be read used to be indistinguishable from a file with no title:
    both produced (None, None). That is the same shape as sinnix's other
    silent-success bugs -- the sibling scanner (sinnix-fs inventory) already
    gets this right by writing an explicit permission-denied row.
    """
    if size > CONTENT_MAX_READ_BYTES or ext in {
        ".pdf",
        ".docx",
        ".odt",
        ".epub",
        ".rtf",
    }:
        return None, None, None, None
    try:
        descriptor = os.open(
            path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
        )
        with os.fdopen(descriptor, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode):
                return None, None, None, "not a regular file"
            payload = handle.read(CONTENT_MAX_READ_BYTES + 1)
        if len(payload) > CONTENT_MAX_READ_BYTES:
            return None, None, None, "grew beyond extraction bound"
        raw = payload.decode("utf-8", errors="replace")
    except PermissionError:
        return None, None, None, "permission denied"
    except OSError as exc:
        return None, None, None, f"read failed: {exc.__class__.__name__}"
    title = None
    if ext in {".md", ".markdown"}:
        if raw.startswith("---"):
            end = raw.find("\n---", 3)
            if end > 0:
                m = CONTENT_YAML_TITLE.search(raw[:end])
                if m:
                    title = m.group(1)
        if not title:
            m = CONTENT_H1.search(raw)
            title = m.group(1) if m else None
    elif ext in {".html", ".htm"}:
        m = CONTENT_TITLE_TAG.search(raw)
        title = " ".join(m.group(1).split()) if m else None
    # The real line count of what was actually read, computed BEFORE head
    # collapses whitespace into one line -- head.count("\n") is always 0
    # after that collapse, which would make line_count silently always 1.
    # wc -l convention: count newlines, plus one more only for a trailing
    # partial line with no terminator. Most text files end in \n, so the
    # naive raw.count("\n") + 1 over-counts by one for the common case --
    # caught by testing against a file with a real trailing newline rather
    # than trusting the arithmetic.
    line_count = raw.count("\n") + (1 if raw and not raw.endswith("\n") else 0)
    head = " ".join(raw[: CONTENT_HEAD_CHARS * 3].split())[:CONTENT_HEAD_CHARS] or None
    return title, head, line_count, None


def content_fingerprint(
    path: Path, size: int, expected: os.stat_result | None = None
) -> dict:
    """Read a bounded fingerprint of one stable regular file, never a stream.

    O_NONBLOCK prevents a substituted FIFO from hanging the scan; O_NOFOLLOW
    and lstat/fstat checks keep symlink aliases out of duplicate candidates.
    Metadata stability detects ordinary concurrent writes, not adversarial
    manipulation or the validity of a historical content claim.
    """
    empty = {
        "sha256": None,
        "sample_sha256": None,
        "fingerprint_kind": None,
        "fingerprint_bytes": 0,
    }

    def token(st):
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            return {**empty, "error": "not a regular file"}
        if before.st_size != size or (
            expected is not None and token(before) != token(expected)
        ):
            return {**empty, "error": "changed before fingerprint"}
        flags = (
            os.O_RDONLY
            | os.O_NONBLOCK
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or token(before) != token(opened):
                return {**empty, "error": "replaced before fingerprint"}
            h = hashlib.sha256()
            if size <= CONTENT_FULL_HASH_LIMIT:
                payload = handle.read(size + 1)
                h.update(payload)
                read_bytes = len(payload)
                kind, field = "sha256-full", "sha256"
                if read_bytes != size:
                    return {**empty, "error": "changed while fingerprinting"}
            else:
                head = handle.read(CONTENT_SAMPLE_BYTES)
                handle.seek(-CONTENT_SAMPLE_BYTES, os.SEEK_END)
                tail = handle.read(CONTENT_SAMPLE_BYTES)
                if (
                    len(head) != CONTENT_SAMPLE_BYTES
                    or len(tail) != CONTENT_SAMPLE_BYTES
                ):
                    return {**empty, "error": "short sampled read"}
                h.update(head)
                h.update(tail)
                h.update(str(size).encode())
                read_bytes = len(head) + len(tail)
                kind, field = "sha256-head-tail-size-v1", "sample_sha256"
            after = os.fstat(handle.fileno())
        if token(before) != token(after) or token(before) != token(path.lstat()):
            return {**empty, "error": "changed while fingerprinting"}
        return {
            **empty,
            field: h.hexdigest(),
            "fingerprint_kind": kind,
            "fingerprint_bytes": read_bytes,
            "error": None,
        }
    except PermissionError:
        return {**empty, "error": "permission denied"}
    except OSError as exc:
        return {**empty, "error": f"fingerprint failed: {exc.__class__.__name__}"}


def content_walk(roots: list[str], out_path: Path, progress_every: int) -> int:
    if isinstance(out_path, Path):
        out_path.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    errored = 0
    skipped = 0
    started = time.monotonic()
    with (
        atomic_text_writer(out_path, fsync=True, mode=0o600)
        if isinstance(out_path, Path)
        else nullcontext(out_path)
    ) as out:

        def boundary_error(path, reason):
            nonlocal written, errored
            out.write(
                json.dumps(
                    safe(
                        {
                            "schema": CONTENT_SCHEMA,
                            "path": str(path),
                            "dir": str(Path(path).parent),
                            "name": Path(path).name,
                            "kind": "directory",
                            "error": reason,
                            "sha256": None,
                            "sample_sha256": None,
                        }
                    ),
                    ensure_ascii=False,
                )
                + "\n"
            )
            written += 1
            errored += 1

        boundary_paths: set[str] = set()

        def boundary_record(path, reason):
            nonlocal written, skipped
            path = str(Path(path))
            if path in boundary_paths:
                return
            boundary_paths.add(path)
            out.write(
                json.dumps(
                    safe(
                        {
                            "schema": CONTENT_SCHEMA,
                            "path": path,
                            "dir": str(Path(path).parent),
                            "name": Path(path).name,
                            "kind": "collection_boundary",
                            "exclusion_reason": reason,
                            "error": None,
                            "sha256": None,
                            "sample_sha256": None,
                            "head": None,
                            "title": None,
                        }
                    ),
                    ensure_ascii=False,
                )
                + "\n"
            )
            written += 1
            skipped += 1

        root_paths: set[str] = set()
        for root in roots:
            root = str(Path(root).absolute())
            try:
                root, root_stat = inspect_scan_root(root)
                if not stat.S_ISDIR(root_stat.st_mode):
                    boundary_error(
                        root, "not a directory (root aliases are not followed)"
                    )
                    continue
            except OSError as exc:
                boundary_error(root, f"root unavailable: {exc.__class__.__name__}")
                continue
            if root in root_paths:
                continue
            root_paths.add(root)
            excluded = content_excluded(root)
            if excluded:
                boundary_record(root, excluded)
                continue

            def walk_error(exc, root=root):
                boundary_error(
                    exc.filename or root,
                    f"directory unreadable: {exc.__class__.__name__}",
                )

            for dirpath, dirnames, filenames in os.walk(
                root, topdown=True, onerror=walk_error
            ):
                excluded = content_excluded(dirpath)
                if excluded:
                    boundary_record(dirpath, excluded)
                    dirnames[:] = []
                    continue
                descend = []
                for child in dirnames:
                    child_path = os.path.join(dirpath, child)
                    excluded = content_excluded(child_path)
                    if excluded:
                        boundary_record(child_path, excluded)
                    elif Path(child_path).is_symlink():
                        boundary_record(child_path, "directory alias not traversed")
                    else:
                        descend.append(child)
                dirnames[:] = descend
                for fn in filenames:
                    ext = Path(fn).suffix.lower()
                    if ext not in CONTENT_EXTS:
                        continue
                    p = Path(dirpath) / fn
                    try:
                        st = p.lstat()
                    except PermissionError:
                        # An unreadable file used to `continue` -- it vanished
                        # from the index entirely, indistinguishable from a file
                        # that does not exist. Emit a row saying so instead; a
                        # visible hole is information, a missing row is not.
                        out.write(
                            json.dumps(
                                safe(
                                    {
                                        "schema": CONTENT_SCHEMA,
                                        "path": str(p),
                                        "dir": dirpath,
                                        "name": fn,
                                        "ext": ext,
                                        "error": "permission denied",
                                    }
                                ),
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                        errored += 1
                        written += 1
                        continue
                    except OSError as exc:
                        out.write(
                            json.dumps(
                                safe(
                                    {
                                        "schema": CONTENT_SCHEMA,
                                        "path": str(p),
                                        "dir": dirpath,
                                        "name": fn,
                                        "ext": ext,
                                        "error": f"stat failed: {exc.__class__.__name__}",
                                    }
                                ),
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                        errored += 1
                        written += 1
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        is_link = stat.S_ISLNK(st.st_mode)
                        out.write(
                            json.dumps(
                                safe(
                                    {
                                        "schema": CONTENT_SCHEMA,
                                        "path": str(p),
                                        "dir": dirpath,
                                        "name": fn,
                                        "ext": ext,
                                        "bytes": st.st_size,
                                        "kind": "symlink" if is_link else "special",
                                        "error": "alias not traversed"
                                        if is_link
                                        else "not a regular file",
                                        "sha256": None,
                                        "sample_sha256": None,
                                    }
                                ),
                                ensure_ascii=False,
                            )
                            + "\n"
                        )
                        written += 1
                        skipped += 1
                        continue
                    title, head, line_count, read_error = content_extract(
                        p, st.st_size, ext
                    )
                    fingerprint = content_fingerprint(p, st.st_size, expected=st)
                    read_error = read_error or fingerprint["error"]
                    if read_error:
                        errored += 1
                    # line_count is NULL for anything extract() skipped (too
                    # large, or a binary-shaped extension like .pdf) -- it is
                    # not computed from a second read, and is a real count of
                    # what was read, not a lower bound guessed from the
                    # excerpt.
                    out.write(
                        json.dumps(
                            safe(
                                {
                                    "schema": CONTENT_SCHEMA,
                                    "path": str(p),
                                    "dir": dirpath,
                                    "name": fn,
                                    "ext": ext,
                                    "bytes": st.st_size,
                                    "mtime": st.st_mtime,
                                    **fingerprint,
                                    "kind": "file",
                                    "title": title,
                                    "head": head,
                                    "magic_type": content_magic_type(p),
                                    "line_count": line_count,
                                    "error": read_error,
                                }
                            ),
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
                    written += 1
                    if progress_every and written % progress_every == 0:
                        print(
                            f"  {written} files, {time.monotonic() - started:.0f}s",
                            file=sys.stderr,
                        )
    # errored is reported separately from skipped: `skipped` is deliberate
    # prune-exclusion, `errored` is the scanner failing to see something it was
    # asked to see. Conflating them is how an unreadable subtree reads as an
    # intentionally-excluded one.
    print(
        f"sinnix-fs content: {written} observations ({skipped} boundaries/nonregular entries, "
        f"{errored} unreadable) in {time.monotonic() - started:.0f}s -> {out_path}"
    )
    return written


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


DERIVED_FILES = ("inventory.duckdb",)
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


def read_json_metadata(path: Path):
    with open_regular(path, "r") as handle:
        return json.load(handle)


def resolve_generation(index_dir: Path) -> Path:
    pointer = index_dir / "current"
    try:
        mode = pointer.lstat().st_mode
    except FileNotFoundError:
        raise ValueError(
            "no published generation; restore retained scan inputs explicitly"
        ) from None
    if not stat.S_ISLNK(mode):
        raise ValueError("generation pointer is not a symbolic link")
    generation = pointer.resolve(strict=True)
    if generation.parent != (index_dir / "generations").resolve():
        raise ValueError("generation pointer escapes its owning store")
    manifest = read_json_metadata(generation / "manifest.json")
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema") != "sinnix.fs-generation.v1"
        or manifest.get("generation") != generation.name
    ):
        raise ValueError("invalid generation manifest")
    return generation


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
    """
    database = stage / "inventory.duckdb"
    try:
        with tempfile.TemporaryDirectory(
            prefix="sinnix-fs-scan-", dir=scratch_root(stage)
        ) as directory:
            nodes = Path(directory) / "nodes.jsonl"
            files = Path(directory) / "files.jsonl"
            inventory_scan(roots, -1, nodes, 2000)
            content_walk(roots, files, 5000)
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
                previous = retained_inputs or resolve_generation(index_dir)
                for filename in DERIVED_FILES:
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
                    read_json_metadata(prior_manifest)["scan"]
                    if prior_manifest.exists()
                    else {
                        "kind": "retained-inputs",
                        "fresh": False,
                        "inputs": [
                            source_identity(previous / n) for n in DERIVED_FILES
                        ],
                        "exclusions": "historical exclusions were not recorded; no fresh coverage claim",
                    }
                )
            else:
                roots = [str(Path(root).absolute()) for root in roots]
                started = dt.datetime.now(dt.timezone.utc).isoformat()
                scan_generation(stage, roots, ledger_copy)
                scan = {
                    "kind": "fresh",
                    "started_at": started,
                    "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "roots": roots,
                    "content_exclusions": list(CONTENT_EXCLUDE_PREFIXES),
                    "content_collection_boundaries": dict(
                        CONTENT_COLLECTION_BOUNDARIES
                    ),
                    "excluded_components": sorted(CONTENT_EXCLUDE_DIR_PARTS),
                }
            if roots is None and content_views_refresh(stage / "inventory.duckdb"):
                raise ValueError("content comparison view refresh failed")
            if roots is None and ledger_run(stage, ledger_copy):
                raise ValueError("ledger construction failed")
            ledger_copy.unlink()
            counts = validate_generation(stage)
            if (
                read_judgments(index_dir / "judgments.jsonl")["sha256"]
                != ledger["sha256"]
            ):
                raise ValueError("judgment ledger changed during build")
            manifest = {
                "schema": "sinnix.fs-generation.v1",
                "generation": name,
                "published_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "scan": scan,
                "ledger_sha256": ledger["sha256"],
                "ledger_records": ledger["records"],
                "invalid_definitions": ledger["issues"],
                "relations": counts,
                "coverage": generation_coverage(stage),
                "artifacts": {
                    n: {**source_identity(stage / n), "path": n} for n in DERIVED_FILES
                },
            }
            (stage / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
            for filename in (*DERIVED_FILES, "manifest.json"):
                _fsync_file(stage / filename)
            descriptor = os.open(stage, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            final = generations / name
            os.replace(stage, final)
            descriptor = os.open(generations, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            pointer = index_dir / (".current-" + name)
            pointer.symlink_to(Path("generations") / name)
            os.replace(pointer, index_dir / "current")
            descriptor = os.open(index_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            with atomic_text_writer(
                index_dir / "last-attempt.json", fsync=True, mode=0o600
            ) as handle:
                json.dump({"status": "published", "generation": name}, handle)
            # A retained-input repair may be recovering the only old scan evidence.
            # Preserve its predecessor and interrupted candidates for explicit
            # owner reconciliation; normal fresh builds retain the usual lifecycle.
            for candidate in (
                () if retained_inputs is not None else generations.iterdir()
            ):
                if (
                    candidate != final
                    and candidate.is_dir()
                    and not candidate.is_symlink()
                ):
                    shutil.rmtree(candidate)
            print(json.dumps(manifest))
            return 0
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
            receipt = read_json_metadata(attempt)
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
        generation = resolve_generation(args.index_dir)
        manifest = read_json_metadata(generation / "manifest.json")
        if (
            not isinstance(manifest.get("scan"), dict)
            or not isinstance(manifest.get("invalid_definitions"), list)
            or not isinstance(manifest.get("ledger_sha256"), str)
            or not re.fullmatch(r"[0-9a-fA-F]{64}", manifest["ledger_sha256"])
        ):
            raise ValueError("invalid generation status metadata")
        validate_generation(generation)
        result.update(
            valid=True,
            generation=str(generation),
            scan=manifest["scan"],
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
    generation = resolve_generation(args.index_dir)
    # Read-only databases still permit external COPY writes. Safe mode locks
    # external access off. Set budgets before safe mode locks configuration;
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


def cmd_judgments(args: argparse.Namespace) -> int:
    if args.action == "vocabulary":
        print(
            json.dumps(
                {
                    "schema": ROLE_VOCABULARY_VERSION,
                    "field": "role",
                    "roles": ROLE_VOCABULARY,
                    "detail": "Retain source wording in each decision's detail and evidence; do not replace preservation constraints with role codes.",
                },
                indent=2,
            )
        )
        return 0
    if args.action == "import":
        incoming = read_judgments(args.observations)
        if incoming["issues"]:
            raise ValueError(f"invalid incoming definitions: {incoming['issues']}")
        role_issues = validate_role_decisions(incoming)
        if role_issues and not getattr(args, "allow_legacy_roles", False):
            raise ValueError(
                f"invalid incoming roles: {role_issues}; historical import requires explicit --allow-legacy-roles"
            )
        path = args.index_dir / "judgments.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open_regular(path.with_name(path.name + ".lock"), "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            existing = (
                read_judgments(path) if path.exists() else {"valid": [], "records": 0}
            )
            expected = getattr(args, "expected_sha256", None)
            if expected is not None and existing.get("sha256") != expected:
                raise ValueError(
                    "judgment ledger changed since review; expected SHA-256 does not match"
                )
            seen = {entry["record_sha256"] for entry in existing["valid"]}
            additions = []
            for entry in incoming["valid"]:
                if entry["record_sha256"] not in seen:
                    additions.append(entry["record"])
                    seen.add(entry["record_sha256"])
            original = path.read_bytes().decode("utf-8") if path.exists() else ""
            appended = "".join(
                json.dumps(row, ensure_ascii=False) + "\n" for row in additions
            )
            text = (
                original
                + ("\n" if original and not original.endswith("\n") else "")
                + appended
            )
            if (
                len(text.encode()) > JUDGMENT_LIMIT_BYTES
                or existing["records"] + len(additions) > 25000
            ):
                raise ValueError("combined judgment ledger exceeds read bounds")
            if additions:
                with atomic_text_writer(path, fsync=True, mode=0o600) as handle:
                    handle.write(text)
        print(
            json.dumps(
                {
                    "added": len(additions),
                    "records": existing["records"] + len(additions),
                    "path": str(path),
                    "materializations_refreshed": False,
                }
            )
        )
        return 0
    ledger = read_judgments(args.index_dir / "judgments.jsonl")
    provenance = {k: ledger[k] for k in ("path", "sha256", "records", "issues")}
    if args.action == "explain":
        fields = resolve_judgments(ledger, args.path)
        result = {
            "schema": "sinnix-fs-judgment-explanation-v1",
            "path": args.path,
            "ledger": provenance,
            "facets": {k: v for k, v in fields.items() if k in JUDGMENT_FACETS},
            "other_fields": {
                k: v for k, v in fields.items() if k not in JUDGMENT_FACETS
            },
            "scope": "Lexical path inheritance only; no path stat, symlink traversal, payload read, full digest or backup verification. Dates and methods describe the source decisions, not a new operator ruling.",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if any(x["status"] == "ambiguous" for x in fields.values()) else 0
    if args.action == "audit":
        targets = sorted(
            {e["address"] for e in ledger["valid"] if e["kind"] == "prefix"}
        )
        locations = []
        if args.check_paths:
            for path in targets:
                try:
                    info = os.lstat(path)
                    state = "symlink" if stat.S_ISLNK(info.st_mode) else "present"
                except FileNotFoundError:
                    state = "missing"
                except OSError:
                    state = "unavailable"
                locations.append({"path": path, "status": state})
        modern = {
            e["address"]
            for e in ledger["valid"]
            if e["kind"] == "prefix" and e["record"]["field"] in JUDGMENT_FACETS
        }
        role_audit = effective_role_audit(ledger, sorted(modern))
        result = {
            "schema": "sinnix-fs-judgment-audit-v1",
            "ledger": provenance,
            "role_vocabulary": role_audit,
            "valid_records": len(ledger["valid"]),
            "prefix_targets": len(targets),
            "facet_targets": len(modern),
            "location_counts": dict(Counter(r["status"] for r in locations)),
            "locations": locations,
            "scope": "Definition audit only; missing historical targets are retained, not relocated or deleted. Path checks are opt-in and do not enumerate descendants.",
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return (
            1
            if ledger["issues"]
            or role_audit["noncanonical"]
            or role_audit["counts"].get("[ambiguous]", 0)
            or any(r["status"] in ("missing", "unavailable") for r in locations)
            else 0
        )
    # A rebuildable Markdown projection of selected orthogonal collection facets.
    # Historical and non-facet fields remain in the canonical ledger, not erased.
    targets = sorted(
        {
            e["address"]
            for e in ledger["valid"]
            if e["kind"] == "prefix" and e["record"]["field"] in JUDGMENT_FACETS
        }
    )
    grouped = getattr(args, "group_by", "path") == "role"
    role_filter = getattr(args, "role", None)
    if getattr(args, "current_only", False):
        current = []
        for path in targets:
            try:
                Path(path).stat()
            except FileNotFoundError:
                continue
            current.append(path)
        targets = current
    fields_by_path = resolve_judgments_many(ledger, targets)
    missing_result = {"status": "not-recorded"}
    role_groups = {}
    if role_filter is not None:
        targets = [
            path
            for path in targets
            if fields_by_path[path].get("role", {}).get("status") == "known"
            and fields_by_path[path]["role"].get("value") == role_filter
        ]
    if grouped:

        def group_key(path):
            role = fields_by_path[path].get("role", missing_result)
            key = id(role)
            if key not in role_groups:
                role_groups[key] = (
                    str(role.get("value"))
                    if role.get("status") == "known"
                    else "unclassified"
                )
            return role_groups[key]

        targets.sort(key=lambda path: (group_key(path), path))

    def cell(value):
        return (
            str(value)
            .replace("\\", "\\\\")
            .replace("|", "\\|")
            .replace("\n", " ")
            .replace("\r", " ")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )

    shared_values, rendered_fields = {}, {}

    def value_cell(value):
        text = str(value)
        if len(text) <= 256:
            return cell(text)
        number = shared_values.setdefault(text, len(shared_values) + 1)
        return f"[value {number}](#facet-value-{number})"

    def field_cell(result, details=False):
        key = (id(result), details)
        if key not in rendered_fields:
            value = (
                "; ".join(result.get("details", []))
                if details
                else (
                    result.get("value", result["status"])
                    if result["status"] == "known"
                    else result["status"]
                )
            )
            rendered_fields[key] = value_cell(value)
        return rendered_fields[key]

    print("# Current collection facets\n")
    print(
        "Generated from the existing authored judgment ledger, not a second registry. Each value is an inherited, dated classification of the collection's role—not inspection of every member or proof of backup coverage. Unknown values block broader assumptions.\n"
    )
    print(
        f"Ledger: `{cell(ledger['path'])}`. Source SHA-256: `{ledger['sha256']}`. {len(targets)} explicitly described locations. {len(ledger['issues'])} invalid historical definitions excluded from resolution.\n"
    )
    print(
        f"Role vocabulary: `{ROLE_VOCABULARY_VERSION}`. Original role wording is retained as detail and in attributed history.\n"
    )

    def table_header():
        print(
            "| Location | Topic | Role | Maintenance owner | Preservation constraint | Role detail |"
        )
        print("|---|---|---|---|---|---|")

    if not grouped:
        table_header()
    last_group = None
    for path in targets:
        if grouped and group_key(path) != last_group:
            last_group = group_key(path)
            print("\n## " + value_cell(last_group) + "\n")
            print(
                cell(
                    ROLE_VOCABULARY.get(
                        last_group, "Noncanonical or unknown historical classification."
                    )
                )
                + "\n"
            )
            table_header()
        fields = fields_by_path[path]
        values = []
        for field in JUDGMENT_FACETS:
            values.append(field_cell(fields.get(field, missing_result)))
        details = field_cell(fields.get("role", missing_result), details=True)
        print("| " + cell(path) + " | " + " | ".join(values) + " | " + details + " |")
    if shared_values:
        print("\n## Shared long values\n")
        print(
            "Long facet values and role details are retained once here; table references carry the full text without repeating it for every descendant.\n"
        )
        for text, number in shared_values.items():
            print(
                f'<a id="facet-value-{number}"></a>\n\n### Value {number}\n\n{cell(text)}\n'
            )
    print(
        "\nUse `sinnix fs classify explain /absolute/path` for winning rule targets, dates, methods and evidence. A `preservation` classification never authorizes deletion. Native application state, workflow dependencies and independent backup evidence still control actual maintenance."
    )
    return 0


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
    judgments = sub.add_parser(
        "classify",
        help="Read or import authored classifications without scanning or materializing",
    )
    judgments.add_argument(
        "--index-dir", type=Path, default=Path("/realm/state/fs-index")
    )
    actions = judgments.add_subparsers(dest="action", required=True)
    explain = actions.add_parser(
        "explain",
        help="Explain lexical path classification with evidence; no payload access",
    )
    explain.add_argument("path")
    audit = actions.add_parser(
        "audit", help="Audit definitions; explicitly request path checks"
    )
    audit.add_argument("--check-paths", action="store_true")
    report = actions.add_parser(
        "report", help="Print a rebuildable Markdown collection-facet view"
    )
    report.add_argument("--group-by", choices=["path", "role"], default="path")
    report.add_argument("--role", choices=sorted(ROLE_VOCABULARY))
    report.add_argument(
        "--current-only",
        action="store_true",
        help="Include existing locations only; retain historical ledger entries",
    )
    actions.add_parser(
        "vocabulary",
        help="Describe the controlled role codes and separate detail contract",
    )
    import_judgments = actions.add_parser(
        "import",
        help="Validate and append attributed JSONL definitions, retaining history",
    )
    import_judgments.add_argument("observations", type=Path)
    import_judgments.add_argument(
        "--allow-legacy-roles",
        action="store_true",
        help="Explicit historical import only; noncanonical roles remain audit findings",
    )
    import_judgments.add_argument(
        "--expected-sha256", help="Refuse if the existing ledger changed since review"
    )
    judgments.set_defaults(func=cmd_judgments)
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
