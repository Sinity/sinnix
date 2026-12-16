"""The manual schema step must keep the first cut across retries."""

import json
from pathlib import Path
import pwd
import runpy
import sys
import tempfile
from unittest.mock import patch

with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    config = root / "lab.json"
    config.write_text(json.dumps({"root": directory, "user": "fixture"}))
    script = sys.argv[1]
    sys.argv = [script, config]
    with patch.object(pwd, "getpwnam"), patch.dict("os.environ"):
        lab = runpy.run_path(script)
    rotate = lab["rotate"]
    completed = lab["completed"]
    assert completed("polylogue", '{"outcome":"completed"}\n{"samples": 12}')
    assert not completed("polylogue", '{"outcome":"window"}\n{"samples": 12}')
    assert not completed("polylogue", '{"outcome":"completed"}\n{}')
    assert not completed("sinex", "VERDICT PASS rehearse-upgrade 1s\ninterrupted")
    assert completed("sinex", "VERDICT PASS rehearse-upgrade 1s\n")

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
