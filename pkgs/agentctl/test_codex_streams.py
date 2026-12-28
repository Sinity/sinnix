"""The events of a Codex turn, from the launcher and from older job output."""

from __future__ import annotations

import errno
import json
import os
import signal
import stat
from datetime import UTC, datetime
from typing import Any

import pytest
import test_cloud
from agentctl import cloud_receipts, codex_streams, exits, retention
from agentctl.cloud_archive import Unbound, Unread
from test_cloud import cloud, start, submit, until
from test_cloud_follow import COMPLETED, OTHER, STARTED, THREAD, codex, send

checkout, client = test_cloud.checkout, test_cloud.client

NOW = datetime(2026, 1, 5, 12, tzinfo=UTC)
FIRST = {"type": "thread.started", "thread_id": THREAD}
MESSAGE = {
    "type": "item.completed",
    "item": {"id": "item_0", "type": "agent_message", "text": "Zażółć, private"},
}


def lines(*events: dict[str, Any]) -> bytes:
    return b"".join(json.dumps(one).encode() + b"\n" for one in events)


def kept(config, receipt: str, now: datetime = NOW):
    return codex_streams.kept(config, cloud_receipts.observe(config, receipt), now)


def write(config, receipt: str, raw: bytes) -> None:
    codex_streams.path(config, receipt).write_bytes(raw)


@pytest.fixture
def turn(client, capsys):
    """One finished turn that the launcher followed."""
    client(codex(STARTED, MESSAGE, COMPLETED))
    _, row = submit(capsys, "codex")
    return row


def test_the_launcher_keeps_every_byte_of_a_turn(turn, config) -> None:
    path = codex_streams.path(config, turn["id"])
    assert path.read_bytes() == lines(FIRST, STARTED, MESSAGE, COMPLETED)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700

    log = kept(config, turn["id"])
    assert (log.provider, log.session_id, log.suffix) == ("codex", THREAD, ".jsonl")
    assert log.content.bytes() == path.read_bytes()
    assert log.retrieved_at == datetime.fromisoformat(turn["client"]["ended_at"])
    said = log.about.pop("evidence")
    assert {name: one for name, one in log.about.items() if one is not None} == {
        "client": {"name": "codex-cli", "version": "0.180.0"},
        "method": "codex exec --cloud --json",
        "completeness": {"start": "complete", "middle": "unknown", "end": "complete"},
        "turn_id": turn["id"],
    }
    assert "The message that started the turn is not among them" in said
    assert "private" not in said


def test_a_message_to_the_thread_has_a_log_of_its_own(turn, client, capsys, config):
    client(codex(STARTED, COMPLETED))
    _, sent = send(capsys, THREAD, "go on")
    log = kept(config, sent["id"])
    assert (log.session_id, log.about["turn_id"]) == (THREAD, sent["id"])
    assert log.content.bytes() == lines(FIRST, STARTED, COMPLETED)


@pytest.mark.parametrize(
    "events, code, parts, disconnected",
    [
        ([STARTED, MESSAGE], 1, ("complete", "unknown", "missing"), True),
        (
            [
                STARTED,
                {
                    "type": "turn.failed",
                    "error": {"message": "Cloud stream ended before completion."},
                },
            ],
            1,
            ("complete", "unknown", "missing"),
            True,
        ),
        (
            [STARTED, {"type": "turn.failed", "error": {"message": "It broke"}}],
            1,
            ("complete", "unknown", "complete"),
            None,
        ),
        (
            [
                STARTED,
                {
                    "type": "error",
                    "message": "in-process app-server event stream lagged; "
                    "dropped 3 events",
                },
                COMPLETED,
            ],
            0,
            ("complete", "missing", "complete"),
            None,
        ),
    ],
)
def test_what_is_missing_is_said_at_its_place(
    client, capsys, config, events, code, parts, disconnected
) -> None:
    client(codex(*events, code=code))
    _, row = submit(capsys, "codex")
    log = kept(config, row["id"])
    assert tuple(log.about["completeness"].values()) == parts
    assert log.about["disconnected"] is disconnected
    assert ("dropped events" in log.about["evidence"]) == (parts[1] == "missing")
    assert ("before the end of the turn" in log.about["evidence"]) == (
        parts[2] == "missing"
    )


def test_a_running_turn_has_a_log_up_to_now(client, config, tmp_path) -> None:
    client(
        "(state / 'client-pid').write_text(str(os.getpid()))\n"
        f"import json\nfor one in {[FIRST, STARTED, MESSAGE]!r}:\n"
        "    print(json.dumps(one), flush=True)\n"
        "print('{\"type\":\"item.up', end='', flush=True)\ntime.sleep(60)"
    )
    launcher = start("codex", "fixture")
    try:
        (row,) = until(
            lambda: [
                one
                for one in cloud_receipts.scan(config)[0]
                if one["turn"]["state"] == "running"
                and codex_streams.path(config, one["id"]).stat().st_size > 200
            ]
        )
        log = codex_streams.kept(config, row, NOW)
        # The piece of a line may be complete a moment later.
        assert log.content.bytes() == lines(FIRST, STARTED, MESSAGE)
        assert (log.about["running"], log.retrieved_at) == (True, NOW)
        assert log.about["completeness"]["end"] == "missing"
        assert log.about["disconnected"] is None
    finally:
        # Nobody is left to finish the receipt, or to stop the client.
        launcher.kill()
        launcher.communicate()
        os.kill(int((tmp_path / "client-pid").read_text()), signal.SIGKILL)
    row = until(
        lambda: (
            (one := cloud_receipts.observe(config, row["id"]))["launcher"] == "ended"
            and one
        )
    )
    log = codex_streams.kept(config, row, NOW)
    assert log.content.bytes() == lines(FIRST, STARTED, MESSAGE)
    assert (log.about["running"], log.about["disconnected"]) == (None, True)
    assert "The last line was cut" in log.about["evidence"]
    written = codex_streams.path(config, row["id"]).stat().st_mtime
    assert log.retrieved_at.timestamp() == pytest.approx(written)


def test_events_of_another_thread_are_not_bound(turn, config) -> None:
    for raw, reason in (
        (lines(FIRST | {"thread_id": OTHER}, COMPLETED), "names_another_session"),
        (lines({"type": "error", "message": "no"}), "names_no_session"),
    ):
        write(config, turn["id"], raw)
        with pytest.raises(Unbound, match=reason) as caught:
            kept(config, turn["id"])
        assert caught.value.log.content.bytes() == raw


def test_without_a_line_there_is_no_log(turn, config) -> None:
    write(config, turn["id"], b'{"type":')
    assert kept(config, turn["id"]) is None
    codex_streams.path(config, turn["id"]).unlink()
    assert kept(config, turn["id"]) is None


def test_a_refused_task_leaves_no_events(client, capsys, config) -> None:
    client("print('error: unexpected argument', file=sys.stderr); sys.exit(2)")
    code, row = submit(capsys, "codex")
    assert (code, row["submission"]) == (exits.EXIT_SUBSTRATE, "rejected")
    assert not codex_streams.path(config, row["id"]).exists()


def test_a_full_disk_costs_the_events_and_not_the_turn(
    client, capsys, config, monkeypatch
) -> None:
    client(codex(STARTED, MESSAGE, COMPLETED))
    write, left = codex_streams.os.write, [20]

    def full(descriptor: int, chunk: bytes) -> int:
        if not left[0]:
            raise OSError(errno.ENOSPC, "No space left on device")
        count = write(descriptor, chunk[: left[0]])
        left[0] -= count
        return count

    with monkeypatch.context() as patch:
        patch.setattr(codex_streams.os, "write", full)
        assert cloud("codex", "fixture", "--brief", "secret task") == 0
    said = capsys.readouterr()
    row = json.loads(said.out)
    assert row["turn"]["state"] == "completed"
    assert "Not all events of this turn are kept: [Errno 28]" in said.err
    # What is there ends within a line, and nothing after the hole hides it.
    assert codex_streams.path(config, row["id"]).stat().st_size == 20


# --- older turns ---


def output(config, job: str, *attempts: bytes) -> None:
    """What the runner keeps of a job's attempts."""
    for number, raw in enumerate(attempts, 1):
        folder = config.jobs_dir / f"{job}.attempts" / str(number)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "output.log").write_bytes(raw)


NOTES = b"cloud-1 \xc2\xb7 codex cloud \xc2\xb7 Test/project\n"
RAW = NOTES + lines(FIRST) + b"warning: slow\n" + lines(STARTED, MESSAGE, COMPLETED)


@pytest.fixture
def older(client, capsys, config, monkeypatch):
    """A turn of a job, launched before its events were kept."""
    monkeypatch.setenv("AGENTCTL_JOB_ID", "fixture-cloud-1")
    client(codex(STARTED, COMPLETED))
    _, row = submit(capsys, "codex")
    codex_streams.path(config, row["id"]).unlink()
    return cloud_receipts.observe(config, row["id"])


def test_the_output_of_the_job_still_has_the_events(older, config) -> None:
    output(config, "fixture-cloud-1", RAW)
    log = codex_streams.from_output(config, older, [older])
    assert log.content.bytes() == lines(FIRST, STARTED, MESSAGE, COMPLETED)
    assert log.about["method"] == "agentctl-job-output"
    assert tuple(log.about["completeness"].values()) == (
        *("complete", "unknown", "complete"),
    )
    assert "secret values are masked" in log.about["evidence"]
    assert log.about["turn_id"] == older["id"]
    assert log.retrieved_at == datetime.fromisoformat(older["client"]["ended_at"])


def test_a_second_attempt_only_found_the_receipt(older, config) -> None:
    output(config, "fixture-cloud-1", RAW, b"This message went out before.\n")
    assert codex_streams.from_output(config, older, [older])


def test_the_output_of_an_aged_job_is_in_the_archive(
    older, config, monkeypatch
) -> None:
    config.inputs_dir.mkdir(parents=True, exist_ok=True)
    (config.inputs_dir / "fixture-cloud-1.json").write_text('{"project_id": "p"}')
    output(config, "fixture-cloud-1", b"no turn\n", RAW)
    monkeypatch.setattr(retention, "_queued", set)
    monkeypatch.setattr(retention, "MIN_AGE_SECONDS", 0)
    retention.prune(config, max_age_days=0, keep_per_operation=0)
    assert not list(config.jobs_dir.glob("fixture-cloud-1*"))
    log = codex_streams.from_output(config, older, [older])
    assert log.content.bytes() == lines(FIRST, STARTED, MESSAGE, COMPLETED)


def test_a_line_torn_by_another_leaves_a_hole(older, config) -> None:
    whole = lines(MESSAGE)
    torn = whole[:40] + b"error: something\n" + whole[40:]
    output(config, "fixture-cloud-1", lines(FIRST, STARTED) + torn + lines(COMPLETED))
    log = codex_streams.from_output(config, older, [older])
    assert log.content.bytes() == lines(FIRST, STARTED, COMPLETED)
    assert log.about["completeness"]["middle"] == "missing"
    assert "torn" in log.about["evidence"]


def test_each_turn_of_one_job_has_its_own_events(older, client, capsys, config) -> None:
    client(codex(STARTED, COMPLETED))
    _, sent = send(capsys, THREAD, "go on")
    sent = cloud_receipts.observe(config, sent["id"])
    both = [older, sent]
    second = lines(FIRST, STARTED, COMPLETED)
    foreign = lines(FIRST | {"thread_id": OTHER}, STARTED)
    output(config, "fixture-cloud-1", RAW + foreign + second)
    found = [codex_streams.from_output(config, one, both) for one in both]
    assert [log.content.bytes() for log in found] == [
        lines(FIRST, STARTED, MESSAGE, COMPLETED),
        second,
    ]
    # With another number of turns nobody can say which one is whose.
    output(config, "fixture-cloud-1", RAW + second + second)
    with pytest.raises(Unread, match="output_unclear"):
        codex_streams.from_output(config, older, both)


@pytest.mark.parametrize("job", ["fixture-cloud-1", "../elsewhere", None])
def test_an_output_without_the_turn_is_a_gap(older, config, job) -> None:
    output(config, "fixture-cloud-1", NOTES + lines(FIRST | {"thread_id": OTHER}))
    record = {**older, "job_id": job}
    with pytest.raises(Unread, match="no_output_kept"):
        codex_streams.from_output(config, record, [record])
