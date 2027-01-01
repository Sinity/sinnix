"""Exercise the same package joins and activation guard used by switch."""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("guard", sys.argv[1])
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def fixture(root, version, index, name="polylogue"):
    binary = root / "bin" / guard.BINARIES[name]
    binary.parent.mkdir(parents=True)
    binary.touch()
    path = root / "share" / name / "formats.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"durable": {"inputs": version}, "rebuild": {"index": index}})
    )
    return root


def expect_refusal(candidate, reason):
    try:
        guard.check("polylogue", candidate, activate=True)
    except ValueError as error:
        assert reason in str(error), error
    else:
        raise AssertionError(f"activation allowed without {reason}")


with tempfile.TemporaryDirectory() as directory:
    base = Path(directory).resolve()
    guard.SINEX_HOLD = base / "maintenance-hold"
    guard.SINEX_HOLD.touch()
    try:
        guard.main(["activate", str(base)])
    except ValueError as error:
        assert "maintenance hold" in str(error)
    else:
        raise AssertionError("activation allowed during Sinex maintenance")
    guard.SINEX_HOLD.unlink()
    deployed = fixture(base / "deployed", 5, 1)
    candidate = fixture(base / "candidate", 6, 2)
    rebuild = fixture(base / "rebuild", 5, 2)
    same = fixture(base / "same", 5, 1)
    assert guard.unchanged_archive(deployed, same, rebuild)
    assert not guard.unchanged_archive(deployed, candidate, rebuild)
    assert not guard.unchanged_archive(candidate, deployed, rebuild)
    assert guard.unchanged_archive(deployed, same, same)
    assert guard.unchanged_archive(deployed, rebuild, rebuild)
    assert not guard.unchanged_archive(deployed, base / "unknown", rebuild)
    guard.CURRENT = guard.ROLLBACK = deployed
    guard.subprocess.check_output = lambda *args, **kwargs: str(base)
    reader = fixture(base / "reader", 5, 1)
    writer = fixture(base / "writer", 5, 1)
    accepts = reader / "share/polylogue/long_extent.sql"
    installs = writer / "share/polylogue/install/long_extent.sql"
    installs.parent.mkdir()
    accepts.write_text("CREATE INDEX optional ON example(key)")
    installs.write_bytes(accepts.read_bytes())
    guard.check("polylogue", reader, activate=True)
    expect_refusal(writer, "accepts both layouts")
    guard.CURRENT = reader
    expect_refusal(writer, "accepts both layouts")
    guard.ROLLBACK = reader
    expect_refusal(writer, "lab rehearsal")
    assert guard.unchanged_archive(reader, reader, writer)
    with patch.object(guard, "rehearsed", return_value=True):
        guard.check("polylogue", writer, activate=True)
    guard.CURRENT = writer
    guard.check("polylogue", reader, activate=True)
    expect_refusal(deployed, "accepts both layouts")
    # Once both profiles point to the reader, the writer is invisible.
    # The archive can still carry its index on the second rollback.
    guard.CURRENT = guard.ROLLBACK = reader
    expect_refusal(deployed, "lab rehearsal")
    with patch.object(guard, "rehearsed", return_value=True):
        guard.check("polylogue", deployed, activate=True)
    guard.CURRENT = writer
    accepts.write_text("CREATE UNIQUE INDEX optional ON example(key)")
    expect_refusal(reader, "accepts both layouts")
    guard.CURRENT = guard.ROLLBACK = deployed
    joined = base / "joined"
    (joined / "bin").mkdir(parents=True)
    (joined / "bin/polylogue").symlink_to(candidate / "bin/polylogue")
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        guard.main(["update", "polylogue", str(joined)])
        guard.main(["update", "polylogue", str(rebuild)])
        guard.check("polylogue", same, activate=True)
    assert "deployed MIGRATION" in output.getvalue()
    assert "deployed REBUILD" in output.getvalue()
    assert "deployed SAFE" in output.getvalue()
    expect_refusal(joined, "lab rehearsal")
    expect_refusal(rebuild, "lab rehearsal")
    guard.ROLLBACK = candidate
    expect_refusal(same, "lab rehearsal")
    guard.ROLLBACK = deployed
    receipt = {
        "deployed": str(deployed),
        "rollback": str(deployed),
        "candidate": str(candidate),
        "completed": 100,
    }
    assert guard.matches(receipt, deployed, deployed, candidate, 101)
    assert not guard.matches(receipt, deployed, deployed, same, 101)
    assert not guard.matches(receipt, same, deployed, candidate, 101)
    assert not guard.matches(receipt, deployed, deployed, candidate, 99)
    assert not guard.matches(
        receipt, deployed, deployed, candidate, 101 + guard.MAX_AGE
    )
    (deployed / "share/polylogue/formats.json").unlink()
    guard.check("polylogue", deployed, activate=True)
    with contextlib.redirect_stdout(output):
        expect_refusal(candidate, "lab rehearsal")
    assert "deployed UNKNOWN" in output.getvalue()
    with patch.object(
        guard, "rehearsed", lambda _, *args: guard.matches(receipt, *args, 101)
    ):
        guard.check("polylogue", candidate, activate=True)
        # test-system changed the running system but left the profile behind.
        guard.CURRENT = candidate
        guard.check("polylogue", candidate, activate=True)
        guard.ROLLBACK = rebuild
        expect_refusal(candidate, "lab rehearsal")
    guard.CURRENT = guard.ROLLBACK = deployed
    (candidate / "share/polylogue/formats.json").unlink()
    expect_refusal(candidate, "lacks")

# Numbers count from a named store. Another store is not an upgrade in place,
# whichever way its numbers lie, and inside one store none may fall.
with tempfile.TemporaryDirectory() as directory:
    base = Path(directory).resolve()

    def stored(name, version, store=None):
        root = fixture(base / name, version, 1)
        if store is not None:
            path = root / "share/polylogue/formats.json"
            path.write_text(json.dumps(json.loads(path.read_text()) | {"store": store}))
        return root

    old, older = stored("old", 11), stored("older", 10)
    first, second = stored("first", 1, "fixture-1"), stored("second", 2, "fixture-1")
    guard.CURRENT = guard.ROLLBACK = old
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        guard.check("polylogue", first, activate=False)
    assert output.getvalue().count("NEW STORE") == 2
    assert "MIGRATION" not in output.getvalue()
    with (
        contextlib.redirect_stdout(output),
        patch.object(guard, "rehearsed", lambda *_: True),
    ):
        # An upgrade's receipt does not cover a new store.
        with patch.object(guard, "read_receipt", lambda _: None):
            expect_refusal(first, "rehearsal of its own")
        for activate in (False, True):
            try:
                guard.check("polylogue", older, activate=activate)
            except ValueError as error:
                assert "go back in format: inputs" in str(error), error
            else:
                raise AssertionError("a format number fell inside one store")
        # The generation to roll back to is not refused for its lower number.
        guard.CURRENT, guard.ROLLBACK = old, older
        guard.check("polylogue", older, activate=True)
        # Later upgrades inside the new store keep the present rules.
        guard.CURRENT = guard.ROLLBACK = first
        guard.check("polylogue", second, activate=True)
    with contextlib.redirect_stdout(output):
        expect_refusal(second, "lab rehearsal")

    # A new store's receipt covers these packages, for a day, and only the
    # archive that the new system would use.
    inventory = base / "etc/sinnix/runtime-inventory.json"
    inventory.parent.mkdir(parents=True)

    def configure(archive):
        inventory.write_text(json.dumps({"polylogue": {"archiveRoot": archive}}))

    receipts = {
        "polylogue-store": {
            "deployed": str(old),
            "rollback": str(old),
            "candidate": str(first),
            "completed": 100,
            "archive": "/new",
            "old_archive": "/old",
        }
    }
    guard.CURRENT = guard.ROLLBACK = old
    configure("/new")
    with (
        contextlib.redirect_stdout(output),
        patch.object(guard, "read_receipt", receipts.get),
        patch.object(guard.time, "time", lambda: now),
    ):
        now = 101
        guard.check("polylogue", first, activate=True)
        expect_refusal(second, "rehearsal of its own")
        for place in ("/old", "/other"):
            configure(place)
            expect_refusal(first, f"would use {place}")
        receipts["polylogue-store"]["archive"] = "/old"
        configure("/old")
        expect_refusal(first, "would use /old")
        receipts["polylogue-store"]["archive"] = "/new"
        configure("/new")
        # test-system runs the new store while the profile holds the old one.
        guard.CURRENT = first
        guard.check("polylogue", first, activate=True)
        now = 101 + guard.MAX_AGE
        expect_refusal(first, "rehearsal of its own")
        guard.CURRENT, now = old, 101
        # Neither receipt stands in for the other.
        receipts["polylogue"] = receipts.pop("polylogue-store")
        expect_refusal(first, "rehearsal of its own")

    # Polylogue's numbers began again without a name; its count of index files
    # tells the two apart. A lower number alone still means going back.
    def restarted(name, version, files):
        root = stored(name, version)
        path = root / "share/polylogue/formats.json"
        path.write_text(
            json.dumps(json.loads(path.read_text()) | {"index": {"base": files}})
        )
        return root

    def refused(candidate, reason):
        for activate in (False, True):
            try:
                guard.check("polylogue", candidate, activate=activate)
            except ValueError as error:
                assert reason in str(error), error
            else:
                raise AssertionError(f"allowed without {reason}")

    guard.BEFORE_RESTART = {"inputs": 11}
    again, files = restarted("again", 2, 1), restarted("files", 2, 2)
    lower = restarted("lower", 1, 1)
    guard.CURRENT = guard.ROLLBACK = old
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        guard.check("polylogue", again, activate=False)
        with patch.object(guard, "read_receipt", lambda _: None):
            expect_refusal(again, "rehearsal of its own")
        assert output.getvalue().count("NEW STORE") == 4
        guard.CURRENT = guard.ROLLBACK = again
        with patch.object(guard, "rehearsed", lambda *_: False):
            expect_refusal(files, "lab rehearsal")
        expect_refusal(lower, "go back in format: inputs")
        # No receipt opens the way back, also not to the profile's own package.
        with (
            patch.object(guard, "rehearsed", lambda *_: True),
            patch.object(guard, "require_store_rehearsal", lambda *_: None),
        ):
            refused(old, "activating the previous system itself")
            guard.ROLLBACK = old
            refused(old, "activating the previous system itself")
            # The new numbers follow the last old ones and no others.
            guard.CURRENT = guard.ROLLBACK = older
            refused(again, "follows only the last formats before it")
            guard.CURRENT = guard.ROLLBACK = old
            guard.check("polylogue", again, activate=True)
    assert "deployed REBUILD" in output.getvalue()
    expect_refusal(restarted("uncounted", 2, "1"), "invalid product format versions")

    for index, wrong in enumerate(("", 1, None, ["fixture-1"])):
        root = stored(f"wrong-{index}", 1)
        path = root / "share/polylogue/formats.json"
        path.write_text(json.dumps(json.loads(path.read_text()) | {"store": wrong}))
        expect_refusal(root, "invalid product format versions")

# The numbers agree, so only the candidate's own check can tell that its
# declarations differ from the installed ones.
with tempfile.TemporaryDirectory() as directory:
    base = Path(directory).resolve()
    deployed = fixture(base / "deployed", 84, 1, "sinex")
    candidate = fixture(base / "candidate", 84, 1, "sinex")
    upgrade = fixture(base / "upgrade", 85, 1, "sinex")
    system = base / "system"
    (system / "bin").mkdir(parents=True)
    (system / "bin/sinexd").symlink_to(deployed / "bin/sinexd")
    runuser = system / "bin/runuser"
    guard.CURRENT, guard.ROLLBACK = system, deployed

    def answers(status, text):
        runuser.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            f"assert sys.argv[1:5] == ['-u', 'sinex', '--', {str(candidate / 'bin/sinexd')!r}]\n"
            "assert 'default_transaction_read_only' in sys.argv[-1]\n"
            f"print({text!r}, file=sys.stderr)\n"
            f"sys.exit({status})\n"
        )
        runuser.chmod(0o755)

    answers(0, "current")
    guard.check("sinex", candidate, activate=True)
    answers(3, "installed declaration identity differs")
    guard.check("sinex", candidate, activate=False)
    guard.check("sinex", deployed, activate=True)
    try:
        guard.check("sinex", candidate, activate=True)
    except ValueError as error:
        assert "installed declaration identity differs" in str(error), error
    else:
        raise AssertionError("a candidate that would not start was activated")
    # A rehearsed schema upgrade is not asked to accept the older database.
    with patch.object(guard, "rehearsed", lambda *_: True):
        guard.check("sinex", upgrade, activate=True)
