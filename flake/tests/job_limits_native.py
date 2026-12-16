"""Check the declared operation's kernel limits without generating pressure."""

import json
import os
import subprocess
from pathlib import Path


def main():
    entry = next(
        line
        for line in Path("/proc/self/cgroup").read_text().splitlines()
        if line.startswith("0::")
    )
    group = entry.removeprefix("0::")
    root = Path("/sys/fs/cgroup") / group.lstrip("/")
    limits = {
        name: (root / name).read_text().strip()
        for name in (
            "memory.high",
            "memory.max",
            "memory.swap.max",
            "io.max",
        )
    }
    operations = json.loads(
        subprocess.check_output(
            [
                "agentctl",
                "project",
                "operations",
                os.environ["AGENTCTL_PROJECT_ID"],
                "--json",
            ]
        )
    )
    bounds = next(
        op["resources"]
        for op in operations
        if op["name"] == os.environ["AGENTCTL_OPERATION"]
    )
    budget, maximum, expected = (
        bounds[key] for key in ("budget", "maximum", "expected")
    )
    expected_values = {
        "memory.high": min(budget, maximum),
        "memory.max": maximum,
        "memory.swap.max": min(budget, max(0, maximum - expected)),
    }
    for name, amount in expected_values.items():
        assert int(limits[name]) == amount * 2**20, (name, amount, limits, bounds)
    devices = [
        dict(field.split("=", 1) for field in line.split()[1:])
        for line in limits["io.max"].splitlines()
    ]
    assert any(
        row.get("rbps") == "20000000" and row.get("wbps") == "20000000"
        for row in devices
    ), limits
    print(json.dumps({"status": "passed", "cgroup": group, "limits": limits}))


if __name__ == "__main__":
    main()
