"""Private, rebuildable timing index over owner records. Requires Python 3.14."""

from __future__ import annotations

import argparse
import csv
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing, redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path

if __package__:
    from . import devloop_adoption as adoption
    from . import devloop_analysis as analysis
    from . import devloop_drift as drift
    from .devloop_ci import ci_steps, fetch_ci
    from .devloop_sources import (
        current,
        refresh,
        report,
        tests,
    )
    from .devloop_store import readonly
else:
    import devloop_adoption as adoption
    import devloop_analysis as analysis
    import devloop_drift as drift
    from devloop_ci import ci_steps, fetch_ci
    from devloop_sources import (
        current,
        refresh,
        report,
        tests,
    )
    from devloop_store import readonly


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


def catch_up(state, path, args):
    """Import the newest local jobs and runs for a list of the newest, or when
    the asked one is missing or was indexed before it ended: a hint names a job
    that just finished."""
    try:
        with closing(readonly(path)) as db:
            if (
                args.verb not in ("history", "adoption", "drift")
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
    p.add_argument("--db", type=Path)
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
    listing.add_argument(
        "--limit",
        type=int,
        default=30,
        help="rows to return (1 through 30 for inline reads)",
    )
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
    slower = verbs.add_parser(
        "drift",
        help="stages that became slower than a chosen reference, also gradually",
        description="Compare each stage with 15 runs chosen once as its reference. "
        "Slower means 4 of the last 6 runs above the limit. It only reports.",
        epilog="Examples: drift --project polylogue; drift --all; "
        "drift --set 1a2b3c4d5e --reason 'after the build cache was fixed'",
    )
    slower.add_argument("--project", choices=adoption.PROJECTS)
    slower.add_argument(
        "--recent",
        action="store_true",
        help="review the last 60 finished devkit runs for one project, showing failures, possible repeats and slower stages",
    )
    slower.add_argument(
        "--all", action="store_true", help="also list classes with too few runs"
    )
    slower.add_argument(
        "--set",
        metavar="CLASS",
        help="make the last 15 runs of this class its reference; earlier ones stay on file",
    )
    slower.add_argument("--reason", help="why these runs are a good reference")
    slower.add_argument(
        "--until", help="with --set: the last run to use, as ISO time (default now)"
    )
    verbs.add_parser(
        "cost", help="repeat candidates after a successful matching scope and tree"
    ).add_argument("--project", required=True)
    args = p.parse_args(argv)
    if (
        args.verb == "drift"
        and args.recent
        and (not args.project or args.set or args.all)
    ):
        p.error(
            "--recent requires --project and cannot be combined with --set or --all"
        )
    explicit_db = args.db is not None
    args.db = args.db or default_db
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
        args.verb in ("history", "profile", "trend", "eta", "adoption", "drift")
        and not explicit_db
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
        if args.verb == "drift":
            if not args.set and (args.reason or args.until):
                p.error("--reason and --until require --set")
            kept = args.db.with_suffix(".drift.jsonl")
            if args.set:
                until = args.until and datetime.fromisoformat(args.until).timestamp()
                entry = drift.choose(
                    db, kept, args.set, args.reason, until, args.project
                )
                print(json.dumps({k: v for k, v in entry.items() if k != "runs"}))
                return
            for row in drift.report(
                db, kept, args.project, args.all, recent_only=args.recent
            ):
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
                f"""select id,project,operation,status,utc,seconds,queue_s,admission_s,
                    (select value from metrics where run=history.id and name='turn_seconds') turn_s,
                    (select value from metrics where run=history.id and name='entry_wait_seconds') entry_wait_s,
                    task,revision,job,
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
        # A bad history filter needs the supported syntax. Recommending
        # the latest five unrelated jobs sends the reader in circles.
        next_read = (
            (words[1], "--help")
            if isinstance(error, ValueError) and words[1:2] in (["history"], ["drift"])
            else ("history", "--limit", 5)
        )
        envelope = failure(error, analysis.command(*next_read))
    print(json.dumps(envelope, allow_nan=False))
    if not any(word == "--db" or word.startswith("--db=") for word in words):
        adoption.read_receipt(words, envelope, time.monotonic() - began)
    return 0 if envelope["ok"] else 2


if __name__ == "__main__":
    if sys.argv[1:2] == ["--agent"]:
        sys.exit(agent_main())
    try:
        main()
    except (ValueError, sqlite3.Error, OSError) as exc:
        sys.exit(str(exc))
