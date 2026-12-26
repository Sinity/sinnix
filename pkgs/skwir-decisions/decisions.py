"""Local review state. Only explicit file decisions invoke renameat2."""

import ctypes
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path

ROOT = Path.home() / ".local/share/skwir/decisions"
FIELDS = "id revision collection title action source destination sha256 evidence exceptions".split()


def path(value):
    p = Path(value)
    if (
        not p.is_absolute()
        or ".." in p.parts
        or not p.name
        or str(p) != value
        or "\0" in value
    ):
        raise ValueError(f"Expected a full file path: {value!r}")
    return p


def proposals(file):
    seen = set()
    with file.open() as stream:
        for n, line in enumerate(stream, 1):
            r = json.loads(line)
            if (
                not isinstance(r, dict)
                or not all(isinstance(r.get(k), str) for k in FIELDS)
                or not all(r[k] for k in ("id", "revision", "collection", "title"))
                or r["action"] not in ("move", "review")
                or len(r["sha256"]) != 64
                or not isinstance(r.get("related", []), list)
                or r["source"] in seen
            ):
                raise ValueError(f"Invalid or duplicate proposal at line {n}")
            seen.add(r["source"])
            path(r["source"])
            for p in r.get("related", []):
                path(p)
            if r["action"] == "move":
                path(r["destination"])
            elif r["destination"]:
                raise ValueError(f"Review cannot move a file at line {n}")
            yield r


def identity(s):
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns]


def verify(p, digest, expected=None):
    before = p.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"Not a regular file: {p}")
    with open(
        p,
        "rb",
        opener=lambda name, flags: os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK),
    ) as f:
        stamp = identity(os.fstat(f.fileno()))
        if stamp != identity(before) or (expected and stamp != expected):
            raise ValueError(f"Replaced: {p}")
        if (
            hashlib.file_digest(f, "sha256").hexdigest() != digest
            or identity(p.lstat()) != stamp
        ):
            raise ValueError(f"Content changed: {p}")
    return stamp


def rename(src, dst, stamp):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.lstat().st_nlink != 1 or identity(src.lstat()) != stamp:
        raise ValueError(f"Changed: {src}")
    # Linux RENAME_NOREPLACE. Never fall back to copy/unlink or os.replace.
    if ctypes.CDLL(None, use_errno=True).renameat2(
        -100, os.fsencode(src), -100, os.fsencode(dst), 1
    ):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(dst))
    if identity(dst.lstat()) != stamp:
        raise ValueError(f"File changed during move. Inspect {dst}")


def key(r):
    return json.dumps([r["id"], r["revision"], r["source"], r["sha256"]])


class Queue:
    def __init__(self, root=ROOT):
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = (root / "lock").open("a")
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.db = sqlite3.connect(root / "review.sqlite", isolation_level=None)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS decisions(id TEXT PRIMARY KEY, row TEXT)"
        )
        self.file = root / "proposals.jsonl"
        self.reload()

    def save(self, r, **changes):
        new = r | changes
        self.db.execute(
            "INSERT OR REPLACE INTO decisions VALUES (?,?)", (key(r), json.dumps(new))
        )
        r.update(changes)

    def reload(self):
        old = {
            k: json.loads(v) for k, v in self.db.execute("SELECT id,row FROM decisions")
        }
        rows = []
        for r in proposals(self.file) if self.file.exists() else []:
            saved = old.pop(key(r), None)
            rows.append(saved or dict(r, status="Pending", target=r["destination"]))
        # Keep undo and deferred work available across producer refreshes.
        active = {r["source"] for r in rows}
        rows.extend(
            r
            for r in old.values()
            if r["status"]
            in ("Moved", "Moving", "Restoring", "Check paths", "Deferred")
            and (r["status"] != "Deferred" or r["source"] not in active)
        )
        for r in rows:
            if r["status"] in ("Moving", "Restoring", "Check paths"):
                found = []
                for field in ("source", "target"):
                    try:
                        verify(path(r[field]), r["sha256"], r["stamp"])
                        found.append(field)
                    except (OSError, ValueError):
                        pass
                self.save(
                    r,
                    status={("source",): "Pending", ("target",): "Moved"}.get(
                        tuple(found), "Check paths"
                    ),
                )
        self.rows = rows

    def decide(self, r, op):
        state = r["status"]
        if state == "Check paths":
            raise ValueError("Interrupted operation. Check both paths and reload.")
        undo = state == "Moved"
        if undo and op != "Reopen":
            raise ValueError("Undo the move first")
        if op == "Reopen" and not undo:
            self.save(r, status="Pending")
            return
        if op in ("Deferred", "Dismissed"):
            self.save(r, status=op)
            return
        if not undo and (op != "Accept" or state not in ("Pending", "Deferred")):
            raise ValueError("Reopen this decision first")
        src = path(r["target"] if undo else r["source"])
        stamp = verify(src, r["sha256"], r.get("stamp"))
        if not r["target"]:
            self.save(r, status="Reviewed")
            return
        dst = path(r["source"] if undo else r["target"])
        if src.lstat().st_nlink != 1:
            raise ValueError("Multiple hard links. Review without moving.")
        if dst.parent.resolve() != dst.parent or src.parent.resolve() != src.parent:
            raise ValueError("Use real folders without symbolic links")
        self.save(r, status="Restoring" if undo else "Moving", stamp=stamp)
        try:
            rename(src, dst, stamp)
        except Exception:
            self.save(r, status="Check paths")
            raise
        self.save(r, status="Pending" if undo else "Moved")
