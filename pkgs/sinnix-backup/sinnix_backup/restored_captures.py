"""Select exact Realm snapshot files held in a verified Sinex restore."""

import hashlib
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

from blake3 import blake3


@dataclass(frozen=True)
class Selection:
    paths: frozenset[str]
    proof: dict

    def patterns(self, bind: Path) -> str:
        # Borg matches before stripping /./. pf: is literal, even for glob
        # metacharacters. Use stdin to keep private paths out of argv and
        # creation receipts, and avoid the system argument size limit.
        return "".join(f"pf:{bind / path}\n" for path in sorted(self.paths))


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous inventory field")
    return result


def _relative(path):
    if (
        not isinstance(path, str)
        or any(c in path for c in "\r\n\0")
        or any(p in ("", ".", "..") or p.strip() != p for p in path.split("/"))
    ):
        raise ValueError("not a literal relative path")
    path.encode("utf-8")
    return path


def _matches(root, path, size, digest):
    # Every component is opened relative to the preceding directory.
    # Never open a FIFO or device as a regular file.
    directory = os.dup(root)
    try:
        *parents, name = path.split("/")
        for parent in parents:
            child = os.open(
                parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=directory
            )
            os.close(directory)
            directory = child
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            return False
        fd = os.open(name, os.O_NOFOLLOW | os.O_RDONLY, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            return os.path.samestat(info, os.fstat(fd)) and (
                hashlib.file_digest(stream, blake3).hexdigest() == digest
            )
    except OSError:
        return False
    finally:
        os.close(directory)


def select(snapshot: Path, policy: dict) -> Selection | None:
    """Called only after snapshot_details has verified an immutable cut."""
    if not isinstance(policy, dict) or "sinex_custody" not in policy:
        return None
    try:
        settings = policy["sinex_custody"]
        directory = Path(settings["directory"])
        roots = settings["roots"]
        if not isinstance(roots, list) or not roots or not directory.is_absolute():
            return None
        prefixes = tuple(_relative(root) + "/" for root in roots)
        complete = json.loads(
            (directory / "latest-complete.json").read_bytes(), object_pairs_hook=_object
        )
        check = json.loads(
            (directory / "latest-restore-check.json").read_bytes(),
            object_pairs_hook=_object,
        )
        if not isinstance(complete, dict) or not isinstance(check, dict):
            return None
        checked = datetime.fromisoformat(check["checked_at"])
        age = settings["max_age_seconds"]
        required = complete["required_producers"]
        producers = complete["producer_snapshots"]
        if (
            not isinstance(required, list)
            or not isinstance(producers, list)
            or not all(isinstance(name, str) and name for name in required)
            or len(set(required)) != len(required)
            or sorted(p["producer"] for p in producers) != sorted(required)
            or any(p["unavailable"] is not None for p in producers)
        ):
            return None
        pair = {part: complete[part]["id"] for part in ("main", "keys")}
        if (
            type(age) is not int
            or checked.tzinfo is None
            or not 0 <= time.time() - checked.timestamp() <= age
            or check["result"] != "ok"
            or complete["producers_complete"] is not True
            or not isinstance(check["hold"], str)
            or str(UUID(check["hold"])) != check["hold"]
            or check["hold"] != complete["hold"]
            or pair["main"] == pair["keys"]
            or any(
                not re.fullmatch("[0-9a-f]{64}", value) or value != check[key]
                for key, value in pair.items()
            )
            or any(
                type(check[k]) is not int or check[k] <= 0 for k in ("files", "bytes")
            )
        ):
            return None

        inventory = hashlib.sha256()
        seen = set()
        selected = set()
        with (directory / "capture-files.jsonl").open("rb") as rows:
            root = os.open(snapshot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for line in rows:
                    inventory.update(line)
                    row = json.loads(line, object_pairs_hook=_object)
                    path = _relative(row["path"])
                    size = row["bytes"]
                    digest = row["blake3"]
                    if (
                        path in seen
                        or type(size) is not int
                        or size < 0
                        or not re.fullmatch("[0-9a-f]{64}", digest)
                        or type(row["closed"]) is not bool
                    ):
                        return None
                    seen.add(path)
                    if (
                        row["closed"]
                        and path.startswith(prefixes)
                        and _matches(root, path, size, digest)
                    ):
                        selected.add(path)
            finally:
                os.close(root)
        if not selected or check["inventory_sha256"] != inventory.hexdigest():
            return None
        return Selection(
            frozenset(selected),
            {
                **pair,
                "hold": check["hold"],
                "inventory_sha256": inventory.hexdigest(),
                "count": len(selected),
                "paths_sha256": hashlib.sha256(
                    json.dumps(sorted(selected)).encode()
                ).hexdigest(),
            },
        )
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        # A missing or malformed proof must never weaken ordinary coverage.
        return None
