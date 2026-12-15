"""Contract tests for the /realm taxonomy ratchet.

The manifest is never restated here: the fixture tree is built from the
MISSING and INVALID directory lines the script emits against an empty tree, so a taxonomy
change needs no edit in this file and cannot be ratified by one.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from sinnix_lib.layout import ROOTS as LAYOUT_ROOTS

SCRIPT = Path(__import__("sinnix_fs.layout", fromlist=["__file__"]).__file__)

ROOTS = tuple(root.lstrip("/") for root in LAYOUT_ROOTS)


def run(prefix: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        env={**os.environ, "LAKE_LINT_ROOT_PREFIX": str(prefix)},
        capture_output=True,
        text=True,
    )


def required_nodes(prefix: Path) -> list[str]:
    """The manifest, as the script reports it against bare roots."""
    for root in ROOTS:
        (prefix / root).mkdir(parents=True, exist_ok=True)
    result = run(prefix)
    assert result.returncode == 1, result.stdout
    missing = [
        line.split("MISSING required node: ", 1)[1]
        for line in result.stdout.splitlines()
        if "MISSING required node: " in line
    ]
    # /realm is created above as a root, so it is not reported missing.
    assert missing, result.stdout
    return missing


def build_lake(prefix: Path) -> list[str]:
    nodes = required_nodes(prefix)
    for node in nodes:
        if Path(node).name == "INVENTORY.md":
            Path(node).touch()
        else:
            Path(node).mkdir(parents=True, exist_ok=True)
    # Canonical capture/collection homes are nested below the root nodes.
    # Ask the lint for them too instead of maintaining a second path registry.
    result = run(prefix)
    for line in result.stdout.splitlines():
        if "INVALID managed directory: " in line:
            Path(line.split("INVALID managed directory: ", 1)[1]).mkdir(
                parents=True, exist_ok=True
            )
    return nodes


def test_matching_tree_passes(tmp_path):
    prefix = tmp_path / "lake"
    build_lake(prefix)
    result = run(prefix)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "all roots match taxonomy" in result.stdout


def test_node_on_disk_that_the_manifest_does_not_name_fails(tmp_path):
    prefix = tmp_path / "lake"
    build_lake(prefix)
    node = prefix / "realm" / "unratified"
    node.mkdir()
    result = run(prefix)
    assert result.returncode == 1
    assert f"UNEXPECTED node: {node}" in result.stdout


def test_manifest_node_missing_from_disk_fails(tmp_path):
    prefix = tmp_path / "lake"
    nodes = build_lake(prefix)
    victim = next(node for node in nodes if node.endswith("/realm/activity"))
    Path(victim).rename(tmp_path / "removed-activity")
    result = run(prefix)
    assert result.returncode == 1
    assert f"MISSING required node: {victim}" in result.stdout


def test_half_finished_rename_fails_from_both_ends(tmp_path):
    """The failure this ratchet exists for: data moved, manifest not, or vice versa."""
    prefix = tmp_path / "lake"
    build_lake(prefix)
    (prefix / "realm" / "activity").rename(prefix / "realm" / "captures")
    result = run(prefix)
    assert result.returncode == 1
    assert str(prefix / "realm/captures") in result.stdout
    assert str(prefix / "realm/activity") in result.stdout


def test_a_regenerable_tool_cache_is_not_a_node(tmp_path):
    prefix = tmp_path / "lake"
    build_lake(prefix)
    cache = prefix / "realm" / ".pytest_cache"
    cache.mkdir()
    (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    result = run(prefix)
    assert result.returncode == 0, result.stdout

    # Untagged debris under the same name still fails.
    (cache / "CACHEDIR.TAG").unlink()
    assert run(prefix).returncode == 1


def test_absent_roots_are_skipped_not_failed(tmp_path):
    result = run(tmp_path / "nowhere")
    assert result.returncode == 0
    assert result.stderr.count("SKIP") == len(ROOTS)


def test_canonical_node_cannot_be_an_alias(tmp_path):
    prefix = tmp_path / "lake"
    build_lake(prefix)
    node = prefix / "realm" / "personal"
    # The node has required children of its own; replace the whole subtree.
    shutil.rmtree(node)
    node.symlink_to(prefix / "realm" / "projects", target_is_directory=True)
    result = run(prefix)
    assert result.returncode == 1
    assert f"SYMLINK at canonical node: {node}" in result.stdout


def test_dangling_unexpected_alias_is_reported(tmp_path):
    prefix = tmp_path / "lake"
    build_lake(prefix)
    node = prefix / "realm" / "obsolete-alias"
    node.symlink_to(prefix / "missing")
    result = run(prefix)
    assert result.returncode == 1
    assert f"UNEXPECTED node: {node}" in result.stdout


def test_required_directory_cannot_be_a_regular_file(tmp_path):
    prefix = tmp_path / "lake"
    build_lake(prefix)
    node = prefix / "realm" / "health"
    node.rmdir()
    node.write_text("not a directory")
    result = run(prefix)
    assert result.returncode == 1
    assert f"WRONG TYPE (expected directory): {node}" in result.stdout


def test_inventory_cannot_be_a_directory(tmp_path):
    prefix = tmp_path / "lake"
    build_lake(prefix)
    node = prefix / "realm" / "INVENTORY.md"
    node.unlink()
    node.mkdir()
    result = run(prefix)
    assert result.returncode == 1
    assert f"WRONG TYPE (expected regular file): {node}" in result.stdout


def test_double_dot_unexpected_directory_is_not_invisible(tmp_path):
    prefix = tmp_path / "lake"
    build_lake(prefix)
    node = prefix / "realm" / "..unclassified"
    node.mkdir()
    result = run(prefix)
    assert result.returncode == 1
    assert f"UNEXPECTED node: {node}" in result.stdout


def test_empty_or_invalid_cache_marker_does_not_hide_data(tmp_path):
    prefix = tmp_path / "lake"
    build_lake(prefix)
    cache = prefix / "realm" / ".cache-looking-data"
    cache.mkdir()
    for payload in ("", "not a cache", "Signature: wrong"):
        (cache / "CACHEDIR.TAG").write_text(payload)
        assert run(prefix).returncode == 1


def test_alias_to_cache_is_still_an_unexpected_node(tmp_path):
    prefix = tmp_path / "lake"
    build_lake(prefix)
    cache = tmp_path / "real-cache"
    cache.mkdir()
    (cache / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    (prefix / "realm" / ".alias").symlink_to(cache, target_is_directory=True)
    assert run(prefix).returncode == 1


def test_symlinked_cache_marker_is_not_a_declaration(tmp_path):
    prefix = tmp_path / "lake"
    build_lake(prefix)
    marker = tmp_path / "marker"
    marker.write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    cache = prefix / "realm" / ".cache-looking-data"
    cache.mkdir()
    (cache / "CACHEDIR.TAG").symlink_to(marker)
    assert run(prefix).returncode == 1


def test_missing_nested_managed_home_fails(tmp_path):
    from sinnix_lib.layout import COLLECTION_PATHS

    prefix = tmp_path / "lake"
    build_lake(prefix)
    home = prefix / "realm" / next(iter(COLLECTION_PATHS.values()))
    home.rename(tmp_path / "removed-managed-home")
    result = run(prefix)
    assert result.returncode == 1
    assert f"INVALID managed directory: {home}" in result.stdout


def test_wrong_root_type_is_not_skipped(tmp_path):
    root = tmp_path / ROOTS[0]
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_text("wrong root type")
    result = run(tmp_path)
    assert result.returncode == 1
    assert "INVALID root" in result.stdout
    assert f"SKIP {root}" not in result.stderr


def test_denied_root_is_not_absent_or_success(tmp_path, monkeypatch, capsys):
    import runpy

    module = runpy.run_path(str(SCRIPT))
    root = tmp_path / ROOTS[0]
    original = Path.lstat

    def denied(path, *args, **kwargs):
        if path == root:
            raise PermissionError("synthetic denied root")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", denied)
    monkeypatch.setenv("LAKE_LINT_ROOT_PREFIX", str(tmp_path))
    assert module["check_taxonomy"]() == 1
    output = capsys.readouterr()
    assert "INACCESSIBLE root" in output.out
    assert f"SKIP {root}" not in output.err
    assert "match taxonomy" not in output.out


def test_absent_roots_do_not_claim_complete_coverage(tmp_path):
    result = run(tmp_path / "absent")
    assert result.returncode == 0
    assert "0 present roots" in result.stdout
    assert "all roots match taxonomy" not in result.stdout
