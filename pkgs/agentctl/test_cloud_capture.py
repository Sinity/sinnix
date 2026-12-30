"""Whole runs of `agentctl cloud capture` over made-up clients and sources."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import test_cloud
from agentctl import (
    cloud_archive,
    cloud_capture,
    cloud_progress,
    cloud_receipts,
    codex_streams,
    exits,
)
from agentctl.config import ConfigError, load_config
from sinnix_lib.lock import flock
from test_cloud import CREATED, cloud, submit
from test_cloud_follow import COMPLETED, QUEUED, SESSION, STARTED, USAGE, codex
from test_codex_history import ENTRIES, SEARCH, call, history, line, opaque, record

checkout, client = test_cloud.checkout, test_cloud.client

A, B, C = (f"019b8d99-6900-7000-8000-00000000000{number}" for number in (1, 2, 3))

# Prints what the test put there for a thread, and writes down that it was asked.
PROGRAM = """#!{python}
import json, sys
from pathlib import Path
root = Path({root!r})
thread = sys.argv[1]
with (root / "asked").open("a") as log:
    log.write(thread + chr(10))
path = root / "threads" / thread
if not path.exists():
    print(json.dumps({{"outcome": "failed", "reason": "not_found", "scope": "thread"}}),
          file=sys.stderr)
    sys.exit(1)
found = json.loads(path.read_text())
sys.stdout.write(found["out"])
sys.stderr.write(json.dumps(found["report"]) + chr(10))
sys.exit(found["status"])
"""


class Host:
    """The settings of one made-up machine, and what is on it."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.sessions = root / "shared" / "sessions"
        self.snapshots = root / "shared" / "snapshots"
        (root / "threads").mkdir()
        self.program = root / "codex-cloud-history"
        self.program.write_text(PROGRAM.format(python=sys.executable, root=str(root)))
        self.program.chmod(0o700)
        self.uses(codex_history=self.program)

    def uses(self, **settings: Any) -> None:
        path = Path(os.environ["AGENTCTL_CONFIG"])
        config = json.loads(path.read_text())
        found = config.setdefault(
            "cloud", {"sessions": str(self.sessions), "snapshots": str(self.snapshots)}
        )
        found |= {
            name: str(one) if isinstance(one, Path) else one
            for name, one in settings.items()
        }
        path.write_text(json.dumps(config))

    def thread(self, thread: str, *tools: dict, running=False, **changes: Any) -> None:
        """What the provider has of this thread."""
        found = history(session_id=thread, **changes)
        out = line(found)
        if tools:
            out += line(opaque(list(tools), session_id=thread))
        report = {
            "outcome": "read",
            "turns": len(found["turns"]),
            "items": len(found["items"]),
            "tools": len(tools),
            "running": running,
        }
        self.answers(thread, out.decode(), report, 0)

    def refuses(self, thread: str, reason: str, scope: str = "reader") -> None:
        report = {"outcome": "failed", "reason": reason, "scope": scope, "code": None}
        self.answers(thread, "", report, 3 if scope == "reader" else 1)

    def answers(self, thread: str, out: str, report: dict, status: int) -> None:
        document = {"out": out, "report": report, "status": status}
        (self.root / "threads" / thread).write_text(json.dumps(document))

    def asked(self) -> list[str]:
        """The threads that were read since the last call."""
        path = self.root / "asked"
        found = path.read_text().split() if path.exists() else []
        path.unlink(missing_ok=True)
        return found

    def delivered(self, provider: str, session: str) -> dict[str, dict[str, Any]]:
        return cloud_archive.finished(self.snapshots, provider, session)

    def methods(self, provider: str, session: str) -> list[str]:
        about = self.delivered(provider, session).values()
        return sorted(one["method"] for one in about)

    def files(self) -> dict[str, tuple[bytes, int]]:
        """Everything that another tool can see, with the time of its last change."""
        return {
            str(path.relative_to(self.root)): (
                path.read_bytes(),
                path.stat().st_mtime_ns,
            )
            for path in (self.root / "shared").rglob("*")
            if path.is_file()
        }


@pytest.fixture
def host(checkout, tmp_path) -> Host:
    return Host(tmp_path)


def capture(capsys, *argv: str) -> tuple[int, dict[str, Any]]:
    code = cloud("capture", *argv, "--json")
    return code, json.loads(capsys.readouterr().out)


def later(monkeypatch, **more: float) -> None:
    """Let the next runs happen so much later."""
    moment = datetime.now(UTC) + timedelta(**more)
    monkeypatch.setattr(cloud_capture, "clock", lambda: moment)


def log_of(done: dict[str, Any], session: str) -> dict[str, Any]:
    (found,) = [one["log"] for one in done["sessions"] if one["session_id"] == session]
    return found


def launched(client, capsys, thread: str = A, *events: dict, brief: str = "x") -> dict:
    client(codex(*(events or (STARTED, COMPLETED)), thread=thread))
    _, row = submit(capsys, "codex", brief=brief)
    return row


def adopted(capsys, *threads: str) -> None:
    for thread in threads:
        assert cloud("adopt", "codex", thread, "fixture") == 0
    capsys.readouterr()


MCP = record(call(), 2)
TYPED = "codex-typed-history"


# --- the settings ---


def test_without_settings_the_logs_go_to_the_state_directory(
    checkout, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state home"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    found = load_config().cloud
    shared = tmp_path / "state home" / "polylogue" / "cloud"
    assert (found.sessions, found.snapshots) == (
        *(shared / "sessions", shared / "snapshots"),
    )
    assert found.claude_projects == tmp_path / "claude" / "projects"
    # Whatever asks a provider is off until somebody turns it on.
    assert (found.codex_history, found.teleport) == (None, False)


@pytest.mark.parametrize(
    "value, message",
    [
        ([], "cloud must be an object"),
        ({"session": "/x"}, r"cloud: unknown field\(s\): session"),
        ({"snapshots": "relative"}, "cloud.snapshots must be an absolute path"),
        ({"codex_history": 1}, "cloud.codex_history must be an absolute path"),
        ({"teleport": "yes"}, "cloud.teleport must be a boolean"),
    ],
)
def test_a_wrong_setting_is_refused(checkout, value, message) -> None:
    path = Path(os.environ["AGENTCTL_CONFIG"])
    path.write_text(json.dumps(json.loads(path.read_text()) | {"cloud": value}))
    with pytest.raises(ConfigError, match=message):
        load_config()


# --- both providers, from the launch to the archive ---


def test_a_run_delivers_the_logs_of_both_providers_once(
    client, host, capsys, config
) -> None:
    row = launched(client, capsys, brief="the private task")
    client(CREATED)
    submit(capsys, "claude", brief="another private task")
    client(QUEUED)
    assert cloud("send", SESSION, "--message", "go on") == 0
    capsys.readouterr()
    host.thread(A, MCP, SEARCH)

    code, done = capture(capsys)
    assert (code, done["problems"], done["failure"]) == (0, [], None)
    assert host.asked() == [A]
    assert host.methods("codex", A) == [
        "agentctl-submissions",
        "codex exec --cloud --json",
        "codex-cloud-opaque-tools",
        "codex-mcp-observed",
        TYPED,
    ]
    assert host.methods("claude", SESSION) == ["agentctl-submissions"] * 2
    assert done["lines"] == 2
    lines = [path.read_text() for path in host.sessions.rglob("*.jsonl")]
    assert {json.loads(one)["session_id"] for one in lines} == {A, SESSION}
    # The one that is captured has all pages. Two messages are no conversation.
    assert (log_of(done, A)["state"], log_of(done, A)["reasons"]) == ("captured", [])
    claude = log_of(done, SESSION)
    assert (claude["state"], claude["reasons"]) == ("missing", ["reader_off"])
    for path in (host.sessions, host.snapshots):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    # The log is in the archive now, so its other copy can go.
    assert not codex_streams.path(config, row["id"]).exists()
    # Nothing that a person or an agent reads has the text of a message.
    assert "private" not in json.dumps(done)
    state = cloud_progress.folder(config)
    assert b"private" not in b"".join(path.read_bytes() for path in state.iterdir())

    before = host.files()
    code, again = capture(capsys)
    assert (code, again["new"], again["lines"], host.asked()) == (0, {}, 0, [])
    assert host.files() == before
    code, again = capture(capsys, "--all")
    assert (code, again["new"], host.asked(), host.files()) == (0, {}, [], before)


def test_a_dry_run_only_takes_inventory(client, host, capsys, config) -> None:
    launched(client, capsys)
    adopted(capsys, B)
    host.thread(A)
    state = {
        path: path.read_bytes()
        for path in config.state_dir.rglob("*")
        if path.is_file()
    }
    code, done = capture(capsys, "--all", "--dry-run")
    assert (code, done["dry_run"], host.asked()) == (0, True, [])
    assert not (host.root / "shared").exists()
    assert state == {
        path: path.read_bytes()
        for path in config.state_dir.rglob("*")
        if path.is_file()
    }
    assert done["new"] == {"agentctl-submissions": 1, "codex exec --cloud --json": 1}
    rows = {one["session_id"]: one for one in done["sessions"]}
    assert (rows[A]["read"], rows[B]["read"]) == ("now", "now")
    assert rows[A]["log"]["state"] == "partial"  # with what is here already
    assert rows[B]["log"]["reasons"] == ["not_read"]
    assert cloud("capture", "--all", "--dry-run") == 0
    text = capsys.readouterr().out
    assert "would be new: agentctl-submissions 1, codex exec --cloud --json 1" in text
    assert A in text and B in text
    # Without a reader it says what is out of reach, and why.
    host.uses(codex_history=None)
    _, done = capture(capsys, "--all", "--dry-run")
    assert log_of(done, B)["reasons"] == ["reader_off"]
    assert done["totals"]["readers"]["codex"] == {"off": True}


def test_the_list_and_the_details_say_whether_a_log_is_kept(
    client, host, capsys, monkeypatch
) -> None:
    launched(client, capsys)
    adopted(capsys, B)

    def listed(*argv: str) -> dict[str, Any]:
        assert cloud("list", *argv, "--json") == 0
        return json.loads(capsys.readouterr().out)

    # Before the first capture nobody can say it, and nothing is claimed.
    found = listed("--brief")
    assert (found["logs"], [one["log"] for one in found["sessions"]]) == (
        *(None, [None, None]),
    )
    assert cloud("show", A) == cloud("list") == 0
    assert "log" not in capsys.readouterr().out.replace("logged", "")
    host.thread(A, MCP, SEARCH)
    host.refuses(B, "too_large", "thread")
    capture(capsys)
    host.asked()
    found = listed("--brief")
    logs = {one["session_id"]: one["log"] for one in found["sessions"]}
    assert logs[A] == {
        "state": "captured",
        "as_of": logs[A]["as_of"],
        "text": "Its whole stored history is kept.",
    }
    assert logs[B]["text"] == "It could not be read: too large."
    assert (found["logs"]["captured"], found["logs"]["missing"]) == (1, 1)
    # A filter changes which sessions are shown, and not how many are kept.
    assert listed("--limit", "1")["logs"] == found["logs"]
    assert cloud("list") == 0
    text = capsys.readouterr().out
    assert "logs: 1 captured, 0 partial, 1 missing" in text
    assert "1 missing: It could not be read: too large." in text
    assert "claude: no reader is turned on" in text
    assert cloud("show", B) == 0
    text = capsys.readouterr().out
    assert "log: missing. It could not be read: too large." in text
    assert "failed, too large" in text and "next read after" in text
    assert host.asked() == []


# --- what makes a session worth another look ---


def test_a_thread_that_went_on_is_read_again(client, host, capsys, monkeypatch) -> None:
    launched(client, capsys)
    host.thread(A)
    capture(capsys)
    (first,) = [
        name
        for name, one in host.delivered("codex", A).items()
        if one["method"] == TYPED
    ]
    client(codex(STARTED, COMPLETED, thread=A))
    later(monkeypatch, seconds=5)
    assert cloud("send", A, "--message", "go on") == 0
    capsys.readouterr()
    host.thread(A, items=[*ENTRIES, ENTRIES[0] | {"turn_id": "turn-2"}])
    host.asked()
    before = host.files()
    _, done = capture(capsys)
    assert (host.asked(), done["new"][TYPED]) == ([A], 1)
    assert log_of(done, A)["state"] == "captured"
    # The older history stays beside the new one, as it was.
    after = host.files()
    assert {name: after[name] for name in before if "snapshots" in name} == {
        name: one for name, one in before.items() if "snapshots" in name
    }
    assert first in host.delivered("codex", A)


def test_a_quiet_thread_is_looked_at_less_and_less(host, capsys, monkeypatch) -> None:
    adopted(capsys, A)
    host.thread(A)
    capture(capsys)
    before = host.files()
    assert host.asked() == [A]
    later(monkeypatch, hours=23)
    _, done = capture(capsys)
    assert host.asked() == []
    later(monkeypatch, days=2)
    _, done = capture(capsys)
    # The same history a second time is no news, but the look counts.
    assert (host.asked(), done["new"], host.files()) == ([A], {}, before)
    later(monkeypatch, days=3)
    capture(capsys)
    assert host.asked() == []
    later(monkeypatch, days=4.5)
    capture(capsys)
    assert host.asked() == [A]


def test_a_running_thread_gives_a_new_log_when_it_has_grown(
    host, capsys, monkeypatch
) -> None:
    adopted(capsys, A)
    host.thread(A, running=True)
    _, done = capture(capsys)
    log = log_of(done, A)
    assert (log["state"], log["reasons"]) == ("partial", ["was_running"])
    assert host.asked() == [A]
    later(monkeypatch, minutes=50)
    capture(capsys)
    assert host.asked() == []
    later(monkeypatch, minutes=61)
    host.thread(A, items=[*ENTRIES, *ENTRIES])
    _, done = capture(capsys)
    assert (host.asked(), done["new"]) == ([A], {TYPED: 1})
    assert len(host.delivered("codex", A)) == 2
    assert log_of(done, A)["state"] == "captured"


def test_a_session_is_not_read_while_its_client_runs(
    client, host, capsys, config
) -> None:
    row = launched(client, capsys)
    host.thread(A)
    with cloud_receipts.exclusive(config, row["id"]):
        cloud_receipts.save(
            config,
            cloud_receipts.load(config, row["id"])
            | {"client": row["client"] | {"outcome": None}},
        )
        _, done = capture(capsys)
        assert (host.asked(), done["new"]) == ([], {"agentctl-submissions": 1})
        assert log_of(done, A)["reasons"] == ["followed"]


def test_a_long_turn_is_delivered_while_it_runs(
    client, host, capsys, config, monkeypatch
) -> None:
    row = launched(client, capsys)
    path = codex_streams.path(config, row["id"])
    whole = path.read_bytes()
    with cloud_receipts.exclusive(config, row["id"]):
        cloud_receipts.save(
            config,
            cloud_receipts.load(config, row["id"])
            | {"client": row["client"] | {"outcome": None, "ended_at": None}},
        )
        path.write_bytes(whole[:-30])
        later(monkeypatch, minutes=30)
        assert capture(capsys)[1]["new"] == {"agentctl-submissions": 1}
        later(monkeypatch, minutes=61)
        assert capture(capsys)[1]["new"] == {codex_streams.METHOD: 1}
        later(monkeypatch, minutes=90)
        assert capture(capsys)[1]["new"] == {}
    (about,) = [
        one
        for one in host.delivered("codex", A).values()
        if one["method"] == codex_streams.METHOD
    ]
    assert (about["running"], about["turn_id"]) == (True, row["id"])
    # At its end the whole one comes beside it.
    path.write_bytes(whole)
    host.thread(A)
    assert capture(capsys)[1]["new"] == {codex_streams.METHOD: 1, TYPED: 1}
    assert not path.exists()


# --- limits, interruptions and failures ---


def test_a_run_reads_only_so_many_and_the_next_one_goes_on(host, capsys) -> None:
    adopted(capsys, A, B, C)
    for thread in (A, B, C):
        host.thread(thread)
    _, done = capture(capsys, "--limit", "2")
    first = host.asked()
    assert (len(first), done["waiting"]) == (2, 1)
    _, done = capture(capsys, "--limit", "2")
    assert sorted(first + host.asked()) == [A, B, C]
    assert (done["waiting"], done["totals"]["captured"]) == (0, 3)


def test_an_interrupted_run_goes_on_where_it_was(host, capsys, monkeypatch) -> None:
    adopted(capsys, A, B, C)
    for thread in (A, B, C):
        host.thread(thread)
    read = cloud_capture.codex_history.read
    left = [2]

    def killed(*args: Any) -> list:
        if not left[0]:
            raise SystemExit(143)
        left[0] -= 1
        return read(*args)

    with monkeypatch.context() as patch:
        patch.setattr(cloud_capture.codex_history, "read", killed)
        with pytest.raises(SystemExit):
            cloud("capture")
    capsys.readouterr()
    first = host.asked()
    before = host.files()
    assert len(first) == 2
    code, done = capture(capsys)
    assert code == 0 and sorted(first + host.asked()) == [A, B, C]
    assert done["totals"]["captured"] == 3
    after = host.files()
    assert {name: after[name] for name in before if "snapshots" in name} == {
        name: one for name, one in before.items() if "snapshots" in name
    }


def test_what_was_delivered_before_a_crash_is_not_delivered_again(
    host, capsys, config
) -> None:
    adopted(capsys, A)
    host.thread(A)
    capture(capsys)
    before = host.files()
    for path in cloud_progress.folder(config).iterdir():
        path.unlink()  # the archive was written, and the progress was not
    code, done = capture(capsys)
    assert (code, done["new"], host.files()) == (0, {}, before)


def test_a_run_ends_with_its_time(host, capsys) -> None:
    adopted(capsys, A)
    host.thread(A)
    code, done = capture(capsys, "--minutes", "0")
    assert (code, done["out_of_time"], host.asked()) == (0, True, [])
    assert (
        "goes on from here"
        in (cloud("capture", "--minutes", "0"), capsys.readouterr().out)[1]
    )
    assert capture(capsys)[1]["totals"]["captured"] == 1


def test_a_full_disk_ends_the_run_and_loses_nothing(
    client, host, capsys, config, monkeypatch
) -> None:
    row = launched(client, capsys)
    host.thread(A)
    publish, left = cloud_archive.atomic_publish_at, [3]

    def full(*args: Any, **more: Any) -> bool:
        if not left[0]:
            raise OSError(errno.ENOSPC, "No space left on device")
        left[0] -= 1
        return publish(*args, **more)

    with monkeypatch.context() as patch:
        patch.setattr(cloud_archive, "atomic_publish_at", full)
        code, done = capture(capsys)
    assert code == exits.EXIT_SUBSTRATE
    assert "No space left on device" in done["failure"]
    assert codex_streams.path(config, row["id"]).exists()  # it is needed again
    assert len(host.delivered("codex", A)) == 1
    code, done = capture(capsys)
    assert (code, log_of(done, A)["state"]) == (0, "captured")
    assert host.methods("codex", A) == [
        *("agentctl-submissions", "codex exec --cloud --json", TYPED),
    ]
    assert not codex_streams.path(config, row["id"]).exists()


def test_a_reader_that_stops_is_one_statement(host, capsys, monkeypatch) -> None:
    adopted(capsys, A, B)
    for thread in (A, B):
        host.refuses(thread, "managed_settings")
    code, done = capture(capsys)
    # Said at once and once. No thread is to blame for it.
    assert (code, done["notices"]) == (3, ["codex: managed_settings"])
    assert len(host.asked()) == 1
    reader = done["totals"]["readers"]["codex"]
    since = reader["failing_since"]
    assert (reader["reason"], reader["again_at"]) == ("managed_settings", None)
    assert done["totals"]["missing_because"] == {"not_read": 2}
    later(monkeypatch, days=2)
    code, done = capture(capsys)
    assert (code, done["notices"], len(host.asked())) == (0, [], 1)
    reader = done["totals"]["readers"]["codex"]
    assert (reader["failing_since"], reader["failures"]) == (since, 2)
    assert cloud("capture") == 0
    said = capsys.readouterr().out
    assert "codex: nothing could be read for 2d: managed settings" in said
    host.asked()
    # A later success ends it.
    for thread in (A, B):
        host.thread(thread)
    code, done = capture(capsys)
    assert (code, len(host.asked()), done["totals"]["captured"]) == (0, 2, 2)
    assert "reason" not in done["totals"]["readers"]["codex"]


def test_an_expired_login_is_told_if_it_lasts(host, capsys, monkeypatch) -> None:
    adopted(capsys, A)
    host.refuses(A, "login_expired")
    assert capture(capsys)[0] == 0
    later(monkeypatch, hours=5)
    assert capture(capsys)[0] == 0
    later(monkeypatch, hours=7)
    code, done = capture(capsys)
    assert (code, done["notices"]) == (3, ["codex: login_expired"])
    later(monkeypatch, hours=8)
    assert capture(capsys)[0] == 0
    assert host.asked() == [A] * 4  # no request goes out, so each run may look


def test_a_provider_that_refuses_is_left_alone_for_longer_and_longer(
    host, capsys, monkeypatch
) -> None:
    adopted(capsys, A)
    host.refuses(A, "rate_limited")
    capture(capsys)
    assert host.asked() == [A]
    capture(capsys)
    later(monkeypatch, minutes=29)
    capture(capsys)
    assert host.asked() == []
    later(monkeypatch, minutes=31)
    capture(capsys)
    assert host.asked() == [A]
    later(monkeypatch, minutes=31 + 59)
    capture(capsys)
    assert host.asked() == []
    # A person who asks for one session gets an answer now.
    host.thread(A)
    _, done = capture(capsys, A)
    assert (host.asked(), done["totals"]["captured"]) == ([A], 1)


def test_one_thread_cannot_keep_the_reader_from_the_others(
    host, capsys, monkeypatch
) -> None:
    adopted(capsys, A, B)
    host.refuses(A, "access_refused")
    host.refuses(B, "access_refused")
    capture(capsys)
    (refused,) = host.asked()
    other = B if refused == A else A
    host.thread(other)
    later(monkeypatch, hours=1)
    code, done = capture(capsys)
    # The one that failed waits for its turn, and now the fault is its own.
    assert host.asked() == [other, refused]
    assert (code, log_of(done, other)["state"]) == (0, "captured")
    log = log_of(done, refused)
    assert (log["reasons"], log["trouble"]) == (["access_refused"], "access_refused")
    assert "reason" not in done["totals"]["readers"]["codex"]


def test_a_lost_thread_is_a_state_of_its_own(host, capsys, monkeypatch) -> None:
    adopted(capsys, A, B)
    host.thread(B)
    code, done = capture(capsys)
    assert (code, sorted(host.asked())) == (0, [A, B])
    log = log_of(done, A)
    assert (log["state"], log["reasons"]) == ("missing", ["not_found"])
    assert done["totals"] | {"as_of": 0, "readers": 0} == {
        **{"as_of": 0, "captured": 1, "partial": 0, "missing": 1},
        **{"missing_because": {"not_found": 1}, "readers": 0},
    }
    assert host.delivered("codex", A) == {}
    # The distance to the next try doubles.
    for hours, asked in ((0.9, []), (1.1, [A]), (3, []), (3.2, [A]), (7, [])):
        later(monkeypatch, hours=hours)
        capture(capsys)
        assert [one for one in host.asked() if one == A] == asked, hours


def test_one_thread_with_a_damaged_archive_does_not_stop_the_others(
    host, capsys
) -> None:
    adopted(capsys, A, B)
    host.thread(A)
    host.thread(B)
    folder = host.snapshots / "codex" / A
    folder.mkdir(parents=True)
    name = "20260105T100000Z-0123456789ab.jsonl"
    (folder / name).write_text("{}\n")
    (folder / f"{name}.json").write_text("{")
    code, done = capture(capsys)
    assert (code, log_of(done, B)["state"]) == (0, "captured")
    assert log_of(done, A)["reasons"] == ["archive_damaged"]
    (problem,) = done["problems"]
    assert problem["reason"] == "archive_damaged" and A in problem["detail"]
    assert sorted(path.name for path in folder.iterdir()) == [name, f"{name}.json"]


def test_a_session_in_many_sources_is_one_session(client, host, capsys) -> None:
    launched(client, capsys)
    exported(host.root / "exports")
    Collected(host).add(A, MCP, SEARCH)
    host.uses(codex_exports=host.root / "exports")
    host.thread(A)
    _, done = capture(capsys)
    # The collected history is as new as the last turn, so nobody is asked.
    assert (host.asked(), len(done["sessions"]), done["without_receipt"]) == ([], 1, [])
    assert host.methods("codex", A) == [
        *("agentctl-submissions", "codex exec --cloud --json"),
        *("codex-cloud-opaque-tools", "codex-export", TYPED),
    ]
    assert done["totals"]["captured"] == 1
    before = host.files()
    assert capture(capsys)[1]["new"] == {} and host.files() == before


def test_a_limit_of_none_asks_nobody(host, capsys) -> None:
    adopted(capsys, A)
    host.thread(A)
    _, done = capture(capsys, "--limit", "0")
    assert (host.asked(), done["waiting"]) == ([], 1)


def test_a_read_that_was_cut_by_the_time_of_the_run_is_no_failure(
    host, capsys, monkeypatch
) -> None:
    adopted(capsys, A)

    def slow(program: str, thread: str, seconds: float) -> list:
        raise cloud_archive.Unread("too_slow")

    monkeypatch.setattr(cloud_capture.codex_history, "read", slow)
    _, done = capture(capsys, "--minutes", "1")
    assert (done["out_of_time"], log_of(done, A)["reasons"]) == (True, ["not_read"])
    _, done = capture(capsys)
    assert (done["out_of_time"], log_of(done, A)["reasons"]) == (False, ["too_slow"])


def test_the_progress_is_private(host, capsys, config) -> None:
    capture(capsys)
    folder = cloud_progress.folder(config)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert {stat.S_IMODE(path.stat().st_mode) for path in folder.iterdir()} == {0o600}


def test_only_one_run_at_a_time(host, capsys, config) -> None:
    with flock(cloud_receipts.directory(config) / "capture.lock"):
        assert cloud("capture") == exits.EXIT_REFUSED
        assert "another capture is running" in capsys.readouterr().err
        assert cloud("capture", "--if-idle") == 0
        assert cloud("capture", "--dry-run") == 0


# --- what was collected before ---


def test_a_message_that_was_collected_before_is_not_delivered_twice(
    client, host, capsys, config
) -> None:
    client(CREATED)
    _, row = submit(capsys, "claude", brief="the task")
    client(QUEUED)
    sent = []
    for message in ("again", "again", "other"):
        assert (
            cloud("send", SESSION, "--message", message, "--key", str(len(sent))) == 0
        )
        sent.append(json.loads(capsys.readouterr().out))
    folder = host.root / "collected"
    folder.mkdir()
    own = {
        one["id"]: json.loads(
            (
                config.state_dir / "cloud" / "submissions" / f"{one['id']}.jsonl"
            ).read_text()
        )
        for one in (row, *sent)
    }
    # Another tool has the task and one of two equal messages, in its own form.
    for number, one in enumerate((row, sent[1])):
        text = own[one["id"]] | {"compaction_seen": False}
        del text["turn_id"]
        (folder / f"{number}.json").write_text(json.dumps(text))
    (folder / "damaged.json").write_text(
        json.dumps(own[row["id"]] | {"sha256": "0" * 64})
    )
    host.uses(submissions=folder)
    _, done = capture(capsys)
    assert done["new"] == {"agentctl-submissions": 4}
    texts = [
        json.loads((host.snapshots / "claude" / SESSION / name).read_text())["text"]
        for name in host.delivered("claude", SESSION)
    ]
    task, *messages = sorted(texts, key=len, reverse=True)
    assert "the task" in task and sorted(messages) == ["again", "again", "other"]
    assert [one["reason"] for one in done["problems"]] == ["submission_unreadable"]


def test_a_text_that_nobody_has_is_a_gap(client, host, capsys, config) -> None:
    client(CREATED)
    _, row = submit(capsys, "claude")
    path = config.state_dir / "cloud" / "submissions" / f"{row['id']}.jsonl"
    text = path.read_bytes()
    path.unlink()
    _, done = capture(capsys)
    (session,) = done["sessions"]
    assert session["gaps"] == ["submission_text_not_kept"]
    # The text outlives its receipt, and it still comes to the archive.
    path.write_bytes(text)
    (config.state_dir / "cloud" / f"{row['id']}.json").unlink()
    _, done = capture(capsys)
    (session,) = done["without_receipt"]
    assert (session["new"], session["gaps"]) == ({"agentctl-submissions": 1}, [])


NO_COUNT = dict.fromkeys(USAGE, 0)


def aged(config, row: dict[str, Any], *without: str) -> Path:
    """The receipt as an earlier AgentCTL wrote it, which had no such fields."""
    path = cloud_receipts.directory(config) / f"{row['id']}.json"
    record = json.loads(path.read_text())
    for name in ("usage", "usage_gap", *without):
        del record[name]
    path.write_text(json.dumps(record))
    return path


def test_an_older_receipt_gets_the_counters_of_its_turn(
    client, host, capsys, config
) -> None:
    row = launched(client, capsys)
    path = aged(config, row)
    assert cloud("ack", row["id"], "--json") == 0
    capsys.readouterr()
    before = path.read_bytes()
    # A dry run finds them and leaves the receipt alone.
    assert capture(capsys, "--dry-run")[1]["counted"] == 1
    assert path.read_bytes() == before
    _, done = capture(capsys)
    assert (done["counted"], done["lines"]) == (1, 1)
    record = json.loads(path.read_text())
    assert (record["usage"], record["usage_gap"]) == (row["usage"], None)
    (line,) = [one.read_text() for one in host.sessions.rglob("*.jsonl")]
    (turn,) = json.loads(line)["turns"]
    assert turn["usage"] == row["usage"] and "usage" not in turn["gaps"]
    # They say nothing new of the session, and nobody asks for them again.
    assert cloud("show", row["id"], "--json") == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["attention"]["reason"] == "acknowledged"
    before = path.read_bytes()
    _, done = capture(capsys, "--all")
    assert (done["counted"], done["lines"], path.read_bytes()) == (0, 0, before)


@pytest.mark.parametrize(
    "events, scope, gap",
    [
        ([STARTED, COMPLETED], "unknown", None),  # an unknown version
        ([STARTED, COMPLETED | {"usage": NO_COUNT}], None, "zero_placeholder"),
        ([STARTED], None, None),  # the client broke off
    ],
)
def test_what_an_older_turn_does_not_say_stays_unknown(
    client, host, capsys, config, events, scope, gap
) -> None:
    row = launched(client, capsys, A, *events)
    path = aged(config, row, "client_version")
    before = path.read_bytes()
    _, done = capture(capsys)
    assert done["counted"] == (1 if scope else 0)
    record = json.loads(path.read_text())
    if scope or gap:
        usage = record["usage"]
        assert (usage and usage["scope"], record["usage_gap"]) == (scope, gap)
    else:
        assert path.read_bytes() == before
    assert capture(capsys)[1]["counted"] == 0


def test_a_receipt_in_use_gets_its_counters_later(client, host, capsys, config) -> None:
    row = launched(client, capsys)
    path = aged(config, row)
    with cloud_receipts.exclusive(config, row["id"]):
        assert capture(capsys)[1]["counted"] == 0
    assert "usage" not in json.loads(path.read_text())
    assert capture(capsys)[1]["counted"] == 1


def spoken(number: int, text: str) -> dict[str, Any]:
    """A user message as an entry of a typed history."""
    item = {"type": "user", "id": f"u{number}", "client_id": None}
    return ENTRIES[0] | {"item": item | {"content": [{"text": text}]}}


def test_a_text_that_only_the_typed_history_has_is_not_called_lost(
    client, host, capsys, config
) -> None:
    task = launched(client, capsys, brief="from a script")
    client(codex(STARTED, COMPLETED, thread=A))
    sent = []
    for message in ("- one more", "never read"):
        assert cloud("send", A, "--message", message, "--json") == 0
        sent.append(json.loads(capsys.readouterr().out))
    folder = config.state_dir / "cloud" / "submissions"
    texts = {
        one["id"]: json.loads((folder / f"{one['id']}.jsonl").read_text())["text"]
        for one in (task, *sent)
    }
    for path in folder.iterdir():
        path.unlink()  # as if these receipts were older than the kept texts
    _, done = capture(capsys, "--limit", "0")
    assert done["sessions"][0]["gaps"] == ["submission_text_not_kept"]
    # The history of the thread has the task and one of the two messages.
    said = [spoken(1, texts[task["id"]]), spoken(2, texts[sent[0]["id"]])]
    host.thread(A, items=[*said, *ENTRIES[1:]])
    _, done = capture(capsys)
    assert done["sessions"][0]["gaps"] == [
        *("submission_text_not_kept", "submission_text_only_in_history"),
    ]
    host.thread(A, items=[*said, *ENTRIES[1:], spoken(3, texts[sent[1]["id"]])])
    before = host.files()
    _, done = capture(capsys, A)
    assert done["sessions"][0]["gaps"] == ["submission_text_only_in_history"]
    # That says where it is. It makes no submission of it.
    added = [name for name in host.files() if name not in before]
    assert len(added) == 2 and all("codex" in name for name in added)
    assert "agentctl-submissions" not in host.methods("codex", A)
    capture(capsys)
    assert capture(capsys)[1]["sessions"][0]["gaps"] == [
        "submission_text_only_in_history"
    ]


def test_a_thread_that_opens_otherwise_does_not_hold_the_task(
    client, host, capsys, config
) -> None:
    row = launched(client, capsys)
    (config.state_dir / "cloud" / "submissions" / f"{row['id']}.jsonl").unlink()
    host.thread(A, items=[spoken(1, "Something else"), *ENTRIES[1:]])
    _, done = capture(capsys)
    assert done["sessions"][0]["gaps"] == ["submission_text_not_kept"]


OBSERVED = 1767607200000000000


def exported(folder: Path, thread: str = A, **changes: Any) -> Path:
    """An export as the operator's tool leaves it. All values are invented."""
    text = changes.pop(
        "text",
        "# Codex conversation\n\n## User\n\nPrivate question\n\n## Assistant\n\nYes\n",
    ).encode()
    name = changes.pop("name", OBSERVED)
    path = folder / thread / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text)
    about = {
        "provider": "codex",
        "session_id": thread,
        "source": "codex-cli 0.180.0 /export",
        "observed_unix_ns": name,
        "sha256": hashlib.sha256(text).hexdigest(),
        "source_job": 1,
        "disconnected": False,
        "coverage": "rendered, completeness unknown",
        "filename": path.name,
        "bytes": len(text),
        "heading_counts": {"User": 1, "Assistant": 1, "Activity": 0},
        "git_head_mentioned": True,
    } | changes
    path.with_suffix(".meta.json").write_text(json.dumps(about))
    (path.parent / ".lock").touch()
    return path


def test_an_export_that_was_made_before_is_delivered_as_it_is(host, capsys) -> None:
    adopted(capsys, A)
    folder = host.root / "exports"
    path = exported(folder, disconnected=True)
    originals = {one: one.read_bytes() for one in folder.rglob("*") if one.is_file()}
    host.uses(codex_exports=folder, codex_history=None)
    _, done = capture(capsys)
    ((name, about),) = host.delivered("codex", A).items()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert name == f"20260105T100000Z-{digest[:12]}.md"
    assert (host.snapshots / "codex" / A / name).read_bytes() == path.read_bytes()
    assert about == {
        "schema": "hosted-snapshot/1",
        "provider": "codex",
        "session_id": A,
        "retrieved_at": "2026-01-05T10:00:00Z",
        "digest": f"sha256:{digest}",
        "client": {"name": "codex-cli", "version": "0.180.0"},
        "method": "codex-export",
        "evidence": about["evidence"],
        "disconnected": True,
    }
    assert about["evidence"].startswith("rendered, completeness unknown. ")
    assert "Tool calls are missing" in about["evidence"]
    assert "are not recorded" in about["evidence"]
    log = log_of(done, A)
    assert (log["state"], log["reasons"]) == ("partial", ["rendered"])
    before = host.files()
    assert capture(capsys)[1]["new"] == {}
    assert host.files() == before
    assert originals == {
        one: one.read_bytes() for one in folder.rglob("*") if one.is_file()
    }


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"sha256": "0" * 64}, "export_digest_differs"),
        ({"session_id": B}, "export_names_something_else"),
        ({"filename": "1.md"}, "export_names_something_else"),
        ({"observed_unix_ns": 1}, "export_names_something_else"),
        ({"bytes": 1}, "export_unfinished"),
    ],
)
def test_an_export_that_does_not_agree_is_a_gap(host, capsys, changes, reason) -> None:
    adopted(capsys, A)
    path = exported(host.root / "exports", **changes)
    host.uses(codex_exports=host.root / "exports", codex_history=None)
    code, done = capture(capsys)
    (session,) = done["sessions"]
    assert (code, session["gaps"], done["new"]) == (0, [reason], {})
    assert host.delivered("codex", A) == {}
    # Once the source is right, the gap is closed.
    exported(host.root / "exports", name=int(path.stem))
    _, done = capture(capsys)
    assert (done["sessions"][0]["gaps"], done["new"]) == ([], {"codex-export": 1})


def test_half_an_export_is_a_gap(host, capsys) -> None:
    folder = host.root / "exports"
    exported(folder, A).with_suffix(".meta.json").unlink()
    exported(folder, B).unlink()
    exported(folder, C).with_suffix(".meta.json").write_text("{")
    host.uses(codex_exports=folder)
    _, done = capture(capsys)
    assert {one["session_id"]: one["gaps"] for one in done["without_receipt"]} == {
        A: ["export_without_description"],
        B: ["export_unfinished"],
        C: ["export_description_unreadable"],
    }


def test_a_source_that_is_gone_does_not_stop_the_others(host, capsys) -> None:
    exported(host.root / "exports")
    host.uses(
        codex_exports=host.root / "exports",
        submissions=host.root / "nowhere",
        codex_manifest=host.root / "nowhere.json",
    )
    code, done = capture(capsys)
    assert (code, done["new"]) == (0, {"codex-export": 1})
    assert [(one["source"], one["reason"]) for one in done["problems"]] == [
        ("submissions", "source_unreadable"),
        ("histories", "source_unreadable"),
    ]


class Collected:
    """Histories that a tool of the operator's read before, with a manifest."""

    def __init__(self, host: Host) -> None:
        self.root, self.rows = host.root / "collected", []
        (self.root / "opaque").mkdir(parents=True)
        host.uses(
            codex_manifest=self.root / "manifest.json",
            codex_tools=self.root / "opaque",
        )

    def add(self, thread: str, *tools: dict, name: str = "", **row: Any) -> Path:
        path = self.root / f"{name or thread}.json"
        # The tool had its own way to write JSON, and no line end.
        path.write_text(json.dumps(history(session_id=thread), indent=None))
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.rows.append(
            {
                "session_id": thread,
                "path": str(path),
                "sha256": digest,
                "size": path.stat().st_size,
                "turns": 1,
                "counts": {"user": 1},
                "mcp_path": None,
                "mcp_sha256": None,
                "mcp_count": 0,
            }
            | row
        )
        if tools:
            document = opaque(list(tools), session_id=thread)
            (self.root / "opaque" / f"{thread}.json").write_text(json.dumps(document))
        self.save()
        return path

    def calls(self, thread: str, *found: dict[str, Any]) -> None:
        path = self.root / f"{thread}-calls.json"
        document = {
            "schema": "codex-mcp-observed/1",
            "session_id": thread,
            "provider": "codex",
            "status": "inferred_fields",
            "items": list(found),
        }
        path.write_text(json.dumps(document))
        self.rows[-1] |= {
            "mcp_path": path.name,  # beside the manifest
            "mcp_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "mcp_count": len(found),
        }
        self.save()

    def save(self) -> None:
        (self.root / "manifest.json").write_text(json.dumps(self.rows))


CALL = {
    **{"turn_id": "turn-1", "ordinal": 2, "category": "mcp"},
    **{"started_at_ms": 30, "completed_at_ms": None, "bytes": 3},
    **{"tool_sha256": "0" * 64, "server": "codex_apps", "tool": "notes__search"},
    **{"tool_label": "search", "candidate_id": "1", "arguments": {}, "content": []},
    "structured": None,
}


def test_the_histories_of_a_manifest_are_delivered_with_their_tools(
    host, capsys
) -> None:
    adopted(capsys, A, B)
    collected = Collected(host)
    path = collected.add(A, MCP, SEARCH)
    collected.calls(A, CALL)
    collected.add(B, name="older", sha256="0" * 64)
    collected.rows.pop()  # an earlier reading that the manifest does not name
    collected.add(B)
    originals = {
        one: one.read_bytes() for one in collected.root.rglob("*") if one.is_file()
    }
    _, done = capture(capsys)
    found = host.delivered("codex", A)
    assert host.methods("codex", A) == [
        *("codex-cloud-opaque-tools", "codex-mcp-observed", TYPED),
    ]
    by = {about["method"]: (name, about) for name, about in found.items()}
    name, about = by[TYPED]
    assert (host.snapshots / "codex" / A / name).read_bytes() == path.read_bytes()
    assert about["client"] == {"name": "codex-cloud-client", "version": "rust-v0.180.0"}
    assert "Read earlier by a tool of the operator's" in about["evidence"]
    assert "completeness" not in about
    for method in ("codex-cloud-opaque-tools", "codex-mcp-observed"):
        assert by[method][1]["base_digest"] == about["digest"]
    assert host.methods("codex", B) == [TYPED]
    # A thread without its undecoded records says so. It is not read again.
    rows = {one["session_id"]: one for one in done["sessions"]}
    assert (rows[A]["gaps"], rows[B]["gaps"]) == ([], ["no_tool_records"])
    assert (host.asked(), done["totals"]["captured"]) == ([], 2)
    before = host.files()
    assert capture(capsys, "--all")[1]["new"] == {}
    assert host.files() == before
    assert originals == {
        one: one.read_bytes() for one in collected.root.rglob("*") if one.is_file()
    }


def test_a_tool_file_of_another_history_is_not_delivered(host, capsys) -> None:
    adopted(capsys, A)
    collected = Collected(host)
    collected.add(A, MCP | {"ordinal": 4})
    collected.calls(A, CALL | {"started_at_ms": 31})
    _, done = capture(capsys)
    assert host.methods("codex", A) == [TYPED]
    assert done["sessions"][0]["gaps"] == [
        *("tool_calls_do_not_fit", "tool_records_do_not_fit"),
    ]
    # The right ones close both gaps.
    collected.rows.clear()
    collected.add(A, MCP)
    collected.calls(A, CALL)
    _, done = capture(capsys)
    assert done["sessions"][0]["gaps"] == []
    assert done["new"] == {"codex-cloud-opaque-tools": 1, "codex-mcp-observed": 1}


def test_a_tool_file_of_a_longer_history_says_so(host, capsys) -> None:
    collected = Collected(host)
    collected.add(A)
    document = opaque([MCP], session_id=A, history_length=70)
    (collected.root / "opaque" / "one.jsonl").write_text(json.dumps(document))
    capture(capsys)
    (evidence,) = [
        one["evidence"]
        for one in host.delivered("codex", A).values()
        if one["method"] == "codex-cloud-opaque-tools"
    ]
    assert f"with a history of 70 entries, not {len(ENTRIES)}" in evidence


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"sha256": "0" * 64}, "history_digest_differs"),
        ({"size": 1}, "history_digest_differs"),
        ({"path": "/nowhere/history.json"}, "history_file_unreadable"),
        ({"session_id": B}, "history_names_another_session"),
    ],
)
def test_a_history_that_does_not_agree_is_a_gap(host, capsys, change, reason) -> None:
    collected = Collected(host)
    collected.add(A, **change)
    code, done = capture(capsys)
    (session,) = done["without_receipt"]
    assert (code, session["gaps"], done["new"]) == (0, [reason], {})


def test_two_histories_for_one_thread_are_no_choice(host, capsys) -> None:
    collected = Collected(host)
    collected.add(A)
    collected.add(A, name="second")
    _, done = capture(capsys)
    assert done["without_receipt"][0]["gaps"] == ["history_named_twice"]


@pytest.mark.parametrize(
    "form",
    [
        lambda rows: json.dumps({"generated": "x", "threads": rows}),
        lambda rows: "".join(json.dumps(row) + "\n" for row in rows),
        lambda rows: json.dumps(
            [row | {"sha256": "sha256:" + row["sha256"]} for row in rows]
        ),
    ],
)
def test_the_manifest_can_have_other_forms(host, capsys, form) -> None:
    collected = Collected(host)
    collected.add(A)
    collected.add(B)
    (collected.root / "manifest.json").write_text(form(collected.rows))
    assert capture(capsys)[1]["new"] == {TYPED: 2}


@pytest.mark.parametrize("text", ["", "{", "7", '{"a": [], "b": []}', '[{"path": 1}]'])
def test_a_manifest_of_another_form_is_a_visible_problem(host, capsys, text) -> None:
    Collected(host)
    (host.root / "collected" / "manifest.json").write_text(text)
    _, done = capture(capsys)
    assert [one["reason"] for one in done["problems"]] == ["manifest_unreadable"]


def test_logs_count_by_their_time_in_whatever_order_they_come(host, config) -> None:
    capture = cloud_capture.Capture(config, dry=True, seconds=None)
    at = datetime(2026, 1, 5, 10, tzinfo=UTC)
    for day in (3, 1, 2):
        content = cloud_archive.Content.of_bytes(str(day).encode())
        found = at + timedelta(days=day), ".jsonl", content, {"method": TYPED}
        capture.deliver(cloud_archive.Log("codex", A, *found))
    logs = capture.stored(("codex", A), TYPED)
    assert [log.content.bytes() for log in logs] == [b"1", b"2", b"3"]


def test_a_history_from_before_the_last_turn_is_read_anew(host, client, capsys) -> None:
    launched(client, capsys)
    collected = Collected(host)
    path = collected.add(A)
    os.utime(path, (0, 1767607200))
    host.thread(A, items=[*ENTRIES, *ENTRIES])
    _, done = capture(capsys)
    assert host.asked() == [A]
    assert done["new"][TYPED] == 2
    assert log_of(done, A)["state"] == "captured"
