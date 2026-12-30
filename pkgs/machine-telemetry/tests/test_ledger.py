import sqlite3
from contextlib import closing

from machine_telemetry import collector, ledger, store

GIB = ledger.GIB


def group(path, anon, swap):
    path.mkdir(parents=True)
    (path / "memory.stat").write_text(f"anon {anon}\nfile 5\nshmem 3\n")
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
        "Chrome": {"ram": 11, "shared": 6, "swap": 22, "stalled": 2.0},
        "Agent jobs": {"ram": 5, "shared": 3, "swap": 0, "stalled": 2.0},
        "Sinex": {"ram": 3, "shared": 3, "swap": 4, "stalled": 2.0},
    }


def test_growth_is_measured_from_the_first_record_in_the_period(tmp_path):
    path = tmp_path / "telemetry.sqlite"
    with collector.writer_guard(path), closing(sqlite3.connect(path)) as db:
        store.init_db(db)
        for at, value in (("2026-01-01T00:00:00", 1), ("2026-01-02T00:00:00", 2)):
            row = dict.fromkeys(
                col[1] for col in db.execute("PRAGMA table_info(cgroup_memory_sample)")
            )
            row |= {
                "observed_at": at,
                "host": "test",
                "schema_version": store.SCHEMA_VERSION,
                "label": "Chrome",
                "scope": ledger.SCOPE,
                "control_group": "",
                "memory_anon_bytes": value,
                "memory_shmem_bytes": None if value == 1 else 4,
                "memory_swap_current_bytes": 10,
            }
            store.insert(db, "cgroup_memory_sample", [row])
        db.commit()
    assert ledger.earlier(path, "2026-01-01T00:00:00") == (
        "2026-01-02T00:00:00",
        {"Chrome": 16},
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
    owners = {
        "Chrome": {"ram": 3 * GIB, "shared": GIB, "swap": 4 * GIB, "stalled": 1.0}
    }
    text = ledger.render(
        mem, (4 * GIB, GIB), owners, ("yesterday", {"Chrome": 5 * GIB, "Job": 2 * GIB})
    )
    rows = {line[2:34].strip(): line[34:].split() for line in text.splitlines()}
    assert rows["Not attributed by the kernel"][-1] == "1.0"
    assert rows["Chrome"] == ["8.0", "3.0", "1.0", "4.0", "5.0", "+3.0", "1.0%"]
    assert rows["Job"][5] == "-2.0"
    assert rows["Not in any group"][:4] == ["1.0", "1.0", "0.0", "0.0"]
    assert rows["Total"] == ["9.0", "4.0", "1.0", "4.0", "6.0", "-"]
