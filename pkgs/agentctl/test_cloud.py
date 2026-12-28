"""Exercise cloud routing with real Git refs and inert provider binaries."""

import json
import os
import subprocess

import pytest
from agentctl import cli, exits


@pytest.fixture
def checkout(tmp_path, project_root, config, monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda _: config)

    def git(*args):
        subprocess.run(
            ["git", *args], cwd=project_root, check=True, capture_output=True
        )

    git("init", "-b", "main")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "fixture",
    )
    git("remote", "add", "origin", "git@github.com:Test/project.git")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    for name in ("claude", "codex"):
        binary = tmp_path / name
        binary.write_text("""#!/usr/bin/env bash
set -eu
case "$*" in
  *--help) echo --cloud; exit 0 ;;
  'login status') exit 0 ;;
  'auth status') echo '{"loggedIn":true,"email":"private"}'; exit 0 ;;
esac
test ! -e sent
printf '%s\\n' "$@" >sent
if [ "$1" = exec ]; then
    git update-ref refs/heads/result HEAD
    echo 'Cloud stream ended' >&2
    exit 1
fi
""")
        binary.chmod(0o755)
    return project_root


def cloud(*argv):
    return cli.main(["cloud", *argv])


def test_status_and_dry_run_do_not_launch(checkout, capsys):
    assert cloud("status", "--json") == 0
    assert json.loads(capsys.readouterr().out) == {
        p: {"cloud_flag": True, "signed_in": True} for p in ("codex", "claude")
    }
    assert (
        cloud("codex", "fixture", "--env", "env_1", "--brief", "private", "--dry-run")
        == 0
    )
    plan = capsys.readouterr().out
    assert "private" not in plan
    assert json.loads(plan)["repository"] == "Test/project"
    assert not (checkout / "sent").exists()


def test_claude_takes_pool_id_and_one_literal_prompt(checkout):
    assert (
        cloud("claude", str(checkout), "--env", "hosted-name", "--brief", "no")
        == exits.EXIT_REFUSED
    )
    assert (
        cloud(
            "claude",
            str(checkout),
            "--env",
            "ccpool_1",
            "--brief",
            "one $(touch leak)",
            "--effort",
            "high",
        )
        == 0
    )
    assert (checkout / "sent").read_text().splitlines() == [
        "--cloud",
        "Repository Test/project. Read its project instructions.",
        "one $(touch leak)",
        "--effort",
        "high",
        "--environment",
        "ccpool_1",
    ]
    assert not (checkout / "leak").exists()


def test_lost_stream_checks_exact_remote_and_never_resubmits(
    checkout, capsys, monkeypatch
):
    # Use the fixture as its own read-only remote for ls-remote.
    ssh = checkout / "fake-ssh"
    ssh.write_text("#!/usr/bin/env bash\nexec git-upload-pack .\n")
    ssh.chmod(0o755)
    monkeypatch.setenv("GIT_SSH", str(ssh))
    monkeypatch.setenv("GIT_SSH_VARIANT", "ssh")
    assert (
        cloud("codex", "fixture", "--brief", "check", "--result-branch", "bad*")
        == exits.EXIT_REFUSED
    )
    assert not (checkout / "sent").exists()
    assert cloud("result", "fixture", "result") == exits.EXIT_REFUSED
    assert (
        cloud(
            "codex",
            "fixture",
            "--brief",
            "check",
            "--env",
            "env_1",
            "--model",
            "example",
            "--result-branch",
            "result",
        )
        == exits.EXIT_SUBSTRATE
    )
    err = capsys.readouterr().err
    assert (
        "before: absent" in err and "(changed)" in err and "before resubmitting" in err
    )
    assert (checkout / "sent").read_text().splitlines()[:6] == [
        "exec",
        "--cloud",
        "--model",
        "example",
        "--env",
        "env_1",
    ]
    assert cloud("result", "fixture", "result", "--json") == 0
    assert json.loads(capsys.readouterr().out)["head"]


def test_local_only_origin_never_triggers_a_bundle(checkout):
    subprocess.run(
        ["git", "-C", str(checkout), "remote", "set-url", "origin", "../private"],
        check=True,
    )
    assert cloud("claude", "fixture", "--brief", "check") == exits.EXIT_REFUSED
    assert not (checkout / "sent").exists()
