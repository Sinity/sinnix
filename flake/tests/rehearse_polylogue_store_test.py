"""Which new-store releases the rehearsal refuses, with stand-in releases."""

import contextlib
import io
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import rehearse_polylogue_store as store  # noqa: E402

store.REFUSAL_SECONDS = 2
RELEASE = f"""#!{sys.executable}
import json, signal, sys, time
from pathlib import Path
home, STORE, REFUSAL = Path(sys.argv[2]), "{{store}}", {store.REFUSAL!r}
up, args = home / "up", sys.argv[3:]
if args[0] == "daemon":
    if (home / "archive/archive.json").read_text() != STORE:
        {{refuse}}
        print(f"{{{{home}}}}/archive/archive.json {{{{REFUSAL}}}}; choose another", file=sys.stderr)
        sys.exit(78)
    {{opening}}
    if "--until-idle" in args:
        sys.exit(0)
    signal.signal(signal.SIGTERM, lambda *_: (up.unlink(), sys.exit(0)))
    up.touch()
    while True: time.sleep(0.05)
elif not up.exists():
    sys.exit(1)
elif "--verify" in args:
    {{verify}}
    print(json.dumps(dict(value=dict(verification=dict(recovery=dict(complete=True),problems=[])))))
    sys.exit(0)
print(json.dumps({{{{"outcome": "ok"}}}}))
"""
COMPARE = f"""#!{sys.executable}
import sys
from pathlib import Path
old, new = (Path(p) / "archive/inputs.db" for p in sys.argv[1:])
sys.exit(old.read_text() != new.read_text())
"""
# What the candidate or the installed release does wrong, and what is said.
CASES = [
    ({}, {}, None),
    ({"refuse": "sys.exit(1)"}, {}, "ended with 1, not with its refusal"),
    ({"refuse": "sys.exit(78)"}, {}, "ended with 78, not with its refusal"),
    ({"refuse": "time.sleep(60)"}, {}, "does not refuse it"),
    ({"refuse": "(home / 'index/new').touch()"}, {}, "changed index, index/new"),
    ({"refuse": "(home / 'archive/segments/1').unlink()"}, {}, "archive/segments/1"),
    (
        {"refuse": "(home / 'archive/inputs.db').write_text('rows')"},
        {},
        "changed archive/inputs.db",
    ),
    ({"opening": "sys.exit(1)"}, {}, "the first opening ended with 1"),
    ({"opening": "'--until-idle' in args or sys.exit(3)"}, {}, "ended with 3"),
    (
        {"opening": "(home / 'archive/inputs.db').write_text('')"},
        {},
        "comparison ended with 1",
    ),
    ({"verify": "sys.exit(0)"}, {}, "need Polylogue with dev verify"),
    ({"verify": "sys.exit(1)"}, {}, "the verification ended with 1"),
    ({}, {"opening": "sys.exit(4)"}, "way back: the daemon ended with 4"),
]


def release(path, store_name, faults):
    parts = {"refuse": "pass", "opening": "pass", "verify": "pass"} | faults
    path.write_text(RELEASE.format(store=store_name, **parts))
    path.chmod(0o755)
    return path


def archive(home, store_name):
    (home / "archive/segments").mkdir(parents=True)
    (home / "index").mkdir()
    (home / "archive/archive.json").write_text(store_name)
    (home / "archive/inputs.db").write_text("rows")
    (home / "archive/segments/1").write_text("bytes")
    return home


for candidate, installed, reason in CASES:
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory)
        compare = base / "compare"
        compare.write_text(COMPARE)
        compare.chmod(0o755)
        said = ""
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            try:
                store.rehearse(
                    release(base / "candidate", "new", candidate),
                    release(base / "installed", "old", installed),
                    compare,
                    archive(base / "old-home", "old"),
                    archive(base / "new-home", "new"),
                    20,
                )
            except store.Refused as refused:
                said = str(refused)
        assert (reason in said) if reason else not said, (candidate, installed, said)
print(f"{len(CASES)} new-store rehearsals judged as expected")
