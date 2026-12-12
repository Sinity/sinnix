"""Exercise the worker against a synthetic, controllable Codex event stream."""

import json
import os
import select
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

WORKER = Path(
    os.environ["CODEX_WORKER_TEST_EXECUTABLE"]
    if "CODEX_WORKER_TEST_EXECUTABLE" in os.environ
    else Path(__file__).resolve().parents[3] / "scripts/codex-worker"
)
THREAD = {"type": "thread.started", "thread_id": "private-thread-id"}
TURN = {"type": "turn.started"}
CAPACITY = {
    "type": "error",
    "message": "Reconnecting: model at capacity (private-error)",
}
COMPLETED = {
    "type": "turn.completed",
    "usage": {
        "input_tokens": 100,
        "cached_input_tokens": 25,
        "output_tokens": 5,
        "other_field": "private-usage",
    },
}
RESPONSE = '{"result":"private-final"}'


@pytest.fixture
def harness(tmp_path, monkeypatch):
    binary = tmp_path / "codex"
    binary.write_text(
        f"#!{sys.executable}\n"
        """import json, sys
from pathlib import Path

args = sys.argv[1:]
prompt = sys.stdin.read()
config = json.loads(Path("harness.json").read_text())
with open("invocations.jsonl", "a") as record:
    print(json.dumps({"args": args, "prompt": prompt}), file=record)
print("private-stderr", file=sys.stderr, flush=True)
for event in config["events"]:
    print(json.dumps(event), flush=True)
if "response" in config:
    Path(args[args.index("-o") + 1]).write_text(config["response"])
if Path("gate").exists():
    with open("gate", "rb") as gate:
        gate.readline()
for event in config.get("end_events", []):
    print(json.dumps(event), flush=True)
sys.exit(config.get("exit", 0))
"""
    )
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    (tmp_path / "prompt.txt").write_text("private-prompt")
    (tmp_path / "schema.json").write_text('{"type":"object"}')
    return [
        str(WORKER),
        "high",
        "prompt.txt",
        "schema.json",
        "out",
    ]


def configure(path, events, **options):
    (path / "harness.json").write_text(json.dumps({"events": events, **options}))


def invocations(path):
    return [
        json.loads(line)
        for line in (path / "invocations.jsonl").read_text().splitlines()
    ]


def read_through(pipe, marker):
    data = b""
    deadline = time.monotonic() + 10
    while marker not in data:
        ready, _, _ = select.select([pipe], [], [], max(0, deadline - time.monotonic()))
        assert ready, data
        chunk = os.read(pipe.fileno(), 4096)
        assert chunk, data
        data += chunk
    return data


def test_streams_safe_progress_before_exit_and_publishes_only_at_success(
    harness, tmp_path
):
    first = {
        "type": "item.started",
        "item": {"type": "command_execution", "command": "private-command"},
    }
    second = {
        "type": "item.started",
        "item": {"type": "mcp_tool_call", "server": "private-mcp"},
    }
    configure(
        tmp_path,
        [THREAD, TURN, CAPACITY],
        end_events=[first, second, COMPLETED],
        response=RESPONSE,
    )
    out = tmp_path / "out"
    os.mkfifo(tmp_path / "gate")
    gate = os.open(tmp_path / "gate", os.O_RDWR)
    try:
        with subprocess.Popen(
            [*harness, "requested-model"],
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as process:
            try:
                waiting = read_through(
                    process.stdout, b"before first action: model at capacity"
                )
                assert b"launching Codex" in waiting
                assert b"native thread started" in waiting
                assert b"native turn started" in waiting
                assert process.poll() is None
                assert not (out / "final.md").exists()
                assert not (out / "finished").exists()

                # A second launcher targeting this directory must leave the first alone.
                contender = subprocess.run(
                    harness, cwd=tmp_path, capture_output=True, timeout=10
                )
                assert contender.returncode == 1
                assert b"output directory is in use" in contender.stdout

                os.write(gate, b"go\n")
                rest, stderr = process.communicate(timeout=10)
                assert process.returncode == 0
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
    finally:
        os.close(gate)

    log = waiting + rest + stderr
    assert b"first action: shell command" in log
    assert b"action 2: MCP call" in log
    assert b"input_tokens=100 cached_input_tokens=25 output_tokens=5" in log
    assert b"worker succeeded" in log
    assert b"private-" not in log
    assert (out / "final.md").read_text() == RESPONSE
    expected = [THREAD, TURN, CAPACITY, first, second, COMPLETED]
    assert [
        json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()
    ] == expected
    assert (out / "stderr.log").read_text() == "private-stderr\n"
    assert {path.name for path in out.iterdir()} == {
        "final.md",
        "events.jsonl",
        "stderr.log",
        "started",
        "finished",
    }
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in out.iterdir())

    [call] = invocations(tmp_path)
    assert call["prompt"] == "private-prompt"
    args = call["args"]
    output_idx = args.index("-o") + 1
    assert args[:output_idx] == [
        "exec",
        "-C",
        str(tmp_path),
        "-m",
        "requested-model",
        "-c",
        "model_reasoning_effort=high",
        "-c",
        "memories.use_memories=false",
        "--dangerously-bypass-approvals-and-sandbox",
        "--skip-git-repo-check",
        "--json",
        "-o",
    ]
    assert args[output_idx + 1 :] == ["--output-schema", "schema.json", "-"]
    assert Path(args[output_idx]) != out / "final.md"


@pytest.mark.parametrize(
    "events, response, native_exit, worker_exit, status",
    [
        (
            [
                THREAD,
                TURN,
                CAPACITY,
                {
                    "type": "turn.failed",
                    "error": {"message": "at capacity (private-terminal)"},
                },
            ],
            RESPONSE,
            23,
            23,
            b"native turn failed before first action: model at capacity",
        ),
        ([], None, 17, 17, b"Codex exited 17 during startup"),
        (
            [THREAD, TURN],
            RESPONSE,
            0,
            1,
            b"without a completed turn and final response",
        ),
        (
            [THREAD, TURN, COMPLETED],
            None,
            0,
            1,
            b"without a completed turn and final response",
        ),
    ],
)
def test_failed_attempt_clears_old_success_and_never_relaunches(
    harness, tmp_path, events, response, native_exit, worker_exit, status
):
    out = tmp_path / "out"
    out.mkdir()
    (out / "final.md").write_text("private-stale-final")
    (out / "events.jsonl").write_text("private-stale-events\n")
    (out / "stderr.log").write_text("private-stale-stderr\n")
    options = {"exit": native_exit}
    if response is not None:
        options["response"] = response
    configure(tmp_path, events, **options)

    result = subprocess.run(harness, cwd=tmp_path, capture_output=True, timeout=10)

    assert result.returncode == worker_exit
    assert status in result.stdout
    assert b"worker succeeded" not in result.stdout
    assert b"private-" not in result.stdout + result.stderr
    assert not (out / "final.md").exists()
    assert (out / "started").is_file()
    assert (out / "finished").is_file()
    assert [
        json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()
    ] == events
    assert (out / "stderr.log").read_text() == "private-stderr\n"
    [call] = invocations(tmp_path)
    assert call["args"][:5] == ["exec", "-C", str(tmp_path), "-m", "gpt-6.2-sol"]
