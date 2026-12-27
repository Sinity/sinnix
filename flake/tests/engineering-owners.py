"""Real isolated tmux servers with inert CLIs and no system manager in the sandbox."""

import json
import os
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

with tempfile.TemporaryDirectory() as scratch:
    root = Path(scratch)
    checkout = root / "work space"
    checkout.mkdir()
    (checkout / ".agentctl").mkdir()
    (checkout / "AGENTS.md").write_text("Follow fixture guidance")
    (checkout / ".agentctl" / "project.toml").write_text("""schema = 1
[project]
id="fixture"
display_name="Fixture"
root_markers=["AGENTS.md"]
[environment]
kind="plain"
command=["env"]
inherit=["PATH"]
""")
    (root / "config").write_text(
        json.dumps({"project_roots": [str(checkout)]})
    )
    env = dict(
        os.environ,
        HOME=scratch,
        XDG_RUNTIME_DIR=scratch,
        SHELL=shutil.which("bash"),
        PATH=scratch + ":" + os.environ["PATH"],
        AGENTCTL_CONFIG=str(root / "config"),
    )
    env.pop("TMUX", None)

    def fake(name, body):
        path = root / name
        path.write_text(
            f"#!{sys.executable}\nimport os,sys,subprocess,json,time\n" + body
        )
        path.chmod(0o755)

    fake("bd", 'assert sys.argv[1:] == ["where"]')
    fake(
        "systemd-run",
        """argv = sys.argv[1:]
assert "--property=ExitType=cgroup" in argv and "--slice=agent-cli.slice" in argv
unit = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--unit="))
os.mkdir(os.path.join(os.environ["XDG_RUNTIME_DIR"], unit))
cmd = argv[argv.index("--") + 1:]
os.execv(cmd[0], cmd)
""",
    )
    for command in ("claude", "codex"):
        fake(
            command,
            """name = os.environ["SINNIX_OWNER"]
os.environ["CODEX_THREAD_ID"] = "00000000-0000-4000-8000-000000000003"
subprocess.run([sys.executable, "-m","agentctl.cli","agent", "identify"], check=True)
# start returns once a Claude transcript records the brief.
if "--session-id" in sys.argv:
    native = sys.argv[sys.argv.index("--session-id") + 1]
    projects = os.path.expanduser("~/.config/claude/projects/fixture")
    os.makedirs(projects, exist_ok=True)
    from datetime import datetime, timezone
    stamp = datetime.now(timezone.utc).isoformat()
    record = {"type": "user", "timestamp": stamp, "message": {"content": sys.argv[-1]}}
    with open(os.path.join(projects, native + ".jsonl"), "w") as out:
        out.write(json.dumps(record) + "\\n")
with open(name, "w") as out:
    json.dump([os.environ["BEADS_ACTOR"], sys.argv[1:]], out)
if name == "keys":
    import tty
    tty.setraw(0)
    with open("keys.in", "wb", buffering=0) as out:
        while True:
            out.write(os.read(0, 128))
print("running " + name, flush=True)
time.sleep(30)
""",
        )

    def run(*args, fail=False):
        result = subprocess.run(
            [sys.executable, "-m", "agentctl.cli", *args],
            env=env,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert (result.returncode != 0) == fail, result
        return result.stdout

    def wait_for(check):
        for _ in range(100):
            if check():
                return
            time.sleep(0.03)
        raise AssertionError(run("ls"))

    def end(name):
        subprocess.run(
            [
                "tmux",
                "-S",
                str(root / f"sinnix-owner-{name}" / "terminal"),
                "kill-server",
            ],
            env=env,
            stderr=subprocess.DEVNULL,
        )

    def check_keys():
        # Exercise the actual attach path with a Kitty protocol peer. A
        # direct tmux send-keys would skip the outer keyboard negotiation.
        run("start", "fixture", "keys", "--interactive", "--harness", "codex")
        received = checkout / "keys.in"
        wait_for(received.exists)
        pid, fd = pty.fork()
        if not pid:
            os.chdir(root)
            termios.tcsetwinsize(0, (35, 120))
            os.execve(
                sys.executable,
                [sys.executable, "-m", "agentctl.cli", "attach", "keys"],
                dict(env, TERM="xterm-kitty"),
            )
        try:
            output = b""
            deadline = time.monotonic() + 5
            while b"\x1b[>1u" not in output:
                assert time.monotonic() < deadline, output[-400:]
                if select.select([fd], [], [], 0.1)[0]:
                    try:
                        output += os.read(fd, 8192)
                    except OSError as exc:
                        raise AssertionError(output[-600:]) from exc
            typed = b"a\x1b[13;2ub\rc"
            os.write(fd, typed)
            wait_for(lambda: received.read_bytes().endswith(b"c"))
            assert received.read_bytes() == typed
        finally:
            os.close(fd)
            os.waitpid(pid, 0)
            end("keys")

    try:
        assert "Follow fixture guidance" in run("project", "instructions", "fixture")
        # Each completion line is the value, then a tab and its description.
        completions = run("__complete", "start", "").splitlines()
        assert [line.split("\t")[0] for line in completions] == ["fixture"], completions
        check_keys()
        run("start", "fixture", "one", fail=True)
        run("start", "fixture", "one", "two", "--bead", "example-1", fail=True)
        run("start", "fixture", "bad/name", "--interactive", fail=True)
        run(
            "start",
            "fixture",
            "one",
            "two",
            "--label",
            "work",
            "--brief",
            "literal $HOME;",
        )
        wait_for(lambda: all((checkout / n).exists() for n in ("one", "two")))
        rows = json.loads(run("ls", "--json"))
        assert len(rows) == 2 and rows[0]["session"] != rows[1]["session"]
        for item in rows:
            assert item["identified"] and item["cwd"] == str(checkout)
            assert item["scope"] == "label=work"
            actor, argv = json.loads((checkout / item["owner"]).read_text())
            assert actor == "owner-" + item["owner"]
            assert "bd ready --label work --unassigned --claim --json" in argv[-1]
            # Claude loads the checkout's AGENTS.md natively; agentctl must not
            # append a second copy as a system prompt.
            assert "--append-system-prompt" not in argv
            assert "Follow fixture guidance" not in argv
            assert "agentctl project instructions fixture" in argv[-1]
            assert "literal $HOME;" in argv[-1]
        run("start", "fixture", "one", "--interactive", fail=True)
        run("start", "fixture", "extra", "--resume", rows[0]["session"], fail=True)
        assert "two" in run("__complete", "attach", "")
        end("one")
        assert "running two" in run("peek", "two")
        (started,) = json.loads(
            run(
                "start",
                "fixture",
                "three",
                "--harness",
                "codex",
                "--parent",
                "example-2",
                "--json",
            )
        )
        assert started["identified"] and started["state"] == "started", started
        wait_for(lambda: (checkout / "three").exists())
        third = next(
            r for r in json.loads(run("ls", "--json")) if r["owner"] == "three"
        )
        assert third["session"] == "codex:00000000-0000-4000-8000-000000000003"
        assert started["session"] == third["session"] and started["pid"] == third["pid"]
        assert third["identified"] and third["scope"] == "parent=example-2"
        assert json.loads((checkout / "three").read_text())[1][0] == "--no-daemon"
        (resumed,) = json.loads(
            run("start", "fixture", "four", "--resume", rows[0]["session"], "--json")
        )
        assert resumed["scope"] == "resume"
        wait_for(lambda: (checkout / "four").exists())
        assert json.loads((checkout / "four").read_text())[1][0] == "--resume"
        end("three")
        run("start", "fixture", "five", "--resume", third["session"])
        wait_for(lambda: (checkout / "five").exists())
        assert json.loads((checkout / "five").read_text())[1][:2] == [
            "--no-daemon",
            "resume",
        ]
    finally:
        for n in ("one", "two", "three", "four", "five", "keys"):
            end(n)
