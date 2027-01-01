"""Two restarts, bounded by default. Only an explicit audit invokes dev verify."""

import os
import shutil
import sqlite3
import subprocess as sp
import sys
import tempfile
from pathlib import Path

RELEASE = f"""#!{sys.executable}
import json, signal, sys, time, sqlite3
from pathlib import Path
home = Path(sys.argv[2])
starts, up = home / "starts", home / "up"
n = int(starts.read_text()) if starts.exists() else 0
if sys.argv[3] == "daemon":
    n += 1
    starts.write_text(str(n))
    if n == 2 and {{fault}} == "crash":
        sys.exit(3)
    if n == 1 and {{fault}} == "rewrite":
        with sqlite3.connect(home / "archive/inputs.db") as db:
            db.execute("UPDATE revision SET number=9")
    if n == 2 and {{fault}} == "damage":
        (home / "archive/segments/a").write_bytes(b"corrupted")
    signal.signal(signal.SIGTERM, lambda *_: (up.unlink(), sys.exit(0)))
    up.touch()
    while True: time.sleep(0.05)
elif sys.argv[3:5] == ["dev", "verify"]:
    (home / "audited").touch()
    if "--help" in sys.argv:
        sys.exit(2 if {{fault}} == "old" else 0)
    assert not up.exists() and Path(sys.argv[5]) == home
    assert sys.argv[6] == "--against" and "--json" in sys.argv
    before = Path(sys.argv[7]) / "archive"
    assert (before / "synthetic.db-wal").read_bytes() == b"committed"
    assert not (before / "synthetic.db-shm").exists()
    (home / f"checked-{{{{n}}}}").touch()
    if {{fault}} == "slow": time.sleep(2)
    if {{fault}} == "empty":
        print('{{{{}}}}')
        sys.exit(0)
    if {{fault}} == "refused": sys.exit(5)
    print(json.dumps(dict(recovery=dict(complete=n != {{fault}}), problems=[])))
elif not up.exists():
    sys.exit(1)
else:
    print(json.dumps(dict(outcome="ok")))
"""
CASES = [
    (None, None),
    ("slow", None),
    ("old", "need Polylogue with dev verify"),
    ("empty", "need Polylogue with dev verify"),
    ("refused", "verification ended with 5"),
    (1, "first start: incomplete archive"),
    (2, "second start: incomplete archive"),
    ("crash", "second start: the daemon ended with 3"),
]

for fault, refusal, audit in [
    *((fault, refusal, True) for fault, refusal in CASES),
    ("old", None, False),
    ("rewrite", "missing sampled record", False),
    ("damage", "changed sampled bytes", False),
    ("crash", "second start: the daemon ended with 3", False),
]:
    with tempfile.TemporaryDirectory() as directory:
        lab = Path(directory)
        home = lab / "data/polylogue"
        (home / "archive").mkdir(parents=True)
        for suffix in ("", "-wal", "-shm"):
            (home / f"archive/synthetic.db{suffix}").write_bytes(b"committed")
        archive = home / "archive"
        (archive / "archive.json").write_text(
            '{"archive_id":"fixture","files":["inputs","authored","queries","vectors"]}'
        )
        (archive / "segments").mkdir()
        (archive / "segments/a").write_bytes(b"committed")
        for dbname in ("inputs", "authored", "queries", "vectors"):
            with sqlite3.connect(archive / (dbname + ".db")) as db:
                db.executescript("""
                    CREATE TABLE meta(key PRIMARY KEY, value);
                    INSERT INTO meta VALUES('archive_id','fixture'), ('commit_number','1');
                    CREATE TABLE commit_identity(commit_number PRIMARY KEY,identity);
                    INSERT INTO commit_identity VALUES(1,'original');
                    CREATE TABLE revision(input,number,PRIMARY KEY(input,number));
                    INSERT INTO revision VALUES('first',1);
                    CREATE TABLE blob(hash PRIMARY KEY);
                    CREATE TABLE annotation(id PRIMARY KEY);
                    CREATE TABLE query(hash PRIMARY KEY);
                    CREATE TABLE vector(id PRIMARY KEY);
                    CREATE TABLE segment_file(name PRIMARY KEY,committed_length);
                    INSERT INTO segment_file VALUES('segments/a',9);
                """)
        release = lab / "polylogue"
        release.write_text(RELEASE.format(fault=repr(fault)))
        release.chmod(0o755)
        # The builder's filesystem need not support reflinks.
        (lab / "bin").mkdir()
        copy = lab / "bin/cp"
        copy.write_text(f'#!/bin/sh\nshift\nexec {shutil.which("cp")} "$@"\n')
        copy.chmod(0o755)
        command = [sys.executable, sys.argv[1], release]
        command.append("1")
        if audit:
            command.extend(["--full-audit", "5"])
        result = sp.run(
            command,
            env={
                **os.environ,
                "LAB_STATE": directory,
                "PATH": f"{lab / 'bin'}:{os.environ['PATH']}",
            },
            capture_output=True,
            text=True,
        )
        assert (home / "audited").exists() == audit, result
        if refusal is None:
            assert result.returncode == 0, result
            assert (home / "checked-1").exists() == audit
            assert (home / "checked-2").exists() == audit
            assert (home / "starts").read_text() == "2"
        else:
            assert result.returncode != 0 and refusal in result.stderr, (fault, result)
