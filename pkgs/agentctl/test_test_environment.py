"""Test subprocesses and failure output never carry the caller's credentials."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import CHILD_ENVIRONMENT, CHILD_ENVIRONMENT_PREFIXES, child_environment

CANARY = "synthetic-canary-value-7f3a"


def test_subprocess_env_is_allow_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIXTURE_API_KEY", CANARY)
    monkeypatch.setenv("UNLISTED_SETTING", CANARY)
    monkeypatch.setenv("AGENTCTL_FIXTURE_TOKEN", CANARY)
    passed = child_environment(EXTRA="kept")
    printed = subprocess.run(
        [sys.executable, "-c", "import json,os;print(json.dumps(dict(os.environ)))"],
        env=passed,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    environment = json.loads(printed)
    assert CANARY not in printed
    assert environment["EXTRA"] == "kept"
    # CPython can add LC_CTYPE at startup and its Nix wrapper sets
    # PYTHONNOUSERSITE. Check exactly the keys we passed, including those
    # two, and use the running child above to check the canaries.
    unexpected = [
        name
        for name in passed
        if not (
            name in CHILD_ENVIRONMENT
            or name.startswith(CHILD_ENVIRONMENT_PREFIXES)
            or name == "EXTRA"
        )
    ]
    assert unexpected == []


def test_a_failing_test_prints_no_environment_value(tmp_path: Path) -> None:
    failing = tmp_path / "test_fails.py"
    failing.write_text(
        "import os\n"
        "def test_fails():\n"
        "    environment = dict(os.environ)\n"
        "    assert len(environment) < 0, 'deliberate failure'\n"
    )
    package = Path(__file__).parent
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            str(package / "pyproject.toml"),
            "--rootdir",
            str(tmp_path),
            "-p",
            "no:cacheprovider",
            str(failing),
        ],
        env=child_environment(FIXTURE_API_KEY=CANARY),
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "test_fails" in result.stdout
    assert CANARY not in result.stdout + result.stderr
