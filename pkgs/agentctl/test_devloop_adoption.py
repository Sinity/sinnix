"""Evidence use from synthetic receipts and transcripts. Unknown is never no."""

import json
import os
import sqlite3
from datetime import UTC, datetime

import pytest
from agentctl import devloop as flow
from agentctl import devloop_adoption as use
from agentctl import devloop_sources as readers
from agentctl import devloop_store as store
from agentctl import pressure

NOW = 1_000_000.0


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s")
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("DEVKIT_JOB_ID", raising=False)
    return tmp_path


@pytest.fixture
def db(tmp_path):
    con = sqlite3.connect(tmp_path / "index.sqlite")
    con.row_factory = sqlite3.Row
    con.executescript(store.SCHEMA)
    yield con
    con.close()


def job(db, name, started, status, session="s", project="sinex", seconds=10, tree=None):
    task = int(name[1:])
    store.put(
        db,
        f"job:{name}:1",
        "agent",
        project,
        "focused",
        status,
        "x",
        started=NOW + started,
        seconds=seconds,
        job=name,
        attempt=1,
        task=task,
        session=session,
    )
    if tree:
        store.put(
            db,
            f"devkit:{task}",
            "devkit",
            project,
            "test",
            "passed" if status == "success" else "failed",
            "x",
            started=NOW + started,
            seconds=seconds - 1,
            job=name,
            context={"git_tree": tree, "dirty": "", "toolchain": "r", "args": "[]"},
        )


def covered(db, session="s", through=NOW + 90_000):
    db.execute(
        "insert into transcripts values(?,?,'claude',0,?)", (session, session, through)
    )


def read(db, at, session="s", tool="why", **target):
    db.execute(
        "insert into reads values(?,?,?,?,null,'transcript',null,?,?,?,null,null)",
        (
            f"call:{at}:{tool}",
            NOW + at,
            session,
            tool,
            target.get("run"),
            target.get("job"),
            target.get("task"),
        ),
    )


def rows(db, now=NOW + 90_000, **options):
    return {r["job"]: r for r in use.facts(db, NOW, NOW + 80_000, now=now, **options)}


@pytest.mark.parametrize(
    "command,expected",
    [
        ("agentctl devloop profile --task 7", [("devloop", "profile", {"task": 7})]),
        (
            "cd /x && timeout 60 direnv exec . cargo xtask why 12 | head",
            [("why", None, {"run": "devkit:12"})],
        ),
        (
            "cargo xtask history failures 12",
            [("history", "failures", {"run": "devkit:12"})],
        ),
        (
            'T="$(x path)/devloop.py"; python3 "$T" trend devkit:4',
            [("devloop", "trend", {"run": "devkit:4"})],
        ),
        (
            "agentctl job start sinnix devloop --wait -- history --job a-b",
            [("devloop", "history", {"job": "a-b"})],
        ),
        (
            "agentctl job logs 7 --job-id a-b",
            [("log", None, {"task": 7, "job": "a-b"})],
        ),
        ("cargo xtask why $RUN", [("why", None, {})]),
        # Mentions, help, imports and this report are not reads.
        ("rg 'agentctl devloop profile|xtask why 3' docs", []),
        ("cat > x <<'E'\nagentctl devloop profile --task 7\nE\nls", []),
        ("agentctl devloop profile --help", []),
        ("agentctl devloop refresh", []),
        ("agentctl devloop adoption --since 2d", []),
        ("sed -n 1,9p pkgs/agentctl/agentctl/devloop.py", []),
    ],
)
def test_calls(command, expected):
    found = [
        (
            c["tool"],
            c["verb"],
            {k: v for k, v in c.items() if k not in ("tool", "verb", "surface")},
        )
        for c in use.calls(command)
    ]
    assert found == expected


ANSWER = """job 7 sinex:focused failed exit 1
  job log: agentctl job logs 7 --job-id j7 --attempt 1
  error[E0308]: mismatched types
  recorded as run 12; details: direnv exec . cargo xtask why 12
verdict failed, first failure error[E0308]: mismatched types, queue 0.1s
  job log: agentctl job logs 8 --job-id j8 --attempt 2
verdict success, queue 0.0s, waited 0.1s
next (unusually slow; phases, cache, overlap): agentctl devloop profile --task 8
"""


def test_answers_separate_the_cause_from_the_hint():
    first, second = use.answers(ANSWER)
    assert (first["job"], first["diagnostic"], first["hint"]) == ("j7", True, "why")
    assert (second["job"], second["attempt"], second["hint"]) == ("j8", 2, "profile")
    assert second["diagnostic"] is None
    only_pointer = ANSWER.replace("  error[E0308]: mismatched types\n", "")
    assert next(iter(use.answers(only_pointer)))["diagnostic"] is False
    assert not list(use.answers("job log: agentctl job logs 7 --job-id j7 --attempt 1"))


def stamp(at):
    return datetime.fromtimestamp(NOW + at, UTC).isoformat()


def claude(kind, at, *content):
    return {
        "type": kind,
        "sessionId": "s",
        "timestamp": stamp(at),
        "message": {"content": list(content)},
    }


def bash(ident, command):
    return {
        "type": "tool_use",
        "id": ident,
        "name": "Bash",
        "input": {"command": command},
    }


def save(path, *records, mode="w"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode) as f:
        for r in records:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")


def test_transcripts_import_once_and_keep_no_text(state, db):
    path = state / "claude/projects/p/s.jsonl"
    save(
        path,
        claude(
            "user",
            0,
            {"type": "text", "text": "please try agentctl devloop secret-word"},
        ),
        claude("assistant", 1, bash("a", "cargo xtask why 12 # secret-word")),
        claude(
            "user", 2, {"type": "tool_result", "tool_use_id": "b", "content": ANSWER}
        ),
    )
    # A fork repeats the call under another session, later.
    fork = claude("assistant", 5, bash("a", "cargo xtask why 12 # secret-word"))
    save(state / "claude/projects/p/z.jsonl", {**fork, "sessionId": "fork"})
    assert use.sessions(db, 40_000) == 2
    assert [tuple(r) for r in db.execute("select session,tool,run from reads")] == [
        ("s", "why", "devkit:12")
    ]
    assert db.execute("select count(*) from answers").fetchone()[0] == 2
    assert db.execute("select at from prompts where session='s'").fetchone()[0] == NOW
    save(
        path,
        claude("assistant", 9, bash("c", "agentctl devloop trend --task 7")),
        mode="a",
    )
    use.sessions(db, 40_000)
    use.sessions(db, 40_000)
    assert db.execute("select count(*) from reads").fetchone()[0] == 2
    assert "secret-word" not in "\n".join(db.iterdump())


def test_codex_commands_inside_scripts(state, db):
    session = "01a2b58b-c9bb-7053-8595-288ee77dcb85"
    path = (
        state / f"codex/sessions/2026/12/27/rollout-2026-12-27T04-29-26-{session}.jsonl"
    )

    def item(at, **payload):
        return {
            "timestamp": stamp(at),
            "type": "response_item",
            "payload": payload,
        }

    script = 'await tools.exec_command({cmd:"cd /x\\ncargo xtask why 12"})'
    helper = "await run(`agentctl devloop profile --task 7`)"
    save(
        path,
        item(
            0,
            type="message",
            role="user",
            content=[
                {
                    "type": "input_text",
                    "text": "# AGENTS.md instructions: cargo xtask why",
                }
            ],
        ),
        item(1, type="custom_tool_call", call_id="a", name="exec", input=script),
        item(2, type="custom_tool_call", call_id="b", name="exec", input=helper),
        item(
            3,
            type="custom_tool_call_output",
            call_id="a",
            output=json.dumps({"output": ANSWER}),
        ),
    )
    use.sessions(db, 40_000)
    got = {tuple(r) for r in db.execute("select session,tool,run,task from reads")}
    assert got == {(session, "why", "devkit:12", None), (session, "devloop", None, 7)}
    assert db.execute("select count(*) from answers").fetchone()[0] == 2
    # Standing instructions reach every session and prompt none in particular.
    assert not db.execute("select * from prompts").fetchall()


def test_oversized_record_is_skipped_in_pieces(state, db, monkeypatch):
    monkeypatch.setattr(use, "MAX_RECORD", 400)
    path = state / "claude/projects/p/s.jsonl"
    save(
        path,
        claude("user", 0, {"type": "text", "text": "devloop" + "x" * 2000}),
        claude("assistant", 1, bash("a", "cargo xtask why 12")),
    )
    use.sessions(db, 40_000)
    assert db.execute("select count(*) from reads").fetchone()[0] == 1
    assert "oversized" in db.execute("select error from gaps").fetchone()[0]
    offset = db.execute("select offset from sources").fetchone()[0]
    assert offset == path.stat().st_size


def test_use_is_no_only_where_the_session_was_seen(db):
    for number, session in (
        (1, "s"),
        (2, "s"),
        (3, None),
        (4, "unseen"),
        (5, "s"),
        (6, "s"),
        (7, "s"),
    ):
        job(db, f"j{number}", number * 5000, "failed", session, tree="t")
    covered(db)
    read(db, 5020, run="devkit:1")
    read(db, 10_020, tool="log", task=2)
    job(db, "j9", 35_490, "failed", tree="t")
    read(db, 25_020, session="other", run="devkit:5")
    read(db, 35_020)
    job(db, "j8", 35_500, "failed", tree="t")
    read(db, 35_600)
    found = rows(db)
    assert {k: v["use"] for k, v in found.items()} == {
        "j1": "read",
        "j2": "log_only",
        "j3": "unknown",
        "j4": "unknown",
        "j5": "none",
        "j6": "none",
        "j7": "untargeted",
        "j8": "untargeted",
        # Its session failed again before the next read that names no run.
        "j9": "none",
    }
    assert found["j5"]["queries"][0]["same_session"] is False
    assert rows(db, now=NOW + 35_100)["j6"]["use"] == "none"
    assert rows(db, now=NOW + 33_000)["j6"]["use"] == "open"


def test_origin_prefers_a_prompt_over_a_hint(db):
    job(db, "j1", 0, "failed", tree="t")
    covered(db)
    read(db, 60, run="devkit:1")
    assert rows(db)["j1"]["origin"] == "unprompted"
    db.execute(
        "insert into answers values('b',?,'s','j1',1,1,'failed',1,'history','transcript')",
        (NOW + 20,),
    )
    assert rows(db)["j1"]["origin"] == "other_action"
    db.execute("delete from answers")
    db.execute(
        "insert into answers values('a',?,'s','j1',1,1,'failed',1,'why','transcript')",
        (NOW + 30,),
    )
    assert rows(db)["j1"]["origin"] == "hinted"
    assert rows(db)["j1"]["inline"] == {
        "diagnostic": True,
        "hint": "why",
        "evidence": "transcript",
        "at": NOW + 30,
    }
    db.execute("insert into prompts values('s',?)", (NOW + 90,))
    assert rows(db)["j1"]["origin"] == "hinted"
    db.execute("update prompts set at=?", (NOW,))
    assert rows(db)["j1"]["origin"] == "prompted"


def test_only_the_same_attempt_and_session_can_explain_a_failure(db):
    job(db, "j1", 0, "failed")
    job(db, "j2", 0, "failed", session=None)
    covered(db)
    answer = {
        "kind": "answer",
        "at": NOW + 20,
        "session": "s",
        "job": "j1",
        "task": 1,
        "attempt": 1,
        "outcome": "failed",
        "diagnostic": True,
        "hint": "why",
    }
    for change in (
        {"attempt": 2},
        {"task": 3},
        {"session": "other"},
        {"at": NOW + 4000},
        {"job": "j2", "task": 2},
    ):
        use.ingest_receipt(db, {**answer, **change})
    assert all(r["inline"]["evidence"] is None for r in rows(db).values())
    use.ingest_receipt(db, {**answer, "diagnostic": None})
    assert rows(db)["j1"]["inline"]["diagnostic"] is None
    use.ingest_receipt(db, {**answer, "diagnostic": False})
    assert rows(db)["j1"]["inline"]["diagnostic"] is False


def test_retry_compares_the_whole_input(db):
    job(db, "j1", 0, "success", tree="t")
    job(db, "j2", 100, "failed", tree="t")
    job(db, "j3", 200, "failed", tree="t")
    job(db, "j4", 300, "success", tree="u")
    job(db, "j5", 400, "failed")
    covered(db)
    found = rows(db)
    assert found["j2"]["repeat_of"] == "devkit:1"
    assert (found["j2"]["retry"]["id"], found["j2"]["retry"]["input"]) == (
        "job:j3:1",
        "same",
    )
    assert (found["j3"]["retry"]["source"], found["j3"]["retry"]["scope"]) == (
        "changed",
        "same",
    )
    assert found["j5"]["input"] is None and found["j5"]["retry"] is None
    summary = use.failures(list(found.values()))
    assert summary["retried"]["unchanged_input"] == {"failed": 1}
    assert use.reuse(db, NOW, NOW + 500, ["sinex"])["sinex"]["repeats"]["n"] == 2


def test_only_an_unusually_slow_success_is_eligible(db):
    for n in range(1, 7):
        job(db, f"j{n}", n * 1000, "success", seconds=100)
    job(db, "j8", 9000, "success", seconds=400)
    job(db, "j9", 10_000, "cancelled")
    assert {k: v["trigger"] for k, v in rows(db).items()} == {"j8": "slow"}


def test_inline_reads_leave_typed_receipts(state, db, capsys):
    index = state / "state/devloop/history.sqlite"
    index.parent.mkdir(parents=True)
    with sqlite3.connect(index) as con:
        con.executescript(store.SCHEMA)
        job(con, "j7", 0, "failed")
    assert flow.public_main(["profile", "--task", "7"]) == 0
    assert flow.public_main(["profile", "--job", "typed-secret"]) == 2
    assert flow.public_main(["query", "select 'typed-secret'"]) == 0
    assert flow.public_main(["adoption", "--since", "1970-01-01T00:00Z"]) == 0
    flow.public_main(["profile", "--help"])
    flow.public_main(["typed-secret"])
    capsys.readouterr()
    text = use.receipts_path().read_text()
    assert "typed-secret" not in text
    got = [json.loads(line) for line in text.splitlines()]
    assert [(r["verb"], r["ok"], r.get("task")) for r in got] == [
        ("profile", True, 7),
        ("profile", False, None),
        ("query", True, None),
    ]
    assert got[1]["error"] == "UnknownRun"
    assert os.stat(use.receipts_path()).st_mode & 0o77 == 0
    readers.refresh(db, [use.receipts_path()])
    assert db.execute("select count(*) from reads where session='s'").fetchone()[0] == 3


def test_a_finished_wait_records_what_it_returned(state, capsys):
    view = {
        "job_id": "j7",
        "task_id": 7,
        "attempt": 1,
        "terminal": True,
        "phase": "failed",
        "outcome": {"outcome": "failed", "duration_seconds": 3},
    }
    pressure.WaitReport(None).finish(
        view, ["error: private detail", "recorded as run 4; details: cargo xtask why 4"]
    )
    pressure.WaitReport(None).finish(
        {**view, "terminal": False, "wait_timed_out": True}
    )
    [row] = map(json.loads, use.receipts_path().read_text().splitlines())
    assert (row["diagnostic"], row["hint"], row["outcome"]) == (True, "why", "failed")
    assert "private" not in json.dumps(row)


def test_an_unwritable_state_directory_changes_nothing(state, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", "/dev/null/x")
    use.receipt(kind="read")


def test_receipt_and_transcript_of_one_call_are_one_query(db):
    job(db, "j7", 0, "failed")
    covered(db)
    read(db, 60, tool="devloop", task=7)
    db.execute("update reads set verb='profile'")
    use.ingest_receipt(
        db,
        {
            "kind": "read",
            "at": NOW + 61,
            "session": "s",
            "verb": "profile",
            "ok": True,
            "task": 7,
        },
    )
    [query] = rows(db)["j7"]["queries"]
    assert (query["surface"], query["ok"]) == ("inline", True)


def test_a_log_step_is_counted_apart_from_the_answer(db):
    for number in (1, 2, 3):
        job(db, f"j{number}", number * 5000, "failed", tree="t")
        read(db, number * 5000 + 20, tool="log", task=number)
    covered(db)
    for number, hint in ((2, "why"), (3, "wait")):
        use.ingest_receipt(
            db,
            {
                "kind": "step",
                "at": NOW + number * 5000 + 21,
                "session": "s",
                "job": f"j{number}",
                "attempt": 1,
                "hint": hint,
            },
        )
    read(db, 10_030, run="devkit:2")
    found = rows(db)
    # Before the first recorded step nobody could have been shown one.
    assert found["j1"]["log_step"]["shown"] is None
    assert found["j2"]["log_step"]["hint"] == "why"
    assert (found["j2"]["use"], found["j2"]["origin"]) == ("read", "hinted")
    assert found["j2"]["inline"]["hint"] is None
    summary = use.failures(list(found.values()))
    assert (summary["log_step_shown"]["n"], summary["log_step_shown"]["of"]) == (2, 2)
    assert summary["followed_log_step"]["n"] == 1


def test_a_young_job_adds_no_share_even_when_already_read(db):
    for number in range(1, 5):
        job(db, f"j{number}", number * 1000, "failed", tree="t")
    covered(db)
    read(db, 4020, run="devkit:4")
    # At this moment three windows have passed and the read one is still open.
    summary = use.failures(list(rows(db, now=NOW + 6700, horizon=3600).values()))
    assert summary["window"] == {"complete": 3, "open": 1}
    assert (summary["read_evidence"]["n"], summary["read_evidence"]["of"]) == (0, 3)
    assert summary["early_reads"]["n"] == 1
    assert "share" not in summary["early_reads"]
    assert summary["retried"]["of"] == 3
    later = use.failures(list(rows(db, now=NOW + 9000, horizon=3600).values()))
    assert (later["read_evidence"]["n"], later["read_evidence"]["of"]) == (1, 4)


def test_a_read_past_the_imported_transcript_adds_no_share(db):
    job(db, "j1", 0, "failed", tree="t")
    covered(db, through=NOW + 100)
    read(db, 20, run="devkit:1")
    [row] = rows(db).values()
    assert (row["window"], row["use"]) == ("unknown", "read")
    assert use.failures([row])["read_evidence"]["of"] == 0


def test_access_is_known_only_from_a_result(db):
    for number, ok in ((1, None), (2, 1), (3, 0)):
        job(db, f"j{number}", number * 5000, "failed", tree="t")
        read(db, number * 5000 + 20, tool="devloop", run=f"devkit:{number}")
        db.execute("update reads set ok=? where run=?", (ok, f"devkit:{number}"))
    covered(db)
    found = rows(db)
    assert [r["access"] for r in found.values()] == ["attempted", "succeeded", "failed"]
    assert [r["use"] for r in found.values()] == ["read", "read", "read_failed"]
    assert use.failures(list(found.values()))["read_evidence"]["n"] == 2


def test_a_report_leaves_out_empty_parts_but_keeps_zero_shares(db):
    job(db, "j1", 0, "failed", tree="t")
    covered(db)
    found = use.compact(use.period(db, NOW, NOW + 11, "sinex", 3600, NOW + 9000))
    row = found["failures"]["sinex"]
    assert (row["read_evidence"]["n"], row["read_evidence"]["of"]) == (0, 1)
    assert "slow" not in found and "early_reads" not in row
    assert "cause_returned_inline" not in row
