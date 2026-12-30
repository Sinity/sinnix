"""Messages to hosted sessions, looks at them, and what a person sees of both."""

import json
import signal
import subprocess
import sys

import pytest
import test_cloud
from agentctl import (
    cloud_client,
    cloud_github,
    cloud_observe,
    cloud_receipts,
    cloud_refresh,
    exits,
)
from sinnix_lib.lock import flock
from test_cloud import CREATED, URL, cloud, document, recorded, start, submit, until
from test_cloud_observe import CLIENT as TERMINAL_CLIENT
from test_cloud_observe import needs_tmux

checkout, client = test_cloud.checkout, test_cloud.client
launches = test_cloud.launches

SESSION = "session_01AbC"
THREAD = "019b8d99-6900-7000-8000-000000000001"
OTHER = "019b8d99-6900-7000-8000-000000000002"
OLD, NEW = "a" * 40, "b" * 40
QUEUED = f"""
import json
print(json.dumps({{"ok": True, "session_id": "{SESSION}", "url": "{URL}"}}))
"""
USAGE = {
    "input_tokens": 1000,
    "cached_input_tokens": 600,
    "cache_write_input_tokens": 100,
    "output_tokens": 50,
    "reasoning_output_tokens": 20,
}


def codex(*events, thread=THREAD, code=0):
    """A `codex exec --json` that streams these turn events."""
    lines = [{"type": "thread.started", "thread_id": thread}, *events]
    return "\n".join(
        ["import json", *(f"print(json.dumps({line!r}))" for line in lines)]
        + [f"sys.exit({code})"]
    )


STARTED = {"type": "turn.started"}
COMPLETED = {"type": "turn.completed", "usage": USAGE}


def show(capsys, selector):
    assert cloud("show", selector, "--json") == 0
    return document(capsys)


def reason(capsys, selector):
    return show(capsys, selector)["attention"]["reason"]


def send(capsys, selector, message, *argv):
    code = cloud("send", selector, "--message", message, *argv)
    return code, document(capsys)


@pytest.fixture
def claude(client, capsys):
    client(CREATED)
    _, row = submit(capsys, "claude")
    return row


@pytest.fixture
def thread(client, capsys):
    client(codex(STARTED, COMPLETED))
    _, row = submit(capsys, "codex", "--result-branch", "work")
    return row


# ----------------------------------------------------------------- messages


def test_a_message_is_queued_once_and_kept_with_its_session(
    claude, client, capsys, launches, config
):
    client(QUEUED)
    code, sent = send(capsys, SESSION, "go on, secretly")
    assert (code, sent["submission"], sent["reused"]) == (0, "submitted", False)
    assert launches()[-1] == repr(
        ["-p", "go on, secretly", "--cloud", SESSION, "--output-format", "json"]
    )
    # Queued is all that the client says. The turn stays unknown.
    assert (sent["kind"], sent["turn"]["state"]) == ("follow_up", "unobserved")
    (listed,) = recorded(capsys)
    assert listed["id"] == claude["id"]
    assert [one["id"] for one in listed["follow_ups"]] == [sent["id"]]
    for path in (config.state_dir / "cloud").glob("*.*"):
        assert "secretly" not in path.read_text()

    # A repeat from another agent, or by the message's own receipt, sends nothing.
    for selector in (URL, sent["id"], claude["id"], "cse_01AbC"):
        assert cloud("send", selector, "--message", "go on, secretly") == 0
        captured = capsys.readouterr()
        assert json.loads(captured.out)["reused"] is True
        assert "Nothing was sent now" in captured.err
    assert len(launches()) == 2
    # The operator can mean it a second time.
    for reused in (False, True):
        code, again = send(capsys, SESSION, "go on, secretly", "--key", "again")
        assert (code, again["reused"]) == (0, reused)
    assert again["id"] != sent["id"]
    assert (
        cloud("send", SESSION, "--message", "other", "--key", "again")
        == exits.EXIT_REFUSED
    )
    assert len(launches()) == 3
    assert len(show(capsys, SESSION)["follow_ups"]) == 2


def reply(**fields):
    fields = {"session_id": SESSION, **fields}
    return f"import json; print(json.dumps({fields!r}, indent=2)); sys.exit(1)"


ARCHIVED = (
    f"failed to send message to cloud session {SESSION}: cloud session {SESSION} "
    "is archived and cannot accept new messages"
)
POLICY = "Error: Cloud sessions are disabled by your organization's policy."


@pytest.mark.parametrize(
    ("body", "submission", "why"),
    [
        (reply(ok=False, error=f"Session not found: {SESSION}"), "rejected", "found"),
        (reply(ok=False, error=ARCHIVED), "rejected", "session_archived"),
        (
            f"print({POLICY!r}, file=sys.stderr); sys.exit(1)",
            *("rejected", "not_available"),
        ),
        # The request may have arrived before any other failure.
        (reply(ok=False, error="fetch failed"), "uncertain", "send_failed"),
        (reply(ok=True, session_id="session_02"), "uncertain", "other_session"),
        ("print('{\"ok\": true'); sys.exit(1)", "uncertain", "not_confirmed"),
        ("", "uncertain", "not_confirmed"),
    ],
)
def test_only_a_message_that_certainly_never_left_is_sent_again(
    claude, client, capsys, launches, body, submission, why
):
    client(body)
    code, sent = send(capsys, SESSION, "go on")
    assert (code, sent["submission"]) == (exits.EXIT_SUBSTRATE, submission)
    assert why in sent["submission_reason"]
    refused = submission == "rejected"
    expected = "message_refused" if refused else "message_uncertain"
    assert reason(capsys, SESSION) == expected
    client(QUEUED)
    code, again = send(capsys, SESSION, "go on")
    assert again["id"] == sent["id"]
    assert (code, again["reused"]) == (
        (0, False) if refused else (exits.EXIT_SUBSTRATE, True)
    )
    assert again["revision"] > sent["revision"] or not refused
    assert len(launches()) == (3 if refused else 2)


ANSWER = json.dumps({"ok": True, "session_id": SESSION, "url": URL})
UNKNOWN = f"Error: Session not found: {SESSION}"


@pytest.mark.parametrize(
    ("said", "submission"),
    [
        (ANSWER + "\n", "submitted"),
        # What is complete needs no line end, on one line or on several.
        (ANSWER, "submitted"),
        (json.dumps(json.loads(ANSWER), indent=2), "submitted"),
        (ANSWER + "(node:7) Warning: old setting\n", "submitted"),
        (ANSWER[:-1], "uncertain"),
        (UNKNOWN + "\n", "rejected"),
        (UNKNOWN, "rejected"),
        (UNKNOWN[:20], "uncertain"),
    ],
)
def test_an_answer_counts_when_it_is_complete_whatever_ends_it(
    claude, client, capsys, said, submission
):
    client(f"sys.stdout.write({said!r})")
    _, sent = send(capsys, SESSION, "go on")
    assert sent["submission"] == submission
    assert bool(sent["submitted_at"]) is (submission == "submitted")
    shown = show(capsys, SESSION)["follow_ups"][0]
    assert (shown["submission"], shown["client"]["exit_code"]) == (submission, 0)


def test_the_end_of_a_dropped_line_is_no_answer(claude, client, capsys, monkeypatch):
    monkeypatch.setattr(cloud_client, "MAX_LINE_BYTES", 200)
    client(
        "sys.stdout.write('x' * 300); sys.stdout.flush(); time.sleep(0.5)\n"
        f"sys.stdout.write({ANSWER!r})"
    )
    assert send(capsys, SESSION, "go on")[1]["submission"] == "uncertain"


@pytest.mark.parametrize("version", ["2.1.354 (Claude Code)", "unreadable"])
def test_a_client_that_could_take_the_id_for_a_task_never_gets_it(
    claude, capsys, launches, tmp_path, version
):
    (tmp_path / "claude-version").write_text(version)
    assert cloud("send", SESSION, "--message", "go on") == exits.EXIT_REFUSED
    assert "not known to send to an existing session" in capsys.readouterr().err
    assert len(launches()) == 1
    assert show(capsys, SESSION)["follow_ups"] == []


def test_a_dry_run_names_the_effect_and_sends_nothing(claude, capsys, launches):
    assert cloud("send", SESSION, "--message", "secret", "--dry-run") == 0
    text = capsys.readouterr().out
    plan = json.loads(text)
    assert plan["session_id"] == SESSION and "secret" not in text
    assert "Queues one message" in plan["effect"] and "allowance" in plan["effect"]
    for argv in ((SESSION, "--message", "  "), ("session_02", "--message", "x")):
        assert cloud("send", *argv) == exits.EXIT_REFUSED
    assert len(launches()) == 1


def test_a_codex_message_runs_one_turn_in_exactly_that_thread(
    thread, client, capsys, launches, monkeypatch
):
    client(codex(STARTED, COMPLETED))
    code, sent = send(capsys, THREAD, "- fix the parser")
    assert (code, sent["submission"]) == (0, "submitted")
    # A leading dash is text, never an option of the client.
    assert launches()[-1] == repr(
        ["exec", "--json", "resume", "--cloud", THREAD, "\n- fix the parser"]
    )
    assert sent["turn"]["state"] == "completed" and sent["turn"]["started_at"]
    assert sent["usage"] == {
        "scope": "turn",
        "counters": USAGE,
        "included_in": {
            "cached_input_tokens": "input_tokens",
            "cache_write_input_tokens": "input_tokens",
            "reasoning_output_tokens": "output_tokens",
        },
        "reported_by": "codex exec --json",
    }
    # Another thread that answers says nothing about this message.
    client(codex(STARTED, COMPLETED, thread=OTHER))
    code, sent = send(capsys, THREAD, "next")
    assert (code, sent["submission"]) == (exits.EXIT_SUBSTRATE, "uncertain")
    assert (sent["submission_reason"], sent["session_id"]) == ("other_session", THREAD)
    assert (sent["turn"]["state"], sent["usage"]) == ("unobserved", None)


def test_a_thread_that_waits_for_a_person_is_not_a_failed_turn(thread, client, capsys):
    message = (
        f"Cloud thread {THREAD} is waiting for approval or user input. "
        "Open it in an interactive client to continue."
    )
    client(
        codex(STARTED, {"type": "turn.failed", "error": {"message": message}}, code=1)
    )
    code, sent = send(capsys, THREAD, "deploy it")
    assert (code, sent["turn"]["state"]) == (exits.EXIT_SUBSTRATE, "blocked")
    assert reason(capsys, THREAD) == "waiting_for_person"


@pytest.mark.parametrize(
    ("events", "version", "scope", "tokens", "gap"),
    [
        ([COMPLETED], "0.180.0", "turn", 1000, None),
        # Only from 0.180.0 on is it known what the counters cover.
        ([COMPLETED], "0.179.9", "unknown", 1000, None),
        ([COMPLETED], "", "unknown", 1000, None),
        # Several turns that answer one message, each counted from zero.
        ([COMPLETED, STARTED, COMPLETED], "1.0.0", "turn", 2000, None),
        ([COMPLETED, STARTED, COMPLETED], "0.179.9", "unknown", 1000, None),
        (
            [COMPLETED, STARTED, {"type": "turn.completed", "usage": {}}],
            *("0.180.0", "unknown", 1000, None),
        ),
        # Zeros are what the client says when it was told nothing.
        (
            [{"type": "turn.completed", "usage": dict.fromkeys(USAGE, 0)}],
            *("0.180.0", None, None, "zero_placeholder"),
        ),
        ([{"type": "turn.completed"}], "0.180.0", None, None, "not_reported"),
        (
            [{"type": "turn.completed", "usage": {"input_tokens": -1}}],
            *("0.180.0", None, None, "malformed"),
        ),
        (
            [{"type": "turn.completed", "usage": {"input_tokens": True}}],
            *("0.180.0", None, None, "malformed"),
        ),
        ([], "0.180.0", None, None, None),
    ],
)
def test_token_counts_keep_their_meaning_or_say_why_there_are_none(
    client, capsys, tmp_path, events, version, scope, tokens, gap
):
    (tmp_path / "codex-version").write_text(version)
    client(codex(STARTED, *events))
    _, row = submit(capsys, "codex")
    usage = row["usage"]
    assert (usage and usage["scope"], row["usage_gap"]) == (scope, gap)
    assert (usage and usage["counters"]["input_tokens"]) == tokens


def test_no_message_goes_out_while_a_launcher_follows_the_thread(
    client, capsys, launches
):
    client(codex(STARTED).replace("sys.exit(0)", "sys.stdout.flush(); time.sleep(60)"))
    launcher = start("codex", "fixture")
    until(lambda: next((r for r in recorded(capsys) if r["session_id"]), None))
    assert reason(capsys, THREAD) == "running"
    assert cloud("send", THREAD, "--message", "faster") == exits.EXIT_REFUSED
    assert "still follows a turn" in capsys.readouterr().err
    assert len(launches()) == 1
    launcher.send_signal(signal.SIGTERM)
    launcher.communicate(timeout=30)
    client(codex(STARTED, COMPLETED))
    assert send(capsys, THREAD, "faster")[0] == 0


# ------------------------------------------------------------------- looks

GITHUB = """#!{python}
import json, sys
from pathlib import Path
state = Path({state!r})
assert sys.argv[1:3] == ["api", "graphql"], sys.argv
pairs = dict(pair.split("=", 1) for pair in sys.argv[4::2])
with (state / "asked").open("a") as log:
    log.write(json.dumps(pairs) + chr(10))
known = json.loads((state / "github.json").read_text())
if error := known.get("error"):
    print(error, file=sys.stderr)
    sys.exit(1)
def tip(one):
    checks = one.get("checks")
    return dict(target=dict(oid=one["head"], committedDate="2026-01-05T11:00:00Z",
        message=one.get("message", ""),
        statusCheckRollup=checks and dict(state=checks)))
branches, found = known["branches"], dict()
if "prefix" in pairs:
    assert pairs["prefix"] == "refs/heads/claude/"
    names = sorted(name for name in branches if name.startswith("claude/"))
    first = int(pairs.get("after", 0))
    page = names[first:first + known.get("page", 100)]
    last = first + len(page)
    found["refs"] = dict(
        pageInfo=dict(hasNextPage=last < len(names), endCursor=str(last)),
        nodes=[dict(name=name.removeprefix("claude/"), **tip(branches[name]))
               for name in page])
for key, ref in pairs.items():
    if key[0] == "r" and key[1:].isdigit():
        name = pairs["n" + key[1:]]
        assert ref == "refs/heads/" + name
        one = branches.get(name)
        found["b" + key[1:]] = one and tip(one)
        found["p" + key[1:]] = dict(nodes=known.get("pulls", dict()).get(name, []))
print(json.dumps(dict(data=dict(repository=found))))
"""


@pytest.fixture
def github(checkout, tmp_path):
    """A signed-in `gh` in front of a small GitHub that the test describes."""
    binary = tmp_path / "commands" / "gh"
    binary.write_text(GITHUB.format(python=sys.executable, state=str(tmp_path)))
    binary.chmod(0o755)

    class Github:
        def shows(self, **known):
            known = {"branches": {}, **known}
            (tmp_path / "github.json").write_text(json.dumps(known))

        def asked(self):
            path = tmp_path / "asked"
            return path.read_text().splitlines() if path.exists() else []

    Github().shows()
    return Github()


def trailer(session=SESSION):
    return f"Fix it\n\nBody.\n\nClaude-Session: https://claude.ai/code/{session}"


def tip(checkout):
    command = ["git", "-C", str(checkout), "rev-parse", "HEAD"]
    return subprocess.check_output(command, text=True).strip()


def pull(state, head=NEW, number=7, fork=False):
    return {
        "number": number,
        "state": state,
        "isCrossRepository": fork,
        "headRefOid": head,
        "closedAt": None,
    }


@pytest.fixture
def threads(monkeypatch):
    """What Codex would show of each thread, and which ones were opened."""

    class Threads(dict):
        opened = []

    seen = Threads()

    def observe(provider, session, *, cwd, timeout):
        assert provider == "codex" and timeout <= 40
        seen.opened.append(session)
        state, why, turn = seen.get(session, ("unavailable", "signed_out", None))
        return {"state": state, "reason": why, "turn": turn}

    monkeypatch.setattr(cloud_observe, "observe", observe)
    seen.opened = []
    return seen


def refresh(capsys, *argv, code=0):
    assert cloud("refresh", *argv, "--json") == code
    return document(capsys)


def test_a_refresh_finds_the_branch_that_claude_chose(
    claude, github, threads, capsys, launches
):
    before = launches()
    done = refresh(capsys)
    (row,) = done["receipts"]
    assert row["attention"]["reason"] == "not_reported"
    assert done["looked"] == [claude["id"]]
    github.shows(
        branches={
            "claude/mine": {"head": NEW, "message": trailer("cse_01AbC")},
            "claude/other": {"head": OLD, "message": trailer("session_02")},
            "claude/plain": {"head": OLD, "message": "No trailer"},
        }
    )
    (row,) = refresh(capsys)["receipts"]
    assert (row["result_branch"], row["result_source"]) == (
        "claude/mine",
        "commit_trailer",
    )
    assert row["attention"]["reason"] == "pushed"
    assert row["evidence"]["work"]["committed_at"] == "2026-01-05T11:00:00Z"
    assert row["evidence"]["turn"]["state"] == "unknown"
    github.shows(
        branches={
            "claude/mine": {"head": NEW, "message": trailer(), "checks": "FAILURE"}
        },
        pulls={"claude/mine": [pull("OPEN")]},
    )
    (row,) = refresh(capsys)["receipts"]
    assert row["attention"]["reason"] == "checks_failing"
    assert "Pull request 7 is open." in row["attention"]["text"]
    # The branch is deleted after the merge. Its work is not lost from sight.
    github.shows(pulls={"claude/mine": [pull("MERGED")]})
    (row,) = refresh(capsys)["receipts"]
    assert (row["attention"]["level"], row["attention"]["reason"]) == (
        *("settled", "merged"),
    )
    # Settled sessions are left alone unless somebody names one.
    asked = len(github.asked())
    assert refresh(capsys)["receipts"] == [] and len(github.asked()) == asked
    refresh(capsys, SESSION)
    assert len(github.asked()) > asked
    # Every look was a read. No client got anything to do.
    assert launches() == before and threads.opened == []


def test_a_named_branch_counts_first_and_the_operator_counts_most(
    client, github, capsys, checkout
):
    client(CREATED)
    submit(capsys, "claude", "--result-branch", "wanted")
    other = {"head": NEW, "message": trailer()}
    # Claude can push to a branch of its own although the task named another.
    github.shows(branches={"claude/own": other})
    (row,) = refresh(capsys)["receipts"]
    assert (row["result_branch"], row["result_requested"]) == ("claude/own", "wanted")
    # Two branches with the same last commit do not say which one it is.
    newer = {"head": OLD, "message": trailer()}
    github.shows(branches={"claude/own": other, "claude/x": newer, "claude/y": newer})
    (row,) = refresh(capsys)["receipts"]
    assert row["result_branch"] == "claude/own"
    head = tip(checkout)
    assert cloud("track", SESSION, "main", "--head", head) == 0
    row = document(capsys)
    assert (row["result_branch"], row["result_source"]) == ("main", "operator")
    assert row["delivery"] is None  # that was the other branch
    github.shows(branches={"claude/own": other, "main": {"head": head}})
    (row,) = refresh(capsys)["receipts"]
    assert row["result_branch"] == "main"
    assert row["evidence"]["work"]["state"] == "same"


def test_a_branch_named_during_a_look_is_left_alone(
    claude, github, capsys, checkout, monkeypatch
):
    github.shows(branches={"claude/mine": {"head": NEW, "message": trailer()}})
    head = tip(checkout)
    look = cloud_github.branches

    def branches(*asked):
        assert cloud("track", SESSION, "main", "--head", head) == 0
        return look(*asked)

    monkeypatch.setattr(cloud_github, "branches", branches)
    assert cloud("refresh") == 0
    capsys.readouterr()
    row = show(capsys, SESSION)
    assert (row["result_branch"], row["delivery"]) == ("main", None)


def test_an_existing_requested_branch_is_kept(client, github, capsys):
    client(CREATED)
    submit(capsys, "claude", "--result-branch", "wanted")
    github.shows(
        branches={
            "wanted": {"head": OLD},
            "claude/own": {"head": NEW, "message": trailer()},
        }
    )
    (row,) = refresh(capsys)["receipts"]
    assert (row["result_branch"], row["delivery"]["head"]) == ("wanted", OLD)


def test_one_question_answers_for_a_whole_repository(client, github, capsys):
    for number in range(3):
        client(CREATED.replace("01AbC", f"0{number}"))
        submit(capsys, "claude", brief=str(number))
    branches = {
        f"claude/{number}": {"head": NEW, "message": trailer(f"session_0{number}")}
        for number in range(3)
    }
    github.shows(branches=branches, page=2)
    rows = refresh(capsys)["receipts"]
    assert {row["result_branch"] for row in rows} == set(branches)
    # Two pages of last commits, and one question about all branches.
    assert len(github.asked()) == 3


@pytest.mark.parametrize(
    ("error", "why"),
    [
        ("To get started with GitHub CLI, please run:  gh auth login", "signed_out"),
        ("GraphQL: Could not resolve to a Repository with the name", "not_found"),
        ("error connecting to api.github.com", "offline"),
        ("something new", "failed"),
    ],
)
def test_a_failed_look_is_reported_beside_older_evidence(
    claude, github, capsys, error, why
):
    github.shows(branches={"claude/mine": {"head": NEW, "message": trailer()}})
    before = refresh(capsys)["receipts"][0]
    github.shows(error=error)
    done = refresh(capsys, code=exits.EXIT_SUBSTRATE)
    assert why in done["failed"][claude["id"]]["github"]
    (row,) = done["receipts"]
    assert row["delivery"] == before["delivery"]
    assert row["attention"] == before["attention"]
    assert why in row["looked"]["github"]["reason"]


def test_codex_is_asked_only_while_the_end_of_a_turn_is_unknown(
    thread, client, github, threads, capsys
):
    github.shows(branches={"work": {"head": NEW, "checks": "SUCCESS"}})
    (row,) = refresh(capsys)["receipts"]
    assert (row["attention"]["reason"], threads.opened) == ("pushed", [])
    # Someone may have continued it elsewhere, so naming it always looks.
    threads[THREAD] = ("active", None, None)
    (row,) = refresh(capsys, THREAD)["receipts"]
    assert (row["attention"]["reason"], threads.opened) == ("running", [THREAD])

    client(codex(STARTED, thread=OTHER))
    submit(capsys, "codex", brief="another")
    assert reason(capsys, OTHER) == "stream_lost"
    done = refresh(capsys, OTHER, code=exits.EXIT_SUBSTRATE)
    assert done["failed"] == {
        done["receipts"][0]["id"]: {"provider": "signed_out"},
    }
    assert reason(capsys, OTHER) == "look_failed"
    threads[OTHER] = ("blocked", None, None)
    refresh(capsys, OTHER)
    assert reason(capsys, OTHER) == "waiting_for_person"
    # A later failure does not hide that somebody is needed.
    threads[OTHER] = ("not_loaded", "unsettled", None)
    refresh(capsys, OTHER, code=exits.EXIT_SUBSTRATE)
    assert reason(capsys, OTHER) == "waiting_for_person"
    threads[OTHER] = ("terminal", None, "completed")
    refresh(capsys, OTHER)
    assert reason(capsys, OTHER) == "finished"


def test_a_refresh_is_bounded_and_never_runs_twice_at_once(
    client, github, threads, capsys, config, monkeypatch
):
    monkeypatch.setattr(cloud_refresh, "MAX_LOOKS", 1)
    for name in (THREAD, OTHER):
        client(codex(STARTED, thread=name))
        submit(capsys, "codex", brief=name)
        threads[name] = ("active", None, None)
    first = refresh(capsys)
    assert list(first["skipped"].values()) == ["too_many_threads"]
    # The one that was left out comes first the next time.
    refresh(capsys)
    assert sorted(threads.opened) == [THREAD, OTHER]
    with flock(cloud_receipts.directory(config) / "refresh.lock"):
        assert cloud("refresh") == exits.EXIT_REFUSED
    assert "another refresh is running" in capsys.readouterr().err
    assert len(threads.opened) == 2


@needs_tmux
def test_a_stalled_thread_is_seen_through_the_real_terminal_reader(
    client, github, capsys, tmp_path, monkeypatch
):
    """The stream drops, and a synthetic Codex client shows where the thread is."""
    client(codex(STARTED, code=1))
    submit(capsys, "codex")
    monkeypatch.setattr(cloud_observe, "SETTLE_SECONDS", 0.6)
    monkeypatch.setattr(cloud_refresh, "LOOK_SECONDS", 8.0)
    commands, record = tmp_path / "commands", tmp_path / "record"
    record.mkdir()

    def screen(scenario):
        path = commands / "codex"
        path.write_text(
            TERMINAL_CLIENT.format(
                python=sys.executable, record=str(record), scenario=scenario
            )
        )
        path.chmod(0o755)

    screen('title("Working"); program("blocked"); footer()')
    refresh(capsys)
    assert reason(capsys, THREAD) == "waiting_for_person"
    screen('idle(); say(20, "• Reconnecting to server")')
    done = refresh(capsys, code=exits.EXIT_SUBSTRATE)
    assert list(done["failed"].values()) == [{"provider": "connection_notice"}]
    screen("idle()")
    refresh(capsys)
    assert reason(capsys, THREAD) == "finished"
    # Three looks, and not one of them typed anything.
    assert len((record / "launch").read_text().splitlines()) == 3
    assert not (record / "input").exists()


@pytest.mark.parametrize(
    ("message", "session"),
    [
        (trailer(), SESSION),
        (trailer("cse_01AbC") + "\r\n", SESSION),
        (f"{trailer()}\nCo-Authored-By: Someone <a@example.com>", SESSION),
        # Quoted in the text, or two of them, as a squashed merge can have.
        (f"{trailer()}\n\nMore text.", None),
        (f"{trailer()}\nClaude-Session: https://claude.ai/code/session_02", None),
        ("Claude-Session: https://example.com/code/session_01AbC", None),
        ("Claude-Session: https://claude.ai/code/other", None),
        ("", None),
    ],
)
def test_only_closing_lines_that_name_one_session_count(message, session):
    assert cloud_github.author(message) == session


def test_a_pull_request_of_a_fork_or_an_older_one_is_not_taken():
    nodes = [pull("OPEN", fork=True), pull("CLOSED", number=3), pull("OPEN", number=2)]
    assert cloud_github._pull_request({"nodes": nodes})["number"] == 2
    assert cloud_github._pull_request({"nodes": nodes[:2]})["number"] == 3
    assert cloud_github._pull_request({"nodes": nodes[:1]}) is None


# --------------------------------------------------- finding and settling them


def test_discover_names_sessions_and_adopts_none(
    claude, github, capsys, launches, monkeypatch
):
    github.shows(
        branches={
            "claude/mine": {"head": NEW, "message": trailer()},
            "claude/web": {"head": OLD, "message": trailer("session_web")},
        }
    )
    assert cloud("discover", "fixture", "--json") == 0
    found = document(capsys)
    assert found["complete"] is True
    assert {one["session_id"]: one["receipt"] for one in found["sessions"]} == {
        SESSION: claude["id"],
        "session_web": None,
    }
    assert len(recorded(capsys)) == 1
    monkeypatch.setattr(cloud_github, "MAX_PAGES", 1)
    github.shows(
        branches={"claude/a": {"head": OLD}, "claude/b": {"head": NEW}}, page=1
    )
    assert cloud("discover", "fixture") == 0
    assert "Only a part of the branches was read." in capsys.readouterr().out
    # After an adoption the next look finds its work, which is all its own.
    assert cloud("adopt", "claude", "session_web", "fixture") == 0
    assert document(capsys)["kind"] == "adopted"
    github.shows(branches={"claude/web": {"head": OLD, "message": trailer("cse_web")}})
    refresh(capsys, "session_web")
    assert reason(capsys, "session_web") == "pushed"
    assert len(launches()) == 1


def test_ack_settles_exactly_what_was_shown(claude, github, capsys):
    github.shows(branches={"claude/mine": {"head": NEW, "message": trailer()}})
    (row,) = refresh(capsys)["receipts"]
    shown = row["mark"]
    github.shows(branches={"claude/mine": {"head": OLD, "message": trailer()}})
    refresh(capsys)
    # Another commit came between the look and the button.
    assert cloud("ack", SESSION, "--mark", shown) == exits.EXIT_REFUSED
    asked = len(github.asked())
    capsys.readouterr()
    assert cloud("ack", SESSION, "--mark", show(capsys, SESSION)["mark"]) == 0
    assert document(capsys)["attention"]["level"] == "settled"
    assert len(github.asked()) == asked
    github.shows(branches={"claude/mine": {"head": NEW, "message": trailer()}})
    refresh(capsys, SESSION)
    assert reason(capsys, SESSION) == "pushed"


def test_the_list_starts_with_what_needs_somebody(claude, client, capsys, monkeypatch):
    client(codex(STARTED, COMPLETED))
    submit(capsys, "codex")
    client("sys.exit(1)")
    submit(capsys, "claude", brief="lost")
    client(QUEUED)
    monkeypatch.setenv("AGENTCTL_JOB_ID", "job-message")
    send(capsys, SESSION, "go on")
    assert cloud("list", "--limit", "2", "--json") == 0
    listed = document(capsys)
    levels = [row["attention"]["level"] for row in listed["receipts"]]
    assert levels == ["act", "review"]
    assert listed["total"] == 3
    assert listed["counts"] == {
        **{"act": 1, "review": 1, "unknown": 1},
        **{"working": 0, "settled": 0},
    }
    assert cloud("list", "--limit", "0", "--json") == 0
    assert len(document(capsys)["receipts"]) == 3
    # One level, however many more urgent sessions come before it.
    assert cloud("list", "--level", "unknown", "--limit", "1", "--json") == 0
    listed = document(capsys)
    assert [row["id"] for row in listed["receipts"]] == [claude["id"]]
    assert listed["total"] == 1
    # What the desktop and the gateway show of one row.
    assert cloud("list", "--brief", "--json", "--project", "fixture") == 0
    listed = document(capsys)
    assert listed["total"] == 3 and "receipts" not in listed
    assert [row["open"] for row in listed["sessions"]] == [
        *(None, f"codex resume --cloud {THREAD}", URL),
    ]
    assert listed["sessions"][2] | {"text": "", "as_of": "", "mark": ""} == {
        "receipt": claude["id"],
        "kind": "submission",
        "provider": "claude",
        "session_id": SESSION,
        "project": "fixture",
        "repository": "Test/project",
        **{"level": "unknown", "reason": "not_reported", "as_of": "", "text": ""},
        **{"client": "ended", "turn": "unknown", "work": "unknown"},
        **{"checks": "unknown", "pull_request": None},
        **{"branch": None, "head": None, "follow_ups": 1, "log": None},
        "created_at": claude["created_at"],
        "open": URL,
        "mark": "",
    }
    for name, total in (("test/PROJECT", 3), ("project", 3), ("other", 0)):
        assert cloud("list", "--project", name, "--json") == 0
        assert document(capsys)["total"] == total
    assert cloud("list") == 0
    text = capsys.readouterr().out
    assert "submission uncertain" in text and "3 sessions: 1 act" in text
    # A job that only sent a message leads to its session.
    assert cloud("list", "--job", "job-message", "--json") == 0
    assert [row["id"] for row in document(capsys)["receipts"]] == [claude["id"]]
    assert cloud("show", "job-message") == 0
    text = capsys.readouterr().out
    assert "unknown · not reported" in text and f"cloud send {SESSION}" in text


def test_the_asking_agent_is_recorded_directly_and_through_a_job(
    client, capsys, config, monkeypatch
):
    client(CREATED)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "local-1")
    _, row = submit(capsys, "claude")
    assert row["launched_by"] == {"harness": "claude", "session_id": "local-1"}
    assert (row["project"], row["client_version"]) == ("fixture", "2.1.355")
    config.inputs_dir.mkdir(parents=True, exist_ok=True)
    caller = {"harness": "codex", "session": "local-2", "principal": "someone"}
    (config.inputs_dir / "job-1.json").write_text(json.dumps({"caller": caller}))
    monkeypatch.setenv("AGENTCTL_JOB_ID", "job-1")
    _, row = submit(capsys, "claude")
    assert row["launched_by"] == {"harness": "codex", "session_id": "local-2"}
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    monkeypatch.setenv("AGENTCTL_JOB_ID", "job-unknown")
    assert submit(capsys, "claude")[1]["launched_by"] is None
