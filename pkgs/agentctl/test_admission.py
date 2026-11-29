"""Memory admission: held jobs start across pools only when free memory holds them."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

import pytest
from agentctl import admission, job_queries, launch
from agentctl import run as run_module
from agentctl.config import Config, ConfigError, PoolPolicy, load_config
from agentctl.launch_input import write_input
from agentctl.projects import load_project_adapter
from conftest import FakePueue, read_launch


@pytest.fixture
def reserving(config: Config) -> Config:
    """Normal and bulk jobs reserve memory; pytest jobs are admitted by slots."""
    return replace(
        config,
        pools={
            "normal": PoolPolicy(1, 4096),
            "bulk": PoolPolicy(1, 6144),
            "pytest": PoolPolicy(1, 0),
        },
    )


def start(config: Config, project_root: Path, operation: str) -> dict[str, Any]:
    project = load_project_adapter(project_root)
    return launch.start_operation(config, project, project.operation(operation))


def started_running(fake: FakePueue, config: Config, root: Path, op: str) -> int:
    """Start a job that admission releases, and let pueue run it."""
    task_id = start(config, root, op)["task_id"]
    assert fake.task(task_id).status == "Queued"
    fake.running(task_id)
    return task_id


def events(config: Config) -> list[dict[str, Any]]:
    if not config.event_spool.exists():
        return []
    return [json.loads(line) for line in config.event_spool.read_text().splitlines()]


def test_a_reserved_job_is_held_and_released_when_the_plane_has_room(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    plane: Callable[..., None],
) -> None:
    plane(7680, 300)

    started = start(reserving, project_root, "check")

    assert fake_pueue.added[0]["stashed"] is True
    assert fake_pueue.enqueued == [started["task_id"]]
    task = fake_pueue.task(started["task_id"])
    assert task.status == "Queued"
    written = read_launch(reserving, task)
    # Released: the hold is cleared, the reservation stays on the record.
    assert written["admission"] == {"memory_mib": 4096, "source": "pool"}
    assert written["environment"]["AGENTCTL_ADMISSION_MEMORY_MIB"] == "4096"
    [event] = [row for row in events(reserving) if row["kind"] == "admission"]
    assert event["task_id"] == started["task_id"]
    assert event["memory_mib"] == 4096


def test_a_job_the_plane_cannot_hold_waits_for_memory_across_pools(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    plane: Callable[..., None],
) -> None:
    """Breaks if pools admit independently again: the bulk job would start
    beside the normal one and overfill the 7.5 GiB plane."""
    plane(7680, 300)
    first = started_running(fake_pueue, reserving, project_root, "check")

    second = start(reserving, project_root, "nightly")

    assert fake_pueue.task(second["task_id"]).status == "Stashed"
    assert second["phase"] == "waiting-memory"
    assert {key: second["wait"][key] for key in ("reason", "memory_mib", "free_mib", "bound")} == {
        "reason": "memory",
        "memory_mib": 6144,
        # 7680 - 300 used now - 4096 reserved by the running check.
        "free_mib": 3284,
        "bound": "ceiling",
    }
    assert admission.wait_line(second["wait"]) == (
        "waiting for memory: needs 6144 MiB, 3284 MiB free under the job plane's ceiling"
    )
    [row] = [
        row
        for row in job_queries.list_jobs(config=reserving)
        if row["task_id"] == second["task_id"]
    ]
    assert row["phase"] == "waiting-memory"
    snapshot = job_queries.snapshot_jobs(10, reserving)
    [held] = [row for row in snapshot["jobs"] if row["task_id"] == second["task_id"]]
    assert held["wait"]["reason"] == "memory"
    assert held["phase"] == "waiting-memory"
    queue = job_queries.job_queue(reserving, second)
    assert queue["reason"] == "memory"
    detail = job_queries.get_job(second["task_id"], reserving)
    assert detail["phase"] == "waiting-memory"
    assert detail["wait"]["memory_mib"] == 6144

    # The check finishes; its wrapper's pass releases the bulk job.
    fake_pueue.succeed(first)
    passed = admission.admit(reserving)

    assert [row["task_id"] for row in passed["released"]] == [second["task_id"]]
    assert fake_pueue.task(second["task_id"]).status == "Queued"


def test_a_job_using_more_than_it_reserved_is_charged_what_it_uses(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    plane: Callable[..., None],
) -> None:
    plane(7680, 0)
    running = started_running(fake_pueue, reserving, project_root, "nightly")
    unit = job_queries.unit_of(fake_pueue.task(running))
    plane(7680, 7300, {unit: 7000})

    held = start(reserving, project_root, "check")

    assert held["wait"]["free_mib"] == 380
    assert fake_pueue.task(held["task_id"]).status == "Stashed"


def test_the_first_held_job_starts_when_no_reserved_job_runs(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    plane: Callable[..., None],
) -> None:
    """A reservation above the ceiling, or memory held by unreserved work such
    as agents waiting on this very build, must not hold the queue for good."""
    plane(4096, 3000)

    started = start(reserving, project_root, "nightly")

    assert fake_pueue.task(started["task_id"]).status == "Queued"


def test_a_held_job_whose_pool_is_full_does_not_block_other_pools(
    fake_pueue: FakePueue, reserving: Config, project_root: Path
) -> None:
    started_running(fake_pueue, reserving, project_root, "check")

    second = start(reserving, project_root, "check")
    other = start(reserving, project_root, "nightly")

    assert fake_pueue.task(second["task_id"]).status == "Stashed"
    assert second["phase"] == "queued"
    assert second["wait"]["reason"] == "pool-full"
    assert fake_pueue.task(other["task_id"]).status == "Queued"


def _age_hold(config: Config, fake: FakePueue, task_id: int, seconds: int) -> None:
    task = fake.task(task_id)
    path = job_queries.launch_input_path(task)
    document = read_launch(config, task)
    since = datetime.now(UTC) - timedelta(seconds=seconds)
    document["admission"]["held_since"] = since.isoformat(timespec="seconds")
    write_input(path, document)


@pytest.mark.parametrize(
    ("waited", "passes"),
    [(60, True), (admission.HEAD_OF_LINE_SECONDS + 1, False)],
)
def test_a_smaller_job_passes_a_held_one_only_until_that_has_waited_long(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    plane: Callable[..., None],
    waited: int,
    passes: bool,
) -> None:
    config = replace(
        reserving, pools={**reserving.pools, "pytest": PoolPolicy(1, 1024)}
    )
    plane(7680, 0)
    started_running(fake_pueue, config, project_root, "check")
    big = start(config, project_root, "nightly")
    _age_hold(config, fake_pueue, big["task_id"], waited)

    small = start(config, project_root, "verify")

    assert (fake_pueue.task(small["task_id"]).status == "Queued") is passes
    if not passes:
        assert small["wait"]["behind"]["task_id"] == big["task_id"]


def test_an_operator_stash_is_never_released(
    fake_pueue: FakePueue, reserving: Config, project_root: Path
) -> None:
    project = load_project_adapter(project_root)
    stashed = launch.enqueue(
        reserving,
        project=project,
        operation="check",
        label="fixture:check",
        group="normal",
        argv=["true"],
        working_directory=project_root,
        timeout_seconds=60,
        result_kind="exit",
        environment={},
        stashed=True,
    )

    admission.admit(reserving)

    assert fake_pueue.task(stashed["task_id"]).status == "Stashed"
    assert fake_pueue.enqueued == []
    assert job_queries.job_queue(reserving, stashed)["reason"] == "stashed"


def test_an_unreserved_job_is_added_to_its_pool_directly(
    fake_pueue: FakePueue, reserving: Config, project_root: Path
) -> None:
    started = start(reserving, project_root, "verify")

    assert fake_pueue.added[0]["stashed"] is False
    assert "admission" not in read_launch(
        reserving, fake_pueue.task(started["task_id"])
    )


def test_a_reserved_deferral_is_kept_by_admission_not_by_pueue_delay(
    fake_pueue: FakePueue, reserving: Config, project_root: Path
) -> None:
    """pueue's delayed enqueue would put the job in its pool unadmitted."""
    project = load_project_adapter(project_root)
    until = (datetime.now(UTC) + timedelta(hours=1)).isoformat(timespec="seconds")
    held = launch.enqueue(
        reserving,
        project=project,
        operation="check",
        label="fixture:check",
        group="normal",
        argv=["true"],
        working_directory=project_root,
        timeout_seconds=60,
        result_kind="exit",
        environment={},
        deferred={"reason": "quota", "until": until, "delay_seconds": 3600},
    )

    assert fake_pueue.added[0]["delay_seconds"] is None
    assert fake_pueue.task(held["task_id"]).status == "Stashed"
    assert held["wait"]["reason"] == "deferred"


def test_a_retried_reserved_job_is_held_again(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    plane: Callable[..., None],
) -> None:
    plane(7680, 0)
    first = started_running(fake_pueue, reserving, project_root, "check")
    fake_pueue.fail(first, exit_code=1)
    started_running(fake_pueue, reserving, project_root, "nightly")

    launch.retry(reserving, first)

    task = fake_pueue.task(first)
    assert task.status == "Stashed"
    assert admission.is_held(read_launch(reserving, task))


def test_a_finishing_wrapper_runs_a_pass_only_as_a_queue_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[int | None] = []
    monkeypatch.setattr(
        admission, "admit", lambda config, *, exclude=None: calls.append(exclude)
    )
    launched = {"environment": {"AGENTCTL_CONFIG": str(tmp_path / "absent.json")}}

    run_module._admit_after(launched)
    monkeypatch.setenv("PUEUE_ID", "17")
    run_module._admit_after(launched)

    assert calls == [17]


def test_a_pool_declares_its_default_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    location = tmp_path / "agentctl.json"
    location.write_text(
        json.dumps({"pools": {"normal": {"parallel": 1, "memory_mib": 4096}}})
    )
    assert load_config(location).pools["normal"] == PoolPolicy(1, 4096)
    location.write_text(
        json.dumps({"pools": {"normal": {"parallel": 1, "memory_mib": -1}}})
    )
    with pytest.raises(ConfigError, match="memory_mib"):
        load_config(location)


def test_plane_usage_excludes_clean_page_cache(tmp_path: Path) -> None:
    cgroup = tmp_path / "cg"
    cgroup.mkdir()
    (cgroup / "memory.current").write_text(str(5000 * admission.MIB))
    (cgroup / "memory.stat").write_text(
        f"anon {1000 * admission.MIB}\nfile {3500 * admission.MIB}\n"
        f"shmem {500 * admission.MIB}\n"
    )
    # 5000 - (3500 file - 500 tmpfs) = 2000 MiB that reclaim cannot free.
    assert admission._unreclaimable_mib(cgroup) == 2000


def test_free_memory_is_what_the_host_has_available_less_the_margin_and_growth(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    plane: Callable[..., None],
) -> None:
    """Breaks if admission compares against a fixed partition again: with no
    plane ceiling, the host's available memory alone decides."""
    config = reserving
    margin = admission.MARGIN_MIB
    plane(None, available_mib=margin + 10000)
    running = started_running(fake_pueue, config, project_root, "check")
    unit = job_queries.unit_of(fake_pueue.task(running))
    # The check holds 1000 MiB now (already missing from MemAvailable) and
    # may still grow by 3096 to its 4096 MiB reservation.
    plane(None, 1000, {unit: 1000}, available_mib=margin + 9000)

    held = start(config, project_root, "nightly")

    assert {key: held["wait"][key] for key in ("reason", "memory_mib", "free_mib", "bound")} == {
        "reason": "memory",
        "memory_mib": 6144,
        "free_mib": 9000 - 3096,
        "bound": "host",
    }
    assert admission.wait_line(held["wait"]) == (
        "waiting for memory: needs 6144 MiB, 5904 MiB free; held by fixture:check 1000 MiB"
    )

    plane(None, 1000, {unit: 1000}, available_mib=margin + 10000)
    passed = admission.admit(config)
    assert [row["task_id"] for row in passed["released"]] == [held["task_id"]]
    assert passed["free_mib"] == 10000 - 3096 - 6144


def test_the_tighter_of_host_memory_and_the_plane_ceiling_applies(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    plane: Callable[..., None],
) -> None:
    plane(7680, 0, available_mib=admission.MARGIN_MIB + 20000)
    started_running(fake_pueue, reserving, project_root, "check")

    held = start(reserving, project_root, "nightly")

    assert held["wait"]["free_mib"] == 7680 - 4096
    assert held["wait"]["bound"] == "ceiling"


def test_with_swap_nearly_full_free_memory_stays_above_the_oomd_line(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    plane: Callable[..., None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Breaks if admission ignores zram filling: at 13:00 on 29 November swap
    was 91% used while 9.6 GB counted as available. A job started then
    pushes memory toward oomd's line with no swap left to make room."""
    conf = tmp_path / "oomd.conf"
    conf.write_text("[OOM]\nSwapUsedLimit=90%\n")
    limit = admission._swap_used_limit(conf)
    assert limit == 0.9
    margin = admission.MARGIN_MIB
    running = started_running(fake_pueue, reserving, project_root, "check")
    unit = job_queries.unit_of(fake_pueue.task(running))
    # The running check already holds its whole reservation: no growth left.
    full = admission.Plane(
        None, 4096, {unit: 4096}, 12000, total_mib=31923, swap_total_mib=15961,
        swap_used_mib=14587, swap_limit=limit,
    )
    monkeypatch.setattr(admission, "read_plane", lambda: full)

    held = start(reserving, project_root, "nightly")

    # 12000 - 3584 margin - 3192 (oomd's line, 10% of MemTotal) = 5224.
    assert held["wait"]["free_mib"] == 12000 - margin - 3192
    assert held["wait"]["bound"] == "swap"
    assert admission.wait_line(held["wait"]) == (
        "waiting for memory: needs 6144 MiB, 5224 MiB free above the out-of-memory"
        " line (swap nearly full); held by fixture:check 4096 MiB"
    )

    # The same memory with swap half used: the kernel can make room.
    monkeypatch.setattr(
        admission, "read_plane", lambda: replace(full, swap_used_mib=8000)
    )
    assert [row["task_id"] for row in admission.admit(reserving)["released"]] == [
        held["task_id"]
    ]


def test_host_available_memory_is_read_from_meminfo(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       32689664 kB\nMemFree:  694264 kB\n"
        "MemAvailable:   13819328 kB\n"
    )
    assert admission._available_mib(meminfo) == 13495
    assert admission._available_mib(tmp_path / "absent") is None


def test_a_job_past_its_first_minutes_is_charged_only_what_it_holds(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    plane: Callable[..., None],
) -> None:
    """Breaks if a long job's unused reservation is charged for its whole
    life: at 15:08 on 29 November a benchmark reserving 6 GiB and holding
    2.6 GB for fifteen minutes kept jobs waiting with 11.5 GB available."""
    plane(None, available_mib=20000)
    running = started_running(fake_pueue, reserving, project_root, "nightly")
    unit = job_queries.unit_of(fake_pueue.task(running))
    started = datetime.now(UTC) - timedelta(seconds=admission.GROWTH_SECONDS - 60)
    fake_pueue._set(running, started_at=started.isoformat(timespec="seconds"))
    available = admission.MARGIN_MIB + 6000
    plane(None, 2600, {unit: 2600}, available_mib=available)

    # Still in its first minutes: it may grow by 3544 MiB to its 6144.
    held = start(reserving, project_root, "check")
    assert held["wait"]["free_mib"] == 6000 - (6144 - 2600)

    # Fifteen minutes in: what it holds is already missing from MemAvailable.
    started = datetime.now(UTC) - timedelta(minutes=15)
    fake_pueue._set(running, started_at=started.isoformat(timespec="seconds"))
    passed = admission.admit(reserving)
    assert [row["task_id"] for row in passed["released"]] == [held["task_id"]]


def test_a_held_job_waits_behind_an_unreserved_job_holding_real_memory(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    plane: Callable[..., None],
) -> None:
    """Breaks if a running job without a reservation lets a held one start
    as "first": at 00:14 on 30 November an unreserved exec holding real
    memory and then a check both did, each leaving free memory below zero."""
    plane(None, available_mib=admission.MARGIN_MIB + 2000)
    exec_job = start(reserving, project_root, "verify")["task_id"]
    fake_pueue.running(exec_job)
    unit = job_queries.unit_of(fake_pueue.task(exec_job))
    plane(None, 2000, {unit: 2000}, admission.MARGIN_MIB + 2000)

    held = start(reserving, project_root, "nightly")

    assert fake_pueue.task(held["task_id"]).status == "Stashed"
    wait = held["wait"]
    assert (wait["reason"], wait["memory_mib"], wait["free_mib"]) == ("memory", 6144, 2000)
    assert wait["running"] == [
        {"task_id": exec_job, "label": "fixture:verify", "holds_mib": 2000}
    ]
    assert admission.wait_line(wait) == (
        "waiting for memory: needs 6144 MiB, 2000 MiB free; held by fixture:verify 2000 MiB"
    )

    # Nothing the runner started holds memory any more: waiting cannot help.
    fake_pueue.succeed(exec_job)
    plane(None, available_mib=admission.MARGIN_MIB + 2000)
    passed = admission.admit(reserving)
    assert [row["task_id"] for row in passed["released"]] == [held["task_id"]]


def test_a_watcher_job_holding_a_few_mib_does_not_keep_a_held_job_waiting(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    plane: Callable[..., None],
) -> None:
    """Breaks if the exception asks whether any job exists: the landing queue
    runs for days at 1 MiB, and large jobs sat queued behind it."""
    plane(None, available_mib=admission.MARGIN_MIB + 2000)
    watcher = start(reserving, project_root, "verify")["task_id"]
    fake_pueue.running(watcher)
    unit = job_queries.unit_of(fake_pueue.task(watcher))
    plane(None, 1, {unit: 1}, admission.MARGIN_MIB + 2000)

    held = start(reserving, project_root, "nightly")

    assert fake_pueue.task(held["task_id"]).status == "Queued"


def test_running_nix_builders_count_as_memory_that_waiting_can_free(
    fake_pueue: FakePueue,
    reserving: Config,
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Builders a job started run outside its unit; while they hold memory,
    a held job larger than free memory waits for them."""
    building = admission.Plane(
        None, 0, {}, admission.MARGIN_MIB + 2000, builders_mib=5000
    )
    monkeypatch.setattr(admission, "read_plane", lambda: building)

    held = start(reserving, project_root, "nightly")

    assert fake_pueue.task(held["task_id"]).status == "Stashed"
    assert held["wait"]["builders_mib"] == 5000
    assert admission.wait_line(held["wait"]).endswith("held by Nix builders 5000 MiB")
