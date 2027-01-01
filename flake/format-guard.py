"""Compare installed product formats before pinning or activating a generation."""

import json
import stat
import subprocess
import sys
import time
from pathlib import Path

BINARIES = {"polylogue": "polylogue", "sinex": "sinexd"}
SINEX_HOLD = Path("/var/lib/sinex-current/maintenance-hold")
CURRENT = Path("/run/current-system/sw")
ROLLBACK = Path("/nix/var/nix/profiles/system/sw")
MAX_AGE = 24 * 60 * 60
# Polylogue began its numbers again on 28 December 2026 without naming a store.
# Every release since then also counts the index's files, and none before did.
RESTARTED = "polylogue, numbered again in December 2026"
# The last numbers before that, the only ones the new series follows.
BEFORE_RESTART = {"authored": 11, "inputs": 7, "queries": 2, "vectors": 2}
DATABASE = (
    "postgresql:///sinex?host=/run/postgresql"
    "&options=-c%20default_transaction_read_only%3Don"
)


def package(root, name):
    # Both the host profile and a release's default output can be symlink joins.
    return (root / "bin" / BINARIES[name]).resolve(strict=True).parent.parent


def vector(root, name):
    path = root / "share" / name / "formats.json"
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    groups = ("durable", "rebuild")
    if name == "polylogue" and isinstance(data, dict) and "index" in data:
        groups += ("index",)
    if (
        not isinstance(data, dict)
        or set(data) - {"store"} != set(groups)
        or not all(isinstance(data[group], dict) for group in groups)
        or not data["durable"]
        or any(
            not key or type(value) is not int or value < 0
            for group in groups
            for key, value in data[group].items()
        )
        or ("store" in data and (type(data["store"]) is not str or not data["store"]))
    ):
        raise ValueError(f"invalid product format versions at {path}")
    if "index" in data:
        data.setdefault("store", RESTARTED)
    return data


def classify(old, new):
    if old is None or new is None:
        return "UNKNOWN"
    # The numbers count from the named store; without a name, the first one.
    if old.get("store") != new.get("store"):
        return "NEW STORE"
    if old["durable"] != new["durable"]:
        return "MIGRATION"
    if any(old.get(group) != new.get(group) for group in ("rebuild", "index")):
        return "REBUILD"
    return "SAFE"


def extent_change(previous, candidate):
    """The writer installs only an index both releases understand.

    Compare the shipped SQL itself. The first release accepts either
    layout. Only the subsequent release installs it on open.
    """

    def definition(package):
        directory = package / "share/polylogue"
        install = directory / "install/long_extent.sql"
        if install.is_file():
            return install.read_bytes(), True
        reader = directory / "long_extent.sql"
        return (reader.read_bytes() if reader.is_file() else None), False

    before, installed = definition(previous)
    after, installing = definition(candidate)
    if (installed or installing) and before != after:
        raise ValueError(
            "polylogue long extent index needs a release that accepts both layouts "
            "before the writer or a rollback can be used"
        )
    # A rollback to a reader leaves any installed index in place. The
    # reader package alone cannot tell us whether a writer ran earlier.
    # Prove a reader downgrade on the actual snapshot before activation.
    return (installing and not installed) or (before is not None and before != after)


def unchanged_archive(deployed, rollback, candidate):
    """A bounded restart can qualify only known, unchanged durable formats."""
    new = vector(candidate, "polylogue")
    return all(
        classify(vector(previous, "polylogue"), new) in ("SAFE", "REBUILD")
        for previous in (deployed, rollback)
    )


def fallen(old, new):
    """Durable formats whose number falls inside one store."""
    if classify(old, new) != "MIGRATION":
        return []
    return sorted(
        key
        for key, value in new["durable"].items()
        if value < old["durable"].get(key, 0)
    )


def require_order(old, new):
    """Polylogue's restart is one step in one direction."""
    if old is None or new is None:
        return
    stores = (old.get("store"), new.get("store"))
    if stores == (RESTARTED, None):
        raise ValueError(
            "polylogue would return to a release from before its formats were"
            " numbered again, which cannot open the running release's archive."
            " Go back by activating the previous system itself (docs/labd.md)"
        )
    if stores == (None, RESTARTED) and old["durable"] != BEFORE_RESTART:
        raise ValueError(
            "polylogue's new numbering follows only the last formats before it,"
            f" {BEFORE_RESTART}, not {old['durable']}"
        )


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


def read_receipt(name):
    root = subprocess.check_output([CURRENT / "bin/labd", "root"], text=True).strip()
    path = Path(root) / "receipts" / f"{name}.json"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        return None
    return json.loads(path.read_text())


def rehearsed(name, deployed, rollback, candidate):
    return matches(read_receipt(name), deployed, rollback, candidate, time.time())


def require_store_rehearsal(name, toplevel, deployed, rollback, candidate):
    """A new store needs its own rehearsal, of the archive this system uses.

    The upgrade rehearsal converts a copy of the live archive, which a new
    store refuses to open, so its receipt proves nothing here.
    """
    receipt = read_receipt(f"{name}-store")
    if not matches(receipt, deployed, rollback, candidate, time.time()):
        raise ValueError(
            f"{name} is a new store and needs a rehearsal of its own within 24h"
            " (labd rehearse-store)"
        )
    inventory = json.loads((toplevel / "etc/sinnix/runtime-inventory.json").read_text())
    configured = inventory[name]["archiveRoot"]
    if configured != receipt.get("archive") or configured == receipt.get("old_archive"):
        raise ValueError(
            f"{name} would use {configured}, but the rehearsed new archive is"
            f" {receipt.get('archive')}"
        )


def require_start(candidate):
    """Ask the candidate itself whether it would start on the live database.

    Its declarations can differ under one schema number, which the format
    versions do not show. This is the check sinexd makes before it starts; the
    connection can only read.
    """
    result = subprocess.run(
        [
            CURRENT / "bin/runuser",
            "-u",
            "sinex",
            "--",
            candidate / "bin/sinexd",
            "admin",
            "schema",
            "--database",
            DATABASE,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise ValueError(
            f"sinex candidate would not start: {result.stderr.strip() or result.returncode}"
        )
    print(f"sinex start check: {result.stdout.strip()}", flush=True)


def check(name, root, *, activate):
    candidate = package(root, name)
    deployed = package(CURRENT, name)
    rollback = package(ROLLBACK, name)
    new = vector(candidate, name)
    upgrade = new_store = False
    for role, previous in (("deployed", deployed), ("rollback", rollback)):
        old = vector(previous, name)
        verdict = "SAFE" if previous == candidate else classify(old, new)
        if (
            name == "polylogue"
            and extent_change(previous, candidate)
            and verdict == "SAFE"
        ):
            verdict = "REBUILD"
        print(f"{name} {role} {verdict} {previous} -> {candidate}", flush=True)
        if verdict != "SAFE":
            print(f"  {old or 'unknown'} -> {new or 'unknown'}", flush=True)
            if verdict == "NEW STORE":
                new_store = True
            else:
                upgrade = True
    if candidate != deployed and new is None:
        raise ValueError(f"{name} candidate lacks share/{name}/formats.json")
    require_order(vector(deployed, name), new)
    # The live data has the running release's formats. Only the generation that
    # wrote the older ones may be asked for again.
    if candidate != rollback and (keys := fallen(vector(deployed, name), new)):
        raise ValueError(f"{name} would go back in format: {', '.join(keys)}")
    if activate and new_store:
        require_store_rehearsal(name, root.parent, deployed, rollback, candidate)
    if activate and upgrade and not rehearsed(name, deployed, rollback, candidate):
        raise ValueError(
            f"{name} needs a successful lab rehearsal of this transition within 24h"
        )
    # A new schema number needs its upgrade first, which the rehearsal ran.
    # With the number unchanged, the candidate must accept the database as is.
    if (
        activate
        and name == "sinex"
        and candidate != deployed
        and new["durable"] == (vector(deployed, name) or {}).get("durable")
    ):
        require_start(candidate)


def main(args):
    if len(args) == 3 and args[0] == "update" and args[1] in BINARIES:
        check(args[1], Path(args[2]), activate=False)
    elif len(args) == 2 and args[0] == "activate":
        if SINEX_HOLD.exists():
            raise ValueError(f"Sinex maintenance hold: {SINEX_HOLD} exists")
        for name in BINARIES:
            check(name, Path(args[1]) / "sw", activate=True)
    else:
        raise ValueError("expected update PRODUCT PACKAGE or activate TOPLEVEL")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"format guard refused: {error}")
