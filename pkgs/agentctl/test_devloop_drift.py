"""A stage is compared with a fixed reference, on known synthetic times."""

import json
import sqlite3

import pytest
from agentctl import devloop as flow
from agentctl import devloop_drift as drift
from agentctl import devloop_store as store


@pytest.fixture
def db(tmp_path):
    con = sqlite3.connect(tmp_path / "history.sqlite")
    con.row_factory = sqlite3.Row
    con.executescript(store.SCHEMA)
    yield con
    con.close()


@pytest.fixture
def add(db):
    def run(seconds, units=10, cpu=None, status="passed", stage="compile", **more):
        n = len(db.execute("select 1 from runs where source='devkit'").fetchall()) + 1
        builds = [{"stage": stage, "rebuilt": units, "fresh": 1}] if units else []
        fields = {"operation": "compile", "args": "[]", "after": ()} | more
        store.put(
            db,
            f"devkit:{n}",
            "devkit",
            "sinex",
            fields["operation"],
            status,
            "x",
            started=n * 100,
            seconds=seconds,
            job=f"job-{n}",
            revision=f"r{n}",
            session="s",
            context={
                "args": fields["args"],
                "builds": builds,
                "failure": fields.get("failure"),
                "git_tree": fields.get("git_tree"),
                "dirty": fields.get("dirty"),
            },
        )
        for position, (name, value) in enumerate([(stage, seconds), *fields["after"]]):
            store.metric(db, f"devkit:{n}", name, value, position=position)
        if cpu:
            store.put(
                db,
                f"agent:{n}",
                "agent",
                "sinex",
                "compile",
                "success",
                "x",
                job=f"job-{n}",
            )
            store.metric(db, f"agent:{n}", "cpu_usage_nsec", cpu * 1e9, "ns")
        db.commit()

    return run


def rows(db, tmp_path, **options):
    return list(drift.report(db, tmp_path / "references", **options))


def choose(db, tmp_path, reason="known good", **options):
    (key,) = drift.classes(db)
    return drift.choose(
        db, tmp_path / "references", drift.ident(key), reason, **options
    )


def test_a_slow_rise_is_found_with_its_first_revision(db, add, tmp_path) -> None:
    for _ in range(15):
        add(100, cpu=300)
    choose(db, tmp_path)
    for i in range(40):
        add(100 * 1.03**i, cpu=300 * 1.03**i)
    top, row = rows(db, tmp_path)
    assert "not yet confirmed on real sequences" in top["calibration"]
    assert row["state"] == "slower" and top["classes"]["slower"] == 1
    # 100 s * 1.03^i passes twice the reference at i=24, the 40th run.
    assert row["first_over_limit"]["revision"] == "r40"
    assert "r39 against r40" in row["control"]
    assert row["cause"].startswith("work")


def test_cpu_time_tells_a_busy_host_from_more_work(db, add, tmp_path) -> None:
    for _ in range(15):
        add(100, cpu=300)
    choose(db, tmp_path)
    for _ in range(4):
        add(400, cpu=310)
    assert rows(db, tmp_path)[1]["cause"].startswith("host")


def test_three_slow_runs_of_six_are_not_reported(db, add, tmp_path) -> None:
    for _ in range(15):
        add(100)
    choose(db, tmp_path)
    for seconds in (900, 100, 900, 100, 900, 100):
        add(seconds)
    assert rows(db, tmp_path)[1]["state"] == "no change seen"
    add(100)
    for seconds in (900, 900, 900):
        add(seconds)
    assert rows(db, tmp_path)[1]["state"] == "slower"


def test_few_runs_never_read_as_no_change(db, add, tmp_path) -> None:
    for _ in range(14):
        add(100)
    top, row = rows(db, tmp_path, every=True)
    assert row["state"] == drift.FEW and row["now"]["runs"] == 14
    assert rows(db, tmp_path) == [top] and top["classes"][drift.FEW] == 1
    with pytest.raises(ValueError, match="14 of 15"):
        choose(db, tmp_path)
    add(100)
    assert rows(db, tmp_path)[1]["state"] == "no reference chosen"
    choose(db, tmp_path)
    for _ in range(5):
        add(100)
    assert rows(db, tmp_path)[1]["state"] == drift.FEW
    add(100)
    assert rows(db, tmp_path)[1]["state"] == "no change seen"


def test_a_larger_input_is_not_slower_and_shows_its_units(db, add, tmp_path) -> None:
    for _ in range(15):
        add(150, units=8)
    choose(db, tmp_path)
    for _ in range(6):
        # Above the plain limit of 300 s, below it at equal units.
        add(320, units=15)
    row = rows(db, tmp_path)[1]
    assert row["state"] == "no change seen"
    assert (row["reference"]["units"], row["now"]["units"]) == ([8, 8, 8], [15] * 3)
    for _ in range(6):
        add(1000, units=40)
    assert len(drift.classes(db)) == 2, "another band is another class"


def test_a_short_stage_that_takes_a_minute_is_found(db, add, tmp_path) -> None:
    for _ in range(15):
        add(0.1, units=None, stage="test selection")
    choose(db, tmp_path)
    for _ in range(4):
        add(12, units=None, stage="test selection")
    row = rows(db, tmp_path)[1]
    assert row["state"] == "slower" and row["cause"].startswith("unknown")
    add(12, units=None, stage="test selection", args='["-p","x"]')
    assert len(drift.classes(db)) == 2, "a selection is other work"


def test_a_failed_stage_does_not_count(db, add) -> None:
    add(3, status="failed")
    assert not drift.classes(db)
    add(3, status="failed", after=[("test", 5)])
    ((_, runs),) = drift.classes(db).items()
    assert [r["seconds"] for r in runs] == [3]
    add(3, units=7)
    assert len(runs) == 1 and sum(map(len, drift.classes(db).values())) == 1


def test_a_new_reference_needs_a_reason_and_keeps_the_old(
    db, add, tmp_path, capsys
) -> None:
    for _ in range(15):
        add(100)
    for _ in range(15):
        add(300)
    (key,) = drift.classes(db)
    command = ["--db", str(tmp_path / "history.sqlite"), "drift"]
    chosen = [*command, "--set", drift.ident(key)]
    with pytest.raises(ValueError, match="reason"):
        flow.main(chosen)
    until = drift.when(1500)
    flow.main([*chosen, "--reason", "before the change", "--until", until])
    assert json.loads(capsys.readouterr().out)["revision"] == "r15"
    flow.main(command)
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert lines[1]["state"] == "slower"
    flow.main([*chosen, "--reason", "accepted: more checks"])
    flow.main(command)
    row = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert row["state"] == drift.FEW
    assert row["reference"]["earlier_references"] == 1
    kept = drift.references(tmp_path / "history.drift.jsonl")[drift.ident(key)]
    assert [k["reason"] for k in kept] == ["before the change", "accepted: more checks"]


def test_a_failed_validation_before_later_checks_is_excluded(db, add):
    add(12, status="failed", failure="compile: failed", after=[("fmt", 1)])
    assert not drift.classes(db)


def test_an_attempt_cannot_borrow_the_cpu_of_a_retry(db, add):
    add(10, cpu=100)
    store.put(
        db,
        "agent:retry",
        "agent",
        "sinex",
        "compile",
        "success",
        "x",
        job="job-1",
        attempt=2,
    )
    store.metric(db, "agent:retry", "cpu_usage_nsec", 400e9, "ns")
    (runs,) = drift.classes(db).values()
    assert runs[0]["cpu"] is None


def test_a_reference_belongs_to_its_project_and_index(db, add, tmp_path, capsys):
    for _ in range(15):
        add(100)
    (key,) = drift.classes(db)
    args = ["--db", str(tmp_path / "history.sqlite"), "drift"]
    selection = ["--set", drift.ident(key), "--reason", "after the change"]
    with pytest.raises(ValueError, match="no class"):
        flow.main([*args, "--project", "polylogue", *selection])
    assert flow.public_main([*args, "--project", "sinex", *selection]) == 0
    assert json.loads(capsys.readouterr().out)["rows"][0]["revision"] == "r15"
    other = sqlite3.connect(tmp_path / "other.sqlite")
    db.backup(other)
    other.close()
    assert flow.public_main(["--db", str(tmp_path / "other.sqlite"), "drift"]) == 0
    assert (
        json.loads(capsys.readouterr().out)["rows"][1]["state"] == "no reference chosen"
    )


def test_recent_uses_only_completed_work_in_one_project(db, add, tmp_path, capsys):
    for _ in range(15):
        add(30)
    (key,) = drift.classes(db)
    drift.choose(db, tmp_path / "history.drift.jsonl", drift.ident(key), "known good")
    add(20, git_tree="outside")
    add(20, git_tree="outside")
    for _ in range(52):
        add(30)
    add(10, git_tree="match")
    add(12, git_tree="match")
    add(30, git_tree="match", dirty="edits")
    add(11, status="failed", operation="test")
    for _ in range(4):
        add(160)
    add(10, status="running")
    db.commit()
    args = ["--db", str(tmp_path / "history.sqlite"), "drift", "--recent", "--project"]
    assert flow.public_main([*args, "sinex"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert not doc["truncated"]
    summary, slower = doc["rows"]
    batch = summary["batch"]
    assert batch["devkit_runs"] == 60 and batch["latest"] == "devkit:77"
    assert batch["failures"]["by_operation"] == {"test": 1}
    assert batch["failures"]["run_seconds"] == 11
    assert batch["repeats"]["repeat_count"] == 1
    assert batch["repeats"]["examples"][0]["seconds"] == 12
    assert slower["state"] == "slower"
    assert slower["next"] == "agentctl devloop drift --project sinex"
    assert "first_over_limit" not in slower
    assert flow.public_main([*args, "polylogue"]) == 0
    (empty,) = json.loads(capsys.readouterr().out)["rows"]
    assert empty["batch"]["devkit_runs"] == 0
    assert empty["classes"]["no change seen"] == 0


@pytest.mark.parametrize(
    "extra",
    [[], ["--project", "sinex", "--set", "bad"], ["--project", "sinex", "--all"]],
)
def test_recent_never_changes_a_reference(extra):
    with pytest.raises(ValueError, match="--recent requires"):
        flow.main(["drift", "--recent", *extra])
