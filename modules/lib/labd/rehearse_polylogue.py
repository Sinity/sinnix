"""Start a Polylogue release on a copy of the live state, inside a lab.

Do what an activation does: open the state, convert its durable files, work on
it for the given time, answer searches, stop and start again. The release fails
if it cannot, or if a record that was in a durable file is gone or has another
content. The index can be built again and is not compared.
"""

import json
import os
import resource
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


# Queries format 2 and authored format 11 keep the exact input of a
# conversion under the same key. Only the transition may use this evidence.
ORIGINALS = {
    ("queries.db", "query"): ("hash", "definition"),
    ("queries.db", "query_run"): ("id", "begin_record"),
    ("authored.db", "request"): ("id", "request"),
}


class Refused(Exception):
    pass


def tables(db, schema):
    """Each stored table's columns, and those that identify its rows."""
    found = {}
    names = db.execute(
        f"SELECT name, sql FROM {schema}.sqlite_master WHERE type='table' AND "
        "name NOT LIKE 'sqlite_%' AND sql NOT LIKE 'CREATE VIRTUAL%'"
    ).fetchall()
    for name, sql in names:
        columns = db.execute(
            f"SELECT name, pk FROM pragma_table_info(?, '{schema}')", (name,)
        ).fetchall()
        keys = [c for c, pk in sorted(columns, key=lambda c: c[1]) if pk]
        every = [c for c, _ in columns]
        found[name] = every, keys or every, sql
    return found


def unchanged(db, name, every, keys):
    """Prove containment by merging two storage-order scans.

    Only for identical STRICT schemas: primary keys cannot be NULL and
    each old key identifies at most one new row. Include the rowid in
    ordinary tables to avoid sorting by an unrelated key such as blob.hash.
    A moved row or any difference needs the full logical comparison.
    """
    wr, strict = db.execute(
        "SELECT wr, strict FROM pragma_table_list WHERE schema='main' AND name=?",
        (name,),
    ).fetchone()
    if not strict:
        return False
    columns = ", ".join(f'"{c}"' for c in every)
    if wr:
        order = ", ".join(f'"{c}"' for c in keys)
    else:
        if db.execute(
            "SELECT 1 FROM pragma_table_xinfo(?, 'main') WHERE name='rowid' COLLATE NOCASE",
            (name,),
        ).fetchone():
            return False
        columns = f"rowid, {columns}"
        order = "1"
    return not db.execute(
        f'SELECT EXISTS (SELECT {columns} FROM old."{name}"'
        f' EXCEPT SELECT {columns} FROM main."{name}" ORDER BY {order})'
    ).fetchone()[0]


def losses(before, after):
    """What of the database `before` is gone or changed in `after`."""
    file = Path(before).name
    found = []
    db = sqlite3.connect(f"file:{after}?mode=ro", uri=True)
    db.execute("ATTACH ? AS old", (f"file:{before}?mode=ro",))
    current = tables(db, "main")
    old = tables(db, "old")
    for name, (every, keys, sql) in old.items():
        kept, _, new_sql = current.get(name, ([], [], None))
        others = [column for column in every if column not in keys]
        if (
            others
            and sql == new_sql
            and "COLLATE" not in sql.upper()
            and unchanged(db, name, every, keys)
        ):
            continue
        count = db.execute(f'SELECT count(*) FROM old."{name}"').fetchone()[0]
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
            if (file, name) == ("vectors.db", "meta"):
                # The prose walk counts text IDs in one index generation.
                # A replacement index starts its own count in the same space.
                when += """ OR CASE WHEN o.key='filled' AND json_valid(n.value)
                    THEN coalesce(
                        (n.value ->> 'space') = (o.value ->> 'space')
                        AND json_type(n.value, '$.text') = 'integer'
                        AND (n.value ->> 'text') >= 0
                        AND json_type(n.value, '$.index_instance') = 'text'
                        AND length(n.value ->> 'index_instance') > 0
                        AND ((n.value ->> 'index_instance') != (o.value ->> 'index_instance')
                             OR (n.value ->> 'text') >= (o.value ->> 'text')), 0)
                    ELSE 0 END"""
            original = ORIGINALS.get((file, name))
            saved = f"{name}_before_text"
            if original and saved not in old and saved in current:
                key, column = original
                if key in keys and {key, column} <= set(current[saved][0]):
                    may_change = {column}
                    when = (
                        f'o."{column}" IS NOT NULL AND EXISTS ('
                        f'SELECT 1 FROM main."{saved}" b WHERE b."{key}" = o."{key}" '
                        f'AND b."{column}" IS o."{column}")'
                    )
                    if column in kept:
                        when += f' AND n."{column}" IS NOT NULL'
            # A column that is gone counts wherever it held a value.
            differs = ", ".join(
                f'total(o."{c}" IS NOT {f'n."{c}"' if c in kept else "NULL"}'
                f"{f' AND NOT ({when})' if c in may_change else ''})"
                for c in others
            )
            on = " AND ".join(f'o."{key}" = n."{key}"' for key in keys)
            same, *values = db.execute(
                f'SELECT count(*), {differs} FROM old."{name}" o'
                f' CROSS JOIN main."{name}" n ON {on}'
            ).fetchone()
            count -= same
        if count:
            found.append(f"{file}: {count} rows of {name}")
        found += [
            f"{file}: {changed:.0f} changed values of {name}.{column}"
            for column, changed in zip(others, values, strict=False)
            if changed
        ]
    db.close()
    return found


class Release:
    def __init__(self, binary, home, work, seconds):
        self.command = [str(binary), "--archive", str(home)]
        self.log = work / "daemon.log"
        # Polylogue reads the Git checkout it is called from, which can be one
        # whose files the lab does not have.
        self.cwd = work
        self.seconds = seconds

    def verify(self, stage):
        """Let the running release check every stored byte."""
        try:
            reply = sp.run(
                [*self.command, "status", "--verify", "--deadline", "none"],
                cwd=self.cwd,
                capture_output=True,
                text=True,
                timeout=self.seconds,
            )
        except sp.TimeoutExpired:
            raise Refused(f"{stage}: the verification does not end in time") from None
        if reply.returncode:
            raise Refused(
                f"{stage}: the verification ended with {reply.returncode}:"
                f" {(reply.stderr or reply.stdout).strip()[-300:]}"
            )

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


def rehearse(binary, home, seconds):
    work = Path(tempfile.mkdtemp(dir=home.parent))
    before = work / "before"
    before.mkdir()
    # The archive is closed here.
    # The cut was taken from a running service, so part of a database can still
    # be in its log.
    for file in (home / "archive").glob("*.db*"):
        if not file.name.endswith("-shm"):
            share(file, before / file.name)
    for file in before.glob("*.db"):
        db = sqlite3.connect(file)
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.close()

    def check(stage):
        lost = []
        for file in sorted(before.glob("*.db")):
            after = home / "archive" / file.name
            if not after.is_file():
                lost.append(f"{file.name}: the file")
                continue
            began = time.monotonic()
            usage = resource.getrusage(resource.RUSAGE_SELF)
            lost.extend(losses(file, after))
            blocks = (
                resource.getrusage(resource.RUSAGE_SELF).ru_inblock - usage.ru_inblock
            )
            print(
                f"{stage}: checked {file.name} in {time.monotonic() - began:.2f} s,"
                f" {blocks / 2048:.1f} MiB disk reads",
                flush=True,
            )
        if lost:
            raise Refused(f"{stage}: lost or changed {'; '.join(lost)}")

    release = Release(binary, home, work, seconds)
    try:
        release.serve("first start", work=True)
        check("first start")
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
