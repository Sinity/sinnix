"""A measurement and the building pools never run at the same time."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from agentctl import exclusion


def hold(role: str, directory: Path, *, cancelled=lambda: False):
    messages: list[str] = []
    context = exclusion.held(
        role,
        cancelled=cancelled,
        announce=messages.append,
        directory=directory,
        poll_seconds=0.01,
    )
    return context, messages


def test_builds_share_and_unrelated_pools_pass(tmp_path: Path) -> None:
    first, _ = hold("yields", tmp_path)
    second, messages = hold("yields", tmp_path)
    with first as a, second as b, hold("independent", tmp_path)[0] as c:
        assert a and b and c
    assert messages == []


def test_only_a_waiting_build_reads_its_runtime_estimate(tmp_path: Path) -> None:
    asked: list[str] = []

    def held(name: str):
        return exclusion.held(
            "yields",
            cancelled=lambda: False,
            announce=lambda text: None,
            directory=tmp_path,
            poll_seconds=0.01,
            expected_seconds=lambda: asked.append(name) or 0,
        )

    with held("free") as admitted:
        assert admitted
    assert asked == []
    measure, _ = hold("exclusive", tmp_path)
    assert measure.__enter__()
    release = threading.Timer(0.1, measure.__exit__, (None, None, None))
    release.start()
    with held("waiting") as admitted:
        assert admitted
    release.join()
    assert asked == ["waiting"]


def test_a_measurement_waits_for_running_builds_and_then_holds_them_off(
    tmp_path: Path,
) -> None:
    build, _ = hold("yields", tmp_path)
    order: list[str] = []
    measured = threading.Event()
    release = threading.Event()

    def measure() -> None:
        context, _ = hold("exclusive", tmp_path)
        with context as admitted:
            assert admitted
            order.append("measure started")
            measured.set()
            release.wait(5)
            order.append("measure finished")

    with build:
        thread = threading.Thread(target=measure)
        thread.start()
        time.sleep(0.1)
        assert not measured.is_set()
        order.append("build finished")
    assert measured.wait(5)

    # Status and steering still make progress while the timing lock is held.
    with hold("independent", tmp_path)[0] as control:
        assert control and not release.is_set() and thread.is_alive()

    # A build arriving during the measurement waits for its end.
    later, messages = hold("yields", tmp_path)
    releaser = threading.Timer(0.1, release.set)
    releaser.start()
    with later as admitted:
        assert admitted
        order.append("later build started")
    thread.join(5)
    assert order == [
        "build finished",
        "measure started",
        "measure finished",
        "later build started",
    ]
    assert messages == ["agentctl: waiting for a measurement to finish\n", messages[1]]


def test_a_waiting_measurement_keeps_new_builds_out(tmp_path: Path) -> None:
    running, _ = hold("yields", tmp_path)
    with running:
        waiting = threading.Thread(
            target=lambda: hold("exclusive", tmp_path)[0].__enter__()
        )
        waiting.daemon = True
        waiting.start()
        time.sleep(0.1)
        cancelled = threading.Event()
        threading.Timer(0.1, cancelled.set).start()
        newcomer, messages = hold("yields", tmp_path, cancelled=cancelled.is_set)
        with newcomer as admitted:
            assert not admitted
        assert messages == ["agentctl: waiting for a measurement to finish\n"]


def test_cancellation_ends_the_wait(tmp_path: Path) -> None:
    build, _ = hold("yields", tmp_path)
    with build:
        context, messages = hold("exclusive", tmp_path, cancelled=lambda: True)
        with context as admitted:
            assert not admitted
    assert messages == [
        "agentctl: waiting for running builds and tests to finish before measuring\n"
    ]


def nested(directory: Path, *, cancelled=lambda: False):
    return exclusion.held(
        "yields",
        cancelled=cancelled,
        announce=lambda _text: None,
        directory=directory,
        poll_seconds=0.01,
        nested=True,
    )


def test_a_nested_job_borrows_a_live_parent_share_past_a_waiting_measurement(
    tmp_path: Path,
) -> None:
    parent, _ = hold("yields", tmp_path)
    with parent:
        waiting = threading.Thread(
            target=lambda: hold("exclusive", tmp_path)[0].__enter__()
        )
        waiting.daemon = True
        waiting.start()
        time.sleep(0.1)  # the measurement now holds the gate
        with nested(tmp_path) as admitted:
            assert admitted


def test_a_nested_job_after_its_parent_ended_waits_for_the_measurement(
    tmp_path: Path,
) -> None:
    measurement, _ = hold("exclusive", tmp_path)
    with measurement:
        polls = iter(range(20))
        with nested(tmp_path, cancelled=lambda: next(polls, None) is None) as admitted:
            assert admitted is False


def test_a_measurement_behind_a_long_job_leaves_other_builds_running(
    tmp_path: Path,
) -> None:
    """Red if a waiting measurement holds new builds out behind hours of work.

    A Borg seed with no deadline held the shared lock while a measurement
    waited with the gate, and every new build and test queued behind both
    until the measurement was cancelled.
    """
    long_job, _ = hold("yields", tmp_path)
    ends_soon = threading.Event()
    measured = threading.Event()

    def measure() -> None:
        with exclusion.held(
            "exclusive",
            cancelled=lambda: False,
            announce=lambda _text: None,
            directory=tmp_path,
            poll_seconds=0.01,
            drain_seconds=lambda: 0.0 if ends_soon.is_set() else None,
            recheck_seconds=0.02,
        ) as admitted:
            assert admitted
            measured.set()

    with long_job:
        thread = threading.Thread(target=measure, daemon=True)
        thread.start()
        time.sleep(0.1)
        # Behind a job that may run for hours, builds keep being admitted.
        newcomer, messages = hold("yields", tmp_path, cancelled=lambda: True)
        with newcomer as admitted:
            assert admitted
        assert messages == []
        # Once the running work is due to end, the measurement takes the gate
        # and new builds wait behind it.
        ends_soon.set()
        time.sleep(0.1)
        polls = iter(range(10))
        blocked, _ = hold(
            "yields", tmp_path, cancelled=lambda: next(polls, None) is None
        )
        with blocked as admitted:
            assert admitted is False
        assert not measured.is_set()
    assert measured.wait(5)
    thread.join(5)


def test_short_waiting_work_runs_between_back_to_back_measurements(
    tmp_path: Path,
) -> None:
    # Jobs 22676 and 22678 (7-30 s of work) waited 200-340 s while one
    # exclusive measurement followed another.
    order: list[str] = []
    first_done = threading.Event()

    def job(name, role, expected=0.0, entered=None, release=None):
        def run():
            with exclusion.held(
                role,
                cancelled=lambda: False,
                announce=lambda text: None,
                directory=tmp_path,
                poll_seconds=0.01,
                expected_seconds=lambda: expected,
            ) as admitted:
                assert admitted
                order.append(name + " started")
                if entered:
                    entered.set()
                if release:
                    release.wait(5)
                else:
                    time.sleep(0.2)
                order.append(name + " finished")

        thread = threading.Thread(target=run)
        thread.start()
        return thread

    measuring = threading.Event()
    first = job("measure 1", "exclusive", entered=measuring, release=first_done)
    assert measuring.wait(5)
    second = job("measure 2", "exclusive")
    time.sleep(0.1)
    short = job("short", "yields", expected=30)
    long = job("long", "yields", expected=3600)
    unknown = job("unmeasured", "yields")
    while len(list(tmp_path.glob("measure-wait-*"))) < 3:
        time.sleep(0.01)
    first_done.set()
    for thread in (first, second, short, long, unknown):
        thread.join(10)
    assert order.index("short started") < order.index("measure 2 started")
    assert order.index("short finished") < order.index("measure 2 started")
    # Long and unmeasured work still yields to the waiting measurement.
    assert order.index("measure 2 finished") < order.index("long started")
    assert order.index("measure 2 finished") < order.index("unmeasured started")
    assert not list(tmp_path.glob("measure-wait-*"))
    assert not (tmp_path / "measure-defer").exists()


def test_job_views_show_a_wrapper_waiting_before_its_command(
    tmp_path: Path, monkeypatch
) -> None:
    from agentctl import job_queries
    from agentctl.pueue import Task

    monkeypatch.setenv(exclusion.DIRECTORY_VARIABLE, str(tmp_path))
    launch_input = tmp_path / "inputs" / "job.json"
    task = Task(
        task_id=1,
        label="fixture:probe",
        group="disposable",
        status="Running",
        result=None,
        exit_code=None,
        path=str(tmp_path),
        dependencies=(),
        command=f"agentctl-run {launch_input}",
        priority=0,
        enqueued_at="2026-12-20T00:00:00+00:00",
        started_at="2026-12-20T00:00:01+00:00",
    )
    assert job_queries.phase_of(task) == "running"
    with exclusion.waiting_state(launch_input) as waiting:
        waiting.set("agentctl: waiting for a measurement to finish\n")
        view = job_queries.job_view(task)
        assert view["phase"] == "waiting"
        assert view["waiting_for"] == "agentctl: waiting for a measurement to finish"
        waiting.set(None)  # the command starts
        assert job_queries.phase_of(task) == "running"
        waiting.set("waiting for a verification checkout")
    # A wrapper that exited no longer reads as waiting.
    assert job_queries.phase_of(task) == "running"


def test_short_jobs_pass_a_measurement_still_waiting_for_the_drain(
    tmp_path: Path,
) -> None:
    # Job 22899 (7 s) waited behind measurement 22778, which held the gate
    # while it was itself still waiting for running work to drain.
    order: list[str] = []
    running = threading.Event()
    release = threading.Event()

    def held(role, expected=0.0, drain=lambda: 10.0):
        return exclusion.held(
            role,
            cancelled=lambda: False,
            announce=lambda _text: None,
            directory=tmp_path,
            poll_seconds=0.01,
            drain_seconds=drain,
            expected_seconds=lambda: expected,
        )

    def long_job():
        with held("yields") as admitted:
            assert admitted
            running.set()
            release.wait(5)
            order.append("long finished")

    def measure():
        with held("exclusive") as admitted:
            assert admitted
            order.append("measure started")
            time.sleep(0.1)
            order.append("measure finished")

    def job(name, expected):
        with held("yields", expected) as admitted:
            assert admitted
            order.append(name + " started")

    threads = [threading.Thread(target=long_job)]
    threads[0].start()
    assert running.wait(5)
    threads.append(threading.Thread(target=measure))
    threads[1].start()
    while not (tmp_path / "measure-drain").exists():
        time.sleep(0.01)
    # Ends (at twice its median) before the 10 s drain: passes. Would end
    # after it: waits for the drain, then the short-job gap lets it go first.
    short = threading.Thread(target=job, args=("short", 2.0))
    late = threading.Thread(target=job, args=("too long for the drain", 6.0))
    short.start()
    late.start()
    short.join(5)
    assert order == ["short started"]
    release.set()
    for thread in (*threads, late):
        thread.join(10)
    assert order.index("long finished") < order.index("too long for the drain started")
    assert order.index("long finished") < order.index("measure started")
    assert not (tmp_path / "measure-drain").exists()


def test_last_build_wakes_measurement_before_the_next_poll(tmp_path: Path):
    waiting = threading.Event()
    entered = threading.Event()

    def measure():
        with exclusion.held(
            "exclusive",
            directory=tmp_path,
            cancelled=lambda: False,
            announce=lambda _: waiting.set(),
            drain_seconds=lambda: None,
            poll_seconds=10,
        ) as admitted:
            assert admitted
            entered.set()

    build, _ = hold("yields", tmp_path)
    with build:
        thread = threading.Thread(target=measure, daemon=True)
        thread.start()
        assert waiting.wait(2)
        assert not entered.is_set()
    # The next build could start well before the cancellation check.
    assert entered.wait(2)
    thread.join(2)
    assert not thread.is_alive()
