"""Typed project actions over real git checkouts."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

import anyio
import pytest
from conftest import call, error, ok
from sinnix_agent_gateway import projects as projects_module
from sinnix_agent_gateway import server as server_module
from sinnix_agent_gateway.action import MutationControls
from sinnix_agent_gateway.actions import files, projects
from sinnix_agent_gateway.app import create_server
from sinnix_agent_gateway.config import GatewayConfig, ProjectConfig
from sinnix_agent_gateway.contracts import VerbFamily
from sinnix_agent_gateway.locators import BeadLocator, CheckoutLocator, ProjectLocator
from sinnix_agent_gateway.projects import ProjectError, ProjectPreconditionError
from sinnix_agent_gateway.tooling import build_tool


@pytest.fixture(autouse=True)
def serve_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        server_module,
        "ALL_ACTIONS",
        (*files.ACTIONS, *projects.ACTIONS),
    )


def git(path: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *arguments], check=True, capture_output=True, text=True
    ).stdout.strip()


def test_search_large_lines_and_requested_count(tmp_path: Path) -> None:
    config, project, _ = fixture(tmp_path)
    server = create_server(config)
    rt = server._sinnix_revision_publisher.runtime
    long_line = "needle " + "x" * 1_100_000
    (project / "large.txt").write_text(long_line + "\n" + "needle\n" * 1100)
    result = rt.projects.search("fixture", "needle", 1200)
    assert not result["truncated"]
    assert len(result["matches"]) == 1101
    assert result["matches"][0]["text"] == long_line
    assert projects.SearchInput(
        target={"project": "fixture"}, query="needle", max_matches=1200
    )


def test_tree_exact_limit_and_large_requested_read(tmp_path: Path) -> None:
    config, project, _ = fixture(tmp_path)
    server = create_server(config)
    rt = server._sinnix_revision_publisher.runtime
    assert rt.projects.tree("fixture", max_entries=3)["truncated"] is False
    content = "large " + "x" * 300_000
    (project / "large.txt").write_text(content)
    result = rt.projects.read("fixture", "large.txt", max_bytes=400_000)
    assert result["content"] == content
    assert not result["truncated"]


def test_tree_pages_continue_past_default_limit(tmp_path: Path) -> None:
    config, project, _ = fixture(tmp_path)
    for index in range(6):
        (project / f"file-{index}.txt").write_text(str(index))
    runtime = create_server(config)._sinnix_revision_publisher.runtime
    complete = runtime.projects.tree("fixture", max_entries=100)
    seen = []
    cursor = None
    while True:
        page = runtime.projects.tree("fixture", max_entries=2, start_after=cursor)
        seen.extend(row["path"] for row in page["entries"])
        cursor = page["next_start_after"]
        if cursor is None:
            break
    assert seen == [row["path"] for row in complete["entries"]]


def test_read_many_observes_checkout_once_per_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, _, _ = fixture(tmp_path)
    runtime = create_server(config)._sinnix_revision_publisher.runtime
    observed = []
    original = projects_module._content_revision

    def record(path: Path) -> str:
        observed.append(path)
        return original(path)

    monkeypatch.setattr(projects_module, "_content_revision", record)
    result = runtime.projects.read_many(
        "fixture",
        [
            {"path": "README.md", "start_line": 1, "end_line": 1, "max_bytes": 100},
            {"path": "src/main.py", "start_line": 1, "end_line": 1, "max_bytes": 100},
        ],
    )
    assert len(observed) == 2
    assert all(
        row["checkout_revision"] == result["checkout_revision"]
        for row in result["files"]
    )


def test_project_reads_reuse_verified_hashes_and_invalidate_changed_files(
    tmp_path: Path,
) -> None:
    config, project, _ = fixture(tmp_path)
    runtime = create_server(config)._sinnix_revision_publisher.runtime
    projects_module._cached_file_sha256.cache_clear()
    first = runtime.projects.read("fixture", "README.md")
    cold_misses = projects_module._cached_file_sha256.cache_info().misses
    assert cold_misses >= 2

    repeated = runtime.projects.read("fixture", "README.md")
    assert repeated["checkout_revision"] == first["checkout_revision"]
    assert projects_module._cached_file_sha256.cache_info().misses == cold_misses

    changed = project / "src" / "main.py"
    before = changed.stat()
    changed.write_bytes(b"x" * before.st_size)
    os.utime(changed, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = runtime.projects.read("fixture", "README.md")
    assert after["checkout_revision"] != first["checkout_revision"]
    assert projects_module._cached_file_sha256.cache_info().misses == cold_misses + 1


def test_export_modes_keep_head_patch_and_extras_separate(tmp_path: Path) -> None:
    config, project, _ = fixture(tmp_path)
    (project / ".gitignore").write_text(".venv/\n")
    (project / ".gitattributes").write_text("README.md export-ignore\n")
    (project / "binary.bin").write_bytes(bytes(range(256)))
    git(project, "add", ".")
    git(project, "commit", "-qm", "tracked export fixtures")
    (project / "README.md").write_text("working change\n")
    (project / "binary.bin").write_bytes(b"\x00changed\xff")
    git(project, "add", "binary.bin")
    (project / "src/main.py").unlink()
    (project / ".venv").mkdir()
    (project / ".venv/generated.bin").write_bytes(b"ignored")
    executable = project / "run.sh"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    (project / "run-link").symlink_to("run.sh")
    (project / "MANIFEST.json").write_text("source manifest\n")
    git(project, "config", "color.ui", "always")
    git(project, "config", "diff.noprefix", "true")
    runtime = create_server(config)._sinnix_revision_publisher.runtime

    tracked = runtime.projects.export("fixture")
    repeated = runtime.projects.export("fixture")
    assert tracked["archive"].read_bytes() == repeated["archive"].read_bytes()
    with zipfile.ZipFile(tracked["archive"]) as bundle:
        assert set(bundle.namelist()) == {
            "HEAD.zip",
            "working-tree.patch",
            "MANIFEST.json",
        }
        clean = tmp_path / "clean"
        with zipfile.ZipFile(io.BytesIO(bundle.read("HEAD.zip"))) as head:
            assert head.read("README.md").startswith(b"fixture")
            assert head.read("binary.bin") == bytes(range(256))
            assert head.read(".env") == b"SECRET=1\n"
            assert "src/main.py" in head.namelist()
            head.extractall(clean)
        patch = bundle.read("working-tree.patch")
        subprocess.run(
            ["git", "apply", "--binary", "-"], input=patch, cwd=clean, check=True
        )
        assert (clean / "README.md").read_text() == "working change\n"
        assert (clean / "binary.bin").read_bytes() == b"\x00changed\xff"
        assert not (clean / "src/main.py").exists()

    untracked = runtime.projects.export("fixture", mode="tracked+untracked")
    full = runtime.projects.export("fixture", mode="full")
    with zipfile.ZipFile(untracked["archive"]) as bundle:
        with zipfile.ZipFile(io.BytesIO(bundle.read("extras.zip"))) as extras:
            assert ".venv/generated.bin" not in extras.namelist()
            assert extras.read("MANIFEST.json") == b"source manifest\n"
            assert extras.getinfo("run.sh").external_attr >> 16 & 0o777 == 0o755
            assert extras.getinfo("run-link").external_attr >> 16 & 0o170000 == 0o120000
            assert extras.read("run-link") == b"run.sh"
    with zipfile.ZipFile(full["archive"]) as bundle:
        with zipfile.ZipFile(io.BytesIO(bundle.read("extras.zip"))) as extras:
            assert extras.read(".venv/generated.bin") == b"ignored"
            assert not any(".git" in Path(n).parts for n in extras.namelist())
        manifest = json.loads(bundle.read("MANIFEST.json"))
        for component in manifest["components"]:
            assert (
                hashlib.sha256(bundle.read(component["path"])).hexdigest()
                == component["sha256"]
            )
        assert manifest["head"] == git(project, "rev-parse", "HEAD")
        assert manifest["mode"] == "full"
        assert manifest["truncated"] is False
    selected = runtime.projects.export(
        "fixture",
        mode="full",
        extra_paths=[".venv"],
        exclude_paths=[".venv/generated.bin"],
    )
    assert all(row["component"] == "HEAD.zip" for row in selected["manifest"]["files"])
    assert selected["manifest"]["path_policy"]["exclude_paths"] == [
        ".venv/generated.bin"
    ]
    (project / ".venv/generated.bin").write_bytes(b"new ignored state")
    assert (
        runtime.projects.export("fixture", mode="full")["archive"].read_bytes()
        != full["archive"].read_bytes()
    )
    with pytest.raises(projects_module.ProjectExportSizeError) as exc:
        runtime.projects.export("fixture", max_bytes=1)
    assert exc.value.details["measured_bytes"] > 1
    with pytest.raises(projects_module.ProjectExportSizeError):
        runtime.projects.export("fixture", max_files=1)
    server = create_server(config)
    refusal = call(
        server, "projects.export", {"target": {"project": "fixture"}, "max_bytes": 1}
    )
    assert refusal["error"]["code"] == "response_bound"
    assert refusal["error"]["details"]["available_modes"] == []
    refusal = call(
        server,
        "projects.export",
        {"target": {"project": "fixture"}, "mode": "full", "max_bytes": 1},
    )
    assert refusal["error"]["details"]["available_modes"] == [
        "tracked",
        "tracked+untracked",
    ]


def test_export_refuses_submodules_and_concurrent_source_change(
    tmp_path: Path, monkeypatch
) -> None:
    config, project, _ = fixture(tmp_path)
    runtime = create_server(config)._sinnix_revision_publisher.runtime
    oid = git(project, "rev-parse", "HEAD")
    git(project, "update-index", "--add", "--cacheinfo", f"160000,{oid},submodule")
    git(project, "commit", "-qm", "gitlink")
    with pytest.raises(ProjectError, match="submodule export is unsupported"):
        runtime.projects.export("fixture")
    git(project, "reset", "--hard", "HEAD~1")
    original = runtime.projects._export_revision
    calls = 0

    def revision(root, paths):
        nonlocal calls
        calls += 1
        if calls == 2:
            (project / "extra.txt").write_text("concurrent edit")
        return original(root, paths)

    (project / "extra.txt").write_text("original")
    monkeypatch.setattr(runtime.projects, "_export_revision", revision)
    with pytest.raises(ProjectPreconditionError, match="changed while export"):
        runtime.projects.export("fixture", mode="full")


def test_export_detects_ignored_file_changing_and_returning_during_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, project, _ = fixture(tmp_path)
    (project / ".gitignore").write_text("ignored.bin\n")
    ignored = project / "ignored.bin"
    ignored.write_bytes(b"original")
    runtime = create_server(config)._sinnix_revision_publisher.runtime
    original = runtime.projects._export_revision
    calls = 0

    def revision(root, paths):
        nonlocal calls
        calls += 1
        if calls == 2:
            ignored.write_bytes(b"original")
        digest = original(root, paths)
        if calls == 1:
            ignored.write_bytes(b"transient")
        return digest

    monkeypatch.setattr(runtime.projects, "_export_revision", revision)
    with pytest.raises(ProjectPreconditionError, match="changed while export"):
        runtime.projects.export("fixture", mode="full")


def fixture(tmp_path: Path) -> tuple[GatewayConfig, Path, Path]:
    project = tmp_path / "project"
    linked = tmp_path / "linked"
    project.mkdir()
    git(project, "init", "--quiet", "--initial-branch=master")
    git(project, "config", "user.name", "Fixture")
    git(project, "config", "user.email", "fixture@example.invalid")
    (project / "README.md").write_text("fixture\nline two\nline three\n")
    (project / "src").mkdir()
    (project / "src" / "main.py").write_text("def mkServiceModule():\n    return 1\n")
    (project / ".env").write_text("SECRET=1\n")
    git(project, "add", ".")
    git(project, "commit", "--quiet", "-m", "initial fixture")
    git(project, "worktree", "add", "--quiet", "-b", "fixture-linked", str(linked))
    config = GatewayConfig(
        state_dir=tmp_path / "state",
        projects={"fixture": ProjectConfig(project_id="fixture", path=project)},
    )
    return config, project, linked


def test_actions_publish_honest_schemas(tmp_path: Path) -> None:
    config, _, _ = fixture(tmp_path)
    server = create_server(config)
    runtime = server._sinnix_revision_publisher.runtime
    for action in projects.ACTIONS:
        tool = build_tool(action, runtime)
        assert tool.parameters == action.input_schema(), action.name
        assert set(tool.fn_metadata.arg_model.model_fields) == set(
            action.Input.model_fields
        ), action.name
        assert tool.parameters.get("additionalProperties") is False
        assert action.examples
        mutating = action.family in {VerbFamily.CHANGE, VerbFamily.OPERATE}
        assert issubclass(action.Input, MutationControls) is mutating


def test_locators_require_exactly_one_selector() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        ProjectLocator()
    with pytest.raises(ValueError, match="exactly one"):
        ProjectLocator(project="a", path="/b")
    with pytest.raises(ValueError, match="requires project"):
        CheckoutLocator(ref="sinnix://projects/a", checkout="default")
    with pytest.raises(ValueError, match="requires project"):
        BeadLocator(title_contains="x")
    with pytest.raises(ValueError, match="already names"):
        BeadLocator(ref="sinnix://projects/a/beads/a-1", project="a")


def test_list_get_and_locators_resolve_projects_and_checkouts(tmp_path: Path) -> None:
    config, project, linked = fixture(tmp_path)
    server = create_server(config)

    listing = ok(server, "projects.list", {})
    listed = listing["projects"][0]
    assert listed["ref"] == "sinnix://projects/fixture"
    assert listed["project_id"] == "fixture"
    assert listed["available"] is True
    assert listed["default_ref"] == "master"
    assert listed["repository_path"] == str(project.resolve())
    assert listed["repository_kind"] == "worktree"
    assert listed["default_checkout_id"] == "default"
    assert listed["default_checkout_path"] == str(project.resolve())
    assert {row["checkout_id"] for row in listed["checkouts"]} == {
        "default",
        projects_module.ProjectService._checkout_id(
            linked.resolve(), project.resolve()
        ),
    }
    assert listed["writable"] is True

    summary = ok(server, "projects.get", {"target": {"project": "fixture"}})
    assert summary["ref"] == "sinnix://projects/fixture/checkouts/default"
    assert summary["project_ref"] == "sinnix://projects/fixture"
    assert summary["checkout_id"] == "default"
    assert summary["project"]["branch"]["head"] == "master"
    assert summary["checkout"]["head"] == git(project, "rev-parse", "HEAD")
    assert len(summary["checkout"]["dirty_sha256"]) == 64
    assert summary["checkouts"] is None

    by_path = ok(
        server,
        "projects.get",
        {"target": {"path": str(linked / "README.md")}, "projection": "git"},
    )
    assert by_path["checkout_id"].startswith("worktree-")
    assert by_path["checkout"]["branch"] == "fixture-linked"
    assert [row["checkout_id"] for row in by_path["checkouts"]][0] == "default"
    assert (
        by_path["checkout_ref"]
        == f"sinnix://projects/fixture/checkouts/{by_path['checkout_id']}"
    )

    authority = ok(
        server,
        "projects.get",
        {"target": {"ref": by_path["checkout_ref"]}, "projection": "authority"},
    )
    assert (
        authority["code_revision"]
        and authority["canonical_checkout_ref"] == summary["checkout_ref"]
    )
    assert authority["task_authority"]["availability"] == "unavailable"
    assert authority["checkout"]["checkout_id"] == by_path["checkout_id"]

    assert error(server, "projects.get", {"target": {"project": "nope"}}) == "not_found"
    # An owner-prefixed id is answered with the canonical choice to use.
    prefixed = call(server, "projects.get", {"target": {"project": "sinity-fixture"}})
    assert prefixed["error"]["code"] == "not_found"
    assert prefixed["error"]["details"]["suggested"] == ["fixture"]
    assert prefixed["error"]["details"]["choices"] == ["fixture"]
    assert "'fixture'" in prefixed["error"]["message"]
    assert (
        error(
            server,
            "projects.get",
            {"target": {"project": "fixture", "checkout": "worktree-missing"}},
        )
        == "not_found"
    )
    assert (
        error(server, "projects.get", {"target": {"path": str(tmp_path / "elsewhere")}})
        == "not_found"
    )
    assert error(server, "projects.get", {"target": {}}) == "invalid_request"


def _bare_fixture(
    tmp_path: Path, *, default_checkout: Path | None
) -> tuple[GatewayConfig, Path, Path, Path]:
    source = tmp_path / "source"
    store = tmp_path / "repository.git"
    primary = tmp_path / "primary"
    secondary = tmp_path / "secondary"
    source.mkdir()
    git(source, "init", "--quiet", "--initial-branch=main")
    git(source, "config", "user.name", "Fixture")
    git(source, "config", "user.email", "fixture@example.invalid")
    (source / "README.md").write_text("bare repository fixture\n")
    git(source, "add", "README.md")
    git(source, "commit", "--quiet", "-m", "fixture")
    subprocess.run(
        ["git", "clone", "--quiet", "--bare", str(source), str(store)],
        check=True,
        capture_output=True,
    )
    git(store, "worktree", "add", "--quiet", "--detach", str(primary), "main")
    git(store, "worktree", "add", "--quiet", "--detach", str(secondary), "main")
    config = GatewayConfig(
        state_dir=tmp_path / "state",
        projects={
            "fixture": ProjectConfig(
                project_id="fixture",
                path=store,
                default_ref="refs/heads/main",
                default_checkout=default_checkout,
            )
        },
    )
    return config, store, primary, secondary


def test_bare_repository_lists_store_and_explicit_default_checkout(
    tmp_path: Path,
) -> None:
    config, store, primary, secondary = _bare_fixture(
        tmp_path, default_checkout=tmp_path / "primary"
    )
    runtime = create_server(config)._sinnix_revision_publisher.runtime

    listed = runtime.projects.list()["projects"][0]
    assert listed["repository_kind"] == "bare"
    assert listed["default_ref"] == "refs/heads/main"
    assert listed["default_checkout_id"] == "default"
    assert len(listed["checkouts"]) == 2
    assert store.resolve().as_posix() not in {
        row["path"] for row in listed["checkouts"]
    }

    catalog = runtime.projects.checkouts("fixture")
    assert catalog["repository"] == {
        "kind": "bare",
        "path": str(store.resolve()),
        "default_ref": "refs/heads/main",
        "default_checkout_path": str(primary.resolve()),
    }
    default = next(
        row for row in catalog["checkouts"] if row["checkout_id"] == "default"
    )
    assert default["path"] == str(primary.resolve())
    assert all(row["path"] != str(store.resolve()) for row in catalog["checkouts"])
    assert runtime.projects.read("fixture", "README.md")["content"] == (
        "bare repository fixture\n"
    )
    assert (
        runtime.projects.read(
            "fixture",
            "README.md",
            checkout_id=projects_module.ProjectService._checkout_id(
                secondary.resolve(), store.resolve()
            ),
        )["content"]
        == "bare repository fixture\n"
    )
    public_view = ok(
        create_server(config),
        "projects.get",
        {
            "target": {"project": "fixture", "checkout": "default"},
            "projection": "git",
        },
    )
    assert public_view["repository"]["kind"] == "bare"
    assert public_view["repository"]["path"] == str(store.resolve())
    assert public_view["checkout"]["path"] == str(primary.resolve())


def test_bare_repository_without_default_requires_explicit_checkout(
    tmp_path: Path,
) -> None:
    config, _store, _primary, _secondary = _bare_fixture(
        tmp_path, default_checkout=None
    )
    runtime = create_server(config)._sinnix_revision_publisher.runtime
    listed = runtime.projects.list()["projects"][0]
    assert listed["repository_kind"] == "bare"
    assert listed["default_checkout_id"] is None
    assert len(listed["checkouts"]) == 2
    with pytest.raises(ProjectError, match="no configured default checkout"):
        runtime.projects.read("fixture", "README.md")
    selected = listed["checkouts"][0]
    assert (
        runtime.projects.read(
            "fixture", "README.md", checkout_id=selected["checkout_id"]
        )["content"]
        == "bare repository fixture\n"
    )
    server = create_server(config)
    assert (
        error(
            server,
            "projects.get",
            {"target": {"project": "fixture"}, "projection": "git"},
        )
        == "invalid_request"
    )


def test_bare_checkout_discovery_omits_missing_and_prunable_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, store, primary, secondary = _bare_fixture(
        tmp_path, default_checkout=tmp_path / "primary"
    )
    stale = tmp_path / "stale"
    git(store, "worktree", "add", "--quiet", "--detach", str(stale), "main")
    shutil.rmtree(stale)
    runtime = create_server(config)._sinnix_revision_publisher.runtime
    service = runtime.projects
    original = service._run_spooled
    missing = tmp_path / "missing"

    def with_missing_record(command: list[str], cwd: Path, timeout: int = 15) -> str:
        output = original(command, cwd, timeout)
        if command[1:4] == ["worktree", "list", "--porcelain"]:
            output += f"worktree {missing}\0HEAD {git(store, 'rev-parse', 'HEAD')}\0\0"
        return output

    monkeypatch.setattr(service, "_run_spooled", with_missing_record)
    catalog = service.checkouts("fixture")
    paths = {row["path"] for row in catalog["checkouts"]}
    assert paths == {str(primary.resolve()), str(secondary.resolve())}
    assert str(stale) not in paths
    assert str(missing) not in paths


def test_public_project_list_obeys_scope_after_private_catalog_merge(
    tmp_path: Path,
) -> None:
    allowed = tmp_path / "allowed"
    excluded = tmp_path / "excluded"
    private = tmp_path / "private"
    for path in (allowed, excluded, private):
        path.mkdir()
    catalog = tmp_path / "private-projects.json"
    catalog.write_text(
        json.dumps({"projects": {"excluded-private": {"path": str(private)}}})
    )
    config_path = tmp_path / "gateway.json"
    config_path.write_text(
        json.dumps(
            {
                "stateDir": str(tmp_path / "state"),
                "projects": {
                    "allowed-public": {"path": str(allowed)},
                    "excluded-public": {"path": str(excluded)},
                },
                "privateProjectCatalogFile": str(catalog),
                "endpoint": {"scope": {"projects": ["allowed-public"]}},
            }
        )
    )
    server = create_server(GatewayConfig.load(config_path))

    listing = ok(server, "projects.list", {})

    assert [row["project_id"] for row in listing["projects"]] == ["allowed-public"]


def test_public_project_list_keeps_empty_scope_broad(tmp_path: Path) -> None:
    public = tmp_path / "public"
    private = tmp_path / "private"
    public.mkdir()
    private.mkdir()
    catalog = tmp_path / "private-projects.json"
    catalog.write_text(
        json.dumps({"projects": {"private-fixture": {"path": str(private)}}})
    )
    config_path = tmp_path / "gateway.json"
    config_path.write_text(
        json.dumps(
            {
                "stateDir": str(tmp_path / "state"),
                "projects": {"public-fixture": {"path": str(public)}},
                "privateProjectCatalogFile": str(catalog),
                "endpoint": {"scope": {"projects": []}},
            }
        )
    )
    server = create_server(GatewayConfig.load(config_path))

    listing = ok(server, "projects.list", {})

    assert [row["project_id"] for row in listing["projects"]] == [
        "private-fixture",
        "public-fixture",
    ]


def test_tree_read_diff_and_search_keep_authority_checks(tmp_path: Path) -> None:
    config, project, linked = fixture(tmp_path)
    server = create_server(config)
    target = {"target": {"project": "fixture"}}

    tree = ok(server, "projects.tree", {**target, "max_entries": 10})
    paths = [entry["path"] for entry in tree["entries"]]
    assert paths == ["src", "README.md", "src/main.py"] and tree["truncated"] is False
    assert ".env" not in paths

    read = ok(
        server,
        "projects.read",
        {**target, "path": "README.md", "start_line": 2, "end_line": 2},
    )
    assert read["content"] == "line two\n" and read["truncated"] is False
    assert read["path"] == "README.md" and read["project_id"] == "fixture"
    assert len(read["content_sha256"]) == 64
    assert len(read["checkout_revision"]) == 64
    many = ok(
        server,
        "projects.read_many",
        {
            **target,
            "files": [{"path": "README.md"}, {"path": "src/main.py"}],
        },
    )
    assert [row["path"] for row in many["files"]] == ["README.md", "src/main.py"]
    assert many["checkout_revision"] == read["checkout_revision"]
    export = ok(
        server,
        "projects.export",
        {**target, "max_files": 20, "max_bytes": 100_000},
    )
    assert export["manifest"]["file_count"] >= 2
    assert export["manifest"]["truncated"] is False
    assert "files" not in export["manifest"]
    assert export["manifest"]["manifest_path"] == "MANIFEST.json"
    assert export["artifact"]["ref"].startswith("sinnix://artifacts/")
    assert error(server, "projects.read", {**target, "path": ".env"}) == "policy_denied"
    assert (
        error(server, "projects.read", {**target, "path": "../outside"})
        == "policy_denied"
    )
    assert (
        error(server, "projects.read", {**target, "path": "missing.txt"}) == "not_found"
    )
    assert (
        error(server, "projects.read", {**target, "path": "/etc/passwd"})
        == "policy_denied"
    )

    (linked / "README.md").write_text("changed in linked\n")
    diff = ok(server, "projects.diff", {"target": {"path": str(linked)}})
    assert "changed in linked" in diff["diff"] and diff["checkout_id"].startswith(
        "worktree-"
    )
    assert ok(server, "projects.diff", target)["diff"] == ""
    assert (
        error(server, "projects.diff", {**target, "git_ref": "-rf"})
        == "invalid_request"
    )
    assert (
        error(server, "projects.diff", {**target, "git_ref": "no-such-ref"})
        == "invalid_request"
    )

    search = ok(
        server,
        "projects.search",
        {**target, "query": "mkServiceModule", "max_matches": 5},
    )
    assert search["matches"] == [
        {"path": "src/main.py", "line": 1, "text": "def mkServiceModule():"}
    ]
    assert search["truncated"] is False and search["query"] == "mkServiceModule"


def test_read_rechecks_resolved_symlink_targets_and_reports_emitted_bytes(
    tmp_path: Path,
) -> None:
    config, project, _ = fixture(tmp_path)
    secret = project / "secrets" / "fixture.txt"
    secret.parent.mkdir()
    secret.write_text("SYNTHETIC_PRIVATE\n")
    (project / "alias.txt").symlink_to("secrets/fixture.txt")
    (project / "aliasdir").symlink_to("secrets", target_is_directory=True)
    (project / "tiny.txt").write_text("abcde\n")
    server = create_server(config)
    target = {"target": {"project": "fixture"}}

    assert (
        error(server, "projects.read", {**target, "path": "alias.txt"})
        == "policy_denied"
    )
    assert (
        error(server, "projects.read", {**target, "path": "aliasdir/fixture.txt"})
        == "policy_denied"
    )
    bounded = ok(
        server,
        "projects.read",
        {**target, "path": "tiny.txt", "max_bytes": 3},
    )
    assert bounded["content"] == "abc" and bounded["bytes"] == 3
    assert bounded["truncated"] is True


def test_diff_omits_policy_excluded_paths(tmp_path: Path) -> None:
    config, project, _ = fixture(tmp_path)
    (project / ".env").write_text("SYNTHETIC_PRIVATE=hidden\n")
    (project / "README.md").write_text("visible change\n")
    server = create_server(config)

    result = ok(server, "projects.diff", {"target": {"project": "fixture"}})
    assert "visible change" in result["diff"]
    assert "SYNTHETIC_PRIVATE" not in result["diff"]
    assert ".env" not in result["diff"]


def test_revision_frames_file_boundaries_and_skips_ignored_files(
    tmp_path: Path, monkeypatch
) -> None:
    from sinnix_agent_gateway import projects as projects_module

    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    git(first, "init", "--quiet")
    git(second, "init", "--quiet")
    for root in (first, second):
        git(root, "config", "user.email", "fixture@example.invalid")
    mode = (0o644).to_bytes(4, "big")
    (first / "a").write_bytes(b"x" + len(b"b").to_bytes(8, "big") + b"b" + mode + b"y")
    (second / "a").write_bytes(b"x")
    (second / "b").write_bytes(b"y")
    assert projects_module._content_revision(
        first
    ) != projects_module._content_revision(second)

    (first / ".gitignore").write_text("ignored.bin\n")
    ignored = first / "ignored.bin"
    ignored.write_bytes(b"synthetic ignored build output")
    original_open = Path.open

    def guarded_open(path: Path, *args, **kwargs):
        if path == ignored:
            raise AssertionError("ignored files must not be read for revisions")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    projects_module._content_revision(first)


def test_revision_tracks_symlink_target_and_mode(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    root.mkdir()
    git(root, "init", "--quiet")
    (root / "first").write_text("first")
    (root / "second").write_text("second")
    link = root / "current"
    link.symlink_to("first")
    before = projects_module._content_revision(root)
    link.unlink()
    link.symlink_to("second")
    assert projects_module._content_revision(root) != before


def test_write_preserves_existing_mode_and_uses_readable_default(
    tmp_path: Path,
) -> None:
    config, project, _ = fixture(tmp_path)
    runtime = create_server(config)._sinnix_revision_publisher.runtime
    script = project / "script.sh"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    runtime.projects.write(
        "fixture", "script.sh", "#!/bin/sh\necho updated\n", checkout_id="default"
    )
    assert script.read_text() == "#!/bin/sh\necho updated\n"
    assert script.stat().st_mode & 0o777 == 0o755
    runtime.projects.write("fixture", "new.txt", "new file\n", checkout_id="default")
    assert (project / "new.txt").stat().st_mode & 0o777 == 0o644


def test_diff_spools_complete_output_before_result_artifact(tmp_path: Path) -> None:
    config, project, _ = fixture(tmp_path)
    config = GatewayConfig(
        state_dir=config.state_dir,
        projects=config.projects,
        max_result_bytes=1_024,
    )
    server = create_server(config)
    (project / "README.md").write_text("changed " + "x" * 5_000 + "\n")

    response = call(server, "projects.diff", {"target": {"project": "fixture"}})
    assert response["result"]["outcome"] == "ok", response
    data = response["data"]
    assert data["truncated"] is True
    artifact_id = data["artifact"]["artifact_id"]
    runtime = server._sinnix_revision_publisher.runtime
    offset = 0
    chunks = []
    while True:
        page = runtime.artifacts.read(artifact_id, offset=offset, max_bytes=1_024)
        chunks.append(base64.b64decode(page["base64"]))
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    retained = json.loads(b"".join(chunks))
    assert retained["truncated"] is False
    assert "changed " + "x" * 5_000 in retained["diff"]


def test_change_requires_matching_preconditions_and_echoes_new_state(
    tmp_path: Path,
) -> None:
    config, project, _ = fixture(tmp_path)
    server = create_server(config)
    before = ok(server, "projects.get", {"target": {"project": "fixture"}})["checkout"]
    target = {"target": {"project": "fixture"}}

    missing = call(
        server,
        "projects.change",
        {
            **target,
            "change": {"operation": "write", "path": "notes.md", "content": "n\n"},
            "idempotency_key": "w0",
        },
    )
    assert missing["error"]["code"] == "precondition_failed"

    written = ok(
        server,
        "projects.change",
        {
            "target": {"ref": "sinnix://projects/fixture/checkouts/default"},
            "change": {
                "operation": "write",
                "path": "docs/notes.md",
                "content": "hello\n",
            },
            "expected_head": before["head"],
            "expected_dirty_sha256": before["dirty_sha256"],
            "idempotency_key": "w1",
        },
    )
    assert (project / "docs" / "notes.md").read_text() == "hello\n"
    assert (
        written["operation"] == "write"
        and written["bytes"] == 6
        and written["path"] == "docs/notes.md"
    )
    assert written["checkout"]["dirty_sha256"] != before["dirty_sha256"]
    assert written["checkout_ref"] == "sinnix://projects/fixture/checkouts/default"

    read_before = ok(
        server,
        "projects.read",
        {**target, "path": "README.md"},
    )
    (project / "README.md").write_text("changed outside gateway\n")
    guarded = call(
        server,
        "projects.change",
        {
            **target,
            "change": {
                "operation": "write",
                "path": "README.md",
                "content": "must not overwrite\n",
            },
            "expected_file_path": "README.md",
            "expected_file_sha256": read_before["content_sha256"],
            "idempotency_key": "w-file-stale",
        },
    )
    assert guarded["error"]["code"] == "precondition_failed"
    assert (project / "README.md").read_text() == "changed outside gateway\n"
    (project / "README.md").write_text("fixture\nline two\nline three\n")

    stale = call(
        server,
        "projects.change",
        {
            **target,
            "change": {
                "operation": "write",
                "path": "docs/notes.md",
                "content": "again\n",
            },
            "expected_dirty_sha256": before["dirty_sha256"],
            "idempotency_key": "w2",
        },
    )
    assert stale["error"]["code"] == "precondition_failed"
    assert (project / "docs" / "notes.md").read_text() == "hello\n"

    denied = call(
        server,
        "projects.change",
        {
            **target,
            "change": {"operation": "write", "path": ".env", "content": "x"},
            "expected_head": before["head"],
            "idempotency_key": "w3",
        },
    )
    assert denied["error"]["code"] == "policy_denied"

    patch = "--- a/README.md\n+++ b/README.md\n@@ -1,3 +1,3 @@\n-fixture\n+patched\n line two\n line three\n"
    applied = ok(
        server,
        "projects.change",
        {
            **target,
            "change": {"operation": "apply_patch", "patch": patch},
            "expected_head": before["head"],
            "idempotency_key": "p1",
        },
    )
    assert applied["operation"] == "apply_patch" and applied["applied"] is True
    assert (project / "README.md").read_text().startswith("patched\n")

    legacy = ok(
        server,
        "projects.change",
        {
            **target,
            "change": {
                "operation": "write",
                "path": "docs/legacy.md",
                "content": "l\n",
            },
            "preconditions": {"head": before["head"]},
            "idempotency_key": "w4",
        },
    )
    assert legacy["path"] == "docs/legacy.md"
    unknown = call(
        server,
        "projects.change",
        {
            **target,
            "change": {"operation": "write", "path": "a", "content": ""},
            "preconditions": {"nope": "x"},
            "idempotency_key": "w5",
        },
    )
    assert unknown["error"]["code"] == "invalid_request"


def test_context_composes_orientation_and_triage(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    config, project, _ = fixture(tmp_path)
    server = create_server(config)
    (project / "README.md").write_text("dirty\n")

    orientation = ok(server, "projects.context", {"target": {"project": "fixture"}})
    assert (
        orientation["ref"] == "sinnix://projects/fixture"
        and orientation["intent"] == "project.overview"
    )
    assert orientation["snapshot_ref"].startswith("sinnix://results/")
    assert [c["name"] for c in orientation["components"]] == [
        "git",
        "beads",
        "agentctl",
        "owners",
        "hosted",
        "sinex",
        "polylogue",
    ]
    assert orientation["components"][0]["data"]["changes"]["unstaged"] == 1
    assert orientation["context_schema"] == "sinnix.native-project-context.v1"

    triage = ok(
        server,
        "projects.context",
        {"target": {"ref": "sinnix://projects/fixture"}, "intent": "project.triage"},
    )
    for context in (orientation, triage):
        owners = next(row for row in context["components"] if row["name"] == "owners")
        assert owners["status"] == "unavailable" and not owners["coverage"]["complete"]
        assert "XDG_RUNTIME_DIR" in owners["reason"]
        assert context["availability"] == "degraded"
        resource = anyio.run(server.read_resource, context["snapshot_ref"])
        stored = json.loads(list(resource)[0].content)["rows"][0]
        assert stored["intent"] == context["intent"]
        assert stored["target_ref"] == context["target_ref"]
        assert [row["source_revision"] for row in stored["components"]] == [
            row["source_revision"] for row in context["components"]
        ]
    assert [row["name"] for row in triage["components"]] == [
        "git",
        "beads",
        "agentctl",
        "owners",
        "hosted",
        "sinex",
        "polylogue",
    ]
    assert (
        error(
            server,
            "projects.context",
            {"target": {"project": "fixture"}, "intent": "incident"},
        )
        == "invalid_request"
    )


def test_search_pages_retain_observation_after_checkout_edit(tmp_path: Path) -> None:
    config, project, _ = fixture(tmp_path)
    rt = create_server(config)._sinnix_revision_publisher.runtime
    source = project / "search.txt"
    source.write_text("needle original\n" * 7)
    request = projects.SearchInput(
        target={"project": "fixture"}, query="needle", max_matches=6, page_size=2
    )
    first = projects._search(rt, request)
    assert first.row_count == 6 and first.truncated
    assert len(first.matches) == 2 and first.next_cursor
    source.write_text("replacement without matches\n")
    rows = list(first.matches)
    cursor = first.next_cursor
    while cursor:
        page = projects._search(rt, request.model_copy(update={"cursor": cursor}))
        assert page.snapshot_ref == first.snapshot_ref
        assert page.checkout_revision == first.checkout_revision
        rows.extend(page.matches)
        cursor = page.next_cursor
    assert len(rows) == 6
    assert all(row.text == "needle original" for row in rows)
    with pytest.raises(projects.ProtocolError) as refused:
        projects._search(
            rt,
            request.model_copy(
                update={"query": "different", "cursor": first.next_cursor}
            ),
        )
    assert refused.value.code == "stale_cursor"


def test_requested_search_count_does_not_buffer_all_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tracemalloc
    from types import SimpleNamespace

    config, _, _ = fixture(tmp_path)
    rt = create_server(config)._sinnix_revision_publisher.runtime

    def stream(self, argv, profile, collect, **kwargs):
        for index in range(12_001):
            row = {
                "type": "match",
                "data": {
                    "path": {"text": "./fixture.txt"},
                    "line_number": index + 1,
                    "lines": {"text": str(index) + "x" * 3000 + "\n"},
                },
            }
            if collect(row) is False:
                break
        return SimpleNamespace(
            timed_out=False,
            output_exceeded=False,
            failure_class=None,
            exit_status=0,
            stopped_early=True,
            stderr=b"",
        )

    monkeypatch.setattr(projects_module.OwnerExecution, "run_jsonl", stream)
    tracemalloc.start()
    try:
        page = projects._search(
            rt,
            projects.SearchInput(
                target={"project": "fixture"},
                query="fixture",
                max_matches=12_000,
                page_size=3,
            ),
        )
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert page.row_count == 12_000 and len(page.matches) == 3 and page.next_cursor
    assert peak < 5_000_000, peak


def test_search_checkout_race_does_not_publish_partial_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, project, _ = fixture(tmp_path)
    rt = create_server(config)._sinnix_revision_publisher.runtime
    source = project / "search.txt"
    source.write_text("needle original\n")
    search = rt.projects.search

    def edit_after_read(*args, **kwargs):
        result = search(*args, **kwargs)
        source.write_text("changed after read\n")
        return result

    monkeypatch.setattr(rt.projects, "search", edit_after_read)
    snapshots = config.state_dir / "results/snapshots"
    before = set(snapshots.iterdir())
    with pytest.raises(projects.ProtocolError) as refused:
        projects._search(
            rt, projects.SearchInput(target={"project": "fixture"}, query="needle")
        )
    assert refused.value.code == "precondition_failed"
    assert set(snapshots.iterdir()) == before


@pytest.mark.parametrize("operation", ["write", "apply_patch"])
def test_large_project_change_consumes_verified_artifact_and_replays(
    tmp_path, operation
):
    config, project, _ = fixture(tmp_path)
    server = create_server(config)
    runtime = server._sinnix_revision_publisher.runtime
    expected = ("large multibyte λ input\n" * 140_000).encode()
    if operation == "write":
        payload = expected
    else:
        lines = expected.decode().splitlines(keepends=True)
        payload = (
            "diff --git a/large.txt b/large.txt\nnew file mode 100644\n--- /dev/null\n+++ b/large.txt\n"
            + f"@@ -0,0 +1,{len(lines)} @@\n"
            + "".join("+" + line for line in lines)
        ).encode()
    assert len(payload) > 262_144
    directory = config.state_dir / "captures" / "input-fixture"
    directory.mkdir(parents=True)
    source = directory / "input"
    source.write_bytes(payload)
    runtime.artifacts.attest_capture(
        directory, source="fixture", target={}, files=[source]
    )
    artifact_id = runtime.artifacts.register(
        source, kind="project-input", owner_id="fixture"
    )
    before = ok(server, "projects.get", {"target": {"project": "fixture"}})["checkout"]
    change = {"operation": operation, "source": {"artifact_id": artifact_id}}
    if operation == "write":
        change["path"] = "large.txt"
    request = {
        "target": {"project": "fixture"},
        "change": change,
        "expected_head": before["head"],
        "expected_dirty_sha256": before["dirty_sha256"],
        "idempotency_key": "large-artifact-change",
    }
    first = ok(server, "projects.change", request)
    assert (project / "large.txt").read_bytes() == expected
    # A lost response must replay the completed mutation, even if its old
    # checkout precondition no longer matches the now-written tree.
    second = ok(server, "projects.change", request)
    assert first == second
    assert (project / "large.txt").read_bytes() == expected


@pytest.mark.parametrize("warm_cache", [False, True])
def test_tampered_project_input_artifact_refuses_without_mutation(tmp_path, warm_cache):
    config, project, _ = fixture(tmp_path)
    server = create_server(config)
    runtime = server._sinnix_revision_publisher.runtime
    directory = config.state_dir / "captures" / "input-fixture"
    directory.mkdir(parents=True)
    source = directory / "input"
    source.write_bytes(b"registered")
    runtime.artifacts.attest_capture(
        directory, source="fixture", target={}, files=[source]
    )
    artifact_id = runtime.artifacts.register(
        source, kind="project-input", owner_id="fixture"
    )
    content = runtime.artifacts.root / artifact_id / "content"
    if warm_cache:
        runtime.artifacts.registered_content(artifact_id)
        original = content.stat()
        content.write_bytes(b"corrupted!")
        os.utime(content, ns=(original.st_atime_ns, original.st_mtime_ns))
    else:
        content.write_bytes(b"tampered snapshot")
    before = ok(server, "projects.get", {"target": {"project": "fixture"}})["checkout"]
    result = call(
        server,
        "projects.change",
        {
            "target": {"project": "fixture"},
            "change": {
                "operation": "write",
                "path": "refused.txt",
                "source": {"artifact_id": artifact_id},
            },
            "expected_head": before["head"],
            "idempotency_key": "tampered-input",
        },
    )
    assert result["error"]["code"] == "policy_denied"
    assert not (project / "refused.txt").exists()


@pytest.mark.parametrize("operation", ["write", "apply_patch"])
def test_project_change_rejects_missing_or_ambiguous_content_source(operation):
    model = projects.WriteOp if operation == "write" else projects.ApplyPatchOp
    values = {"path": "test.txt"} if operation == "write" else {}
    field = "content" if operation == "write" else "patch"
    with pytest.raises(ValueError, match="exactly one"):
        model(**values)
    with pytest.raises(ValueError, match="exactly one"):
        model(**values, **{field: "inline"}, source={"artifact_id": "a" * 36})


@pytest.mark.parametrize("size", [262_143, 262_144, 262_145])
def test_project_inline_frame_boundary_retains_artifact_alternative(size):
    if size <= 262_144:
        assert len(projects.WriteOp(path="test", content="x" * size).content) == size
    else:
        with pytest.raises(ValueError):
            projects.WriteOp(path="test", content="x" * size)
    assert (
        projects.WriteOp(path="test", source={"artifact_id": "a" * 36}).source
        is not None
    )


@pytest.mark.parametrize(
    "start_line,max_bytes,expected,truncated",
    [
        (1, 7, "雪雪", True),
        (2, 32, "selected\n", False),
    ],
)
def test_project_read_bounds_giant_lines_before_slicing(
    tmp_path, monkeypatch, start_line, max_bytes, expected, truncated
):
    from types import SimpleNamespace

    config, project, _ = fixture(tmp_path)
    (project / "giant.txt").write_text("雪" * 800_000 + "\nselected\n")
    runtime = create_server(config)._sinnix_revision_publisher.runtime
    text_wrapper = projects_module.io.TextIOWrapper
    calls = []

    class BoundedText:
        def __init__(self, *args, **kwargs):
            self.handle = text_wrapper(*args, **kwargs)

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def __iter__(self):
            raise AssertionError("project reads must not allocate unbounded lines")

        def readline(self, size=-1):
            assert 0 < size <= 65_536
            calls.append(size)
            return self.handle.readline(size)

    monkeypatch.setattr(
        projects_module, "io", SimpleNamespace(TextIOWrapper=BoundedText)
    )
    result = runtime.projects.read(
        "fixture",
        "giant.txt",
        start_line=start_line,
        end_line=start_line,
        max_bytes=max_bytes,
    )
    assert result["content"] == expected
    assert result["bytes"] == len(expected.encode("utf-8"))
    assert result["truncated"] is truncated
    assert calls


def test_patch_optional_verification_uses_declared_operation_and_retains_applied_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sinnix_agent_gateway.results import ProtocolError

    config, project, _ = fixture(tmp_path)
    runtime = create_server(config)._sinnix_revision_publisher.runtime
    launched = []

    def launch(**kwargs):
        launched.append(kwargs)
        assert (project / "README.md").read_text().startswith("patched")
        return {
            "task_id": "42",
            "job_id": "fixture-verification",
            "project_id": "fixture",
            "operation": "check",
            "checkout_path": str(project),
            "artifacts": {"receipt": "fixture-receipt", "result": "fixture-result"},
        }

    monkeypatch.setattr(runtime.jobs, "start", launch)
    checkout = runtime.projects.checkout("fixture", "default")["checkout"]
    patch = "--- a/README.md\n+++ b/README.md\n@@ -1,3 +1,3 @@\n-fixture\n+patched\n line two\n line three\n"
    inp = projects.ChangeInput(
        target={"project": "fixture"},
        change={
            "operation": "apply_patch",
            "patch": patch,
            "verification": {"operation": "check", "operation_args": ["contract"]},
        },
        expected_head=checkout["head"],
        expected_dirty_sha256=checkout["dirty_sha256"],
        idempotency_key="patch-with-verification",
    )
    result = projects._change(runtime, inp)
    assert result.applied and result.verification_error is None
    assert result.verification["job_id"] == "fixture-verification"
    assert result.verification["ref"] == "sinnix://jobs/42"
    assert result.verification["artifacts"]["receipt"] == "fixture-receipt"
    assert result.diff and "+patched" in result.diff
    assert launched[0]["workspace_id"] == str(project)
    assert launched[0]["operation"] == "check"
    assert launched[0]["parameters"] == {"argv": ["contract"]}
    assert launched[0]["idempotency_key"]
    with pytest.raises(ProtocolError, match="no longer matches"):
        projects._change(runtime, inp)
    assert len(launched) == 1

    def refuse(**_kwargs):
        raise ProtocolError("invalid_request", "unknown declared operation")

    monkeypatch.setattr(runtime.jobs, "start", refuse)
    after = result.checkout
    reverse = patch.replace("-fixture\n+patched", "-patched\n+fixture")
    failed_launch = projects._change(
        runtime,
        projects.ChangeInput(
            target=inp.target,
            change={
                "operation": "apply_patch",
                "patch": reverse,
                "verification": {"operation": "missing"},
            },
            expected_head=after["head"],
            expected_dirty_sha256=after["dirty_sha256"],
            idempotency_key="patch-verification-refused",
        ),
    )
    assert failed_launch.applied and failed_launch.verification is None
    assert failed_launch.verification_error["code"] == "invalid_request"
    assert (project / "README.md").read_text().startswith("fixture")


def test_authority_does_not_read_unselected_worktree_contents(tmp_path, monkeypatch):
    from sinnix_agent_gateway import projects as project_module

    config, project, linked = fixture(tmp_path)
    server = create_server(config)
    observed = []

    def revision(path):
        observed.append(path)
        assert path == project, "Authority read another actor's working files"
        return "fixture-content-revision"

    monkeypatch.setattr(project_module, "_content_revision", revision)
    value = ok(
        server,
        "projects.get",
        {"target": {"project": "fixture"}, "projection": "authority"},
    )
    assert observed == [project]
    rows = {row["path"]: row for row in value["checkouts"]}
    assert rows[str(project)]["dirty_sha256"] == "fixture-content-revision"
    assert "dirty_sha256" not in rows[str(linked)]
    assert rows[str(linked)]["head"]
