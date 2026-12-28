"""Terminal pressure policy with a private /proc and cgroup hierarchy."""

import os
import signal

import pytest
from agentctl import relief
from agentctl import terminal_pressure as tp

M = tp.MIB


@pytest.fixture(autouse=True)
def stable_uptime(monkeypatch):
    monkeypatch.setattr(tp.time, "clock_gettime", lambda clock: 1000)


def process(
    proc, pid, *, group, session=100, tty=34821, start=30, faults=12, mib=0, swap=0
):
    base = proc / str(pid)
    base.mkdir(exist_ok=True, parents=True)
    fields = [0] * 20
    fields[0:6] = ["S", session, group, session, tty, group]
    fields[9] = faults
    fields[19] = start
    (base / "stat").write_bytes(
        f"{pid} (a process ) ".encode()
        + b"\xff\n) "
        + " ".join(map(str, fields)).encode()
    )
    (base / "status").write_text(
        f"Uid:\t{os.getuid()} {os.getuid()} {os.getuid()} {os.getuid()}\n"
        f"RssAnon: {mib * 1024} kB\nVmSwap: {swap * 1024} kB\n"
    )


def setup_tree(tmp_path, name="app.slice/app-graphical.slice/kitty-123-0.scope"):
    proc = tmp_path / "proc"
    scope = tmp_path / name
    scope.mkdir(parents=True)
    (scope / "cgroup.procs").write_text("100\n101\n102\n")
    (scope / "memory.current").write_text(str(2048 * M))
    (scope / "memory.swap.current").write_text(str(5100 * M))
    (scope / "memory.pressure").write_text("full avg10=36 avg60=10 total=0")
    process(proc, 100, group=100, mib=5000)  # session leader
    process(proc, 101, group=100, mib=5000)  # recorder
    process(proc, 102, group=102, mib=1200, swap=3000)
    return proc, scope


def choose(monitor, tmp_path, sec=2, avg=45, total=800000):
    return monitor.choose(tmp_path, sec, (avg, total), relief.full, tmp_path / "proc")


def first(tmp_path):
    monitor = tp.TerminalPressure()
    assert choose(monitor, tmp_path, 1, total=400000) is None
    return monitor


@pytest.mark.parametrize(
    "parent", ["app.slice/app-graphical.slice", "app.slice", "session.slice"]
)
def test_swap_and_anonymous_growth_in_desktop_scopes(tmp_path, parent):
    proc, scope = setup_tree(tmp_path, f"{parent}/terminal.scope")
    monitor = first(tmp_path)
    process(proc, 102, group=102, mib=1150, swap=3300)
    job, sample, growth, _ = choose(monitor, tmp_path)
    assert job.pid == 102 and job.scope == scope
    assert sample.size == 4450 * M and growth == 250 * M
    monitor.next_action = 12
    process(proc, 102, group=102, mib=2100, swap=3300)
    assert choose(monitor, tmp_path, 3, total=1200000) is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"avg": 29},
        {"total": 690000},
        {"sec": 9, "total": 4000000},
    ],
)
def test_severe_rolling_and_current_stalls_are_both_required(tmp_path, kwargs):
    proc, _ = setup_tree(tmp_path)
    monitor = first(tmp_path)
    process(proc, 102, group=102, mib=8400)
    assert choose(monitor, tmp_path, **kwargs) is None


def test_idle_size_or_faults_without_local_stalls_do_not_select_a_job(tmp_path):
    proc, scope = setup_tree(tmp_path)
    monitor = first(tmp_path)
    assert choose(monitor, tmp_path) is None
    process(proc, 102, group=102, mib=1200, swap=3000, faults=3000)
    (scope / "memory.pressure").write_text("full avg10=3 total=1")
    assert choose(monitor, tmp_path, 3, total=1200000) is None
    process(proc, 102, group=102, mib=1200, swap=3000, faults=6000)
    (scope / "memory.pressure").write_text("full avg10=50 total=2")
    assert choose(monitor, tmp_path, 4, total=1600000)[0].pid == 102


@pytest.mark.parametrize(
    "reason",
    [
        "no-tty",
        "leader-detached",
        "different-tty",
        "session-group",
        "wrong-uid",
        "small",
        "pid-reused",
        "moved",
        "gone",
        "no-status",
    ],
)
def test_ineligible_job(tmp_path, reason):
    proc, scope = setup_tree(tmp_path)
    monitor = first(tmp_path)
    process(
        proc,
        102,
        group=100 if reason == "session-group" else 102,
        tty=0 if reason == "no-tty" else 34821,
        start=31 if reason == "pid-reused" else 30,
        mib=3000 if reason == "small" else 5600,
        faults=3000,
    )
    if reason == "leader-detached":
        (scope / "cgroup.procs").write_text("101\n102\n")
    elif reason == "different-tty":
        process(proc, 100, group=100, tty=99)
    elif reason == "wrong-uid":
        (proc / "102/status").write_text(
            f"Uid: {os.getuid()} 90001\nRssAnon: 10000000 kB\nVmSwap: 0 kB\n"
        )
    elif reason == "moved":
        (scope / "cgroup.procs").write_text("100\n101\n")
    elif reason == "gone":
        (proc / "102/stat").unlink()
    elif reason == "no-status":
        (proc / "102/status").unlink()
    assert choose(monitor, tmp_path) is None


@pytest.mark.parametrize(
    "name",
    [
        "agent.slice/agent-cli.slice/terminal.scope",
        "app.slice/service.service",
        "desktop.slice/gui.scope",
        "background.slice/job.scope",
    ],
)
def test_non_desktop_scopes_and_services_excluded(tmp_path, name):
    proc, _ = setup_tree(tmp_path, name)
    assert not list(tp.samples(tmp_path, proc))


@pytest.mark.parametrize("race", ["recycled", "migrated", "shrunk", "unchanged"])
def test_signal_pins_identity_and_rechecks(tmp_path, monkeypatch, race):
    proc, scope = setup_tree(tmp_path)
    monitor = first(tmp_path)
    process(proc, 102, group=102, mib=5500)
    target = choose(monitor, tmp_path)
    sent = []
    opened = []

    def pin(pid):
        assert pid == 102
        if race == "recycled":
            process(proc, pid, group=102, start=31, mib=5500)
        elif race == "migrated":
            (scope / "cgroup.procs").write_text("100\n101\n")
        elif race == "shrunk":
            process(proc, pid, group=102, mib=10)
        opened.append(os.open(os.devnull, os.O_RDONLY))
        return opened[0]

    monkeypatch.setattr(os, "pidfd_open", pin)
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *args: sent.append(args))
    assert tp.terminate(target, (40, 1000000), proc) == (race == "unchanged")
    assert sent == ([(opened[0], signal.SIGKILL)] if race == "unchanged" else [])
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_burst_before_psi_catches_up(tmp_path):
    proc, _ = setup_tree(tmp_path)
    process(proc, 102, group=102, start=995 * tp.TICKS, mib=6000)
    assert choose(first(tmp_path), tmp_path)[0].pid == 102


def test_a_large_file_reader_is_not_swap_thrashing(tmp_path):
    proc, _ = setup_tree(tmp_path)
    monitor = first(tmp_path)
    process(proc, 102, group=102, mib=4200, faults=5000)
    assert choose(monitor, tmp_path) is None


def test_direct_growth_outranks_a_larger_job_refaulting(tmp_path):
    proc, scope = setup_tree(tmp_path)
    (scope / "cgroup.procs").write_text("100\n101\n102\n103\n")
    process(proc, 103, group=103, mib=6000, swap=2000)
    monitor = first(tmp_path)
    process(proc, 103, group=103, mib=6000, swap=2000, faults=5000)
    process(proc, 102, group=102, mib=4700)
    assert choose(monitor, tmp_path)[0].pid == 102
