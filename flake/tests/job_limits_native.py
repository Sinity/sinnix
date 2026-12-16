"""Check the declared operation's kernel limits without generating pressure."""

import json
import os
import sys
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
    # Read just this operation's samples. Walking every operation's retained
    # outcomes inside the IO-throttled probe can consume its entire deadline.
    sys.path[:0] = [
        str(Path(__file__).resolve().parents[2] / "pkgs" / package)
        for package in ("agentctl", "sinnix-lib")
    ]
    from agentctl import config, resources

    host = config.load_config()
    project = os.environ["AGENTCTL_PROJECT_ID"]
    operation = os.environ["AGENTCTL_OPERATION"]
    history = resources.successes(host, project, [operation])[operation]
    bounds = resources.derive(host.resource_policy, history)
    budget, maximum, expected = bounds.budget, bounds.maximum, bounds.expected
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
