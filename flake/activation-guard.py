"""Refuse a live activation that would stop the desktop session or a slice.

switch-to-configuration stops every unit whose definition disappears from
/etc/systemd, and a stopped slice takes everything inside it with it: on
2026-12-07 an activation that dropped the definitions of system.slice and
user-1000.slice ended the operator's session and every agent on the host.
This reads what the new generation's own `dry-activate` would stop or
restart, and which running slices' definitions it would remove (system
and user manager, compared from the two store paths), and
refuses before anything changes. A planned reboot window passes
SINNIX_SWITCH_ALLOW_DISRUPTION=1 (or uses `boot`, which activates nothing).

usage: activation-guard.py NEW_TOPLEVEL [CURRENT_TOPLEVEL]
       activation-guard.py --parse DRY_ACTIVATE_OUTPUT_FILE
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

# Units whose stop or restart ends the session, a slice's members, or the
# ability to log in again.
DISRUPTIVE = (
    re.compile(r".*\.slice"),
    re.compile(r"user@\d+\.service"),
    re.compile(r"user-runtime-dir@\d+\.service"),
    re.compile(r"session-.*\.scope"),
    re.compile(r"display-manager\.service"),
    re.compile(r"greetd\.service"),
    re.compile(r"systemd-logind\.service"),
    re.compile(r"dbus(-broker)?\.service"),
)
ACTIONS = {
    "would stop the following units:": "stop",
    "would restart the following units:": "restart",
}
OVERRIDE = "SINNIX_SWITCH_ALLOW_DISRUPTION"


def disruptive(unit: str) -> bool:
    return any(pattern.fullmatch(unit) for pattern in DISRUPTIVE)


def parse(output: str) -> list[tuple[str, str]]:
    """(action, unit) for every disruptive unit dry-activate names."""
    found = []
    for line in output.splitlines():
        line = line.strip()
        for prefix, action in ACTIONS.items():
            if line.startswith(prefix):
                units = [u.strip() for u in line[len(prefix) :].split(",")]
                found += [(action, u) for u in units if u and disruptive(u)]
    return found


def is_active(manager: str, unit: str) -> bool:
    command = [
        "systemctl",
        *(["--user"] if manager == "user" else []),
        "is-active",
        "--quiet",
        unit,
    ]
    return subprocess.run(command).returncode == 0


def removed_slices(
    current: Path, new: Path, manager: str, active=is_active
) -> list[str]:
    """Active slices the running generation defines and the new one does not.

    Compared from the two store paths, as switch-to-configuration compares
    them: a definition that disappears is a unit it stops.
    """

    def slices(root: Path) -> set[str]:
        directory = root / "etc/systemd" / manager
        return (
            {p.name for p in directory.glob("*.slice")} if directory.is_dir() else set()
        )

    return sorted(s for s in slices(current) - slices(new) if active(manager, s))


def main(argv: list[str]) -> int:
    if argv[:1] == ["--parse"]:
        problems = [f"{a} {u}" for a, u in parse(Path(argv[1]).read_text())]
        print("\n".join(problems))
        return 1 if problems else 0
    new = Path(argv[0]).resolve()
    current = Path(argv[1] if len(argv) > 1 else "/run/current-system").resolve()
    result = subprocess.run(
        ["sudo", "-n", str(new / "bin/switch-to-configuration"), "dry-activate"],
        capture_output=True,
        text=True,
    )
    output = result.stdout + result.stderr
    if result.returncode != 0:
        sys.stderr.write(output)
        print("sinnix activation guard: dry-activate failed; refusing", file=sys.stderr)
        return 2
    problems = [f"would {a} {u}" for a, u in parse(output)]
    for manager in ("system", "user"):
        problems += [
            f"would stop {manager} {s}: running, and its definition disappears"
            for s in removed_slices(current, new, manager)
        ]
    if not problems:
        print(
            "sinnix activation guard: no slice, session or login unit is stopped or restarted"
        )
        return 0
    report = "\n".join(f"  {p}" for p in problems)
    if os.environ.get(OVERRIDE) == "1":
        print(
            f"sinnix activation guard: {OVERRIDE}=1, proceeding despite:\n{report}",
            file=sys.stderr,
        )
        return 0
    print(
        "sinnix activation guard: refusing; this activation would end running "
        f"sessions or slices:\n{report}\n"
        "Keep those definitions in the configuration, or activate at the next "
        f"boot (`boot`), or set {OVERRIDE}=1 in a planned reboot window.",
        file=sys.stderr,
    )
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
