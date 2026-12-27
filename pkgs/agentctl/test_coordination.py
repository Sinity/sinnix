"""Announced operations and build-output expiry."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from agentctl import build_output, cli, job_queries, launch
from agentctl.config import Config
from agentctl.projects import ProjectConfigError, load_project_adapter
from conftest import FakePueue, read_launch


def announced(project_root: Path):
    descriptor = project_root / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text().replace(
            'exec = ["fixture-nightly"]', 'exec = ["fixture-nightly"]\nannounce = true'
        )
    )
    return load_project_adapter(project_root)


def test_announce_must_be_a_boolean(project_root: Path) -> None:
    descriptor = project_root / ".agentctl" / "project.toml"
    descriptor.write_text(
        descriptor.read_text().replace(
            'exec = ["fixture-nightly"]', 'exec = ["fixture-nightly"]\nannounce = "yes"'
        )
    )
    with pytest.raises(ProjectConfigError, match="announce"):
        load_project_adapter(project_root)


def test_second_caller_of_an_announced_operation_is_told_who_holds_it(
    fake_pueue: FakePueue,
    config: Config,
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Breaks if a second activation request no longer names the first one's
    session, start time and commit, or if an unannounced job is listed."""
    subprocess.run(["git", "init", "-q", str(project_root)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(project_root),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "fixture",
        ],
        check=True,
    )
    head = subprocess.run(
        ["git", "-C", str(project_root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    project = announced(project_root)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "first-session-id")
    first = launch.start_operation(config, project, project.operation("nightly"))
    launch.start_operation(config, project, project.operation("check"))
    assert read_launch(config, fake_pueue.task(first["task_id"]))["revision"] == {
        "commit": head,
        "dirty": False,
    }

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "second-session-id")
    location = config.state_dir / "agentctl.json"
    location.parent.mkdir(parents=True, exist_ok=True)
    location.write_text(
        json.dumps(
            {
                "project_roots": [str(project_root)],
                "state_dir": str(config.state_dir),
                "event_spool": str(config.event_spool),
            }
        )
    )
    monkeypatch.setenv("AGENTCTL_CONFIG", str(location))
    assert cli.main(["job", "start", "fixture", "nightly"]) == 0

    captured = capsys.readouterr()
    assert "another activation holds the queue: fixture:nightly #1 is running" in (
        captured.err
    )
    assert "claude session first-se" in captured.err
    assert f"commit {head[:9]}" in captured.err
    ahead = json.loads(captured.out)["announced_ahead"]
    assert [row["task_id"] for row in ahead] == [first["task_id"]]
    rows = job_queries.snapshot_jobs(10, config)["jobs"]
    by_task = {row["task_id"]: row for row in rows}
    assert by_task[1]["announce"] is True and by_task[1]["revision"]["commit"] == head
    assert "announce" not in by_task[2]


# ---------------------------------------------------------------- build output


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def worktrees(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_pueue: FakePueue):
    """Three checkouts with ignored build output: two old and one fresh."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("SINNIX_CARGO_CACHE_ROOT", str(tmp_path / "cargo"))
    root = tmp_path / "trees"
    old = time.time() - 40 * 86400
    for name in ("old", "fresh", "other-old"):
        tree = root / name
        tree.mkdir(parents=True)
        git(tree, "init", "-q", "-b", "master")
        (tree / ".gitignore").write_text("target/\nnode_modules/\n")
        (tree / "source.txt").write_text("source")
        (tree / "build").mkdir()
        (tree / "build" / "tracked.txt").write_text("a tracked directory named build")
        git(tree, "add", ".")
        git(
            tree,
            # A detached auto-maintenance would race the timestamp pass below.
            "-c",
            "maintenance.auto=false",
            "-c",
            "gc.auto=0",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-qm",
            "fixture",
        )
        (tree / "target").mkdir()
        (tree / "target" / "artifact").write_bytes(b"x" * 8192)
        if name != "fresh":
            for path in [tree, *tree.rglob("*")]:
                os.utime(path, (old, old))
    return root


def cache_entry(tmp_path: Path, checkout: Path, age_days: float) -> Path:
    import hashlib

    key = hashlib.sha256(str(checkout.resolve()).encode()).hexdigest()[:32]
    entry = tmp_path / "cargo" / str(os.getuid()) / key
    (entry / "target" / "debug" / "deps").mkdir(parents=True)
    (entry / "target" / "debug" / ".cargo-lock").write_text("")
    (entry / "target" / "debug" / "deps" / "libfixture.rlib").write_bytes(b"y" * 8192)
    (entry / "checkout").write_bytes(os.fsencode(checkout.resolve()) + b"\n")
    stamp = time.time() - age_days * 86400
    for path in [entry, *entry.rglob("*")]:
        os.utime(path, (stamp, stamp))
    return entry


def test_report_sizes_ignored_build_output(
    config: Config, worktrees: Path, tmp_path: Path
) -> None:
    cache_entry(tmp_path, worktrees / "old", 40)

    listing = build_output.report(config, roots=[worktrees])

    rows = {row["name"]: row for row in listing["worktrees"]}
    assert [item["kind"] for item in rows["old"]["outputs"]] == [
        "in-tree",
        "cargo-cache",
    ]
    assert rows["old"]["bytes"] >= 16384
    assert rows["old"]["idle_days"] >= 39 and rows["fresh"]["idle_days"] < 1
    # A tracked directory with an output-like name is source, not output.
    assert all(
        Path(item["path"]).name != "build"
        for row in rows.values()
        for item in row.get("outputs", [])
    )


def test_expiry_is_a_dry_run_until_applied_and_removes_only_output(
    config: Config, worktrees: Path, tmp_path: Path
) -> None:
    """Breaks if a dry run deletes, if sources or the checkout are removed, or
    if a fresh checkout loses its build output."""
    entry = cache_entry(tmp_path, worktrees / "old", 40)

    planned = build_output.expire(config, idle_days=30, roots=[worktrees])

    assert planned["applied"] is False
    assert {(item["worktree"], item["kind"]) for item in planned["removed"]} == {
        ("old", "in-tree"),
        ("old", "cargo-cache"),
        ("other-old", "in-tree"),
    }
    assert (worktrees / "old" / "target" / "artifact").exists() and entry.exists()
    assert (worktrees / "other-old" / "target" / "artifact").exists()

    applied = build_output.expire(config, idle_days=30, apply=True, roots=[worktrees])

    assert applied["bytes"] >= 16384
    assert not (worktrees / "old" / "target").exists() and not entry.exists()
    assert (worktrees / "old" / "source.txt").read_text() == "source"
    assert (worktrees / "old" / "build" / "tracked.txt").exists()
    assert git(worktrees / "old", "status", "--porcelain") == ""
    assert (worktrees / "fresh" / "target" / "artifact").exists()
    assert not (worktrees / "other-old" / "target").exists()
    reasons = {item["name"]: item["reason"] for item in applied["kept"]}
    assert "under the 30-day limit" in reasons["fresh"]


def test_output_paths_limit_both_the_report_and_removal(
    config: Config, worktrees: Path, tmp_path: Path
) -> None:
    chosen = worktrees / "old"
    sibling = worktrees / "other-old"
    entry = cache_entry(tmp_path, chosen, 40)
    listing = build_output.report(config, roots=[worktrees], paths=[chosen, chosen])
    assert [row["path"] for row in listing["worktrees"]] == [str(chosen)]
    with pytest.raises(build_output.BuildOutputError, match="under the selected roots"):
        build_output.expire(
            config, roots=[worktrees], paths=[chosen, tmp_path], idle_days=0, apply=True
        )
    assert entry.exists() and (chosen / "target").exists()
    build_output.expire(
        config, roots=[worktrees], paths=[chosen], idle_days=0, apply=True
    )
    assert not entry.exists() and not (chosen / "target").exists()
    assert (chosen / "source.txt").exists() and (sibling / "target").exists()


def test_targets_of_checkouts_outside_the_roots_expire_too(
    config: Config,
    worktrees: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if a target whose checkout lives outside every worktree root (a
    main checkout, a checkout in session scratch) escapes expiry, or if
    such a checkout loses anything but its compiler cache entry."""
    monkeypatch.setattr(build_output, "worktree_roots", lambda _config: [worktrees])
    elsewhere = tmp_path / "scratch" / "session" / "checkout"
    shutil.copytree(worktrees / "old", elsewhere, symlinks=True)
    old = time.time() - 40 * 86400
    for path in [elsewhere, *elsewhere.rglob("*")]:
        os.utime(path, (old, old))
    entry = cache_entry(tmp_path, elsewhere, 40)
    forged = cache_entry(tmp_path, tmp_path / "forged", 40)
    (forged / "checkout").write_bytes(os.fsencode(elsewhere) + b"\n")

    rows = {row["path"]: row for row in build_output.report(config)["worktrees"]}
    assert rows[str(elsewhere)]["scope"] == "cache"
    assert [item["kind"] for item in rows[str(elsewhere)]["outputs"]] == ["cargo-cache"]
    # Naming roots explicitly examines only those roots.
    assert str(elsewhere) not in {
        row["path"]
        for row in build_output.report(config, roots=[worktrees])["worktrees"]
    }

    applied = build_output.expire(config, idle_days=30, apply=True)

    assert not entry.exists()
    assert forged.exists()  # a marker naming another checkout is not ours
    assert (elsewhere / "target" / "artifact").exists()
    assert (elsewhere / "source.txt").read_text() == "source"
    assert str(elsewhere) in {item["worktree"] for item in applied["removed"]}


def outside_checkout(
    tmp_path: Path, worktrees: Path, age_days: float
) -> tuple[Path, Path]:
    """A checkout outside every root, such as a project's main checkout."""
    checkout = tmp_path / "project" / "repo"
    shutil.copytree(worktrees / "old", checkout, symlinks=True)
    stamp = time.time() - age_days * 86400
    for path in [checkout, *checkout.rglob("*")]:
        os.utime(path, (stamp, stamp))
    return checkout, cache_entry(tmp_path, checkout, age_days)


def test_a_main_checkout_is_judged_by_its_target_not_by_who_sits_in_it(
    config: Config,
    worktrees: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_pueue: FakePueue,
    project_root: Path,
) -> None:
    """Breaks if a shell or a long-running controller in a main checkout keeps
    an idle target, if fresh Git activity there counts as a build, or if a
    process using the target itself does not keep it."""
    monkeypatch.setattr(build_output, "worktree_roots", lambda _config: [worktrees])
    checkout, entry = outside_checkout(tmp_path, worktrees, 40)
    git(checkout, "status")  # Git activity is not use of the target
    project = load_project_adapter(project_root)
    launch.start_operation(
        config, project, project.operation("check"), workspace=checkout
    )
    shell = subprocess.Popen(["sleep", "30"], cwd=checkout)
    builder = subprocess.Popen(["sleep", "30"], cwd=entry / "target" / "debug")
    try:
        kept = build_output.expire(config, idle_days=30, apply=True)
        assert entry.exists()
        reasons = {item["name"]: item["reason"] for item in kept["kept"]}
        assert "use its target" in reasons[str(checkout)]
    finally:
        builder.kill()
        builder.wait()
    try:
        applied = build_output.expire(config, idle_days=30, apply=True)
    finally:
        shell.kill()
        shell.wait()
    assert not entry.exists()
    assert str(checkout) in {item["worktree"] for item in applied["removed"]}


def test_a_locked_checkout_keeps_its_target_until_dependencies_change(
    config: Config, worktrees: Path, tmp_path: Path
) -> None:
    """Breaks if a verification slot's output expires by age or when only a
    shared repository's pin moves, if a target from before a replaced package
    or toolchain survives, or if replacing the target takes the slot's other
    output."""
    repository = worktrees / "fresh"
    slot = worktrees / "fixture-verify-0"
    identity = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test")

    def land(name: str, days_ago: int, content: str = "") -> None:
        stamp = f"{int(time.time()) - days_ago * 86400} +0000"
        (repository / name).write_text(content)
        git(repository, "add", name)
        subprocess.run(
            ["git", "-C", str(repository), *identity, "commit", "-qm", name],
            env={**os.environ, "GIT_COMMITTER_DATE": stamp},
            check=True,
        )
        git(repository, "update-ref", "refs/remotes/origin/master", "HEAD")

    git(
        repository,
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/master",
    )
    shared = "https://example.test/fixture/shared"

    def cargo_lock(pin: str, *packages: str) -> str:
        rows = [f'[[package]]\nname = "shared"\nversion = "1.0.0"\n'
                f'source = "git+{shared}?branch=master#{pin}"\n']  # fmt: skip
        for package in packages:
            name, version = package.split("@")
            rows.append(
                f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
                'source = "registry+https://example.test/index"\n'
            )
        return "\n".join(rows)

    def flake_lock(shared_pin: str, compiler_pin: str) -> str:
        locked = {
            "shared": {"type": "git", "url": shared, "rev": shared_pin},
            "compiler": {
                "type": "github",
                "owner": "fixture",
                "repo": "compiler",
                "rev": compiler_pin,
            },
        }
        nodes = {name: {"locked": pin} for name, pin in locked.items()}
        return json.dumps({"nodes": {"root": {}, **nodes}})

    land("Cargo.lock", 50, cargo_lock("a1", "hex@1.0.0"))
    land("flake.lock", 49, flake_lock("a0", "c1"))
    land("unrelated.txt", 1, "text")
    git(repository, "worktree", "add", "-q", "--detach", "--lock", str(slot))
    (slot / "target").mkdir()
    (slot / "target" / "artifact").write_text("in-tree output")
    entry = cache_entry(tmp_path, slot, 40)
    tag = entry / "target" / "CACHEDIR.TAG"
    tag.write_text("")
    os.utime(tag, (time.time() - 40 * 86400,) * 2)

    def expired(*, apply: bool = False) -> bool:
        result = build_output.expire(
            config, idle_days=0, apply=apply, roots=[worktrees], paths=[slot]
        )
        return bool(result["removed"])

    assert not expired(apply=True) and entry.exists()
    # The shared pin moves in either lock, and a package is added.
    land("Cargo.lock", 9, cargo_lock("a2", "hex@1.0.0", "syn@2.0.0"))
    land("flake.lock", 8, flake_lock("a3", "c1"))
    assert not expired()
    land("Cargo.lock", 7, cargo_lock("a2", "hex@1.0.1", "syn@2.0.0"))
    assert expired()
    land("Cargo.lock", 6, cargo_lock("a2", "hex@1.0.0"))
    assert not expired()
    land("rust-toolchain.toml", 5, "[toolchain]")
    assert expired()
    land("rust-toolchain.toml", 4)
    land("flake.lock", 3, flake_lock("a3", "c2"))
    assert expired(apply=True)
    assert not entry.exists()
    assert (slot / "target" / "artifact").exists()


def test_a_checkout_with_an_unfinished_job_or_a_process_keeps_its_output(
    config: Config, worktrees: Path, fake_pueue: FakePueue, project_root: Path
) -> None:
    project = load_project_adapter(project_root)
    launch.start_operation(
        config, project, project.operation("check"), workspace=worktrees / "old"
    )
    sleeper = subprocess.Popen(["sleep", "30"], cwd=worktrees / "other-old")
    try:
        applied = build_output.expire(
            config, idle_days=30, apply=True, roots=[worktrees]
        )
    finally:
        sleeper.kill()
        sleeper.wait()

    reasons = {item["name"]: item["reason"] for item in applied["kept"]}
    assert "job #1 fixture:check running" in reasons["old"]
    assert "process(es) work here" in reasons["other-old"]
    assert applied["removed"] == []
    assert (worktrees / "old" / "target" / "artifact").exists()
    assert (worktrees / "other-old" / "target" / "artifact").exists()


def test_a_marker_without_a_target_is_not_output(
    config: Config, worktrees: Path, tmp_path: Path
) -> None:
    """Breaks if an entry whose target was removed is listed with an unknown size."""
    entry = cache_entry(tmp_path, worktrees / "fresh", 0)
    shutil.rmtree(entry / "target")
    rows = {
        row["name"]: row
        for row in build_output.report(config, roots=[worktrees])["worktrees"]
    }
    assert [item["kind"] for item in rows["fresh"]["outputs"]] == ["in-tree"]
    assert rows["fresh"]["bytes"] is not None


def test_expiry_revalidates_each_checkout_at_removal(
    config: Config, worktrees: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Output that became tracked, or a checkout that became live, after
    selection is kept."""
    real_report = build_output.report
    sleepers: list[subprocess.Popen] = []

    def report(*args, **kwargs):
        listing = real_report(*args, **kwargs)
        if kwargs.get("measure", True):  # the selection pass
            git(worktrees / "old", "add", "-f", "target/artifact")
            sleepers.append(
                subprocess.Popen(["sleep", "30"], cwd=worktrees / "other-old")
            )
        return listing

    monkeypatch.setattr(build_output, "report", report)
    try:
        applied = build_output.expire(
            config, idle_days=30, apply=True, roots=[worktrees]
        )
    finally:
        for sleeper in sleepers:
            sleeper.kill()
            sleeper.wait()
    assert applied["removed"] == []
    assert (worktrees / "old" / "target" / "artifact").exists()
    assert (worktrees / "other-old" / "target" / "artifact").exists()
    reasons = {item["name"]: item["reason"] for item in applied["kept"]}
    assert "no longer build output" in reasons["old"]
    assert "process(es) work here" in reasons["other-old"]


def test_cache_eviction_keeps_a_target_a_release_build_holds(
    config: Config, worktrees: Path, tmp_path: Path
) -> None:
    import fcntl

    entry = cache_entry(tmp_path, worktrees / "old", 40)
    release = entry / "target" / "release"
    release.mkdir()
    (release / ".cargo-lock").write_text("")
    planned = build_output.report(config, roots=[worktrees])
    assert planned  # the selection sees no held lock yet
    with (release / ".cargo-lock").open() as held:
        real_held_locks = build_output._held_locks
        build_output._held_locks = lambda _entry: []  # a build starting later
        try:
            fcntl.flock(held, fcntl.LOCK_EX)
            applied = build_output.expire(
                config,
                idle_days=0,
                apply=True,
                roots=[worktrees],
                paths=[worktrees / "old"],
            )
        finally:
            build_output._held_locks = real_held_locks
    assert entry.exists() and (release / ".cargo-lock").exists()
    reasons = [item["reason"] for item in applied["kept"]]
    assert any("a build holds" in reason for reason in reasons), reasons
    assert not (worktrees / "old" / "target").exists()
