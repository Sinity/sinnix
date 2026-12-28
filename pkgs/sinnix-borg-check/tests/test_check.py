import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[3] / "scripts/sinnix-borg-check"


def run_check(
    tmp_path, response, list_exit=0, mode=("--verify-data",), check_exit=0, stderr=b""
):
    (tmp_path / "check-stderr").write_bytes(stderr)
    mock = tmp_path / "borg"
    mock.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, sys
with open(os.environ['CALLS'], 'a') as f:
    f.write(json.dumps(sys.argv[1:]) + '\\n')
if sys.argv[1] == 'list':
    print(os.environ['RESPONSE'])
    print('synthetic listing diagnostic', file=sys.stderr)
    sys.exit(int(os.environ['LIST_EXIT']))
with open(os.environ['CHECK_STDERR'], 'rb') as f:
    sys.stderr.buffer.write(f.read())
sys.exit(int(os.environ['CHECK_EXIT']))
"""
    )
    mock.chmod(0o755)
    log = tmp_path / "receipt.jsonl"
    env = dict(
        os.environ,
        PATH=str(tmp_path) + ":" + os.environ["PATH"],
        BORG_PASSCOMMAND="unused",
        BORG_HOST_ID="fixture@stable",
        SINNIX_BORG_GLOBAL_LOCK=str(tmp_path / "lock"),
        TMPDIR=str(tmp_path),
        CALLS=str(tmp_path / "calls"),
        RESPONSE=response,
        LIST_EXIT=str(list_exit),
        CHECK_EXIT=str(check_exit),
        CHECK_STDERR=str(tmp_path / "check-stderr"),
    )
    result = subprocess.run(
        ["bash", str(SCRIPT), *mode, "--repo", "fixture", "--log", str(log)],
        env=env,
        capture_output=True,
        text=True,
    )
    receipts = (
        [json.loads(s) for s in log.read_text().splitlines()] if log.exists() else []
    )
    calls = [json.loads(s) for s in (tmp_path / "calls").read_text().splitlines()]
    return result, receipts, calls


@pytest.mark.parametrize("status,response", [(1, ""), (2, ""), (1, '{"archives":[]}')])
def test_failed_listing_is_not_an_empty_repository(tmp_path, status, response):
    result, receipts, calls = run_check(tmp_path, response, status)
    assert result.returncode != 0
    assert receipts[0]["status"] == "failed"
    assert receipts[0]["exit_code"] == status
    assert "synthetic listing diagnostic" in receipts[0]["stderr_tail"]
    assert len(calls) == 1


@pytest.mark.parametrize("response", ["invalid", "{}", '{"archives":null}'])
def test_malformed_listing_has_a_failure_receipt(tmp_path, response):
    result, receipts, calls = run_check(tmp_path, response)
    assert result.returncode != 0
    assert receipts[0]["status"] == "failed"
    assert len(calls) == 1


def test_successful_empty_listing_remains_distinct(tmp_path):
    result, receipts, calls = run_check(tmp_path, '{"archives":[]}')
    assert result.returncode == 0
    assert receipts[0]["status"] == "no_archives"
    assert len(calls) == 1


def test_selected_archive_is_checked_by_exact_address(tmp_path):
    response = json.dumps(
        {"archives": [{"archive": "prefix", "time": "2999-01-01T00:00:00"}]}
    )
    result, receipts, calls = run_check(tmp_path, response)
    assert result.returncode == 0, result.stderr
    assert calls[-1] == ["check", "--verify-data", "fixture::prefix"]
    assert receipts[0]["archive"] == "prefix"


ONE_ARCHIVE = json.dumps(
    {"archives": [{"archive": "prefix", "time": "2999-01-01T00:00:00"}]}
)
FIELDS = {
    "repo",
    "archive",
    "started_at",
    "ended_at",
    "duration_s",
    "exit_code",
    "status",
    "stderr_tail",
    "mode",
    "within_days",
    "max_duration_s",
}
MODES = pytest.mark.parametrize(
    "mode,name,archive",
    [
        ((), "repository_partial", ""),
        (("--verify-data",), "archive_verify_data", "prefix"),
    ],
    ids=["partial", "archive"],
)


@MODES
@pytest.mark.parametrize("exit_code,status", [(0, "ok"), (2, "failed")])
def test_both_modes_record_the_same_fields(
    tmp_path, mode, name, archive, exit_code, status
):
    result, receipts, _ = run_check(
        tmp_path, ONE_ARCHIVE, mode=mode, check_exit=exit_code, stderr=b"diagnostic\n"
    )
    assert (result.returncode == 0) == (exit_code == 0), result.stderr
    assert len(receipts) == 1
    assert set(receipts[0]) == FIELDS
    assert receipts[0]["mode"] == name
    assert receipts[0]["archive"] == archive
    assert receipts[0]["exit_code"] == exit_code
    assert receipts[0]["status"] == status
    assert receipts[0]["stderr_tail"] == "diagnostic"


@MODES
def test_long_stderr_keeps_its_end(tmp_path, mode, name, archive):
    # The cut falls inside a two-byte character.
    stderr = b"start " + "\u00e9".encode() * 2000 + b"x last line\n"
    result, receipts, _ = run_check(
        tmp_path, ONE_ARCHIVE, mode=mode, check_exit=1, stderr=stderr
    )
    assert result.returncode != 0
    tail = receipts[0]["stderr_tail"]
    assert tail.endswith("x last line")
    assert "start" not in tail
    assert len(tail) < 2048


def test_partial_check_names_no_archive_and_restores_nothing(tmp_path):
    result, receipts, calls = run_check(tmp_path, ONE_ARCHIVE, mode=())
    assert result.returncode == 0, result.stderr
    assert calls == [
        ["check", "--repository-only", "--max-duration", "1800", "fixture"]
    ]
    assert receipts[0]["archive"] == ""
