"""Imports are over synthetic native records. A shared ID links nested work."""

import json
import os
import sqlite3

import pytest
from agentctl import devloop as flow
from agentctl import devloop_ci as ci_import
from agentctl import devloop_sources as readers
from agentctl import devloop_store as store
from compression import zstd


@pytest.fixture
def db(tmp_path):
    con = sqlite3.connect(tmp_path / "index.sqlite")
    con.row_factory = sqlite3.Row
    con.executescript(store.SCHEMA)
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
    readers.refresh(db, [events])
    assert db.execute("select status from runs").fetchone()[0] is None
    with events.open("a") as f:
        f.write("\n")
    write(
        events,
        {**start, "attempt": 2, "emitted_at": 60},
        {**end, "attempt": 2, "emitted_at": 66, "outcome": "success"},
    )
    readers.refresh(db, [events])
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
    readers.refresh(db, [events, archive])
    readers.refresh(db, [events, archive])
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
    readers.refresh(db, [path])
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
    readers.refresh(db, [path])
    assert tuple(db.execute("select status,seconds,job from runs").fetchone()) == (
        "failed",
        0.45,
        None,
    )
    assert db.execute("select value from metrics").fetchone()[0] == 0.375
    assert [(r["name"], r["duration_ms"]) for r in readers.tests(path, 1)] == [
        ("third", 25),
        ("first", 300),
    ]


def test_gate_distinguishes_restoring_dependencies_from_publishing_them(tmp_path, db):
    log = tmp_path / "log"
    log.write_text(
        "gate: dependencies restored 908 units\ngate: dependencies saved 910 units\n"
    )
    readers.gate(db, "warm", log)
    log.write_text(
        "gate: dependencies cold: nothing saved for this development shell\n"
        "gate: dependencies saved 908 units\n"
    )
    readers.gate(db, "cold", log)
    assert sorted(
        tuple(r) for r in db.execute("select run,name,value from metrics")
    ) == [
        ("cold", "dependency units saved", 908),
        ("cold", "seed cold", 1),
        ("warm", "dependency units restored", 908),
        ("warm", "dependency units saved", 910),
        ("warm", "seed dependencies", 1),
    ]


def test_gate_bootstrap_and_relative_flight_clocks(tmp_path, db):
    log = tmp_path / "log"
    log.write_text(
        "gate: selected 27 registry units\ngate: restored dependency units\n"
        "  Compiling shared v1 (https://example.test/common)\n"
        "  Finished `dev` profile [unoptimized] target(s) in 1m 2.5s\n"
        "  Checking app v1 (/fixture)\n"
    )
    readers.gate(db, "job", log)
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
    readers.refresh(db, [flight])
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
    readers.refresh(db, [path])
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

    monkeypatch.setattr(ci_import, "github", read)
    ci_import.fetch_ci(db, "org/pkg")
    ci_import.fetch_ci(db, "org/pkg")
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
    readers.refresh(db, [path])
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
    readers.refresh(db, [path])
    a, b, c = [r[0] for r in db.execute("select id from runs order by started")]
    assert list(flow.compare(db, a, b))[1]["delta"] == 60
    assert list(flow.compare(db, a, c))[0]["differences"] == ["process or clock"]


def test_ci_job_intervals_are_attempt_specific(db, monkeypatch):
    store.put(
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

    monkeypatch.setattr(ci_import, "github", fetch)
    ci_import.ci_steps(db, "ci:sample:20:2")
    assert dict(db.execute("select name,value from metrics")) == {
        "job test [success]": 7,
        "job test / 1 build [success]": 5,
    }


def test_machine_navigation_and_errors(db, tmp_path, monkeypatch, capsys):
    import sys

    def request(*args):
        monkeypatch.setattr(
            sys,
            "argv",
            ["devloop", "--agent", "--db", str(tmp_path / "index.sqlite"), *args],
        )
        status = flow.agent_main()
        captured = capsys.readouterr()
        assert not captured.err
        result = json.loads(captured.out)
        assert result["ok"] == (status == 0)
        return result

    store.put(
        db,
        "job:j:1",
        "agent",
        "demo",
        "gate",
        "success",
        "root",
        task=7,
        job="j",
        seconds=10,
        started=10,
        attempt=1,
        context={"host_stall_usec": {"cpu": 8}},
    )
    store.put(
        db,
        "devkit:1",
        "devkit",
        "demo",
        "check",
        "passed",
        "db",
        job="j",
        started=11,
        seconds=7,
    )
    store.metric(db, "devkit:1", "test build", 5)
    store.metric(db, "job:j:1", "exclusion_seconds", 1)
    db.commit()
    assert request("history", "--task", "7")["rows"][0]["id"] == "job:j:1"
    result = request("profile", "--task", "7")["rows"][0]
    assert result["nested"][0]["phase_seconds"] == {"test build": 5}
    assert result["phase_seconds"]["exclusion_seconds"] == 1
    assert "profile devkit:1" in result["next"][0]
    assert request("profile", "--task", "oops")["error"]["kind"] == "ValueError"
    assert not request("profile", "devkit:99")["ok"]
    assert not request("query", "drop table runs")["ok"]
    assert request(
        "query", "select value from json_each(json_array(" + ",".join(["0"] * 31) + "))"
    )["truncated"]


def test_repeats_and_chronological_eta_exclude_concurrent_runs(db):
    from agentctl import devloop_analysis as a

    for i, (start, duration) in enumerate(
        [(1, 30), (10, 4), (20, 8), (31, 12), (50, 11), (70, 100)]
    ):
        ident = f"xtask:{i}"
        store.put(
            db,
            ident,
            "xtask",
            "demo",
            "check",
            "success",
            "fixture",
            context={"tree_fingerprint": "tree", "scope_key": "lib"},
            seconds=duration,
            started=start,
        )
        db.execute(
            "insert into eta_samples values(?,?,?,?,?)",
            (ident, i, "compile", duration / 2, start + duration),
        )
    store.put(
        db,
        "xtask:other",
        "xtask",
        "demo",
        "check",
        "success",
        "fixture",
        context={"tree_fingerprint": "tree", "scope_key": "other"},
        started=60,
        seconds=1,
    )
    target = db.execute("select * from history where id='xtask:5'").fetchone()
    a.diagnostic(db, "xtask:4", "warning", "old", "pkg", "lib.rs", 1, "before")
    a.diagnostic(db, "xtask:5", "error", "new", "pkg", "lib.rs", 2, "after")
    eta = a.analysis(db, target, "eta")
    assert eta["legacy_eta_samples"] == 5
    assert eta["phases"]["compile"]["median_s"] == 5.5
    assert eta["duration"]["backtest_n"] == 2
    assert (
        a.estimate([(1, 100, 99), (2, 3, 1), (4, 5, 3), (6, 7, 9)])["backtest_n"] == 0
    )
    trend = a.analysis(db, target, "trend")
    assert trend["diagnostics"]["added"]["examples"][0]["code"] == "new"
    assert trend["diagnostics"]["absent"]["n"] == 1
    assert trend["deltas"][0]["above_p90"]
    cost = a.cost(db, "demo")
    assert cost["repeat_count"] == 4
    assert cost["potential_avoided_run_seconds"] == [0, 131]


def test_pressure_requires_exact_unit_and_automatic_relief(monkeypatch):
    from types import SimpleNamespace

    from agentctl import stop_evidence as stops

    result = SimpleNamespace(
        stdout="pressure memory=12\n  stopped unit.service 12 MiB\n", returncode=0
    )
    monkeypatch.setattr(stops.subprocess, "run", lambda *a, **kw: result)
    assert stops.pressure_stop({"unit": "unit.service", "exit_code": 137}, 100)
    assert not stops.pressure_stop({"unit": "unit", "exit_code": 137}, 100)
    result.stdout = result.stdout.replace("pressure memory=12", "manual")
    assert not stops.pressure_stop({"unit": "unit.service", "exit_code": 137}, 100)


def test_unknown_isolation_keeps_earlier_baseline_without_known_mismatches(db):
    from agentctl import devloop_analysis as a

    for i, role in enumerate([None, "independent", "yields", "yields"]):
        store.put(
            db,
            f"job:j{i}:1",
            "agent",
            "demo",
            "gate",
            "success",
            "fixture",
            seconds=3,
            started=i * 10,
            pool="gate",
            context={"measurement_role": role},
        )
    row = db.execute("select * from history where id='job:j3:1'").fetchone()
    for verb in ("trend", "eta"):
        result = a.analysis(db, row, verb)
        assert result["n"] == 2
        assert result["unknown_isolation_samples"] == 1
        assert "isolation_unknown" in result["flags"]
        assert result["next"][0] == "agentctl devloop profile job:j3:1"


def test_devkit_cargo_and_selection_evidence_is_separate_from_cache(db):
    from agentctl import devloop_analysis as a

    src = sqlite3.connect(":memory:")
    src.row_factory = sqlite3.Row
    src.executescript("""
      create table builds(run,position,stage,fresh,rebuilt);
      insert into builds values(1,0,'test build',8,'[["demo","lib","lib",true]]');
      create table selections(run,position,plan);
      insert into selections values(1,0,'{"base":"abc","files":["src/lib.rs"]}');
      create table progress(run,stage,started_ms);
      insert into progress values(1,'test listing',1200);
    """)
    store.put(
        db, "devkit:1", "devkit", "demo", "test", "interrupted", "fixture", context={}
    )
    a.devkit_details(db, src, {"builds", "selections", "progress"}, 1, "devkit:1")
    src.close()
    profile = a.profile(db, db.execute("select * from history").fetchone())
    assert profile["builds"][0]["fresh"] == 8
    assert profile["builds"][0]["rebuilt"] == 1
    assert profile["selections"][0]["changed_files"] == 1
    assert profile["progress"][0]["stage"] == "test listing"
    assert "cargo_freshness_unknown" not in profile["flags"]


def test_all_checkouts_and_exact_links_hide_paths_and_preserve_missing_evidence(
    db, tmp_path, monkeypatch, capsys
):
    import sys

    from agentctl import devloop_analysis as a

    # Previously indexed verification runs retain their original job links.
    for run, job, checkout in (
        ("old", "j", "/private/old"),
        ("missing", "unresolved", None),
    ):
        store.put(
            db,
            "verify:" + run,
            "verify",
            "polylogue",
            "quick",
            "passed",
            "fixture",
            job=job,
            context={"checkout": checkout},
        )
    db.commit()
    events = tmp_path / "events.jsonl"
    write(
        events,
        {
            "kind": "declared-operation",
            "project": "polylogue",
            "job_id": "j",
            "phase": "cancelled",
            "completed_at": 5,
        },
    )
    archive = tmp_path / "archive" / "polylogue" / "2026-09.sqlite"
    archive.parent.mkdir(parents=True)
    src = sqlite3.connect(archive)
    src.executescript(
        "create table members(job_id,path,data);insert into members values ('j','one','secret'),('j','two','private');"
    )
    src.commit()
    src.close()
    original = archive.read_bytes()
    for _ in range(2):
        readers.refresh(db, [events, archive])
    assert archive.read_bytes() == original
    assert db.execute("select count(*) from archive_jobs").fetchone()[0] == 1
    for i, project in enumerate(("polylogue", "polylogue", "sinex")):
        store.put(
            db,
            f"devkit:{i}",
            "devkit",
            project,
            "test",
            "passed",
            "fixture",
            context={"checkout": f"/private/path{i}"},
            job="retry" if i == 0 else None,
        )
    for n in (1, 2):
        store.put(
            db,
            f"job:retry:{n}",
            "agent",
            "polylogue",
            "test",
            "success",
            "fixture",
            attempt=n,
            job="retry",
        )
    db.commit()

    def request(*args):
        monkeypatch.setattr(
            sys,
            "argv",
            ["devloop", "--agent", "--db", str(tmp_path / "index.sqlite"), *args],
        )
        status = flow.agent_main()
        captured = capsys.readouterr()
        assert "/private/" not in captured.out
        return status, json.loads(captured.out)

    totals = request("inventory")[1]["rows"][0]["totals"]
    assert totals["runs"] == 5
    assert (
        totals["terminal_only"]
        == totals["job_unresolved"]
        == totals["multiple_attempts"]
        == 1
    )
    assert totals["no_job_reference"] == 2
    group = request("inventory", "--source", "devkit", "--project", "polylogue")[1][
        "rows"
    ][0]["groups"][0]
    assert group["runs"] == group["checkouts"] == 2
    old = request("history", "--checkout", a.checkout_id("/private/old"))[1]["rows"]
    assert [r["id"] for r in old] == ["verify:old"]
    assert len(request("history", "--job", "retry")[1]["rows"]) == 3
    assert request("profile", "--job", "retry")[0] == 2
    profile = request("profile", "--job", "j")[1]["rows"][0]
    assert "terminal_event_only" in profile["flags"]
    assert profile["nested"][0]["id"] == "verify:old"
    assert profile["attempt"] is None
    write(
        events,
        {
            "kind": "queue-task",
            "project": "polylogue",
            "job_id": "j",
            "phase": "started",
            "emitted_at": 3,
            "operation": "check",
        },
    )
    readers.refresh(db, [events])
    assert [
        r[0] for r in db.execute("select id from runs where job='j' and source='agent'")
    ] == ["job:j:1"]


def test_readers_see_committed_index_during_refresh(tmp_path, db):
    assert db.execute("pragma journal_mode").fetchone()[0] == "wal"
    db.execute("begin immediate")
    store.put(db, "verify:test", "verify", "polylogue", "quick", "passed", "fixture")
    reader = store.readonly(tmp_path / "index.sqlite")
    try:
        assert reader.execute("select count(*) from runs").fetchone()[0] == 0
        db.commit()
        assert reader.execute("select count(*) from runs").fetchone()[0] == 1
    finally:
        reader.close()


def test_profile_imports_a_job_that_just_finished(tmp_path, monkeypatch, capsys):
    def profile(*options):
        monkeypatch.setattr(
            "sys.argv", ["devloop", "--agent", *options, "profile", "--task", "7"]
        )
        flow.agent_main()
        return json.loads(capsys.readouterr().out)

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    index = tmp_path / "devloop/history.sqlite"
    other = tmp_path / "other.sqlite"
    index.parent.mkdir()
    for path in (index, other):
        with sqlite3.connect(path) as con:
            con.executescript(store.SCHEMA)
    assert profile()["error"]["kind"] == "UnknownRun"
    events = tmp_path / "agentctl/events.jsonl"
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
    }
    write(events, start)
    assert profile("--db", str(index))["error"]["kind"] == "UnknownRun"
    assert profile()["rows"][0]["status"] is None
    write(
        events, {**start, "phase": "finished", "outcome": "success", "emitted_at": 54}
    )
    # Indexed while it ran, so the row exists but holds no result yet.
    assert profile()["rows"][0]["status"] == "success"
    # An index named by the caller is never written to.
    assert profile("--db", str(other))["error"]["kind"] == "UnknownRun"


def test_profile_names_the_phases_over_their_usual_time(db):
    from agentctl import devloop_analysis as analysis

    def run(number, build, test):
        ident = f"devkit:{number}"
        store.put(
            db, ident, "devkit", "sinex", "test", "passed", "", started=number * 1000,
            seconds=build + test, context={"args": "same"},
        )  # fmt: skip
        for name, value in (("test build", build), ("test", test)):
            store.metric(db, ident, name, value, "s")
        return db.execute("select * from history where id=?", (ident,)).fetchone()

    for number in range(1, 5):
        early = run(number, 10, 20)
    assert analysis.profile(db, early)["over_usual"] is None
    run(5, 10, 20)
    run(6, 10, 20)
    late = run(7, 90, 20)
    analysis.diagnostic(db, "devkit:7", "error", "E1", "pkg", "lib.rs", 1, "broken")
    data = analysis.profile(db, late)
    assert "broken" in json.dumps(data)
    found = data["over_usual"]
    assert found["n"] == 6
    assert {"phase": "test build", "seconds": 90, "usual_s": 10, "above_p90": True} in (
        found["phases"]
    )
    assert "test" not in {row["phase"] for row in found["phases"]}


def test_public_command_reads_inline_and_hands_heavy_verbs_to_a_job(
    tmp_path, monkeypatch, capsys
):
    from agentctl import cli

    # Without an agentctl config: evidence is readable when that is broken.
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    index = tmp_path / "devloop/history.sqlite"
    index.parent.mkdir()
    with sqlite3.connect(index) as con:
        con.executescript(store.SCHEMA)
        store.put(
            con, "devkit:1", "devkit", "sinex", "test", "passed", "",
            started=1, seconds=2,
        )  # fmt: skip
        store.metric(con, "devkit:1", "entry_wait_seconds", 1636, "s")

    def call(*words):
        status = cli.main(["devloop", *words])
        return status, capsys.readouterr().out

    status, text = call("history", "--limit", "5", "--json")
    assert status == 0
    rows = json.loads(text)["rows"]
    assert [(row["id"], row["entry_wait_s"]) for row in rows] == [("devkit:1", 1636)]
    for option in (["--limit", "31"], ["--unknown"]):
        status, text = call("history", *option)
        assert (
            status == 2
            and json.loads(text)["next"] == "agentctl devloop history --help"
        )
    status, text = call("profile", "devkit:9")
    assert status == 2
    assert json.loads(text)["next"] == "agentctl devloop history --limit 5"
    status, text = call("refresh")
    assert status == 2
    assert json.loads(text)["next"].endswith("sinnix devloop --wait -- refresh")
    for words in ((), ("--help",), ("profile", "--help")):
        status, text = call(*words)
        assert status == 0 and text.startswith("usage: agentctl devloop")


def test_devkit_finish_between_snapshot_and_process_exit(tmp_path, db, monkeypatch):
    path = tmp_path / "runs.db"
    with sqlite3.connect(path) as src:
        src.executescript("""
        pragma journal_mode=wal;
        create table runs(id integer primary key, project,command,status,pid,boot_id,process_start,
          started_ms,duration_ms,job_id,head);
        create table stages(run,position,name,duration_ms);
        insert into runs values(1,'demo','check','running',12345678,null,null,1200,null,null,'rev');
        insert into runs values(2,'demo','check','running',12345679,null,null,1200,null,null,'rev');
        """)
        read = readers.Path.read_text

        def finish_before_exit(file, *args, **kwargs):
            if str(file) == "/proc/12345678/stat":
                src.execute(
                    "update runs set status='passed',duration_ms=450 where id=1"
                )
                src.execute("insert into stages values(1,1,'test',375)")
                src.commit()
                raise FileNotFoundError
            if str(file) == "/proc/12345679/stat":
                raise FileNotFoundError
            return read(file, *args, **kwargs)

        monkeypatch.setattr(readers.Path, "read_text", finish_before_exit)
        readers.refresh(db, [path])
        readers.refresh(db, [path])
    src.close()
    assert dict(db.execute("select id,status from runs")) == {
        "devkit:1": "passed",
        "devkit:2": "interrupted",
    }
    assert db.execute("select value from metrics").fetchone()[0] == 0.375
