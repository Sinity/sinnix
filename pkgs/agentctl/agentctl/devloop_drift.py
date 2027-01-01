"""Slowdowns against a fixed reference, which a rolling median hides.

A rolling baseline follows a stage that slows down a little at a time, and the
slow-job hint needs a minute more than usual. Here a stage is compared with 15
runs that somebody chose once and gave a reason for.

A class is one stage of one operation. For stages that compile, runs belong
together when they rebuilt a similar number of units: a band is 8 to 15 units,
16 to 31 and so on. Stages that compile nothing are split only into runs of
everything and runs with arguments: exact arguments would seldom repeat.

It only reports. The references are authored, unlike the index beside them, so
they live in an append-only file of their own. The last one of a class counts.
"""

from __future__ import annotations

import json
import math
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime

if __package__:
    from . import devloop_analysis as analysis
else:
    import devloop_analysis as analysis

REFERENCE = 15
WINDOW = 6
SLOW = 4
# Below this, waiting and other load decide a build's time, not its units.
FEWEST_UNITS = 8
# Time grew with units^0.23 to units^0.68 in the products' stages. A fixed value
# in between did better on planted series than one fitted to 15 noisy runs.
GROWTH = 0.5
PLAIN = (
    "test selection",
    "test setup",
    "test listing",
    "test report",
    "fmt",
    "boundaries",
    "workspace-hack",
    "ignored errors",
)
# Their jobs repeat the same work, so the job's CPU time can be compared.
# What a `test` job runs differs each time.
REPEATED = ("check", "lint", "compile")
FEW = "not enough runs yet"
CALIBRATION = (
    "Advisory. The 2 % false alarms per 40 runs come from planted series on the "
    "spread of 165 real stage times and are not yet confirmed on real sequences."
)


def limit(seconds):
    """Above this a run is slow; short stages need a larger factor."""
    usual = statistics.median(seconds)
    p90 = sorted(seconds)[math.ceil(0.9 * len(seconds)) - 1]
    if usual >= 45:
        return max(p90, 2 * usual, usual + 90)
    return max(p90, 3 * usual, usual + 10)


def scaled(run, units):
    """The run's time as if it had rebuilt this many units."""
    if not units or not run["units"]:
        return run["seconds"]
    return run["seconds"] * (units / run["units"]) ** GROWTH


def judge(reference, later):
    """State, slow flags of the later runs, and where the present alarm began."""
    units = middle(reference, "units")
    top = limit([scaled(r, units) for r in reference])
    slow = [scaled(r, units) > top for r in later]
    began = None
    for i in range(len(slow)):
        window = range(max(0, i - WINDOW + 1), i + 1)
        if sum(slow[j] for j in window) < SLOW:
            began = None
        elif began is None:
            began = next(j for j in window if slow[j])
    if began is not None:
        return "slower", top, began
    return ("no change seen" if len(later) >= WINDOW else FEW), top, None


def middle(runs, field):
    values = [r[field] for r in runs if r.get(field) is not None]
    return statistics.median(values) if values else None


def job_cpu(db, job):
    """Only one attempt and one nested run can own the job's CPU time."""
    row = db.execute(
        """select max(m.value) from runs r left join metrics m
           on m.run=r.id and m.name='cpu_usage_nsec'
           where r.job=? and r.source in ('agent','devkit')
           having count(*) filter (where r.source='agent')=1
              and count(*) filter (where r.source='devkit')=1""",
        (job,),
    ).fetchone()
    return row[0] / 1e9 if row and row[0] is not None else None


def completed(db, project, recent=False):
    """Read the selected devkit runs once, in chronological order."""
    query = """select * from runs where source='devkit' and started is not null
        and status in ('passed','failed')"""
    params = (project,) if project else ()
    if project:
        query += " and project=?"
    if recent:
        # Seek from the newest end of the timing index before loading metrics.
        return db.execute(
            query + " order by started desc,id desc limit 60", params
        ).fetchall()[::-1]
    return db.execute(query + " order by started,id", params)


def classes(db, project=None, *, sample=None):
    """Comparable stage times by class, oldest first."""
    found = defaultdict(list)
    for row in completed(db, project) if sample is None else sample:
        c = analysis.context(row)
        built = defaultdict(int)
        for b in c.get("builds") or ():
            built[b["stage"]] += b["rebuilt"]
        timed = db.execute(
            "select name,value from metrics where run=? and unit='s' order by position",
            (row["id"],),
        ).fetchall()
        if row["status"] == "failed":
            # Validation can continue after a failed stage. Older runs
            # recorded only that the last stage did not finish.
            failure = c.get("failure") or ""
            stop = next(
                (
                    i
                    for i, (name, _) in enumerate(timed)
                    if failure.startswith(name + ":")
                ),
                len(timed) - 1,
            )
            timed = timed[:stop]
        seconds = defaultdict(float)
        for name, value in timed:
            seconds[name] += value
        for stage, value in seconds.items():
            units = built.get(stage)
            if units is not None:
                if units < FEWEST_UNITS or value <= 0:
                    continue
                low = 2 ** int(math.log2(units))
                work = f"{low} to {2 * low - 1} units"
            elif stage in PLAIN and c.get("args") is not None:
                work = "everything" if c["args"] == "[]" else "a selection"
            else:
                continue
            repeated = units is not None and row["operation"] in REPEATED
            found[row["project"], row["operation"], stage, work].append(
                {
                    "run": row["id"],
                    "started": row["started"],
                    "revision": row["revision"],
                    "session": row["session"],
                    "seconds": value,
                    "units": units,
                    "cpu": job_cpu(db, row["job"]) if repeated else None,
                }
            )
    return found


def ident(key):
    return analysis.checkout_id(json.dumps(key))[:10]


def references(path):
    """Every reference by class, oldest first."""
    kept = defaultdict(list)
    if path.exists():
        for line in path.read_text().splitlines():
            entry = json.loads(line)
            kept[entry["class"]].append(entry)
    return kept


def choose(db, path, wanted, reason, until=None, project=None):
    """Fix the last 15 runs of a class up to `until` as its reference."""
    if not (reason or "").strip():
        raise ValueError("a reference needs a --reason")
    for key, runs in classes(db, project).items():
        if ident(key) != wanted:
            continue
        runs = [r for r in runs if until is None or r["started"] <= until][-REFERENCE:]
        if len(runs) < REFERENCE:
            raise ValueError(f"{FEW}: {len(runs)} of {REFERENCE}")
        entry = {
            "class": wanted,
            "key": key,
            "chosen_at": time.time(),
            "reason": reason,
            "revision": runs[-1]["revision"],
            "runs": [
                {
                    field: r[field]
                    for field in ("run", "started", "seconds", "units", "cpu")
                }
                for r in runs
            ],
        }
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("a") as out:
            out.write(json.dumps(entry) + "\n")
        return entry
    raise ValueError(f"no class {wanted}; list them with drift --all")


def cause(reference, recent):
    """Whether the job's CPU time rose with the elapsed time."""
    before, now = middle(reference, "cpu"), middle(recent, "cpu")
    if not before or not now:
        return "unknown: no comparable CPU time"
    units, new = middle(reference, "units"), middle(recent, "units")
    work = math.log(now / before * (units / new) ** GROWTH)
    elapsed = statistics.median(scaled(r, units) for r in recent)
    total = math.log(elapsed / middle(reference, "seconds"))
    return (
        "work: CPU time rose as well"
        if work >= total / 2
        else "host: CPU time did not rise with it"
    )


def side(runs):
    units = [r["units"] for r in runs if r["units"] is not None]
    seconds, cpu = middle(runs, "seconds"), middle(runs, "cpu")
    return {
        "runs": len(runs),
        "seconds": None if seconds is None else round(seconds, 2),
        "units": [min(units), statistics.median(units), max(units)] if units else None,
        "cpu_seconds": None if cpu is None else round(cpu, 1),
    }


def when(stamp):
    return datetime.fromtimestamp(stamp).astimezone().isoformat(timespec="seconds")


def batch(sample, project):
    """One bounded review of failed work and possible repeats, without running a job."""
    failed = [r for r in sample if r["status"] == "failed"]
    timed = [r["seconds"] for r in failed if r["seconds"] is not None]
    return {
        "project": project,
        "devkit_runs": len(sample),
        "latest": sample[-1]["id"] if sample else None,
        "by_operation": Counter(r["operation"] for r in sample),
        "failures": {
            "by_operation": Counter(r["operation"] for r in failed),
            "timed": len(timed),
            "run_seconds": round(sum(timed), 3),
            "latest": analysis.command("profile", failed[-1]["id"]) if failed else None,
        },
        "repeats": analysis.repeat_cost(sample, project),
    }


def report(db, path, project=None, every=False, *, recent_only=False):
    """The calibration and counts first, then slower classes, then the rest."""
    chosen = references(path)
    sample = completed(db, project, recent=True) if recent_only else None
    rows = []
    for key, runs in classes(db, project, sample=sample).items():
        name = ident(key)
        row = dict(
            zip(("project", "operation", "stage", "work"), key, strict=True), id=name
        )
        if name not in chosen:
            row["state"] = FEW if len(runs) < REFERENCE else "no reference chosen"
            row["now"] = side(runs[-REFERENCE:])
            rows.append(row)
            continue
        entry = chosen[name][-1]
        reference = entry["runs"]
        later = [r for r in runs if r["started"] > reference[-1]["started"]]
        state, top, began = judge(reference, later)
        recent = later[-WINDOW:]
        row |= {
            "state": state,
            "reference": side(reference)
            | {
                "revision": entry["revision"],
                "reason": entry["reason"],
                "chosen_at": when(entry["chosen_at"]),
                "earlier_references": len(chosen[name]) - 1,
            },
            "now": side(recent),
            "limit_seconds": round(top, 1),
            "limit_units": middle(reference, "units"),
        }
        if began is not None and recent_only:
            # The slowdown may predate the sample. Leave dating it to full drift.
            row["next"] = analysis.command("drift", "--project", project)
        elif began is not None:
            first = later[began]
            good = later[began - 1] if began else entry
            slow = [r for r in later[began:] if scaled(r, row["limit_units"]) > top]
            row["cause"] = cause(reference, slow[-WINDOW:])
            # Where the present alarm begins. Runs vary, so the change that
            # caused it can be some runs earlier or later.
            row["first_over_limit"] = {
                "run": first["run"],
                "at": when(first["started"]),
                "revision": first["revision"],
                "session": first["session"],
                "last_before": good["revision"],
            }
            row["control"] = (
                f"one matched pair of {key[1]} on a quiet host, same arguments and target state: "
                f"{good['revision']} against {first['revision']}"
            )
        rows.append(row)
    counts = Counter(row["state"] for row in rows)
    order = ("slower", "no change seen", "no reference chosen", FEW)
    summary = {"calibration": CALIBRATION, "classes": {s: counts[s] for s in order}}
    if recent_only:
        summary["batch"] = batch(sample, project)
        order = ("slower",)
    yield summary
    for state in order:
        for row in rows:
            chosen_few = state == FEW and "reference" not in row
            if row["state"] == state and (every or not chosen_few):
                yield row
