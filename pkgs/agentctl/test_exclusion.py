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
            may_gate=ends_soon.is_set,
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
