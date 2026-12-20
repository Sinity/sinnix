"""Realm omissions require both an independently restored pair and the cut bytes."""

import hashlib
import json
from datetime import datetime, timezone

import pytest
from blake3 import blake3
from conftest import fixture_config_data, write_fixture_config
from fakes import FakeHost
from sinnix_backup import audit, borg, drain, markers, restored_captures


def row(path, value="same", closed=True):
    return {
        "path": path,
        "closed": closed,
        "bytes": len(value.encode()),
        "blake3": blake3(value.encode()).hexdigest(),
    }


def receipts(directory, rows):
    directory.mkdir()
    payload = b"".join(json.dumps(item).encode() + b"\n" for item in rows)
    (directory / "capture-files.jsonl").write_bytes(payload)
    hold = "018f1234-ffff-7000-8000-123456789abc"
    pair = {"main": "a" * 64, "keys": "b" * 64}
    complete = {
        "hold": hold,
        "producers_complete": True,
        "required_producers": ["session"],
        "producer_snapshots": [{"producer": "session", "unavailable": None}],
        **{key: {"id": value, "repository": key} for key, value in pair.items()},
    }
    (directory / "complete.json").write_text(json.dumps(complete))
    (directory / "latest-complete.json").symlink_to("complete.json")
    check = {
        "hold": hold,
        **pair,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "result": "ok",
        "files": 3,
        "bytes": 1024,
        "inventory_sha256": hashlib.sha256(payload).hexdigest(),
    }
    (directory / "latest-restore-check.json").write_text(json.dumps(check))
    return {
        "directory": str(directory),
        "roots": ["activity"],
        "max_age_seconds": 604800,
    }


@pytest.mark.parametrize(
    "state",
    [
        # The verified case audits the archive against the snapshot's xattrs.
        pytest.param("verified", marks=pytest.mark.filesystem_metadata),
        "empty",
        "missing",
        "broken",
    ],
)
def test_realm_drain_only_skips_literal_closed_matches(backup_root, monkeypatch, state):
    data = fixture_config_data(backup_root)
    directory = backup_root / "receipts"
    rows = [
        row("activity/[a]*"),
        row("activity/changed"),
        row("activity/open", closed=False),
        row("other/file"),
    ]
    settings = receipts(directory, [] if state == "empty" else rows)
    inventory = directory / "capture-files.jsonl"
    if state == "missing":
        inventory.unlink()
    if state == "broken":
        with inventory.open("ab") as stream:
            stream.write(b"{")
    data["sources"]["realm"]["coverage"]["sinex_custody"] = settings
    _, config = write_fixture_config(backup_root, data)
    host = FakeHost(backup_root, config.lock_path)
    host.apply(monkeypatch)
    repo = config.repository("realm")
    repo.path.parent.mkdir(parents=True, exist_ok=True)
    host.borg("init", "--encryption=none", str(repo.path))
    source = config.source("realm")
    snapshot = host.snapshot(
        source.snapshot_directory,
        "realm.20260401T000000+0000",
        {
            "activity/[a]*": "same",
            "activity/abc": "same",
            "activity/changed": "else",
            "activity/open": "same",
            "other/file": "same",
        },
    )
    assert drain.drain(config, "realm") == 0
    latest = source.marker(config.state_directory, "latest-archived")
    fields = markers.read_marker(latest)
    proof = json.loads(fields["coverage"])
    archive = str(repo.path) + "::" + fields["archive"]
    names = set(host.borg("list", "--short", archive).stdout.splitlines())
    assert ("activity/[a]*" not in names) == (state == "verified")
    assert {"activity/abc", "activity/changed", "activity/open", "other/file"} <= names
    assert (
        host.borg("extract", "--stdout", archive, "activity/changed").stdout == "else"
    )
    if state == "verified":
        assert proof["restored_captures"]["count"] == 1
        with borg.exported(borg.borg_environment(config, repo)):
            audit.audit_latest(latest, snapshot.parent, source.coverage)
            inventory.unlink()
            with pytest.raises(ValueError, match="Sinex"):
                audit.audit_latest(latest, snapshot.parent, source.coverage)
    else:
        assert "restored_captures" not in proof


@pytest.mark.parametrize(
    "path",
    [
        "../other",
        "/activity/a",
        "activity/../a",
        "activity//a",
        "activity/a\npf:x",
        "activity/ a",
        "activity/a ",
        "activity/./a",
        "activity/a",
    ],
)
def test_unsafe_or_duplicate_row_rejects_the_entire_inventory(tmp_path, path):
    root = tmp_path / "cut"
    (root / "activity").mkdir(parents=True)
    (root / "activity/a").write_text("same")
    settings = receipts(tmp_path / "proof", [row("activity/a"), row(path)])
    assert restored_captures.select(root, {"sinex_custody": settings}) is None


def test_no_following_links_or_crossing_restore_identities(tmp_path):
    root = tmp_path / "cut"
    activity = root / "activity"
    activity.mkdir(parents=True)
    (activity / "a").write_text("same")
    (activity / "shortcut").symlink_to("a")
    (activity / "linked").symlink_to(activity)
    directory = tmp_path / "proof"
    settings = receipts(
        directory,
        [row("activity/a"), row("activity/shortcut"), row("activity/linked/a")],
    )
    policy = {"sinex_custody": settings}
    assert restored_captures.select(root, policy).paths == {"activity/a"}
    for document, key, changed in (
        ("latest-complete", "producers_complete", False),
        ("latest-complete", "producer_snapshots", []),
        ("latest-restore-check", "hold", "018f1234-ffff-7000-8000-123456789abd"),
        ("latest-restore-check", "keys", "c" * 64),
        ("latest-restore-check", "main", "d" * 64),
        ("latest-restore-check", "result", "failed"),
        ("latest-restore-check", "checked_at", "2001-01-01T00:00:00Z"),
        ("latest-restore-check", "inventory_sha256", "f" * 64),
    ):
        path = directory / (document + ".json")
        original = path.read_text()
        path.write_text(json.dumps(json.loads(original) | {key: changed}))
        assert restored_captures.select(root, policy) is None
        path.write_text(original)
