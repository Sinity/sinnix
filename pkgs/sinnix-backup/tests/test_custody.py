"""The custody inventory against a real Borg repository."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest
from conftest import fixture_config_data, write_fixture_config
from fakes import FakeHost
from sinnix_backup import cli, custody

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
    independent = path.with_name("independent")
    independent.touch()
    dataset["restore_checks"].append(
        {"name": "independent restore", "path": str(independent), "max_age_seconds": 60}
    )
    assert state()["verdict"] == "held"
