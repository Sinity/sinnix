"""Exercise pressure relief in a disposable delegated cgroup, never live pools."""

import fcntl
import multiprocessing
import os
import signal
import subprocess
import sys
import termios
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "pkgs" / name) for name in ("agentctl", "sinnix-lib")]

from agentctl import relief  # noqa: E402
from agentctl import terminal_pressure as tp  # noqa: E402


def current():
    return Path("/sys/fs/cgroup") / Path(
        "/proc/self/cgroup"
    ).read_text().strip().removeprefix("0::/")


def terminal_probe(tree):
    """Use a real controlling terminal and job group inside this test's cgroup."""
    scope = tree / "session.slice"
    scope.mkdir()
    (scope / "cgroup.subtree_control").write_text("+memory")
    scope /= "test-terminal.scope"
    scope.mkdir()
    master, slave = os.openpty()
    parent, child = multiprocessing.Pipe()

    def shell():
        (scope / "cgroup.procs").write_text("0")
        os.close(master)
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
        # The session leader must survive even when it is larger than the job.
        data = bytearray(96 << 20)
        cmd = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys,signal; a=bytearray(40<<20); print('ready',flush=True); "
                "sys.stdin.readline(); b=bytearray(40<<20); print('grew',flush=True); "
                "signal.pause()",
            ],
            process_group=0,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            os.tcsetpgrp(slave, cmd.pid)
            child.send(cmd.stdout.readline().strip())
            assert child.recv() == "grow"
            cmd.stdin.write("grow\n")
            cmd.stdin.flush()
            child.send(cmd.stdout.readline().strip())
            child.send(cmd.wait(timeout=10))
            assert child.recv() == "done"
            assert len(data) == 96 << 20
        finally:
            if cmd.poll() is None:
                cmd.kill()
                cmd.wait()

    ctx = multiprocessing.get_context("fork")
    leader = ctx.Process(target=shell)
    leader.start()
    os.close(slave)

    sampled = ctx.Event()
    grew = ctx.Event()

    def watch():
        # Scale the process thresholds down inside this fork only. No
        # pressure is applied to the host. app.slice remains healthy.
        tp.LARGE, tp.GROWTH = 32 << 20, 16 << 20

        pressure = relief.Pressure()
        pressure.tick(tree, frozenset(), 1, (60, 600000))
        sampled.set()
        assert grew.wait(5)
        pressure.tick(tree, frozenset(), 2, (60, 1200000))

    monitor = ctx.Process(target=watch)
    try:
        assert parent.poll(5) and parent.recv() == "ready"
        monitor.start()
        assert sampled.wait(5)
        parent.send("grow")
        assert parent.poll(5) and parent.recv() == "grew"
        grew.set()
        assert parent.poll(6) and parent.recv() == -signal.SIGKILL
        monitor.join(timeout=3)
        assert leader.is_alive() and monitor.exitcode == 0
        parent.send("done")
        leader.join(timeout=3)
        assert leader.exitcode == 0
        print("terminal pressure stopped only the growing process; session survived")
    finally:
        if monitor.is_alive():
            monitor.terminate()
            monitor.join()
        if leader.is_alive():
            leader.terminate()
            leader.join()
        os.close(master)
        parent.close()
        child.close()


def probe():
    here = current()
    assert here.name == "runner" and here.parent.name.startswith("run-")
    # All paths we pass to the production code are private to this unit.
    tree = here.parent / "fixture"
    tree.mkdir()
    (here.parent / "cgroup.subtree_control").write_text("+memory")
    (tree / "cgroup.subtree_control").write_text("+memory")
    agent = tree / "agent.slice"
    agent.mkdir()
    (agent / "cgroup.subtree_control").write_text("+memory")
    children = []

    def spawn(relative, mib=1):
        path = agent
        for part in relative.split("/"):
            (path / "cgroup.subtree_control").write_text("+memory")
            path /= part
            path.mkdir(exist_ok=True)
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import pathlib,sys,signal; pathlib.Path(sys.argv[1]).write_text('0'); "
                "data=bytearray(int(sys.argv[2])<<20); print('ready',flush=True); signal.pause()",
                str(path / "cgroup.procs"),
                str(mib),
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        children.append(child)
        assert child.stdout.readline().strip() == "ready"
        return child

    terminal_probe(tree)
    pools = frozenset({"normal", "shell-long"})
    relief.MIN_BUILD = 32 << 20
    tp.GROWTH = 16 << 20
    try:
        protected = [
            spawn("agent-cli.slice/agent.scope"),
            spawn("agent-service.slice/gateway.service"),
            spawn(
                "agent-ctl.slice/agent-ctl-system.slice/agent-ctl-system-build.slice/switch.service"
            ),
        ]
        cold = spawn("agent-tool.slice/direct.scope", 96)
        tiny = spawn("agent-ctl.slice/agent-ctl-normal.slice/build.service/nested")
        relative = "agent-ctl.slice/agent-ctl-shell.slice/agent-ctl-shell-long.slice/job.service"
        first = spawn(relative + "/first", 24)
        pressure = relief.Pressure()
        pressure.tick(tree, pools, 1, (60, 600000))
        second = spawn(relative + "/child", 48)
        pressure.tick(tree, pools, 2, (60, 1200000))
        assert first.wait(timeout=3) == second.wait(timeout=3) == -signal.SIGKILL
        assert all(p.poll() is None for p in [cold, tiny, *protected])
        print("Growing disposable subtree stopped. Larger idle job survived.")
        assert relief.manual(tree, pools)
        assert cold.wait(timeout=3) == -signal.SIGKILL
        assert relief.manual(tree, pools)
        assert all(p.poll() is None for p in [tiny, *protected])
        print("Manual stop spared small tools, CLI, services and switch.")
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait()


if __name__ == "__main__":
    if sys.argv[1:] == ["--delegated"]:
        probe()
    else:
        print(
            "job",
            current(),
            "memory.max",
            (current() / "memory.max").read_text().strip(),
            "CARGO_BUILD_JOBS",
            os.getenv("CARGO_BUILD_JOBS"),
            flush=True,
        )
        subprocess.run(
            [
                "systemd-run",
                "--user",
                "--wait",
                "--pipe",
                "--collect",
                "--slice-inherit",
                "-p",
                "Delegate=memory",
                "-p",
                "DelegateSubgroup=runner",
                "-p",
                "MemoryMax=900M",
                "-p",
                "RuntimeMaxSec=110",
                sys.executable,
                str(Path(__file__).resolve()),
                "--delegated",
            ],
            check=True,
        )
