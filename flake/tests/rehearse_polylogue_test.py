"""Which releases the Polylogue rehearsal refuses, with stand-in releases."""

import os
import runpy
import shutil
import sqlite3
import subprocess as sp
import sys
import tempfile
from pathlib import Path

RELEASE = """#!{python}
import json, signal, sqlite3, sys, time
from pathlib import Path
home = Path(sys.argv[2])
starts, up = home / "starts", home / "up"
if sys.argv[3] == "daemon":
    n = int(starts.read_text()) + 1 if starts.exists() else 1
    starts.write_text(str(n))
    db = sqlite3.connect(home / "archive/authored.db")
    index = sqlite3.connect(home / "index/index.db")
    {fault}
    db.commit(); index.commit()
    signal.signal(signal.SIGTERM, lambda *_: (up.unlink(), sys.exit(0)))
    up.touch()
    {later}
    while True: time.sleep(0.05)
elif not up.exists():
    sys.exit(1)
elif sys.argv[3] != "status" and (home / "index/broken").exists():
    print(json.dumps({{"outcome": "error"}}))
else:
    print(json.dumps({{"outcome": "degraded", "value": {{}}}}))
    sys.exit(1)
"""
# A fault that shows only after the release has answered.
LATER = "later: "
CASES = {
    "pass": None,
    "db.execute('CREATE TABLE IF NOT EXISTS added(id)')": None,
    "sys.exit('this build cannot read format 9')": "first start: the daemon ended",
    "db.execute('DELETE FROM note WHERE id=2')": "lost or changed authored.db: 1 rows of note",
    "db.execute('DROP TABLE note')": "lost or changed authored.db: 4 rows of note",
    "db.execute(\"UPDATE note SET body='y' WHERE id=3\")": "authored.db: 1 changed values of note.body",
    "db.execute('UPDATE note SET body=NULL WHERE id=4')": "authored.db: 1 changed values of note.body",
    "db.execute(\"UPDATE meta SET value='8' WHERE key='commit_number'\")": None,
    "db.execute(\"UPDATE meta SET value='b' WHERE key='archive_id'\")": "authored.db: 1 changed values of meta.value",
    "n == 1 and db.execute('ALTER TABLE note DROP COLUMN body')": "authored.db: 4 changed values of note.body",
    "n == 1 and db.execute('ALTER TABLE note ADD COLUMN more')": None,
    "index.execute('DELETE FROM session WHERE id=1')": None,
    "n == 1 and time.sleep(60)": "first start: no answer in time",
    LATER
    + "db.execute('DELETE FROM note WHERE id=2'); db.commit()": "first start: lost or changed authored.db",
    LATER + "sys.exit(5)": "first start: the daemon ended with 5",
    "n == 2 and (home / 'index/broken').touch()": "the search for 'error' fails",
    "n == 2 and sys.exit(3)": "second start: the daemon ended with 3",
    "n == 2 and db.execute('DELETE FROM note')": "second start: lost or changed authored.db",
}

for fault, refusal in CASES.items():
    with tempfile.TemporaryDirectory() as directory:
        lab = Path(directory)
        home = lab / "data/polylogue"
        for name in ("archive", "index"):
            (home / name).mkdir(parents=True)
        for file, table in (
            ("archive/authored.db", "note"),
            ("index/index.db", "session"),
        ):
            with sqlite3.connect(home / file) as db:
                db.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, body)")
                db.executemany(
                    f"INSERT INTO {table} VALUES(?, 'x')", [(1,), (2,), (3,)]
                )
        with sqlite3.connect(home / "archive/authored.db") as db:
            db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value)")
            counters = [("archive_id", "a"), ("commit_number", "7")]
            db.executemany("INSERT INTO meta VALUES(?, ?)", counters)
        # As in a cut from a running service, some rows are only in the log.
        running = sqlite3.connect(home / "archive/authored.db", isolation_level=None)
        running.execute("PRAGMA journal_mode=WAL")
        running.execute("INSERT INTO note VALUES(4, 'x')")
        assert (home / "archive/authored.db-wal").stat().st_size
        release = lab / "polylogue"
        late = fault.startswith(LATER)
        code = fault.removeprefix(LATER)
        release.write_text(
            RELEASE.format(
                python=sys.executable,
                fault="pass" if late else code,
                later=f"time.sleep(1); {code}" if late else "pass",
            )
        )
        release.chmod(0o755)
        # The build's filesystem need not share blocks as the lab's does.
        (lab / "bin").mkdir()
        copy = lab / "bin/cp"
        copy.write_text(f'#!/bin/sh\nshift\nexec {shutil.which("cp")} "$@"\n')
        copy.chmod(0o755)
        result = sp.run(
            [sys.executable, sys.argv[1], release, "4"],
            env={
                **os.environ,
                "LAB_STATE": directory,
                "PATH": f"{lab / 'bin'}:{os.environ['PATH']}",
            },
            capture_output=True,
            text=True,
        )
        running.close()
        last = (result.stdout + result.stderr).rstrip().split("\n")[-1]
        if refusal is None:
            assert result.returncode == 0, (fault, result)
            assert last.startswith("VERDICT PASS rehearse-upgrade "), (fault, last)
        else:
            assert result.returncode != 0, (fault, result)
            assert refusal in last, (fault, last)

# Query conversion may move original bytes, never lose or exchange them.
losses = runpy.run_path(sys.argv[1])["losses"]
with tempfile.TemporaryDirectory() as directory:
    before = Path(directory) / "queries.db"
    after = Path(directory) / "converted.db"
    with sqlite3.connect(before) as db:
        db.execute("CREATE TABLE query(hash TEXT PRIMARY KEY, definition BLOB)")
        db.execute("INSERT INTO query VALUES ('a', x'01'), ('b', x'02')")
    with sqlite3.connect(after) as db:
        db.execute("CREATE TABLE query(hash TEXT PRIMARY KEY, text TEXT)")
        db.execute("INSERT INTO query VALUES ('a', 'first'), ('b', 'second')")
        db.execute(
            "CREATE TABLE query_before_text(hash TEXT PRIMARY KEY, definition BLOB)"
        )
        db.execute("INSERT INTO query_before_text VALUES ('a', x'01'), ('b', x'02')")
    assert not losses(before, after)
    with sqlite3.connect(after) as db:
        db.execute("UPDATE query_before_text SET definition=x'02' WHERE hash='a'")
    assert losses(before, after) == ["queries.db: 1 changed values of query.definition"]
    with sqlite3.connect(after) as db:
        db.execute("DELETE FROM query_before_text")
    assert losses(before, after) == ["queries.db: 2 changed values of query.definition"]

# Reindexing changes the background walk's position, never the paid bytes.
with tempfile.TemporaryDirectory() as directory:
    before = Path(directory) / "vectors.db"
    after = Path(directory) / "after.db"
    for file in (before, after):
        with sqlite3.connect(file) as db:
            db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
            db.execute("INSERT INTO meta VALUES ('archive_id','a')")
            db.execute("""INSERT INTO meta VALUES
                ('filled','{"index_instance":"old","space":"s","text":99}')""")
            db.execute("CREATE TABLE vector(id INTEGER PRIMARY KEY, body BLOB)")
            db.execute("INSERT INTO vector VALUES(1, x'01')")
    with sqlite3.connect(after) as db:
        db.execute("""UPDATE meta SET value='{"index_instance":"new","space":"s","text":1}'
                      WHERE key='filled'""")
    assert not losses(before, after)
    for value in (
        '{"index_instance":"old","space":"s","text":1}',
        '{"index_instance":"new","space":"other","text":1}',
        "{}",
        "bad",
    ):
        with sqlite3.connect(after) as db:
            db.execute("UPDATE meta SET value=? WHERE key='filled'", (value,))
        assert losses(before, after) == ["vectors.db: 1 changed values of meta.value"]
    with sqlite3.connect(after) as db:
        db.execute("UPDATE meta SET value='b' WHERE key='archive_id'")
        db.execute("UPDATE vector SET body=x'02'")
    assert sorted(losses(before, after)) == [
        "vectors.db: 1 changed values of vector.body",
        "vectors.db: 2 changed values of meta.value",
    ]

# Compare both physical layouts through SQLite, including committed pages
# still in either WAL. Rowids can change without losing a logical row.
with tempfile.TemporaryDirectory() as directory:
    before = Path(directory) / "inputs.db"
    after = Path(directory) / "after.db"
    old = sqlite3.connect(before, isolation_level=None)
    new = sqlite3.connect(after, isolation_level=None)
    for db in (old, new):
        db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA wal_autocheckpoint=0;
            CREATE TABLE blob(hash BLOB PRIMARY KEY, location BLOB, size INTEGER) STRICT;
            CREATE TABLE extent(input TEXT, pos INTEGER, data ANY,
                                PRIMARY KEY(input, pos)) STRICT, WITHOUT ROWID;
            CREATE TABLE nullable(id TEXT PRIMARY KEY, body TEXT);
            INSERT INTO blob VALUES(x'ff', NULL, 1), (x'00', x'01', 2);
            INSERT INTO extent VALUES('a', 2, '42'), ('a', 1, x'00');
            PRAGMA wal_checkpoint(TRUNCATE);
        """)
    new.execute("INSERT INTO blob VALUES(x'01', x'02', 3)")
    assert not losses(before, after)
    new.execute("UPDATE blob SET rowid = rowid + 10")
    assert not losses(before, after)
    new.execute("UPDATE blob SET location=x'00', size=4 WHERE hash=x'ff'")
    new.execute("UPDATE extent SET data=42 WHERE pos=2")
    old.execute("INSERT INTO extent VALUES('b', 1, NULL)")
    for db in (old, new):
        db.execute("INSERT INTO nullable VALUES(NULL, 'same')")
    assert before.read_bytes() == after.read_bytes()
    assert sorted(losses(before, after)) == [
        "inputs.db: 1 changed values of blob.location",
        "inputs.db: 1 changed values of blob.size",
        "inputs.db: 1 changed values of extent.data",
        "inputs.db: 1 rows of extent",
        "inputs.db: 1 rows of nullable",
    ]
    old.close()
    new.close()
