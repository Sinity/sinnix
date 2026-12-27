"""Try a Polylogue release that brings a new store, inside a lab.

Such a release does not convert the old archive. It passes only if it refuses
a copy of the old archive and leaves it as it was, opens the new archive and
serves from it, a comparison program finds nothing missing between the two, and
the installed release still serves from the old one, which is the way back.
"""

import hashlib
import os
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

from rehearse_polylogue import Refused, Release

# Polylogue uses this status only for an archive that the build does not open.
REFUSAL_STATUS = 78
REFUSAL = "does not describe an archive of this Polylogue version; it is left as it was"
REFUSAL_SECONDS = 120


def listing(home):
    """Every entry of the archive and its index, so a new or missing one shows.

    Only the kernel sets a change time, so equal size and times mean that a
    file was not written. The databases and archive.json are also hashed.
    """
    found = {}
    for part in ("archive", "index"):
        for path in [home / part, *(home / part).rglob("*")]:
            info = path.lstat()
            facts = [info.st_ino, info.st_mode, info.st_size]
            facts += [info.st_mtime_ns, info.st_ctime_ns]
            if part == "archive" and (
                ".db" in path.name or path.name == "archive.json"
            ):
                with path.open("rb") as file:
                    facts.append(hashlib.file_digest(file, "sha256").hexdigest())
            found[str(path.relative_to(home))] = facts
    return found


def refuse_old(binary, home, work):
    before = listing(home)
    try:
        reply = sp.run(
            [str(binary), "--archive", str(home), "daemon", "--no-sources"],
            cwd=work,
            capture_output=True,
            text=True,
            timeout=REFUSAL_SECONDS,
        )
    except sp.TimeoutExpired:
        raise Refused("old archive: the candidate does not refuse it") from None
    if reply.returncode != REFUSAL_STATUS or REFUSAL not in reply.stderr:
        raise Refused(
            f"old archive: the candidate ended with {reply.returncode}, not with"
            f" its refusal: {reply.stderr.strip()[-300:]}"
        )
    after = listing(home)
    changed = sorted(
        name
        for name in before.keys() | after.keys()
        if before.get(name) != after.get(name)
    )
    if changed:
        raise Refused(f"old archive: the refusal changed {', '.join(changed[:5])}")
    print(f"old archive: refused, {len(before)} entries unchanged", flush=True)


def finish(what, command, work, seconds):
    began = time.monotonic()
    try:
        code = sp.run([*map(str, command)], cwd=work, timeout=seconds).returncode
    except sp.TimeoutExpired:
        raise Refused(f"{what} does not end in time") from None
    if code:
        raise Refused(f"{what} ended with {code}")
    print(f"{what} passed in {time.monotonic() - began:.0f} s", flush=True)


def rehearse(candidate, deployed, comparison, old, new, seconds):
    work = Path(tempfile.mkdtemp())
    refuse_old(candidate, old, work)
    release = Release(candidate, new, work, seconds)
    try:
        finish(
            "new archive: the first opening",
            [*release.command, "daemon", "--until-idle", "--no-sources"],
            work,
            seconds,
        )
        release.serve("new archive", verify=True)
        # After the candidate worked on it, so its own losses would show too.
        finish("comparison", [comparison, old, new], work, seconds)
        # Last, because the installed release may write to the old archive.
        release = Release(deployed, old, work, seconds)
        release.serve("way back")
    except Refused:
        if release.log.exists():
            sys.stderr.write(release.log.read_text(errors="replace")[-4000:])
        raise


def main(candidate, deployed, comparison, seconds):
    began = time.monotonic()
    os.environ.setdefault("XDG_RUNTIME_DIR", tempfile.mkdtemp())
    lab = Path(os.environ["LAB_STATE"])
    try:
        rehearse(
            Path(candidate),
            Path(deployed),
            Path(comparison),
            lab / "data/polylogue",
            lab / "new/data/polylogue",
            int(seconds),
        )
    except Refused as refused:
        sys.exit(f"VERDICT FAIL rehearse-store {refused}")
    print(f"VERDICT PASS rehearse-store {time.monotonic() - began:.0f}s", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
