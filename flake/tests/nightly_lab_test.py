"""Exercise the timer with synthetic queue responses and a fixed local clock."""

from datetime import datetime as instant
import runpy
import subprocess
import sys
from unittest.mock import patch

script = sys.argv[1]
sys.argv = [script, "agentctl"]
with patch("datetime.datetime") as clock, patch(
    "subprocess.check_output"
) as start, patch("subprocess.run") as run:
    clock.now.return_value = instant(2026, 1, 2, 3)
    start.return_value = b'{"task_id":42,"job_id":"selected"}'
    run.side_effect = [subprocess.TimeoutExpired("wait", 7200), None]
    try:
        runpy.run_path(script)
    except SystemExit as e:
        assert "exceeded" in str(e), e
    else:
        raise AssertionError("a timeout passed")
    assert start.call_args.args[0][-4:] == ["polylogue", "bench", "--", "full"]
    wait, cancel = run.call_args_list
    assert wait.kwargs["timeout"] == 7200
    assert cancel.args[0][2:6] == ["cancel", "42", "--job-id", "selected"]
    run.reset_mock()
    start.return_value = b'{"skipped":true,"active":[42]}'
    try:
        runpy.run_path(script)
    except SystemExit as e:
        assert "skipped" in str(e), e
    run.assert_not_called()
    start.reset_mock()
    clock.now.return_value = instant(2026, 1, 2, 5)
    try:
        runpy.run_path(script)
    except SystemExit as e:
        assert "outside" in str(e), e
    start.assert_not_called()
