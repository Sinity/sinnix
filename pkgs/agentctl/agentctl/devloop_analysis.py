"""Bounded development evidence, with separate clocks for each native owner."""

import hashlib
import json
import math
import shlex
import statistics
from collections import Counter, defaultdict
from pathlib import Path

if __package__:
    from .stop_evidence import pressure_stop
else:
    from stop_evidence import pressure_stop


def diagnostic(db, ident, level, code, package, file, line, message):
    # Moving a line alone does not introduce a new diagnostic.
    fields = [level, code, package, file, message]
    signature = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
    db.execute(
        """insert into diagnostics values(?,?,?,?,?,?,?,?,1)
      on conflict(run,signature) do update set occurrences=occurrences+1""",
        (ident, signature, level, code, package, file, line, (message or "")[:300]),
    )


def devkit_details(db, src, tables, number, ident):
    if {"diagnostics", "diagnostic_texts"} <= tables:
        db.execute("delete from diagnostics where run=?", (ident,))
        for row in src.execute(
            """select level,code,package,file,line,t.text
             from diagnostics d left join diagnostic_texts t on t.hash=d.text_hash where run=?""",
            (number,),
        ):
            diagnostic(db, ident, *row)
    for table in ("progress", "builds", "selections"):
        if table not in tables:
            continue
        records = []
        for r in src.execute(f"select * from {table} where run=?", (number,)):
            if table == "builds":
                rebuilt = json.loads(r["rebuilt"])
                records.append(
                    {
                        "stage": r["stage"],
                        "fresh": r["fresh"],
                        "rebuilt": len(rebuilt),
                        "examples": rebuilt[:3],
                    }
                )
            elif table == "selections":
                plan = json.loads(r["plan"])
                records.append(
                    {
                        "base": plan.get("base"),
                        "changed_files": len(plan.get("files") or []),
                        "rerun": bool(plan.get("rerun")),
                        "scope": hashlib.sha256(r["plan"].encode()).hexdigest(),
                    }
                )
            else:
                records.append({"stage": r["stage"], "started_ms": r["started_ms"]})
        db.execute(
            "update runs set context=json_set(context,?,json(?)) where id=?",
            ("$." + table, json.dumps(records), ident),
        )


def legacy_details(db, src, tables, ids):
    if not ids:
        return
    if "build_diagnostics" in tables:
        db.executemany(
            "delete from diagnostics where run=?", ((i,) for i in ids.values())
        )
        for n, *r in src.execute(
            "select invocation_id,level,code,package,file_path,line,message from build_diagnostics not indexed"
        ):
            if n in ids:
                diagnostic(db, ids[n], *r)
    if "invocation_eta_samples" in tables:
        for n, pos, phase, duration, at in src.execute(
            "select invocation_id,id,phase,duration_secs,sampled_at from invocation_eta_samples not indexed"
        ):
            if n in ids and duration is not None:
                db.execute(
                    "replace into eta_samples values(?,?,?,?,unixepoch(?,'subsec'))",
                    (ids[n], pos, phase, duration, at),
                )


def context(row):
    data = json.loads(row["context"] or "{}")
    return data if isinstance(data, dict) else {}


def command(*args):
    # Resolve at use time so hints survive retirement of a verification checkout.
    return (
        'python3 "$(agentctl project path sinnix repo)/pkgs/agentctl/agentctl/devloop.py" --agent '
        + shlex.join(map(str, args))
    )


class UnknownRun(ValueError):
    """The index holds no such run, perhaps only not yet."""


def resolve(db, args):
    if args.job is not None:
        rows = db.execute(
            "select * from history where source='agent' and job=? order by attempt limit 2",
            (args.job,),
        ).fetchall()
        if len(rows) > 1:
            raise ValueError(
                f"expected a single retained job record. Use history --job {shlex.quote(args.job)}"
            )
        row = rows[0] if rows else None
    elif args.task is not None:
        rows = db.execute(
            "select * from history where source='agent' and task=? order by attempt desc limit 2",
            (args.task,),
        ).fetchall()
        if len(rows) > 1:
            raise ValueError(
                f"ambiguous task, use a run ID from history --task {args.task}"
            )
        row = rows[0] if rows else None
    else:
        row = db.execute("select * from history where id=?", (args.run,)).fetchone()
    if not row:
        raise UnknownRun("unknown run or task. Refresh the index or use history first")
    return row


def children(db, row):
    if row["source"] != "agent" or not row["job"]:
        return []
    # Some devkit releases recorded the job but not the attempt.
    return db.execute(
        """select * from history where job=? and source in ('devkit','xtask','trace','verify')
         and (not exists(select 1 from runs where job=? and source='agent' and id<>?)
              or started between ?-1 and ?+?+1) order by started,id""",
        (
            row["job"],
            row["job"],
            row["id"],
            row["started"],
            row["started"],
            row["seconds"],
        ),
    ).fetchall()


def identity(row):
    return {
        k: row[k]
        for k in ("id", "project", "operation", "status", "utc", "seconds", "revision")
    }


def phases(db, row):
    values = defaultdict(float)
    for name, value in db.execute(
        """select name,value from metrics where run=? and unit='s'
            and name not glob 'test:*' and value is not null""",
        (row["id"],),
    ):
        values[name] += value
    for field in ("queue_s", "admission_s"):
        if row[field] is not None:
            values[field] = row[field]
    return {k: round(v, 6) for k, v in values.items()}


def diag(db, ident):
    return {
        r["signature"]: dict(r)
        for r in db.execute(
            "select * from diagnostics where run=? order by level,signature", (ident,)
        )
    }


def compact_diagnostic(item):
    return {
        k: str(v)[:180] if isinstance(v, str) else v
        for k, v in dict(item).items()
        if k not in ("run",)
    }


def details(db, row):
    c = context(row)
    result = identity(row)
    if row["source"] in ("devkit", "verify", "xtask"):
        result["checkout"] = checkout_id(
            c.get("checkout")
            if row["source"] != "xtask"
            else c.get("workspace_root") or c.get("cwd")
        )
    times = phases(db, row)
    result["phase_seconds"] = dict(list(times.items())[:28])
    flags = ["phases_truncated"] if len(times) > 28 else []
    if row["status"] not in ("passed", "success", "completed"):
        flags.append("not_successful")
    if row["seconds"] is None:
        flags.append("duration_missing")
    if not row["revision"]:
        flags.append("revision_unknown")
    if c.get("observation_error"):
        flags.append("observation_error")
    if row["source"] == "agent":
        if row["attempt"] is None:
            flags.append("terminal_event_only")
            result["completed_at"] = c.get("completed_at")
        result.update(
            job=row["job"],
            attempt=row["attempt"],
            task=row["task"],
            session=row["session"],
            pool=row["pool"],
            isolation=row["isolation"],
        )
        result["counters"] = {
            r[0]: r[1]
            for r in db.execute(
                "select name,sum(value) from metrics where run=? and unit!='s' group by name order by name limit 32",
                (row["id"],),
            )
        }
        result["host_stall_usec"] = c.get("host_stall_usec")
        result["exit_code"] = c.get("exit_code")
        if c.get("exit_code") == 137 and row["started"] and row["seconds"]:
            try:
                receipt = json.loads(
                    (Path(row["origin"]) / "output.outcome").read_bytes()
                )
            except (OSError, ValueError):
                receipt = {}
            if pressure_stop(receipt, row["started"] + row["seconds"]):
                result["stop_reason"] = "host memory pressure"
                flags.append("retry_when_pressure_clears")
            else:
                flags.append("kill_cause_unknown")
        if not result["host_stall_usec"]:
            flags.append("host_pressure_unknown")
        if "exclusion_seconds" not in result["phase_seconds"]:
            flags.append("admission_unsplit")
        if "shared cache hits" in result["counters"]:
            flags.append("shared_cache_not_attributed")
        if (
            result["counters"].get("shared cache hits")
            == result["counters"].get("shared cache misses")
            == result["counters"].get("shared cache uncacheable")
            == 0
        ):
            flags.append("zero_requests_not_proof_of_reuse")
        if any(k.startswith("seed ") for k in result["counters"]):
            flags.append("seed_not_cargo_freshness")
        if row["started"] is not None and row["seconds"] is not None:
            overlaps = db.execute(
                """select id from history where source='agent' and id<>?
              and started<? and started+seconds>? and seconds>0 order by started limit 6""",
                (row["id"], row["started"] + row["seconds"], row["started"]),
            ).fetchall()
            result["overlap_examples"] = [r[0] for r in overlaps]
    if row["source"] in ("xtask", "devkit"):
        counts = dict(
            db.execute(
                "select level,sum(occurrences) from diagnostics where run=? group by level",
                (row["id"],),
            )
        )
        result["diagnostics"] = counts
        if not counts:
            flags.append("no_diagnostics_recorded")
        if not any(k.endswith(" listing") for k in result["phase_seconds"]):
            flags.append("discovery_unsplit")
        result["examples"] = [
            compact_diagnostic(r)
            for r in db.execute(
                "select * from diagnostics where run=? order by level,signature limit 2",
                (row["id"],),
            )
        ]
        result["tree"] = c.get("tree_fingerprint") or c.get("git_tree")
        if not result["tree"]:
            flags.append("tree_unknown")
        for field in ("builds", "progress", "selections"):
            if c.get(field):
                result[field] = c[field][:3]
        if not c.get("builds"):
            flags.append("cargo_freshness_unknown")
        if c.get("failure"):
            result["failure"] = str(c["failure"])[:200]
        result["resources"] = {
            k: v
            for k, v in c.items()
            if k.startswith(("host_", "process_")) and isinstance(v, (int, float))
        }
    if row["source"] == "trace":
        result["dirty_reasons"] = [s[:200] for s in c.get("dirty", [])[:5]]
        result["cargo_units"] = dict(
            db.execute(
                "select name,value from metrics where run=? and unit='units'",
                (row["id"],),
            )
        )
        flags.append("sampled_link_lower_bound")
    result["flags"] = flags
    result["next"] = command("metrics", row["id"])
    return result


def over_usual(db, row):
    """The phases furthest above their usual time, for a run with a baseline."""
    if row["started"] is None or row["seconds"] is None:
        return None
    found = analysis(db, row, "trend")
    if found["n"] < 5:
        return None
    return {
        "run": row["id"],
        "n": found["n"],
        "phases": [
            {
                "phase": d["phase"],
                "seconds": round(d["actual_s"], 1),
                "usual_s": round(d["actual_s"] - d["delta_s"], 1),
                "above_p90": d["above_p90"],
            }
            for d in found["deltas"]
            if d["delta_s"] >= 1
        ][:4],
    }


def profile(db, row):
    nested = children(db, row)
    # A job's own phases only wrap the command, so compare the longest command.
    inner = max(nested, key=lambda r: r["seconds"] or 0, default=row)
    data = {"over_usual": over_usual(db, inner), **details(db, row)}
    if (
        row["source"] == "agent"
        and db.execute(
            "select 1 from runs where source='agent' and job=? and id<>?",
            (row["job"], row["id"]),
        ).fetchone()
    ):
        data["flags"].append("nested_attempt_inferred_from_time")
        data["job_history"] = command("history", "--job", row["job"])
    data.update(nested_count=len(nested), nested=[details(db, r) for r in nested[:3]])
    data["boundary"] = (
        "Queue is estimated. Admission includes exclusion and preparation. Job, nested commands and stages overlap. Do not sum."
    )
    data["next"] = [command("profile", r["id"]) for r in nested[:3]] + [
        command("trend", row["id"]),
        command("eta", row["id"]),
        command("metrics", row["id"]),
    ]
    if row["source"] in ("devkit", "verify", "xtask") and not row["job"]:
        data["flags"].append("job_reference_missing")
    if row["source"] != "agent" and row["job"]:
        data["job"] = row["job"]
        parents = db.execute(
            "select id,attempt from history where source='agent' and job=? order by attempt limit 4",
            (row["job"],),
        ).fetchall()
        data["archived_job"] = bool(
            db.execute(
                "select 1 from archive_jobs where job=?", (row["job"],)
            ).fetchone()
        )
        if not parents or parents[0]["attempt"] is None:
            data["flags"].append("job_attempt_unavailable")
        elif len(parents) > 1:
            data["flags"].append("attempt_ambiguous")
        data["next"].extend(command("profile", p[0]) for p in parents)
        data["next"].append(command("history", "--job", row["job"]))
    if (
        row["source"] == "agent"
        and not nested
        and row["operation"] in ("gate_check", "focused", "compile")
    ):
        data["flags"].append("nested_command_missing")
    if row["source"] == "devkit":
        data["next"].append(command("tests", row["id"].split(":")[-1]))
    while len(json.dumps(data)) > 13000 and data["nested"]:
        data["nested"].pop()
    if len(nested) > len(data["nested"]):
        data["flags"].append("nested_truncated")
    return data


def scope(row):
    c = context(row)
    if row["source"] == "xtask":
        return (
            c.get("scope_key"),
            c.get("profile"),
            c.get("subcommand"),
            c.get("args_json"),
        )
    if row["source"] == "devkit":
        return (
            c.get("args"),
            c.get("toolchain"),
            bool(c.get("dirty")),
            tuple(x.get("scope") for x in c.get("selections", [])),
        )
    return tuple(
        c.get(x)
        for x in (
            "args",
            "sample",
            "cache",
            "input",
            "selection",
            "conditions",
        )
    )


def cost(db, project):
    # A repeat is a candidate only after a prior successful run has finished.
    groups = {}
    missing = 0
    eligible = 0
    by_source = Counter()
    totals = Counter()
    for r in db.execute(
        """select * from history where project=? and source in ('xtask','devkit')
                          order by started,id""",
        (project,),
    ):
        c = context(r)
        tree = (
            c.get("tree_fingerprint") if r["source"] == "xtask" else c.get("git_tree")
        )
        if (
            not tree
            or not scope(r)[0]
            or r["started"] is None
            or r["seconds"] is None
            or (r["source"] == "devkit" and c.get("dirty"))
        ):
            missing += 1
            continue
        eligible += 1
        k = (r["source"], r["operation"], tree, scope(r))
        g = groups.setdefault(
            k,
            {
                "first": None,
                "end": None,
                "repeats": 0,
                "seconds": 0,
                "success_s": 0,
                "example": None,
            },
        )
        if g["end"] is not None and g["end"] <= r["started"]:
            g["repeats"] += 1
            g["seconds"] += r["seconds"]
            if r["status"] in ("success", "passed"):
                g["success_s"] += r["seconds"]
            by_source[r["source"]] += 1
            totals[r["source"]] += r["seconds"]
            g["example"] = r["id"]
        end = r["started"] + r["seconds"]
        if r["status"] in ("success", "passed") and (
            g["end"] is None or end < g["end"]
        ):
            g.update(first=r["id"], end=end)
    repeated = sorted(
        (g for g in groups.values() if g["repeats"]), key=lambda g: -g["seconds"]
    )
    return {
        "project": project,
        "eligible": eligible,
        "excluded": missing,
        "repeat_count": sum(by_source.values()),
        "by_source": dict(by_source),
        "candidate_seconds": {k: round(v, 3) for k, v in totals.items()},
        "successful_repeat_s": round(sum(g["success_s"] for g in repeated), 3),
        "potential_avoided_run_seconds": [
            0,
            round(sum(g["seconds"] for g in repeated), 3),
        ],
        "examples": [
            {
                "first": g["first"],
                "repeat": g["example"],
                "count": g["repeats"],
                "seconds": round(g["seconds"], 3),
                "next": command("profile", g["example"]),
            }
            for g in repeated[:5]
        ],
        "limits": "Same source, command, scope and tree after successful completion. Excludes dirty devkit trees. External inputs, intentional retries and overlapping work prevent a savings claim. No wall-time or cash estimate.",
    }


def cohort(db, row):
    if row["started"] is None:
        raise ValueError("no start time for this record")
    result = []
    for r in db.execute(
        """select * from history where project=? and source=? and operation is ?
          and started+seconds<=? and started<? and status in ('success','passed','completed')
          and seconds>=0 order by started desc,id desc""",
        (
            row["project"],
            row["source"],
            row["operation"],
            row["started"],
            row["started"],
        ),
    ):
        if row["isolation"] and r["isolation"] and row["isolation"] != r["isolation"]:
            continue
        if scope(row) == scope(r) and row["pool"] == r["pool"]:
            result.append(r)
            if len(result) == 60:
                break
    return result[::-1]


def estimate(samples):
    # At every historical start only already finished observations are visible.
    errors = []
    for i, (start, _, actual) in enumerate(samples):
        prior = [v for _, end, v in samples[:i] if end <= start]
        if len(prior) >= 3:
            errors.append(abs(actual - statistics.median(prior)))
    values = sorted(v for _, _, v in samples)
    return {
        "n": len(values),
        "median_s": round(statistics.median(values), 4),
        "p10_s": round(values[math.ceil(0.1 * len(values)) - 1], 4),
        "p90_s": round(values[math.ceil(0.9 * len(values)) - 1], 4),
        "backtest_n": len(errors),
        "mae_s": round(statistics.mean(errors), 4) if errors else None,
    }


def series(db, row):
    result = phases(db, row)
    if row["source"] == "xtask":
        # ETA samples measure stages also present in stage_timings. Never sum the two.
        for phase, value in db.execute(
            "select phase,sum(seconds) from eta_samples where run=? group by phase",
            (row["id"],),
        ):
            result[phase] = value
    result["duration"] = row["seconds"]
    return result


def analysis(db, row, verb):
    prior = cohort(db, row)
    samples = defaultdict(list)
    flags = []
    if len(prior) < 5:
        flags.append("few_samples")
    if row["source"] == "agent":
        flags.append("operation_only_inputs_unverified")
        if not row["isolation"] or any(not r["isolation"] for r in prior):
            flags.append("isolation_unknown")
        if len({r["isolation"] for r in prior if r["isolation"]}) > 1:
            flags.append("mixed_isolation")
    if row["source"] == "xtask" and not scope(row)[0]:
        flags.append("scope_unknown")
    if row["source"] == "devkit" and any(
        bool(context(r).get("builds")) != bool(context(row).get("builds"))
        for r in prior
    ):
        flags.append("stage_boundaries_may_differ")
    if len({r["revision"] for r in [*prior, row]}) > 1:
        flags.append("mixed_revisions")
    if row["status"] not in ("passed", "success", "completed"):
        flags.append("not_successful")
    eta_records = 0
    for r in prior:
        if r["source"] == "xtask":
            eta_records += db.execute(
                "select count(*) from eta_samples where run=?", (r["id"],)
            ).fetchone()[0]
        for name, value in series(db, r).items():
            if value is not None and value >= 0:
                samples[name].append((r["started"], r["started"] + r["seconds"], value))
    out = {
        "run": identity(row),
        "n": len(prior),
        "flags": flags,
        "legacy_eta_samples": eta_records,
        "cohort": "Up to 60 prior successes with matching project, source, operation, pool and recorded scope. Only earlier completions enter each median. Phases may overlap.",
        "next": [command("profile", row["id"])],
    }
    if row["source"] == "agent":
        out["unknown_isolation_samples"] = sum(not r["isolation"] for r in prior)
        out["next"].extend(command(verb, r["id"]) for r in children(db, row)[:3])
    if not prior:
        return out
    last = prior[-1]
    out["baseline"] = identity(last)
    out["next"].append(command("profile", last["id"]))
    out["duration"] = estimate(samples.pop("duration"))
    ordered = sorted(
        samples, key=lambda k: -statistics.median(v for _, _, v in samples[k])
    )
    if verb == "eta":
        out["phases"] = {name: estimate(samples[name]) for name in ordered[:20]}
        out["omitted_phases"] = max(0, len(samples) - 20)
        out["note"] = (
            "Historical phase durations, not additive. Backtest MAE uses at least three earlier completions. p10 and p90 are observed quantiles, not guarantees."
        )
        return out
    current = series(db, row)
    out["recent"] = [
        {"id": r["id"], "seconds": r["seconds"], "utc": r["utc"]} for r in prior[-5:]
    ]
    deltas = []
    for name in ["duration", *ordered]:
        if current.get(name) is None:
            continue
        point = out["duration"] if name == "duration" else estimate(samples[name])
        diff = current[name] - point["median_s"]
        deltas.append(
            {
                "phase": name,
                "n": point["n"],
                "actual_s": current[name],
                "delta_s": round(diff, 4),
                "above_p90": current[name] > point["p90_s"]
                and point["n"] >= 5
                and not {
                    "not_successful",
                    "scope_unknown",
                    "stage_boundaries_may_differ",
                    "mixed_isolation",
                }.intersection(flags),
            }
        )
    out["deltas"] = sorted(deltas, key=lambda r: -abs(r["delta_s"]))[:15]
    if row["source"] in ("devkit", "xtask"):
        a, b = diag(db, last["id"]), diag(db, row["id"])
        out["diagnostics"] = {
            key: {
                "n": len(keys),
                "examples": [compact_diagnostic(values[k]) for k in sorted(keys)[:3]],
            }
            for key, keys, values in (
                ("added", b.keys() - a.keys(), b),
                ("absent", a.keys() - b.keys(), a),
            )
        }
    out["note"] = (
        "Above p90 is a regression candidate only. Cache state, scope, contention and toolchain can change. Absent diagnostics need not be fixed."
    )
    return out


# These are recorded path identities. Resolving symlinks today would silently
# merge, or lose, retired checkouts. Never print the local path in summaries.
CHECKOUT = """case when source='xtask' then coalesce(nullif(json_extract(context,'$.workspace_root'),''),json_extract(context,'$.cwd'))
when source in ('verify','devkit') then json_extract(context,'$.checkout') end"""


def checkout_id(path):
    if not path:
        return None
    return hashlib.sha256(path.encode()).hexdigest()[:20]


def inventory(db, project, source):
    # Group by job before joining. A retry must not multiply a command's cost.
    attempts = dict(
        db.execute(
            "select job,count(attempt) from runs indexed by jobs where source='agent' group by job"
        )
    )
    archived = dict(db.execute("select job,project from archive_jobs"))
    groups = defaultdict(Counter)
    roots = defaultdict(Counter)
    total = Counter()
    for product, kind, job, path, seconds in db.execute(
        f"""select project,source,job,{CHECKOUT},seconds
        from runs where source in ('devkit','xtask','verify')
        and (? is null or project=?) and (? is null or source=?)""",
        (project, project, source, source),
    ):
        key = (product, kind)
        counts = groups[key]
        counts["runs"] += 1
        counts["untimed"] += seconds is None
        counts["checkout_unknown"] += not path
        if path:
            roots[key][path] += 1
        counts["no_job_reference"] += not job
        counts["job_unresolved"] += bool(
            job and job not in attempts and job not in archived
        )
        counts["archive_only"] += job in archived and job not in attempts
        counts["archived"] += job in archived
        counts["terminal_only"] += attempts.get(job) == 0
        counts["one_attempt"] += attempts.get(job) == 1
        counts["multiple_attempts"] += attempts.get(job, 0) > 1
    rows = []
    for key, counts in sorted(groups.items()):
        total.update(counts)
        product, kind = key
        rows.append(
            {
                "project": product,
                "source": kind,
                **counts,
                "checkouts": len(roots[key]),
                "largest": [
                    {"checkout": checkout_id(p), "runs": n}
                    for p, n in roots[key].most_common(3)
                ],
                "next": command(
                    "history", "--project", product, "--source", kind, "--limit", 5
                ),
            }
        )
    return {
        "scope": "all recorded checkouts",
        "totals": dict(total),
        "groups": rows,
        "rejected_records_index_wide": db.execute(
            "select count(*) from gaps"
        ).fetchone()[0],
        "note": "Checkout IDs hash recorded paths. Missing references do not establish direct execution. Archived overlaps the attempt counts. Job IDs alone cannot distinguish retries. Retention and missing checkouts limit coverage. Keep drilldowns private.",
    }
