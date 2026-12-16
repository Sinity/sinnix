"""Compare installed product formats before pinning or activating a generation."""

import json
import stat
import subprocess
import sys
import time
from pathlib import Path

BINARIES = {"polylogue": "polylogue", "sinex": "sinexd"}
CURRENT = Path("/run/current-system/sw")
ROLLBACK = Path("/nix/var/nix/profiles/system/sw")
MAX_AGE = 24 * 60 * 60


def package(root, name):
    # Both the host profile and a release's default output can be symlink joins.
    return (root / "bin" / BINARIES[name]).resolve(strict=True).parent.parent


def vector(root, name):
    path = root / "share" / name / "formats.json"
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    if (
        not isinstance(data, dict)
        or set(data) != {"durable", "rebuild"}
        or not all(isinstance(group, dict) for group in data.values())
        or not data["durable"]
        or any(
            not key or type(value) is not int or value < 0
            for group in data.values()
            for key, value in group.items()
        )
    ):
        raise ValueError(f"invalid product format versions at {path}")
    return data


def classify(old, new):
    if old is None or new is None or old["durable"] != new["durable"]:
        return "IRREVERSIBLE"
    if old["rebuild"] != new["rebuild"]:
        return "REBUILD"
    return "SAFE"


def matches(receipt, deployed, rollback, candidate, now):
    if not isinstance(receipt, dict):
        return False
    completed = receipt.get("completed")
    return (
        type(completed) in (int, float)
        and 0 <= now - completed <= MAX_AGE
        and receipt.get("rollback") == str(rollback)
        and (
            receipt.get("deployed") == str(deployed)
            or (deployed == candidate and receipt.get("deployed") == str(rollback))
        )
        and receipt.get("candidate") == str(candidate)
    )


def rehearsed(name, deployed, rollback, candidate):
    root = subprocess.check_output([CURRENT / "bin/labd", "root"], text=True).strip()
    path = Path(root) / "receipts" / f"{name}.json"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        return False
    return matches(
        json.loads(path.read_text()), deployed, rollback, candidate, time.time()
    )


def check(name, root, *, activate):
    candidate = package(root, name)
    deployed = package(CURRENT, name)
    rollback = package(ROLLBACK, name)
    new = vector(candidate, name)
    requires_lab = False
    for role, previous in (("deployed", deployed), ("rollback", rollback)):
        old = vector(previous, name)
        verdict = "SAFE" if previous == candidate else classify(old, new)
        print(f"{name} {role} {verdict} {previous} -> {candidate}", flush=True)
        if verdict != "SAFE":
            print(f"  {old or 'unknown'} -> {new or 'unknown'}", flush=True)
            requires_lab = True
    if candidate != deployed and new is None:
        raise ValueError(f"{name} candidate lacks share/{name}/formats.json")
    if activate and requires_lab and not rehearsed(name, deployed, rollback, candidate):
        raise ValueError(
            f"{name} needs a successful lab rehearsal of this transition within 24h"
        )


def main(args):
    if len(args) == 3 and args[0] == "update" and args[1] in BINARIES:
        check(args[1], Path(args[2]), activate=False)
    elif len(args) == 2 and args[0] == "activate":
        for name in BINARIES:
            check(name, Path(args[1]) / "sw", activate=True)
    else:
        raise ValueError("expected update PRODUCT PACKAGE or activate TOPLEVEL")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"format guard refused: {error}")
