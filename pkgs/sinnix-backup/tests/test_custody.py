"""The custody inventory against a real Borg repository."""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import fixture_config_data, write_fixture_config
from fakes import FakeHost
from sinnix_backup import cli, custody, markers

FILES = {
    "journal/raw-log.md": "synthetic journal line\n",
    "state/notes/a.txt": "first synthetic note\n",
    "state/notes/b.txt": "second synthetic note\n",
}


@pytest.fixture
def realm(backup_root, monkeypatch):
    """A realm repository with one archive of FILES and a live root holding them."""
    config_path, config = write_fixture_config(
        backup_root, fixture_config_data(backup_root)
    )
    host = FakeHost(backup_root, config.lock_path)
    host.apply(monkeypatch)
    repository = config.repository("realm")
    repository.path.parent.mkdir(parents=True, exist_ok=True)
    host.borg("init", "--encryption=none", repository.url)
    dataset = config.custody["datasets"]["realm"]
    live = Path(dataset["root"])
    for relative, data in FILES.items():
        (live / relative).parent.mkdir(parents=True, exist_ok=True)
        (live / relative).write_text(data)
    archive = "realm-realm.20260402T010000+0000"
    host.borg("create", f"{repository.url}::{archive}", "journal", "state", cwd=live)
    marker = Path(dataset["copies"][0]["path"])
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"archive={archive}\n")
    return config_path, config, dataset


def test_sample_restores_a_member_and_matches_the_live_file(realm, capfd):
    config_path, config, dataset = realm
    assert cli.main(["custody-sample", "--config", str(config_path), "realm"]) == 0
    record_path = Path(config.custody["directory"]) / "realm.sample-restore.json"
    record = json.loads(record_path.read_text())
    assert record["member"] in FILES
    data = FILES[record["member"]].encode()
    assert record["bytes"] == len(data)
    assert record["sha256"] == hashlib.sha256(data).hexdigest()
    assert record["matches_live"] is True
    assert record["archive_original_bytes"] == sum(len(v) for v in FILES.values())

    # Every live file changed after the archive: the restore still counts,
    # and the record says the copy no longer matches the live bytes.
    for relative in FILES:
        (Path(dataset["root"]) / relative).write_text("changed after the archive\n")
    assert cli.main(["custody-sample", "--config", str(config_path), "realm"]) == 0
    assert json.loads(record_path.read_text())["matches_live"] is False


def test_a_receipt_naming_a_missing_archive_fails_and_keeps_no_record(realm, capfd):
    config_path, config, dataset = realm
    Path(dataset["copies"][0]["path"]).write_text("archive=realm-realm.absent\n")
    assert cli.main(["custody-sample", "--config", str(config_path), "realm"]) == 1
    assert "sampled restore failed" in capfd.readouterr().err
    assert not (
        Path(config.custody["directory"]) / "realm.sample-restore.json"
    ).exists()


def test_report_names_each_dataset_without_a_current_copy_or_check(realm, capfd):
    config_path, config, dataset = realm
    now = time.time()
    states = {state["dataset"]: state for state in custody.report(config, now)}
    # A fresh copy but no restore check yet.
    assert states["realm"]["verdict"] == "unchecked"
    assert cli.main(["custody-sample", "--config", str(config_path), "realm"]) == 0
    states = {state["dataset"]: state for state in custody.report(config, time.time())}
    assert states["realm"]["verdict"] == "held"
    assert states["realm"]["archived_bytes"] == sum(len(v) for v in FILES.values())
    # Every other dataset of the fixture host has no copy receipt at all.
    assert all(
        state["verdict"] == "no-current-copy"
        for name, state in states.items()
        if name != "realm" and not any(copy["current"] for copy in state["copies"])
    )

    # A receipt published as a link counts from the link itself, even when
    # its target cannot be read.
    marker = Path(dataset["copies"][0]["path"])
    target = marker.with_name("unreadable-target")
    marker.rename(target)
    marker.symlink_to(target)
    target.chmod(0)
    states = {state["dataset"]: state for state in custody.report(config, time.time())}
    assert states["realm"]["copies"][0]["current"]
    target.chmod(0o644)

    # A copy older than its budget is not a current copy, whatever its checks.
    marker = Path(dataset["copies"][0]["path"])
    old = now - dataset["copies"][0]["max_age_seconds"] - 60
    os.utime(marker, (old, old), follow_symlinks=False)
    states = {state["dataset"]: state for state in custody.report(config, now)}
    assert states["realm"]["verdict"] == "no-current-copy"
    capfd.readouterr()
    assert cli.main(["custody", "--config", str(config_path)]) == 1
    out = capfd.readouterr().out
    assert "realm: NO CURRENT COPY" in out
    assert out.splitlines()[-1] == (
        f"0 of {len(states)} datasets copied and restore-checked"
    )


def test_the_operator_group_can_read_a_sample_record(realm, capfd, monkeypatch):
    """Red if a root-written record reads as "never" to the operator."""
    config_path, config, _dataset = realm
    groups = []
    publish = markers.publish_marker

    def spy(*args, group=None):
        groups.append(group)
        publish(*args)

    with monkeypatch.context() as patch:
        patch.setattr(markers, "publish_marker", spy)
        assert cli.main(["custody-sample", "--config", str(config_path), "realm"]) == 0
    assert groups == ["users"]
    record = Path(config.custody["directory"]) / "realm.sample-restore.json"
    assert record.stat().st_mode & 0o777 == 0o640
    if os.geteuid() != 0:
        record.chmod(0)
        capfd.readouterr()
        cli.main(["custody", "--config", str(config_path)])
        assert "record not readable by this user" in capfd.readouterr().out


def test_root_sets_the_group_before_a_marker_appears(tmp_path, monkeypatch):
    target = tmp_path / "marker"
    owners = []

    def fchown(_descriptor, uid, gid):
        owners.append((uid, gid, target.exists()))

    monkeypatch.setattr(os, "fchown", fchown)
    monkeypatch.setattr(
        markers.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=len(name))
    )
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    markers.publish_marker(target, "user\n", 0o640, group="users")
    assert owners == []
    target.unlink()
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    markers.publish_marker(target, "root\n", 0o640, group="users")
    assert owners == [(0, 5, False)]
    assert target.read_text() == "root\n"


def test_only_a_matching_restore_record_counts_as_a_sample(realm):
    config_path, config, dataset = realm
    assert cli.main(["custody-sample", "--config", str(config_path), "realm"]) == 0
    path = Path(config.custody["directory"]) / "realm.sample-restore.json"
    record = json.loads(path.read_text())

    def state():
        return custody.dataset_state("realm", dataset, time.time())

    for bad in [
        "{",
        "[]",
        "{}",
        *(
            json.dumps(record | change)
            for change in [
                {"dataset": "different"},
                {"copy": "different"},
                {"repository": "different"},
                {"member": "../outside"},
                {"sha256": "invalid"},
                {"bytes": False},
                {"archive": ""},
                {"checked_at": "2000-01-01T00:00:00+00:00"},
            ]
        ),
    ]:
        path.write_text(bad)
        result = state()
        assert result["verdict"] == "unchecked", bad
        assert not any(check["current"] for check in result["restore_checks"])

    for match in [False, None]:
        path.write_text(json.dumps(record | {"matches_live": match}))
        assert state()["verdict"] == "held"

    path.write_text("[]")
    assert state()["verdict"] == "unchecked"


def sampled_audit(checked):
    content = hashlib.sha256(b"synthetic").hexdigest()
    objects = [{"path": "a", "size": 9, "sha256": content}]
    return {
        "audited_epoch": int(checked),
        "sampled_files": 1,
        "sample_byte_budget": 1024,
        "sample_file_budget": 1,
        "source_hashed_bytes": 9,
        "archive_content_verified_bytes": 9,
        "content_coverage": "partial",
        "content_verification": "bounded_sample",
        "sample_content_sha256": hashlib.sha256(
            json.dumps(["a", content]).encode()
        ).hexdigest(),
        "sample_objects": objects,
    }


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


RECORDS = {
    "restic": lambda at: {"result": "ok", "bytes": 9, "checked_at": iso(at)},
    "beads": lambda at: {"type": "beads_restore_drill", "ok": True, "ts": iso(at)},
    "audit": sampled_audit,
}
FAILED = {
    "restic": [{"result": "failed"}, {"bytes": 0}, {"checked_at": None}],
    "beads": [{"ok": False}, {"type": "other"}, {"ts": "yesterday"}],
    "audit": [
        {"sampled_files": 0},
        {"archive_content_verified_bytes": 8},
        {"content_verification": "not_performed"},
    ],
}


@pytest.mark.parametrize("kind", RECORDS)
def test_a_named_restore_check_counts_by_its_result(realm, kind):
    config_path, config, dataset = realm
    path = Path(config.custody["directory"]) / "independent"
    path.parent.mkdir(parents=True, exist_ok=True)
    dataset["restore_checks"] = [
        {
            "name": "independent restore",
            "path": str(path),
            "max_age_seconds": 3600,
            "record": kind,
        }
    ]
    now = time.time()

    def verdict():
        return custody.dataset_state("realm", dataset, now + 1)["verdict"]

    good = RECORDS[kind](now - 60)
    path.write_text(json.dumps(good))
    assert verdict() == "held"
    partial = {
        "mode": "repository_partial",
        "status": "ok",
        "archive": "",
        "ended_at": iso(now),
    }
    # Every one of these files is new.
    for bad in [
        "",
        "{",
        "[]",
        "null",
        json.dumps(partial),
        json.dumps(RECORDS[kind](now - 7200)),
        json.dumps(RECORDS[kind](now + 7200)),
        *(json.dumps(good | change) for change in FAILED[kind]),
    ]:
        path.write_text(bad)
        assert verdict() == "unchecked", bad

    if os.geteuid() != 0:
        path.write_text(json.dumps(good))
        path.chmod(0)
        state = custody.dataset_state("realm", dataset, now + 1)
        assert state["verdict"] == "unchecked"
        assert state["restore_checks"][0]["unreadable"]


def test_every_declared_restore_check_names_a_known_record(realm):
    _, config, _ = realm
    kinds = {
        check["record"]
        for dataset in config.custody["datasets"].values()
        for check in dataset["restore_checks"]
    }
    assert kinds <= {"sample", *custody.RECORD_TIME}
    assert "sample" in kinds
