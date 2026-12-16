"""Regression coverage for pressure relief with synthetic unit names."""

import fcntl
from pathlib import Path

import pytest
from agentctl import exclusion, relief
from agentctl.config import _pools


def test_rolling_and_current_stalls_must_coincide():
    p = relief.Pressure()

    def sample(sec, mem, io, app):
        return p.due(sec, (mem, sec * 180000), (io, sec * 350000), (app, 0))

    assert not sample(0, 0, 0, 0)
    assert not sample(1, 6, 90, 0)
    assert not sample(2, 23, 4, 0)
    assert sample(3, 14, 33, 0)
    for sec in range(4, 13):
        assert not sample(sec, 14, 33, 0)
    assert sample(13, 14, 33, 0)
    assert not sample(30, 14, 33, 0)  # gap in observations
    assert not p.due(31, (14, 5400000), (33, 10500000), (0, 0))  # stale averages
    assert p.due(32, (14, 5500000), (0, 10500000), (25, 250000))


def test_reads_full_avg10_and_total(tmp_path):
    path = tmp_path / "io.pressure"
    path.write_text("some avg10=90\nfull avg10=13.4 avg60=80 total=12345\n")
    assert relief.full(path) == (13.4, 12345)


def group(path: Path, mib: int, procs="123\n"):
    path.mkdir(parents=True)
    (path / "cgroup.events").write_text("populated 1\n")
    (path / "memory.stat").write_text(
        f"anon {mib * relief.MIB}\nshmem 0\nfile 9000000000\n"
    )
    (path / "cgroup.procs").write_text(procs)
    return path


def test_disposable_units_only(tmp_path):
    _, _, pools = _pools(
        {
            "normal": {"parallel": 2, "disposable": True},
            "shell-long": {"parallel": 0, "disposable": True},
            "system-build": {"parallel": 1, "disposable": False},
        }
    )
    agent = tmp_path / "agent.slice"
    tool = group(agent / "agent-tool.slice" / "run.scope", 150)
    cache = group(agent / "sccache.service", 1500, "123\n124\n")
    job = group(agent / "agent-ctl.slice/agent-ctl-normal.slice/job.service", 700)
    shell = group(
        agent
        / "agent-ctl.slice/agent-ctl-shell.slice/agent-ctl-shell-long.slice/job.service",
        100,
    )
    for name in [
        "agent-cli.slice/cli.scope",
        "agent-service.slice/live.service",
        "agent-ctl.slice/agent-ctl-system.slice/agent-ctl-system-build.slice/job.service",
        "agent-ctl.slice/agent-ctl-measure.slice/job.service",
    ]:
        group(agent / name, 4000)
    assert relief.targets(agent, pools, False) == [(1500 * relief.MIB, cache)]
    assert {p for _, p in relief.targets(agent, pools, True)} == {
        tool,
        cache,
        job,
        shell,
    }
    (cache / "memory.stat").write_text("anon 100\nshmem 0\n")
    (cache / "cgroup.procs").write_text("123\n")
    (job / "cgroup.events").write_text("populated 0\n")
    assert relief.targets(agent, pools, False) == []
    assert {p for _, p in relief.targets(agent, pools, True)} == {tool, shell}


def test_manual_request_consumed_once_and_survivors_reported(
    tmp_path, monkeypatch, capsys
):
    request = tmp_path / "request"
    request.touch()
    assert relief.consume(request)
    assert not relief.consume(request)
    survivor = group(tmp_path / "survivor.service", 1)
    ticks = iter([0, 3, 3, 4])
    monkeypatch.setattr(relief.time, "monotonic", lambda: next(ticks))
    dying = relief.Dying()
    # Signalled but still populated (pages in swap, D state): dying, which
    # is not a failure.
    assert relief.shed([(1, survivor)], "manual", dying)
    assert (survivor / "cgroup.kill").read_text() == "1"
    assert "dying=['survivor.service']" in capsys.readouterr().out
    assert survivor in dying


def test_a_dying_group_is_not_targeted_again(tmp_path):
    agent = tmp_path / "agent.slice"
    stuck = group(agent / "agent-tool.slice" / "stuck.scope", 8000)
    other = group(agent / "agent-tool.slice" / "other.scope", 700)
    dying = relief.Dying()
    dying.add(stuck, stuck.stat().st_ino, relief.time.monotonic())
    pools = frozenset()
    assert relief.targets(agent, pools, False, dying=dying) == [
        (700 * relief.MIB, other)
    ]
    # Once empty, or replaced by a new unit of the same name, it is not dying.
    (stuck / "cgroup.events").write_text("populated 0\n")
    assert stuck not in dying


def test_each_victim_is_logged_with_its_largest_command(tmp_path, monkeypatch, capsys):
    proc = tmp_path / "proc"
    for pid, rss, argv, environ in [
        ("10", 1000, b"zsh\0-c\0run\0", b"HOME=/h\0"),
        (
            "11",
            900000,
            b"python3\0load.py\0--token\0s3cr3t-value\0",
            b"API_TOKEN=s3cr3t-value\0HOME=/h\0",
        ),
    ]:
        (proc / pid).mkdir(parents=True)
        (proc / pid / "status").write_text(
            f"Name:\tx\nVmRSS:\t{rss} kB\nVmSwap:\t0 kB\n"
        )
        (proc / pid / "cmdline").write_bytes(argv)
        (proc / pid / "environ").write_bytes(environ)
    scope = group(tmp_path / "run-p1-i2.scope", 900, "10\n")
    child = scope / "inner"
    child.mkdir()
    (child / "cgroup.procs").write_text("11\n")
    real = relief.command
    monkeypatch.setattr(relief, "command", lambda path: real(path, proc))
    (scope / "cgroup.events").write_text("populated 0\n")
    assert relief.shed([(900 * relief.MIB, scope)], "manual first press")
    out = capsys.readouterr().out
    assert "stopped run-p1-i2.scope 900 MiB: python3 load.py --token " in out
    assert "s3cr3t-value" not in out


def test_a_first_press_escalates_from_the_largest_and_spares_small_groups(
    tmp_path, monkeypatch
):
    big, medium, small = (
        group(tmp_path / f"{name}.scope", mib)
        for name, mib in (("big", 8000), ("medium", 700), ("small", 14))
    )
    victims = [
        (8000 * relief.MIB, big),
        (700 * relief.MIB, medium),
        (14 * relief.MIB, small),
    ]
    stopped = []
    monkeypatch.setattr(
        relief, "shed", lambda chosen, reason, dying: stopped.extend(chosen) or True
    )
    # Stalls go on after the first kill, so it continues; it never reaches
    # a group under the threshold.
    stalled = (0.0, (0, 0, 0))
    samples = iter(
        [stalled, (3.0, (3_000_000, 3_000_000, 0)), (3.0, (0, 0, 0)), (6.0, (0, 0, 0))]
    )
    ok, count = relief.escalate(
        victims, "manual", relief.Dying(), lambda: next(samples), sleep=lambda _s: None
    )
    assert ok and count == 2
    assert [path for _size, path in stopped] == [big, medium]

    # Relieved after the first kill: it stops there.
    stopped.clear()
    samples = iter([(0.0, (0, 0, 0)), (3.0, (0, 0, 0))])
    assert relief.escalate(
        victims, "manual", relief.Dying(), lambda: next(samples), sleep=lambda _s: None
    ) == (True, 1)
    assert [path for _size, path in stopped] == [big]

    # Only small groups: a first press stops nothing.
    stopped.clear()
    assert relief.escalate(
        victims[2:], "manual", relief.Dying(), lambda: None, sleep=lambda _s: None
    ) == (True, 0)
    assert stopped == []


def test_a_second_press_within_the_window_stops_everything(tmp_path):
    marker = tmp_path / "sinnix-shed.last"
    assert not relief.press(marker, 1000.0)
    assert relief.press(marker, 1000.0 + relief.SECOND_PRESS)
    assert not relief.press(marker, 1000.0 + 3 * relief.SECOND_PRESS)


def test_manual_first_press_leaves_small_tools_and_second_press_takes_all(
    tmp_path, monkeypatch
):
    user = tmp_path / "user"
    agent = user / "agent.slice"
    big = group(agent / "agent-tool.slice" / "big.scope", 900)
    tools = [
        group(agent / "agent-tool.slice" / f"tool{index}.scope", 3)
        for index in range(3)
    ]
    request = tmp_path / "sinnix-shed"
    monkeypatch.setenv(exclusion.DIRECTORY_VARIABLE, str(tmp_path / "locks"))
    monkeypatch.setattr(relief, "SETTLE", 0)
    monkeypatch.setattr(relief.time, "sleep", lambda _s: None)
    killed = []

    def shed(chosen, reason, dying=None):
        killed.append(({path for _size, path in chosen}, reason))
        return True

    monkeypatch.setattr(relief, "shed", shed)
    reports = []
    relief.run(
        user,
        frozenset(),
        request,
        "manual",
        report=lambda ok, count, everything: reports.append((count, everything)),
    )
    assert killed == [({big}, "manual first press")]
    assert reports == [(1, False)]
    relief.run(
        user,
        frozenset(),
        request,
        "manual",
        report=lambda ok, count, everything: reports.append((count, everything)),
    )
    assert killed[1] == ({big, *tools}, "manual second press")
    assert reports[1] == (4, True)


def test_recovery_gate_is_cancellable_and_released_on_close(tmp_path, monkeypatch):
    monkeypatch.setenv(exclusion.DIRECTORY_VARIABLE, str(tmp_path))
    with exclusion.recovery_gate() as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        assert not exclusion.wait_for_recovery(cancelled=lambda: True, announce=print)
    assert exclusion.wait_for_recovery(cancelled=lambda: False, announce=print)


def test_nix_builders_can_outweigh_their_client(tmp_path, monkeypatch):
    agent = tmp_path / "agent.slice"
    daemon = group(tmp_path / "system.slice/nix-daemon.service", 8000)
    client = group(agent / "agent-ctl.slice/agent-ctl-bulk.slice/check.service", 9)
    other = group(agent / "agent-tool.slice/test.scope", 850, "222\n")
    proc = tmp_path / "proc"
    nix = proc / "123"
    nix.mkdir(parents=True)
    (nix / "comm").write_text("nix\n")
    (nix / "cmdline").write_bytes(b"/bin/nix\0build\0--no-link\0")
    detect = relief.nix_build
    monkeypatch.setattr(relief, "nix_build", lambda path: detect(path, proc))
    pools = frozenset({"bulk"})
    assert relief.targets(agent, pools, False, daemon=daemon) == [
        (9 * relief.MIB, client)
    ]
    assert {p for _, p in relief.targets(agent, pools, True, daemon=daemon)} == {
        other,
        client,
    }
    (nix / "cmdline").write_bytes(b"/bin/nix\0eval\0")
    assert relief.targets(agent, pools, False, daemon=daemon) == [
        (850 * relief.MIB, other)
    ]
    (nix / "cmdline").write_bytes(b"/bin/nix\0build\0")
    (daemon / "memory.stat").write_text("anon 100\nshmem 0\n")
    assert relief.targets(agent, pools, False, daemon=daemon) == [
        (850 * relief.MIB, other)
    ]


def test_a_pool_bounds_its_jobs_and_a_job_may_override(tmp_path):
    import json

    from agentctl import run
    from agentctl.config import load_config

    path = tmp_path / "agentctl.json"
    path.write_text(
        json.dumps(
            {
                "pools": {
                    "normal": {"parallel": 2, "disposable": True},
                    "codex": {"parallel": 0, "disposable": False},
                },
                "pool_unit_properties": {
                    "normal": ["MemoryHigh=12G", "MemoryMax=16G"],
                },
            }
        )
    )
    config = load_config(path)
    assert config.pool_unit_properties == {
        "normal": ("MemoryHigh=12G", "MemoryMax=16G")
    }
    launch = {
        "timeout_seconds": 60,
        "scratch": {"path": str(tmp_path / "scratch")},
        "working_directory": str(tmp_path),
        "unit_properties": ["MemoryMax=20G"],
    }
    command = run._service_command(
        launch,
        unit="fixture.service",
        pool="normal",
        description="fixture",
        argv=["true"],
        environment={},
        stdout=tmp_path / "out",
        log_path=tmp_path / "log",
        pool_properties=config.pool_unit_properties["normal"],
    )
    # systemd-run applies the later of two assignments: the job's own.
    assignments = [
        argument for argument in command if argument.startswith("MemoryMax=")
    ]
    assert assignments == ["MemoryMax=16G", "MemoryMax=20G"]
    assert "MemoryHigh=12G" in command

    path.write_text(
        json.dumps(
            {
                "pools": {"normal": {"parallel": 2}},
                "pool_unit_properties": {"normal": ["Nice=5"]},
            }
        )
    )
    with pytest.raises(ValueError, match="pool_unit_properties.normal"):
        load_config(path)


def test_a_field_this_binary_does_not_know_is_a_warning(tmp_path, capsys):
    """An agentctl started before an activation reads the newer configuration.

    On 2026-12-16 shells kept a binary that refused a new pool field, and
    every agentctl call in them failed until they were restarted.
    """
    import json

    from agentctl.config import load_config

    path = tmp_path / "agentctl.json"
    path.write_text(
        json.dumps({"pools": {"normal": {"parallel": 2, "future_field": 1}}})
    )
    assert load_config(path).pools == {"normal": 2}
    assert "pools.normal: ignoring unknown field(s): future_field" in (
        capsys.readouterr().err
    )


def test_a_group_pushed_into_swap_still_counts(tmp_path):
    agent = tmp_path / "agent.slice"
    swapped = group(agent / "agent-tool.slice" / "runaway.scope", 100)
    (swapped / "memory.swap.current").write_text(str(4400 * relief.MIB))
    resident = group(agent / "agent-tool.slice" / "resident.scope", 900)
    assert relief.targets(agent, frozenset(), False) == [(4500 * relief.MIB, swapped)]
    assert relief.targets(agent, frozenset(), True)[1] == (900 * relief.MIB, resident)
