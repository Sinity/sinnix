"""The manual schema step must keep the first cut across retries."""

import json
import pwd
import runpy
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    config = root / "lab.json"
    config.write_text(
        json.dumps({"root": directory, "roots": {"/": directory}, "user": "fixture"})
    )
    script = sys.argv[1]
    sys.argv = [script, config]
    with patch.object(pwd, "getpwnam"), patch.dict("os.environ"):
        lab = runpy.run_path(script)
    (root / "maintenance-hold").touch()
    try:
        lab["cut"]("cut-held", "sinex", source=root)
    except ValueError as error:
        assert "maintenance hold" in str(error)
    else:
        raise AssertionError("cut allowed during Sinex maintenance")
    rotate = lab["rotate"]
    completed = lab["completed"]
    assert not completed("VERDICT PASS rehearse-upgrade 1s\ninterrupted")
    assert not completed("VERDICT FAIL rehearse-upgrade first start")
    assert completed("VERDICT PASS rehearse-upgrade 1s\n")
    # One rehearsal's verdict does not qualify a release for the other.
    assert not completed("VERDICT PASS rehearse-upgrade 1s\n", "rehearse-store")
    assert completed("VERDICT PASS rehearse-store 1s\n", "rehearse-store")

    # No deadline or failed format check may silently select a full audit.
    rehearse = lab["rehearse"]
    binaries = [root / "bin/polylogue"] * 3
    with (
        patch.dict(
            rehearse.__globals__,
            CONFIG={"formatGuard": "fake"},
            releases=lambda *_: binaries,
        ),
        patch.object(runpy, "run_path") as guard,
    ):
        from unittest.mock import Mock

        launch = Mock()
        with patch.dict(rehearse.__globals__, launch=launch, qualify=Mock()):
            guard.return_value = {"unchanged_archive": lambda *_: False}
            for options in [("1",), ("1", "7200")]:
                try:
                    rehearse("1", "polylogue", "package", *options)
                except ValueError:
                    pass
                else:
                    raise AssertionError("unapproved audit")
            launch.assert_not_called()
            rehearse("1", "polylogue", "package", "1", "--full-audit", "30")
            assert launch.call_args.args[-1][-2:] == ["--full-audit", "30"]
            guard.return_value = {"unchanged_archive": lambda *_: True}
            rehearse("1", "polylogue", "package", "1")
            assert "--full-audit" not in launch.call_args.args[-1]

    def cut(number, waiting=False):
        token = "cut-" + str(number) * 32
        (root / token).mkdir()
        rotate(token, waiting)
        return root / token

    rollback = root / "rollback"
    upgrade = root / "pre-upgrade"
    previous = cut(1)
    before = cut(2, True)
    retry = cut(3, True)
    assert rollback.resolve() == previous and upgrade.resolve() == before
    after = cut(4)
    assert rollback.resolve() == before and before.is_dir()
    assert not upgrade.is_symlink()
    assert not any(p.exists() for p in (previous, retry, after))
    latest = cut(5)
    assert rollback.resolve() == latest and not before.exists()
