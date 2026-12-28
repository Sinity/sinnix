"""Local review state. Only explicit file decisions invoke renameat2.

The filesystem catalog has no counterpart to share: it never moves a file, it
records a move made elsewhere. Its identity check also covers directories and
tolerates a changed device number, both of which a move here must refuse.
"""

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


def keep_default(r):
    # The marker is part of the recommendation fingerprint.
    return (
        r["status"] in ("Pending", "Deferred")
        and r["action"] == "review"
        and not r["target"]
        and not r.get("related")
        and not r["exceptions"]
        and not r.get("context", {}).get("reason")
        and len(r["revision"]) == 64
        and r["evidence"].startswith("Keep local article in place · ")
    )


def matches_scope(r, current, paths, folders):
    candidates = (r["source"], current, *r.get("related", []))
    return (
        not paths
        or bool(paths.intersection(candidates))
        or any(folders.intersection(Path(p).parents) for p in candidates)
    )


def identity(s):
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns]


def inspect_file(p, expected=None):
    before = p.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"Not a regular file: {p}")
    with open(
        p,
        "rb",
        opener=lambda name, flags: os.open(
            name, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOATIME
        ),
    ) as f:
        stamp = identity(os.fstat(f.fileno()))
        if stamp != identity(before) or (expected and stamp != expected):
            raise ValueError(f"Replaced: {p}")
        digest = hashlib.file_digest(f, "sha256").hexdigest()
        if (
            identity(p.lstat()) != stamp
            or os.fstat(f.fileno()).st_ctime_ns != before.st_ctime_ns
        ):
            raise ValueError(f"Content changed: {p}")
    return stamp, digest


def verify(p, digest, expected=None):
    stamp, actual = inspect_file(p, expected)
    if actual != digest:
        raise ValueError(f"Content changed: {p}")
    return stamp


def recommendation(r):
    return {k: r[k] for k in FIELDS + ["related"] if k in r}


def check_comparisons(r, locate):
    # skwir-prepare fingerprints the original row and hashes in Path order.
    # An edited target is a local decision, never part of that fingerprint.
    if not r.get("related") and len(r["revision"]) != 64:
        return
    row = recommendation(r)
    revision = row.pop("revision")
    hashes = []
    for original in sorted(map(path, r.get("related", []))):
        location, expected = locate(str(original))
        hashes.append(inspect_file(path(location), expected)[1])
    actual = hashlib.sha256(
        json.dumps([row, hashes], sort_keys=True).encode()
    ).hexdigest()
    if revision != actual:
        raise ValueError(
            "Recommendation or comparison changed. Prepare fresh evidence."
        )


def rename(src, dst, stamp):
    # Any entry at dst refuses, even a link to src: the move would destroy it.
    # The file catalog accepts such a link, because it only records an address.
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
            "INSERT OR REPLACE INTO decisions VALUES (?,?)",
            (key(r), json.dumps({k: v for k, v in new.items() if k != "context"})),
        )
        r.update(changes)

    def generation(self):
        def stamp(file):
            try:
                return identity(file.stat())
            except FileNotFoundError:
                return None

        return stamp(self.file), stamp(self.file.with_name("context.json"))

    def reload(self):
        generation = self.generation()
        old = {
            k: json.loads(v) for k, v in self.db.execute("SELECT id,row FROM decisions")
        }
        rows = []
        for r in proposals(self.file) if self.file.exists() else []:
            saved = old.pop(key(r), None)
            if saved and recommendation(saved) != recommendation(r):
                raise ValueError(
                    "Changed proposal needs a new revision: " + r["source"]
                )
            rows.append(saved or dict(r, status="Pending", target=r["destination"]))
        if generation != self.generation():
            raise ValueError("Proposals changed during reload. Reload again.")
        active_keys = {key(r) for r in rows}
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
        try:
            report = json.loads(self.file.with_name("context.json").read_text())
        except FileNotFoundError:
            report = {"entries": {}}
        for r in rows:
            r.pop("context", None)
            entry = report["entries"].get(r["source"])
            if (
                entry
                and key(r) in active_keys
                and r["status"] != "Moved"
                and entry["revision"] == r["revision"]
                and entry["sha256"] == r["sha256"]
            ):
                for peer in entry["peers"]:
                    path(peer)
                r["context"] = dict(entry, generation=report["generation"])
        if generation != self.generation():
            raise ValueError("Review context changed during reload. Reload again.")
        self.rows = rows
        self.active = active_keys
        self.loaded = generation

    def locate(self, original):
        # A previous decision may already have filed a companion. Only follow
        # our recorded move, with its identity, never a basename or a symlink.
        moves = [
            r for r in self.rows if r["source"] == original and r["status"] == "Moved"
        ]
        if len(moves) == 1 and not os.path.lexists(original):
            return moves[0]["target"], moves[0]["stamp"]
        return original, None

    def preview(self, r, op):
        undo = op == "Reopen" and r["status"] == "Moved"
        if r["status"] in ("Check paths", "Moving", "Restoring"):
            raise ValueError("Interrupted operation. Check both paths and reload.")
        if op == "Reopen" and not undo:
            return None
        if not undo:
            if op != "Accept" or r["status"] not in ("Pending", "Deferred"):
                raise ValueError("Reopen this decision first")
            if key(r) not in self.active or self.loaded != self.generation():
                raise ValueError("Proposal withdrawn or feed changed. Reload first.")
        src = path(r["target"] if undo else r["source"])
        stamp = verify(src, r["sha256"], r.get("stamp"))
        if not undo:
            check_comparisons(r, self.locate)
            if (
                r.get("context", {})
                .get("reason", "")
                .startswith(("Recheck", "Former path"))
            ):
                raise ValueError("Refresh conflicting evidence before accepting")
            for peer in r.get("context", {}).get("peers", []):
                location, previous = self.locate(peer)
                verify(path(location), r["sha256"], previous)
        if r["target"]:
            dst = path(r["source"] if undo else r["target"])
            if src.lstat().st_nlink != 1:
                raise ValueError("Multiple hard links. Review without moving.")
            if dst.parent.resolve() != dst.parent or src.parent.resolve() != src.parent:
                raise ValueError("Use real folders without symbolic links")
            if os.path.lexists(dst):
                raise FileExistsError(f"Destination occupied: {dst}")
            parent = next(p for p in dst.parents if p.exists())
            if not parent.is_dir() or parent.stat().st_dev != stamp[0]:
                raise ValueError("Choose a folder on the source filesystem")
        if not undo and self.loaded != self.generation():
            raise ValueError("Proposals changed. Reload first.")
        return stamp

    def decide(self, r, op, expected=None):
        if op in ("Deferred", "Dismissed", "Excluded"):
            if r["status"] not in ("Pending", "Deferred"):
                raise ValueError("Reopen this decision first")
            self.save(r, status=op)
            return
        stamp = self.preview(r, op)
        if expected is not None and stamp != expected:
            raise ValueError("File replaced since preview")
        if stamp is None:
            self.save(r, status="Pending")
            return
        if not r["target"]:
            self.save(r, status="Reviewed")
            return
        undo = op == "Reopen"
        src = path(r["target"] if undo else r["source"])
        dst = path(r["source"] if undo else r["target"])
        self.save(r, status="Restoring" if undo else "Moving", stamp=stamp)
        try:
            rename(src, dst, stamp)
        except Exception:
            self.save(r, status="Check paths")
            raise
        self.save(r, status="Pending" if undo else "Moved")
