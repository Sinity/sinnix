"""Verify both stopped copies for migrations and the restarted copy for rebuilds."""

import os
import shutil
import subprocess as sp
import sys
import tempfile
from pathlib import Path

RELEASE = f"""#!{sys.executable}
import json, signal, sys, time
from pathlib import Path
home = Path(sys.argv[2])
starts, up = home / "starts", home / "up"
n = int(starts.read_text()) if starts.exists() else 0
if sys.argv[3] == "daemon":
    n += 1
    starts.write_text(str(n))
    if n == 2 and {{fault}} == "crash":
        sys.exit(3)
    signal.signal(signal.SIGTERM, lambda *_: (up.unlink(), sys.exit(0)))
    up.touch()
    while True: time.sleep(0.05)
elif sys.argv[3:5] == ["dev", "verify"]:
    if "--help" in sys.argv:
        sys.exit(2 if {{fault}} == "old" else 0)
    assert not up.exists() and Path(sys.argv[5]) == home
    assert sys.argv[6] == "--against" and "--json" in sys.argv
    before = Path(sys.argv[7]) / "archive"
    assert (before / "synthetic.db-wal").read_bytes() == b"committed"
    assert not (before / "synthetic.db-shm").exists()
    (home / f"checked-{{{{n}}}}").touch()
    if {{fault}} == "slow": time.sleep(2)
    if {{fault}} == "empty":
        print('{{{{}}}}')
        sys.exit(0)
    if {{fault}} == "refused": sys.exit(5)
    print(json.dumps(dict(recovery=dict(complete=n != {{fault}}), problems=[])))
elif not up.exists():
    sys.exit(1)
else:
    print(json.dumps(dict(outcome="ok")))
"""
CASES = [
    (None, None),
    ("slow", None),
    ("old", "need Polylogue with dev verify"),
    ("empty", "need Polylogue with dev verify"),
    ("refused", "verification ended with 5"),
    (1, "first start: incomplete archive"),
    (2, "second start: incomplete archive"),
    ("crash", "second start: the daemon ended with 3"),
]

for fault, refusal, rebuild in [
    *((fault, refusal, False) for fault, refusal in CASES),
    (None, None, True),
    (2, "second start: incomplete archive", True),
    ("crash", "second start: the daemon ended with 3", True),
]:
    with tempfile.TemporaryDirectory() as directory:
        lab = Path(directory)
        home = lab / "data/polylogue"
        (home / "archive").mkdir(parents=True)
        for suffix in ("", "-wal", "-shm"):
            (home / f"archive/synthetic.db{suffix}").write_bytes(b"committed")
        release = lab / "polylogue"
        release.write_text(RELEASE.format(fault=repr(fault)))
        release.chmod(0o755)
        # The builder's filesystem need not support reflinks.
        (lab / "bin").mkdir()
        copy = lab / "bin/cp"
        copy.write_text(f'#!/bin/sh\nshift\nexec {shutil.which("cp")} "$@"\n')
        copy.chmod(0o755)
        command = [sys.executable, sys.argv[1], release]
        command.extend(["1", "5"] if fault == "slow" else ["2"])
        if rebuild:
            command.append("--index-rebuild")
        result = sp.run(
            command,
            env={
                **os.environ,
                "LAB_STATE": directory,
                "PATH": f"{lab / 'bin'}:{os.environ['PATH']}",
            },
            capture_output=True,
            text=True,
        )
        if refusal is None:
            assert result.returncode == 0, result
            assert (home / "checked-1").exists() == (not rebuild)
            assert (home / "checked-2").exists()
            assert (home / "starts").read_text() == "2"
        else:
            assert result.returncode != 0 and refusal in result.stderr, (fault, result)
