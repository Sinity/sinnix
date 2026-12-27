"""The custody inventory: which datasets have a current, restorable second copy.

Nix declares each dataset with the copies that hold it and the checks that
restored from them (backup.json `custody`, modules/backup.nix). A copy
counts while its receipt is younger than its budget. A check counts only
while its record says that a restore succeeded within the budget. `report`
only reads these files, and names the ones its user may not read;
`sample` restores one file from each dataset's newest Borg copy as root.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import audit, markers
from .borg import BorgLock, borg_environment, run_borg
from .config import BackupConfig

# Archive members read before choosing one, so a sample never lists a whole
# multi-million-file archive.
SAMPLE_WINDOW = 4096
# Larger members are skipped so one sample stays a small restore.
SAMPLE_MAX_BYTES = 64 * 1024 * 1024
LOCK_WAIT_SECONDS = 3 * 60 * 60


def _age(path: Path, now: float) -> float | None:
    """The receipt's age. A receipt published as a link (Sinex's
    latest-complete.json) counts from the link, whose target the operator
    may not be able to read."""
    try:
        return now - Path(path).lstat().st_mtime
    except OSError:
        return None


def _entry_state(entry: dict[str, Any], now: float) -> dict[str, Any]:
    age = _age(Path(entry["path"]), now)
    return {
        "name": entry["name"],
        "path": entry["path"],
        "age_seconds": None if age is None else int(age),
        "current": age is not None and age <= entry["max_age_seconds"],
    }


def _sample_record(
    path: Path, name: str, dataset: dict[str, Any]
) -> tuple[dict[str, Any], float] | None:
    """Only a completed extraction from a declared copy proves a restore."""
    try:
        record = json.loads(path.read_text())
        if not isinstance(record, dict) or record.get("dataset") != name:
            return None
        copy = next(
            (
                entry
                for entry in dataset["copies"]
                if "repository" in entry
                and entry["name"] == record["copy"]
                and entry["repository"] == record["repository"]
            ),
            None,
        )
        if copy is None:
            return None
        member = Path(record["member"])
        root = Path(dataset["root"]).relative_to(copy["member_root"])
        if ".." in member.parts or not member.relative_to(root).parts:
            return None
        size = record["bytes"]
        digest = record["sha256"]
        original = record.get("archive_original_bytes")
        if (
            not isinstance(record["archive"], str)
            or not record["archive"]
            or type(size) is not int
            or size <= 0
            or not isinstance(digest, str)
            or len(digest) != 64
            or len(bytes.fromhex(digest)) != 32
            or (original is not None and (type(original) is not int or original < 0))
            or (
                record["matches_live"] is not None
                and type(record["matches_live"]) is not bool
            )
        ):
            return None
        checked = datetime.fromisoformat(record["checked_at"])
        if checked.tzinfo is None:
            return None
        return record, checked.timestamp()
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        # The report still evaluates independent checks if one record is unreadable.
        return None


def _restic_time(path: Path) -> float:
    record = json.loads(path.read_text())
    if record["result"] != "ok" or type(record["bytes"]) is not int:
        raise ValueError("the restore check did not succeed")
    if record["bytes"] <= 0:
        raise ValueError("the restore check read nothing")
    return datetime.fromisoformat(record["checked_at"]).timestamp()


def _beads_time(path: Path) -> float:
    # A run appends its records only after every store restored.
    record = json.loads(path.read_text().splitlines()[-1])
    if record["type"] != "beads_restore_drill" or record["ok"] is not True:
        raise ValueError("the Beads restore check did not succeed")
    return datetime.fromisoformat(record["ts"]).timestamp()


def _audit_time(path: Path) -> float:
    record = json.loads(path.read_text())
    audit.check_sample(record)
    return float(record["audited_epoch"])


# How each kind of restore check says that it succeeded, and when.
RECORD_TIME = {"restic": _restic_time, "beads": _beads_time, "audit": _audit_time}


def _restored_at(entry: dict[str, Any]) -> float | None:
    """When the check's record says a restore succeeded; None when it does not."""
    try:
        return RECORD_TIME[entry["record"]](Path(entry["path"]))
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return None


def dataset_state(name: str, dataset: dict[str, Any], now: float) -> dict[str, Any]:
    copies = [_entry_state(entry, now) for entry in dataset["copies"]]
    checks = []
    sampled = None
    for entry in dataset["restore_checks"]:
        check = _entry_state(entry, now)
        path = Path(entry["path"])
        if entry["record"] == "sample":
            result = _sample_record(path, name, dataset)
            sampled, checked = result if result is not None else (None, None)
        else:
            checked = _restored_at(entry)
        if checked is None:
            check.update(current=False, age_seconds=None)
            # Say so when a record exists that this user may not read.
            check["unreadable"] = os.path.lexists(path) and not os.access(path, os.R_OK)
        else:
            age = now - checked
            check["age_seconds"] = int(age)
            check["current"] = check["current"] and 0 <= age <= entry["max_age_seconds"]
        checks.append(check)
    if not any(copy["current"] for copy in copies):
        verdict = "no-current-copy"
    elif not any(check["current"] for check in checks):
        verdict = "unchecked"
    else:
        verdict = "held"
    return {
        "dataset": name,
        "root": dataset["root"],
        "verdict": verdict,
        "copies": copies,
        "restore_checks": checks,
        # The newest Borg copy's original size, from the last sampled restore.
        "archived_bytes": None
        if sampled is None
        else sampled.get("archive_original_bytes"),
        "sampled": sampled,
    }


def report(config: BackupConfig, now: float | None = None) -> list[dict[str, Any]]:
    moment = time.time() if now is None else now
    datasets = config.custody.get("datasets", {})
    return [dataset_state(name, datasets[name], moment) for name in sorted(datasets)]


def _age_text(seconds: int | None) -> str:
    if seconds is None:
        return "never"
    if seconds < 2 * 3600:
        return f"{seconds // 60} min ago"
    if seconds < 3 * 86400:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86400} d ago"


# The text report states what each verdict means; `--json` keeps the tokens.
VERDICT_TEXT = {
    "held": "copied and restore-checked",
    "unchecked": "copied, no recent restore check",
    "no-current-copy": "NO CURRENT COPY",
}


def print_report(states: list[dict[str, Any]], as_json: bool) -> int:
    if as_json:
        print(json.dumps(states, indent=2))
    else:
        for state in states:
            print(
                f"{state['dataset']}: {VERDICT_TEXT[state['verdict']]}  ({state['root']})"
            )
            for kind in ("copies", "restore_checks"):
                for entry in state[kind]:
                    mark = "ok" if entry["current"] else "STALE"
                    label = "copy" if kind == "copies" else "check"
                    when = (
                        "record not readable by this user"
                        if entry.get("unreadable")
                        else _age_text(entry["age_seconds"])
                    )
                    print(f"  {label} {entry['name']}: {when} [{mark}]")
        held = sum(state["verdict"] == "held" for state in states)
        print(f"{held} of {len(states)} datasets copied and restore-checked")
    return 0 if all(state["verdict"] == "held" for state in states) else 1


def _members(
    location: str, paths: list[str], env: dict[str, str], options: list[str]
) -> Iterator[tuple[str, int, str]]:
    """(type, size, path) of the archive's first members, then stops Borg.

    Borg handles SIGINT as an interruption and releases its repository lock.
    """
    process = subprocess.Popen(
        [
            "borg",
            "list",
            *options,
            "--format",
            "{type} {size} {path}{NUL}",
            location,
            *paths,
        ],
        env=env,
        stdout=subprocess.PIPE,
    )
    assert process.stdout is not None
    buffer = b""
    seen = 0
    try:
        while seen < SAMPLE_WINDOW:
            chunk = process.stdout.read1(65536)
            if not chunk:
                break
            buffer += chunk
            *records, buffer = buffer.split(b"\0")
            for record in records:
                kind, size, path = record.decode("utf-8", "surrogateescape").split(
                    " ", 2
                )
                seen += 1
                yield kind, int(size), path
                if seen >= SAMPLE_WINDOW:
                    break
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
        process.stdout.close()
        status = process.wait()
    if status != 0 and seen == 0:
        raise ValueError(f"borg list {location} exited with status {status}")


def _read_options(repository_path: Path) -> list[str]:
    """`--bypass-lock` for a repository on a read-only mount, where Borg cannot
    create its lock; nothing can write such a repository meanwhile."""
    return (
        ["--bypass-lock"] if os.statvfs(repository_path).f_flag & os.ST_RDONLY else []
    )


def _sha256_stream(command: list[str], env: dict[str, str]) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE)
    assert process.stdout is not None
    for chunk in iter(lambda: process.stdout.read(1 << 20), b""):
        digest.update(chunk)
        total += len(chunk)
    if process.wait() != 0:
        raise ValueError(
            f"{' '.join(command[:2])} exited with status {process.returncode}"
        )
    return digest.hexdigest(), total


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _relative(root: str, member_root: str) -> list[str]:
    """The archive path that selects `root` inside a copy rooted at `member_root`."""
    relative = Path(root).relative_to(member_root)
    return [] if str(relative) == "." else [str(relative)]


def sample_dataset(
    config: BackupConfig, name: str, dataset: dict[str, Any], rng: random.Random
) -> dict[str, Any]:
    """Restore one file from the dataset's newest Borg copy and compare it."""
    copies = sorted(
        (
            (path.stat().st_mtime, copy)
            for copy in dataset["copies"]
            if "repository" in copy
            for path in [Path(copy["path"])]
            if path.exists()
        ),
        key=lambda pair: pair[0],
        reverse=True,
    )
    if not copies:
        raise ValueError(f"{name} has no Borg copy to restore from")
    _, copy = copies[0]
    fields = markers.read_marker(Path(copy["path"])) or {}
    archive = fields.get("archive")
    if not archive:
        raise ValueError(f"{copy['path']} names no archive")
    repository = config.repository(copy["repository"])
    env = borg_environment(config, repository)
    location = f"{repository.url}::{archive}"
    options = _read_options(repository.path)
    members = _members(
        location, _relative(dataset["root"], copy["member_root"]), env, options
    )
    candidates = [
        (size, path)
        for kind, size, path in members
        if kind == "-" and 0 < size <= SAMPLE_MAX_BYTES
    ]
    if not candidates:
        raise ValueError(
            f"no regular file within the first {SAMPLE_WINDOW} members of {archive}"
        )
    size, member = rng.choice(candidates)
    digest, restored = _sha256_stream(
        ["borg", "extract", *options, "--stdout", location, member], env
    )
    if restored != size:
        raise ValueError(
            f"{archive}:{member} restored {restored} bytes, the archive lists {size}"
        )
    live = Path(copy["member_root"]) / member
    try:
        matches_live: bool | None = (
            live.stat().st_size == size and _file_sha256(live) == digest
        )
    except OSError:
        matches_live = None
    info = json.loads(
        run_borg(["info", *options, "--json", location], env, capture=True).stdout
    )
    stats = info["archives"][0].get("stats", {})
    return {
        "dataset": name,
        "copy": copy["name"],
        "repository": copy["repository"],
        "archive": archive,
        "archive_original_bytes": stats.get("original_size"),
        "member": member,
        "bytes": size,
        "sha256": digest,
        # None: the live file is gone; False: it changed since the archive.
        "matches_live": matches_live,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def sample(config: BackupConfig, only: list[str] | None = None) -> int:
    """One sampled restore per dataset with a Borg copy; a failure keeps the old record."""
    custody = config.custody
    directory = Path(custody["directory"])
    markers.make_directory(directory, 0o750, "users")
    rng = random.Random()
    failed = False
    lock = BorgLock(config.lock_path)
    for name, dataset in sorted(custody["datasets"].items()):
        if only and name not in only:
            continue
        if not any("repository" in copy for copy in dataset["copies"]):
            continue
        if not lock.wait(LOCK_WAIT_SECONDS):
            print(
                f"{name}: the Borg lock stayed held; no sample taken", file=sys.stderr
            )
            failed = True
            continue
        try:
            record = sample_dataset(config, name, dataset, rng)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            print(f"{name}: sampled restore failed: {error}", file=sys.stderr)
            failed = True
            continue
        finally:
            lock.release()
        markers.publish_marker(
            directory / f"{name}.sample-restore.json",
            json.dumps(record) + "\n",
            0o640,
            group="users",
        )
        print(
            f"{name}: restored {record['member']} ({record['bytes']} B) from {record['archive']};"
            f" matches live: {record['matches_live']}"
        )
    return 1 if failed else 0
