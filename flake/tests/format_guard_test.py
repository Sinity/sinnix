"""Exercise the same package joins and activation guard used by switch."""

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
from pathlib import Path

spec = importlib.util.spec_from_file_location("guard", sys.argv[1])
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def fixture(root, version, index):
    binary = root / "bin/polylogue"
    binary.parent.mkdir(parents=True)
    binary.touch()
    path = root / "share/polylogue/formats.json"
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
    deployed = fixture(base / "deployed", 5, 1)
    candidate = fixture(base / "candidate", 6, 2)
    rebuild = fixture(base / "rebuild", 5, 2)
    same = fixture(base / "same", 5, 1)
    guard.CURRENT = guard.ROLLBACK = deployed
    guard.RECEIPTS = base / "receipts"
    joined = base / "joined"
    (joined / "bin").mkdir(parents=True)
    (joined / "bin/polylogue").symlink_to(candidate / "bin/polylogue")
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        guard.main(["update", "polylogue", str(joined)])
        guard.main(["update", "polylogue", str(rebuild)])
        guard.check("polylogue", same, activate=True)
    assert "deployed IRREVERSIBLE" in output.getvalue()
    assert "deployed REBUILD" in output.getvalue()
    assert "deployed SAFE" in output.getvalue()
    expect_refusal(joined, "lab rehearsal")
    expect_refusal(rebuild, "lab rehearsal")
    guard.ROLLBACK = candidate
    expect_refusal(same, "lab rehearsal")
    guard.ROLLBACK = deployed
    receipt = {"deployed": str(deployed), "candidate": str(candidate), "completed": 100}
    assert guard.matches(receipt, deployed, candidate, 101)
    assert not guard.matches(receipt, deployed, same, 101)
    assert not guard.matches(receipt, same, candidate, 101)
    assert not guard.matches(receipt, deployed, candidate, 99)
    assert not guard.matches(receipt, deployed, candidate, 101 + guard.MAX_AGE)
    (deployed / "share/polylogue/formats.json").unlink()
    guard.check("polylogue", deployed, activate=True)
    expect_refusal(candidate, "lab rehearsal")
    (candidate / "share/polylogue/formats.json").unlink()
    expect_refusal(candidate, "lacks")
    guard.PRE_EXPORT = deployed
    baseline = guard.previous_vector(deployed, "polylogue")
    assert baseline["durable"]["inputs"] == 6
    assert guard.previous_vector(candidate, "polylogue") is None
    assert guard.previous_vector(deployed, "sinex") is None
    formats = candidate / "share/polylogue/formats.json"
    formats.write_text(json.dumps(baseline))
    guard.check("polylogue", candidate, activate=True)
    baseline["rebuild"]["parse"] += 1
    formats.write_text(json.dumps(baseline))
    expect_refusal(candidate, "lab rehearsal")
    guard.CURRENT = guard.ROLLBACK = candidate
    expect_refusal(deployed, "lacks")
