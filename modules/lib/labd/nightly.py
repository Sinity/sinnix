"""The measurement pool drains disposable jobs and excludes new ones."""

from datetime import datetime
import json
import subprocess as sp
import sys

jobs = [sys.argv[1], "job"]
now = datetime.now()
end = now.replace(hour=5, minute=0, second=0, microsecond=0)
if not 3 <= now.hour < 5:
    sys.exit("Full is outside the 03:00–05:00 measurement window")
record = json.loads(
    sp.check_output(
        [*jobs, "start", "--if-idle", "--json", "polylogue", "bench", "--", "full"]
    )
)
if record.get("skipped"):
    sys.exit("Full skipped because another benchmark is active")
identity = [str(record["task_id"]), "--job-id", record["job_id"]]
try:
    result = sp.run(
        [*jobs, "wait", *identity, "--timeout-seconds", "7200"],
        timeout=max(0, (end - datetime.now()).total_seconds()),
    )
except sp.TimeoutExpired:
    sp.run([*jobs, "cancel", *identity, "--reason", "05:00 Full cutoff"], check=True)
    sys.exit("VERDICT FAIL Full exceeded the measurement window")
sys.exit(result.returncode)
