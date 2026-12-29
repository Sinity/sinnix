"""Queue ordering and masked byte pages shared by the CLI and gateway."""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agentctl import artifacts, exclusion, job_queries, pueue
from agentctl.config import Config


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        project_roots=(),
        event_spool=tmp_path / "events.jsonl",
        state_dir=tmp_path / "state",
        agentctl_executable="agentctl",
    )


def task(
    config, number, *, status="Queued", group="normal", priority=0, dependencies=()
):
    name = f"fixture-job-{number}"
    config.inputs_dir.mkdir(parents=True, exist_ok=True)
    path = config.inputs_dir / f"{name}.json"
    path.write_text(
        json.dumps(
            {
                "job_id": name,
                "queue_task_id": number,
                "project_root": f"/fixture/project-{number}",
                "working_directory": f"/fixture/project-{number}",
                "pool": group,
                "log_path": str(config.jobs_dir / f"{name}.log"),
                "result_path": str(config.jobs_dir / f"{name}.result"),
            }
        )
    )
    return pueue.Task(
        task_id=number,
        label=f"fixture-{number}:check",
        group=group,
        status=status,
        result="Success" if status == "Done" else None,
        exit_code=0 if status == "Done" else None,
        path=f"/fixture/project-{number}",
        dependencies=dependencies,
        command=f"agentctl-run {path}",
        enqueued_at="2026-01-01T00:00:00+00:00",
        started_at="2026-01-01T00:00:00+00:00" if status == "Running" else None,
        priority=priority,
    )


def test_queue_orders_by_priority_and_reports_running_jobs(config, monkeypatch):
    ended = task(config, 1, status="Done")
    running = task(config, 2, status="Running")
    first = task(config, 3)
    urgent = task(config, 4, priority=50)
    current = pueue.Status(
        {entry.task_id: entry for entry in (ended, running, first, urgent)},
        {"normal": {"status": "Running", "parallel_tasks": 1}},
    )
    monkeypatch.setattr(pueue, "live", lambda: current)
    answer = job_queries.job_queue(
        config, job_queries.job_view(first), now=datetime(2026, 1, 1, 0, 1, tzinfo=UTC)
    )
    assert answer["position"] == 2 and answer["ahead"] == [4]
    assert answer["reason"] == "pool-full"
    assert [row["task_id"] for row in answer["occupied_by"]] == [2]
    assert [row["priority"] for row in answer["queued"]] == [50, 0]
    assert answer["occupied_by"][0]["working_directory"] == "/fixture/project-2"
    assert answer["oldest_queued_seconds"] == 60
    assert (
        job_queries.job_queue(config, job_queries.job_view(running))["reason"]
        == "running"
    )
    assert job_queries.job_queue(config, job_queries.job_view(ended)) is None
    missing = job_queries.queue_state(config, ["absent"])["absent"]
    assert missing["known"] is False and missing["running"] == []


def test_queue_reports_dependencies_pauses_and_available_slots(config, monkeypatch):
    dependency = task(config, 1, status="Running", group="bulk")
    blocked = task(config, 2, dependencies=(1,), priority=100)
    ready = task(config, 3)
    current = pueue.Status(
        {entry.task_id: entry for entry in (dependency, blocked, ready)},
        {"normal": {"status": "Running", "parallel_tasks": 1}},
    )
    monkeypatch.setattr(pueue, "live", lambda: current)
    answer = job_queries.job_queue(config, job_queries.job_view(blocked))
    assert answer["reason"] == "dependencies" and answer["waiting_for"] == [1]
    assert (
        job_queries.job_queue(config, job_queries.job_view(ready))["reason"] == "ready"
    )
    current.groups["normal"]["status"] = "Paused"
    assert (
        job_queries.job_queue(config, job_queries.job_view(ready))["reason"]
        == "group-paused"
    )
    current.groups["normal"]["status"] = "Running"
    current.tasks[3] = replace(ready, status="Paused")
    queued = task(config, 4)
    current.tasks[4] = queued
    answer = job_queries.job_queue(config, job_queries.job_view(queued))
    assert answer["reason"] == "pool-full"
    assert answer["occupied_by"][0]["phase"] == "paused"
    current.tasks[3] = replace(ready, status="Stashed")
    assert (
        job_queries.job_queue(config, job_queries.job_view(current.tasks[3]))["reason"]
        == "stashed"
    )


def test_admission_reports_only_the_live_measurement(config, monkeypatch, tmp_path):
    from agentctl.operator_view import Output

    monkeypatch.setenv(exclusion.DIRECTORY_VARIABLE, str(tmp_path))
    monkeypatch.setenv("PUEUE_ID", "44")
    wrapper = task(config, 42, status="Running")
    queued = task(config, 43)
    live = pueue.Status({42: wrapper, 43: queued}, {"normal": {"parallel_tasks": 1}})
    monkeypatch.setattr(pueue, "live", lambda: live)
    path = job_queries.launch_input_path(wrapper)
    with exclusion.waiting_state(path) as waiting:
        waiting.set(exclusion.MEASUREMENT_WAIT)
        (tmp_path / "measuring-stale").write_text("12")
        assert job_queries.waiting_for(wrapper) == exclusion.MEASUREMENT_WAIT
        with exclusion.held(
            "exclusive", cancelled=lambda: False, announce=lambda _: None
        ):
            view = job_queries.job_view(wrapper)
            detail = job_queries.job_queue(config, view)
            assert view["phase"] == detail["reason"] == "waiting"
            assert view["waiting_for"] == "waiting for measurement #44"
            output = Output(as_json=False)
            assert view["waiting_for"] in output.job_line(view)
            assert view["waiting_for"] in output.jobs_table([view])
            assert detail["running"][0]["admission_wait"] == view["waiting_for"]
            # The waiting wrapper still holds its own pool slot.
            blocked = job_queries.job_queue(config, job_queries.job_view(queued))
            assert blocked["reason"] == "pool-full"
            assert blocked["occupied_by"][0]["phase"] == "waiting"
        assert job_queries.waiting_for(wrapper) == exclusion.MEASUREMENT_WAIT
        waiting.set("waiting for a verification checkout")
        assert job_queries.waiting_for(wrapper) == "waiting for a verification checkout"
    assert job_queries.phase_of(wrapper) == "running"


def test_snapshot_and_detail_agree_on_priority_and_blockers(config, monkeypatch):
    entries = [task(config, number) for number in range(1, 10)]
    entries += [task(config, 10, priority=10), task(config, 11, dependencies=(10,))]
    live = pueue.Status(
        {entry.task_id: entry for entry in entries}, {"normal": {"parallel_tasks": 2}}
    )
    monkeypatch.setattr(pueue, "live", lambda: live)
    waits = job_queries.wait_reasons(entries, live.groups)
    for entry in entries:
        wait = waits[entry.task_id]["wait"]
        detail = job_queries.job_queue(config, job_queries.job_view(entry))
        assert wait["reason"] == detail["reason"]
        assert wait.get("position") == detail["position"]
        assert [row["task_id"] for row in wait.get("ahead", [])] == detail["ahead"][:4]
    assert waits[1]["wait"]["reason"] == "ready"
    assert waits[2]["wait"]["reason"] == "priority-order"
    assert waits[11]["wait"]["reason"] == "dependencies"


def test_queue_job_id_is_a_filter_without_searching_other_tasks(config, monkeypatch):
    first = task(config, 1)
    second = task(config, 2)
    current = pueue.Status(
        {1: second, 2: first},
        {"normal": {"status": "Running", "parallel_tasks": 1}},
    )
    monkeypatch.setattr(pueue, "live", lambda: current)
    answer = job_queries.job_queue(config, job_queries.job_view(first))
    assert answer["reason"] == "not-in-live-queue"
    assert answer["position"] is None and answer["occupied_by"] == []


def output(config, monkeypatch, *, content=b"", result=False):
    selected = task(config, 1, status="Running")
    document = job_queries.read_launch_input(config, selected)
    current = artifacts.begin(document, str(job_queries.launch_input_path(selected)))
    path = Path(current["result_path" if result else "log_path"])
    path.write_bytes(content)
    monkeypatch.setattr(pueue, "task", lambda number: selected if number == 1 else None)
    return selected, document, path


def test_byte_pages_mask_secrets_crossing_page_boundaries(config, monkeypatch):
    secret = "fixture-secret-value"
    monkeypatch.setenv("FIXTURE_API_KEY", secret)
    original = ("before " + secret + " after\n").encode()
    selected, _, _ = output(config, monkeypatch, content=original)
    split = original.index(secret.encode()) + 5
    first = job_queries.read_job_artifact(config, selected.task_id, limit=split).page
    second = job_queries.read_job_artifact(
        config, selected.task_id, offset=first["next_offset"], limit=1000
    ).page
    joined = b"".join(
        base64.b64decode(
            job_queries.read_job_artifact(
                config,
                selected.task_id,
                offset=page["offset"],
                limit=page["returned_bytes"],
                encoding="base64",
            ).page["base64"]
        )
        for page in (first, second)
    )
    assert first["offset"] == 0 and second["offset"] == split
    assert first["returned_bytes"] == split
    assert second["next_offset"] is None
    assert len(joined) == len(original) and b"[REDACTED" in joined
    assert secret[:5].encode() not in joined and secret[5:].encode() not in joined
    assert first["text"].encode() + second["text"].encode() == joined
    tail = job_queries.read_job_artifact(
        config, selected.task_id, offset=split - len(original)
    ).page
    assert tail == second


@pytest.mark.parametrize("limit", [1, 2, 3, 17, 4096])
def test_text_pages_join_to_the_whole_text(config, monkeypatch, limit):
    """Red if a page boundary inside a character damages it."""
    original = "zażółć gęślą jaźń 🦀\n" * 9
    selected, _, _ = output(config, monkeypatch, content=original.encode())
    pages = []
    offset = 0
    while offset is not None:
        page = job_queries.read_job_artifact(
            config, selected.task_id, offset=offset, limit=limit
        ).page
        assert "base64" not in page
        assert page["offset"] == offset and 0 < page["returned_bytes"] <= limit
        pages.append(page)
        offset = page["next_offset"]
    assert sum(page["returned_bytes"] for page in pages) == len(original.encode())
    if limit >= 4:  # A smaller page cannot hold every character whole.
        assert "".join(page["text"] for page in pages) == original


def test_binary_output_survives_as_base64_only(config, monkeypatch):
    original = bytes(range(256)) * 3
    selected, _, _ = output(config, monkeypatch, content=original)
    restored, offset = b"", 0
    while offset is not None:
        page = job_queries.read_job_artifact(
            config, selected.task_id, offset=offset, limit=100, encoding="base64"
        ).page
        assert "text" not in page
        restored += base64.b64decode(page["base64"])
        offset = page["next_offset"]
    assert restored == original
    with pytest.raises(job_queries.JobError, match="unknown encoding"):
        job_queries.read_job_artifact(config, selected.task_id, encoding="hex")


def test_tail_uses_one_observed_size_and_resumes_at_absolute_bytes(config, monkeypatch):
    selected, _, path = output(config, monkeypatch, content=b"before\nfirst")
    read = job_queries.masked_window

    def append_before_read(*args):
        with path.open("ab") as stream:
            stream.write(b" second")
        return read(*args)

    with monkeypatch.context() as patch:
        patch.setattr(job_queries, "masked_window", append_before_read)
        tail = job_queries.read_job_artifact(config, selected.task_id, offset=-5).page
    assert tail["text"] == "first"
    assert (tail["offset"], tail["size_bytes"], tail["next_offset"]) == (7, 12, None)
    assert not tail["complete"]
    resumed = job_queries.read_job_artifact(
        config, selected.task_id, offset=tail["offset"] + tail["returned_bytes"]
    ).page
    assert resumed["text"] == " second"
    page = job_queries.read_job_artifact(
        config, selected.task_id, offset=-99, limit=3
    ).page
    assert (page["offset"], page["text"], page["next_offset"]) == (0, "bef", 3)


def test_failure_excerpt_includes_the_end_of_a_large_log(config, monkeypatch):
    selected, _, _ = output(
        config, monkeypatch, content=b"prefix\n" * 20 + b"error: final\n"
    )
    monkeypatch.setattr(job_queries, "MAX_LOG_BYTES", 48)
    view = job_queries.job_detail(config, selected, 1)
    assert (
        job_queries.failure_excerpt(config, selected, observed=view)[-1]
        == "error: final"
    )


def test_result_pages_pin_the_attempt_and_preserve_all_bytes(config, monkeypatch):
    original = json.dumps({"message": "żółw" * 50}, ensure_ascii=False).encode()
    selected, document, _ = output(config, monkeypatch, content=original, result=True)
    first = job_queries.result(config, selected.task_id, limit=17)
    assert first["attempt"] == first["page"]["attempt"] == 1
    assert first["value"] is None and first["page"]["complete"] is False
    following = artifacts.begin(document, str(job_queries.launch_input_path(selected)))
    Path(following["result_path"]).write_text('{"next": true}')
    restored = bytearray()
    offset = 0
    while True:
        page = job_queries.read_job_artifact(
            config,
            selected.task_id,
            attempt=1,
            artifact="result",
            offset=offset,
            limit=17,
            encoding="base64",
        ).page
        restored.extend(base64.b64decode(page["base64"]))
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    assert bytes(restored) == original
    end = job_queries.result(
        config, selected.task_id, attempt=1, offset=-4, encoding="base64"
    )
    assert end["value"] is None
    assert base64.b64decode(end["page"]["base64"]) == original[-4:]
    assert job_queries.result(config, selected.task_id, offset=-100)["value"] == {
        "next": True
    }
    assert job_queries.result(config, selected.task_id)["value"] == {"next": True}
    assert job_queries.result(config, selected.task_id, attempt=1)[
        "value"
    ] == json.loads(original)


def test_result_page_uses_the_attempt_selected_before_a_retry_starts(
    config, monkeypatch
):
    selected = task(config, 1, status="Running")
    monkeypatch.setattr(pueue, "task", lambda number: selected)
    original_view = job_queries._select_attempt

    def start_after_view(config, current, launch_input, attempt, **selection):
        view = original_view(config, current, launch_input, attempt, **selection)
        if not view.records:
            document = job_queries.read_launch_input(config, current)
            started = artifacts.begin(
                document, str(job_queries.launch_input_path(current))
            )
            Path(started["result_path"]).write_text('{"started": true}')
        return view

    monkeypatch.setattr(job_queries, "_select_attempt", start_after_view)
    before = job_queries.result(config, selected.task_id)
    assert before["attempt"] == before["page"]["attempt"] == 0
    assert before["page"]["available"] is False
    after = job_queries.result(config, selected.task_id)
    assert after["attempt"] == 1 and after["value"] == {"started": True}


@pytest.mark.parametrize(
    "arguments",
    [
        {"offset": 0.5},
        {"offset": True},
        {"limit": 0},
        {"limit": True},
        {"limit": 8_000_001},
        {"artifact": "other"},
    ],
)
def test_output_page_rejects_invalid_ranges(config, monkeypatch, arguments):
    selected, _, _ = output(config, monkeypatch, content=b"fixture")
    with pytest.raises(job_queries.JobError):
        job_queries.read_job_artifact(config, selected.task_id, **arguments)


def test_wait_keeps_an_attempt_allocated_after_the_first_read(config, monkeypatch):
    selected = task(config, 1, status="Running")
    document = job_queries.read_launch_input(config, selected)
    monkeypatch.setattr(pueue, "task", lambda _: selected)

    def advance(*args, **kwargs):
        if not artifacts.attempts(document):
            artifacts.begin(document, "")
            raise pueue.PueueTimeout("interval")
        (record,) = artifacts.attempts(document)
        Path(record["artifacts"]["outcome"]).write_text(
            json.dumps({"outcome": "failed", "attempt": 1})
        )
        artifacts.begin(document, "")

    monkeypatch.setattr(pueue, "wait_for_completion", advance)
    observed = job_queries.wait(1, config=config)
    assert (observed["phase"], observed["attempt"]) == ("failed", 1)


def test_receipt_settles_only_the_observed_attempt_during_an_outage(
    config, monkeypatch
):
    selected, document, path = output(config, monkeypatch, content=b"original")
    job = document["job_id"]

    def offline(*args, **kwargs):
        raise pueue.PueueError("offline")

    def disconnect(*args, **kwargs):
        path.with_suffix(".outcome").write_text(
            json.dumps({"outcome": "failed", "attempt": 1, "exit_code": 7})
        )
        retry = artifacts.begin(document, "")
        Path(retry["log_path"]).write_text("retry")
        monkeypatch.setattr(pueue, "task", offline)
        offline()

    monkeypatch.setattr(pueue, "wait_for_completion", disconnect)
    observed = job_queries.wait(selected.task_id, config=config)
    assert (observed["phase"], observed["attempt"], observed["exit_code"]) == (
        "failed",
        1,
        7,
    )
    assert observed["queue_unavailable"] == "offline"
    assert job_queries.get_job(1, config, job, attempt=1)["phase"] == "failed"
    page = job_queries.read_job_artifact(config, 1, job, attempt=1).page
    assert page["text"] == "original"
    assert job_queries.logs(config, 1, job, attempt=1) == "original"
    for attempt in (None, 2):
        with pytest.raises(pueue.PueueError, match="offline"):
            job_queries.wait(1, config=config, job_id=job, attempt=attempt)
    with pytest.raises(job_queries.JobError, match="does not match"):
        job_queries.get_job(2, config, job, attempt=1)
    with pytest.raises(pueue.PueueError, match="offline"):
        job_queries.read_task(config, 1, job)


@pytest.mark.parametrize(
    "cause",
    [
        "Example.lean:5:4: error: unsolved goals",
        "Example.lean:7:2: error(lean.unknownIdentifier): unknown identifier",
        "error: Example.lean:2:3: type mismatch",
        "FAILED test_example.py::test_case",
        "AssertionError: expected 7",
        "subprocess.CalledProcessError: exit status 1",
        "json.decoder.JSONDecodeError: Expecting value",
        "E   AssertionError: expected 7",
        "error: could not compile crate (signal: 9, SIGKILL)",
    ],
)
def test_failure_lines_keep_the_first_cause_and_the_rerun_pointer(cause):
    from agentctl.devloop_adoption import answered

    pointer = "recorded as run 8; details: cargo xtask why 8"
    log = [
        "error: build failed",
        cause,
        *(["error: another"] * 8),
        pointer,
        *(["tail"] * 12),
        "  recorded as run 9",
    ]
    lines = job_queries.failure_lines("\n".join(log))
    assert len(lines) == 12 and lines[0] == cause and pointer in lines
    assert answered(lines) == (True, "why")
    assert answered(
        ["error: build failed", "error: could not compile crate", pointer]
    ) == (False, "why")
