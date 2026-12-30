"""The Beads restore check and the weekly repository integrity check."""

import fcntl
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from conftest import fixture_config_data, write_fixture_config
from fakes import FakeHost
from sinnix_backup import checks, cli

COMMIT = "0123456789abcdefghijklmnopqrstuv"

# Every task store the fixture configuration declares, plus one store it
# does not name, which the check must find in the archive.
BEADS_STORES = {}
for store, database, project in (
    ("sinnix", "sinnix", None),
    ("sinex-next", "sxnext", "9a23622c-4af5-4f3a-99d9-467edd816653"),
    ("polylogue-next", "plnext", "d06821b6-158a-4b18-add6-6d26e936a97e"),
    ("lynchpin", "lynchpin", None),
    ("stashbox", "stashbox", None),
):
    metadata = {"dolt_database": database}
    if project:
        metadata["project_id"] = project
    root_path = "state/tasks/" + store + "/.beads"
    BEADS_STORES.update(
        {
            root_path + "/metadata.json": json.dumps(metadata),
            root_path + "/config.yaml": "issue-prefix: " + database,
            root_path + "/embeddeddolt/" + database + "/.dolt/HEAD": COMMIT,
            root_path + "/embeddeddolt/" + database + "/issue.json": json.dumps(
                {"id": database + "-task", "title": "Current task"}
            ),
        }
    )
# More than a pipe buffer of names follows the sinnix metadata file, so a
# membership test that stops reading early fails here as on the host.
for index in range(1500):
    BEADS_STORES[
        "state/tasks/sinnix/.beads/dolt/sinnix/.dolt/noms/" + f"{index:064d}"
    ] = ""
DECOY = {"project/sinex/.beads/issues.jsonl": '{"id":"stale-checkout-decoy"}\n'}


@pytest.fixture
def beads(backup_root, monkeypatch):
    """The relocated policy with a one-second lock wait, a realm repository and fakes."""
    data = fixture_config_data(backup_root)
    data["jobs"]["beads"]["lock_wait_seconds"] = 1
    config_path, config = write_fixture_config(backup_root, data)
    host = FakeHost(backup_root, config.lock_path)
    host.apply(monkeypatch)
    repository = config.repository("realm")
    repository.path.parent.mkdir(parents=True, exist_ok=True)
    host.borg("init", "--encryption=none", repository.url)
    return config_path, config, host


def add_realm_archive(host, config, root, name, files):
    source = root / "archive-sources" / name
    for relative, data in files.items():
        file = source / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(data)
    # Archive paths are relative to the snapshot root, as the realm drain stores them.
    tops = sorted({relative.split("/")[0] for relative in files})
    host.borg(
        "create", f"{config.repository('realm').url}::realm-{name}", *tops, cwd=source
    )


def check(config_path):
    return cli.main(["check-beads-restore", "--config", str(config_path)])


def test_beads_own_cut_retries_unacknowledged_archive_and_restores(beads):
    config_path, config, host = beads
    data = json.loads(config_path.read_text())
    label = "beads-state"
    source = data["sources"]["realm"].copy()
    source.update(
        name_glob=label + ".*",
        archive_prefix=label,
        files_cache_suffix=label,
        replacement_suffix="",
        coverage=dict(source["coverage"], noncanonical=[], borg_excludes=[]),
    )
    data["sources"][label] = source
    settings = data["jobs"]["beads"]
    settings.update(source=label, discover_root="")
    for store in settings["stores"]:
        store["path"] = store["path"].removeprefix("state/tasks/")
    config_path.write_text(json.dumps(data))
    name = label + ".20260402T010000+0000"
    cut = host.snapshot(
        Path(source["snapshot_directory"]),
        name,
        {
            path.removeprefix("state/tasks/"): text
            for path, text in BEADS_STORES.items()
        },
    )
    # A completed Borg write without a valid receipt is not proof. The
    # retry must bind its own archive ID and leave the first one untouched.
    archive = label + "-" + name
    host.borg("create", config.repository("realm").url + "::" + archive, ".", cwd=cut)
    assert cli.main(["drain", label, "--config", str(config_path)]) == 0
    assert check(config_path) == 0
    rows = [json.loads(line) for line in Path(settings["log"]).read_text().splitlines()]
    assert {row["archive"] for row in rows} == {archive + "-producer-v1"}
    assert {row["store"] for row in rows} == {
        path.removeprefix("state/tasks/").removesuffix("/metadata.json")
        for path in BEADS_STORES
        if path.endswith("/metadata.json")
    }


def test_beads_restore_records_every_store_only_after_all_restore(
    beads, backup_root, capfd
):
    config_path, config, host = beads
    log = Path(config.jobs["beads"]["log"])
    add_realm_archive(
        host,
        config,
        backup_root,
        "realm.20260402T010000+0000",
        {**DECOY, **BEADS_STORES},
    )

    # A held Borg lock past the wait fails the check instead of reporting
    # success without a restore.
    with config.lock_path.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert check(config_path) == 1
    assert "the Beads restore check did not run" in capfd.readouterr().err
    assert not log.exists()

    assert check(config_path) == 0
    printed = capfd.readouterr().out
    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert printed == log.read_text()
    evidence = {record["store"]: record for record in records}
    assert sorted(evidence) == sorted(
        "state/tasks/" + store + "/.beads"
        for store in ("sinnix", "sinex-next", "polylogue-next", "lynchpin", "stashbox")
    )
    sinex = evidence["state/tasks/sinex-next/.beads"]
    assert list(sinex) == [
        "ts",
        "type",
        "archive",
        "store",
        "dolt_commit",
        "issue",
        "ok",
    ]
    assert sinex["ok"] is True
    assert sinex["type"] == "beads_restore_drill"
    assert sinex["archive"] == "realm-realm.20260402T010000+0000"
    assert sinex["issue"] == {"id": "sxnext-task", "title": "Current task"}
    assert sinex["dolt_commit"] == COMMIT
    assert "stale-checkout-decoy" not in log.read_text()
    assert (
        list(Path(config.jobs["beads"]["restore_parent"]).glob("beads-restore.*")) == []
    )

    # The latest archive lacks the stores: the check fails and logs nothing.
    add_realm_archive(host, config, backup_root, "realm.20260402T090000+0000", DECOY)
    assert check(config_path) == 1
    assert "is missing from realm-realm.20260402T090000+0000" in capfd.readouterr().err

    # One corrupt store fails the whole check, with no record for the others.
    add_realm_archive(
        host,
        config,
        backup_root,
        "realm.20260402T100000+0000",
        {
            **DECOY,
            **BEADS_STORES,
            "state/tasks/sinex-next/.beads/embeddeddolt/sxnext/.dolt/HEAD": "corrupt",
        },
    )
    assert check(config_path) == 1
    assert len(log.read_text().splitlines()) == 5
    assert (
        list(Path(config.jobs["beads"]["restore_parent"]).glob("beads-restore.*")) == []
    )


@pytest.fixture
def integrity(fixture_config, backup_root, monkeypatch):
    """Fakes, and every checked repository initialized."""
    config_path, config = fixture_config
    host = FakeHost(backup_root, config.lock_path)
    host.apply(monkeypatch)
    for entry in config.jobs["integrity"]["repositories"]:
        repository = config.repository(entry["repository"])
        repository.path.parent.mkdir(parents=True, exist_ok=True)
        host.borg("init", "--encryption=none", repository.url)
    monkeypatch.setenv("INVOCATION_ID", "fixture-invocation")
    return config_path, config, host


def test_integrity_check_records_completion_then_releases_the_lock(integrity):
    config_path, config, host = integrity
    assert cli.main(["check-repositories", "--config", str(config_path)]) == 0
    record = json.loads(Path(config.jobs["integrity"]["record"]).read_text())
    assert list(record) == [
        "operation_kind",
        "run_id",
        "expected_jobs",
        "start_epoch",
        "deadline_epoch",
        "state",
        "repositories",
        "updated_at",
    ]
    assert record["operation_kind"] == "integrity_check"
    assert record["run_id"] == "fixture-invocation"
    assert record["expected_jobs"] == config.jobs["integrity"]["expected_jobs"]
    assert record["deadline_epoch"] - record["start_epoch"] == sum(
        entry["seconds"] for entry in config.jobs["integrity"]["repositories"]
    )
    assert record["state"] == "completed"
    checks = [
        command for command in host.commands() if command[:2] == ["borg", "check"]
    ]
    assert checks == [
        [
            "borg",
            "check",
            "--repository-only",
            "--max-duration",
            str(entry["seconds"]),
            config.repository(entry["repository"]).url,
        ]
        for entry in config.jobs["integrity"]["repositories"]
    ]
    assert record["repositories"] == [
        {
            "repository": entry["repository"],
            "max_seconds": entry["seconds"],
            "elapsed_seconds": outcome["elapsed_seconds"],
            "result": "ok",
        }
        for entry, outcome in zip(
            config.jobs["integrity"]["repositories"],
            record["repositories"],
            strict=True,
        )
    ]
    # The lock is free again.
    with config.lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_integrity_check_failure_is_recorded_and_other_repositories_continue(integrity):
    config_path, config, host = integrity
    (config.repository("sinex-blobs").path / "config").unlink()
    assert cli.main(["check-repositories", "--config", str(config_path)]) == 1
    record = json.loads(Path(config.jobs["integrity"]["record"]).read_text())
    assert record["state"] == "failed"
    # The failed repository does not stop the other repositories' passes.
    results = {
        outcome["repository"]: outcome["result"] for outcome in record["repositories"]
    }
    assert results == {
        entry["repository"]: "failed" if entry["repository"] == "sinex-blobs" else "ok"
        for entry in config.jobs["integrity"]["repositories"]
    }


def test_integrity_check_skips_while_the_lock_is_held(integrity, capfd):
    config_path, config, host = integrity
    with config.lock_path.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert cli.main(["check-repositories", "--config", str(config_path)]) == 0
    assert (
        "skipping Borg repository check and keeping work queued"
        in capfd.readouterr().out
    )
    assert not Path(config.jobs["integrity"]["record"]).exists()
    assert not Path(config.jobs["integrity"]["log"]).exists()


def checks_logged(config):
    log = Path(config.jobs["integrity"]["log"])
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_every_pass_is_logged_once_in_the_form_of_the_check_script(integrity):
    config_path, config, host = integrity
    (config.repository("sinex-blobs").path / "config").unlink()
    assert cli.main(["check-repositories", "--config", str(config_path)]) == 1
    logged = checks_logged(config)
    declared = config.jobs["integrity"]["repositories"]
    assert [check["repo"] for check in logged] == [
        config.repository(entry["repository"]).url for entry in declared
    ]
    for entry, check in zip(declared, logged, strict=True):
        failed = entry["repository"] == "sinex-blobs"
        assert set(check) == {
            "repo",
            "archive",
            "started_at",
            "ended_at",
            "duration_s",
            "exit_code",
            "status",
            "stderr_tail",
            "mode",
            "within_days",
            "max_duration_s",
        }
        assert check["mode"] == "repository_partial"
        assert check["archive"] == ""
        assert check["max_duration_s"] == entry["seconds"]
        assert check["status"] == ("failed" if failed else "ok")
        assert (check["exit_code"] != 0) == failed
        assert bool(check["stderr_tail"]) == failed


def test_only_a_successful_check_of_each_repository_keeps_the_status_current(
    integrity, capfd
):
    config_path, config, host = integrity
    status = ["integrity-status", "--config", str(config_path)]
    log = Path(config.jobs["integrity"]["log"])
    # Never checked.
    assert cli.main(status) != 0
    assert cli.main(["check-repositories", "--config", str(config_path)]) == 0
    capfd.readouterr()
    assert cli.main(status) == 0
    assert set(json.loads(capfd.readouterr().out)) == {
        entry["repository"] for entry in config.jobs["integrity"]["repositories"]
    }

    budget = config.jobs["integrity"]["status_max_age_seconds"]
    now = int(time.time())
    good = checks_logged(config)
    late = now + budget + 60
    with pytest.raises(ValueError, match="overdue"):
        checks.integrity_status(config, late)

    # Later runs that failed, were skipped, checked an archive, belong to
    # another repository or were cut off do not renew the old success.
    realm = config.repository("realm").url
    ended = datetime.fromtimestamp(late - 60, timezone.utc).isoformat()
    renewed = [check | {"ended_at": ended} for check in good]
    others = [check for check in renewed if check["repo"] != realm]
    this = next(check for check in renewed if check["repo"] == realm)
    for bad in [
        this | {"status": "failed", "exit_code": 2},
        this | {"status": "skipped_busy", "repo": "all"},
        this | {"mode": "archive_verify_data", "archive": "realm-x"},
        this | {"repo": realm + "-other"},
    ]:
        log.write_text(
            "".join(json.dumps(check) + "\n" for check in [*good, *others, bad])
        )
        with pytest.raises(ValueError, match="realm was last checked") as raised:
            checks.integrity_status(config, late)
        assert "persist" not in str(raised.value)
    with log.open("a") as stream:
        stream.write(json.dumps(this)[:-20] + "\n")
    with pytest.raises(ValueError, match="realm was last checked"):
        checks.integrity_status(config, late)
    with log.open("a") as stream:
        stream.write(json.dumps(this) + "\n")
    assert checks.integrity_status(config, late)["realm"] == 60
