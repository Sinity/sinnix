"""Enter a project's nix-develop environment from a cached realization.

    agentctl-devenv --input flake.nix --input flake.lock [--input nix] -- COMMAND...

``nix develop`` copies a dirty worktree into the store before it evaluates
the devShell, which costs seconds on every job run right after an edit. The
realized environment (``nix print-dev-env``) depends only on the files the
devShell evaluation reads, which the project declares as its cache inputs,
and on the working directory, which nix embeds as the build outputs' prefix.
Those, plus the Nix version, key the cached script. A Nix profile keeps the
realized environment available for the cache entry's lifetime.
The script ends by running the project's shellHook, so per-run setup that
reads other files (a dependency sync, for one) still happens every time. Each
command gets private temporary storage, removed after it exits; stop signals
are forwarded before cleanup. An uncatchable kill leaves it to the enclosing
job's scratch, which agentctl removes when the job ends.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import FrameType
from typing import Sequence

from sinnix_lib.atomic import atomic_publish

from .environment import managed_cargo_target

# A cache entry is ~80 KB; entries for abandoned worktrees are swept after
# this long without use.
STALE_SECONDS = 14 * 24 * 3600


class DevenvError(RuntimeError):
    """The environment could not be realized."""


def cache_dir(environment=None) -> Path:
    env = os.environ if environment is None else environment
    base = env.get("XDG_CACHE_HOME") or str(
        Path(env.get("HOME") or Path.home()) / ".cache"
    )
    return Path(base) / "agentctl" / "devenv"


def _input_files(path: Path, ancestors: frozenset[tuple[int, int]] = frozenset()):
    metadata = path.stat()
    if stat.S_ISREG(metadata.st_mode):
        yield path
    elif stat.S_ISDIR(metadata.st_mode):
        identity = (metadata.st_dev, metadata.st_ino)
        if identity in ancestors:
            raise DevenvError(f"directory cycle in declared input: {path}")
        # scandir propagates access and lookup failures. Path.rglob suppresses
        # them, making inaccessible inputs indistinguishable from empty ones.
        with os.scandir(path) as entries:
            for entry in entries:
                yield from _input_files(path / entry.name, ancestors | {identity})
    else:
        raise DevenvError(f"unsupported declared input type: {path}")


def _digest_path(hasher: "hashlib._Hash", root: Path, relative: str) -> None:
    path = root / relative
    try:
        path.lstat()
    except FileNotFoundError:
        hasher.update(f"absent:{relative}\0".encode())
        return
    for child in sorted(_input_files(path)):
        _digest_file(hasher, root, child)


def _digest_file(hasher: "hashlib._Hash", root: Path, path: Path) -> None:
    hasher.update(f"file:{path.relative_to(root)}\0".encode())
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            hasher.update(chunk)
    hasher.update(b"\0")


def cache_key(workdir: Path, inputs: Sequence[str], nix_version: str) -> str:
    hasher = hashlib.sha256()
    hasher.update(f"workdir:{workdir}\0nix:{nix_version}\0".encode())
    for relative in sorted(set(inputs)):
        _digest_path(hasher, workdir, relative)
    return hasher.hexdigest()


def _nix_version() -> str:
    completed = subprocess.run(
        ["nix", "--version"], capture_output=True, text=True, check=False
    )
    if completed.returncode != 0:
        raise DevenvError(f"nix --version failed: {completed.stderr.strip()}")
    return completed.stdout.strip()


def cold_shell(workdir, argv, environment):
    """Check the same locked shell as realize, without touching its lifetime."""
    from .projects import DEVENV_COMMAND

    if not argv or argv[0] != DEVENV_COMMAND or "--" not in argv:
        return False
    inputs = [word.removeprefix("--input=") for word in argv[1 : argv.index("--")]]
    try:
        key = cache_key(workdir, inputs, _nix_version())
        script = cache_dir(environment) / f"locked-{key}.sh"
        return not (script.is_file() and script.with_suffix(".profile").exists())
    except (OSError, DevenvError):
        # The actual shell command owns the diagnostic if an input is missing.
        return True


def realize(workdir: Path, inputs: Sequence[str]) -> Path:
    """Return the cached environment script for ``workdir``, realizing it on a miss."""
    directory = cache_dir()
    version = _nix_version()
    key = cache_key(workdir, inputs, version)
    # Older entries could have been realized after Nix changed the lock.
    script = directory / f"locked-{key}.sh"
    profile = script.with_suffix(".profile")

    def reusable() -> bool:
        if not profile.exists():
            return False
        try:
            os.utime(script)
        except FileNotFoundError:
            return False
        return True

    if reusable():
        return script
    # Coalesce cold misses only within this checkout. No lock files to
    # sweep, and commands run independently after the environment exists.
    with (workdir / "flake.nix").open("rb") as flake:
        fcntl.flock(flake, fcntl.LOCK_EX)
        if not reusable():
            directory.mkdir(parents=True, exist_ok=True)
            script.unlink(missing_ok=True)
            try:
                shell = _print_environment(workdir, profile)
                if key != cache_key(workdir, inputs, version):
                    raise DevenvError("shell inputs changed during Nix evaluation")
                atomic_publish(script, shell, fsync=False)
            except BaseException:
                _release(profile)
                raise
            _sweep(directory)
    return script


def _print_environment(workdir: Path, profile: Path) -> bytes:
    completed = subprocess.run(
        [
            "nix",
            "print-dev-env",
            "--accept-flake-config",
            "--no-update-lock-file",
            "--profile",
            str(profile),
            str(workdir),
        ],
        cwd=workdir,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0 or not completed.stdout:
        raise DevenvError(
            "nix print-dev-env failed: "
            + completed.stderr.decode(errors="replace").strip()[-2000:]
        )
    return completed.stdout


def _release(profile: Path) -> None:
    profile.unlink(missing_ok=True)
    for generation in profile.parent.glob(f"{profile.name}-*-link"):
        generation.unlink(missing_ok=True)


def _sweep(directory: Path) -> None:
    cutoff = time.time() - STALE_SECONDS
    for entry in directory.glob("*.sh"):
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
                _release(entry.with_suffix(".profile"))
        except FileNotFoundError:
            continue


def _target_arguments(command: Sequence[str]) -> Sequence[str]:
    """Pass only Cargo's arguments to the selector. Never interpret shell text."""
    # A descriptor's pass-through `env` can wrap the caller's own `env`.
    while command and Path(command[0]).name == "env":
        command = command[1:]
        if command and command[0] == "--":
            command = command[1:]
        while command and "=" in command[0]:
            if command[0].startswith("CARGO_TARGET_DIR="):
                return ("--select-only",)
            command = command[1:]
    if not command or Path(command[0]).name in {
        "true",
        "false",
        "echo",
        "pwd",
        "printenv",
        "git",
        "nix",
    }:
        return ("--select-only",)
    if Path(command[0]).name == "cargo":
        return ("--cargo", *command[1:])
    # An opaque script or interactive shell may itself build.
    return ()


def _cargo_environment(environment: dict[str, str], command: Sequence[str]) -> None:
    # Both cached jobs and direct invocations of agentctl-devenv enter here.
    # A nested shell may inherit an unprepared slot, even for this checkout.
    if managed_cargo_target(environment):
        del environment["CARGO_TARGET_DIR"]
    if environment.get("CARGO_TARGET_DIR") or not Path("Cargo.toml").is_file():
        return
    selector = shutil.which("sinnix-cargo-target")
    if selector:
        result = subprocess.run(
            [selector, *_target_arguments(command)],
            env=environment,
            stdout=subprocess.PIPE,
            text=True,
        )
        if result.returncode == 0:
            environment["CARGO_TARGET_DIR"] = result.stdout.rstrip("\n")


def _run_command(script: Path, command: Sequence[str]) -> int:
    """Own the temporary build environment until its command has exited."""
    child: subprocess.Popen[bytes] | None = None
    interrupted: int | None = None

    def forward(signum: int, _frame: FrameType | None) -> None:
        nonlocal interrupted
        interrupted = signum
        if child is not None:
            try:
                child.send_signal(signum)
            except ProcessLookupError:
                pass

    previous = {
        sig: signal.signal(sig, forward)
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    }
    try:
        with tempfile.TemporaryDirectory(prefix="agentctl-devenv-") as temporary:
            if interrupted is not None:
                return 128 + interrupted
            environment = dict(os.environ, TMPDIR=temporary)
            _cargo_environment(environment, command)
            if interrupted is not None:
                return 128 + interrupted
            child = subprocess.Popen(
                [
                    "bash",
                    "--noprofile",
                    "--norc",
                    "-c",
                    'source "$0"; exec "$@"',
                    str(script),
                    *command,
                ],
                env=environment,
                # Preserve explicit descriptor channels, as the former exec did.
                close_fds=False,
            )
            if interrupted is not None:
                forward(interrupted, None)
            result = child.wait()
            return result if result >= 0 else 128 - result
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main(argv: Sequence[str] | None = None) -> int:
    words = list(sys.argv[1:] if argv is None else argv)
    if "--" not in words:
        print("agentctl-devenv: expected -- COMMAND", file=sys.stderr)
        return 2
    cut = words.index("--")
    options, command = words[:cut], words[cut + 1 :]
    parsed = argparse.ArgumentParser(prog="agentctl-devenv")
    parsed.add_argument("--input", action="append", required=True, dest="inputs")
    arguments = parsed.parse_args(options)
    if not command:
        print("agentctl-devenv: empty command", file=sys.stderr)
        return 2
    workdir = Path.cwd().resolve()
    try:
        script = realize(workdir, arguments.inputs)
    except (DevenvError, OSError) as error:
        print(f"agentctl-devenv: {error}", file=sys.stderr)
        return 1
    return _run_command(script, command)


if __name__ == "__main__":
    raise SystemExit(main())
