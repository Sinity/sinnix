"""The exact text of confirmed tasks and messages, and how it is found again."""

from __future__ import annotations

import errno
import hashlib
import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import test_cloud
from agentctl import cloud_receipts, cloud_submissions, exits, retention
from agentctl.cloud_archive import deliver, finished
from agentctl.cloud_submissions import UNATTENDED, Submission, matches
from test_cloud import CREATED, cloud, document, submit
from test_cloud_follow import COMPLETED, QUEUED, SESSION, STARTED, THREAD, codex

checkout, client = test_cloud.checkout, test_cloud.client
launches = test_cloud.launches

FIELDS = [
    *("schema", "provider", "session_id", "job_id", "kind", "queued"),
    *("text", "sha256", "receipt_sha256"),
]


@pytest.fixture
def folder(config) -> Path:
    return config.state_dir / "cloud" / "submissions"


def kept(folder: Path) -> list[dict[str, Any]]:
    found = [json.loads(path.read_bytes()) for path in folder.glob("*.jsonl")]
    return sorted(found, key=lambda one: one["queued"])


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_a_confirmed_task_and_message_are_kept_word_for_word(
    client, capsys, launches, config, folder, monkeypatch, provider
) -> None:
    monkeypatch.setenv("AGENTCTL_JOB_ID", "fixture-cloud-1")
    session = THREAD if provider == "codex" else SESSION
    turn = codex(STARTED, COMPLETED)
    client(turn if provider == "codex" else CREATED)
    brief = 'Zażółć "gęślą"\n  --jaźń'
    assert submit(capsys, provider, "--result-branch", "work", brief=brief)[0] == 0
    client(turn if provider == "codex" else QUEUED)
    assert cloud("send", session, "--message", "--go on\n") == 0
    capsys.readouterr()

    launch, message = kept(folder)
    assert list(launch) == list(message) == [*FIELDS, "turn_id"]
    # The same bytes that the client got as its argument.
    given = [eval(line) for line in launches()]
    assert launch["text"] in given[0] and message["text"] in given[1]
    assert launch["text"] == (
        f"Repository Test/project. Read its project instructions.\n{brief}\n"
        f"Push the result to Test/project on branch work.\n{UNATTENDED}"
    )
    assert message["text"] == "\n--go on\n"
    rows, _ = cloud_receipts.scan(config)
    for one, row, kind in zip(
        (launch, message), reversed(rows), ("launch", "followup"), strict=True
    ):
        assert (one["schema"], one["provider"], one["session_id"]) == (
            *("agentctl-confirmed-submission/1", provider, session),
        )
        assert (one["job_id"], one["kind"]) == ("fixture-cloud-1", kind)
        assert one["turn_id"] == row["id"]
        assert one["queued"].endswith("Z")
        assert cloud_submissions.moment(one["queued"]) == datetime.fromisoformat(
            row["submitted_at"]
        )
        assert one["sha256"] == hashlib.sha256(one["text"].encode()).hexdigest()
        assert len(one["receipt_sha256"]) == 64
        path = folder / f"{row['id']}.jsonl"
        assert path.read_bytes().count(b"\n") == 1 and path.read_bytes()[-1:] == b"\n"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_a_submission_names_its_turn_in_the_exchange_file(
    client, capsys, folder, provider
) -> None:
    """The importer joins the two by that ID alone."""
    session = THREAD if provider == "codex" else SESSION
    turn = codex(STARTED, COMPLETED)
    client(turn if provider == "codex" else CREATED)
    submit(capsys, provider)
    client(turn if provider == "codex" else QUEUED)
    for message in ("go on", "and stop"):
        assert cloud("send", session, "--message", message) == 0
    capsys.readouterr()
    assert cloud("export") == 0
    turns = json.loads(capsys.readouterr().out)["turns"]
    assert [turn["kind"] for turn in turns] == ["task", "follow_up", "follow_up"]
    assert [one["turn_id"] for one in kept(folder)] == [turn["id"] for turn in turns]


def test_the_text_is_nowhere_else(client, capsys, config, folder, tmp_path) -> None:
    client(CREATED)
    submit(capsys, "claude", brief="secret task")
    client(QUEUED)
    assert cloud("send", SESSION, "--message", "secret message") == 0
    said = capsys.readouterr()
    for verb in (
        ("show", SESSION),
        ("show", SESSION, "--json"),
        ("list", "--json"),
        ("list", "--brief", "--json"),
        ("export",),
    ):
        assert cloud(*verb) == 0
        said += capsys.readouterr()
    assert not [text for text in said if "secret" in text]
    holds = {
        path.parent
        for path in config.state_dir.rglob("*")
        if path.is_file() and b"secret" in path.read_bytes()
    }
    assert holds == {folder}


@pytest.mark.parametrize(
    "body",
    [
        "raise SystemExit(1)",
        # Two names contradict each other, so the first one was no confirmation.
        CREATED + "time.sleep(.5)\nprint('View: https://claude.ai/code/session_02')",
    ],
)
def test_what_was_not_confirmed_is_not_kept(client, capsys, folder, body) -> None:
    client(body)
    code, row = submit(capsys, "claude")
    assert (code, row["submission"]) == (exits.EXIT_SUBSTRATE, "uncertain")
    assert not folder.is_dir() or kept(folder) == []


def test_a_full_disk_costs_the_text_and_not_the_session(
    client, capsys, monkeypatch, folder
) -> None:
    def full(*_, **__):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cloud_submissions, "atomic_publish", full)
    client(CREATED)
    assert cloud("claude", "fixture", "--brief", "secret task") == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["submission"] == "submitted"
    assert "is not kept: [Errno 28] No space left" in captured.err
    assert "secret" not in captured.err
    assert kept(folder) == []


# ------------------------------------------------- receipts from before it


def queued(config, job: str, *argv: str) -> Path:
    """The private input that a job of these words leaves behind."""
    config.inputs_dir.mkdir(parents=True, exist_ok=True)
    path = config.inputs_dir / f"{job}.json"
    path.write_text(json.dumps({"job_id": job, "argv": list(argv)}))
    return path


@pytest.fixture
def forgotten(client, capsys, config, folder, monkeypatch):
    """A confirmed launch and message of two jobs, without their text."""
    monkeypatch.setenv("AGENTCTL_JOB_ID", "fixture-cloud-1")
    client(CREATED)
    argv = ("--result-branch", "work", "--effort", "high", "--send-settings")
    _, launched = submit(capsys, "claude", *argv, brief="secret task")
    monkeypatch.setenv("AGENTCTL_JOB_ID", "fixture-cloud-2")
    client(QUEUED)
    assert cloud("send", SESSION, "--message", "secret message") == 0
    sent = document(capsys)
    words = "agentctl", "cloud", "claude", "fixture", "--brief", "secret task", *argv
    queued(config, "fixture-cloud-1", *words)
    send = "agentctl", "cloud", "send", SESSION, "--message=secret message"
    queued(config, "fixture-cloud-2", *send)
    before = {path.name: path.read_bytes() for path in folder.iterdir()}
    for path in folder.iterdir():
        path.unlink()
    return launched["id"], sent["id"], before


def test_the_job_that_sent_it_still_has_the_text(forgotten, config, folder) -> None:
    launched, sent, before = forgotten
    for receipt in (launched, sent):
        record = cloud_receipts.load(config, receipt)
        assert cloud_submissions.catch_up(config, record)
        # The second time the file is there.
        assert cloud_submissions.catch_up(config, record)
    after = {path.name: json.loads(path.read_bytes()) for path in folder.iterdir()}
    for name, raw in before.items():
        # The receipt went on since the confirmation, so only its digest differs.
        first = json.loads(raw)
        assert after[name] | {"receipt_sha256": None} == first | {
            "receipt_sha256": None
        }


def test_the_input_of_an_aged_job_is_in_the_archive(
    forgotten, config, folder, monkeypatch
) -> None:
    launched, _, before = forgotten
    monkeypatch.setattr(retention, "_queued", set)
    monkeypatch.setattr(retention, "MIN_AGE_SECONDS", 0)
    done = retention.prune(config, max_age_days=0, keep_per_operation=0)
    assert not (config.inputs_dir / "fixture-cloud-1.json").exists(), done
    assert cloud_submissions.catch_up(config, cloud_receipts.load(config, launched))
    (one,) = kept(folder)
    assert one["text"] == json.loads(before[f"{launched}.jsonl"])["text"]


def test_no_retention_takes_what_is_not_delivered_yet(
    forgotten, config, folder, monkeypatch
) -> None:
    """The input goes into an archive. The text file and its receipt stay."""
    launched, _, _ = forgotten
    assert cloud_submissions.catch_up(config, cloud_receipts.load(config, launched))
    private = config.state_dir / "cloud"
    before = {path: path.read_bytes() for path in private.rglob("*") if path.is_file()}
    monkeypatch.setattr(retention, "_queued", set)
    monkeypatch.setattr(retention, "MIN_AGE_SECONDS", 0)
    assert retention.prune(config, max_age_days=0, keep_per_operation=0)
    assert not list(config.inputs_dir.iterdir())
    assert before == {
        path: path.read_bytes() for path in private.rglob("*") if path.is_file()
    }


def older(config, receipt: str, *missing: str, **changes: Any) -> dict[str, Any]:
    """The receipt as an earlier release wrote it."""
    record = cloud_receipts.load(config, receipt)
    for name in missing:
        del record[name]
    return record | changes


def test_an_older_launch_had_another_last_sentence(forgotten, config, folder) -> None:
    launched, _, _ = forgotten
    record = older(config, launched, "client_version", "launched_by", "revision")
    assert cloud_submissions.catch_up(config, record)
    assert kept(folder)[0]["text"] == (
        "Repository Test/project. Read its project instructions.\nsecret task\n"
        "Push the result to Test/project on branch work."
    )


def test_the_first_receipts_did_not_know_of_consent(forgotten, config, folder) -> None:
    launched, _, _ = forgotten
    names = "client_version", "allowed", "result_source", "kind"
    record = older(config, launched, *names, kind="submission")
    record["request"] = cloud_receipts.digest(
        *("claude", "Test/project", None, None, "high", "work", "secret task")
    )
    assert cloud_submissions.catch_up(config, record)
    assert "secret task" in kept(folder)[0]["text"]


def test_a_branch_named_later_is_no_part_of_the_task(client, capsys, config, folder):
    client(CREATED)
    _, row = submit(capsys, "claude", brief="secret task")
    queued(config, "fixture-cloud-3", "agentctl", "cloud", "--brief", "secret task")
    exact = kept(folder)[0]["text"]
    (folder / f"{row['id']}.jsonl").unlink()
    changes = {
        "job_id": "fixture-cloud-3",
        "result_branch": "later",
        "result_source": "operator",
    }
    assert cloud_submissions.catch_up(config, older(config, row["id"], **changes))
    assert kept(folder)[0]["text"] == exact


def test_only_the_text_that_gives_the_receipts_digest_is_taken(
    forgotten, config, folder
) -> None:
    launched, _, _ = forgotten
    record = cloud_receipts.load(config, launched)
    queued(config, "fixture-cloud-1", "bash", "-c", "agentctl cloud claude …")
    assert not cloud_submissions.catch_up(config, record)
    (config.inputs_dir / "fixture-cloud-1.json").write_text("{cut")
    assert not cloud_submissions.catch_up(config, record)
    (config.inputs_dir / "fixture-cloud-1.json").unlink()
    assert not cloud_submissions.catch_up(config, record)
    # A launch from a terminal had no job, and a name is never a path.
    for job in (None, "../fixture-cloud-2"):
        assert not cloud_submissions.catch_up(config, record | {"job_id": job})
    assert not folder.is_dir() or kept(folder) == []


# ------------------------------------------------- files of something else


def foreign(**changes: Any) -> dict[str, Any]:
    text = changes.get("text", "Look at the parser")
    return {
        "schema": "agentctl-confirmed-submission/1",
        "provider": "claude",
        "session_id": SESSION,
        "job_id": "job-1",
        "kind": "external_launch",
        "queued": "2026-01-05T10:00:00+00:00",
        "text": text,
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
        "receipt_sha256": "0" * 64,
        "task": 7,
        "terminal_contains": True,
        "terminal_normalized": False,
        "compaction_seen": False,
    } | changes


def test_existing_files_are_delivered_as_they_are(tmp_path) -> None:
    source, root = tmp_path / "source", tmp_path / "snapshots"
    (source / "deeper").mkdir(parents=True)
    raw = json.dumps(foreign(), indent=None).encode()  # and no line end
    (source / "deeper" / "one.json").write_bytes(raw)
    other = {"schema": "claude-teleport-visible/1", "session_id": SESSION}
    (source / "visible.json").write_text(json.dumps(other))
    (source / "manifest.json").write_text("[]")
    (source / "notes.txt").write_text("notes")
    ((path, one),) = cloud_submissions.found(source)
    assert (path.name, one.kind, one.turn_id) == ("one.json", "external_launch", None)

    (name,) = deliver(root, [one.log()])
    assert name.startswith("20260105T100000Z-") and name.endswith(".jsonl")
    assert (root / "claude" / SESSION / name).read_bytes() == raw
    about = finished(root, "claude", SESSION)[name]
    assert about["digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert about["method"] == "agentctl-submissions"
    # The text is in the file alone, and nothing says that it was read.
    assert "parser" not in json.dumps(about)
    assert "no evidence that the session has read it" in about["evidence"]
    assert (
        deliver(root, [one.log() for _, one in cloud_submissions.found(source)]) == []
    )
    assert (source / "deeper" / "one.json").read_bytes() == raw


@pytest.mark.parametrize(
    "changes",
    [
        {"sha256": "0" * 64},
        {"text": None, "sha256": "0" * 64},
        {"session_id": "cse_01AbC"},
        {"session_id": "../../elsewhere"},
        {"provider": "another"},
        {"kind": "read"},
        {"queued": "soon"},
        {"queued": None},
    ],
)
def test_a_damaged_file_is_told_from_another_kind(tmp_path, changes) -> None:
    one = foreign() | changes
    (tmp_path / "one.jsonl").write_text(json.dumps(one))
    assert list(cloud_submissions.found(tmp_path)) == [(tmp_path / "one.jsonl", None)]


@pytest.mark.parametrize("unit", [1, 1_000, 1_000_000, 1_000_000_000])
def test_a_time_can_be_a_number(unit) -> None:
    at = datetime(2026, 1, 5, 10, tzinfo=UTC)
    assert cloud_submissions.moment(int(at.timestamp()) * unit) == at


# ------------------------------------------------- the comparison


def said(text: str, hour: int = 0) -> Submission:
    at = datetime(2026, 1, 5, tzinfo=UTC) + timedelta(hours=hour)
    return Submission("claude", SESSION, None, "followup", at, text, None, b"")


@pytest.mark.parametrize(
    "texts, messages, how",
    [
        (["Fix  the\nparser "], ["Fix the parser"], ["equal"]),
        (["Fix the parser"], ["<note>\nFix the parser</note> now"], ["contained"]),
        (["Fix the parser"], ["Fix the parsers"], [None]),
        (["go"], ["going on"], [None]),
        (["Fix (a|b)*"], ["Then: Fix (a|b)*."], ["contained"]),
        # One message answers once, whatever else is alike.
        (["go on", "go on"], ["go on"], [None, "equal"]),
        (["go on", "go on"], ["go on", "x", "go  on"], ["equal", "equal"]),
        (["go on", "go on"], ["please go on, then go on"], ["contained"] * 2),
        (["go on", "go on"], ["please go on"], [None, "contained"]),
        # The equal one is taken first, and the longer text before a part of it.
        (["go on"], ["please go on", "go on"], ["equal"]),
        (["on", "go on now"], ["please go on now"], [None, "contained"]),
        (["", "a"], ["", "a"], [None, "equal"]),
        ([], ["a"], []),
        (["a"], [], [None]),
    ],
)
def test_a_text_is_found_whole_and_once(texts, messages, how) -> None:
    submissions = [said(text, hour) for hour, text in enumerate(texts)]
    assert matches(submissions, messages) == how
