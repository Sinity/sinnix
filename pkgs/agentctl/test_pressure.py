"""Regression coverage for pressure relief with synthetic unit names."""

from pathlib import Path

import pytest
from agentctl import relief
from agentctl.config import _pools


@pytest.fixture(autouse=True)
def stable_ram(monkeypatch):
    monkeypatch.setattr(relief, "MIN_BUILD", 512 * relief.MIB)
    monkeypatch.setattr(relief.terminal, "GROWTH", 128 * relief.MIB)


def test_reads_full_avg10_and_total(tmp_path):
    path = tmp_path / "io.pressure"
    path.write_text("some avg10=90\nfull avg10=13.4 avg60=80 total=12345\n")
    assert relief.full(path) == (13.4, 12345)


def group(path: Path, mib: int, procs="123\n"):
    path.mkdir(parents=True, exist_ok=True)
    (path / "cgroup.events").write_text("populated 1\n")
    (path / "memory.stat").write_text(
        f"anon {mib * relief.MIB}\nshmem 0\nfile 9000000000\n"
    )
    (path / "cgroup.procs").write_text(procs)
    (path / "cgroup.kill").touch()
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
    assert {path for (path, _), _ in relief.builds(agent, pools)} == {
        cache,
        tool,
        job,
        shell,
    }
    assert relief.manual(tmp_path, pools)
    assert (cache / "cgroup.kill").read_text() == "1"
    assert not (job / "cgroup.kill").read_text()
    (cache / "cgroup.procs").write_text("123\n")
    (job / "cgroup.events").write_text("populated 0\n")
    assert relief.manual(tmp_path, pools)
    assert not (tool / "cgroup.kill").read_text()


@pytest.mark.parametrize(
    ("avg", "delta", "dt", "growth", "killed"),
    [
        (30, 300000, 1, 160, True),
        (29, 600000, 1, 160, False),
        (45, 290000, 1, 160, False),
        (60, 6000000, 8, 2000, False),
        (80, 800000, 1, 0, False),
        (60, 600000, 1, 5, True),
        (60, 1200000, 2, 1, False),
    ],
)
def test_pressure_requires_fresh_stalls_and_growth(
    tmp_path, avg, delta, dt, growth, killed
):
    parent = tmp_path / "agent.slice/agent-tool.slice"
    cold = group(parent / "cold.scope", 6000)
    build = group(parent / "build.scope", 750)
    p = relief.Pressure()
    p.tick(tmp_path, frozenset(), 1, (40, 1000000))
    group(build, 750 + growth)
    p.tick(tmp_path, frozenset(), 1 + dt, (avg, 1000000 + delta))
    assert bool((build / "cgroup.kill").read_text()) is killed
    if killed:
        group(cold, 7200)
        p.tick(tmp_path, frozenset(), 2 + dt, (60, 2000000 + delta))
    assert not (cold / "cgroup.kill").read_text()


def test_group_identity_and_shrink(tmp_path):
    path = group(tmp_path / "build.scope", 1024)
    inode = path.stat().st_ino
    assert not relief.stop((path, inode + 1), 1024 * relief.MIB, "test")
    group(path, 10)
    assert not relief.stop((path, inode), 1024 * relief.MIB, "test")
    assert not (path / "cgroup.kill").read_text()


def test_fastest_growth_wins_one_decision(tmp_path, monkeypatch):
    build = group(tmp_path / "agent.slice/agent-tool.slice/build.scope", 900)
    tp = relief.terminal
    job = tp.Job(tmp_path, 120, 10, 114, 100, 120)
    samples = {job: tp.Sample(tp.LARGE, 0, 0, 0)}
    monkeypatch.setattr(tp, "samples", lambda _: samples.items())
    p = relief.Pressure()
    p.tick(tmp_path, frozenset(), 1, (40, 1000000))
    group(build, 1200)
    samples[job] = tp.Sample(tp.LARGE + 350 * relief.MIB, 0, 0, 0)
    stopped = []
    monkeypatch.setattr(relief.terminal, "terminate", lambda v, _: stopped.append(v[0]))
    p.tick(tmp_path, frozenset(), 2, (40, 1500000))
    assert stopped == [job]
    assert not (build / "cgroup.kill").read_text()


def test_unknown_pool_field_is_refused(tmp_path):
    import json

    from agentctl.config import load_config

    path = tmp_path / "agentctl.json"
    path.write_text(
        json.dumps(
            {
                "pools": {"fixture": {"parallel": 2, "future_field": 1}},
            }
        )
    )
    with pytest.raises(ValueError, match="future_field"):
        load_config(path)


def test_a_group_pushed_into_swap_still_counts(tmp_path):
    agent = tmp_path / "agent.slice"
    swapped = group(agent / "agent-tool.slice" / "runaway.scope", 100)
    (swapped / "memory.swap.current").write_text(str(4400 * relief.MIB))
    resident = group(agent / "agent-tool.slice" / "resident.scope", 900)
    assert relief.sample_build(swapped).size == 4500 * relief.MIB
    assert relief.sample_build(resident).size == 900 * relief.MIB


def test_disposable_swap_thrash_stops_at_constant_size(tmp_path):
    path = group(tmp_path / "agent.slice/agent-tool.slice/hot.scope", 900)
    (path / "memory.swap.current").write_text(str(relief.terminal.SWAPPED))
    p = relief.Pressure()
    for i, anon in enumerate([0, 0, 500]):
        (path / "memory.stat").write_text(
            f"anon {900 * relief.MIB}\nshmem 0\npgmajfault {i * 500}\nworkingset_refault_anon {anon}\n"
        )
        p.tick(tmp_path, frozenset(), i, (50, i * 500000))
        assert bool((path / "cgroup.kill").read_text()) is (i == 2)
