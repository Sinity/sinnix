"""Walk roots and stream directory and file observations to JSONL sinks.

The caller owns buffering, compression and publication. Neither walk reads
a database or resolves an authored classification.
"""

from __future__ import annotations

import grp
import hashlib
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time
from collections import Counter, deque
from contextlib import nullcontext
from pathlib import Path
from typing import TextIO

from sinnix_lib.atomic import atomic_text_writer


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
    roots: list[str], max_depth: int, out_path: Path | TextIO, progress_every: int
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
        f"-> {getattr(out_path, 'name', out_path)}"
    )
    return written


CONTENT_SCHEMA = "sinnix-fs-content-v2"
CONTENT_FULL_HASH_LIMIT = 8 << 20
CONTENT_SAMPLE_BYTES = 1 << 20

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
    "/mnt/nvme-1tb/state/polylogue": "Polylogue owns the live archive and its native querying",
    "/realm/archive/app-state/polylogue": "retired Polylogue state and preserved archive copies",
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


MAGIC_BATCH_SIZE = 96


def content_magic_types(paths: list[Path]) -> list[str | None]:
    """Amortize file startup without guessing which answer belongs to a path.

    Two -0 flags delimit both raw names and answers, including for names
    containing newlines or undecodable bytes. Split failed batches so a
    timeout, argv limit or malformed response cannot lose adjacent results.
    """
    try:
        result = subprocess.run(
            ["file", "-r", "-00", "--mime-type", "--", *paths],
            capture_output=True,
            timeout=5,
        )
        fields = result.stdout.split(b"\0")
        if (
            result.returncode == 0
            and fields[-1] == b""
            and fields[:-1:2] == [os.fsencode(p) for p in paths]
            and len(fields) == 2 * len(paths) + 1
        ):
            return [value.decode("ascii").strip() or None for value in fields[1::2]]
    except FileNotFoundError:
        return [None] * len(paths)
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        pass
    if len(paths) <= 1:
        return [None] * len(paths)
    mid = len(paths) // 2
    return content_magic_types(paths[:mid]) + content_magic_types(paths[mid:])


def content_extract(payload: bytes, ext: str) -> dict:
    """Extract only from bytes already validated for the full fingerprint."""
    raw = payload.decode("utf-8", errors="replace")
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
    return {"title": title, "head": head, "line_count": line_count}


def content_fingerprint(
    path: Path,
    size: int,
    expected: os.stat_result | None = None,
    *,
    ext: str | None = None,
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

    if ext is not None:
        empty.update(title=None, head=None, line_count=None)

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
        if (
            ext is not None
            and size <= CONTENT_MAX_READ_BYTES
            and kind == "sha256-full"
            and ext not in {".pdf", ".docx", ".odt", ".epub", ".rtf"}
        ):
            empty.update(content_extract(payload, ext))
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


def content_walk(roots: list[str], out_path: Path | TextIO, progress_every: int) -> int:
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

        pending: list[tuple[Path, os.stat_result]] = []

        def flush():
            nonlocal written, errored
            types = content_magic_types([path for path, _ in pending])
            for (path, observed), mime in zip(pending, types, strict=True):
                ext = path.suffix.lower()
                fingerprint = content_fingerprint(
                    path, observed.st_size, expected=observed, ext=ext
                )
                if fingerprint["error"]:
                    errored += 1
                row = {
                    "schema": CONTENT_SCHEMA,
                    "path": str(path),
                    "dir": str(path.parent),
                    "name": path.name,
                    "ext": ext,
                    "bytes": observed.st_size,
                    "mtime": observed.st_mtime,
                    **fingerprint,
                    "kind": "file",
                    "magic_type": None if fingerprint["error"] else mime,
                }
                out.write(json.dumps(safe(row), ensure_ascii=False) + "\n")
                written += 1
                if progress_every and written % progress_every == 0:
                    print(
                        f"  {written} files, {time.monotonic() - started:.0f}s",
                        file=sys.stderr,
                    )
            pending.clear()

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
                    pending.append((p, st))
                    if len(pending) == MAGIC_BATCH_SIZE:
                        flush()
        if pending:
            flush()
    # errored is reported separately from skipped: `skipped` is deliberate
    # prune-exclusion, `errored` is the scanner failing to see something it was
    # asked to see. Conflating them is how an unreadable subtree reads as an
    # intentionally-excluded one.
    print(
        f"sinnix-fs content: {written} observations ({skipped} boundaries/nonregular entries, "
        f"{errored} unreadable) in {time.monotonic() - started:.0f}s "
        f"-> {getattr(out_path, 'name', out_path)}"
    )
    return written
