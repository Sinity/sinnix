"""Build output of the checkouts under the worktree roots and in the compiler cache.

A report of what each checkout's build output occupies and when the checkout
was last used, and an explicit removal of that output for checkouts idle long
enough. Only regenerable output is ever removed: named directories inside the
checkout that Git ignores and tracks nothing in, and the checkout's own Cargo
target in the compiler cache. Sources, the Git state and the checkout itself
stay.

Every target in the compiler cache counts against the space bound, wherever
its checkout lives: a project's main checkout, or a checkout an agent made in
its session scratch. A checkout reached only through its cache marker offers
just that cache entry; its in-tree directories are not judged.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Sequence

from . import gitcmd, pueue, worktrees
from .config import Config
from .environment import cargo_cache_root

# Directory names, directly inside a checkout, that hold regenerable output.
IN_TREE_OUTPUT = (
    "target",
    "node_modules",
    ".venv",
    "dist",
    "build",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
)
DEFAULT_ROOT = Path(
    os.environ.get("SINNIX_WORKTREE_ROOT", "/mnt/nvme-1tb/development/worktree")
)
DU_TIMEOUT_SECONDS = 600


class BuildOutputError(RuntimeError):
    pass


def worktree_roots(config: Config) -> list[Path]:
    """The directories the registered projects keep their worktrees in."""
    roots = {
        Path(row["workspace"]["root"])
        for row in config.catalog().list()
        if row.get("workspace")
    }
    return sorted(roots) or [DEFAULT_ROOT]


def cache_checkouts() -> list[Path]:
    """Existing checkouts that own a target in this user's compiler cache.

    Only an entry whose marker is a regular file naming an absolute path that
    hashes to the entry's own name is trusted, as `sinnix-cargo-target`
    requires before retiring it. A checkout path that is gone is left to the
    selector's orphan release.
    """
    parent = cargo_cache_root() / str(os.getuid())
    try:
        entries = list(parent.iterdir())
    except OSError:
        return []
    found = set()
    for entry in entries:
        key = entry.name.removeprefix(".evicting.")
        marker = entry / "checkout"
        try:
            if entry.is_symlink() or marker.is_symlink() or not marker.is_file():
                continue
            text = marker.read_bytes().split(b"\n", 1)[0]
        except OSError:
            continue
        checkout = Path(os.fsdecode(text))
        if not checkout.is_absolute():
            continue
        if hashlib.sha256(text).hexdigest()[:32] != key:
            continue
        if checkout.is_dir() and not checkout.is_symlink():
            found.add(checkout)
    return sorted(found)


def cargo_cache_entries(path: Path) -> list[Path]:
    """This checkout's directories in the compiler cache.

    `sinnix-cargo-target` keys the entry by the checkout's real path. A
    removal that was interrupted leaves it under the `.evicting.` name.
    """
    root = cargo_cache_root()
    key = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:32]
    parent = root / str(os.getuid())
    entries = []
    for entry in (parent / key, parent / f".evicting.{key}"):
        if entry.is_symlink() or not entry.is_dir():
            continue
        marker = entry / "checkout"
        if marker.is_symlink() or not marker.is_file():
            continue
        if marker.read_bytes() != os.fsencode(path.resolve()) + b"\n":
            continue  # the entry names another checkout; it is not ours to judge
        entries.append(entry)
    return entries


def in_tree_outputs(path: Path) -> list[Path]:
    """The named output directories Git ignores and tracks nothing in."""
    present = [
        name
        for name in IN_TREE_OUTPUT
        if (path / name).is_dir() and not (path / name).is_symlink()
    ]
    if not present or gitcmd.git_directories(path) is None:
        return []
    try:
        ignored = set(
            gitcmd.git(
                path,
                "check-ignore",
                "--",
                *present,
                error=BuildOutputError,
                ok_statuses=(0, 1),
            ).split("\n")
        )
        tracked = {
            line.split("/", 1)[0]
            for line in gitcmd.git(
                path, "ls-files", "--", *present, error=BuildOutputError
            ).split("\n")
            if line
        }
    except BuildOutputError:
        return []
    return [path / name for name in present if name in ignored and name not in tracked]


def disk_bytes(path: Path) -> int | None:
    try:
        result = subprocess.run(
            ["du", "-sx", "--block-size=1", "--", str(path)],
            capture_output=True,
            text=True,
            timeout=DU_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    field = result.stdout.split("\t", 1)[0]
    return int(field) if field.isdecimal() else None


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def last_used(
    path: Path,
    outputs: Sequence[Path],
    cache: Sequence[Path],
    *,
    checkout_signs: bool = True,
) -> float:
    """The newest sign of use: Git activity, the checkout, or its build output.

    Without ``checkout_signs`` only the build output counts: a main checkout
    that a landing controller fetches into every few minutes has not used
    its target for that.
    """
    stamps = [*(_mtime(output) for output in outputs)]
    if checkout_signs:
        stamps.append(_mtime(path))
    directories = gitcmd.git_directories(path) if checkout_signs else None
    if directories is not None:
        git_dir = directories.git_dir
        stamps += [_mtime(git_dir / name) for name in ("HEAD", "index", "logs/HEAD")]
    for entry in cache:
        # The marker is rewritten at every selection of the target.
        stamps += [_mtime(entry / "checkout"), _mtime(entry / "target")]
        stamps += [_mtime(profile) for profile in (entry / "target").glob("*/")]
        stamps += [_mtime(deps) for deps in (entry / "target").glob("*/deps")]
    return max(stamps, default=0.0)


def _held_locks(entry: Path) -> list[Path]:
    held = []
    for pattern in (".cargo-lock", "*/.cargo-lock", "*/*/.cargo-lock"):
        for lock in (entry / "target").glob(pattern):
            try:
                with lock.open("rb") as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(lock)
            except OSError:
                continue
    return held


def report(
    config: Config,
    *,
    roots: Sequence[Path] | None = None,
    paths: Sequence[Path] | None = None,
    now: datetime | None = None,
    measure: bool = True,
    include_cache: bool | None = None,
) -> dict[str, Any]:
    """List build output; ``include_cache`` (default: when no roots are
    named) adds the checkouts known only by their compiler cache entry."""
    now = now or datetime.now(UTC)
    if include_cache is None:
        include_cache = not roots
    roots = list(roots) if roots else worktree_roots(config)
    checkouts = sorted(
        child
        for root in roots
        if root.is_dir()
        for child in root.iterdir()
        if child.is_dir() and not child.is_symlink()
    )
    cache_only: set[Path] = set()
    if include_cache:
        under_roots = {child.resolve() for child in checkouts}
        cache_only = {
            checkout
            for checkout in cache_checkouts()
            if checkout.resolve() not in under_roots
        }
        checkouts = sorted([*checkouts, *cache_only])
    if paths is not None:
        requested = {path.absolute() for path in paths}
        available = {child.absolute() for child in checkouts}
        if unknown := requested - available:
            raise BuildOutputError(
                f"not a checkout under the selected roots: {min(unknown)}"
            )
        checkouts = sorted(requested)
        cache_only &= requested
    worked = [child.resolve() for child in checkouts if child not in cache_only]
    processes = worktrees.processes_inside(worked)
    # A checkout known only through the cache (a main checkout, a checkout in
    # session scratch) is judged by its target alone: shells, editors and
    # long-running controllers sit in main checkouts without building.
    # Cargo, rustc and build outputs open files in the target.
    cache_entries = {child: cargo_cache_entries(child) for child in checkouts}
    building = worktrees.processes_inside(
        [entry.resolve() for child in cache_only for entry in cache_entries[child]],
        descriptors=True,
    )
    tasks = [task for task in pueue.tasks().values() if not task.terminal]
    rows = []
    for child in checkouts:
        resolved = child.resolve()
        scope = "cache" if child in cache_only else "worktree"
        outputs = in_tree_outputs(child) if scope == "worktree" else []
        cache = cache_entries[child]
        live = []
        if scope == "worktree":
            if pids := processes.get(resolved):
                live.append(
                    f"{len(pids)} process(es) work here (first pid {min(pids)})"
                )
            for task in tasks:
                if Path(task.path).is_absolute() and (
                    Path(task.path).resolve() == resolved
                    or resolved in Path(task.path).resolve().parents
                ):
                    live.append(
                        f"job #{task.task_id} {task.label} {task.status.lower()}"
                    )
        else:
            for entry in cache:
                if pids := building.get(entry.resolve()):
                    live.append(
                        f"{len(pids)} process(es) use its target (first pid {min(pids)})"
                    )
        for entry in cache:
            if _held_locks(entry):
                live.append("a build holds its Cargo target lock")
        used = last_used(child, outputs, cache, checkout_signs=scope == "worktree")
        items = [
            {
                "path": str(item),
                "kind": kind,
                "bytes": disk_bytes(item) if measure else None,
            }
            for kind, group in (
                ("in-tree", outputs),
                # An entry whose target was removed keeps only its marker.
                (
                    "cargo-cache",
                    [
                        entry / "target"
                        for entry in cache
                        if (entry / "target").is_dir()
                    ],
                ),
            )
            for item in group
        ]
        sizes = [item["bytes"] for item in items]
        rows.append(
            {
                "path": str(child),
                # Main checkouts share a basename (`repo`); a cache-only row
                # is named by its path.
                "name": child.name if scope == "worktree" else str(child),
                "scope": scope,
                "identity": _identity(child),
                "git": gitcmd.git_directories(child) is not None,
                "outputs": items,
                "bytes": sum(size for size in sizes if size is not None)
                if all(size is not None for size in sizes)
                else None,
                "last_used_at": datetime.fromtimestamp(used, UTC).isoformat(
                    timespec="seconds"
                ),
                "idle_days": round(max(0.0, now.timestamp() - used) / 86400, 1),
                "live": live,
            }
        )
    return {
        "roots": [str(root) for root in roots],
        "include_cache": include_cache,
        "worktrees": rows,
    }


def _evict_cache(checkout: Path) -> None:
    """Retire this checkout's compiler cache entries through the selector.

    `sinnix-cargo-target --evict` is the one implementation of entry
    retirement: it excludes a selection in progress and holds every Cargo
    build lock of the target through the rename, so no build can lose a
    target it is writing.
    """
    selector = shutil.which("sinnix-cargo-target")
    if selector is None:
        raise BuildOutputError("sinnix-cargo-target is not on PATH; cache kept")
    try:
        result = subprocess.run(
            [selector, "--evict", str(checkout.resolve())],
            capture_output=True,
            text=True,
            timeout=DU_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise BuildOutputError(f"cache eviction failed: {error}") from error
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        raise BuildOutputError(detail[-1] if detail else "cache eviction failed")


def cache_free_bytes() -> int:
    """Free space on the compiler cache's filesystem, after a commit.

    Btrfs counts freed extents only once the transaction that freed them
    commits; `sync -f` commits this filesystem alone, so a removal shows in
    the next reading instead of half a minute later.
    """
    root = cargo_cache_root()
    subprocess.run(["sync", "-f", str(root)], check=False, timeout=120)
    stat = os.statvfs(root)
    return stat.f_bavail * stat.f_frsize


def _remove_outputs(
    row: dict[str, Any], current: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Remove what both the selection and a fresh observation list as output."""
    still = {item["path"] for item in current["outputs"]}
    removed, errors = [], []
    checkout = Path(row["path"])
    evicted = False
    for item in row["outputs"]:
        path = Path(item["path"])
        try:
            if item["path"] not in still:
                raise BuildOutputError("no longer build output; kept")
            if item["kind"] == "cargo-cache":
                if not evicted:
                    _evict_cache(checkout)
                    evicted = True
            else:
                if path.parent != checkout or path.is_symlink():
                    raise BuildOutputError("not a directory of this checkout")
                shutil.rmtree(path)
        except (OSError, BuildOutputError) as error:
            errors.append(f"{path}: {error}"[:240])
            continue
        removed.append({"worktree": row["name"], **item})
    return removed, errors


def _identity(path: Path) -> list[int] | None:
    try:
        observed = path.lstat()
    except OSError:
        return None
    return [observed.st_dev, observed.st_ino]


IO_PRESSURE_LIMIT = 10.0  # percent of time every task stalled on I/O (avg10)
IO_WAIT_SECONDS = 600
IO_POLL_SECONDS = 15


def io_pressure() -> float | None:
    """The kernel's ``full avg10`` I/O pressure, or None where unavailable."""
    try:
        for line in Path("/proc/pressure/io").read_text().splitlines():
            if line.startswith("full "):
                return float(line.split("avg10=", 1)[1].split()[0])
    except (OSError, IndexError, ValueError):
        return None
    return None


def wait_for_io(
    *,
    limit: float = IO_PRESSURE_LIMIT,
    wait: float = IO_WAIT_SECONDS,
    pressure: Callable[[], float | None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Wait until I/O pressure is under ``limit``; False if it stays high.

    Deleting tens of gigabytes adds Btrfs transaction work exactly when the
    disk is already the bottleneck; removal waits for a quieter moment and
    otherwise leaves the work to a later run.
    """
    waited = 0.0
    while True:
        current = (pressure or io_pressure)()
        if current is None or current < limit:
            return True
        if waited >= wait:
            return False
        sleep(IO_POLL_SECONDS)
        waited += IO_POLL_SECONDS


def expire(
    config: Config,
    *,
    idle_days: float | None = None,
    min_free_bytes: int | None = None,
    max_total_bytes: int | None = None,
    max_target_bytes: int | None = None,
    apply: bool = False,
    roots: Sequence[Path] | None = None,
    paths: Sequence[Path] | None = None,
    now: datetime | None = None,
    free_bytes: Callable[[], int] = cache_free_bytes,
    io_ready: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Remove the build output of checkouts that are not live, least recently
    used first: every one idle for at least ``idle_days`` or with a compiler
    target over ``max_target_bytes``, then more while the compiler cache's
    filesystem has under ``min_free_bytes`` free or the listed build output
    totals over ``max_total_bytes``. Removals run one at a time, each after
    ``io_ready`` reports the disk quiet enough.

    Without ``apply`` nothing is removed and the result lists what would be;
    the dry run counts each removal as freeing its full `du` size, which
    overstates what compressed or reflinked output returns.
    """
    if all(
        bound is None
        for bound in (idle_days, min_free_bytes, max_total_bytes, max_target_bytes)
    ):
        raise BuildOutputError("give an idle age, a free-space floor or a ceiling")
    if idle_days is not None and idle_days < 0:
        raise BuildOutputError("--expire-idle-days must not be negative")
    listing = report(config, roots=roots, paths=paths, now=now, measure=True)
    rows = [row for row in listing["worktrees"] if row["outputs"]]
    total = sum(row["bytes"] or 0 for row in rows)
    free = free_bytes() if min_free_bytes is not None else None
    free_before, total_before = free, total
    kept: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    freed = 0

    def over_bound() -> bool:
        return (min_free_bytes is not None and free < min_free_bytes) or (
            max_total_bytes is not None and total > max_total_bytes
        )

    quiet = True
    for row in sorted(rows, key=lambda row: row["last_used_at"]):
        if row["live"]:
            kept.append({"name": row["name"], "reason": "; ".join(row["live"])})
            continue
        idle = idle_days is not None and row["idle_days"] >= idle_days
        oversized = max_target_bytes is not None and any(
            item["kind"] == "cargo-cache" and (item["bytes"] or 0) > max_target_bytes
            for item in row["outputs"]
        )
        if not idle and not oversized and not over_bound():
            reason = f"used {row['idle_days']} day(s) ago"
            if idle_days is not None:
                reason += f", under the {idle_days:g}-day limit"
            if min_free_bytes is not None or max_total_bytes is not None:
                reason += ", inside the space bound"
            if max_target_bytes is not None:
                reason += ", target under the size cap"
            kept.append({"name": row["name"], "reason": reason})
            continue
        if apply:
            quiet = quiet and (io_ready or wait_for_io)()
            if not quiet:
                kept.append(
                    {
                        "name": row["name"],
                        "reason": "I/O pressure stayed high; left for a later run",
                    }
                )
                continue
            # Revalidate at removal: activity, the checkout's identity, and
            # which directories are still ignored, untracked output.
            try:
                current = report(
                    config,
                    roots=[Path(root) for root in listing["roots"]],
                    paths=[Path(row["path"])],
                    now=now,
                    measure=False,
                    include_cache=listing["include_cache"],
                )["worktrees"][0]
            except BuildOutputError as error:  # the checkout or its marker went
                kept.append({"name": row["name"], "reason": str(error)})
                continue
            if current["live"] or current["identity"] != row["identity"]:
                reason = "; ".join(current["live"]) or "checkout changed"
                kept.append({"name": row["name"], "reason": reason})
                continue
            gone, errors = _remove_outputs(row, current)
            kept += [{"name": row["name"], "reason": error} for error in errors]
        else:
            gone = [{"worktree": row["name"], **item} for item in row["outputs"]]
        removed += gone
        size = sum(item["bytes"] or 0 for item in gone)
        freed += size
        total -= size
        if free is not None:
            free = free_bytes() if apply and gone else free + size
    return {
        "applied": apply,
        "idle_days": idle_days,
        "min_free_bytes": min_free_bytes,
        "max_total_bytes": max_total_bytes,
        "max_target_bytes": max_target_bytes,
        "free_bytes_before": free_before,
        "free_bytes_after": free,
        "total_bytes_before": total_before,
        "total_bytes_after": total,
        "removed": removed,
        "bytes": freed,
        "kept": kept,
    }


def size_text(value: int | None) -> str:
    if value is None:
        return "?"
    for unit, scale in (("GiB", 2**30), ("MiB", 2**20), ("KiB", 2**10)):
        if value >= scale:
            return f"{value / scale:.1f} {unit}"
    return f"{value} B"


def render_report(listing: dict[str, Any], width: Any = None) -> str:
    from .operator_view import TERMINAL, WRAP, table

    if not listing["worktrees"]:
        return "(no worktrees)"
    return table(
        ("worktree", "output", "last used", "idle", "state"),
        [
            (
                row["name"],
                size_text(row["bytes"]) if row["outputs"] else "none",
                row["last_used_at"][5:16].replace("T", " "),
                f"{row['idle_days']}d",
                "live: " + "; ".join(row["live"]) if row["live"] else "idle",
            )
            for row in listing["worktrees"]
        ],
        fit={4: WRAP},
        width=TERMINAL if width is None else width,
    )


def render_expiry(result: dict[str, Any]) -> str:
    verb = "removed" if result["applied"] else "would remove"
    lines = [
        f"{verb} {item['path']} ({size_text(item['bytes'])})"
        for item in result["removed"]
    ]
    lines += [f"kept {item['name']}: {item['reason']}" for item in result["kept"]]
    lines.append(
        f"{verb} {size_text(result['bytes'])} of build output in "
        f"{len({item['worktree'] for item in result['removed']})} worktree(s)"
        + ("" if result["applied"] else "; pass --apply to remove it")
    )
    if result.get("free_bytes_before") is not None:
        lines.append(
            f"cache filesystem free: {size_text(result['free_bytes_before'])} -> "
            f"{size_text(result['free_bytes_after'])}"
            + ("" if result["applied"] else " (estimated)")
        )
    lines.append(
        f"listed build output: {size_text(result['total_bytes_before'])} -> "
        f"{size_text(result['total_bytes_after'])}"
    )
    return "\n".join(lines)
