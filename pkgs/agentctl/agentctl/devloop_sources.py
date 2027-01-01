"""Readers of the records other tools own, each turned into the index's rows.

A reader keeps the owner's identities, times and units, and leaves what the
record does not say unknown."""

from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import closing
from pathlib import Path

from compression import zstd

if __package__:
    from . import devloop_adoption as adoption
    from . import devloop_analysis as analysis
    from .devloop_store import SCHEMA, key, lines, metric, put, readonly, stamp
else:
    import devloop_adoption as adoption
    import devloop_analysis as analysis
    from devloop_store import SCHEMA, key, lines, metric, put, readonly, stamp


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


def interrupted(row, boot):
    if row["boot_id"] not in (None, boot):
        return True
    try:
        stat = Path(f"/proc/{row['pid']}/stat").read_text()
    except FileNotFoundError:
        return True
    return row["process_start"] not in (None, int(stat.rsplit(")", 1)[1].split()[19]))


def devkit(db, path):
    with closing(readonly(path)) as src:
        high = db.execute(
            "select offset from sources where identity='devkit3' and path=?",
            (str(path),),
        ).fetchone()
        last = high[0] if high else 0
        pending = [
            int(r[0].split(":")[1])
            for r in db.execute(
                "select id from runs where source='devkit' and status='running'"
            )
        ]
        # Check liveness before opening the snapshot that supplies final
        # evidence. An exiting writer may have committed after the first read.
        selected = "id>? or id in (select value from json_each(?))"
        params = (last, json.dumps(pending))
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        gone = {
            r["id"]
            for r in src.execute(
                f"select * from runs where ({selected}) and status='running'", params
            )
            if interrupted(r, boot)
        }
        src.execute("begin")
        tables = {
            r[0]
            for r in src.execute("select name from sqlite_master where type='table'")
        }
        for r in src.execute(
            f"select * from runs where {selected} order by id", params
        ):
            last = max(last, r["id"])
            status = r["status"]
            if status == "running" and r["id"] in gone:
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
            "replace into sources values(?,?,?,?)", (str(path), "devkit3", last, None)
        )


def gate(db, ident, log):
    """Count only visible Cargo activity, separately on each side of bootstrap."""
    phase = "bootstrap"
    selection = "unobserved"
    counts = {}
    with log.open("rb") as lines:
        for raw in lines:
            msg = raw.decode(errors="replace").strip()
            if m := re.fullmatch(
                r"gate: dependencies (restored|saved) (\d+) units", msg
            ):
                if m[1] == "restored":
                    selection = "dependencies"
                metric(db, ident, f"dependency units {m[1]}", int(m[2]), "units")
            elif msg.startswith("gate: dependencies cold:"):
                selection = "cold"
            elif m := re.match(r"gate: selected (\d+) registry units", msg):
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
            ("turn_seconds", "s"),
            ("entry_wait_seconds", "s"),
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
        elif path.suffix == ".jsonl":
            reader = window if path.name == "windows.jsonl" else observe
            lines(db, path, lambda r, path=path, reader=reader: reader(db, path, r))
        else:
            st = path.stat()
            wal = Path(str(path) + "-wal")
            identity = f"{st.st_ino}/{st.st_mtime_ns}/{wal.stat().st_mtime_ns if wal.exists() else 0}"
            if db.execute(
                "select 1 from sources where path=? and identity=?",
                (str(path), identity),
            ).fetchone():
                continue
            if path.suffix == ".sqlite" and path.parent.parent.name == "archive":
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
