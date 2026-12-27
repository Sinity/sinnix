from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path

import pytest
from sinnix_agent_gateway.audit import AuditService
from sinnix_agent_gateway.config import GatewayConfig, ProjectConfig
from sinnix_agent_gateway.events import (
    MAX_EVENT_PROJECTS,
    EventCursorError,
    NormalizedEventService,
    Step,
    merge_events,
)


class FakeProjects:
    def __init__(self, project: Path):
        self.config = type(
            "Config", (), {"projects": {"fixture": ProjectConfig("fixture", project)}}
        )()
        self.revision = "git-a"

    def summary(self, project_id: str) -> dict[str, object]:
        return {"project_id": project_id, "head": self.revision}


class FakeBeads:
    def __init__(self) -> None:
        self.revision = "beads-a"

    def task_authority_status(self, project_id: str) -> dict[str, object]:
        return {"project_id": project_id, "revision": self.revision}


def service(
    tmp_path: Path,
) -> tuple[NormalizedEventService, FakeProjects, FakeBeads, AuditService]:
    projects = FakeProjects(tmp_path / "project")
    beads = FakeBeads()
    config = GatewayConfig(
        state_dir=tmp_path / "state",
        projects={"fixture": projects.config.projects["fixture"]},
    )
    audit = AuditService(config)
    transitions = tmp_path / "transitions.jsonl"
    transitions.write_text(
        '{"schema":"sinnix-health-transition-v1","event_id":"transition-1"}\n'
    )
    return (
        NormalizedEventService(
            cursor_key=b"e" * 32,
            projects=projects,  # type: ignore[arg-type]
            beads=beads,  # type: ignore[arg-type]
            audit=audit,
            transitions_path=transitions,
        ),
        projects,
        beads,
        audit,
    )


def test_events_normalize_owner_revisions_without_fabricating_exact_events(
    tmp_path: Path,
) -> None:
    events, projects, beads, audit = service(tmp_path)
    audit.append("fixture.read", "ok", {"target_refs": ["sinnix://projects/fixture"]})

    first = events.read(limit=20)
    assert {row["kind"] for row in first["events"]} >= {
        "gateway_receipt",
        "git_revision",
        "owner_revision",
        "runtime_transition",
    }
    assert all(
        row["exact"] is True
        for row in first["events"]
        if row["kind"] in {"gateway_receipt", "runtime_transition"}
    )
    assert all(
        row["exact"] is False
        for row in first["events"]
        if row["kind"] in {"git_revision", "owner_revision"}
    )
    assert all(
        "ref" not in row
        for row in first["events"]
        if row["kind"] == "runtime_transition"
    )

    second = events.read(limit=20, cursor=first["next_cursor"])
    assert not [
        row
        for row in second["events"]
        if row["kind"] in {"git_revision", "owner_revision"}
    ]
    projects.revision = "git-b"
    beads.revision = "beads-b"
    third = events.read(limit=20, cursor=second["next_cursor"])
    assert {row["kind"] for row in third["events"]} >= {
        "git_revision",
        "owner_revision",
    }


def test_event_cursor_is_opaque_tamper_and_scope_bound(tmp_path: Path) -> None:
    events, _projects, _beads, _audit = service(tmp_path)
    cursor = events.read(limit=2)["next_cursor"]
    altered = cursor[:-1] + ("0" if cursor[-1] != "0" else "1")
    with pytest.raises(EventCursorError, match="authentication"):
        events.read(limit=2, cursor=altered)
    with pytest.raises(EventCursorError, match="scope"):
        events.read(
            limit=2,
            project_ids=["fixture"],
            cursor=events.cursor.encode(
                {
                    "audit_sequence": 0,
                    "runtime_offset": 0,
                    "runtime_generation": None,
                    "owner_revisions": {},
                    "job_revision": None,
                },
                ["other"],
            ),
        )


def test_event_cursor_secret_is_private_and_bounded(
    tmp_path: Path,
) -> None:
    events, _projects, _beads, _audit = service(tmp_path)
    cursor = events.read(limit=2)["next_cursor"]
    rotated = NormalizedEventService(
        cursor_key=b"r" * 32,
        projects=events.projects,  # type: ignore[arg-type]
        beads=events.beads,  # type: ignore[arg-type]
        audit=events.audit,
        transitions_path=events.transitions_path,
    )
    with pytest.raises(EventCursorError, match="authentication"):
        rotated.read(limit=2, cursor=cursor)
    with pytest.raises(EventCursorError, match="too large"):
        events.read(limit=2, cursor="x" * 4_097)


def test_event_scope_bound_matches_cursor_capacity(tmp_path: Path) -> None:
    project_ids = [f"project-{index:02d}" for index in range(MAX_EVENT_PROJECTS + 1)]
    projects = FakeProjects(tmp_path / "project")
    projects.config.projects = {
        project_id: ProjectConfig(project_id, tmp_path / project_id)
        for project_id in project_ids
    }
    beads = FakeBeads()
    config = GatewayConfig(
        state_dir=tmp_path / "state", projects=projects.config.projects
    )
    audit = AuditService(config)
    events = NormalizedEventService(
        cursor_key=b"e" * 32,
        projects=projects,  # type: ignore[arg-type]
        beads=beads,  # type: ignore[arg-type]
        audit=audit,
        transitions_path=tmp_path / "missing.jsonl",
    )

    page = events.read(limit=1_000, project_ids=project_ids[:MAX_EVENT_PROJECTS])
    assert len(page["next_cursor"].encode()) <= 4_096
    events.read(
        limit=1_000,
        project_ids=project_ids[:MAX_EVENT_PROJECTS],
        cursor=page["next_cursor"],
    )
    with pytest.raises(ValueError, match="1-16 projects"):
        events.read(limit=1_000, project_ids=project_ids)


def test_event_cursor_state_and_runtime_continuation_preserve_rows(
    tmp_path: Path,
) -> None:
    events, _projects, _beads, _audit = service(tmp_path)
    events.transitions_path.write_text(
        "".join(
            f'{{"schema":"sinnix-health-transition-v1","event_id":"row-{i}","data":"{i}"}}\n'
            for i in range(4)
        )
    )
    seen: list[str] = []
    cursor = None
    for _ in range(8):
        page = events.read(limit=1, cursor=cursor)
        seen.extend(
            row["event_id"]
            for row in page["events"]
            if row["event_id"].startswith("row-")
        )
        cursor = page["next_cursor"]
        assert len(cursor.encode()) <= 4_096
        if not page["truncated"]:
            break
    assert seen == ["row-0", "row-1", "row-2", "row-3"]
    assert len(seen) == len(set(seen))


@pytest.mark.parametrize("limit", [1, 2])
def test_receipt_on_every_read_cannot_starve_other_event_sources(
    tmp_path: Path, limit: int
) -> None:
    events, _projects, _beads, audit = service(tmp_path)
    events.jobs = lambda _limit, _cursor: {
        "jobs": [{"task_id": "job-1", "state": {"phase": "running"}}],
    }
    cursor = None
    seen: set[str] = set()
    for _ in range(16):
        page = events.read(limit=limit, cursor=cursor)
        assert len(page["events"]) <= limit
        seen.update(row["kind"] for row in page["events"])
        cursor = page["next_cursor"]
        audit.append(
            "events.tail", "ok", {"target_refs": ["sinnix://projects/fixture"]}
        )
    assert {
        "gateway_receipt",
        "git_revision",
        "owner_revision",
        "job_state",
        "runtime_transition",
    } <= seen


def test_continuation_rotates_across_selected_project_owners(tmp_path: Path) -> None:
    events, projects, _beads, audit = service(tmp_path)
    projects.config.projects = {
        name: ProjectConfig(name, tmp_path / name)
        for name in ("alpha", "beta", "gamma", "delta")
    }
    cursor = None
    seen: set[str] = set()
    for _ in range(40):
        page = events.read(limit=1, cursor=cursor)
        seen.update(
            row["data"]["project_id"]
            for row in page["events"]
            if row["kind"] == "git_revision"
        )
        cursor = page["next_cursor"]
        audit.append("events.tail", "ok", {})
    assert seen == {"alpha", "beta", "gamma", "delta"}


def test_changing_git_does_not_hide_beads_revision(tmp_path: Path) -> None:
    events, projects, beads, audit = service(tmp_path)
    projects.config.projects = {
        name: ProjectConfig(name, tmp_path / name)
        for name in ("alpha", "beta", "gamma", "delta")
    }
    cursor = None
    seen: dict[str, set[str]] = {"git_revision": set(), "owner_revision": set()}
    for index in range(45):
        projects.revision = f"git-{index}"
        beads.revision = f"beads-{index}"
        page = events.read(limit=1, cursor=cursor)
        for row in page["events"]:
            if row["kind"] in seen:
                seen[row["kind"]].add(row["data"]["project_id"])
        cursor = page["next_cursor"]
        audit.append("events.tail", "ok", {})
    assert all(
        projects_seen == set(projects.config.projects)
        for projects_seen in seen.values()
    )


def test_cursor_continues_with_v3_source_rotation(tmp_path: Path) -> None:
    events, _projects, _beads, _audit = service(tmp_path)
    state = events.cursor._initial_state()
    state.pop("source_turn")
    state.pop("project_offset")
    body = {"v": 2, "scope": events.cursor._scope(["fixture"]), "state": state}
    payload = (
        base64.urlsafe_b64encode(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        )
        .decode()
        .rstrip("=")
    )
    mac = hmac.new(events.cursor._key, payload.encode(), hashlib.sha256).hexdigest()
    page = events.read(limit=1, cursor=f"{payload}.{mac}")
    assert page["events"]
    assert events.cursor.decode(page["next_cursor"], ["fixture"])["source_turn"] == 1


@pytest.mark.parametrize("change", ["replace", "truncate"])
def test_runtime_cursor_rejects_replaced_or_truncated_ledger(
    tmp_path: Path, change: str
) -> None:
    events, _projects, _beads, _audit = service(tmp_path)
    events.transitions_path.write_text(
        json.dumps(
            {
                "schema": "sinnix-health-transition-v1",
                "event_id": "old",
                "data": "x" * 512,
            }
        )
        + "\n"
    )
    page = events.read(limit=20)
    assert any(row["event_id"] == "old" for row in page["events"])

    replacement = (
        json.dumps({"schema": "sinnix-health-transition-v1", "event_id": "new"}) + "\n"
    )
    if change == "replace":
        replacement_path = tmp_path / "replacement.jsonl"
        replacement_path.write_text(replacement)
        replacement_path.replace(events.transitions_path)
    else:
        events.transitions_path.write_text(replacement)

    with pytest.raises(EventCursorError, match="runtime event cursor is stale"):
        events.read(limit=20, cursor=page["next_cursor"])


def test_legacy_offset_cursor_is_explicitly_stale(tmp_path: Path) -> None:
    events, _projects, _beads, _audit = service(tmp_path)
    body = {
        "v": 1,
        "scope": events.cursor._scope(["fixture"]),
        "state": {
            "audit_sequence": 0,
            "runtime_offset": 1,
            "owner_revisions": {},
            "job_revision": None,
        },
    }
    payload = (
        base64.urlsafe_b64encode(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        )
        .decode()
        .rstrip("=")
    )
    mac = hmac.new(events.cursor._key, payload.encode(), hashlib.sha256).hexdigest()

    with pytest.raises(EventCursorError, match="legacy event cursor is stale"):
        events.read(limit=20, cursor=f"{payload}.{mac}")


def test_full_page_still_checks_runtime_ledger_generation(tmp_path: Path) -> None:
    events, _projects, _beads, audit = service(tmp_path)
    audit.append("fixture.read", "ok", {})
    page = events.read(limit=1)
    assert len(page["events"]) == 1
    assert page["sources"]["health.transitions"]["availability"] == "available"

    replacement_path = tmp_path / "replacement.jsonl"
    replacement_path.write_text(
        '{"schema":"sinnix-health-transition-v1","event_id":"new"}\n'
    )
    replacement_path.replace(events.transitions_path)
    audit.append("fixture.read", "ok", {})

    with pytest.raises(EventCursorError, match="runtime event cursor is stale"):
        events.read(limit=1, cursor=page["next_cursor"])


def test_event_cursor_state_is_bounded_independently_of_job_population(
    tmp_path: Path,
) -> None:
    events, _projects, _beads, _audit = service(tmp_path)
    jobs = [
        {"task_id": f"job-{index}", "state": {"phase": "running"}}
        for index in range(10_000)
    ]
    events.jobs = lambda _limit, _cursor: {
        "jobs": jobs,
        "snapshot": {"ordering": "created_at_desc_task_id_desc", "ceiling": ["", ""]},
    }

    response = events.read(limit=1_000)
    assert len(response["next_cursor"].encode()) <= 4_096
    job_events = [row for row in response["events"] if row["kind"] == "job_state"]
    assert len(job_events) == 1
    assert job_events[0]["data"]["truncated"] is True


def test_event_job_observation_ignores_event_page_size(
    tmp_path: Path,
) -> None:
    """Anti-vacuity: changing only requested page size must not fabricate a
    job_state domain transition."""
    events, _projects, _beads, audit = service(tmp_path)
    calls: list[int] = []

    def jobs(limit: int, _cursor: str | None) -> dict[str, object]:
        calls.append(limit)
        return {
            "jobs": [{"task_id": "job-1", "state": {"phase": "running"}}],
            "next_cursor": "more",
            "omitted": {"active": 1, "terminal": 0},
            "coverage": {
                "active": {"total": 2, "returned": 1},
                "terminal": {"total": 0, "returned": 0},
            },
        }

    events.jobs = jobs
    small = events.read(limit=1)
    large = events.read(limit=50)
    assert set(calls) == {100}
    assert small["sources"]["jobs"]["revision"] == large["sources"]["jobs"]["revision"]
    assert small["sources"]["jobs"]["incomplete"] is True
    assert small["sources"]["jobs"]["omitted"]["active"] == 1
    large_jobs = [row for row in large["events"] if row["kind"] == "job_state"]
    assert len(large_jobs) == 1
    continued = events.read(limit=50, cursor=large["next_cursor"])
    assert not [row for row in continued["events"] if row["kind"] == "job_state"]
    audit.append("fixture.read", "ok", {"target_refs": ["sinnix://projects/fixture"]})
    with_receipt = events.read(limit=5, cursor=continued["next_cursor"])
    assert [row for row in with_receipt["events"] if row["kind"] == "gateway_receipt"]
    assert not [row for row in with_receipt["events"] if row["kind"] == "job_state"]


def test_oversized_runtime_row_is_compacted_without_advancing_past_next_row(
    tmp_path: Path,
) -> None:
    events, _projects, _beads, _audit = service(tmp_path)
    events.transitions_path.write_text(
        json.dumps(
            {
                "schema": "sinnix-health-transition-v1",
                "event_id": "huge",
                "data": "x" * 1_100_000,
            }
        )
        + "\n"
        + json.dumps({"schema": "sinnix-health-transition-v1", "event_id": "after"})
        + "\n"
    )
    cursor = None
    runtime = None
    first = None
    for _ in range(10):
        first = events.read(limit=1, cursor=cursor)
        cursor = first["next_cursor"]
        runtime = next(
            (row for row in first["events"] if row["data"].get("truncated") is True),
            None,
        )
        if runtime is not None:
            break
    assert runtime is not None
    assert runtime["data"]["truncated"] is True
    second = events.read(limit=1, cursor=cursor)
    assert [
        row["event_id"] for row in second["events"] if row["event_id"] == "after"
    ] == ["after"]


@pytest.mark.parametrize("change", ["launch", "attempt", "phase"])
def test_job_observation_preserves_owner_launch_and_attempt(
    tmp_path: Path, change: str
) -> None:
    from sinnix_agent_gateway.execution import job_payload

    events, *_ = service(tmp_path)
    owner = {"task_id": 7, "job_id": "fixture-A", "attempt": 1, "phase": "running"}
    events.jobs = lambda _limit, _cursor: {"jobs": [job_payload(owner)]}
    first = events.read(limit=50)
    if change == "launch":
        owner["job_id"] = "fixture-B"
    elif change == "attempt":
        owner["attempt"] = 2
    else:
        owner["phase"] = "succeeded"
    changed = events.read(limit=50, cursor=first["next_cursor"])
    rows = [row for row in changed["events"] if row["kind"] == "job_state"]
    assert len(rows) == 1
    assert (
        changed["sources"]["jobs"]["revision"] != first["sources"]["jobs"]["revision"]
    )
    assert rows[0]["data"]["jobs"][0]["job_id"] == owner["job_id"]
    assert rows[0]["data"]["jobs"][0]["attempt"] == owner["attempt"]
    assert rows[0]["exact"] is False
    unchanged = events.read(limit=50, cursor=changed["next_cursor"])
    assert not [row for row in unchanged["events"] if row["kind"] == "job_state"]


def test_job_observation_ignores_owner_list_reordering(tmp_path: Path) -> None:
    from sinnix_agent_gateway.execution import job_payload

    events, *_ = service(tmp_path)
    owners = [
        {"task_id": n, "job_id": f"fixture-{n}", "attempt": 1, "phase": "running"}
        for n in (7, 8)
    ]
    events.jobs = lambda _limit, _cursor: {
        "jobs": [job_payload(owner) for owner in owners]
    }
    first = events.read(limit=50)
    owners.reverse()
    same = events.read(limit=50, cursor=first["next_cursor"])
    assert same["sources"]["jobs"]["revision"] == first["sources"]["jobs"]["revision"]
    assert not [row for row in same["events"] if row["kind"] == "job_state"]
    owners[0]["task_id"] = 9
    moved = events.read(limit=50, cursor=same["next_cursor"])
    assert [row for row in moved["events"] if row["kind"] == "job_state"]


def test_job_observation_labels_missing_owner_identity(tmp_path: Path) -> None:
    from sinnix_agent_gateway.execution import job_payload

    events, *_ = service(tmp_path)
    owner = {"task_id": 7, "phase": "running"}
    events.jobs = lambda _limit, _cursor: {"jobs": [job_payload(owner)]}
    first = events.read(limit=50)
    assert first["sources"]["jobs"]["identity_incomplete"] is True
    row = next(row for row in first["events"] if row["kind"] == "job_state")
    assert row["data"]["jobs"][0]["job_id"] is None
    assert row["data"]["jobs"][0]["attempt"] is None
    assert row["data"]["identity_incomplete"] is True
    owner.update(job_id="fixture-A", attempt=1)
    recovered = events.read(limit=50, cursor=first["next_cursor"])
    assert recovered["sources"]["jobs"]["identity_incomplete"] is False
    assert [row for row in recovered["events"] if row["kind"] == "job_state"]


def _numbered(name: str, count: int, *, ordered: bool = True):
    """A source whose cursor field is the number of the last emitted event."""

    def stream(state):
        for number in range(state.get(name, 0) + 1, count + 1):
            yield Step({"id": f"{name}-{number}", "at": 1}, {name: number}, {}, ordered)

    return stream


@pytest.mark.parametrize("size", [1, 2, 3, 7])
def test_merge_neither_skips_nor_repeats_across_pages(size: int) -> None:
    """Every event has the same timestamp and a page may end inside a source."""
    counts = {"a": 3, "b": 1, "c": 5}
    state: dict = {"owner_revisions": {}}
    seen: list[str] = []
    turn = 0
    for _ in range(20):
        if len(seen) == 9 and counts["b"] == 1:
            counts["b"] = 2  # a late arrival, after the source was exhausted
        page: list[str] = []

        def accept(event, page=page) -> bool:
            if len(page) == size:
                return False
            page.append(event["id"])
            return True

        names = list(counts)[turn:] + list(counts)[:turn]
        state, pending = merge_events(
            [_numbered(name, counts[name])(state) for name in names], state, accept
        )
        assert len(page) <= size
        assert pending is (len(seen) + len(page) < sum(counts.values()))
        seen += page
        turn = (turn + 1) % 3
    assert sorted(seen) == sorted(
        f"{name}-{number}" for name, n in counts.items() for number in range(1, n + 1)
    )
    assert seen[-1] == "b-2"


def test_merge_moves_past_an_unreportable_row_but_not_a_refused_event() -> None:
    def ordered():
        yield Step(None, {"offset": 10})
        yield Step({"id": "big"}, {"offset": 20})
        yield Step({"id": "small"}, {"offset": 30})

    def independent():
        yield Step({"id": "big"}, owner_revisions={"x": "1"}, ordered=False)
        yield Step({"id": "small"}, owner_revisions={"y": "1"}, ordered=False)

    before = {"offset": 0, "owner_revisions": {"x": "0"}}
    state, pending = merge_events(
        [ordered(), independent()], before, lambda event: event["id"] == "small"
    )
    assert state == {"offset": 10, "owner_revisions": {"x": "0", "y": "1"}}
    assert pending is True
    assert before == {"offset": 0, "owner_revisions": {"x": "0"}}


def test_a_failed_owner_neither_hides_others_nor_loses_its_position(
    tmp_path: Path,
) -> None:
    events, projects, beads, _audit = service(tmp_path)
    first = events.read(limit=20)
    healthy = beads.task_authority_status

    def failed(_project_id: str):
        raise RuntimeError("owner is down")

    beads.task_authority_status = failed
    projects.revision = "git-b"
    second = events.read(limit=20, cursor=first["next_cursor"])
    assert second["sources"]["beads:fixture"] == {
        "availability": "unavailable",
        "reason": "owner is down",
    }
    assert [row["kind"] for row in second["events"]] == ["git_revision"]
    beads.task_authority_status = healthy
    third = events.read(limit=20, cursor=second["next_cursor"])
    assert third["events"] == [] and third["truncated"] is False
