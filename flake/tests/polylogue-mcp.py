"""Check the host launchers against a private, source-free Polylogue daemon."""

import http.client
import json
import os
import shlex
import socket
import struct
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path


def send(process, message):
    process.stdin.write(json.dumps(message) + "\n")
    process.stdin.flush()


def response(process, request_id):
    for line in process.stdout:
        message = json.loads(line)
        if message.get("id") == request_id:
            assert "error" not in message, message
            return message["result"]
    raise AssertionError(f"MCP ended before answering {request_id}")


def status_pid(answer):
    # A fresh daemon can serve status while its background index catches up.
    assert answer["outcome"] in {"ok", "degraded"}, answer
    return answer["value"]["pid"]


def check_mcp(launcher, env, *flags):
    process = subprocess.Popen(
        [launcher, *flags],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        send(
            process,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "sinnix-check", "version": "1"},
                },
            },
        )
        initialized = response(process, 1)
        assert initialized["serverInfo"]["name"] == "polylogue", initialized
        send(process, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        send(process, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {tool["name"]: tool for tool in response(process, 2)["tools"]}
        assert {"polylogue_read", "polylogue_write", "polylogue_act"} <= tools.keys()
        read = tools["polylogue_read"]["inputSchema"]
        assert {"rows", "status", "help"} <= set(
            read["properties"]["operation"]["enum"]
        )
        arguments = read["properties"]["arguments"]["properties"]
        assert {"selection", "steps"} <= arguments.keys()
        assert "arguments" in read["required"]
        assert tools["polylogue_read"]["annotations"]["readOnlyHint"] is True
        send(
            process,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "polylogue_read",
                    "arguments": {
                        "operation": "status",
                        "arguments": {},
                        # Polylogue sends structuredContent only for JSON.
                        "format": "json",
                    },
                },
            },
        )
        reply = response(process, 3)
        assert "structuredContent" in reply, reply
        answer = reply["structuredContent"]
        process.stdin.close()
        assert process.wait(timeout=30) == 0
        return status_pid(answer)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


@contextmanager
def ready_daemon(command, notify_name, **environment):
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifications:
        address = str(Path(os.environ["XDG_RUNTIME_DIR"]) / notify_name)
        notifications.bind(address)
        notifications.settimeout(30)
        daemon = subprocess.Popen(
            command,
            env=dict(
                os.environ,
                NOTIFY_SOCKET=address,
                WATCHDOG_USEC="30000000",
            )
            | environment,
        )
        try:

            def wait_for(signal):
                deadline = time.monotonic() + 30
                while True:
                    assert daemon.poll() is None
                    notifications.settimeout(max(0, deadline - time.monotonic()))
                    if notifications.recv(4096) == signal:
                        return

            first = notifications.recv(4096)
            assert first.startswith(b"EXTEND_TIMEOUT_USEC="), first
            wait_for(b"READY=1")

            yield daemon.pid, wait_for
        finally:
            daemon.terminate()
            try:
                daemon.wait(timeout=30)
            except subprocess.TimeoutExpired:
                daemon.kill()
                daemon.wait()
                raise


def browser_pid(manifest_path):
    manifest = json.loads(Path(manifest_path).read_text())
    request = json.dumps(
        {
            "version": 2,
            "type": "call",
            "operation": "status",
            "arguments": {},
            "request_id": "01234567-89ab-7def-8123-456789abcdef",
        }
    ).encode()
    reply = subprocess.run(
        [manifest["path"], manifest["allowed_origins"][0]],
        input=struct.pack("=I", len(request)) + request,
        stdout=subprocess.PIPE,
        check=True,
        timeout=10,
    ).stdout
    (size,) = struct.unpack("=I", reply[:4])
    assert len(reply) == 4 + size
    return status_pid(json.loads(reply[4:])["answer"])


def main():
    launcher, start, cli, endpoint, host_manifest = sys.argv[1:]
    command = shlex.split(start)
    assert command[-2:] == ["daemon", "--no-sources"], command
    with ready_daemon(command, "notify.sock", POLYLOGUE_MCP_SOCKET=endpoint) as (
        pid,
        wait_for,
    ):

        def status(*args):
            result = subprocess.run(
                [cli, *args, "status", "--json"],
                capture_output=True,
                timeout=10,
            )
            assert result.returncode in (0, 5), (result.stdout, result.stderr)
            return status_pid(json.loads(result.stdout))

        assert Path(endpoint).is_socket()
        assert status() == pid
        state = Path(os.environ["XDG_STATE_HOME"]) / "polylogue"
        assert not (state / "daemon.lock").exists()
        assert browser_pid(host_manifest) == pid
        assert (state / "browser-capture").is_dir()
        with closing(http.client.HTTPConnection("127.0.0.1", 8765, timeout=10)) as web:
            web.request("GET", "/")
            reply = web.getresponse()
            # On loopback the same-user peer check guards the reader, so the
            # operator's own request opens the page without signing in.
            assert reply.status == 200, (reply.status, reply.getheaders())
            assert reply.getheader("Content-Type").startswith("text/html")
            assert reply.getheader("X-Frame-Options") == "DENY"

        # Only the managed endpoint can answer from this caller's runtime directory.
        env = dict(os.environ, POLYLOGUE_MCP_SOCKET="/nonexistent/mcp.sock")
        other_runtime = Path(os.environ["XDG_RUNTIME_DIR"], "caller")
        other_runtime.mkdir(mode=0o700)
        assert check_mcp(launcher, env | {"XDG_RUNTIME_DIR": str(other_runtime)}) == pid

        secondary = Path.cwd() / "other.toml"
        archive = str(Path.cwd() / "other-archive")
        secondary.write_text(
            f"archive = {json.dumps(archive)}\n[http]\nlisten = 'off'\n"
        )
        args = ["--config", str(secondary)]
        with ready_daemon(
            [cli, *args, "daemon", "--no-sources"], "other-notify.sock"
        ) as (other_pid, _):
            for flags in (("--archive", archive), args):
                assert status(*flags) == other_pid
                assert check_mcp(launcher, env, *flags) == other_pid
        wait_for(b"WATCHDOG=1")


if __name__ == "__main__":
    main()
