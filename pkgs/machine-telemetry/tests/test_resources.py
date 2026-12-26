from contextlib import closing
import sqlite3

import pytest

from machine_telemetry import collector, resources, segments


def sample(path, seconds, value, boot="boot"):
    with collector.writer_guard(path), closing(sqlite3.connect(path)) as db:
        collector.init_db(db)
        args = (resources.stamp(seconds), boot, value)
        db.execute(
            """INSERT INTO metric_sample
            (observed_at,host,boot_id,schema_version,interval_s,vmstat_pswpin)
            VALUES (?,'test',?,6,10,?)""",
            args,
        )
        db.execute(
            """INSERT INTO cgroup_memory_sample
            (observed_at,host,boot_id,schema_version,label,scope,control_group,memory_current_bytes)
            VALUES (?,'test',?,6,'user.demo','user','/demo.slice',?)""",
            args,
        )
        db.commit()


def test_windows_cross_seal_and_ignore_foreign_boot(tmp_path):
    path = tmp_path / "telemetry.sqlite"
    sample(path, 299, 90)
    sample(path, 300, 10)
    sample(path, 301, 900, "other")
    segments.seal(
        path,
        collector.init_db,
        stamp="20261020T120000Z",
        immutable=lambda _: None,
        holders=lambda _: [],
    )
    sample(path, 310, 40)
    sample(path, 999, 80)
    with closing(sqlite3.connect(path)) as db:
        for line in (
            "oom-kill:constraint=CONSTRAINT_NONE,global_oom,task_memcg=/demo",
            "oom-kill:constraint=CONSTRAINT_MEMCG,oom_memcg=/demo",
            "oom-kill:constraint=CONSTRAINT_CPUSET,global_oom",
            "Memory cgroup out of memory: Killed process 1",
        ):
            db.execute(
                """INSERT INTO kill_event
                (observed_at,host,boot_id,schema_version,killer,raw_line)
                VALUES (?,'test','boot',6,?,?)""",
                (
                    resources.stamp(900),
                    "memcg-oom" if line.startswith("oom-kill") else "kernel-oom",
                    line,
                ),
            )
        db.commit()
    metrics, owners, oom = resources.history(path, "boot", 0, 1000)
    assert oom == {"local": 1, "global": 1, "other": 1}
    assert resources.window_rates(metrics[0])["pswpin"] == 3
    assert resources.window_rates(metrics[1]) == {}
    assert [
        resources.middle(group, "memory_current_bytes")
        for group in owners["user.demo", "user", "/demo.slice"]
    ] == [25, 80]


def test_early_boot_is_not_a_complete_baseline(tmp_path):
    path = tmp_path / "telemetry.sqlite"
    sample(path, 350, 10)
    metrics, owners, _ = resources.history(path, "boot", 0, 400)
    assert not metrics[0] and len(metrics[1]) == 1
    assert (
        resources.middle(next(iter(owners.values()))[0], "memory_current_bytes") is None
    )
    with pytest.raises(FileNotFoundError):
        resources.history(tmp_path / "missing", "boot", 0, 400)


def test_wait_is_separate_and_resets_are_unknown():
    assert (
        resources.cpu_split([0] * 8, [20, 0, 0, 60, 15, 0, 0, 5])
        == "busy 20.0%  idle 60.0%  iowait 15.0%  steal 5.0%"
    )
    assert resources.rate({"x": 12}, {"x": 2}, "x", 10) is None
    assert resources.rate({}, {"x": 2}, "x", 10) is None
