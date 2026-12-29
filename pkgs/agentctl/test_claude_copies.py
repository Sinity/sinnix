"""Copies of hosted Claude sessions, with made-up files of a local history."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import test_cloud
import test_cloud_capture
from agentctl import claude_copies, cloud_capture, cloud_submissions
from agentctl.config import load_config
from test_cloud import CREATED, cloud, submit
from test_cloud_capture import capture, later, log_of
from test_cloud_follow import QUEUED, SESSION

checkout, client = test_cloud.checkout, test_cloud.client
host = test_cloud_capture.host

OTHER = "session_01Other"
METHOD = claude_copies.METHOD


class Now:
    """The start of the running test. The copies are made an hour after it."""

    at = datetime.now(UTC)


def stamp(minute: float) -> str:
    moment = Now.at + timedelta(minutes=minute)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def record(kind: str, number: int, *, here: bool = False, **more: Any) -> dict:
    """One record. It is a hosted one unless it comes from ``here``."""
    found = {
        "type": kind,
        "uuid": f"{'local' if here else 'hosted'}-{number}",
        "timestamp": 60 + number if here else number / 10,  # in minutes, see raw
        "version": "2.1.355" if here else "2.1.300",
        "sessionId": "00000000-0000-4000-8000-000000000001",
    }
    return found | ({} if here else {"remoteSourced": True}) | more


def said(number: int, text: str, **more: Any) -> dict:
    message = {"role": "user", "content": text}
    return record("user", number, message=message, **more)


def answer(number: int, text: str, **more: Any) -> dict:
    message = {"role": "assistant", "content": [{"type": "text", "text": text}]}
    return record("assistant", number, message=message, **more)


def queued(number: int, prompt: Any, mode: Any = "prompt") -> dict:
    attachment = {"type": "queued_command", "prompt": prompt, "commandMode": mode}
    return record("attachment", number, attachment=attachment)


def bound(session: str = SESSION, **more: Any) -> dict:
    """The record that ties a copy to its hosted session. Each copy has its own."""
    attachment = {
        "type": "remote_session_change",
        "url": f"https://claude.ai/code/{session}",
        "requestSessionId": os.urandom(4).hex(),
    }
    return record("attachment", 99, attachment=attachment, **more)


RESUMED = record("system", 0, here=True, subtype="informational", content="Resumed")
COMPACTED = [
    record(
        "system",
        10,
        subtype="compact_boundary",
        compactMetadata={"cumulativeDroppedTokens": 12000},
    ),
    said(11, "They asked: the task, then go on.", isCompactSummary=True),
    record(
        "system",
        1,
        here=True,
        subtype="informational",
        content="Loaded from the session's last compaction, so the messages it "
        "summarized aren't here.",
    ),
]
# What AgentCTL sends for this brief, and thus the first message of the session.
TASK = cloud_submissions.task("Test/project", "the task", None)
TALK = [said(1, TASK), answer(2, "Done.")]


def raw(*records: dict) -> bytes:
    """These records as a file, with times that count from the start of the test."""
    lines = []
    for one in records:
        if isinstance(minute := one.get("timestamp"), int | float):
            one = one | {"timestamp": stamp(minute)}
        lines.append(json.dumps(one, separators=(",", ":")) + "\n")
    return "".join(lines).encode()


def read(*records: dict) -> claude_copies.Copy:
    return claude_copies.read(raw(*records).splitlines(keepends=True))


class Claude:
    """Claude's local history on the made-up machine, with some clones in it."""

    def __init__(self, root: Path) -> None:
        self.root, self.clones = root / "claude" / "projects", root / "clones.d"

    def add(
        self,
        *records: dict,
        name: str = "copy",
        tail: bytes = b"",
        checkout: Path | None = None,
    ) -> Path:
        folder = claude_copies.project(checkout or self.clones / "one")
        path = self.root / folder / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw(*records) + tail)
        return path


@pytest.fixture
def claude(host, monkeypatch) -> Claude:
    monkeypatch.setattr(Now, "at", datetime.now(UTC))
    found = Claude(host.root)
    host.uses(claude_projects=found.root, claude_clones=[str(found.clones)])
    return found


def launched(client, capsys, *messages: str, brief: str = "the task") -> dict:
    """A session of ours with these later messages, all confirmed now."""
    client(CREATED)
    _, row = submit(capsys, "claude", brief=brief)
    client(QUEUED)
    for number, message in enumerate(messages):
        assert cloud("send", SESSION, "--message", message, "--key", str(number)) == 0
    capsys.readouterr()
    return row


def about(host, session: str = SESSION) -> dict[str, Any]:
    """The description of the only copy of this session."""
    found = host.delivered("claude", session).values()
    (one,) = [one for one in found if one["method"] == METHOD]
    return one


# --- what a file of the local history is ---


def test_a_copy_is_told_by_one_hosted_record_with_the_address() -> None:
    copy = read(*TALK, bound(), RESUMED)
    assert (copy.sessions, copy.hosted, copy.local) == ((SESSION,), 3, 1)
    assert (copy.version, copy.compacted, copy.answered_here) == (
        *("2.1.355", False, False),
    )
    assert claude_copies.messages([copy]) == [cloud_submissions.plain(TASK)]
    assert copy.made == datetime.fromisoformat(stamp(60))
    # Claude has two spellings for one session.
    assert read(bound("cse_01X")).sessions == ("session_01X",)
    assert read(bound(), bound(OTHER)).sessions == (SESSION, OTHER)
    # In an ordinary transcript the same attachment binds nothing.
    ordinary = read(*TALK, bound(remoteSourced=False))
    assert (ordinary.sessions, ordinary.hosted) == ((), 2)


def test_two_copies_of_one_history_are_told_to_be_equal() -> None:
    first = read(*TALK, bound(), RESUMED)
    second = read(
        *(one | {"sessionId": "another", "version": "3"} for one in TALK),
        *(bound(), RESUMED, answer(9, "Here.", here=True)),
    )
    assert first.history == second.history
    assert not first.answered_here and second.answered_here
    for other in (
        *([*TALK, said(3, "more")], TALK[:1], TALK[::-1]),
        *([TALK[0] | {"uuid": "x"}, TALK[1]], [said(1, "another task"), TALK[1]]),
    ):
        assert read(*other, bound()).history != first.history


def test_a_copy_says_whether_its_last_turn_has_ended() -> None:
    call = {"type": "tool_use", "id": "t", "name": "Bash", "input": {}}
    result = {"type": "tool_result", "tool_use_id": "t", "content": "private"}
    asks = answer(3, "") | {"message": {"role": "assistant", "content": [call]}}
    gets = said(4, "") | {"message": {"role": "user", "content": [result]}}
    assert read(*TALK).ended
    assert not read(TALK[0]).ended
    assert not read(*TALK, asks).ended
    assert not read(*TALK, asks, gets).ended
    assert read(*TALK, asks, gets, answer(5, "Done.")).ended
    # A message that waits starts another turn. A notice does not.
    assert not read(*TALK, queued(6, "more")).ended
    assert read(*TALK, queued(6, "over", "task-notification")).ended
    # Neither a subagent nor the local session speaks for the hosted one.
    assert read(*TALK, asks | {"isSidechain": True}).ended
    assert read(*TALK, bound(), answer(7, "x", here=True)).ended


def test_a_queued_message_counts_once_and_a_notice_never() -> None:
    copy = read(
        said(1, "first"),
        queued(2, "with  a\nmirror"),
        said(3, "with a mirror"),
        queued(4, [{"type": "text", "text": "in blocks"}]),
        queued(5, "a build has ended", "task-notification"),
        queued(6, "new kind", "another-mode"),
        queued(7, "no kind", None),
        queued(8, "first"),
        queued(9, "first"),
    )
    # One of the two has its mirror in the first message.
    assert claude_copies.messages([copy]) == [
        *("first", "with a mirror", "in blocks", "first"),
    ]
    assert copy.unknown_modes == {"another-mode": 1, "none": 1}


def test_a_summary_is_not_what_somebody_said() -> None:
    copy = read(*COMPACTED, said(12, "go on"), bound())
    assert (copy.compacted, copy.dropped_tokens) == (True, 12000)
    assert claude_copies.messages([copy]) == ["go on"]
    # A compaction later in the history takes nothing away from it.
    whole = read(*TALK, *COMPACTED[:2], said(12, "go on"), bound())
    assert not whole.compacted
    assert claude_copies.messages([whole])[1:] == ["go on"]
    # The client's note is enough, and so is a history that begins with a summary.
    assert read(*TALK, COMPACTED[2]).compacted
    assert read(COMPACTED[1], *TALK).compacted


def submission(text: str, minute: float = 0) -> cloud_submissions.Submission:
    return cloud_submissions.Submission(
        *("claude", SESSION, None, "followup"),
        *(Now.at + timedelta(minutes=minute), text, None, b""),
    )


def test_copies_complement_each_other_by_the_names_of_their_records() -> None:
    early = read(*TALK, said(3, "go on"), said(4, "go on"), bound())
    late = read(*COMPACTED, said(4, "go on"), said(12, "at the end"), bound(), RESUMED)
    assert claude_copies.messages([early, late])[1:] == [
        *("go on", "go on", "at the end"),
    ]
    sent = [submission(one) for one in (TASK, "go on", "go on", "at the end")]
    assert claude_copies.absent(sent, [early, late]) == 0
    assert claude_copies.absent(sent, [late]) == 2
    assert claude_copies.absent([*sent, submission("nowhere")], [early, late]) == 1
    # What came after the last copy proves nothing about any of them.
    assert claude_copies.absent([submission("later", 90)], [early, late]) == 0
    assert claude_copies.absent(sent, []) == 0


# --- from the local history to the archive ---


def test_a_copy_is_delivered_once_as_it_is(client, host, claude, capsys) -> None:
    launched(client, capsys, "go on", "not in it")
    asked = said(3, "Also please go on, and then stop.")
    path = claude.add(*TALK, asked, answer(4, "Yes."), bound(), RESUMED)
    code, done = capture(capsys)
    assert (code, done["problems"], done["new"][METHOD]) == (0, [], 1)
    ((name, one),) = [
        found
        for found in host.delivered("claude", SESSION).items()
        if found[1]["method"] == METHOD
    ]
    kept = host.snapshots / "claude" / SESSION / name
    assert kept.read_bytes() == path.read_bytes()
    assert one["client"] == {"name": "claude-code", "version": "2.1.355"}
    assert one["retrieved_at"] == f"{stamp(60)[:19]}Z"
    # A copy is never called complete. One message is not in it.
    parts = {"start": "unknown", "middle": "missing", "end": "unknown"}
    assert one["completeness"] == parts
    counted = (
        "Messages that the provider confirmed before the copy: 3. In it: 1. "
        "Inside a longer message: 1. Absent: 1"
    )
    assert counted in one["evidence"]
    log = log_of(done, SESSION)
    assert (log["state"], log["reasons"]) == (
        *("partial", ["copied", "messages_missing"]),
    )
    assert "Confirmed messages that are in no copy: 1." in log["text"]
    before = host.files()
    assert capture(capsys, "--all")[1]["new"] == {} and host.files() == before
    # The user goes on in the copy. That is no news of the hosted session.
    with path.open("ab") as stream:
        stream.write(raw(answer(5, "Local work", here=True)))
    assert capture(capsys)[1]["new"] == {} and host.files() == before


def test_all_copies_of_a_session_are_kept(client, host, claude, capsys) -> None:
    launched(client, capsys, "go on")
    claude.add(*TALK, bound(), RESUMED, name="early")
    asked = said(12, "go on")
    claude.add(*COMPACTED, asked, answer(13, "Yes."), bound(), name="late")
    claude.add(*TALK, bound(), RESUMED, answer(9, "x", here=True), name="same")
    _, done = capture(capsys)
    # Two of the three have the same hosted records, so one of them is enough.
    assert done["new"][METHOD] == 2
    log = log_of(done, SESSION)
    assert log["reasons"] == ["copied"]  # together they have the start and all
    found = host.delivered("claude", SESSION).values()
    starts = [one["completeness"]["start"] for one in found if one["method"] == METHOD]
    assert sorted(starts) == ["missing", "unknown"]
    before = host.files()
    assert capture(capsys)[1]["new"] == {} and host.files() == before


def test_of_two_copies_of_one_second_the_later_one_counts(
    client, host, claude, capsys
) -> None:
    def name(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    launched(client, capsys)
    talk, soon = [*TALK, said(3, "More.")], RESUMED["timestamp"] + 0.001
    first = second = claude.add(*talk, bound(), RESUMED, name="first")
    while name(second) >= name(first):  # so that its name comes before
        made = RESUMED | {"timestamp": soon}
        second = claude.add(*talk, answer(4, "Yes."), bound(), made, name="second")
    assert log_of(capture(capsys)[1], SESSION)["reasons"] == ["copied"]


def test_a_message_right_after_a_copy_is_news(client, host, claude, capsys) -> None:
    tie, made = bound() | {"timestamp": 0}, RESUMED | {"timestamp": 0}
    claude.add(said(-2, "An early one."), answer(-1, "Done."), tie, made)
    launched(client, capsys)  # confirmed in the same second, most of the time
    log = log_of(capture(capsys)[1], SESSION)
    assert log["reasons"] == ["copied", "went_on"]


def test_a_compacted_copy_says_what_it_lacks(client, host, claude, capsys) -> None:
    launched(client, capsys)
    claude.add(*COMPACTED, said(12, "go on"), queued(13, "?", "odd"), bound(), RESUMED)
    _, done = capture(capsys)
    one = about(host)
    assert one["completeness"]["start"] == "missing"
    assert "what was summarized is missing (12000 tokens)" in one["evidence"]
    # The summary names the task, and it is missing all the same.
    assert "Absent: 1, of these from before its first record: 1." in one["evidence"]
    assert "Queued commands of unknown kinds are no messages: odd 1" in one["evidence"]
    assert "The hosted records end within a turn" in one["evidence"]
    assert log_of(done, SESSION)["reasons"] == [
        *("copied", "compacted", "messages_missing", "mid_turn"),
    ]


def test_what_names_no_single_session_is_set_aside(
    host, claude, capsys, config
) -> None:
    claude.add(*TALK, name="nameless")
    claude.add(*TALK, bound(), bound(OTHER), name="two")
    claude.add(*TALK, bound("x y"), name="unreadable")
    # An ordinary conversation, and one that only talks about the mark.
    claude.add(bound(remoteSourced=False), name="ordinary")
    text = json.dumps({"remoteSourced": True})
    claude.add(said(1, text, here=True), name="talk")
    code, done = capture(capsys)
    assert (code, done["new"], done["without_receipt"]) == (0, {}, [])
    assert not (host.snapshots / "claude").exists()
    folder = config.state_dir / "cloud" / "unbound" / "claude"
    problems = sorted(
        json.loads(path.read_text())["problem"] for path in folder.glob("*.json")
    )
    assert problems == ["names_no_session", "names_no_session", "names_two_sessions"]
    assert len(done["unbound"]) == 3
    before = {path: path.stat().st_mtime_ns for path in folder.iterdir()}
    _, done = capture(capsys)
    assert (len(done["unbound"]), done["problems"]) == (3, [])
    assert before == {path: path.stat().st_mtime_ns for path in folder.iterdir()}
    assert cloud("capture") == 0
    assert "3 copies name no single session" in capsys.readouterr().out


def test_a_copy_of_a_session_without_a_receipt_is_kept_too(
    host, claude, capsys
) -> None:
    claude.add(*TALK, bound(OTHER), RESUMED)
    _, done = capture(capsys)
    assert done["new"] == {METHOD: 1}
    (session,) = done["without_receipt"]
    assert (session["session_id"], session["receipt"]) == (OTHER, None)
    assert "Messages that the provider confirmed" not in about(host, OTHER)["evidence"]


def test_a_line_that_is_still_written_is_left_for_later(host, claude, capsys) -> None:
    path = claude.add(*TALK, bound(), tail=b'{"type":"user","remoteSourced":tr')
    whole = path.read_bytes().rpartition(b"\n")[0] + b"\n"
    capture(capsys)
    ((name, one),) = host.delivered("claude", SESSION).items()
    assert (host.snapshots / "claude" / SESSION / name).read_bytes() == whole
    assert "Nothing in it says when it was made" in one["evidence"]
    claude.add(*TALK, bound(), said(3, "more"))
    assert capture(capsys)[1]["new"] == {METHOD: 1}
    assert len(host.delivered("claude", SESSION)) == 2


def test_a_damaged_line_is_a_hole(host, claude, capsys) -> None:
    path = claude.add(*TALK, bound(), RESUMED)
    path.write_bytes(b"{damaged\n" + path.read_bytes())
    capture(capsys)
    one = about(host)
    assert one["completeness"]["middle"] == "missing"
    assert "Lines that cannot be read: 1." in one["evidence"]


def test_only_what_is_new_in_the_history_is_read(
    host, claude, capsys, monkeypatch
) -> None:
    claude.add(answer(1, "x" * 5000, here=True), name="long")
    path = claude.add(*TALK, bound(), RESUMED)
    capture(capsys)
    opened = []
    real = claude_copies.open_regular

    def spy(name: Path) -> Any:
        opened.append(name.stem)
        return real(name)

    monkeypatch.setattr(claude_copies, "open_regular", spy)
    capture(capsys)
    assert opened == []
    with path.open("ab") as stream:
        stream.write(raw(answer(5, "Local work", here=True)))
    capture(capsys)
    assert opened == ["copy"]
    # By another link it is still the same history.
    link = host.root / "link"
    link.symlink_to(claude.root)
    host.uses(claude_projects=str(link), claude_clones=[str(claude.clones)])
    capture(capsys)
    assert opened == ["copy"]
    # Another folder is another history.
    other = Claude(host.root / "other")
    other.add(*TALK, bound(OTHER))
    host.uses(claude_projects=other.root, claude_clones=[str(other.clones)])
    assert capture(capsys)[1]["new"] == {METHOD: 1}


def test_only_the_history_of_the_clones_is_looked_at(
    host, claude, capsys, monkeypatch
) -> None:
    elsewhere = (
        claude.clones.with_name("clones.d2") / "one",
        claude.clones.parent,
        Path("/home/me/project"),
    )
    for number, checkout in enumerate(elsewhere):
        claude.add(*TALK, bound(), name=f"other-{number}", checkout=checkout)
    opened = []
    real = claude_copies.open_regular
    monkeypatch.setattr(
        claude_copies, "open_regular", lambda path: opened.append(path) or real(path)
    )
    _, done = capture(capsys)
    assert (done["new"], done["problems"], opened) == ({}, [], [])
    # The directory itself and all that is below it are searched.
    claude.add(*TALK, bound(), checkout=claude.clones)
    claude.add(*TALK, bound(OTHER), checkout=claude.clones / "two" / "deep")
    assert capture(capsys)[1]["new"] == {METHOD: 2}
    # The directory in which the reader makes its own clones is always one.
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    runtime = Path("/run/user/1000")
    assert load_config().cloud.claude_clones == (runtime, claude.clones)
    host.uses(claude_clones=None)
    assert load_config().cloud.claude_clones == (runtime,)


def test_a_history_that_is_gone_is_a_visible_problem(host, claude, capsys) -> None:
    # Where no client ever ran, nothing is missing.
    assert capture(capsys)[1]["problems"] == []
    claude.add(*TALK, bound())
    assert capture(capsys)[1]["new"] == {METHOD: 1}
    shutil.rmtree(claude.root)
    for _ in range(2):  # and again, as long as it is gone
        code, done = capture(capsys)
        assert (code, [one["source"] for one in done["problems"]]) == (0, ["copies"])
    assert host.methods("claude", SESSION) == [METHOD]


def test_an_unfinished_search_is_not_the_absence_of_a_copy(
    client, host, claude, capsys, monkeypatch
) -> None:
    launched(client, capsys)
    claude.add(*TALK, bound(), RESUMED)
    hosted = claude_copies.History.hosted

    def late(*_: Any) -> int:
        raise cloud_capture.TimeOver

    monkeypatch.setattr(claude_copies.History, "hosted", late)
    _, done = capture(capsys)
    assert done["out_of_time"] is True
    assert log_of(done, SESSION)["reasons"] == ["not_searched"]
    monkeypatch.setattr(claude_copies.History, "hosted", hosted)
    _, done = capture(capsys)
    assert log_of(done, SESSION)["reasons"] == ["copied"]


def test_a_dry_run_finds_copies_and_writes_nothing(
    client, host, claude, capsys, config
) -> None:
    launched(client, capsys, "nowhere")
    claude.add(*TALK, bound(), RESUMED)
    code, done = capture(capsys, "--all", "--dry-run")
    assert (code, done["new"]) == (0, {METHOD: 1, "agentctl-submissions": 2})
    log = log_of(done, SESSION)
    assert log["reasons"] == ["copied", "messages_missing"]
    assert not host.snapshots.exists()
    assert not (config.state_dir / "cloud" / "capture").exists()


def test_a_session_that_went_on_says_so(
    client, host, claude, capsys, monkeypatch
) -> None:
    launched(client, capsys)
    claude.add(*TALK, bound(), record("system", -59, here=True, content="Resumed"))
    later(monkeypatch, minutes=2)
    _, done = capture(capsys)
    assert log_of(done, SESSION)["reasons"] == ["copied"]
    receipt = next((host.root / "state" / "cloud").glob("cloud-*.json"))
    row = json.loads(receipt.read_text())
    row["turn"] = row["turn"] | {"observed_at": stamp(30)}
    receipt.write_text(json.dumps(row))
    _, done = capture(capsys)
    assert log_of(done, SESSION)["reasons"] == ["copied", "went_on"]


def test_a_damaged_index_is_made_anew(host, claude, capsys, config) -> None:
    claude.add(*TALK, bound(), RESUMED)
    capture(capsys)
    before = host.files()
    folder = config.state_dir / "cloud" / "capture"
    (folder / "claude.json").write_text("{")
    code, done = capture(capsys)
    assert (code, done["new"], host.files()) == (0, {}, before)
