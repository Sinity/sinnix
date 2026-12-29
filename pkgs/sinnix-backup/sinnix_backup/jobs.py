"""Backup jobs other than snapshot drains: snapshots, direct-path and hourly archives, dump expiry."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import drain, hook_cut, markers, snapshots
from .borg import (
    BorgLock,
    borg_environment,
    exported,
    initialize_repository,
    run_borg,
)
from .config import BackupConfig

# The state directory is readable by the operator's group, so unprivileged
# health probes can read published markers.
STATE_GROUP = "users"
# Hourly live-state archives accept only Borg's "file changed while read"
# warning: Dolt journals and producer spools grow while Borg reads them.
LIVE_ACCEPTED_STATUSES = (0, 100)


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def take_or_skip(lock: BorgLock, reason: str) -> bool:
    """Take the global lock without waiting; print the skip line when it is held."""
    if lock.try_take():
        return True
    print(
        f"Another Borg operation is active; skipping {reason} and keeping work queued"
    )
    return False


def exclude_patterns(root: Path | str, patterns: list[str]) -> list[str]:
    """`--exclude` arguments for patterns relative to `root`.

    Borg matches patterns against archive paths, which have no leading slash;
    a `**` pattern matches anywhere and passes through unchanged.
    """
    prefix = str(root).removeprefix("/")
    arguments = []
    for pattern in patterns:
        arguments += [
            "--exclude",
            pattern if pattern.startswith("**") else f"{prefix}/{pattern}",
        ]
    return arguments


def publish_daily_marker(
    config: BackupConfig, unit: str, fields: dict[str, object]
) -> None:
    """Publish `<unit>`'s daily marker with the policy hash the coordinator compares."""
    marker, policy = config.nightly.daily_markers[unit]
    markers.make_directory(config.state_directory, 0o750, STATE_GROUP)
    markers.publish_marker(
        marker,
        markers.marker_text(
            {**fields, "epoch": int(time.time()), "policy_sha256": policy}
        ),
    )


def take_snapshots(config: BackupConfig, group: str) -> int:
    """Snapshot one filesystem group and keep its newest cuts by count.

    Each group runs as its own unit with its own mounts and btrbk lock, so a
    missing or failing disk stops only its own group's acquisition and
    retention.
    """
    labels = config.acquisitions.get(group)
    if labels is None:
        raise ValueError(f"unknown acquisition group: {group}")
    subprocess.run(
        [
            "btrbk",
            "--quiet",
            "--preserve-snapshots",
            f"--lockfile=/run/lock/btrbk-{group}.lock",
            "run",
            f"snapshots-{group}",
        ],
        check=True,
    )
    for label in labels:
        source = config.source(label)
        if source.local_snapshots is not None:
            drain.retain_newest(config, source)
    uncovered = _undeclared_nested_subvolumes(config, group)
    if uncovered:
        print(
            f"{group}: nested subvolumes outside every snapshot and backup source: "
            + ", ".join(uncovered)
            + "; their parent's cut holds only an empty stub. Give each a backup"
            " source or declare it in nested_boundaries (modules/backup.nix)",
            file=sys.stderr,
            flush=True,
        )
    genome = config.sources.get("genome")
    if genome is None or "genome" not in labels:
        return 1 if uncovered else 0
    # Every successful acquisition, unchanged sources included, publishes
    # only snapshot metadata for the unprivileged health reader.
    settings = config.jobs["genome"]
    markers.make_directory(config.state_directory, 0o750, STATE_GROUP)
    inventory = snapshots.observe_acquisitions(
        genome.snapshot_directory, genome.name_glob, genome.coverage, settings["source"]
    )
    markers.publish_marker(
        Path(settings["acquisition_inventory"]), json.dumps(inventory) + "\n"
    )
    return 1 if uncovered else 0


def _undeclared_nested_subvolumes(config: BackupConfig, group: str) -> list[str]:
    """Live subvolumes below the group's root that no declared boundary covers."""
    boundaries = config.jobs.get("nested_boundaries", {}).get(group)
    if boundaries is None:
        return []
    declared = [*boundaries["regenerable"], *boundaries["covered"]]
    listing = subprocess.run(
        ["btrfs", "subvolume", "list", "-o", boundaries["root"]],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    undeclared = []
    for line in listing.splitlines():
        # `ID n gen n top level n path <path>`; the path may contain spaces.
        _, separator, path = line.partition(" path ")
        if not separator:
            continue
        path = path.removeprefix("<FS_TREE>/")
        if not any(path == root or path.startswith(root + "/") for root in declared):
            undeclared.append(path)
    return sorted(undeclared)


def archive_sinex_stores(config: BackupConfig) -> int:
    repository = config.repository("sinex-blobs")
    env = borg_environment(config, repository)
    lock = BorgLock(config.lock_path)
    initialize_repository(repository, env, lock)
    archive = f"sinex-blobs-{utc_stamp()}"
    # The retained stores never change, so any warning, a changed file
    # included, fails the archive.
    with lock.held():
        run_borg(
            [
                "create",
                "--compression",
                "auto,zstd,1",
                "--lock-wait",
                str(config.lock_wait_seconds),
                "::" + archive,
                *config.jobs["sinex_store_paths"],
            ],
            {**env, "BORG_EXIT_CODES": "modern"},
        )
    print(f"sinex blob backup complete: {archive}")
    publish_daily_marker(
        config, "borgbackup-job-sinex-blobs.service", {"archive": archive}
    )
    return 0


def dump_polylogue_databases(config: BackupConfig) -> int:
    settings = config.jobs["polylogue"]
    dump_root = Path(settings["dump_root"])
    state_root = Path(settings["state_root"])
    previous_umask = os.umask(0o077)
    try:
        markers.make_directory(dump_root, 0o700, STATE_GROUP)
        stamp = utc_stamp()
        present = [
            name for name in settings["database_names"] if (state_root / name).exists()
        ]
        # A state root without any configured database is the wrong root,
        # not an empty success.
        if not present:
            raise ValueError(
                f"no configured Polylogue database exists under {state_root}: "
                + ", ".join(settings["database_names"])
            )
        for name in present:
            database = state_root / name
            base = name.removesuffix(".db")
            subprocess.run(
                [
                    "sinnix-sqlite-backup",
                    str(database),
                    str(dump_root / f"{base}-{stamp}.db.zst"),
                ],
                check=True,
            )
    finally:
        os.umask(previous_umask)
    return 0


def archive_polylogue_state(config: BackupConfig) -> int:
    """Archive Polylogue state without its live databases.

    The SQLite dumps cover the live databases. Hooks are archived from a
    read-only cut of the state root so writers keep appending; a failed cut
    stays in the cut directory for recovery.
    """
    settings = config.jobs["polylogue"]
    state_root = Path(settings["state_root"])
    repository = config.repository("polylogue-state")
    env = borg_environment(config, repository)
    lock = BorgLock(config.lock_path)
    initialize_repository(repository, env, lock)
    archive = f"polylogue-state-{utc_stamp()}"
    cut_root = Path(settings["hook_cut_directory"])
    markers.make_directory(cut_root, 0o700)
    markers.make_directory(cut_root / "cuts", 0o700)
    print("polylogue state backup phase: creating archive", flush=True)
    command = [
        "borg",
        "create",
        "--compression",
        "auto,zstd,1",
        "--lock-wait",
        str(config.lock_wait_seconds),
        *exclude_patterns(state_root, settings["state_excludes"]),
        "--exclude",
        f"{state_root}/hooks/**",
        "::" + archive,
        str(state_root),
    ]
    try:
        with lock.held(), exported(env):
            status = hook_cut.archive(state_root, cut_root / "cuts", command)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(
            f"could not archive Polylogue hooks from native cut: {error}",
            file=sys.stderr,
        )
        return 1
    if status:
        return status
    print(f"polylogue state backup complete: {archive}")
    publish_daily_marker(
        config, "borgbackup-job-polylogue-state.service", {"archive": archive}
    )
    return 0


def _publish_hourly_marker(
    config: BackupConfig, label: str, archive: str, started: int
) -> None:
    finished = int(time.time())
    markers.publish_marker(
        config.state_file(f"{label}.last-success"),
        markers.marker_text(
            {
                "archive": archive,
                "epoch": finished,
                "elapsed_seconds": finished - started,
            }
        ),
    )
    print(
        f"backup_phase=done label={label} archive={archive} elapsed_seconds={finished - started}"
    )


def _hourly_start(
    config: BackupConfig, repository_name: str
) -> tuple[dict[str, str], int]:
    env = borg_environment(
        config,
        config.repository(repository_name),
        cache_directory=config.hourly_cache_directory,
    )
    markers.make_directory(config.hourly_cache_directory, 0o700)
    markers.make_directory(config.state_directory, 0o750, STATE_GROUP)
    return env, int(time.time())


def _seed_hourly_cache(config: BackupConfig, repository_config: Path) -> None:
    """Copy the drain's cache for this repository once.

    Otherwise the first hourly run re-reads and re-chunks all of /persist and
    rebuilds every archive index from the target disk.
    """
    lines = [
        line
        for line in repository_config.read_text().splitlines()
        if line.startswith("id = ")
    ]
    if not lines:
        raise ValueError(f"repository configuration has no id: {repository_config}")
    repository_id = lines[0].split(" ")[2]
    target = config.hourly_cache_directory / repository_id
    seed = config.cache_directory / repository_id
    if not repository_id or target.exists() or not seed.is_dir():
        return
    # The caller holds the Borg lock, so any staging left here belongs to an
    # earlier run that died part way; it never became the cache.
    for stale in config.hourly_cache_directory.glob(f".seed-{repository_id}*"):
        shutil.rmtree(stale)
    staging = Path(
        tempfile.mkdtemp(
            prefix=f".seed-{repository_id}-", dir=config.hourly_cache_directory
        )
    )
    try:
        shutil.copytree(seed, staging / "cache", symlinks=True)
        (staging / "cache").rename(target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def archive_hourly_persist(config: BackupConfig) -> int:
    """Archive a read-only snapshot of /persist at the persist drain's own source path.

    Binding the cut at the drain's path, with its exclusions and files-cache
    flags, keeps the files cache shared with the nightly drain.
    """
    env, started = _hourly_start(config, "persist")
    lock = BorgLock(config.lock_path)
    if not take_or_skip(lock, "hourly persist archive"):
        return 0
    try:
        repository = config.repository("persist")
        if not repository.initialized:
            print(
                "persist repository is not initialized; the nightly drain creates it",
                file=sys.stderr,
            )
            return 1
        settings = config.jobs["hourly"]
        source = config.source("persist")
        cut = Path(settings["persist_cut"])
        bind = source.bind_path

        def release_cut() -> None:
            if subprocess.run(["mountpoint", "-q", str(bind)]).returncode == 0:
                subprocess.run(["umount", str(bind)], check=True)
            if cut.is_dir():
                subprocess.run(
                    ["btrfs", "-q", "subvolume", "delete", str(cut)], check=True
                )

        release_cut()
        try:
            _seed_hourly_cache(config, repository.path / "config")
            markers.make_directory(bind, 0o700)
            subprocess.run(
                [
                    "btrfs",
                    "-q",
                    "subvolume",
                    "snapshot",
                    "-r",
                    settings["persist_source"],
                    str(cut),
                ],
                check=True,
            )
            subprocess.run(["mount", "--bind", str(cut), str(bind)], check=True)
            archive = f"hourly-persist-{utc_stamp()}"
            run_borg(
                [
                    "create",
                    "--files-cache",
                    "ctime,size,inode",
                    "--files-changed",
                    "ctime",
                    "--compression",
                    "auto,zstd,1",
                    "--lock-wait",
                    str(config.lock_wait_seconds),
                    "--stats",
                    *(
                        part
                        for pattern in source.coverage["borg_excludes"]
                        for part in ("--exclude", pattern)
                    ),
                    "::" + archive,
                    f"{bind}/./",
                ],
                {**env, "BORG_EXIT_CODES": "modern"},
            )
            _publish_hourly_marker(config, "persist-hourly", archive, started)
        finally:
            release_cut()
        return 0
    finally:
        lock.release()


def archive_hourly_live(config: BackupConfig) -> int:
    """Archive Polylogue's database dumps, the Beads task stores and the Sinex spools."""
    env, started = _hourly_start(config, "live-small")
    lock = BorgLock(config.lock_path)
    if not take_or_skip(lock, "hourly live-small archive"):
        return 0
    try:
        repository = config.repository("live-small")
        initialize_repository(repository, env, lock)
        settings = config.jobs["hourly"]
        create_env = {**env, "BORG_EXIT_CODES": "modern"}
        lock_wait = str(config.lock_wait_seconds)
        # Each database has its own consistent read transaction and retention
        # series. Dump as its owner so no root-owned WAL files appear.
        stamp = utc_stamp()
        for name, database in settings["polylogue_databases"].items():
            if not Path(database).exists():
                continue
            run_borg(
                [
                    "create",
                    "--compression",
                    "auto,zstd,3",
                    "--lock-wait",
                    lock_wait,
                    "--stats",
                    "--stdin-name",
                    f"polylogue-{name}.sql",
                    "--content-from-command",
                    f"::polylogue-{name}-{stamp}",
                    "--",
                    "runuser",
                    "-u",
                    settings["user"],
                    "--",
                    "sqlite3",
                    "-readonly",
                    "-bail",
                    database,
                    ".dump",
                ],
                create_env,
            )
        tasks_root = settings["tasks_root"]
        sources = [
            tasks_root,
            *(spool for spool in settings["sinex_spools"] if Path(spool).is_dir()),
        ]
        # Dolt's table files are immutable, its manifest is replaced
        # atomically and its journal only grows, so a file changing while
        # read is a journal or spool tail the next hour takes.
        archive = f"live-small-{utc_stamp()}"
        result = run_borg(
            [
                "create",
                "--compression",
                "auto,zstd,3",
                "--lock-wait",
                lock_wait,
                "--stats",
                *exclude_patterns(tasks_root, settings["tasks_excludes"]),
                "::" + archive,
                *sources,
            ],
            create_env,
            accepted=LIVE_ACCEPTED_STATUSES,
        )
        if result.returncode == 100:
            print(
                "live-small: accepted files that changed while read (Dolt journals and spools)"
            )
        _publish_hourly_marker(config, "live-small", archive, started)
        return 0
    finally:
        lock.release()


def expire_local_dumps(config: BackupConfig) -> int:
    """Delete local daily dumps whose copy in the latest acknowledged realm archive restores."""
    source = config.source("realm")
    env = borg_environment(config, config.repository(source.repository))
    lock = BorgLock(config.lock_path)
    if not take_or_skip(lock, "local dump expiry"):
        return 0
    try:
        marker = source.marker(config.state_directory, "latest-archived")
        # The acknowledged snapshot must still satisfy the current policy.
        with exported(env):
            snapshots.acknowledged_snapshot(
                source.snapshot_directory,
                source.name_glob,
                marker,
                source.archive_prefix,
                source.replacement_suffix,
                coverage=source.coverage,
            )
        fields = markers.read_marker(marker)
        record = json.loads(fields["coverage"])
        # sinnix-borg-prune-dumps reads the archive under the caller's lock.
        subprocess.run(
            [
                "sinnix-borg-prune-dumps",
                "--root",
                config.jobs["local_dumps_root"],
                "--archive",
                fields["archive"],
                "--archive-id",
                record["archive_id"],
                "--snapshot-uuid",
                record["snapshot_uuid"],
                "--apply",
            ],
            env={**env, "SINNIX_BORG_GLOBAL_LOCK_HELD": "1"},
            check=True,
        )
        publish_daily_marker(config, "borgbackup-local-dumps.service", {})
        return 0
    finally:
        lock.release()
