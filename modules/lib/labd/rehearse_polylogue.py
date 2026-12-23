"""Start a Polylogue release on a copy of the live state, inside a lab.

Do what an activation does: open the state, convert its durable files, catch
up, answer, stop and start again. The release fails if it cannot, or if a
record that was in a durable file, or a session of the index, is gone, or if
a record of a durable file has another content.
"""

import json
import os
import signal
import sqlite3
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

WORDS = ("error", "the", "test")
# Values that may change, by table: which columns, and when (o is the row before,
# n the row after). A release that converts others on purpose needs an entry
# here that says why.
CHANGES = {
    # Counters of the daemon's own commits. The archive's identity, in the same
    # table, must stay.
    "meta": ({"value"}, "o.key IN ('commit_number', 'capture_commit')"),
    # How far notices were evaluated, rewritten at each evaluation.
    "notice_state": ({"body", "commit_number"}, "true"),
    # Counts the changes to the vectors of a key.
    "key_revision": ({"revision"}, "n.revision > o.revision"),
    # The file that stored bytes are appended to grows.
    "segment_file": (
        {"committed_length"},
        "n.committed_length > o.committed_length",
    ),
}


class Refused(Exception):
    pass


def tables(db, schema):
    """Each stored table's columns, and those that identify its rows."""
    found = {}
    names = db.execute(
        f"SELECT name FROM {schema}.sqlite_master WHERE type='table' AND "
        "name NOT LIKE 'sqlite_%' AND sql NOT LIKE 'CREATE VIRTUAL%'"
    ).fetchall()
    for (name,) in names:
        columns = db.execute(
            f"SELECT name, pk FROM pragma_table_info(?, '{schema}')", (name,)
        ).fetchall()
        keys = [c for c, pk in sorted(columns, key=lambda c: c[1]) if pk]
        every = [c for c, _ in columns]
        found[name] = every, keys or every
    return found


def losses(before, after):
    """What of the database `before` is gone or changed in `after`."""
    file = Path(before).name
    found = []
    db = sqlite3.connect(f"file:{after}?mode=ro", uri=True)
    db.execute("ATTACH ? AS old", (f"file:{before}?mode=ro",))
    current = tables(db, "main")
    for name, (every, keys) in tables(db, "old").items():
        count = db.execute(f'SELECT count(*) FROM old."{name}"').fetchone()[0]
        kept = current[name][0] if name in current else []
        others = [column for column in every if column not in keys]
        values = []
        if not set(keys) <= set(kept):
            pass  # no row can be found again
        elif not others:
            columns = ", ".join(f'"{key}"' for key in keys)
            count = db.execute(
                f'SELECT count(*) FROM (SELECT {columns} FROM old."{name}"'
                f' EXCEPT SELECT {columns} FROM main."{name}")'
            ).fetchone()[0]
        else:
            may_change, when = CHANGES.get(name, ((), ""))
            # A column that is gone counts wherever it held a value.
            differs = ", ".join(
                f'total(o."{c}" IS NOT {f'n."{c}"' if c in kept else "NULL"}'
                f"{f' AND NOT ({when})' if c in may_change else ''})"
                for c in others
            )
            on = " AND ".join(f'o."{key}" = n."{key}"' for key in keys)
            # One pass over the old rows, each looked up by its key.
            same, *values = db.execute(
                f'SELECT count(*), {differs} FROM old."{name}" o'
                f' CROSS JOIN main."{name}" n ON {on}'
            ).fetchone()
            count -= same
        if count:
            found.append(f"{file}: {count} rows of {name}")
        found += [
            f"{file}: {changed:.0f} changed values of {name}.{column}"
            for column, changed in zip(others, values)
            if changed
        ]
    db.close()
    return found


def sessions(home):
    db = sqlite3.connect(f"file:{home / 'index/index.db'}?mode=ro", uri=True)
    try:
        return {row[0] for row in db.execute("SELECT id FROM session")}
    finally:
        db.close()


class Release:
    def __init__(self, binary, home, work, deadline):
        self.command = [str(binary), "--archive", str(home)]
        self.log = work / "daemon.log"
        # Polylogue reads the Git checkout it is called from, which can be one
        # whose files the lab does not have.
        self.cwd = work
        self.deadline = deadline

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

    def start(self, *args, **output):
        with self.log.open("ab") as log:
            return sp.Popen(
                [*self.command, "daemon", "--no-sources", *args],
                cwd=self.cwd,
                **{"stdout": log, "stderr": log, **output},
            )

    def catch_up(self, stage):
        """Work until nothing is left to do.

        The daemon also ends with 1 when a stored file cannot be read, as some
        never can. It has caught up when it says that it became idle.
        """
        began = time.monotonic()
        daemon = self.start("--until-idle", "--json", stdout=sp.PIPE, text=True)
        try:
            summary, _ = daemon.communicate(timeout=self.deadline - began)
            idle = json.loads(summary)["times_idle"] > 0
        except sp.TimeoutExpired:
            daemon.kill()
            daemon.wait()
            raise Refused(f"{stage}: not caught up in time") from None
        except (ValueError, KeyError, TypeError):
            idle = False
        if not idle or daemon.returncode not in (0, 1):
            raise Refused(f"{stage}: the daemon ended with {daemon.returncode}")
        print(f"{stage}: {time.monotonic() - began:.0f} s", flush=True)

    def serve(self, stage):
        """Start as a service, answer and stop."""
        began = time.monotonic()
        daemon = self.start()
        try:
            while self.ask("status"):
                if daemon.poll() is not None:
                    raise Refused(f"{stage}: the daemon ended with {daemon.returncode}")
                if time.monotonic() > self.deadline:
                    raise Refused(f"{stage}: no answer in time")
                time.sleep(0.2)
            for word in WORDS:
                asked = time.monotonic()
                if problem := self.ask(word):
                    raise Refused(
                        f"{stage}: the search for {word!r} fails after"
                        f" {time.monotonic() - asked:.1f} s: {problem}"
                    )
            answered = time.monotonic() - began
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


def rehearse(binary, home, seconds):
    work = Path(tempfile.mkdtemp(dir=home.parent))
    before = work / "before"
    # The archive is closed here. Btrfs shares blocks only between files that
    # agree on No_COW, which a new file takes from its directory. Without
    # sharing, the copy would take the archive's size, so refuse it.
    before.mkdir()
    flags = sp.run(
        ["lsattr", "-d", home / "archive"], capture_output=True, text=True
    ).stdout.split(" ")[0]
    if "C" in flags:
        sp.run(["chattr", "+C", before], check=True)
    # The cut was taken from a running service, so part of a database can still
    # be in its log.
    for file in (home / "archive").glob("*.db*"):
        if not file.name.endswith("-shm"):
            sp.run(["cp", "--reflink=always", file, before / file.name], check=True)
    for file in before.glob("*.db"):
        db = sqlite3.connect(file)
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.close()
    known = sessions(home)

    def check(stage):
        lost = [
            entry
            for file in sorted(before.glob("*.db"))
            for entry in (
                losses(file, home / "archive" / file.name)
                if (home / "archive" / file.name).is_file()
                else [f"{file.name}: the file"]
            )
        ]
        gone = len(known - sessions(home))
        if gone:
            lost.append(f"index: {gone} sessions")
        if lost:
            raise Refused(f"{stage}: lost or changed {'; '.join(lost)}")

    release = Release(binary, home, work, time.monotonic() + seconds)
    try:
        release.catch_up("catching up")
        check("catching up")
        release.serve("second start")
        check("second start")
    except Refused:
        sys.stderr.write(release.log.read_text(errors="replace")[-4000:])
        raise


def main(binary, seconds):
    began = time.monotonic()
    os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.mkdtemp())
    home = Path(os.environ["LAB_STATE"]) / "data/polylogue"
    try:
        rehearse(Path(binary), home, int(seconds))
    except Refused as refused:
        sys.exit(f"VERDICT FAIL rehearse-upgrade {refused}")
    print(f"VERDICT PASS rehearse-upgrade {time.monotonic() - began:.0f}s", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
