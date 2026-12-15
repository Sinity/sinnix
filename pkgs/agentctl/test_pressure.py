"""Regression coverage for pressure relief with synthetic unit names."""

import fcntl
from pathlib import Path

from agentctl import exclusion, relief
from agentctl.config import _pools


def test_stalls_must_coincide_and_persist():
    p = relief.Pressure()
    for sec in range(60):
        assert not p.due(sec, 6, 90, 2)
    for sec in range(60, 120):
        assert not p.due(sec, 23, 4, 2)
    for sec in range(120, 130):
        assert not p.due(sec, 14, 33, 5)
    assert p.due(130, 14, 33, 5)
    assert not p.due(131, 23, 80, 4)
    # A gap in observations cannot substitute for ten seconds of pressure.
    assert not p.due(190, 23, 80, 4)
    for sec in range(191, 200):
        assert not p.due(sec, 25, 0, 30)
    assert p.due(200, 25, 0, 30)


def test_reads_full_avg10(tmp_path):
    path = tmp_path / "io.pressure"
    path.write_text("some avg10=90\nfull avg10=13.4 avg60=80 total=12345\n")
    assert relief.full(path) == 13.4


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
    ticks = iter([0, 3])
    monkeypatch.setattr(relief.time, "monotonic", lambda: next(ticks))
    assert not relief.shed([(1, survivor)], "manual")
    assert (survivor / "cgroup.kill").read_text() == "1"
    assert "remaining=['survivor.service']" in capsys.readouterr().out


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
