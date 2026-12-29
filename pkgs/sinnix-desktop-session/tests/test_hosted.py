"""Hosted sessions on the desktop: their rows, how they open, one look at them."""

import importlib.machinery
import importlib.util
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[3] / "scripts"
LOADER = importlib.machinery.SourceFileLoader(
    "desktop_session_hosted", str(SCRIPTS / "sinnix-desktop-session")
)
session = importlib.util.module_from_spec(
    importlib.util.spec_from_loader(LOADER.name, LOADER)
)
LOADER.exec_module(session)

RECEIPT = "cloud-" + "a" * 32
THREAD = "019b8d99-6900-7000-8000-000000000001"
URL = "https://claude.ai/code/session_example"
LEVELS = ("act", "review", "unknown", "working", "settled")


def ago(**span):
    return (datetime.now(UTC) - timedelta(**span)).isoformat(timespec="milliseconds")


def brief(**known):
    """A row of `agentctl cloud list --brief --json`."""
    return {
        **{"receipt": RECEIPT, "kind": "submission", "provider": "codex"},
        **{"session_id": THREAD, "project": "atlas", "repository": "Example/atlas"},
        **{"level": "act", "reason": "waiting_for_person", "text": "It waits."},
        **{"as_of": ago(minutes=8, seconds=30), "created_at": ago(hours=3, minutes=5)},
        **{
            "client": "ended",
            "turn": "blocked",
            "work": "unknown",
            "checks": "unknown",
        },
        **{"branch": "codex/parser", "head": None, "pull_request": None},
        **{"follow_ups": 0, "open": f"codex resume --cloud {THREAD}", "mark": "m1"},
        "log": None,
        **known,
    }


def listing(*rows, unreadable=()):
    counts = {level: sum(row["level"] == level for row in rows) for level in LEVELS}
    return {
        "sessions": list(rows),
        "total": len(rows),
        "counts": counts,
        "unreadable": list(unreadable),
    }


@pytest.fixture
def agentctl(tmp_path, monkeypatch):
    """A stand-in on PATH that logs its arguments and answers from a file."""
    home = tmp_path / "bin"
    home.mkdir()
    tool = home / "agentctl"
    tool.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "here = pathlib.Path(__file__).parent\n"
        "with (here / 'calls').open('a') as log:\n"
        "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "answer = json.loads((here / 'answer').read_text())\n"
        "sys.stdout.write(answer['out'])\n"
        "sys.stderr.write('agentctl: /private/path is broken')\n"
        "sys.exit(answer['code'])\n"
    )
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{home}:{os.environ['PATH']}")

    class Tool:
        def answers(self, document, code=0):
            out = document if isinstance(document, str) else json.dumps(document)
            (home / "answer").write_text(json.dumps({"out": out, "code": code}))

        def calls(self):
            return [
                json.loads(line) for line in (home / "calls").read_text().splitlines()
            ]

    return Tool()


@pytest.fixture
def launched(monkeypatch):
    """What replaced this process."""
    commands = []

    def launch(*args):
        commands.append(args[1:])
        raise SystemExit

    monkeypatch.setattr(session.os, "execlp", launch)
    return commands


def test_a_row_keeps_the_four_answers_apart():
    row = session.hosted_row(brief())
    assert row == {
        "id": f"cloud:{RECEIPT}",
        "provider": "Codex",
        "title": "atlas · codex/parser",
        "level": "act",
        "text": "It waits.",
        "age": "8m ago",
        "began": "started 3h ago",
        "facts": "client ended · turn blocked · no push seen",
        "log": None,
        "link": None,
        "open": f"codex resume --cloud {THREAD}",
        "mark": "m1",
    }
    pull = {"number": 7, "state": "open"}
    pushed = brief(
        **{"client": "running", "turn": "unknown", "work": "new", "head": "b" * 40},
        **{"checks": "failing", "pull_request": pull, "as_of": None},
    )
    row = session.hosted_row(pushed)
    assert row["facts"] == (
        "client connected · turn unknown · bbbbbbbbb pushed · PR 7 open · checks failing"
    )
    assert row["age"] == "time unknown"


def test_a_row_says_whether_its_log_is_kept_and_why_not():
    kept = {"state": "partial", "as_of": ago(hours=2, minutes=3)}
    kept["text"] = "A copy can lack messages. The session went on since."
    assert session.hosted_row(brief(log=kept))["log"] == {
        "state": "partial",
        # The shell shows only the first lines of a long paragraph.
        "text": "A copy can lack messages.\nThe session went on since.\n"
        "The last log is from 2h ago.",
    }
    lost = {"state": "missing", "as_of": None, "text": "It was not read yet."}
    assert session.hosted_row(brief(log=lost))["log"] == {
        "state": "missing",
        "text": "It was not read yet.",
    }


@pytest.mark.parametrize(
    ("known", "title", "began"),
    [
        ({"branch": None}, "atlas · session …000001", "started 3h ago"),
        (
            {"branch": None, "session_id": None},
            "atlas · no session known",
            "started 3h ago",
        ),
        ({"project": None}, "Example/atlas · codex/parser", "started 3h ago"),
        # Nobody here saw an adopted session begin.
        ({"kind": "adopted"}, "atlas · codex/parser", "adopted 3h ago"),
        ({"kind": "follow_up"}, "atlas · codex/parser", "message sent 3h ago"),
        ({"created_at": ago(days=9)}, "atlas · codex/parser", "started 9d ago"),
    ],
)
def test_a_row_names_what_is_known(known, title, began):
    row = session.hosted_row(brief(**known))
    assert (row["title"], row["began"]) == (title, began)


def test_only_seen_work_gets_a_link():
    def link(**known):
        return session.hosted_row(brief(head="b" * 40, **known))["link"]

    page = "https://github.com/Example/atlas"
    assert link(work="new", branch="codex/a#b c") == {
        "label": "Branch",
        "url": f"{page}/compare/codex/a%23b%20c",
    }
    assert link(work="undated")["label"] == "Branch"
    assert link(work="same") is None
    assert link(work="new", reason="branch_deleted") is None
    merged = {"number": 7, "state": "merged"}
    assert link(work="new", pull_request=merged) == {
        "label": "PR 7",
        "url": f"{page}/pull/7",
    }


def test_the_panel_reads_receipts_and_asks_nobody(agentctl):
    rows = [brief(), brief(level="settled")]
    # AgentCTL exits 1 beside its answer when a receipt cannot be read.
    agentctl.answers(listing(*rows, unreadable=["/private/path"]), code=1)
    known = session.hosted()
    assert [row["level"] for row in known["rows"]] == ["act", "settled"]
    assert known["omitted"] == dict.fromkeys(LEVELS, 0)
    assert known["unreadable"] == 1
    assert known["counts"]["act"] == 1
    assert "/private/path" not in json.dumps(known)
    assert agentctl.calls() == [["cloud", "list", "--brief", "--json", "--limit", "0"]]
    agentctl.answers("", code=1)
    with pytest.raises(ValueError):
        session.hosted()


def test_many_urgent_sessions_hide_no_other_level(agentctl, monkeypatch):
    monkeypatch.setattr(session, "HOSTED_ROWS", 3)
    rows = [brief() for _ in range(5)]
    rows += [brief(level="review", text="Look."), brief(level="settled")]
    agentctl.answers(listing(*rows))
    known = session.hosted()
    levels = [row["level"] for row in known["rows"]]
    assert levels == ["act"] * 3 + ["review", "settled"]
    # Whoever searches these rows can say how many it did not get.
    assert known["omitted"] == {**dict.fromkeys(LEVELS, 0), "act": 2}
    assert known["counts"]["act"] == 5
    found = session.hosted_destinations()
    assert [row["id"] for row in found[:-1]] == [f"cloud:{RECEIPT}"] * 4
    assert found[-1] == {"id": "", "title": "2 more hosted sessions in AgentCTL"}


def test_the_launcher_lists_open_sessions_apart_from_local_work(
    agentctl, monkeypatch, tmp_path
):
    local = {"id": "job:1:a:1", "title": "#1 · atlas:test"}
    monkeypatch.setattr(session, "kitty_inventory", lambda _: [])
    monkeypatch.setattr(session, "conversations", lambda: [])
    monkeypatch.setattr(session, "delegated", lambda: {"owners": [], "jobs": [local]})
    agentctl.answers(listing(brief(), brief(level="settled")))
    assert session.work_rows(tmp_path) == [
        local,
        {
            "id": f"cloud:{RECEIPT}",
            "title": "Cloud · atlas · codex/parser",
            "subtitle": "Codex · needs you · 8m ago · It waits.",
        },
    ]
    agentctl.answers(listing(unreadable=["/private/path"]), code=1)
    assert session.work_rows(tmp_path)[1:] == [
        {"id": "", "title": "1 hosted session cannot be read"}
    ]
    agentctl.answers("not json", code=1)
    assert session.work_rows(tmp_path)[1:] == [
        {"id": "", "title": "Hosted sessions unavailable"}
    ]


def test_a_session_opens_the_way_its_provider_offers(agentctl, launched, tmp_path):
    def opened(**known):
        agentctl.answers({"checkout": None, **known})
        with pytest.raises(SystemExit):
            session.open_work(tmp_path, f"cloud:{RECEIPT}")
        return launched.pop()

    codex = ["codex", "resume", "--cloud", THREAD]
    assert opened(native={"open": codex}) == ("kitty", "--hold", *codex)
    # A worktree that was removed since cannot be entered.
    gone = opened(native={"open": codex}, checkout=str(tmp_path / "gone"))
    assert gone == ("kitty", "--hold", *codex)
    there = opened(native={"open": codex}, checkout=str(tmp_path))
    assert there == ("kitty", "--hold", "--directory", str(tmp_path), *codex)
    # Claude's own command would move the conversation to this machine.
    claude = {"url": URL, "open": ["claude", "--teleport", "session_example"]}
    assert opened(native=claude) == ("sinnix-chrome", f"--app={URL}")
    assert opened(native=None) == (
        "kitty",
        "--hold",
        "agentctl",
        "cloud",
        "show",
        RECEIPT,
    )
    assert {tuple(call) for call in agentctl.calls()} == {
        ("cloud", "show", RECEIPT, "--json")
    }


def test_only_a_receipt_can_be_opened(agentctl, launched, tmp_path):
    for ref in ("cloud:", "cloud:--help", f"cloud:{RECEIPT}x", "cloud:cloud-../../a"):
        with pytest.raises(RuntimeError, match="reference"):
            session.open_work(tmp_path, ref)
    agentctl.answers("", code=1)
    with pytest.raises(RuntimeError):
        session.open_work(tmp_path, f"cloud:{RECEIPT}")
    assert launched == []


@pytest.mark.parametrize(
    ("looked", "failed", "skipped", "text", "alert"),
    [
        ([], {}, {}, "No open session to look at", False),
        (["a", "b"], {}, {"c": "launcher_running"}, "2 looked at", False),
        (
            *(["a", "b"], {"b": {"provider": "timeout"}}, {"c": "too_many_threads"}),
            *("2 looked at, 1 without an answer, 1 left for the next look", True),
        ),
    ],
)
def test_a_look_says_what_came_of_it(agentctl, looked, failed, skipped, text, alert):
    # A look that failed in part exits 3 beside its answer.
    agentctl.answers({"looked": looked, "failed": failed, "skipped": skipped}, code=3)
    assert session.look_at_hosted() == {"text": text, "alert": alert}
    assert agentctl.calls() == [["cloud", "refresh", "--json"]]


def test_a_look_that_fails_keeps_its_reason_out_of_the_shell(
    agentctl, monkeypatch, capsys
):
    agentctl.answers("", code=1)
    monkeypatch.setattr(sys, "argv", ["sinnix-desktop-session", "cloud", "--look"])
    session.main()
    (line,) = capsys.readouterr().out.splitlines()
    assert json.loads(line)["alert"] is True
    assert "/private" not in line
