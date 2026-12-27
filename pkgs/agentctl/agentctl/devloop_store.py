"""The private timing index: its tables and the only writes into them."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime

if __package__:
    from . import devloop_adoption as adoption
else:
    import devloop_adoption as adoption

SCHEMA = (
    """
pragma journal_mode=wal;
CREATE TABLE IF NOT EXISTS sources(path TEXT PRIMARY KEY,identity TEXT,offset INTEGER,bytes INTEGER);
CREATE TABLE IF NOT EXISTS gaps(path TEXT,position INTEGER,error TEXT,PRIMARY KEY(path,position));
CREATE TABLE IF NOT EXISTS runs(
 id TEXT PRIMARY KEY,source TEXT NOT NULL,project TEXT,operation TEXT,status TEXT,
 started REAL,seconds REAL,job TEXT,attempt INTEGER,task INTEGER,session TEXT,
 revision TEXT,queue_s REAL,admission_s REAL,pool TEXT,context TEXT,origin TEXT);
CREATE TABLE IF NOT EXISTS archive_jobs(
 job TEXT,project TEXT,origin TEXT,PRIMARY KEY(job,origin));
CREATE TABLE IF NOT EXISTS diagnostics(
 run TEXT, signature TEXT, level TEXT, code TEXT, package TEXT, file TEXT, line INTEGER,
 message TEXT, occurrences INTEGER, PRIMARY KEY(run,signature));
CREATE TABLE IF NOT EXISTS eta_samples(
 run TEXT, position INTEGER, phase TEXT, seconds REAL, sampled REAL, PRIMARY KEY(run,position));
CREATE INDEX IF NOT EXISTS cohorts ON runs(project,source,operation,started);
CREATE INDEX IF NOT EXISTS tasks ON runs(task);
CREATE INDEX IF NOT EXISTS jobs ON runs(job,attempt);
CREATE INDEX IF NOT EXISTS chronology ON runs(source,started);
CREATE TABLE IF NOT EXISTS units(
 run TEXT,position INTEGER,crate TEXT,target TEXT,seconds REAL,sections TEXT,
 PRIMARY KEY(run,position));
CREATE TABLE IF NOT EXISTS metrics(
 run TEXT,name TEXT,value REAL,unit TEXT,position INTEGER,PRIMARY KEY(run,name,position));
CREATE VIEW IF NOT EXISTS history AS
 SELECT *,datetime(started,'unixepoch') AS utc,json_extract(context,'$.measurement_role') AS isolation
 FROM runs;
CREATE VIEW IF NOT EXISTS coverage AS
 SELECT project,source,status,count(*) AS n,count(seconds) AS timed,
 datetime(min(started),'unixepoch') AS first,datetime(max(started),'unixepoch') AS last
 FROM runs GROUP BY project,source,status;
"""
    + adoption.SCHEMA
)


def stamp(value):
    if value is None or isinstance(value, (int, float)):
        return value
    return datetime.fromisoformat(value).timestamp()


def key(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("pragma query_only=on")
    db.execute("pragma trusted_schema=off")
    return db


def put(db, ident, source, project, operation, status, origin, **fields):
    if project == "polylogue-sinex-common":
        project = "polylogue_sinex_common"
    if "context" in fields:
        fields["context"] = json.dumps(fields["context"], sort_keys=True)
    fields.update(
        id=ident,
        source=source,
        project=project,
        operation=operation,
        status=status,
        origin=str(origin),
    )
    names = ",".join(fields)
    updates = ",".join(
        f"{k}=coalesce(excluded.{k},runs.{k})" for k in fields if k != "id"
    )
    db.execute(
        f"insert into runs({names}) values({','.join('?' * len(fields))}) on conflict(id) do update set {updates}",
        tuple(fields.values()),
    )
    return ident


def metric(db, ident, name, value, unit="s", position=0):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        db.execute(
            "replace into metrics values(?,?,?,?,?)",
            (ident, name, value, unit, position),
        )


def lines(db, path, visit, version=""):
    """Advance only past complete records, atomically with their facts."""
    with path.open("rb") as f:
        st = os.fstat(f.fileno())
        identity = f"{version}{st.st_dev}/{st.st_ino}"
        old = db.execute(
            "select offset from sources where path=? and identity=?",
            (str(path), identity),
        ).fetchone()
        if old and old[0] <= st.st_size:
            f.seek(old[0])
        else:
            db.execute("delete from gaps where path=?", (str(path),))
        while True:
            at = f.tell()
            line = f.readline()
            if not line.endswith(b"\n"):
                break
            db.execute("savepoint record")
            try:
                doc = json.loads(line)
                if not isinstance(doc, dict):
                    raise ValueError("expected object")
                visit(doc)
            except (
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                OverflowError,
            ) as error:
                db.execute("rollback to record")
                db.execute(
                    "replace into gaps values(?,?,?)",
                    (str(path), at, type(error).__name__),
                )
            db.execute("release record")
        db.execute(
            "replace into sources values(?,?,?,?)",
            (str(path), identity, at, st.st_size),
        )
