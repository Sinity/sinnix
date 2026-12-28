"""The cached nix-develop realization."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from agentctl import devenv
from conftest import child_environment


def _fake_nix(bin_dir: Path, log: Path) -> None:
    bin_dir.mkdir()
    script = bin_dir / "nix"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "nix (Nix) 9.9"; exit 0; fi\n'
        'case " $* " in *" --no-update-lock-file "*) ;; *) exit 25 ;; esac\n'
        f'echo realized >> "{log}"\n'
        'while [ "$1" != --profile ]; do shift; done\n'
        'ln -sfn "$0" "$2-1-link"\n'
        'ln -sfn "$2-1-link" "$2"\n'
        "echo 'export DEVENV_MARK=from-cache'\n"
    )
    script.chmod(0o755)


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    tree = tmp_path / "tree"
    (tree / "nix").mkdir(parents=True)
    (tree / "flake.nix").write_text("{ }\n")
    (tree / "flake.lock").write_text("{}\n")
    (tree / "nix" / "shell.sh").write_text("echo hi\n")
    (tree / "src.py").write_text("print(1)\n")
    log = tmp_path / "realizations.log"
    _fake_nix(tmp_path / "bin", log)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return tree, log


INPUTS = ("flake.nix", "flake.lock", "nix")


def test_parallel_jobs_realize_one_locked_environment(workdir, monkeypatch):
    tree, log = workdir
    # All four call sites have observed the initial miss before any
    # evaluation starts. Independent handles exercise the actual file lock.
    meet = Barrier(4, timeout=10)
    flock = devenv.fcntl.flock

    def arrive(handle, mode):
        meet.wait()
        flock(handle, mode)

    monkeypatch.setattr(devenv.fcntl, "flock", arrive)
    with ThreadPoolExecutor(max_workers=4) as jobs:
        paths = list(jobs.map(lambda _: devenv.realize(tree, INPUTS), range(4)))
    assert len(set(paths)) == 1
    assert log.read_text().splitlines() == ["realized"]


def test_a_concurrent_input_edit_cannot_poison_the_old_key(workdir, monkeypatch):
    tree, log = workdir
    evaluate = devenv._print_environment
    lock = tree / "flake.lock"
    original = lock.read_bytes()

    def change_input(*args):
        lock.write_text("different")
        return evaluate(*args)

    with monkeypatch.context() as change:
        change.setattr(devenv, "_print_environment", change_input)
        with pytest.raises(devenv.DevenvError, match="inputs changed"):
            devenv.realize(tree, INPUTS)
    assert not list(devenv.cache_dir().iterdir())
    lock.write_bytes(original)
    assert devenv.realize(tree, INPUTS).is_file()
    assert log.read_text().splitlines() == ["realized", "realized"]


def test_an_undeclared_file_edit_reuses_the_realization(
    workdir: tuple[Path, Path],
) -> None:
    """Anti-vacuity: key on the whole tree and the second call re-realizes."""
    tree, log = workdir
    first = devenv.realize(tree, INPUTS)
    (tree / "src.py").write_text("print(2)\n")
    second = devenv.realize(tree, INPUTS)

    assert first == second
    assert log.read_text().count("realized") == 1
    assert "DEVENV_MARK=from-cache" in first.read_text()


def test_missing_profile_realizes_again_and_expired_roots_are_released(workdir):
    tree, log = workdir
    script = devenv.realize(tree, INPUTS)
    profile = script.with_suffix(".profile")
    assert profile.exists()
    profile.unlink()
    assert devenv.realize(tree, INPUTS) == script
    assert log.read_text().count("realized") == 2
    assert profile.exists()

    (tree / "flake.nix").write_text("changed")
    os.utime(script, (0, 0))
    assert devenv.realize(tree, INPUTS) != script
    assert not script.exists()
    assert not profile.is_symlink()
    assert not Path(f"{profile}-1-link").is_symlink()


@pytest.mark.parametrize("changed", ["flake.nix", "flake.lock", "nix/shell.sh"])
def test_a_declared_input_change_re_realizes(
    workdir: tuple[Path, Path], changed: str
) -> None:
    """Anti-vacuity: drop an input from the key and its edit is never noticed."""
    tree, log = workdir
    devenv.realize(tree, INPUTS)
    (tree / changed).write_text("changed\n")
    devenv.realize(tree, INPUTS)

    assert log.read_text().count("realized") == 2


def test_the_working_directory_is_part_of_the_key(
    workdir: tuple[Path, Path], tmp_path: Path
) -> None:
    """nix embeds the working directory in the realized outputs' prefix."""
    tree, log = workdir
    other = tmp_path / "other"
    other.mkdir()
    for name in ("flake.nix", "flake.lock"):
        (other / name).write_text((tree / name).read_text())
    (other / "nix").mkdir()
    (other / "nix" / "shell.sh").write_text((tree / "nix" / "shell.sh").read_text())

    assert devenv.realize(tree, INPUTS) != devenv.realize(other, INPUTS)
    assert log.read_text().count("realized") == 2


def _temporary_environment_command(workdir, tmp_path, command):
    tree, _log = workdir
    script = devenv.realize(tree, INPUTS)
    script.write_text(
        'export NIX_BUILD_TOP="$(mktemp -d -t nix-shell.XXXXXX)"\n'
        'export TMPDIR="$NIX_BUILD_TOP"\n'
        "export DEVENV_MARK=from-cache\n"
        "false\n"  # A failed shellHook still permits the command, as nix develop does.
    )
    temporary = tmp_path / "command-temp"
    temporary.mkdir()
    (temporary / "keep").write_text("caller-owned")
    environment = child_environment()
    environment["TMPDIR"] = str(temporary)
    environment["PYTHONPATH"] = os.pathsep.join(
        [str(Path(devenv.__file__).parent.parent), *sys.path]
    )
    argv = [
        sys.executable,
        "-m",
        "agentctl.devenv",
        "--input",
        "flake.nix",
        "--input",
        "flake.lock",
        "--input",
        "nix",
        "--",
        *command,
    ]
    return argv, environment, temporary, tree


@pytest.mark.parametrize("exit_code", [0, 7])
def test_temporary_environment_is_cleaned_after_command(workdir, tmp_path, exit_code):
    code = (
        "import os,sys,json;from pathlib import Path;"
        'p=Path(os.environ["TMPDIR"]);(p/"child-output").write_text("temporary");'
        'print(json.dumps([os.environ["DEVENV_MARK"],sys.argv[1:],sys.stdin.read()]));'
        f"sys.exit({exit_code})"
    )
    argv, env, temporary, cwd = _temporary_environment_command(
        workdir, tmp_path, [sys.executable, "-c", code, "argument with spaces"]
    )
    result = subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        input="input payload",
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == exit_code, result.stderr
    assert json.loads(result.stdout) == [
        "from-cache",
        ["argument with spaces"],
        "input payload",
    ]
    assert sorted(p.name for p in temporary.iterdir()) == ["keep"]


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
def test_temporary_environment_is_cleaned_after_termination(
    workdir, tmp_path, stop_signal
):
    ready = tmp_path / "ready"
    code = "import os,signal,sys;from pathlib import Path;Path(sys.argv[1]).write_text(str(os.getpid()));signal.pause()"
    argv, env, temporary, cwd = _temporary_environment_command(
        workdir, tmp_path, [sys.executable, "-c", code, str(ready)]
    )
    process = subprocess.Popen(
        argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        child_pid = int(ready.read_text())
        process.send_signal(stop_signal)
        process.communicate(timeout=5)
        assert process.returncode in (-stop_signal, 128 + stop_signal)
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)
        assert sorted(p.name for p in temporary.iterdir()) == ["keep"]
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def test_temporary_environment_preserves_inherited_descriptor(workdir, tmp_path):
    channel = tmp_path / "inherited-channel"
    descriptor = os.open(channel, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        code = 'import os,sys;os.write(int(sys.argv[1]), b"inherited payload")'
        argv, env, temporary, cwd = _temporary_environment_command(
            workdir, tmp_path, [sys.executable, "-c", code, str(descriptor)]
        )
        result = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            pass_fds=(descriptor,),
            text=True,
            capture_output=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert channel.read_bytes() == b"inherited payload"
        assert sorted(p.name for p in temporary.iterdir()) == ["keep"]
    finally:
        os.close(descriptor)


@pytest.mark.parametrize("nested", [False, True])
def test_unreadable_declared_directory_refuses_cached_environment(workdir, nested):
    tree, _ = workdir
    directory = tree / "nix"
    if nested:
        directory = directory / "nested"
        directory.mkdir()
    (directory / "hidden.nix").write_text("must be fingerprinted")
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permissions")
    directory.chmod(0)
    try:
        with pytest.raises(PermissionError):
            devenv.cache_key(tree, INPUTS, "fixture")
    finally:
        directory.chmod(0o700)


@pytest.mark.parametrize("kind", ["fifo", "dangling", "directory-link"])
def test_unsupported_declared_inputs_refuse_cache_key(workdir, kind):
    tree, _ = workdir
    path = tree / "nix" / "entry"
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "dangling":
        path.symlink_to(tree / "missing")
    else:
        path.symlink_to(tree, target_is_directory=True)
    with pytest.raises((devenv.DevenvError, OSError)):
        devenv.cache_key(tree, INPUTS, "fixture")


def test_file_hashing_streams_without_changing_existing_keys(workdir, monkeypatch):
    tree, _ = workdir
    reference = hashlib.sha256(f"workdir:{tree}\0nix:fixture\0".encode())
    reference.update(
        b"file:flake.lock\0{}\n\0file:flake.nix\0{ }\n\0file:nix/shell.sh\0echo hi\n\0"
    )
    expected = reference.hexdigest()

    def refuse_whole_file_read(self):
        raise AssertionError("whole input file buffered")

    monkeypatch.setattr(Path, "read_bytes", refuse_whole_file_read)
    assert devenv.cache_key(tree, INPUTS, "fixture") == expected


def test_directory_link_target_edits_invalidate_the_environment(workdir):
    tree, _ = workdir
    target = tree / "shared"
    target.mkdir()
    source = target / "runtime.nix"
    source.write_text("before")
    (tree / "nix" / "linked").symlink_to(target, target_is_directory=True)
    before = devenv.cache_key(tree, INPUTS, "fixture")
    source.write_text("after")
    assert devenv.cache_key(tree, INPUTS, "fixture") != before


@pytest.mark.parametrize(
    "operation, expected", [("land_queue", "new"), ("exec", "old")]
)
def test_queue_resolves_new_gates_after_a_switch(
    tmp_path, monkeypatch, capfd, operation, expected
):
    old, new, current = (tmp_path / name for name in ("old", "new", "current"))
    for version in (old, new):
        version.mkdir()
        cli = version / "agentctl"
        cli.write_text(f"#!/bin/sh\necho {version.name}\n")
        cli.chmod(0o755)
    current.symlink_to(old)
    monkeypatch.setattr(devenv, "DEFAULT_PATH", str(current))
    monkeypatch.setattr(sys, "argv", [str(old / "agentctl-devenv")])
    monkeypatch.setenv("PATH", f"{old}:{current}:{os.environ['PATH']}")
    monkeypatch.setenv("AGENTCTL_OPERATION", operation)
    shell = tmp_path / "shell"
    shell.write_text("")
    # Switch after the queue process acquired its PATH, before its gate.
    code = 'rm "$1" && ln -s "$2" "$1" && agentctl'
    assert (
        devenv._run_command(
            shell, ["bash", "-c", code, "queue", str(current), str(new)]
        )
        == 0
    )
    assert capfd.readouterr().out.strip() == expected
