"""A measurement and the building pools never run at the same time."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from agentctl import exclusion


def hold(pool: str, directory: Path, *, cancelled=lambda: False):
    messages: list[str] = []
    context = exclusion.held(
        pool,
        cancelled=cancelled,
        announce=messages.append,
        directory=directory,
        poll_seconds=0.01,
    )
    return context, messages


def test_builds_share_and_unrelated_pools_pass(tmp_path: Path) -> None:
    first, _ = hold("compile", tmp_path)
    second, messages = hold("bulk", tmp_path)
    with first as a, second as b, hold("service", tmp_path)[0] as c:
        assert a and b and c
    assert messages == []


def test_a_measurement_waits_for_running_builds_and_then_holds_them_off(
    tmp_path: Path,
) -> None:
    build, _ = hold("normal", tmp_path)
    order: list[str] = []
    measured = threading.Event()
    release = threading.Event()

    def measure() -> None:
        context, _ = hold("measure", tmp_path)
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
    later, messages = hold("compile", tmp_path)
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
    running, _ = hold("bulk", tmp_path)
    with running:
        waiting = threading.Thread(target=lambda: hold("measure", tmp_path)[0].__enter__())
        waiting.daemon = True
        waiting.start()
        time.sleep(0.1)
        cancelled = threading.Event()
        threading.Timer(0.1, cancelled.set).start()
        newcomer, messages = hold("compile", tmp_path, cancelled=cancelled.is_set)
        with newcomer as admitted:
            assert not admitted
        assert messages == ["agentctl: waiting for a measurement to finish\n"]


def test_cancellation_ends_the_wait(tmp_path: Path) -> None:
    build, _ = hold("compile", tmp_path)
    with build:
        context, messages = hold("measure", tmp_path, cancelled=lambda: True)
        with context as admitted:
            assert not admitted
    assert messages == [
        "agentctl: waiting for running builds and tests to finish before measuring\n"
    ]
