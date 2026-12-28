"""Check the declared operation's kernel limits without generating pressure."""

import json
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
    # A job with only I/O limits inherits both memory and swap policy.
    expected_values = {
        "memory.high": "max",
        "memory.max": "max",
        "memory.swap.max": "max",
    }
    for name, value in expected_values.items():
        assert limits[name] == value, (name, value, limits)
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
