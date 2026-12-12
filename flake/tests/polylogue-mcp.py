"""Check the host launchers against a private, source-free Polylogue daemon."""

from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time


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


def check_mcp(launcher):
    process = subprocess.Popen(
        [launcher], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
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
        process.stdin.close()
        assert process.wait(timeout=30) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def main():
    launcher, start, cli, endpoint = sys.argv[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifications:
        address = str(Path.cwd() / "notify.sock")
        notifications.bind(address)
        notifications.settimeout(30)
        daemon = subprocess.Popen(
            [start],
            env=dict(
                os.environ,
                POLYLOGUE_MCP_SOCKET=endpoint,
                NOTIFY_SOCKET=address,
                WATCHDOG_USEC="30000000",
            ),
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

            def status(*args):
                return subprocess.run(
                    [cli, *args, "status", "--json"], capture_output=True, timeout=10
                )

            # The socket must answer as soon as readiness is signalled.
            assert Path(endpoint).is_socket()
            assert json.loads(status().stdout)["value"]["pid"] == daemon.pid
            assert status("--archive", "other").returncode == 6
            assert status("--config", "other.toml").returncode == 6
            with closing(
                http.client.HTTPConnection("127.0.0.1", 8765, timeout=10)
            ) as web:
                web.request("GET", "/")
                response = web.getresponse()
                assert (
                    response.status == 303 and response.getheader("Location") == "/auth"
                )
            check_mcp(launcher)
            wait_for(b"WATCHDOG=1")
        finally:
            daemon.terminate()
            try:
                daemon.wait(timeout=30)
            except subprocess.TimeoutExpired:
                daemon.kill()
                daemon.wait()
                raise


if __name__ == "__main__":
    main()
