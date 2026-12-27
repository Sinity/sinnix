"""Private, rebuildable timing index over owner records. Requires Python 3.14."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import closing, redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path

from compression import zstd

if __package__:
    from . import devloop_adoption as adoption
    from . import devloop_analysis as analysis
else:
    import devloop_adoption as adoption
    import devloop_analysis as analysis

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


def window(db, path, row):
    """Cumulative counters from the peer's capture windows. A sample is not a run duration."""
    ident = put(
        db,
        "window:" + key([row["revision"], row["pid"], row["timestamp"]]),
        "window",
        "polylogue",
        "capture",
        "caught-up" if row["caught_up"] else "behind",
        path,
        started=stamp(row["timestamp"]),
        revision=row["revision"],
        context={"pid": row["pid"], "uptime": row["uptime"]},
    )
    for group in ("process", "writer", "file_capture"):
        for name, value in row.get(group, {}).items():
            unit = (
                "bytes"
                if "bytes" in name
                else "s"
                if name.endswith("_seconds")
                else "count"
            )
            metric(db, ident, group + "." + name, value, unit)
    for name in (
        "inputs_changed",
        "inputs_seen",
        "messages_written",
        "bytes_read",
        "bytes_stored",
    ):
        metric(db, ident, name, row.get(name), "bytes" if "bytes" in name else "count")
    sinex = row.get("sinex") or {}
    if str(sinex.get("memory.current")).isdecimal():
        metric(db, ident, "sinex.memory.current", int(sinex["memory.current"]), "bytes")
    for name, value in re.findall(
        r"^(\w+_usec) (\d+)$", sinex.get("cpu.stat", ""), re.M
    ):
        metric(db, ident, "sinex." + name, int(value), "us")


def record_line(db, path, row):
    if path.name == "windows.jsonl":
        window(db, path, row)
    elif "metric" in row:
        observe(db, path, row)
    elif any(k in row for k in ("event", "run_id", "verify_run_id", "duration_ms")):
        legacy(db, path, row)
    else:
        raise ValueError("unknown record")


def legacy(db, path, row):
    if "event" in row:
        ident = put(
            db,
            "wrapper:"
            + key(
                [
                    row["event"],
                    row["started_at"],
                    row["command"],
                    row.get("duration_ms"),
                ]
            ),
            "wrapper",
            "sinex",
            row.get("command"),
            row.get("status"),
            path,
            started=stamp(row.get("started_at")),
            seconds=row["duration_ms"] / 1000
            if row.get("duration_ms") is not None
            else None,
            context=row.get("rebuild_trigger"),
        )
        for name, value in (row.get("stage_durations_ms") or {}).items():
            metric(db, ident, name, value, "ms")
        return
    rid = row.get("run_id") or row.get("verify_run_id") or key(row)
    status = (
        row.get("semantic_status")
        or row.get("status")
        or (
            "passed"
            if row.get("exit_code") == 0
            else "failed"
            if row.get("exit_code") is not None
            else None
        )
    )
    seconds = row.get("duration_s", row.get("total_duration_s"))
    task = "duration_ms" in row
    if task and row.get("duration_ms") is not None:
        seconds = row["duration_ms"] / 1000
    # The durable receipt deliberately omits checkout paths. A local summary
    # with the same run ID may supply one, regardless of import order.
    previous = db.execute(
        "select context from runs where id=?",
        ("verify:" + rid,),
    ).fetchone()
    known = json.loads(previous[0] or "{}") if previous else {}
    checkout = row.get("checkout_root") or row.get("cwd") or known.get("checkout")
    ident = put(
        db,
        "verify:" + rid,
        "verify",
        "polylogue",
        row.get("tier")
        or row.get("command")
        or (row.get("selection") or {}).get("selection_mode"),
        status,
        path,
        seconds=seconds,
        started=stamp(row.get("started_at")),
        job=(row.get("agentctl") or {}).get("job_id")
        or row.get("agentctl_job_id")
        or row.get("job_id"),
        revision=row.get("source_revision") or row.get("git_head"),
        context=known
        | {
            k: row[k]
            for k in (
                "timestamp",
                "diagnosis",
                "git_dirty",
                "selection",
                "exit_code",
                "pytest_count",
                "verification_scope",
            )
            if k in row
        }
        | {"checkout": checkout},
    )
    for n, step in enumerate(row.get("steps") or []):
        metric(db, ident, step["name"], step.get("duration_s"), position=n)


def devkit(db, path):
    with closing(readonly(path)) as src:
        src.execute("begin")
        high = db.execute(
            "select offset from sources where identity='devkit2' and path=?",
            (str(path),),
        ).fetchone()
        last = high[0] if high else 0
        pending = [
            int(r[0].split(":")[1])
            for r in db.execute(
                "select id from runs where source='devkit' and status='running'"
            )
        ]
        tables = {
            r[0]
            for r in src.execute("select name from sqlite_master where type='table'")
        }
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        for r in src.execute(
            "select * from runs where id>? or id in (select value from json_each(?)) order by id",
            (last, json.dumps(pending)),
        ):
            last = max(last, r["id"])
            status = r["status"]
            if status == "running":
                try:
                    ticks = int(
                        Path(f"/proc/{r['pid']}/stat")
                        .read_text()
                        .rsplit(")", 1)[1]
                        .split()[19]
                    )
                    if r["boot_id"] not in (None, boot) or r["process_start"] not in (
                        None,
                        ticks,
                    ):
                        status = "interrupted"
                except FileNotFoundError:
                    status = "interrupted"
            ident = put(
                db,
                f"devkit:{r['id']}",
                "devkit",
                r["project"],
                r["command"],
                status,
                path,
                started=r["started_ms"] / 1000,
                seconds=None if r["duration_ms"] is None else r["duration_ms"] / 1000,
                job=r["job_id"],
                revision=r["head"],
                context={
                    k: r[k]
                    for k in (
                        "dirty",
                        "git_tree",
                        "args",
                        "toolchain",
                        "checkout",
                        "failure",
                        "observation_error",
                    )
                    if k in r.keys()
                },
            )
            analysis.devkit_details(db, src, tables, r["id"], ident)
            for s in src.execute("select * from stages where run=?", (r["id"],)):
                metric(
                    db,
                    ident,
                    s["name"],
                    s["duration_ms"] / 1000,
                    position=s["position"],
                )
        db.execute(
            "replace into sources values(?,?,?,?)", (str(path), "devkit2", last, None)
        )


def old_sinex(db, path):
    # Frozen checkout databases may contain their entire schema in the WAL.
    with tempfile.TemporaryDirectory() as tmp:
        wal = Path(str(path) + "-wal")
        if wal.exists() and wal.stat().st_size:
            target = Path(tmp) / path.name
            shutil.copyfile(path, target)
            shutil.copyfile(wal, str(target) + "-wal")
            database = readonly(target)
        else:
            database = sqlite3.connect(path.as_uri() + "?immutable=1", uri=True)
            database.row_factory = sqlite3.Row
        with closing(database) as src:
            src.execute("pragma trusted_schema=off")
            tables = {
                r[0]
                for r in src.execute(
                    "select name from sqlite_master where type='table'"
                )
            }
            jobs = (
                dict(
                    src.execute(
                        "select invocation_id,job_id from invocation_agentctl_provenance"
                    )
                )
                if "invocation_agentctl_provenance" in tables
                else {}
            )
            ids = {}
            for r in src.execute("select * from invocations"):
                ident = "xtask:" + key(
                    [r["started_at"], r["cwd"], r["command"], r["args_json"]]
                )
                prior = db.execute(
                    "select origin,status from runs where id=?", (ident,)
                ).fetchone()
                if (
                    prior
                    and prior[0] != str(path)
                    and not (prior[1] == "running" and r["status"] != "running")
                ):
                    continue
                ids[r["id"]] = put(
                    db,
                    ident,
                    "xtask",
                    "sinex",
                    r["command"],
                    r["status"],
                    path,
                    started=stamp(r["started_at"]),
                    seconds=r["duration_secs"],
                    revision=r["git_commit"],
                    job=jobs.get(r["id"]),
                    context={
                        k: r[k]
                        for k in r.keys()
                        if k not in ("output", "stdout_content", "stderr_content")
                        and r[k] is not None
                    },
                )
            analysis.legacy_details(db, src, tables, ids)
            for t in src.execute(
                "select invocation_id,stage_name,duration_secs,id from stage_timings not indexed"
            ):
                if t[0] in ids:
                    metric(db, ids[t[0]], t[1], t[2], position=t[3])
            for t in src.execute(
                "select invocation_id,package,test_name,status,duration_secs,attempt from test_results not indexed"
            ):
                if t[0] in ids:
                    metric(
                        db,
                        ids[t[0]],
                        "test:" + t[1] + ":" + t[2] + ":" + t[3],
                        t[4],
                        position=t[5],
                    )
            if "wrapper_events" in tables:
                for r in src.execute("select * from wrapper_events"):
                    legacy(
                        db,
                        path,
                        {
                            "event": r["event"],
                            "started_at": r["started_at"],
                            "status": r["status"],
                            "command": r["command"],
                            "duration_ms": None
                            if r["duration_secs"] is None
                            else round(r["duration_secs"] * 1000),
                            "rebuild_trigger": {"reason": r["rebuild_reason"]},
                            "stage_durations_ms": json.loads(
                                r["stage_durations_json"] or "{}"
                            ),
                        },
                    )


def gate(db, ident, log):
    """Count only visible Cargo activity, separately on each side of bootstrap."""
    phase = "bootstrap"
    selection = "unobserved"
    counts = {}
    with log.open("rb") as lines:
        for raw in lines:
            msg = raw.decode(errors="replace").strip()
            if m := re.match(r"gate: selected (\d+) registry units", msg):
                selection = "registry"
                metric(db, ident, "registry units selected", int(m[1]), "units")
            elif m := re.match(r"gate: saved (\d+) dependency units", msg):
                metric(db, ident, "dependency units saved", int(m[1]), "units")
            elif msg == "gate: restored dependency units":
                if selection == "unobserved":
                    selection = "full"
            elif msg.startswith("gate: dependency cache unavailable"):
                selection = "unavailable"
            elif msg.startswith("Finished `dev` profile"):
                if phase == "bootstrap" and (
                    m := re.search(r" in (?:(\d+)m )?([\d.]+)s$", msg)
                ):
                    metric(db, ident, "bootstrap", 60 * int(m[1] or 0) + float(m[2]))
                phase = "xtask"
            elif m := re.match(r"(Compiling|Checking) (\S+) v\S+(?: \((.*)\))?$", msg):
                location = m[3] or ""
                where = (
                    "git"
                    if location.startswith(("https://", "git+", "ssh://"))
                    else "path"
                    if location.startswith("/")
                    else "other"
                )
                label = f"{phase} {m[1]} {where}"
                counts[label] = counts.get(label, 0) + 1
    metric(db, ident, "seed " + selection, 1, "observation")
    for name, value in counts.items():
        metric(db, ident, name, value, "units")


def flight(db, path, events):
    for e in events:
        if e.get("cat") != "request" or e.get("ph") != "X":
            continue
        args = e["args"]
        # Trace clocks are relative, not UTC timestamps.
        ident = put(
            db,
            "flight:" + key(e),
            "flight",
            "polylogue",
            e["name"],
            args.get("outcome"),
            path,
            seconds=e["dur"] / 1e6,
            context={"request": args["id"], "ts": e["ts"]},
        )
        for name, val in args.items():
            if name.endswith("_us"):
                metric(db, ident, name, val, "us")
        metric(db, ident, "sqlite_steps", args.get("sqlite_steps"), "steps")
        for name, val in (args.get("stages_us") or {}).items():
            metric(db, ident, "stage " + name, val, "us")


# The retired publication project launched commands in the Sinex history.
JOB_PROJECTS = (
    "sinex",
    "polylogue",
    "polylogue_sinex_common",
    "sinnix",
    "sinex_linearization_delivery",
)


def agent(db, root, row, archive=None):
    if archive:
        launch = row.get("launch") or {}
        project = launch.get("project_id")
        attempts = row.get("attempts", [])
    else:
        if (
            row.get("kind") == "declared-operation"
            and row.get("completed_at")
            and row.get("job_id")
        ):
            job = row["job_id"]
            if (
                row.get("project") in JOB_PROJECTS
                and not db.execute(
                    "select 1 from runs indexed by jobs where job=? and source='agent' and attempt is not null",
                    (job,),
                ).fetchone()
            ):
                put(
                    db,
                    "job:" + job + ":terminal",
                    "agent",
                    row["project"],
                    row.get("operation"),
                    row.get("phase"),
                    root / "events.jsonl",
                    job=job,
                    context={"completed_at": row["completed_at"]},
                )
            else:
                db.execute(
                    "update runs set status=coalesce(status,?) where id=?",
                    (row.get("phase"), "job:" + job + ":1"),
                )
            return
        if row.get("kind") != "queue-task" or row.get("phase") not in (
            "started",
            "finished",
        ):
            return
        launch = row
        project = row.get("project")
        attempts = [row]
    if project not in JOB_PROJECTS:
        return
    job = row["job_id"]
    if not re.fullmatch(r"[A-Za-z0-9._-]+", job):
        raise ValueError("job")
    if attempts:
        db.execute("delete from runs where id=?", ("job:" + job + ":terminal",))
    for item in attempts:
        n = int(item.get("attempt", 1))
        ident = f"job:{job}:{n}"
        path = root / "jobs" / f"{job}.attempts" / str(n)
        if not archive and row["phase"] == "finished":
            started = db.execute(
                "select started from runs where id=?", (ident,)
            ).fetchone()
            if started and started[0] and row.get("emitted_at"):
                delta = stamp(row["emitted_at"]) - started[0]
                if delta >= 0:
                    metric(db, ident, "event interval", delta)
        if archive:
            raw = item.get("outcome_raw")
            if (
                raw
                and item.get("outcome_sha256")
                and hashlib.sha256(raw.encode()).hexdigest() != item["outcome_sha256"]
            ):
                raise ValueError("archive digest")
            outcome = (
                json.loads(item["outcome_raw"])
                if item.get("outcome_raw")
                else item.get("outcome", {})
            )
            start = stamp((item.get("started") or {}).get("started_at"))
            if (
                start is not None
                and item.get("outcome_mtime") is not None
                and item["outcome_mtime"] >= start
            ):
                metric(
                    db, ident, "allocation to receipt", item["outcome_mtime"] - start
                )
        else:
            if row["phase"] == "started":
                # A retained receipt is the stable locator after native cleanup.
                if db.execute(
                    "select 1 from runs where id=? and context is not null", (ident,)
                ).fetchone():
                    db.execute(
                        "update runs set started=coalesce(started,?),task=coalesce(task,?) where id=?",
                        (stamp(row.get("emitted_at")), row.get("task_id"), ident),
                    )
                    continue
                put(
                    db,
                    ident,
                    "agent",
                    project,
                    row.get("operation"),
                    None,
                    path,
                    started=stamp(row.get("emitted_at")),
                    task=row.get("task_id"),
                    job=job,
                    attempt=n,
                )
                continue
            outcome = {}
            start = None
            file = path / "output.outcome"
            if file.is_file():
                raw = file.read_bytes()
                if (
                    row.get("outcome_ref")
                    and hashlib.sha256(raw).hexdigest() != row["outcome_ref"]["sha256"]
                ):
                    raise ValueError("digest")
                outcome = json.loads(raw)
                if (path / "attempt.json").is_file():
                    start = stamp(
                        json.loads((path / "attempt.json").read_bytes())["started_at"]
                    )
            elif db.execute(
                "select 1 from runs where id=? and context is not null", (ident,)
            ).fetchone():
                db.execute(
                    "update runs set task=coalesce(task,?) where id=?",
                    (row.get("task_id"), ident),
                )
                continue
        admission = outcome.get("admission_seconds")
        queued = stamp(launch.get("enqueued_at"))
        git = (outcome.get("execution_receipt") or {}).get("start") or {}
        context = {
            k: outcome[k]
            for k in (
                "measurement_role",
                "host_stall_usec",
                "exit_code",
                "reason",
                "systemd_result",
                "execution_receipt",
            )
            if k in outcome
        }
        revision = git.get("head")
        if not archive and launch.get("operation") == "gate_check":
            result = path / "output.result"
            if result.is_file() and result.stat().st_size:
                try:
                    revision = json.loads(result.read_bytes()).get("commit")
                except ValueError:
                    pass
        status = (
            outcome.get("outcome")
            if archive
            else outcome.get("outcome") or row.get("outcome")
        )
        put(
            db,
            ident,
            "agent",
            project,
            launch.get("operation"),
            status,
            archive or path,
            started=start + admission
            if start is not None and admission is not None
            else None,
            job=job,
            attempt=n,
            task=launch.get("queue_task_id") or row.get("task_id"),
            session=(launch.get("caller") or {}).get("session"),
            revision=revision,
            seconds=outcome.get("duration_seconds"),
            pool=launch.get("pool"),
            context=context,
            admission_s=admission,
            queue_s=start - queued if n == 1 and start and queued else None,
        )
        for name, unit in [
            ("exclusion_seconds", "s"),
            ("preparation_seconds", "s"),
            ("cpu_usage_nsec", "ns"),
            ("memory_peak_mib", "MiB"),
            ("io_read_bytes", "bytes"),
            ("io_write_bytes", "bytes"),
        ]:
            metric(db, ident, name, outcome.get(name), unit)
        if not archive and (path / "output.log").is_file():
            with (path / "output.log").open("rb") as f:
                f.seek(max(0, os.fstat(f.fileno()).st_size - 16384))
                tail = f.read().decode(errors="replace")
            for pos, m in enumerate(
                re.finditer(
                    r"compiler cache .*?: (\d+) hits, (\d+) misses, (\d+) not cacheable",
                    tail,
                )
            ):
                for label, v in zip(
                    ("hits", "misses", "uncacheable"), m.groups(), strict=True
                ):
                    metric(db, ident, "shared cache " + label, int(v), "requests", pos)
            for pos, m in enumerate(
                re.finditer(
                    r"gate: checkout and seed ([\d.]+)s, locked shell and cargo run ([\d.]+)s, identity and seed publication ([\d.]+)s",
                    tail,
                )
            ):
                for label, v in zip(
                    ("checkout and seed", "shell and cargo", "seed publication"),
                    m.groups(),
                    strict=True,
                ):
                    metric(db, ident, label, float(v), position=pos)


def observe(db, path, row):
    ident = "observation:" + key(
        [
            row["project"],
            row["run_id"],
            row["family"],
            row["input"],
            row["cache"],
            row["revision"],
        ]
    )
    put(
        db,
        ident,
        "observation",
        row["project"],
        row["family"],
        row.get("status"),
        path,
        started=stamp(row["timestamp"]),
        revision=row["revision"],
        job=row.get("job_id"),
        context={k: v for k, v in row.items() if k not in ("metric", "value", "unit")},
    )
    metric(db, ident, row["metric"], row["value"], row["unit"], row.get("position", 0))


def bench(db, path, row):
    if str(row.get("schema", "")).startswith("polylogue-bench-result/"):
        vals = row["figures"]
        ident = put(
            db,
            "bench:polylogue:" + row["run"],
            "bench",
            "polylogue",
            row["workload"],
            row["outcome"],
            path,
            seconds=(vals.get("wall_seconds") or {}).get("value"),
            context={
                k: row.get(k)
                for k in ("conditions", "sample", "quiet", "binary", "finished_unix")
            },
        )
        for name, m in vals.items():
            metric(
                db, ident, name, m["value"], "s" if name.endswith("_seconds") else name
            )
    elif "harness_started_unix_s" in row:
        env = path.with_name("environment.json")
        info = json.loads(env.read_bytes()) if env.exists() else {}
        ident = put(
            db,
            "bench:sinex:" + key([row["harness_started_unix_s"], row["workload"]]),
            "bench",
            "sinex",
            row["workload"],
            "complete" if row["complete"] else "incomplete",
            path,
            started=row["harness_started_unix_s"],
            seconds=row.get("wall_s"),
            job=info.get("job_id"),
            revision=info.get("head"),
            context={
                k: row.get(k)
                for k in (
                    "events",
                    "memory_max",
                    "build",
                    "batch_limits",
                    "source_totals",
                    "postgres_overrides",
                )
            },
        )
        for name, value in row.items():
            metric(
                db,
                ident,
                name,
                value,
                "s" if name.endswith("_s") and not name.endswith("_per_s") else name,
            )


def refresh(db, paths):
    db.executescript(SCHEMA)
    db.execute("begin immediate")
    for path in paths:
        path = path.resolve(strict=True)
        if path.name == "runs.db":
            devkit(db, path)
        elif path.name == "receipts.jsonl":
            lines(db, path, lambda r: adoption.ingest_receipt(db, r))
        elif path.name == "events.jsonl":
            lines(
                db,
                path,
                lambda r, path=path: agent(db, path.parent, r),
                version="jobs2/",
            )
        elif path.parent.name == "history" and re.fullmatch(
            r"\d{4}-\d{2}.jsonl", path.name
        ):
            lines(
                db,
                path,
                lambda r, path=path: agent(db, path.parent.parent, r, path),
                version="jobs2/",
            )
        elif path.name.endswith(".jsonl"):
            lines(
                db,
                path,
                lambda r, path=path: record_line(db, path, r),
                version="verification2/"
                if path.name.startswith(
                    ("verify-history", "history.", "evidence.", "task-history")
                )
                else "",
            )
        else:
            st = path.stat()
            wal = Path(str(path) + "-wal")
            identity = f"{st.st_ino}/{st.st_mtime_ns}/{wal.stat().st_mtime_ns if wal.exists() else 0}"
            if path.name.endswith("xtask-history.db"):
                identity = "legacy2/" + identity
            if db.execute(
                "select 1 from sources where path=? and identity=?",
                (str(path), identity),
            ).fetchone():
                continue
            if path.name.endswith("xtask-history.db"):
                old_sinex(db, path)
            elif path.suffix == ".sqlite" and path.parent.parent.name == "archive":
                # Only scan the covering primary-key index. Never decompress
                # environment, stdout, result or log members.
                with closing(readonly(path)) as archive:
                    db.execute("delete from archive_jobs where origin=?", (str(path),))
                    db.executemany(
                        "insert into archive_jobs values(?,?,?)",
                        (
                            (j[0], path.parent.name, str(path))
                            for j in archive.execute(
                                "select distinct job_id from members"
                            )
                        ),
                    )
            elif path.name == "latency.json":
                for item in json.loads(path.read_bytes()):
                    ident = put(
                        db,
                        "latency:" + key(item),
                        "latency",
                        "polylogue",
                        item["operation"],
                        item["outcome"],
                        path,
                    )
                    for n, count in enumerate(item["buckets"]):
                        metric(db, ident, "log2 microseconds", count, "requests", n)
            elif path.name == "perfetto.json":
                flight(db, path, json.loads(path.read_bytes())["traceEvents"])
            elif path.name == "trace.json":
                record = json.loads(path.read_bytes())
                ident = put(
                    db,
                    "trace:" + record["id"],
                    "trace",
                    record["project"],
                    record["operation"],
                    record["status"],
                    path,
                    seconds=record.get("seconds"),
                    started=record["started"],
                    job=record.get("job"),
                    revision=record.get("revision"),
                    context={k: v for k, v in record.items() if k != "report"},
                )
                if record.get("report"):
                    ingest_units(db, ident, record["report"])
                for n, link in enumerate(record.get("linkers", [])):
                    metric(
                        db,
                        ident,
                        "sampled linker span",
                        link["last"] - link["first"],
                        "s",
                        n,
                    )
            elif path.suffix == ".html":
                cargo(db, path)
            elif path.suffix == ".json":
                bench(db, path, json.loads(path.read_bytes()))
            else:
                raise ValueError(f"unknown source {path}")
            db.execute(
                "replace into sources values(?,?,?,?)",
                (str(path), identity, st.st_size, st.st_size),
            )
    for (
        ident,
        origin,
    ) in db.execute("""select id,origin from runs where source='agent' and operation='gate_check'
        and status is not null and not exists(select 1 from metrics where run=runs.id and name glob 'seed *' and unit='observation')"""):
        log = Path(origin) / "output.log"
        if log.is_file():
            gate(db, ident, log)
    db.commit()


def tests(path, run):
    with closing(readonly(path)) as src:
        for t in src.execute(
            "select b.binary,n.name,r.status,r.duration_ms from test_results r join test_names n on r.name=n.id join test_binaries b on r.binary=b.id where r.run=?",
            (run,),
        ):
            yield dict(t)
        frame = src.execute(
            "select tests from test_sets where run=?", (run,)
        ).fetchone()
        if not frame:
            return
        binaries = dict(src.execute("select id,binary from test_binaries"))
        names = dict(src.execute("select id,name from test_names"))
        data = iter(zstd.decompress(frame[0]))

        def number(byte):
            n = 0
            for shift in range(0, 70, 7):
                n |= (byte & 127) << shift
                if byte < 128:
                    return n
                byte = next(data)
            raise ValueError("invalid test ID")

        b = n = 0
        for first in data:
            delta = number(first)
            b += delta
            n = (0 if delta else n) + number(next(data))
            status = next(data)
            duration = number(next(data))
            if status != 2:
                yield {
                    "binary": binaries[b],
                    "name": names[n],
                    "status": ("passed", "ignored")[status],
                    "duration_ms": duration,
                }


def report(path):
    html = path.read_text()
    fields = dict(re.findall(r"<td>([^<>]+):</td><td>([^<>]*)", html))
    units, _ = json.JSONDecoder().raw_decode(html.split("const UNIT_DATA = ", 1)[1])
    return {"fields": fields, "units": units}


def ingest_units(db, ident, record):
    for name in ("Fresh units", "Dirty units"):
        if name in record["fields"]:
            metric(db, ident, name, int(record["fields"][name]), "units")
    for u in record["units"]:
        db.execute(
            "replace into units values(?,?,?,?,?,?)",
            (
                ident,
                u["i"],
                u["name"],
                u["target"],
                u["duration"],
                json.dumps(u.get("sections")),
            ),
        )


def cargo(db, path):
    record = report(path)
    fields = record["fields"]
    ident = put(
        db,
        "cargo:" + key(record),
        "cargo",
        fields["Targets"].split()[0],
        fields["Profile"],
        None,
        path,
        started=stamp(fields["Build start"]),
        seconds=float(fields["Total time"].split("s")[0]),
        context=fields,
    )
    ingest_units(db, ident, record)


def sample_linkers(pid, seen):
    # Walk only this Cargo process's children. rustc can spawn a linker
    # from a worker thread. Never collect unrelated command lines.
    stack = [(pid, None)]
    while stack:
        child, crate = stack.pop()
        root = Path("/proc") / str(child)
        try:
            comm = (root / "comm").read_text().strip()
            if comm == "rustc":
                args = (root / "cmdline").read_bytes().split(b"\0")
                if b"--crate-name" in args:
                    crate = args[args.index(b"--crate-name") + 1].decode(
                        errors="replace"
                    )
            if comm.strip(".").split("-wrapped")[0] in (
                "ld",
                "ld.lld",
                "rust-lld",
                "ld.bfd",
                "ld.gold",
                "ld.mold",
                "mold",
                "lld",
            ):
                now = time.monotonic()
                seen.setdefault(child, {"first": now, "crate": crate, "linker": comm})[
                    "last"
                ] = now
                continue
            for thread in (root / "task").iterdir():
                try:
                    stack.extend(
                        (int(i), crate)
                        for i in (thread / "children").read_text().split()
                    )
                except OSError:
                    pass
        except OSError:
            pass


def trace_cargo(state, project, command):
    import threading

    if not command or command[0] not in ("build", "check", "test", "bench", "run"):
        raise ValueError("expected build, check, test, bench or run")
    rid = uuid.uuid4().hex
    directory = state / "devloop/traces" / rid
    directory.mkdir(mode=0o700, parents=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True)
    record = {
        "id": rid,
        "project": project,
        "operation": command[0],
        "job": os.getenv("DEVKIT_JOB_ID"),
        "revision": head.stdout.strip() or None,
        "status": "unfinished",
        "started": time.time(),
        "args": command[1 : command.index("--") if "--" in command else len(command)],
        "dirty": [],
    }

    def save():
        temp = directory / "trace.tmp"
        temp.write_text(json.dumps(record))
        temp.replace(directory / "trace.json")

    save()
    started = time.monotonic()
    seen = {}
    stop = threading.Event()

    def sample():
        while not stop.wait(0.05):
            sample_linkers(child.pid, seen)

    with subprocess.Popen(
        ["cargo", command[0], "--timings", "-v", *command[1:]], stderr=subprocess.PIPE
    ) as child:
        sampler = threading.Thread(target=sample)
        sampler.start()
        timing = None
        try:
            for line in child.stderr:
                sys.stderr.buffer.write(line)
                msg = line.decode(errors="replace").strip()
                if msg.startswith("Dirty "):
                    record["dirty"].append(msg[6:])
                if "Timing report saved to " in msg:
                    timing = Path(msg.split("Timing report saved to ", 1)[1].strip("`"))
            status = child.wait()
        finally:
            stop.set()
            sampler.join()
    record.update(
        seconds=time.monotonic() - started,
        status="passed" if status == 0 else "failed",
        exit_code=status,
        linkers=list(seen.values()),
    )
    save()
    if timing and timing.is_file():
        record["report"] = report(timing)
        save()
    print("trace:" + rid, file=sys.stderr)
    return status


def github(endpoint):
    return json.loads(
        subprocess.check_output(
            ["gh", "api", endpoint], timeout=90, stderr=subprocess.PIPE
        )
    )


def ci_row(db, project, r):
    attempt = r["run_attempt"]
    started = stamp(r.get("run_started_at"))
    updated = stamp(r["updated_at"])
    ident = put(
        db,
        f"ci:{project}:{r['id']}:{attempt}",
        "ci",
        project,
        r["name"],
        r["conclusion"] or r["status"],
        r["html_url"],
        revision=r["head_sha"],
        started=started,
        attempt=attempt,
        context={
            k: r.get(k)
            for k in (
                "event",
                "workflow_id",
                "run_number",
                "created_at",
                "updated_at",
                "status",
            )
        },
    )
    # GitHub's updated_at is not a command finish or a billable duration.
    if r["status"] == "completed" and started and updated >= started:
        metric(db, ident, "start to last update", updated - started)


def fetch_ci(db, repo, full=False):
    project = repo.split("/")[-1].replace("-", "_")
    base = f"repos/{repo}/actions/runs"
    db.executescript(SCHEMA)
    seen = set()
    outstanding = {
        int(r[0].split(":")[2])
        for r in db.execute(
            """select id from runs where project=? and source='ci'
        and json_extract(context,'$.status')!='completed'""",
            (project,),
        )
    }

    def collect(row):
        number = row["id"]
        seen.add(number)
        prior = []
        for n in range(1, row["run_attempt"]):
            ident = f"ci:{project}:{number}:{n}"
            if not db.execute(
                """select 1 from runs where id=?
                and json_extract(context,'$.status')='completed'""",
                (ident,),
            ).fetchone():
                db.commit()
                prior.append(github(f"{base}/{number}/attempts/{n}"))
        for previous in prior:
            ci_row(db, project, previous)
        ci_row(db, project, row)

    page = 1
    while True:
        doc = github(f"{base}?per_page=100&page={page}")
        rows = doc["workflow_runs"]
        known = True
        for row in rows:
            ident = f"ci:{project}:{row['id']}:{row['run_attempt']}"
            if not db.execute("select 1 from runs where id=?", (ident,)).fetchone():
                known = False
            collect(row)
        db.commit()
        if len(rows) < 100 or (known and not full):
            break
        page += 1
    for number in outstanding - seen:
        collect(github(f"{base}/{number}"))
        db.commit()
    print(
        json.dumps(
            {
                "repository": repo,
                "seen": len(seen),
                "available": doc["total_count"],
                "pages": page,
            }
        ),
        flush=True,
    )


def ci_steps(db, ident):
    """Fetch one attempt's jobs. Parallel jobs and steps must not be summed."""
    row = db.execute(
        "select origin,attempt from runs where id=? and source='ci'", (ident,)
    ).fetchone()
    if not row:
        raise ValueError("unknown CI attempt")
    match = re.fullmatch(
        r"https://github.com/([\w.-]+/[\w.-]+)/actions/runs/(\d+)(?:/attempts/\d+)?",
        row[0],
    )
    if not match:
        raise ValueError("missing GitHub run URL")
    base = f"repos/{match[1]}/actions/runs/{match[2]}/attempts/{row[1]}/jobs"
    page = 1
    while True:
        document = github(f"{base}?per_page=100&page={page}")
        for job in document["jobs"]:
            for step in (job, *job.get("steps", [])):
                name = "job " + job["name"]
                if step is not job:
                    name += f" / {step['number']} {step['name']}"
                name += " [" + (step.get("conclusion") or step["status"]) + "]"
                begin = stamp(step.get("started_at"))
                end = stamp(step.get("completed_at"))
                if begin is not None and end is not None and end >= begin:
                    metric(db, ident, name, end - begin, "s", job["id"])
        db.commit()
        if page * 100 >= document["total_count"]:
            break
        page += 1
    print(json.dumps({"run": ident, "jobs": document["total_count"]}))


def current(state):
    yield state / "devkit/runs.db"
    root = state / "agentctl"
    yield from sorted((root / "history").glob("*.jsonl"))
    for project in JOB_PROJECTS:
        yield from sorted((root / "archive" / project).glob("????-??.sqlite"))
    yield root / "events.jsonl"
    if adoption.receipts_path(state).exists():
        yield adoption.receipts_path(state)
    yield from sorted((state / "devloop/traces").glob("*/trace.json"))


def catch_up(state, path, args):
    """Import the newest local jobs and runs for a list of the newest, or when
    the asked one is missing or was indexed before it ended: a hint names a job
    that just finished."""
    try:
        with closing(readonly(path)) as db:
            if (
                args.verb not in ("history", "adoption")
                and analysis.resolve(db, args)["seconds"] is not None
            ):
                return
    except analysis.UnknownRun:
        pass
    sources = (
        state / "devkit/runs.db",
        state / "agentctl/events.jsonl",
        adoption.receipts_path(state),
    )
    try:
        with closing(sqlite3.connect(path, timeout=10)) as db:
            refresh(db, [source for source in sources if source.exists()])
    except sqlite3.OperationalError:
        # Another import holds the index. The lookup says what is missing.
        pass


def compare(db, a, b):
    rows = [
        dict(db.execute("select * from history where id=?", (i,)).fetchone() or {})
        for i in (a, b)
    ]
    if not all(rows):
        raise ValueError("unknown run")
    left, right = rows
    changes = [
        k
        for k in ("project", "operation", "source", "status", "isolation", "pool")
        if left[k] != right[k]
    ]
    c, d = [json.loads(r["context"] or "{}") or {} for r in rows]
    if left["source"] == "window" and (
        c.get("pid") != d.get("pid")
        or left["revision"] != right["revision"]
        or c["uptime"] >= d["uptime"]
    ):
        changes.append("process or clock")
    changes.extend(
        k
        for k in (
            "input",
            "sample",
            "cache",
            "conditions",
            "toolchain",
            "args",
            "memory_max",
            "events",
            "dirty",
            "batch_limits",
        )
        if c.get(k) != d.get(k)
    )
    yield {
        "left": a,
        "right": b,
        "differences": changes,
        "conditions": [c, d],
        "revisions": [r["revision"] for r in rows],
        "note": "Descriptive only. Missing conditions are unknown. Nested intervals overlap.",
    }
    if changes:
        return
    if left["seconds"] is not None and right["seconds"] is not None:
        yield {
            "name": "duration",
            "unit": "s",
            "a": left["seconds"],
            "b": right["seconds"],
            "delta": right["seconds"] - left["seconds"],
        }
    yield from db.execute(
        """select a.name,a.unit,a.position,a.value as a,b.value as b,b.value-a.value delta
        from metrics a join metrics b using(name,unit,position) where a.run=? and b.run=?""",
        (a, b),
    )


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


# Imports and compilations, which the declared operation runs as jobs.
QUEUED_VERBS = ("refresh", "ci", "ci-steps", "trace")


def public_main(words):
    """`agentctl devloop`: evidence reads inline, always as one document."""
    if words[:1] == ["judge"]:
        # Its own grammar and document. The hook verb reads stdin.
        from . import devloop_judge

        return devloop_judge.main(words[1:])
    words = [word for word in words if word not in ("--agent", "--json")]
    if not words or {"-h", "--help"} & set(words):
        try:
            main(words or ["--help"], prog="agentctl devloop")
        except SystemExit as exc:
            return exc.code or 0
    if words[0] in QUEUED_VERBS:
        command = shlex.join(
            ["agentctl", "job", "start", "sinnix", "devloop", "--wait", "--", *words]
        )
        message = f"{words[0]} runs as a job, reads run here"
        print(json.dumps(failure(ValueError(message), command)))
        return 2
    return agent_main(["--agent", *words])


def main(argv=None, prog="devloop"):
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    p = Parser(
        prog=prog,
        description="Inspect private development history. Start with profile --task ID or history --limit 5.",
        allow_abbrev=False,
    )
    p.add_argument(
        "--agent", action="store_true", help="one bounded JSON document, also on errors"
    )
    default_db = state / "devloop/history.sqlite"
    p.add_argument("--db", type=Path, default=default_db)
    p.add_argument("--csv", action="store_true")
    verbs = p.add_subparsers(dest="verb", required=True)
    ci = verbs.add_parser(
        "ci", help="import GitHub Actions attempts through the authenticated gh client"
    )
    ci.add_argument("repos", nargs="+")
    verbs.add_parser(
        "ci-steps", help="fetch actual job and step intervals for one GitHub attempt"
    ).add_argument("run")
    ci.add_argument("--full", action="store_true")
    trace = verbs.add_parser(
        "trace", help="observe one Cargo build, test or check in its existing shell"
    )
    trace.add_argument("project")
    trace.add_argument("command", nargs=argparse.REMAINDER)
    sync = verbs.add_parser(
        "refresh",
        help="tail AgentCTL and devkit, optionally import additional native evidence",
    )
    sync.add_argument("paths", nargs="*", type=Path)
    sync.add_argument("--files", type=Path, help="newline-separated additional paths")
    sync.add_argument(
        "--sessions",
        type=int,
        metavar="DAYS",
        help="also read evidence use from agent transcripts changed in this many days",
    )
    use = verbs.add_parser(
        "adoption",
        help="whether agents read evidence about failed and slow runs",
        description="Whether agents read recorded evidence after a failed or unusually slow job, "
        "or already had the cause from the finished job. Unknown stays separate from no.",
        epilog="Examples: adoption --since 2d; adoption --since 7d --split 2026-12-27T08:13Z; "
        "adoption --project sinex --facts --limit 5",
    )
    use.add_argument("--since", default="7d", help="12h, 7d or ISO time (default 7d)")
    use.add_argument("--until", help="end of the window, default now")
    use.add_argument("--split", help="compare before and after this time")
    use.add_argument("--project", choices=adoption.PROJECTS)
    use.add_argument(
        "--horizon",
        type=int,
        default=60,
        metavar="MINUTES",
        help="how long after a run a read or retry counts (default 60)",
    )
    use.add_argument(
        "--facts", action="store_true", help="one row per run instead of the summary"
    )
    use.add_argument("--limit", type=int, default=30, help="rows with --facts")
    listing = verbs.add_parser(
        "history", help="newest observations, with optional exact filters"
    )
    for field in (
        "project",
        "source",
        "operation",
        "status",
        "revision",
        "session",
        "task",
    ):
        listing.add_argument("--" + field)
    listing.add_argument(
        "--job",
        help="exact AgentCTL job ID, including all attempts and linked commands",
    )
    listing.add_argument("--checkout", help="checkout ID from inventory or history")
    listing.add_argument("--limit", type=int, default=30)
    inventory = verbs.add_parser(
        "inventory", help="all checkout counts and job reference gaps across products"
    )
    inventory.add_argument("--project", help="restrict to one product")
    inventory.add_argument(
        "--source",
        choices=["devkit", "verify", "xtask"],
        help="restrict to one history format",
    )
    verbs.add_parser("coverage")
    verbs.add_parser("query").add_argument("sql")
    verbs.add_parser(
        "show", help="run and all records sharing its job ID"
    ).add_argument("run")
    verbs.add_parser(
        "metrics", help="phases, counters and test observations"
    ).add_argument("run")
    verbs.add_parser(
        "overlap", help="other timed AgentCTL attempts intersecting a run"
    ).add_argument("run")
    verbs.add_parser("compare").add_argument("runs", nargs=2)
    verbs.add_parser("tests").add_argument("number", type=int)
    for verb, help_text in (
        ("profile", "job, nested commands, measured stages, resources and gaps"),
        ("eta", "prior phase quantiles and chronological backtest"),
        ("trend", "timing and diagnostic changes against previous successes"),
    ):
        parser = verbs.add_parser(verb, help=help_text)
        target = parser.add_mutually_exclusive_group(required=True)
        target.add_argument("run", nargs="?", help="stable run ID, such as devkit:17")
        target.add_argument("--task", type=int, help="AgentCTL task number")
        target.add_argument(
            "--job", help="exact AgentCTL job ID with one retained attempt"
        )
    verbs.add_parser(
        "cost", help="repeat candidates after a successful matching scope and tree"
    ).add_argument("--project", required=True)
    verbs.add_parser(
        "judge",
        add_help=False,
        help="advisory judgments of what followed a failed check, with their measured error",
    )
    args = p.parse_args(argv)
    if args.verb == "judge":
        p.error("judge runs inline: agentctl devloop judge session")
    if args.agent and (args.csv or args.verb == "trace"):
        p.error("Use the local CLI for CSV export or compiler tracing")
    if args.agent and args.verb == "history" and not 1 <= args.limit <= 30:
        p.error("agent history limit must be 1 through 30")
    if args.verb == "trace":
        sys.exit(trace_cargo(state, args.project, args.command))
    if args.verb == "ci-steps":
        with closing(sqlite3.connect(args.db, timeout=60)) as db:
            ci_steps(db, args.run)
        return
    if args.verb == "ci":
        os.umask(0o077)
        args.db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(args.db, timeout=60)) as db:
            for repo in args.repos:
                fetch_ci(db, repo, args.full)
        return
    if args.verb == "refresh":
        os.umask(0o077)
        args.db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        paths = [*current(state), *args.paths]
        if args.files:
            paths.extend(map(Path, args.files.read_text().splitlines()))
        receipts = Path(
            os.environ.get("POLYLOGUE_VERIFICATION_EVIDENCE_PATH")
            or state / "polylogue/verification/evidence.jsonl"
        )
        if receipts.is_file():
            paths.append(receipts)
        with closing(sqlite3.connect(args.db, timeout=60)) as db:
            refresh(db, paths)
            if args.sessions:
                adoption.sessions(db, args.sessions)
            print(
                json.dumps(
                    {
                        table: db.execute(f"select count(*) from {table}").fetchone()[0]
                        for table in ("runs", "metrics", "sources", "gaps")
                    }
                )
            )
        return
    if (
        args.verb in ("history", "profile", "trend", "eta", "adoption")
        and args.db == default_db
        and args.db.exists()
    ):
        catch_up(state, args.db, args)
    with closing(readonly(args.db)) as db:
        db.set_authorizer(
            lambda action, *_: (
                sqlite3.SQLITE_DENY
                if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_PRAGMA)
                else sqlite3.SQLITE_OK
            )
        )
        db.create_function("checkout_id", 1, analysis.checkout_id, deterministic=True)
        if hasattr(args, "project") and args.project == "polylogue-sinex-common":
            args.project = "polylogue_sinex_common"
        if args.verb == "inventory":
            print(json.dumps(analysis.inventory(db, args.project, args.source)))
            return
        if args.verb in ("profile", "trend", "eta"):
            target = analysis.resolve(db, args)
            data = (
                analysis.profile(db, target)
                if args.verb == "profile"
                else analysis.analysis(db, target, args.verb)
            )
            print(json.dumps(data, allow_nan=False))
            return
        if args.verb == "adoption":
            for row in adoption.report(db, args):
                print(json.dumps(row, allow_nan=False))
            return
        if args.verb == "cost":
            print(json.dumps(analysis.cost(db, args.project)))
            return
        if args.verb == "query":
            rows = db.execute(args.sql)
        elif args.verb == "history":
            filters = {
                k: getattr(args, k)
                for k in (
                    "project",
                    "source",
                    "operation",
                    "status",
                    "revision",
                    "session",
                    "task",
                    "job",
                    "checkout",
                )
                if getattr(args, k) is not None
            }
            where = " and ".join(f"{k}=?" for k in filters) or "1"
            rows = db.execute(
                f"""select id,project,operation,status,utc,seconds,queue_s,admission_s,task,revision,job,
                    checkout_id({analysis.CHECKOUT}) as checkout
                from history where {where} order by started desc,id limit ?""",
                (*filters.values(), args.limit),
            )
        elif args.verb == "coverage":
            rows = db.execute("select * from coverage order by project,source,status")
        elif args.verb == "metrics":
            rows = db.execute(
                "select * from metrics where run=? order by position,name", (args.run,)
            )
        elif args.verb == "overlap":
            rows = db.execute(
                """select b.id,b.project,b.operation,b.utc,b.status,b.pool,b.isolation,
                min(a.started+a.seconds,b.started+b.seconds)-max(a.started,b.started) as overlap_s
                from history a join history b on b.source='agent' and b.id<>a.id
                and b.started < a.started+a.seconds and b.started+b.seconds > a.started
                where a.id=? and a.seconds>0 and b.seconds>0 order by overlap_s desc""",
                (args.run,),
            )
        elif args.verb == "show":
            rows = db.execute(
                """select * from history where id=? or job=(select job from runs where id=?) order by started""",
                (args.run, args.run),
            )
        elif args.verb == "compare":
            rows = compare(db, *args.runs)
        else:
            rows = tests(state / "devkit/runs.db", args.number)
        if args.csv and args.verb == "compare":
            p.error(
                "compare produces heterogeneous JSON records. Use query for a flat CSV."
            )
        writer = None
        for index, row in enumerate(rows):
            if args.agent and index >= 30:
                print(json.dumps({"_truncated": True}))
                break
            if args.csv:
                if writer is None:
                    writer = csv.DictWriter(sys.stdout, fieldnames=row.keys())
                    writer.writeheader()
                writer.writerow(dict(row))
            else:
                print(json.dumps(dict(row), ensure_ascii=False))


def failure(error, command):
    return {
        "schema": "devloop.v1",
        "ok": False,
        "truncated": False,
        "error": {"kind": type(error).__name__, "message": str(error)[:450]},
        "next": command,
    }


def agent_main(argv=None):
    # Keep one parseable document even if the verb fails after producing rows.
    envelope = {"schema": "devloop.v1", "ok": True, "truncated": False}
    words = sys.argv[1:] if argv is None else argv
    began = time.monotonic()
    output = StringIO()
    try:
        try:
            with redirect_stdout(output):
                main(argv)
        except SystemExit as exc:
            if exc.code:
                raise
            envelope["help"] = output.getvalue()[:5000]
        else:
            rows = []
            for line in output.getvalue().splitlines():
                item = json.loads(line)
                if item == {"_truncated": True}:
                    envelope["truncated"] = True
                    break
                if len(json.dumps([*rows, item], allow_nan=False)) > 14000:
                    envelope["truncated"] = True
                    if not rows:
                        raise ValueError(
                            "record exceeds agent budget. Use profile or a narrower query"
                        )
                    break
                rows.append(item)
            envelope["rows"] = rows
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        OSError,
        sqlite3.Error,
        subprocess.SubprocessError,
        OverflowError,
    ) as error:
        envelope = failure(error, analysis.command("history", "--limit", 5))
    print(json.dumps(envelope, allow_nan=False))
    if "--db" not in words:
        adoption.read_receipt(words, envelope, time.monotonic() - began)
    return 0 if envelope["ok"] else 2


if __name__ == "__main__":
    if sys.argv[1:2] == ["--agent"]:
        sys.exit(agent_main())
    try:
        main()
    except (ValueError, sqlite3.Error, OSError) as exc:
        sys.exit(str(exc))
