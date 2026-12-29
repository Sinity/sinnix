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
import platform
import re
import shutil
import subprocess
import sys
import time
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
    "CARGO_INCREMENTAL",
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


# Only this xtask exit certifies that the build, report and all non-test
# validations completed. An arbitrary failure may leave a valid JUnit file.
TESTS_FAILED = 100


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
    results = Path(environment["DEVKIT_JUNIT_DIR"] + "-" + name)
    results.mkdir(parents=True, exist_ok=True, mode=0o700)
    environment = dict(
        environment,
        DEVKIT_JUNIT_DIR=str(results),
        DEVKIT_TEST_RERUN=str(reports),
        AGENTCTL_CHECKOUT_HEAD=commit,
    )
    code = xtask(
        root,
        environment,
        Path(environment["AGENTCTL_SCRATCH"]) / f"{name}.status",
        "test",
    )
    if (
        code not in (0, TESTS_FAILED)
        or git(root, "rev-parse", "HEAD") != commit
        or git(root, "status", "--porcelain=v1", "--untracked-files=all")
    ):
        return set(), set()
    passed, failed = test_results(results)
    if bool(failed) != (code == TESTS_FAILED):
        return set(), set()
    return passed, failed


def names(tests):
    return sorted(f"{suite} {name}" for suite, name in tests)


# Raise when saved units need another form or selection. The seeder's store path
# is no substitute: it changes with every edit of that script.
SEED_FORMAT = 2


def shell_key(root):
    """What an external unit depends on that Cargo does not see: the locked
    development shell and Cargo's configuration, the repository's and the
    user's. None if the shell cannot be evaluated.

    The shell's derivation names the compiler, the C libraries and the tools
    that build scripts of external packages find, and every variable they can
    read: the check starts with an empty environment, and KEEP passes nothing
    that changes compiled output. Features, profiles and flags are in Cargo's
    unit names and fingerprints; a unit that does not fit is built again."""
    system = f"{platform.machine()}-{sys.platform}"
    try:
        shell = subprocess.check_output(
            [
                "nix",
                "eval",
                "--raw",
                "--no-update-lock-file",
                "--no-write-lock-file",
                f".#devShells.{system}.default.drvPath",
            ],
            cwd=root,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    if not re.fullmatch(r"/nix/store/\S+\.drv", shell):
        return None
    config = git(root, "ls-tree", "-r", "HEAD", "--", ".cargo", "rust-toolchain.toml")
    own = Path(os.environ["HOME"]) / ".cargo/config.toml"
    material = [SEED_FORMAT, shell, config, own.read_text() if own.is_file() else ""]
    return hashlib.sha256(json.dumps(material).encode()).hexdigest()


def dependency_seed(root, target, shell, *, publish=False):
    """One external-dependency snapshot per project. Never build in the cache.

    The snapshot serves every commit with the same `shell_key`. The seeder
    copies only packages that both this commit's Cargo.lock and the
    snapshot's pin alike, by registry checksum or Git commit, together with
    everything they depend on. Path packages are always built. Returns what
    became of it, for the check's result."""
    cache = os.environ.get("AGENTCTL_GATE_CACHE")
    seeder = os.environ.get("AGENTCTL_GATE_SEEDER")
    if not cache or not seeder or not (root / "Cargo.lock").is_file():
        return "cold: this check has no dependency cache"
    if not shell:
        return "cold: the development shell could not be evaluated"
    cache = Path(cache)
    seed, lock, ready = cache / "target", cache / "Cargo.lock", cache / "ready"

    def export(source, destination, *built_with):
        return subprocess.check_output(
            [seeder, "--seed-dependencies", source, destination, *built_with],
            cwd=root,
            text=True,
        ).strip()

    try:
        cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (cache / "lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX if publish else fcntl.LOCK_SH)
            saved = ready.read_text().splitlines() if ready.is_file() else []
            if publish:
                # The target holds what was restored and what this check built,
                # which for a check of a few crates is not every dependency.
                # A killed publisher leaves an unusable seed, never a partial hit.
                ready.unlink(missing_ok=True)
                if seed.exists():
                    shutil.rmtree(seed)
                seed.mkdir()
                count = export(target, seed)
                shutil.copyfile(root / "Cargo.lock", lock)
                ready.write_text(shell)
                return f"saved {count} units"
            if saved[:1] != [shell]:
                return "cold: nothing saved for this development shell"
            # Only expose a completely copied target to Cargo.
            staging = target.with_name("seed")
            staging.mkdir()
            count = export(seed, staging, lock)
            staging.rename(target)
            return f"restored {count} units"
    except (OSError, subprocess.CalledProcessError) as error:
        return f"{'not saved' if publish else 'cold'}: {error}"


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
        CARGO_INCREMENTAL="0",
        NEXTEST_RETRIES="1",
        GIT_TERMINAL_PROMPT="0",
        GH_PROMPT_DISABLED="1",
    )
    dependencies = []
    if base:
        environment["DEVKIT_TEST_BASE"] = base
        # Taken before the candidate's code runs.
        shell = shell_key(root) if "AGENTCTL_GATE_CACHE" in os.environ else None
        dependencies.append(dependency_seed(root, scratch / "target", shell))
        print(f"gate: dependencies {dependencies[-1]}", file=sys.stderr)
    prepared = time.monotonic()
    code = xtask(root, environment, scratch / "check.status", "check")
    checked = time.monotonic()
    identity(root, commit, tree, lock)
    if code is None:
        raise ValueError("locked check did not complete")
    if base and code == 0:
        dependencies.append(
            dependency_seed(root, scratch / "target", shell, publish=True)
        )
        print(f"gate: dependencies {dependencies[-1]}", file=sys.stderr)
    print(
        f"gate: checkout and seed {prepared - started:.2f}s, "
        f"locked shell and cargo run {checked - prepared:.2f}s, "
        f"identity and seed publication {time.monotonic() - checked:.2f}s",
        file=sys.stderr,
    )
    passed_alone, preexisting = set(), set()
    failed = test_results(reports)[1] if code == TESTS_FAILED and base else set()
    if failed:
        # Keep the comparison so Cargo unifies the same dependency features.
        # Only the test filter changes on the candidate.
        passed, still_failed = run_failed(root, environment, reports, commit, "alone")
        passed_alone = failed & passed
        remaining = failed - passed_alone
        # A mixed result needs the isolated report as its filter. Never ask
        # the base to build a new package whose tests already passed.
        if remaining and (not passed_alone or still_failed == remaining):
            git(root, "checkout", "--detach", "--quiet", base)
            environment.pop("DEVKIT_TEST_BASE")
            _, also = run_failed(
                root,
                environment,
                reports.with_name(job + "-alone") if passed_alone else reports,
                base,
                "base",
            )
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
                "dependencies": dependencies,
            }
        )
    )
    return code


if __name__ == "__main__":
    try:
        sys.exit(check(*sys.argv[1:]))
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"incomplete gate check: {error}")
