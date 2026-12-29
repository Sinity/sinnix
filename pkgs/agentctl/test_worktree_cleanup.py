"""Publication checks, recovery refs and cache removal for idle worktrees."""

import hashlib
import json
import os
import shutil
import subprocess
import threading
import time

import pytest
from agentctl import cli, worktrees
from agentctl import worktree_cleanup as cleanup

CACHE_TAG = b"Signature: 8a477f597d28d172789f06886806bc55"


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def checkout(config, project_root, tmp_path, monkeypatch, fake_pueue):
    from agentctl.projects import load_project_adapter

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(name, raising=False)
    git(project_root, "init", "-q", "-b", "master")
    git(project_root, "config", "user.name", "Fixture")
    git(project_root, "config", "user.email", "fixture@example.test")
    (project_root / "tracked.txt").write_text("committed")
    (project_root / ".gitignore").write_text("ignored*\n.agentctl/output*\n")
    git(project_root, "add", ".")
    git(project_root, "commit", "-qm", "fixture")
    path = tmp_path / "candidate checkout"
    git(project_root, "worktree", "add", "-qb", "candidate", str(path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("SINNIX_CARGO_CACHE_ROOT", str(tmp_path / "compiler-cache"))
    return config, load_project_adapter(project_root), path


def drop(checkout, *, checkout_only=False):
    config, project, path = checkout
    result = cleanup.clean(config, project, paths=[path], checkout_only=checkout_only)
    return result["kept"][0]["reason"] if result["kept"] else None


@pytest.mark.parametrize("checkout_only", [False, True])
def test_cleanup_refuses_reused_foreign_checkout_path(
    checkout, tmp_path, monkeypatch, checkout_only
):
    _, project, path = checkout
    shutil.rmtree(path)
    git(tmp_path, "clone", "-q", str(project.root), str(path))
    retained = path / "ignored-private.txt"
    retained.write_bytes(b"foreign repository content")
    assert git(path, "status", "--porcelain") == ""
    assert git(path, "rev-parse", "HEAD") == git(project.root, "rev-parse", "candidate")

    def no_remove(*args, **kwargs):
        raise AssertionError("foreign checkout must refuse before removal")

    monkeypatch.setattr(cleanup, "_remove", no_remove)
    reason = drop(checkout, checkout_only=checkout_only)
    assert reason and "another Git repository" in reason
    assert retained.read_bytes() == b"foreign repository content"


def test_cleanup_keeps_inaccessible_detached_checkout(checkout, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory mode checks")
    _, _, path = checkout
    git(path, "checkout", "--detach")

    def no_remove(*args, **kwargs):
        raise AssertionError("unavailable checkout must not reach removal")

    monkeypatch.setattr(cleanup, "_remove", no_remove)
    mode = path.stat().st_mode & 0o7777
    path.chmod(0)
    try:
        reason = drop(checkout)
        assert reason and str(path) in reason
    finally:
        path.chmod(mode)
    assert path.is_dir()


def test_post_removal_broken_link_is_retained_as_residue(checkout, monkeypatch):
    _, project, path = checkout
    head = git(project.root, "rev-parse", "candidate")

    run = cleanup._git

    def leave_broken_link(root, *args):
        result = run(root, *args)
        if args[:2] == ("worktree", "remove"):
            path.symlink_to(path.parent / "absent")
        return result

    monkeypatch.setattr(cleanup, "_git", leave_broken_link)
    reason = drop(checkout)
    assert reason and "remains after removal" in reason
    assert path.is_symlink()
    assert git(project.root, "rev-parse", "candidate") == head


def test_unreadable_untracked_agent_state_prevents_release(checkout, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory mode checks")
    _, _, path = checkout
    state = path / ".agentctl" / "interrupted"
    state.mkdir(parents=True)
    payload = state / "payload.bin"
    payload.write_bytes(b"original interrupted output")

    def refuse_removal(*args, **kwargs):
        pytest.fail("release attempted with inaccessible unpublished state")

    monkeypatch.setattr(cleanup, "_remove", refuse_removal)
    state.chmod(0)
    try:
        reason = drop(checkout)
        assert reason and "git status" in reason and ".agentctl/interrupted/" in reason
    finally:
        state.chmod(0o700)
    assert payload.read_bytes() == b"original interrupted output"


@pytest.fixture
def owned(checkout, fake_pueue, monkeypatch):
    forge(monkeypatch)
    return checkout


def cache(path):
    target = path / "target"
    target.mkdir()
    (target / "CACHEDIR.TAG").write_bytes(CACHE_TAG + b"\n")
    (target / "compiled").write_bytes(b"disposable synthetic output")
    # A real Git ignore, with no uncommitted source change.
    common = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with open(common + "/info/exclude", "a") as f:
        f.write("\ntarget/\n")
    return target


def clean(owned, *, checkout_only=False):
    config, project, path = owned
    return cleanup.clean(
        config,
        project,
        paths=[path] if checkout_only else None,
        checkout_only=checkout_only,
    )


def test_ancestor_removes_checkout_cache_and_branch_with_recovery(owned):
    config, project, path = owned
    head = git(path, "rev-parse", "HEAD")
    cache(path)
    result = clean(owned)
    assert result["removed"] == ["candidate"] and not result["kept"]
    assert not path.exists()
    assert (
        head
        in git(
            project.root,
            "for-each-ref",
            "--format=%(objectname)",
            "refs/agentctl/recovery",
        ).splitlines()
    )
    assert (
        subprocess.run(
            [
                "git",
                "-C",
                str(project.root),
                "show-ref",
                "--quiet",
                "refs/heads/candidate",
            ]
        ).returncode
        == 1
    )


def test_idle_days_keeps_a_fresh_published_checkout_until_it_goes_unused(owned):
    """Breaks if a scheduled pass retires a checkout just made from the default
    branch (published by definition) before its owner has used it, or keeps
    one that has gone unused past the limit."""
    config, project, path = owned
    result = cleanup.clean(config, project, idle_days=2)
    assert result["removed"] == []
    assert "under the 2-day limit" in result["kept"][0]["reason"]
    assert path.is_dir()

    old = time.time() - 5 * 86400
    git_dir = git(path, "rev-parse", "--path-format=absolute", "--git-dir")
    for stamp in (
        path,
        *(f"{git_dir}/{name}" for name in ("HEAD", "index", "logs/HEAD")),
    ):
        if os.path.exists(stamp):
            os.utime(stamp, (old, old))
    result = cleanup.clean(config, project, idle_days=2)
    assert result["removed"] == ["candidate"] and not path.exists()


def test_unique_unpublished_change_is_kept(owned):
    _, _, path = owned
    (path / "feature").write_text("unpublished\n")
    git(path, "add", "feature")
    git(path, "commit", "-qm", "feature")
    result = clean(owned)
    assert not result["removed"]
    reason = result["kept"][0]["reason"]
    assert reason.startswith("publication not proved: HEAD ")
    assert "no merged PR for branch candidate" in reason
    assert (path / "feature").read_text() == "unpublished\n"


def external_cache(path, root):
    parent = (
        root / str(os.getuid()) / hashlib.sha256(os.fsencode(path)).hexdigest()[:32]
    )
    target = parent / "target"
    target.mkdir(parents=True)
    (target / "CACHEDIR.TAG").write_bytes(CACHE_TAG + b"\n")
    (target / "object").write_bytes(b"compiled")
    (parent / "checkout").write_bytes(os.fsencode(path) + b"\n")
    return parent


@pytest.mark.parametrize("with_origin", [False, True])
def test_checkout_only_releases_unpublished_paths_and_restores_source(
    owned, monkeypatch, tmp_path, capsys, with_origin
):
    config, project, path = owned
    (path / "feature").write_bytes(b"unpublished\n")
    git(path, "add", "feature")
    git(path, "commit", "-qm", "feature")
    head = git(path, "rev-parse", "HEAD")
    root = tmp_path / "compiler-cache"
    candidate_cache = external_cache(path, root)
    second, sibling = tmp_path / "second", tmp_path / "sibling"
    git(project.root, "worktree", "add", "-qb", "second", str(second))
    git(project.root, "worktree", "add", "-qb", "sibling", str(sibling))
    sibling_cache = external_cache(sibling, root)
    if with_origin:
        remote = origin(owned)
        git(path, "push", "-q", "origin", "candidate")
    else:
        assert git(project.root, "remote") == ""
    assert "publication not proved" in drop(owned)
    assert path.is_dir() and candidate_cache.is_dir()

    trace = tmp_path / "checkout-only-trace.jsonl"
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))

    def no_forge(*args, **kwargs):
        pytest.fail("checkout-only cleanup must not ask the forge")

    monkeypatch.setattr(cleanup, "check_output", no_forge)
    monkeypatch.setattr(cli, "load_config", lambda *_: config)
    assert (
        cli.main(
            [
                "worktree",
                "clean",
                "fixture",
                "--checkout-only",
                "--json",
                "--path",
                str(path),
                "--path",
                str(second),
            ]
        )
        == cli.EXIT_OK
    )
    result = json.loads(capsys.readouterr().out)
    assert set(result["removed"]) == {"candidate", "second"} and not result["kept"]
    assert not path.exists() and not second.exists() and not candidate_cache.exists()
    assert sibling.is_dir()
    assert (sibling_cache / "target/object").read_bytes() == b"compiled"
    assert git(project.root, "rev-parse", "refs/heads/candidate") == head
    assert git(project.root, "rev-parse", "refs/heads/second")
    if with_origin:
        assert git(remote, "rev-parse", "refs/heads/candidate") == head
    commands = [json.loads(line) for line in trace.read_text().splitlines()]
    assert not any(
        {"fetch", "ls-remote", "push", "remote"}.intersection(event["argv"])
        for event in commands
        if event["event"] == "start"
    )
    token = hashlib.sha256(os.fsencode(path)).hexdigest()[:16]
    ref = f"refs/agentctl/recovery/checkouts/{token}/{head}"
    assert git(project.root, "rev-parse", "--verify", ref + "^{commit}") == head
    git(project.root, "worktree", "add", "-q", str(path), "candidate")
    assert git(path, "rev-parse", "HEAD") == head
    assert git(path, "status", "--porcelain") == ""
    assert (path / "feature").read_bytes() == b"unpublished\n"
    assert (path / "tracked.txt").read_bytes() == b"committed"


def test_checkout_only_refuses_main_unregistered_and_detached_paths(owned, tmp_path):
    config, project, path = owned
    git(path, "checkout", "-q", "--detach")
    unregistered = tmp_path / "unregistered"
    unregistered.mkdir()
    result = cleanup.clean(
        config, project, paths=[project.root, unregistered, path], checkout_only=True
    )
    assert not result["removed"]
    assert {row["branch"]: row["reason"] for row in result["kept"]} == {
        str(unregistered): "checkout is not registered",
        "master": "checkout is locked or is the project's main checkout",
        str(path): "--checkout-only requires a named local branch",
    }
    assert all(item.is_dir() for item in (project.root, unregistered, path))


@pytest.mark.parametrize("checkout_only", [False, True])
def test_keeps_clean_worktree_with_pending_merge(owned, checkout_only):
    _, project, path = owned
    git(project.root, "commit", "--allow-empty", "-qm", "empty merge source")
    git(path, "merge", "--no-ff", "--no-commit", "master")
    assert git(path, "status", "--porcelain") == ""
    assert drop(owned, checkout_only=checkout_only) == (
        "checkout has unfinished Git state (MERGE_HEAD)"
    )
    assert path.is_dir()
    git(path, "merge", "--abort")
    assert drop(owned, checkout_only=checkout_only) is None
    assert not path.exists()


@pytest.mark.parametrize("change_branch", [False, True])
@pytest.mark.parametrize("checkout_only", [False, True])
def test_rechecks_branch_and_commit_before_removal(
    owned, monkeypatch, change_branch, checkout_only
):
    _, project, path = owned
    head = git(path, "rev-parse", "HEAD")
    pending_tasks = cleanup.pueue.tasks

    def checkout_changed():
        if change_branch:
            git(path, "switch", "-q", "-c", "other")
        else:
            git(path, "commit", "--allow-empty", "-qm", "later commit")
        return pending_tasks()

    monkeypatch.setattr(cleanup.pueue, "tasks", checkout_changed)
    reason = drop(owned, checkout_only=checkout_only)
    if change_branch:
        assert reason == "checkout is no longer on local branch candidate"
        assert git(path, "rev-parse", "HEAD") == head
        assert git(project.root, "rev-parse", "refs/heads/candidate") == head
    else:
        assert reason == "local branch no longer names the checked HEAD"
        assert git(path, "rev-parse", "HEAD") != head


def origin(owned):
    """A bare origin with master and the candidate branch, as on the forge."""
    _, project, path = owned
    remote = project.root.parent / "origin.git"
    git(project.root.parent, "init", "-q", "--bare", "-b", "master", str(remote))
    git(project.root, "remote", "add", "origin", str(remote))
    git(project.root, "push", "-q", "origin", "master")
    git(project.root, "fetch", "-q", "origin")
    return remote


def squash_merge_on_forge(remote, content):
    """Land the change and unrelated work on origin's master, not locally."""
    clone = remote.parent / "merger"
    git(remote.parent, "clone", "-q", str(remote), str(clone))
    git(clone, "config", "user.name", "Fixture")
    git(clone, "config", "user.email", "fixture@example.test")
    (clone / "feature").write_text(content)
    (clone / "other").write_text("independent\n")
    git(clone, "add", ".")
    git(clone, "commit", "-qm", "squashed feature and later work")
    git(clone, "push", "-q", "origin", "master")
    return git(clone, "rev-parse", "HEAD")


def forge(monkeypatch, *rows):
    calls = []

    def pulls(arguments, **kwargs):
        assert arguments[:3] == ["gh", "pr", "list"]
        calls.append(arguments)
        return json.dumps(rows)

    monkeypatch.setattr(cleanup, "check_output", pulls)
    return calls


def test_squash_merged_pull_request_retires_checkout_without_scanning_patches(
    owned, monkeypatch, tmp_path
):
    config, project, path = owned
    remote = origin(owned)
    (path / "tracked.txt").write_text("published\n")
    git(path, "add", "tracked.txt")
    git(path, "commit", "-qm", "feature")
    head = git(path, "rev-parse", "HEAD")
    git(path, "push", "-q", "origin", "candidate")

    clone = tmp_path / "merger"
    git(tmp_path, "clone", "-q", str(remote), str(clone))
    git(clone, "config", "user.name", "Fixture")
    git(clone, "config", "user.email", "fixture@example.test")
    (clone / "tracked.txt").write_text("published\n")
    git(clone, "commit", "-qam", "squashed feature")
    merge = git(clone, "rev-parse", "HEAD")
    # Worktrunk falls back to patch IDs when the simulated merge conflicts.
    (clone / "tracked.txt").write_text("edited after merge\n")
    git(clone, "commit", "-qam", "later edit")
    git(clone, "push", "-q", "origin", "master")

    calls = forge(
        monkeypatch, {"number": 7, "headRefOid": head, "mergeCommit": {"oid": merge}}
    )
    cache(path)
    sibling = tmp_path / "sibling"
    git(project.root, "worktree", "add", "-qb", "pending", str(sibling))
    sibling.rename(tmp_path / "temporarily unavailable")
    trace = tmp_path / "git-trace.jsonl"
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    result = cleanup.clean(config, project, paths=[path])
    assert result["removed"] == ["candidate"] and not result["kept"], result
    assert calls[0][5:7] == ["--head", "candidate"]
    assert not path.exists()
    assert any(tree.path == sibling for tree in worktrees.registered(project.root))
    assert git(remote, "branch", "--list", "candidate") == ""
    assert git(project.root, "branch", "--list", "candidate") == ""
    assert (
        head
        in git(
            project.root,
            "for-each-ref",
            "--format=%(objectname)",
            "refs/agentctl/recovery",
        ).splitlines()
    )
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    commands = [event["argv"] for event in events if event["event"] == "start"]
    assert any(
        argv[-4:] == ["worktree", "remove", "--", str(path)] for argv in commands
    )
    assert not any(
        "patch-id" in argv or {"diff-tree", "--stdin"} <= set(argv) for argv in commands
    )


def test_default_branch_comes_from_origin_not_the_main_checkouts_branch(
    owned, monkeypatch
):
    from agentctl.projects import load_project_adapter

    config, project, path = owned
    # A descriptor without a workspace section names no default base.
    descriptor = project.root / ".agentctl" / "project.toml"
    text = descriptor.read_text()
    start = text.index("[workspace]")
    end = text.index("[operations.", start)
    descriptor.write_text(text[:start] + text[end:])
    project = load_project_adapter(project.root)
    assert project.workspace is None
    owned = (config, project, path)
    remote = origin(owned)
    # The main checkout sits on an older feature branch that origin also has.
    git(project.root, "switch", "-qc", "elsewhere")
    git(project.root, "push", "-q", "origin", "elsewhere")
    git(project.root, "fetch", "-q", "origin")
    # A checkout cloned long ago, or never fully fetched, has no origin/HEAD,
    # and fetching one branch does not create it.
    git(project.root, "remote", "set-head", "origin", "--delete")
    git(project.root, "config", "remote.origin.followRemoteHEAD", "never")
    (path / "feature").write_text("published\n")
    git(path, "add", "feature")
    git(path, "commit", "-qm", "feature")
    head = git(path, "rev-parse", "HEAD")
    merge = squash_merge_on_forge(remote, "published\n")
    forge(monkeypatch, {"number": 7, "headRefOid": head, "mergeCommit": {"oid": merge}})
    assert cleanup.Published(project).base == merge
    assert clean(owned)["removed"] == ["candidate"]


def test_unmerged_branch_on_forge_is_kept_with_the_missing_fact(owned, monkeypatch):
    _, _, path = owned
    remote = origin(owned)
    (path / "feature").write_text("published\n")
    git(path, "add", "feature")
    git(path, "commit", "-qm", "feature")
    git(path, "push", "-q", "origin", "candidate")
    squash_merge_on_forge(remote, "a different change\n")
    forge(monkeypatch)
    result = clean(owned)
    assert not result["removed"] and path.exists()
    assert "no merged PR for branch candidate" in result["kept"][0]["reason"]
    assert git(remote, "branch", "--list", "candidate").strip() == "candidate"


def test_merged_pull_request_with_another_head_is_kept(owned, monkeypatch):
    _, _, path = owned
    remote = origin(owned)
    (path / "feature").write_text("first\n")
    git(path, "add", "feature")
    git(path, "commit", "-qm", "feature")
    merged_head = git(path, "rev-parse", "HEAD")
    merge = squash_merge_on_forge(remote, "first\n")
    (path / "feature").write_text("second, never published\n")
    git(path, "commit", "-qam", "later")
    forge(
        monkeypatch,
        {"number": 7, "headRefOid": merged_head, "mergeCommit": {"oid": merge}},
    )
    result = clean(owned)
    assert not result["removed"] and path.exists()
    assert "no merged PR has head" in result["kept"][0]["reason"]


def test_dirty_squash_merged_checkout_is_kept_and_names_the_path(owned, monkeypatch):
    _, _, path = owned
    remote = origin(owned)
    (path / "feature").write_text("published\n")
    git(path, "add", "feature")
    git(path, "commit", "-qm", "feature")
    head = git(path, "rev-parse", "HEAD")
    merge = squash_merge_on_forge(remote, "published\n")
    forge(monkeypatch, {"number": 7, "headRefOid": head, "mergeCommit": {"oid": merge}})
    (path / "notes.txt").write_text("unfinished\n")
    result = clean(owned)
    assert not result["removed"] and (path / "notes.txt").exists()
    assert (
        result["kept"][0]["reason"] == "worktree kept; uncommitted changes: notes.txt"
    )
    (path / "notes.txt").unlink()
    (path / "tracked.txt").write_text("edited\n")
    result = clean(owned)
    assert (
        result["kept"][0]["reason"] == "worktree kept; uncommitted changes: tracked.txt"
    )


def test_exact_external_cache_is_removed_with_its_checkout(
    owned, monkeypatch, tmp_path
):
    _, _, path = owned

    root = tmp_path / "compiler-cache"
    parent = external_cache(path, root)
    other = root / "untouched"
    other.mkdir()
    (other / "private").write_bytes(b"other cache")
    monkeypatch.setenv("SINNIX_CARGO_CACHE_ROOT", str(root))
    result = clean(owned)
    assert (
        result["removed"] == ["candidate"] and not path.exists() and not parent.exists()
    )
    assert (other / "private").read_bytes() == b"other cache"


def test_empty_nextest_directory_skeleton_is_disposable(owned):
    _, project, path = owned
    common = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with open(common + "/info/exclude", "a") as f:
        f.write("\ntarget/\n")
    (path / "target/nextest/run").mkdir(parents=True)
    assert clean(owned)["removed"] == ["candidate"]


def test_forge_failure_keeps_unpublished_checkout_and_names_the_error(
    owned, monkeypatch
):
    _, _, path = owned
    (path / "tracked.txt").write_text("private change")
    git(path, "commit", "-qam", "local change")

    def unavailable(command, **kwargs):
        raise subprocess.CalledProcessError(1, command, stderr="forge unavailable")

    monkeypatch.setattr(cleanup, "check_output", unavailable)
    result = clean(owned)
    assert not result["removed"] and path.exists()
    assert "forge unavailable" in result["kept"][0]["reason"]


def test_forge_head_must_match_exactly_and_merge_must_be_published(owned, monkeypatch):
    _, project, path = owned
    (path / "feature").write_text("candidate")
    git(path, "add", "feature")
    git(path, "commit", "-qm", "feature")
    head = git(path, "rev-parse", "HEAD")
    base = git(project.root, "rev-parse", "HEAD")
    for merge in (head, base[:12], "f" * len(base), None):
        forge(monkeypatch, {"headRefOid": head, "mergeCommit": {"oid": merge}})
        assert "not on the fetched default branch" in cleanup.Published(
            project
        ).missing(head)
    calls = forge(monkeypatch, {"headRefOid": head, "mergeCommit": {"oid": base}})
    published = cleanup.Published(project)
    assert published.missing(head) is None
    assert published.missing(head) is None and len(calls) == 1
    assert calls[0][5:7] == ["--search", head]
    (path / "later").write_text("unpublished")
    git(path, "add", "later")
    git(path, "commit", "-qm", "later")
    assert published.missing(git(path, "rev-parse", "HEAD"))


def test_a_new_commit_after_publication_check_is_not_removed(owned, monkeypatch):
    _, _, path = owned
    save_ref = cleanup._recovery_ref

    def changed(*args, **kwargs):
        result = save_ref(*args, **kwargs)
        (path / "new-work").write_text("unpublished")
        git(path, "add", "new-work")
        git(path, "commit", "-qm", "new work")
        return result

    monkeypatch.setattr(cleanup, "_recovery_ref", changed)
    result = clean(owned)
    assert result["kept"] and (path / "new-work").read_text() == "unpublished"


@pytest.mark.parametrize(
    "marker", [b"other checkout\n", b"", b"extra\nlines\n", b"\xff"]
)
@pytest.mark.parametrize("checkout_only", [False, True])
def test_external_cache_with_wrong_checkout_marker_is_kept(
    owned, monkeypatch, tmp_path, marker, checkout_only
):
    _, _, path = owned
    root = tmp_path / "cache"
    parent = (
        root
        / str(os.getuid())
        / hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:32]
    )
    target = parent / "target"
    target.mkdir(parents=True)
    (target / "CACHEDIR.TAG").write_bytes(CACHE_TAG + b"\n")
    (parent / "checkout").write_bytes(marker)
    monkeypatch.setenv("SINNIX_CARGO_CACHE_ROOT", str(root))
    result = clean(owned, checkout_only=checkout_only)
    assert result["kept"] and path.exists() and target.exists()
    assert (parent / "checkout").read_bytes() == marker


def test_external_cache_with_symlinked_checkout_marker_is_kept(
    owned, monkeypatch, tmp_path
):
    _, _, path = owned
    root = tmp_path / "cache"
    parent = (
        root
        / str(os.getuid())
        / hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:32]
    )
    target = parent / "target"
    target.mkdir(parents=True)
    (target / "CACHEDIR.TAG").write_bytes(CACHE_TAG + b"\n")
    outside = tmp_path / "marker"
    outside.write_text(str(path.resolve()) + "\n")
    (parent / "checkout").symlink_to(outside)
    monkeypatch.setenv("SINNIX_CARGO_CACHE_ROOT", str(root))
    result = clean(owned)
    assert result["kept"] and path.exists() and target.exists()
    assert (parent / "checkout").is_symlink()
    assert outside.read_text() == str(path.resolve()) + "\n"


def test_equal_default_tree_removes_squashed_checkout(owned):
    _, project, path = owned
    (path / "feature").write_text("published")
    git(path, "add", "feature")
    git(path, "commit", "-qm", "feature")
    head = git(path, "rev-parse", "HEAD")
    (project.root / "feature").write_text("published")
    git(project.root, "add", "feature")
    git(project.root, "commit", "-qm", "squashed feature")
    published = cleanup.Published(project)
    assert git(path, "merge-base", head, published.base) != head
    assert git(path, "rev-parse", "HEAD^{tree}") == published.tree
    assert clean(owned)["removed"] == ["candidate"]


@pytest.mark.parametrize("change", ["locked", "dirty"])
@pytest.mark.parametrize("checkout_only", [False, True])
def test_git_rejects_last_minute_checkout_changes(
    owned, monkeypatch, change, checkout_only
):
    _, project, path = owned
    head = git(path, "rev-parse", "HEAD")
    pending_tasks = cleanup.pueue.tasks

    def checkout_changed():
        if change == "locked":
            git(project.root, "worktree", "lock", str(path), "--reason", "fixture")
        else:
            (path / "tracked.txt").write_text("later edit\n")
        return pending_tasks()

    monkeypatch.setattr(cleanup.pueue, "tasks", checkout_changed)
    result = clean(owned, checkout_only=checkout_only)
    assert not result["removed"] and path.is_dir()
    reason = result["kept"][0]["reason"]
    expected = (
        "cannot remove a locked working tree"
        if change == "locked"
        else "contains modified"
    )
    assert expected in reason
    assert git(project.root, "rev-parse", "refs/heads/candidate") == head


@pytest.mark.parametrize("state", ["Queued", "Running", "Paused"])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("checkout_only", [False, True])
def test_unfinished_queue_job_keeps_checkout(
    owned, fake_pueue, state, nested, checkout_only
):
    from dataclasses import replace

    _, _, path = owned
    working_directory = path / "build" if nested else path
    task_id = fake_pueue.add(
        group="normal",
        label="fixture:build",
        command=["agentctl-run", "/state/inputs/job.json"],
        working_directory=working_directory,
    )
    fake_pueue._tasks[task_id] = replace(fake_pueue._tasks[task_id], status=state)
    result = clean(owned, checkout_only=checkout_only)
    assert not result["removed"] and path.is_dir()
    assert result["kept"] == [
        {
            "branch": "candidate",
            "reason": f"unfinished job: task {task_id} 'fixture:build' {state.lower()} cwd {working_directory}",
        }
    ]


def test_ignored_files_are_removed_with_published_checkout(owned):
    _, _, path = owned
    (path / "ignored-output.bin").write_bytes(b"disposable output")
    result = clean(owned)
    assert result["removed"] == ["candidate"] and not result["kept"]
    assert not path.exists()


def test_published_checkout_stays_while_a_process_uses_a_subdirectory(owned):
    _, _, path = owned
    nested = path / "ignored-cwd"
    nested.mkdir()
    with subprocess.Popen(["cat"], cwd=nested, stdin=subprocess.PIPE) as holder:
        try:
            assert clean(owned)["kept"] == [
                {
                    "branch": "candidate",
                    "reason": f"checkout is in use by process {holder.pid}",
                }
            ]
            assert nested.is_dir()
        finally:
            holder.terminate()
    assert clean(owned)["removed"] == ["candidate"]


@pytest.mark.parametrize("checkout_only", [False, True])
def test_checkout_stays_while_a_file_is_open(owned, checkout_only):
    _, _, path = owned
    with (path / "tracked.txt").open("rb") as held:
        assert clean(owned, checkout_only=checkout_only)["kept"] == [
            {
                "branch": "candidate",
                "reason": f"checkout is in use by process {os.getpid()}",
            }
        ]
        assert held.read() == b"committed"
    assert clean(owned, checkout_only=checkout_only)["removed"] == ["candidate"]


def test_git_keeps_a_checkout_with_an_initialized_submodule(owned):
    _, project, path = owned
    remote = origin(owned)
    git(
        project.root,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(remote),
        "vendor",
    )
    git(project.root, "commit", "-qm", "submodule")
    git(project.root, "push", "-q", "origin", "master")
    git(path, "merge", "--ff-only", "master")
    git(path, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
    git(path / "vendor", "branch", "local-branch")

    assert git(path, "status", "--porcelain") == ""
    result = clean(owned)
    assert not result["removed"]
    assert "containing submodules" in result["kept"][0]["reason"]
    assert git(path / "vendor", "rev-parse", "refs/heads/local-branch")


def test_removal_keeps_the_branch_for_agentctl_to_retire(owned):
    _, project, path = owned
    (path / "tracked.txt").write_text("candidate\n")
    git(path, "commit", "-qam", "candidate")
    head = git(path, "rev-parse", "HEAD")
    git(project.root, "cherry-pick", "--no-commit", head)
    git(project.root, "commit", "-qm", "squashed candidate")
    tree = next(
        tree for tree in worktrees.registered(project.root) if tree.path == path
    )

    cleanup._remove(project, tree, head)

    assert not path.exists()
    assert git(project.root, "rev-parse", "refs/heads/candidate") == head


def test_detached_recovery_keeps_each_head_for_a_reused_path(owned):
    _, project, path = owned
    git(path, "checkout", "-q", "--detach")
    first = git(path, "rev-parse", "HEAD")
    git(path, "commit", "--allow-empty", "-qm", "later detached head")
    second = git(path, "rev-parse", "HEAD")

    first_ref = cleanup._recovery_ref(project.root, path, first)
    second_ref = cleanup._recovery_ref(project.root, path, second)

    assert first_ref != second_ref
    assert git(project.root, "rev-parse", f"{first_ref}^{{commit}}") == first
    assert git(project.root, "rev-parse", f"{second_ref}^{{commit}}") == second


def test_listing_marks_main_detached_and_locked_checkouts(owned):
    _, project, path = owned
    git(path, "checkout", "-q", "--detach")
    git(project.root, "worktree", "lock", str(path))

    assert worktrees.registered(project.root) == (
        worktrees.Worktree(branch="master", path=project.root, main=True),
        worktrees.Worktree(branch=None, path=path, locked=True),
    )


def test_missing_repository_fails_to_list_checkouts(tmp_path):
    with pytest.raises(worktrees.WorktreeError):
        worktrees.registered(tmp_path / "absent")


def test_main_and_linked_checkouts_take_the_same_removal_lock(owned):
    _, project, path = owned
    events = []
    start = threading.Barrier(2)

    def hold_lock(root):
        start.wait(timeout=5)
        with worktrees.repository_locked(root):
            events.append(("enter", root))
            time.sleep(0.05)
            events.append(("exit", root))

    threads = [
        threading.Thread(target=hold_lock, args=(root,))
        for root in (project.root, path)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert [action for action, _ in events] == ["enter", "exit", "enter", "exit"]
    assert events[0][1] == events[1][1]
    assert events[2][1] == events[3][1]
