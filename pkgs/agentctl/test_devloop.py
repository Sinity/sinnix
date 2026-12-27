"""Imports are over synthetic native records. A shared ID links nested work."""

import json
import os
import sqlite3

import pytest
from agentctl import devloop as flow
from compression import zstd


@pytest.fixture
def db(tmp_path):
    con = sqlite3.connect(tmp_path / "index.sqlite")
    con.row_factory = sqlite3.Row
    con.executescript(flow.SCHEMA)
    yield con
    con.close()


def write(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for row in rows:
            print(json.dumps(row), file=f)


def test_tail_retry_and_retention_are_one_attempt_each(tmp_path, db):
    events = tmp_path / "events.jsonl"
    start = {
        "project": "sinex",
        "operation": "compile",
        "job_id": "x",
        "task_id": 7,
        "kind": "queue-task",
        "phase": "started",
        "attempt": 1,
        "emitted_at": 50,
        "enqueued_at": 40,
        "caller": {"session": "s"},
    }
    end = {**start, "phase": "finished", "outcome": "failed", "emitted_at": 54}
    write(events, start)
    with events.open("a") as f:
        f.write(json.dumps(end))
    flow.refresh(db, [events])
    assert db.execute("select status from runs").fetchone()[0] is None
    with events.open("a") as f:
        f.write("\n")
    write(
        events,
        {**start, "attempt": 2, "emitted_at": 60},
        {**end, "attempt": 2, "emitted_at": 66, "outcome": "success"},
    )
    flow.refresh(db, [events])
    archive = tmp_path / "history/2026-03.jsonl"
    write(
        archive,
        {
            "launch": {**start, "project_id": "sinex"},
            "job_id": "x",
            "attempts": [
                {
                    "attempt": 1,
                    "started": {"started_at": 45},
                    "outcome_raw": json.dumps(
                        {
                            "outcome": "failed",
                            "duration_seconds": 4,
                            "admission_seconds": 5,
                        }
                    ),
                }
            ],
        },
    )
    flow.refresh(db, [events, archive])
    flow.refresh(db, [events, archive])
    rows = db.execute(
        "select attempt,status,session,seconds,admission_s,queue_s from runs order by attempt"
    )
    assert list(map(tuple, rows)) == [
        (1, "failed", "s", 4, 5, 5),
        (2, "success", "s", None, None, None),
    ]
    assert [r[0] for r in db.execute("select value from metrics order by run")] == [
        4,
        6,
    ]


def test_an_old_wal_is_read_without_touching_the_source(tmp_path, db):
    path = tmp_path / "xtask-history.db"
    src = sqlite3.connect(path)
    try:
        src.executescript("""
        pragma journal_mode=wal;
        create table invocations(id,command,status,started_at,cwd,args_json,duration_secs,git_commit);
        insert into invocations values(2,'build','failed',2,'workspace','[]',1.25,'abc');
        create table stage_timings(id,invocation_id,stage_name,duration_secs);
        insert into stage_timings values(3,2,'build',1);
        create table test_results(invocation_id,package,test_name,status,duration_secs,attempt);
        insert into test_results values(2,'lib','read','failed',0.2,1);
        """)
        before = {p: p.read_bytes() for p in tmp_path.glob("xtask*")}
        flow.refresh(db, [path])
        assert all(p.read_bytes() == v for p, v in before.items())
        assert tuple(
            db.execute("select revision,status,seconds from runs").fetchone()
        ) == ("abc", "failed", 1.25)
        assert tuple(
            db.execute(
                "select value,position from metrics where name='test:lib:read:failed'"
            ).fetchone()
        ) == (0.2, 1)
    finally:
        src.close()


def test_devkit_running_rows_are_revisited_and_filtered_tests_excluded(tmp_path, db):
    path = tmp_path / "runs.db"
    src = sqlite3.connect(path)
    src.executescript("""
    create table runs(id integer primary key, project,command,status,pid,boot_id,process_start,
      started_ms,duration_ms,job_id,head,dirty,git_tree,args,toolchain,checkout);
    create table stages(run,position,name,duration_ms);
    create table test_names(id,name);
    create table test_binaries(id,binary);
    create table test_sets(run,tests);
    create table test_results(run,binary,name,status,duration_ms);
    insert into test_binaries values(1,'pkg');
    insert into test_names values(1,'first'),(2,'second'),(3,'third');
    """)
    src.execute(
        "insert into runs values(1,'sinex','test','running',?,null,null,1200,null,null,'rev',null,null,'[]',null,'root')",
        (os.getpid(),),
    )
    src.commit()
    flow.refresh(db, [path])
    assert db.execute("select status from runs").fetchone()[0] == "running"
    src.execute("update runs set status='failed',duration_ms=450")
    src.execute("insert into stages values(1,1,'test',375)")
    src.execute("insert into test_results values(1,1,3,'failed',25)")
    src.execute(
        "insert into test_sets values(1,?)",
        (zstd.compress(bytes([1, 1, 0, 172, 2, 0, 1, 2, 0])),),
    )
    src.commit()
    src.close()
    flow.refresh(db, [path])
    assert tuple(db.execute("select status,seconds,job from runs").fetchone()) == (
        "failed",
        0.45,
        None,
    )
    assert db.execute("select value from metrics").fetchone()[0] == 0.375
    assert [(r["name"], r["duration_ms"]) for r in flow.tests(path, 1)] == [
        ("third", 25),
        ("first", 300),
    ]


def test_gate_bootstrap_and_relative_flight_clocks(tmp_path, db):
    log = tmp_path / "log"
    log.write_text(
        "gate: selected 27 registry units\ngate: restored dependency units\n"
        "  Compiling shared v1 (https://example.test/common)\n"
        "  Finished `dev` profile [unoptimized] target(s) in 1m 2.5s\n"
        "  Checking app v1 (/fixture)\n"
    )
    flow.gate(db, "job", log)
    counts = dict(db.execute("select name,value from metrics"))
    assert counts == {
        "seed registry": 1,
        "registry units selected": 27,
        "bootstrap Compiling git": 1,
        "xtask Checking path": 1,
        "bootstrap": 62.5,
    }
    flight = tmp_path / "perfetto.json"
    flight.write_text(
        json.dumps(
            {
                "traceEvents": [
                    {
                        "ph": "X",
                        "cat": "request",
                        "ts": 30,
                        "dur": 200,
                        "name": "query",
                        "args": {"id": 7, "outcome": "ok", "stages_us": {"read": 22}},
                    }
                ]
            }
        )
    )
    flow.refresh(db, [flight])
    assert tuple(db.execute("select started,seconds from runs").fetchone()) == (
        None,
        0.0002,
    )
    assert (
        db.execute("select value from metrics where name='stage read'").fetchone()[0]
        == 22
    )


def test_observations_reject_different_inputs_and_compare_matching_arms(tmp_path, db):
    path = tmp_path / "observations.jsonl"
    row = {
        "project": "polylogue",
        "revision": "abc",
        "run_id": "a",
        "timestamp": 2,
        "family": "read",
        "input": "16",
        "cache": "hot",
        "metric": "steps",
        "unit": "steps",
        "value": 42,
    }
    write(
        path,
        row,
        {**row, "run_id": "b", "value": 20, "timestamp": 3},
        {**row, "input": "32", "timestamp": 4},
    )
    flow.refresh(db, [path])
    a, b, c = [r[0] for r in db.execute("select id from runs order by started")]
    assert list(flow.compare(db, a, b))[1]["delta"] == -22
    mismatch = list(flow.compare(db, a, c))
    assert len(mismatch) == 1 and mismatch[0]["differences"] == ["input"]


def test_ci_previous_attempts_and_missing_active_time(db, monkeypatch):
    item = {
        "run_attempt": 2,
        "id": 91,
        "name": "suite",
        "created_at": 1,
        "run_started_at": 2,
        "updated_at": 4,
        "conclusion": "success",
        "status": "completed",
        "head_sha": "rev",
        "html_url": "fixture",
    }

    previous = iter([{"status": "in_progress", "conclusion": None}, {}])

    def read(endpoint):
        if endpoint.endswith("/attempts/1"):
            return {**item, "run_attempt": 1, "conclusion": "failure", **next(previous)}
        return {"total_count": 1, "workflow_runs": [item]}

    monkeypatch.setattr(flow, "github", read)
    flow.fetch_ci(db, "org/pkg")
    flow.fetch_ci(db, "org/pkg")
    assert list(
        map(
            tuple,
            db.execute("select attempt,status,seconds from runs order by attempt"),
        )
    ) == [(1, "failure", None), (2, "success", None)]


def test_bad_row_cannot_leave_half_a_run(tmp_path, db):
    path = tmp_path / "observations.jsonl"
    write(
        path,
        {
            "project": "pkg",
            "timestamp": 4,
            "run_id": "r",
            "family": "read",
            "metric": "x",
            "cache": "hot",
            "input": "a",
            "revision": "rev",
        },
    )
    flow.refresh(db, [path])
    assert db.execute("select count(*) from runs").fetchone()[0] == 0
    assert tuple(db.execute("select position,error from gaps").fetchone()) == (
        0,
        "KeyError",
    )


def test_capture_deltas_do_not_cross_process_restarts(tmp_path, db):
    path = tmp_path / "windows.jsonl"
    first = {
        "timestamp": 10,
        "pid": 1,
        "uptime": 8,
        "revision": "a",
        "caught_up": False,
        "process": {"read_bytes": 104},
    }
    write(
        path,
        first,
        {**first, "timestamp": 12, "uptime": 10, "process": {"read_bytes": 164}},
        {**first, "timestamp": 16, "pid": 2, "uptime": 1},
    )
    flow.refresh(db, [path])
    a, b, c = [r[0] for r in db.execute("select id from runs order by started")]
    assert list(flow.compare(db, a, b))[1]["delta"] == 60
    assert list(flow.compare(db, a, c))[0]["differences"] == ["process or clock"]


def test_ci_job_intervals_are_attempt_specific(db, monkeypatch):
    flow.put(
        db,
        "ci:sample:20:2",
        "ci",
        "sample",
        "test",
        "success",
        "https://github.com/example/sample/actions/runs/20",
        attempt=2,
    )

    def fetch(url):
        assert "/runs/20/attempts/2/jobs?" in url
        return {
            "total_count": 1,
            "jobs": [
                {
                    "id": 7,
                    "name": "test",
                    "conclusion": "success",
                    "started_at": 10,
                    "completed_at": 17,
                    "steps": [
                        {
                            "number": 1,
                            "name": "build",
                            "started_at": 11,
                            "completed_at": 16,
                            "conclusion": "success",
                        }
                    ],
                }
            ],
        }

    monkeypatch.setattr(flow, "github", fetch)
    flow.ci_steps(db, "ci:sample:20:2")
    assert dict(db.execute("select name,value from metrics")) == {
        "job test [success]": 7,
        "job test / 1 build [success]": 5,
    }
