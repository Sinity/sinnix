"""The maintenance pass against disposable real Borg repositories."""

import datetime as dt
import fcntl
import json
from pathlib import Path

from fakes import FakeHost
from sinnix_backup import cli


def test_retention_preview_expiry_restore_cadence_and_contention(
    fixture_config, backup_root, monkeypatch, capfd
):
    config_path, config = fixture_config
    host = FakeHost(backup_root, config.lock_path)
    host.apply(monkeypatch)
    # The fixture creates Realm and the retained Sinex stores' repository;
    # other repositories stay uninitialized.
    repo = config.repository("realm").path
    repo.parent.mkdir(parents=True, exist_ok=True)
    host.borg("init", "--encryption=none", str(repo))
    payload = backup_root / "payload"
    payload.write_text("synthetic recoverable payload\n")
    cold_payload = backup_root / "cold-payload"
    cold_payload.write_text("synthetic data held only by the cold archive\n")
    # The retired series keeps the newest archive of each month: a is alone
    # in its month, b and c share the next one. Fixed to calendar months so
    # the expectation holds on every day of the year.
    month = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=98)).replace(
        day=1, hour=12, minute=0, second=0, microsecond=0
    )
    retired_months = {
        "sinnix-prime-realm-a": month - dt.timedelta(days=1),
        "sinnix-prime-realm-b": month + dt.timedelta(days=1),
        "sinnix-prime-realm-c": month + dt.timedelta(days=2),
    }
    for name, age in [
        ("realm-current", 0),
        ("realm-old", 400),
        ("realm-day-a", 30),
        ("realm-day-b", 30),
        ("genome-genome.current", 0),
        ("genome-genome.old", 400),
        ("genome-genome.day-a", 30),
        ("genome-genome.day-b", 30),
        ("genome-unrelated", 400),
        ("sinnix-prime-realm-expired", 400),
        ("sinnix-prime-realm-a", 100),
        ("sinnix-prime-realm-b", 99),
        ("sinnix-prime-realm-c", 98),
        ("cold-history-local-offload", 400),
        ("unrelated", 400),
    ]:
        moment = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=age)
        if name in retired_months:
            moment = retired_months[name]
        if "day-" in name:
            moment = moment.replace(
                hour=12, minute=10 if name.endswith("-a") else 20, second=0
            )
        stamp = moment.strftime("%Y-%m-%dT%H:%M:%S")
        host.borg(
            "create",
            "--timestamp",
            stamp,
            f"{repo}::{name}",
            cold_payload.name if name.startswith("cold-history-") else payload.name,
            cwd=backup_root,
        )
    sinex_repositories = []
    for name in ("sinex-blobs",):
        sinex = config.repository(name).path
        host.borg("init", "--encryption=none", str(sinex))
        for suffix, age in (("current", 0), ("old", 400), ("day-a", 30), ("day-b", 30)):
            moment = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=age)
            if suffix.startswith("day-"):
                moment = moment.replace(
                    hour=12, minute=10 if suffix.endswith("a") else 20, second=0
                )
            host.borg(
                "create",
                "--timestamp",
                moment.strftime("%Y-%m-%dT%H:%M:%S"),
                f"{sinex}::sinex-blobs-{suffix}",
                "payload",
                cwd=backup_root,
            )
        sinex_repositories.append(sinex)

    def archives(repository=repo):
        return {
            a["name"]
            for a in json.loads(host.borg("list", "--json", str(repository)).stdout)[
                "archives"
            ]
        }

    def maintain(*options):
        assert cli.main(["maintain", *options, "--config", str(config_path)]) == 0

    before = {
        repository: archives(repository) for repository in [repo, *sinex_repositories]
    }
    maintain("--dry-run")
    assert all(archives(repository) == names for repository, names in before.items()), (
        "preview changed archives"
    )
    maintain()
    # Borg preserves the oldest endpoint while fewer than six months exist.
    assert archives() == {
        "realm-current",
        "realm-old",
        "realm-day-b",
        "genome-genome.current",
        "genome-genome.old",
        "genome-genome.day-b",
        "genome-unrelated",
        "sinnix-prime-realm-a",
        "sinnix-prime-realm-c",
        "cold-history-local-offload",
        "unrelated",
    }, archives()
    restored = host.borg(
        "extract", "--stdout", f"{repo}::realm-current", "payload"
    ).stdout
    assert restored == payload.read_text()
    retained = host.borg(
        "extract", "--stdout", f"{repo}::cold-history-local-offload", cold_payload.name
    ).stdout
    assert retained == cold_payload.read_text()
    for sinex in sinex_repositories:
        assert archives(sinex) == {
            "sinex-blobs-current",
            "sinex-blobs-old",
            "sinex-blobs-day-b",
        }, archives(sinex)
        restored = host.borg(
            "extract", "--stdout", f"{sinex}::sinex-blobs-current", "payload"
        ).stdout
        assert restored == payload.read_text()
    marker = Path(config.jobs["maintenance"]["marker"])
    stamp = marker.read_bytes()
    assert stamp.decode().strip().isdigit()
    assert marker.stat().st_mode & 0o777 == 0o600
    runs = sorted(Path(config.jobs["maintenance"]["retention_directory"]).iterdir())
    assert sorted(path.name for path in runs[-1].iterdir()) == [
        "borg-realm-v2.after.json",
        "borg-realm-v2.before.json",
        "borg-sinex-blobs-v1.after.json",
        "borg-sinex-blobs-v1.before.json",
    ]
    maintain()
    assert marker.read_bytes() == stamp, (
        "completed pass should not repeat while not due"
    )
    marker.unlink()
    capfd.readouterr()
    with config.lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        maintain()
        assert "remains_due=true" in capfd.readouterr().out
        assert not marker.exists(), "contention falsely marked maintenance complete"
    maintain()
    assert marker.exists(), "maintenance did not retry after contention"


def test_every_series_the_policy_retires_expires(
    fixture_config, backup_root, monkeypatch
):
    """A host without a separate genome volume retires the genome series."""
    config_path, config = fixture_config
    document = json.loads(config_path.read_text())
    entry = next(
        entry
        for entry in document["jobs"]["maintenance"]["repositories"]
        if entry["repository"] == "realm"
    )
    entry["active"].remove("genome-genome.*")
    entry["retired"].append("genome-genome.*")
    config_path.write_text(json.dumps(document))
    host = FakeHost(backup_root, config.lock_path)
    host.apply(monkeypatch)
    repo = config.repository("realm").path
    repo.parent.mkdir(parents=True, exist_ok=True)
    host.borg("init", "--encryption=none", str(repo))
    (backup_root / "payload").write_text("synthetic recoverable payload\n")
    for name, age in [("current", 0), ("old", 400)]:
        moment = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=age)
        host.borg(
            "create",
            "--timestamp",
            moment.strftime("%Y-%m-%dT%H:%M:%S"),
            f"{repo}::genome-genome.{name}",
            "payload",
            cwd=backup_root,
        )
    assert cli.main(["maintain", "--config", str(config_path)]) == 0
    listing = json.loads(host.borg("list", "--json", str(repo)).stdout)
    assert [a["name"] for a in listing["archives"]] == ["genome-genome.current"]
