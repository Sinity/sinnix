from contextlib import closing
import sqlite3

from machine_telemetry import collector, ledger

GIB = ledger.GIB


def group(path, anon, swap):
    path.mkdir(parents=True)
    (path / "memory.stat").write_text(f"anon {anon}\nfile 5\n")
    (path / "memory.swap.current").write_text(f"{swap}\n")
    (path / "memory.pressure").write_text(
        "some avg10=0.00 avg60=0.00 avg300=3.00 total=1\n"
        "full avg10=0.00 avg60=0.00 avg300=2.00 total=1\n"
    )


def test_each_program_is_counted_once_below_the_groups_that_contain_it(tmp_path):
    user = tmp_path / "user.slice/user-1000.slice/user@1000.service"
    group(user / "app.slice", 99, 99)
    group(user / "app.slice/app-com.google.Chrome-12.scope", 10, 20)
    group(user / "app.slice/app-google\\x2dchrome-34.service", 1, 2)
    group(user / "agent.slice/agent-ctl.slice", 5, 0)
    group(user / "agent.slice/agent-ctl.slice/job.service", 5, 0)
    group(tmp_path / "system.slice/realm.mount", 7, 0)
    group(tmp_path / "system.slice/sinexd.service", 3, 4)
    assert ledger.holders(tmp_path) == {
        "Chrome": {"ram": 11, "swap": 22, "stalled": 2.0},
        "Agent jobs": {"ram": 5, "swap": 0, "stalled": 2.0},
        "Sinex": {"ram": 3, "swap": 4, "stalled": 2.0},
    }


def test_growth_is_measured_from_the_first_record_in_the_period(tmp_path):
    path = tmp_path / "telemetry.sqlite"
    with collector.writer_guard(path), closing(sqlite3.connect(path)) as db:
        collector.init_db(db)
        for at, value in (("2026-01-01T00:00:00", 1), ("2026-01-02T00:00:00", 2)):
            row = dict.fromkeys(
                collector.cgroup_memory_sample(
                    at, "test", "boot", label="", scope="", control_group="/"
                )
            )
            row |= {
                "observed_at": at,
                "host": "test",
                "schema_version": collector.SCHEMA_VERSION,
                "label": "Chrome",
                "scope": ledger.SCOPE,
                "control_group": "",
                "memory_anon_bytes": value,
                "memory_swap_current_bytes": 10,
            }
            collector.insert_cgroup_memory_stats(db, [row])
        db.commit()
    assert ledger.earlier(path, "2026-01-01T12:00:00") == (
        "2026-01-02T00:00:00",
        {"Chrome": 12},
    )
    assert ledger.earlier(path, "2026-01-03T00:00:00") == (None, {})


def test_both_tables_add_up_and_name_what_ended():
    mem = dict.fromkeys(
        "Buffers SReclaimable SUnreclaim KernelStack PageTables Percpu".split(), 0
    )
    mem |= {
        "MemTotal": 10 * GIB,
        "AnonPages": 4 * GIB,
        "Shmem": GIB,
        "Cached": 3 * GIB,
        "MemFree": GIB,
        "SwapTotal": 8 * GIB,
        "SwapFree": 4 * GIB,
    }
    owners = {"Chrome": {"ram": 3 * GIB, "swap": 4 * GIB, "stalled": 1.0}}
    text = ledger.render(
        mem, (4 * GIB, GIB), owners, ("yesterday", {"Chrome": 5 * GIB, "Job": 2 * GIB})
    )
    rows = {line[2:34].strip(): line[34:].split() for line in text.splitlines()}
    assert rows["Not attributed by the kernel"][-1] == "1.0"
    assert rows["Chrome"] == ["7.0", "3.0", "4.0", "4.0", "+2.0", "1.0%"]
    assert rows["Job"][4] == "-2.0"
    assert rows["Not in any group"][:3] == ["1.0", "1.0", "0.0"]
    assert text.splitlines()[-5].split()[1:] == ["8.0", "4.0", "4.0", "5.0", "+0.0"]
