"""Trusted queue entry point. The candidate supplies source, never the check argv."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path


def git(root, *args):
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-C", root, *args], text=True
    ).strip()


def identity(root, commit, tree, lock):
    if (
        git(root, "rev-parse", "HEAD") != commit
        or git(root, "rev-parse", "HEAD^{tree}") != tree
    ):
        raise ValueError("gate checkout identity changed")
    if git(root, "status", "--porcelain=v1", "--untracked-files=all"):
        raise ValueError("gate checkout contains changes")
    if hashlib.sha256((root / "flake.lock").read_bytes()).hexdigest() != lock:
        raise ValueError("flake.lock differs from committed lock")


def check(repository, commit, tree, lock, junit):
    # A private clone has neither a shared index nor ignored files from an
    # earlier run. Its whole lifetime is owned by the queue unit's scratch.
    root = Path(os.environ["AGENTCTL_SCRATCH"]) / "source"
    subprocess.run(
        [
            "git",
            "clone",
            "--shared",
            "--no-checkout",
            "--quiet",
            "--",
            repository,
            root,
        ],
        check=True,
        stdout=sys.stderr,
    )
    git(root, "checkout", "--detach", "--quiet", commit)
    identity(root, commit, tree, lock)
    if not (root / "flake.nix").is_file():
        raise ValueError("no committed Nix flake")
    reports = Path(junit) / str(os.environ["AGENTCTL_JOB_ID"])
    reports.mkdir(parents=True, exist_ok=True, mode=0o700)
    environment = dict(
        os.environ,
        DEVKIT_JUNIT_DIR=str(reports),
        AGENTCTL_CHECKOUT_HEAD=commit,
        DEVKIT_SCRATCH=str(root.parent),
        CARGO_TARGET_DIR=str(root.parent / "target"),
        GIT_TERMINAL_PROMPT="0",
        GH_PROMPT_DISABLED="1",
    )
    keep = (
        "HOME",
        "USER",
        "LANG",
        "TMPDIR",
        "XDG_RUNTIME_DIR",
        "DEVKIT_JUNIT_DIR",
        "DEVKIT_SCRATCH",
        "AGENTCTL_CHECKOUT_HEAD",
        "CARGO_TARGET_DIR",
        "GIT_TERMINAL_PROMPT",
        "GH_PROMPT_DISABLED",
        "AGENTCTL_JOB_ID",
        "DEVKIT_JOB_ID",
        "AGENTCTL_QUEUE_WORKER",
        "AGENTCTL_SCRATCH",
    )
    command = [
        "nix",
        "develop",
        "--no-update-lock-file",
        "--no-write-lock-file",
        "--ignore-environment",
        *[arg for key in keep if key in environment for arg in ("--keep", key)],
        ".",
        "--command",
        "bash",
        "-c",
        'status=0; "$@" || status=$?; echo "$status" > "$AGENTCTL_SCRATCH/check.status"; exit "$status"',
        "gate",
        "cargo",
        "run",
        "--locked",
        "--quiet",
        "-p",
        "xtask",
        "--",
        "check",
    ]
    result = subprocess.run(command, cwd=root, env=environment, stdout=sys.stderr)
    identity(root, commit, tree, lock)
    # A shell setup failure or early shellHook exit is not a check result.
    status = root.parent / "check.status"
    if (
        not status.is_file()
        or status.read_text().strip() != str(result.returncode)
        or not 0 <= result.returncode < 126
    ):
        raise ValueError("locked check did not complete")
    print(
        json.dumps(
            {
                "commit": commit,
                "tree": tree,
                "lock_sha256": lock,
                "junit_path": str(reports),
                "exit_code": result.returncode,
            }
        )
    )
    return result.returncode


if __name__ == "__main__":
    try:
        sys.exit(check(*sys.argv[1:]))
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"incomplete gate check: {error}")
