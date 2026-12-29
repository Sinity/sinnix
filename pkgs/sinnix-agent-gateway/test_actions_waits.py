"""wait.for conditions and events.tail paging over real and recorded owners."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import anyio
import pytest
from sinnix_agent_gateway.actions.waits import WaitInput
from test_actions_jobs import DONE, RUNNING, call, make_server


def test_wait_for_job_terminal_uses_the_queue_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.wait"] = {**DONE, "outcome": {"exit_code": 0}}
    done = call(
        server,
        "wait.for",
        {
            "condition": {"kind": "job_terminal", "target": {"task_id": 41}},
            "timeout_seconds": 3,
        },
    )
    assert done["result"]["outcome"] == "ok", done
    data = done["data"]
    assert data["outcome"] == "satisfied" and data["ref"] == "sinnix://jobs/41"
    assert data["job"]["attempt_outcome"] == {"exit_code": 0}
    assert data["job"]["state"]["phase"] == "succeeded" and data["continuation"] is None
    assert fake.calls[-1].arguments == {"task_id": 41, "timeout_seconds": 3}

    fake.responses["job.wait"] = {**RUNNING, "timed_out": True}
    late = call(
        server,
        "wait.for",
        {
            "condition": {
                "kind": "job_terminal",
                "target": {"ref": "sinnix://jobs/41"},
            },
            "timeout_seconds": 1,
        },
    )["data"]
    assert late["outcome"] == "timeout" and late["timed_out"] is True
    assert late["continuation"] and late["job"]["state"]["phase"] == "running"


def test_wait_for_job_terminal_carries_the_job_id_to_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The condition locator forwards both job IDs to the queue wait."""
    server, _, fake = make_server(tmp_path, monkeypatch)
    job_id = "fixture-worker-abcd1234"
    fake.responses["job.wait"] = {**DONE, "job_id": job_id}

    satisfied = call(
        server,
        "wait.for",
        {
            "condition": {
                "kind": "job_terminal",
                "target": {"task_id": 41, "job_id": job_id},
            },
            "timeout_seconds": 3,
        },
    )["data"]

    assert fake.calls[-1].arguments == {
        "task_id": 41,
        "job_id": job_id,
        "timeout_seconds": 3,
    }
    assert satisfied["outcome"] == "satisfied"
    assert satisfied["ref"] == "sinnix://jobs/41"
    assert satisfied["job"]["job_id"] == job_id


def test_wait_rejects_recycled_task_id(tmp_path, monkeypatch):
    server, _, fake = make_server(tmp_path, monkeypatch)
    fake.responses["job.wait"] = {**DONE, "job_id": "replacement"}
    response = call(
        server,
        "wait.for",
        {
            "condition": {
                "kind": "job_terminal",
                "target": {"task_id": 41, "job_id": "original"},
            },
        },
    )
    assert response["error"]["code"] == "owner_failed"


def test_wait_for_bead_and_capture_uses_owner_revisions(tmp_path, monkeypatch):
    server, runtime, _ = make_server(tmp_path, monkeypatch)

    def get(project, bead):
        assert (project, bead) == ("fixture", "fixture-1")
        return {"status": "closed", "revision": "r2"}

    monkeypatch.setattr(runtime.beads, "get", get)
    for wanted in (
        {"kind": "bead_status", "status": "closed"},
        {"kind": "bead_revision", "revision": "r2"},
    ):
        data = call(
            server,
            "wait.for",
            {
                "condition": {**wanted, "bead": {"id": "fixture-1"}},
                "timeout_seconds": 1,
            },
        )["data"]
        assert data["outcome"] == "satisfied" and data["source_revision"] == "r2"

    monkeypatch.setattr(runtime.captures, "lane", lambda name: {"name": name})
    monkeypatch.setattr(
        runtime.captures,
        "freshness",
        lambda name: {"available": True, "mtime": time.time()},
    )
    fresh = call(
        server,
        "wait.for",
        {
            "condition": {
                "kind": "capture_freshness",
                "lane": "example",
                "max_age_seconds": 10,
            },
            "timeout_seconds": 1,
        },
    )["data"]
    assert fresh["outcome"] == "satisfied"
    assert fresh["evidence"]["lane"] == {"name": "example"}


@pytest.mark.parametrize("cancel", [True, False])
def test_slow_owner_cannot_outlive_the_wait_deadline_or_cancellation(
    tmp_path, monkeypatch, cancel
):
    from sinnix_agent_gateway.actions.waits import _wait_for

    _, runtime, _ = make_server(tmp_path, monkeypatch)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def get(project, bead):
        entered.set()
        try:
            assert release.wait(3)
            return {"status": "closed"}
        finally:
            finished.set()

    monkeypatch.setattr(runtime.beads, "get", get)
    request = WaitInput.model_validate(
        {
            "condition": {
                "kind": "bead_status",
                "bead": {"id": "fixture-1"},
                "status": "closed",
            },
            "timeout_seconds": 1,
        }
    )

    async def scenario():
        try:
            with anyio.move_on_after(0.2 if cancel else 2) as scope:
                result = await _wait_for(runtime, request)
                assert result.timed_out and result.continuation
                assert result.source_revision == "unobserved"
            assert (
                scope.cancel_called == cancel
                and entered.is_set()
                and not finished.is_set()
            )
        finally:
            release.set()
            assert finished.wait(1)

    anyio.run(scenario)


def test_wait_for_file_exists_polls_until_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, _ = make_server(tmp_path, monkeypatch)
    target = tmp_path / "out.txt"
    missing = call(
        server,
        "wait.for",
        {
            "condition": {"kind": "file_exists", "target": {"path": str(target)}},
            "timeout_seconds": 1,
            "poll_seconds": 0.05,
        },
    )["data"]
    assert missing["outcome"] == "timeout" and missing["polls"] >= 1
    assert missing["evidence"] == {"path": str(target), "exists": False}
    assert missing["continuation"] and missing["next_actions"] == ["wait.for"]

    target.write_text("x")
    present = call(
        server,
        "wait.for",
        {
            "condition": {"kind": "file_exists", "target": {"path": str(target)}},
            "timeout_seconds": 1,
        },
    )["data"]
    assert present["outcome"] == "satisfied" and present["polls"] == 0
    gone = call(
        server,
        "wait.for",
        {
            "condition": {
                "kind": "file_exists",
                "target": {"path": str(target)},
                "exists": False,
            },
            "timeout_seconds": 1,
            "poll_seconds": 0.05,
        },
    )["data"]
    assert gone["outcome"] == "timeout"


def test_wait_for_file_hash_and_missing_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, _ = make_server(tmp_path, monkeypatch)
    target = tmp_path / "hashed.txt"
    target.write_text("hello\n")
    digest = "5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03"
    hashed = call(
        server,
        "wait.for",
        {
            "condition": {
                "kind": "file_hash",
                "target": {"path": str(target)},
                "sha256": digest,
            },
            "timeout_seconds": 1,
        },
    )["data"]
    assert hashed["outcome"] == "satisfied" and hashed["source_revision"] == digest

    receipt = call(
        server,
        "wait.for",
        {
            "condition": {"kind": "receipt_appearance", "receipt_id": "never"},
            "timeout_seconds": 1,
            "poll_seconds": 0.05,
        },
    )["data"]
    assert receipt["outcome"] == "timeout" and receipt["evidence"]["available"] is False


def test_file_hash_wait_rereads_a_file_only_after_it_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Red if every poll rehashes an unchanged file, or a digest outlives its wait."""
    import hashlib

    from sinnix_agent_gateway import files

    server, _, _ = make_server(tmp_path, monkeypatch)
    target = tmp_path / "hashed.txt"
    target.write_text("old\n")
    reads: list[Path] = []
    real = files._sha256
    monkeypatch.setattr(files, "_sha256", lambda path: reads.append(path) or real(path))
    wanted = hashlib.sha256(b"new\n").hexdigest()

    def wait() -> dict:
        return call(
            server,
            "wait.for",
            {
                "condition": {
                    "kind": "file_hash",
                    "target": {"path": str(target)},
                    "sha256": wanted,
                },
                "timeout_seconds": 1,
                "poll_seconds": 0.05,
            },
        )["data"]

    unchanged = wait()
    assert unchanged["outcome"] == "timeout" and unchanged["polls"] >= 5
    assert len(reads) == 1

    target.write_text("new\n")
    changed = wait()
    assert changed["outcome"] == "satisfied" and len(reads) == 2
    # Nothing is kept between waits: a new wait reads the content again.
    assert wait()["outcome"] == "satisfied" and len(reads) == 3


def test_wait_condition_union_rejects_mixed_fields() -> None:
    with pytest.raises(ValueError):
        WaitInput.model_validate(
            {"condition": {"kind": "file_hash", "target": {"path": "/x"}}}
        )
    with pytest.raises(ValueError):
        WaitInput.model_validate({"condition": {"kind": "nope"}})


def test_events_tail_pages_with_a_scope_bound_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, _, fake = make_server(tmp_path, monkeypatch, with_git=True)
    fake.responses["job.list"] = {
        "jobs": [RUNNING],
        "total": 1,
        "truncated": False,
        "next_cursor": None,
        "snapshot": {
            "ordering": "created_at_desc_task_id_desc",
            "ceiling": ["x", "41"],
        },
    }
    first = call(
        server, "events.tail", {"limit": 50, "projects": [{"project": "fixture"}]}
    )
    assert first["result"]["outcome"] == "ok", first
    data = first["data"]
    assert data["project_refs"] == ["sinnix://projects/fixture"]
    assert data["next_cursor"] and "gateway.audit" in data["sources"]
    kinds = {event["kind"] for event in data["events"]}
    assert "job_state" in kinds

    second = call(
        server,
        "events.tail",
        {"cursor": data["next_cursor"], "projects": [{"project": "fixture"}]},
    )["data"]
    assert "job_state" not in {event["kind"] for event in second["events"]}

    tampered = data["next_cursor"][:-4] + "0000"
    stale = call(
        server,
        "events.tail",
        {"cursor": tampered, "projects": [{"project": "fixture"}]},
    )
    assert stale["error"]["code"] == "stale_cursor"


def test_wait_for_terminal_output_matches_captured_text_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if an empty capture satisfies "capture" from the owner metadata.

    The terminal owner answers {"operation": "capture", "result": <text>}; the
    pattern must be searched in the text alone.
    """
    server, runtime, _ = make_server(tmp_path, monkeypatch)
    screens = {"text": ""}

    class Terminals:
        def read(self, operation: str, arguments: dict) -> dict:
            assert operation == "capture"
            return {"operation": "capture", "result": screens["text"]}

    monkeypatch.setattr(runtime, "terminals", Terminals())
    request = {
        "condition": {"kind": "terminal_output", "match": "id:3", "pattern": "capture"},
        "timeout_seconds": 1,
        "poll_seconds": 0.05,
    }

    empty = call(server, "wait.for", request)["data"]
    assert empty["outcome"] == "timeout"
    assert empty["evidence"]["matched"] is False

    screens["text"] = "screen capture finished"
    present = call(server, "wait.for", request)["data"]
    assert present["outcome"] == "satisfied"
