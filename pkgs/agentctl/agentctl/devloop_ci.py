"""GitHub Actions attempts, jobs and steps, fetched with the gh client."""

from __future__ import annotations

import json
import re
import subprocess

if __package__:
    from .devloop_store import SCHEMA, metric, put, stamp
else:
    from devloop_store import SCHEMA, metric, put, stamp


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
