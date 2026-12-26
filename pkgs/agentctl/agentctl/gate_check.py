"""Trusted queue entry point. The candidate supplies source, never the check argv.

With a base, the check is the merge check: lint, build and the tests the
change can affect since its merge base with that base. A test that fails is
retried once. Tests that still fail run again, alone, in the same snapshot: a
time limit missed while every test ran at once says nothing about the change.
What fails there too runs at the merge base, and a test that also fails at the
merge base is not the change's failure.
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
import xml.etree.ElementTree as ElementTree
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


def clone(repository, root, commit):
    # A private clone has neither a shared index nor ignored files from an
    # earlier run. Its whole lifetime is owned by the queue unit's scratch.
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


KEEP = (
    "HOME",
    "USER",
    "LANG",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
    "DEVKIT_JUNIT_DIR",
    "DEVKIT_SCRATCH",
    "DEVKIT_TEST_BASE",
    "DEVKIT_TEST_RERUN",
    "NEXTEST_RETRIES",
    "AGENTCTL_CHECKOUT_HEAD",
    "CARGO_TARGET_DIR",
    "SCCACHE_CLIENT",
    "SCCACHE_DIR",
    "SCCACHE_SERVER_UDS",
    "GIT_TERMINAL_PROMPT",
    "GH_PROMPT_DISABLED",
    "AGENTCTL_JOB_ID",
    "DEVKIT_JOB_ID",
    "AGENTCTL_QUEUE_WORKER",
    "AGENTCTL_SCRATCH",
)


def xtask(root, environment, status, *command):
    """Runs `cargo xtask COMMAND` in the locked shell; its exit code, or
    None when the shell itself did not complete."""
    result = subprocess.run(
        [
            "nix",
            "develop",
            "--no-update-lock-file",
            "--no-write-lock-file",
            "--ignore-environment",
            *[arg for key in KEEP if key in environment for arg in ("--keep", key)],
            ".",
            "--command",
            "bash",
            "-c",
            # The shell starts with an empty environment, so the status
            # path is an argument.
            'out=$1; shift; status=0; "$@" || status=$?; echo "$status" > "$out"; exit "$status"',
            "gate",
            str(status),
            "cargo",
            "run",
            "--locked",
            "-p",
            "xtask",
            "--",
            *command,
        ],
        cwd=root,
        env=environment,
        stdout=sys.stderr,
    )
    # A shell setup failure or early shellHook exit is not a check result.
    if (
        not status.is_file()
        or status.read_text().strip() != str(result.returncode)
        or not 0 <= result.returncode < 126
    ):
        return None
    return result.returncode


def test_results(reports):
    """The (suite, test) pairs that passed and those that failed in the JUnit
    reports under `reports`, by their last attempt. A test that passed on
    retry is flaky, not failed; a skipped test is in neither set."""
    passed, failed = set(), set()
    for path in sorted(Path(reports).rglob("*.xml")):
        for suite in ElementTree.parse(path).getroot().iter("testsuite"):
            for case in suite.iter("testcase"):
                test = (suite.get("name", ""), case.get("name", ""))
                if case.find("failure") is not None or case.find("error") is not None:
                    failed.add(test)
                elif case.find("skipped") is None:
                    passed.add(test)
    return passed - failed, failed


def run_failed(root, environment, reports, commit, name):
    """Runs only the tests that failed in `reports`, in the snapshot at
    `commit`; which passed and which failed. A run that did not complete, or
    that left the snapshot changed, shows neither."""
    results = reports.with_name(reports.name + "-" + name)
    results.mkdir(parents=True, exist_ok=True, mode=0o700)
    environment = dict(
        environment,
        DEVKIT_JUNIT_DIR=str(results),
        DEVKIT_TEST_RERUN=str(reports),
        AGENTCTL_CHECKOUT_HEAD=commit,
    )
    environment.pop("DEVKIT_TEST_BASE", None)
    code = xtask(
        root,
        environment,
        Path(environment["AGENTCTL_SCRATCH"]) / f"{name}.status",
        "test",
    )
    if (
        code is None
        or git(root, "rev-parse", "HEAD") != commit
        or git(root, "status", "--porcelain=v1", "--untracked-files=all")
    ):
        return set(), set()
    return test_results(results)


def names(tests):
    return sorted(f"{suite} {name}" for suite, name in tests)


def registry_key(root, seeder, inputs):
    """Allow only a coordinated revision bump of a non-flake Git source."""
    try:
        lock = json.loads((root / "flake.lock").read_bytes())
        cargo = tomllib.loads((root / "Cargo.lock").read_text())
        pins = {}
        for node in lock["nodes"].values():
            if node.get("flake") is False and node["locked"]["type"] == "github":
                pin = node["locked"]
                pins[f"git+https://github.com/{pin['owner']}/{pin['repo']}"] = pin
        matched = set()
        for package in cargo["package"]:
            source, _, rev = package.get("source", "").rpartition("#")
            url = source.partition("?")[0]
            if (
                url in pins
                and rev == pins[url]["rev"]
                and re.fullmatch("[0-9a-f]{40}", rev)
            ):
                package["source"] = source + "#<pin>"
                matched.add(url)
        if not matched:
            return None
        for url in matched:
            for field in ("rev", "narHash", "lastModified"):
                del pins[url][field]
        other = [
            line
            for line in inputs.splitlines()
            if line.split("\t")[-1] not in ("Cargo.lock", "flake.lock")
        ]
        material = json.dumps([seeder, other, lock, cargo], sort_keys=True)
        return hashlib.sha256(material.encode()).hexdigest()
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def dependency_seed(root, target, *, publish=False):
    """One external-dependency snapshot per project. Never build in the cache."""
    cache = os.environ.get("AGENTCTL_GATE_CACHE")
    seeder = os.environ.get("AGENTCTL_GATE_SEEDER")
    if not cache or not seeder or not (root / "Cargo.lock").is_file():
        return
    cache = Path(cache)
    try:
        inputs = git(
            root,
            "ls-tree",
            "-r",
            "HEAD",
            "--",
            "Cargo.lock",
            "Cargo.toml",
            ".cargo",
            "flake.lock",
            "flake.nix",
            "nix",
            "rust-toolchain.toml",
        )
        key = hashlib.sha256((seeder + "\n" + inputs).encode()).hexdigest()
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (cache / "lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX if publish else fcntl.LOCK_SH)
            seed = cache / "target"
            ready = cache / "ready"
            keys = ready.read_text().splitlines() if ready.is_file() else []
            match = keys[:1] == [key]
            if publish and not match:
                # A killed publisher leaves an unusable seed, never a partial hit.
                ready.unlink(missing_ok=True)
                if seed.exists():
                    shutil.rmtree(seed)
                seed.mkdir()
                count = subprocess.check_output(
                    [seeder, "--seed-dependencies", target, seed], cwd=root, text=True
                ).strip()
                registry = registry_key(root, seeder, inputs)
                ready.write_text(key + ("\n" + registry if registry else ""))
                print(f"gate: saved {count} dependency units", file=sys.stderr)
            elif not publish and keys:
                if not match and keys[1:] != [registry_key(root, seeder, inputs)]:
                    return
                # Only expose a completely copied target to Cargo.
                staging = target.with_name("seed")
                if match:
                    subprocess.run(
                        ["cp", "-a", "--reflink=always", "--", seed, staging],
                        check=True,
                    )
                else:
                    staging.mkdir()
                    count = subprocess.check_output(
                        [seeder, "--seed-registry", seed, staging], cwd=root, text=True
                    ).strip()
                    print(f"gate: selected {count} registry units", file=sys.stderr)
                staging.rename(target)
                print("gate: restored dependency units", file=sys.stderr)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"gate: dependency cache unavailable: {error}", file=sys.stderr)


def check(repository, commit, tree, lock, base, junit):
    started = time.monotonic()
    scratch = Path(os.environ["AGENTCTL_SCRATCH"])
    root = scratch / "source"
    clone(repository, root, commit)
    identity(root, commit, tree, lock)
    if not (root / "flake.nix").is_file():
        raise ValueError("no committed Nix flake")
    job = str(os.environ["AGENTCTL_JOB_ID"])
    reports = Path(junit) / job
    reports.mkdir(parents=True, exist_ok=True, mode=0o700)
    environment = dict(
        os.environ,
        DEVKIT_JUNIT_DIR=str(reports),
        AGENTCTL_CHECKOUT_HEAD=commit,
        CARGO_TARGET_DIR=str(scratch / "target"),
        NEXTEST_RETRIES="1",
        GIT_TERMINAL_PROMPT="0",
        GH_PROMPT_DISABLED="1",
    )
    if base:
        environment["DEVKIT_TEST_BASE"] = base
        dependency_seed(root, scratch / "target")
    prepared = time.monotonic()
    code = xtask(root, environment, scratch / "check.status", "check")
    checked = time.monotonic()
    identity(root, commit, tree, lock)
    if code is None:
        raise ValueError("locked check did not complete")
    if base and code == 0:
        dependency_seed(root, scratch / "target", publish=True)
    print(
        f"gate: checkout and seed {prepared - started:.2f}s, "
        f"locked shell and cargo run {checked - prepared:.2f}s, "
        f"identity and seed publication {time.monotonic() - checked:.2f}s",
        file=sys.stderr,
    )
    passed_alone, preexisting = set(), set()
    failed = test_results(reports)[1] if code and base else set()
    if failed:
        # Only the test step reports tests, and every product's check runs it
        # last, so lint and the build passed. The snapshot and its target
        # directory are still here: the first run builds next to nothing, and
        # at the merge base only what differs from the commit is rebuilt.
        passed, _ = run_failed(root, environment, reports, commit, "alone")
        passed_alone = failed & passed
        remaining = failed - passed_alone
        if remaining:
            git(root, "checkout", "--detach", "--quiet", base)
            _, also = run_failed(root, environment, reports, base, "base")
            preexisting = remaining & also
        if remaining == preexisting:
            code = 0
        else:
            preexisting = set()
    print(
        json.dumps(
            {
                "commit": commit,
                "tree": tree,
                "lock_sha256": lock,
                "base": base or None,
                "junit_path": str(reports),
                "exit_code": code,
                "passed_alone": names(passed_alone),
                "preexisting": names(preexisting),
            }
        )
    )
    return code


if __name__ == "__main__":
    try:
        sys.exit(check(*sys.argv[1:]))
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"incomplete gate check: {error}")
