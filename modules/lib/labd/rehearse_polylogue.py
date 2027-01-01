"""Exercise the restored copy twice. Full archive comparison is opt-in."""

import argparse
import hashlib
import json
import os
import signal
import sqlite3
import subprocess as sp
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

WORDS = ("error", "the", "test")


class Refused(Exception):
    pass


class Release:
    def __init__(self, binary, home, work, seconds):
        self.command = [str(binary), "--archive", str(home)]
        self.log = work / "daemon.log"
        # Polylogue reads the Git checkout it is called from, which can be one
        # whose files the lab does not have.
        self.cwd = work
        self.seconds = seconds

    def require_verifier(self):
        try:
            sp.run(
                [*self.command, "dev", "verify", "--help"],
                cwd=self.cwd,
                capture_output=True,
                timeout=60,
                check=True,
            )
        except (OSError, sp.SubprocessError):
            raise Refused(
                "need Polylogue with dev verify (6adfe68e7b or its integrated release)"
            ) from None

    def verify(self, stage, before=None, *, timeout=None):
        """Use the same product verdict on the running or stopped copy."""
        args = (
            ["status", "--verify", "--deadline", "none"]
            if before is None
            else ["dev", "verify", self.command[2], "--against", str(before)]
        )
        try:
            reply = sp.run(
                [*self.command, *args, "--json"],
                cwd=self.cwd,
                capture_output=True,
                text=True,
                timeout=self.seconds if timeout is None else timeout,
            )
        except sp.TimeoutExpired:
            raise Refused(f"{stage}: the verification does not end in time") from None
        if reply.returncode:
            raise Refused(
                f"{stage}: the verification ended with {reply.returncode}:"
                f" {(reply.stderr or reply.stdout).strip()[-300:]}"
            )
        try:
            answer = json.loads(reply.stdout)
            if before is None:
                answer = answer["value"]["verification"]
            if answer["recovery"]["complete"] is not True or answer["problems"] != []:
                raise Refused(f"{stage}: incomplete archive")
        except (ValueError, KeyError, TypeError):
            raise Refused(
                f"{stage}: need Polylogue with dev verify and recovery.complete"
                " (6adfe68e7b or its integrated release)"
            ) from None

    def ask(self, *args):
        """Return why there is no answer, or None when there is one."""
        try:
            reply = sp.run(
                [*self.command, *args, "--json"],
                cwd=self.cwd,
                capture_output=True,
                text=True,
                timeout=60,
            )
            answer = json.loads(reply.stdout)
        except sp.TimeoutExpired:
            return "no reply within 60 s"
        except ValueError:
            return reply.stderr.strip()[-300:] or f"exit {reply.returncode}"
        # The exit status also tells of known problems, such as a file that
        # cannot be read; the outcome tells whether there is an answer.
        if answer.get("outcome") == "error":
            return json.dumps(answer.get("error"))[:300]
        return None

    def start(self):
        with self.log.open("ab") as log:
            return sp.Popen(
                [*self.command, "daemon", "--no-sources"],
                cwd=self.cwd,
                stdout=log,
                stderr=log,
            )

    def serve(self, stage, work=False, verify=False):
        """Start as a service, with `work` go on for the whole time, answer, stop."""
        began = time.monotonic()
        deadline = began + self.seconds
        daemon = self.start()
        try:
            while self.ask("status"):
                if daemon.poll() is not None:
                    raise Refused(f"{stage}: the daemon ended with {daemon.returncode}")
                if time.monotonic() > deadline:
                    raise Refused(f"{stage}: no answer in time")
                time.sleep(0.2)
            answered = time.monotonic() - began
            if work:
                try:
                    code = daemon.wait(timeout=max(0, deadline - time.monotonic()))
                    raise Refused(f"{stage}: the daemon ended with {code}")
                except sp.TimeoutExpired:
                    pass
            for word in WORDS:
                asked = time.monotonic()
                # Nothing of the copy is in memory yet. Whether the release
                # answers is asked here, not how fast it reads a cold disk.
                if problem := self.ask(word, "--deadline", "50000"):
                    raise Refused(
                        f"{stage}: the search for {word!r} fails after"
                        f" {time.monotonic() - asked:.1f} s: {problem}"
                    )
            if verify:
                self.verify(stage)
            daemon.send_signal(signal.SIGTERM)
            try:
                code = daemon.wait(timeout=120)
            except sp.TimeoutExpired:
                raise Refused(f"{stage}: the daemon does not stop") from None
            if code != 0:
                raise Refused(f"{stage}: the daemon stopped with {code}")
        finally:
            if daemon.poll() is None:
                daemon.kill()
                daemon.wait()
        print(f"{stage}: answered after {answered:.0f} s", flush=True)


def share(source, target):
    """Copy a file without writing its bytes again.

    Btrfs shares blocks only between files that agree on No_COW, which can
    differ within one archive. Without sharing, the copy would take the
    archive's size, so refuse it.
    """
    target.touch()
    flags = sp.run(["lsattr", source], capture_output=True, text=True).stdout
    if "C" in flags.split(" ")[0]:
        sp.run(["chattr", "+C", target], check=True)
    sp.run(["cp", "--reflink=always", source, target], check=True)


# Seek the ends of immutable tables by their storage keys. A changed schema,
# an oversized record or a plan that starts scanning fails this rehearsal.
SAMPLES = {
    "inputs": {"revision": "input,number", "blob": "hash"},
    "authored": {"annotation": "id"},
    "queries": {"query": "hash"},
    "vectors": {"vector": "id"},
}


class Sample(NamedTuple):
    head: int
    identity: str
    checks: list
    digest: bytes
    ranges: list


def witnesses(home, previous=None):
    """Check the same committed rows and byte ranges after both stops."""
    archive = home / "archive"
    result = {}
    with (archive / "archive.json").open("rb") as stream:
        manifest = stream.read(65537)
    if len(manifest) > 65536:
        raise Refused("oversized archive manifest")
    header = json.loads(manifest)
    identity = header["archive_id"]
    if set(header["files"]) != SAMPLES.keys():
        raise Refused("unexpected durable file inventory")
    for name, tables in SAMPLES.items():
        path = archive / f"{name}.db"
        old = previous[name] if previous else None
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2 << 20)
            db.set_progress_handler(lambda: 1, 100_000)
            meta = dict(
                db.execute(
                    "SELECT key,value FROM meta WHERE key IN ('archive_id','commit_number')"
                )
            )
            if not identity or meta["archive_id"] != identity:
                raise Refused(f"{name}: mismatched archive")
            head = int(meta["commit_number"])
            if old and (head < old.head or identity != old.identity):
                raise Refused(f"{name}: changed identity or commit regression")
            if old:
                checks = old.checks
            else:
                checks = []
                if name in ("inputs", "authored"):
                    checks.append(
                        (
                            "SELECT identity FROM commit_identity WHERE commit_number=?",
                            (head,),
                        )
                    )
                for table, columns in tables.items():
                    keys = columns.split(",")
                    where = " AND ".join(f"{key}=?" for key in keys)
                    for order in ("ASC", "DESC"):
                        sort = ",".join(f"{key} {order}" for key in keys)
                        row = db.execute(
                            f"SELECT {columns} FROM {table} ORDER BY {sort} LIMIT 1"
                        ).fetchone()
                        if row:
                            checks.append((f"SELECT * FROM {table} WHERE {where}", row))
            digest = hashlib.sha256(manifest)
            for query, params in checks:
                row = db.execute(query, params).fetchone()
                if row is None:
                    raise Refused(f"{name}: missing sampled record")
                digest.update(repr(row).encode())
            if name == "inputs":
                if old:
                    ranges = old.ranges
                else:
                    ranges = [
                        row
                        for order in ("ASC", "DESC")
                        for row in db.execute(
                            f"SELECT name,committed_length FROM segment_file ORDER BY name {order} LIMIT 1"
                        )
                    ]
                for relative, end in ranges:
                    segment = (archive / relative).resolve()
                    if segment.parent != archive / "segments" or end < 0:
                        raise Refused("bad segment boundary")
                    actual = db.execute(
                        "SELECT committed_length FROM segment_file WHERE name=?",
                        (relative,),
                    ).fetchone()
                    if not actual or actual[0] < end:
                        raise Refused("lost committed segment prefix")
                    with segment.open("rb") as stream:
                        for offset in {0, end // 2, max(0, end - 4096)}:
                            stream.seek(offset)
                            length = min(4096, end - offset)
                            data = stream.read(length)
                            if len(data) != length:
                                raise Refused("short committed segment")
                            digest.update(data)
            else:
                ranges = []
            if old and old.digest != digest.digest():
                raise Refused(f"{name}: changed sampled bytes")
            result[name] = Sample(head, identity, checks, digest.digest(), ranges)
    return result


def io_bytes():
    # Linux includes children after wait(). The transient unit also owns
    # filesystem and service traffic outside this process tree.
    try:
        return int(
            dict(
                line.split() for line in Path("/proc/self/io").read_text().splitlines()
            )["read_bytes:"]
        )
    except (OSError, KeyError):
        return None


def rehearse(binary, home, seconds, audit_seconds=None):
    with tempfile.TemporaryDirectory(dir=home.parent) as directory:
        work = Path(directory)
        release = Release(binary, home, work, seconds)
        before = work / "before"
        if audit_seconds is not None:
            release.require_verifier()
            (before / "archive").mkdir(parents=True)
            for file in (home / "archive").glob("*.db*"):
                if not file.name.endswith("-shm"):
                    share(file, before / "archive" / file.name)
        else:
            samples = witnesses(home)
        try:
            for stage in ("first start", "second start"):
                start = io_bytes()
                began = time.monotonic()
                release.serve(stage, work=stage == "first start")
                stopped = io_bytes()
                elapsed = time.monotonic() - began
                if audit_seconds is None:
                    samples = witnesses(home, samples)
                else:
                    release.verify(stage, before, timeout=audit_seconds)
                done = io_bytes()
                reads = ""
                if None not in (start, stopped, done):
                    reads = f" daemon_read_bytes={stopped - start} check_read_bytes={done - stopped}"
                print(
                    f"{stage} service={elapsed:.2f}s check={time.monotonic() - began - elapsed:.2f}s{reads}",
                    flush=True,
                )
        except Refused:
            if release.log.exists():
                sys.stderr.write(release.log.read_text(errors="replace")[-4000:])
            raise


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("binary", type=Path)
    parser.add_argument("seconds", type=int)
    parser.add_argument("--full-audit", type=int)
    args = parser.parse_args()
    began = time.monotonic()
    home = Path(os.environ["LAB_STATE"]) / "data/polylogue"
    try:
        with tempfile.TemporaryDirectory() as runtime:
            os.environ.setdefault("XDG_RUNTIME_DIR", runtime)
            rehearse(args.binary, home, args.seconds, args.full_audit)
    except (Refused, sqlite3.Error, OSError, KeyError, ValueError) as refused:
        sys.exit(f"VERDICT FAIL rehearse-upgrade {refused}")
    mode = "full-audit" if args.full_audit is not None else "bounded"
    print(
        f"VERDICT PASS rehearse-upgrade {time.monotonic() - began:.0f}s {mode}",
        flush=True,
    )


if __name__ == "__main__":
    main()
