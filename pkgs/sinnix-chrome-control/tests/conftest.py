"""A fake Chrome (HTTP and WebSocket DevTools endpoints) and a fake hyprctl.

Both read and write one JSON state file, so the compositor sees the window
the browser created and the browser sees the rules the compositor holds.
Nothing here contacts the shared Chrome or the live compositor.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from sinnix_chrome_control import cli

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OPERATOR = {
    "address": "0xoperator",
    "class": "kitty",
    "title": "operator",
    "workspace": {"name": "operator"},
    "floating": False,
    "pinned": False,
    "fullscreen": 0,
}


class State:
    def __init__(self, path: Path):
        self.path = path
        self.path.write_text(
            json.dumps(
                {
                    "targets": {},
                    "active_window": "0xoperator",
                    "active_workspace": "operator",
                    "operator": True,
                    "rules": False,
                    "rules_disabled": False,
                    "stolen": False,
                    "closed": [],
                    "focus_actions": [],
                    "hyprctl": [],
                    "requests": [],
                    "provider": "lua",
                    "map": True,
                    "floating": False,
                    "pinned": False,
                    "fullscreen": 0,
                    "visible": False,
                    "scenario": "match",
                    "focus_change": False,
                    "operator_disappears": False,
                    "insert_error": False,
                    "focus_result": True,
                    "click_case": "",
                }
            )
        )

    @contextlib.contextmanager
    def edit(self):
        with open(self.path, "r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            value = json.load(handle)
            yield value
            handle.seek(0)
            handle.truncate()
            json.dump(value, handle)

    def read(self) -> dict[str, Any]:
        with self.edit() as value:
            return value

    def set(self, **values: Any) -> None:
        with self.edit() as value:
            value.update(values)


HYPRCTL = textwrap.dedent(
    """\
    import json, os, sys, fcntl
    OPERATOR = %r
    args = sys.argv[1:]
    with open(os.environ["FAKE_STATE"], "r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        s = json.load(handle)
        s["hyprctl"].append(" ".join(args))
        out, code = "", 0
        head = " ".join(args[:2])
        if head == "-j status":
            out = json.dumps({"configProvider": s["provider"]})
        elif head == "instances -j":
            out = json.dumps([{"instance": "fake-hyprland"}])
        elif args[0] == "eval":
            expression = args[1]
            if 'hl.dsp.focus({ window = "address:0xoperator" })' in expression:
                s["active_window"] = "0xoperator"
                s["focus_actions"].append(expression)
            if "hl.window_rule" in expression:
                s["rules"] = True
            if "set_enabled" in expression:
                s["rules"] = False
                s["rules_disabled"] = True
            if "hl.dsp.focus({ workspace" in expression:
                s["focus_actions"].append(expression)
            out = "ok"
        elif args[0] == "keyword":
            if args[1].endswith(":enable") and args[2] == "false":
                s["rules"] = False
                s["rules_disabled"] = True
            else:
                s["rules"] = True
            out = "ok"
        elif head == "clients -j":
            clients = [OPERATOR] if s["operator"] else []
            agent = s["targets"].get("agent-target")
            if agent and s["map"]:
                clients.append({"address": "0xagent", "class": "google-chrome",
                    "title": agent["title"], "workspace": {"name": agent["workspace"]},
                    "floating": s["floating"], "pinned": s["pinned"],
                    "fullscreen": s["fullscreen"]})
            out = json.dumps(clients)
        elif head == "monitors -j":
            name = "agentbrowser" if s["visible"] else s["active_workspace"]
            out = json.dumps([{"name": "DP-1", "activeWorkspace": {"name": name}}])
        elif head == "activewindow -j":
            out = json.dumps({"address": s["active_window"]})
        elif head == "activeworkspace -j":
            out = json.dumps({"name": s["active_workspace"]})
        else:
            sys.stderr.write("unexpected hyprctl call: %%s\\n" %% args)
            code = 1
        handle.seek(0); handle.truncate(); json.dump(s, handle)
    print(out)
    sys.exit(code)
    """
) % (OPERATOR,)


class Chrome:
    """The DevTools endpoints, driven by the shared state's scenario."""

    def __init__(self, state: State, click_fixture: Path):
        self.state = state
        self.click_fixture = click_fixture
        chrome = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_PUT(self):
                self.do_GET()

            def do_GET(self):
                if self.headers.get("Upgrade", "").lower() == "websocket":
                    chrome.websocket(self)
                    return
                body = chrome.http(self.command, self.path)
                if body is None:
                    self.send_error(404)
                    return
                data = body.encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def ws(self, path: str) -> str:
        return f"ws://127.0.0.1:{self.port}{path}"

    def listing(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "id": target_id,
                "title": target["title"],
                "url": target["url"],
                "type": target.get("type", "page"),
                "webSocketDebuggerUrl": self.ws(f"/devtools/page/{target_id}"),
            }
            for target_id, target in state["targets"].items()
        ]

    def http(self, method: str, path: str) -> str | None:
        with self.state.edit() as state:
            if path == "/json/version":
                return json.dumps(
                    {
                        "Browser": "Fixture/1.0",
                        "webSocketDebuggerUrl": self.ws("/devtools/browser/fixture"),
                    }
                )
            if path in ("/json", "/json/list"):
                return json.dumps(self.listing(state))
            if path.startswith("/json/close/"):
                state["targets"].pop(path.rsplit("/", 1)[1], None)
                return "Target is closing"
            if path.startswith("/json/activate/"):
                return "Target activated"
            if path.startswith("/json/new?") and method == "PUT":
                url = path.split("?", 1)[1]
                state["targets"]["new-tab"] = {
                    "title": "",
                    "url": url,
                    "workspace": "operator",
                }
                return json.dumps(
                    {"id": "new-tab", "title": "", "url": url, "type": "page"}
                )
        return None

    # -- WebSocket ---------------------------------------------------------

    def websocket(self, handler: BaseHTTPRequestHandler) -> None:
        key = handler.headers["Sec-WebSocket-Key"]
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        handler.send_response(101)
        handler.send_header("Upgrade", "websocket")
        handler.send_header("Connection", "Upgrade")
        handler.send_header("Sec-WebSocket-Accept", accept)
        handler.end_headers()
        handler.wfile.flush()
        stream = handler.rfile
        try:
            while True:
                text = self._read_frame(stream)
                if text is None:
                    return
                for message in self.respond(json.loads(text)):
                    if message is None:
                        time.sleep(30)
                        return
                    self._write_frame(
                        handler.wfile, json.dumps(message, ensure_ascii=False)
                    )
        except (OSError, ValueError):
            return

    @staticmethod
    def _read_frame(stream) -> str | None:
        head = stream.read(2)
        if len(head) < 2:
            return None
        opcode, size = head[0] & 0x0F, head[1] & 0x7F
        if size == 126:
            (size,) = struct.unpack("!H", stream.read(2))
        elif size == 127:
            (size,) = struct.unpack("!Q", stream.read(8))
        mask = stream.read(4)
        assert head[1] & 0x80, "clients must mask frames"
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(stream.read(size)))
        if opcode == 0x8:
            return None
        return payload.decode()

    @staticmethod
    def _write_frame(stream, text: str) -> None:
        data = text.encode()
        size = len(data)
        if size < 126:
            header = struct.pack("!BB", 0x81, size)
        elif size < 65536:
            header = struct.pack("!BBH", 0x81, 126, size)
        else:
            header = struct.pack("!BBQ", 0x81, 127, size)
        stream.write(header + data)
        stream.flush()

    def respond(self, request: dict[str, Any]):
        request_id = request.get("id")
        if not (type(request_id) is int and 1 <= request_id <= 2**31 - 1):
            # Chrome's invalid-request error carries no ID to match.
            yield {
                "error": {
                    "code": -32600,
                    "message": "Message must have integer 'id' property",
                }
            }
            yield None
            return
        method, params = request["method"], request.get("params") or {}
        with self.state.edit() as state:
            state["requests"].append(request)
            scenario = state["scenario"]
            reply: dict[str, Any] = {"id": request_id, "result": {}}
            if method == "Target.createTarget":
                marker = re.search(r"<title>(.*)</title>", params["url"])
                title = marker.group(1) if marker else ""
                target_id = (
                    "agent-target" if params.get("newWindow") else "background-tab"
                )
                state["targets"][target_id] = {
                    "title": title,
                    "url": params["url"],
                    "workspace": "agentbrowser" if state["rules"] else "operator",
                }
                if not state["rules"]:
                    state["stolen"] = True
                    state["active_workspace"] = "agentbrowser"
                    state["active_window"] = "0xagent"
                if state["operator_disappears"]:
                    state["operator"] = False
                    state["active_window"] = None
                if state["focus_change"]:
                    state["active_window"] = "0xother"
                reply["result"] = {"targetId": target_id}
            elif method == "Target.closeTarget":
                state["closed"].append(params.get("targetId"))
                state["targets"].pop(params.get("targetId"), None)
                reply["result"] = {"success": True}
            elif method == "Page.navigate":
                state["navigated"] = params["url"]
                reply["result"] = {"frameId": "frame-agent"}
            elif method == "Input.insertText":
                if state["insert_error"]:
                    reply = {
                        "id": request_id,
                        "error": {
                            "code": -32000,
                            "message": "fixture insertion rejected",
                        },
                    }
                else:
                    state["inserted"] = params["text"]
            elif (
                method == "Input.dispatchMouseEvent"
                and state["click_case"] == "protocol"
            ):
                reply = {
                    "id": request_id,
                    "error": {"code": -32000, "message": "fixture mouse rejected"},
                }
            elif method == "Runtime.evaluate":
                if state["click_case"]:
                    reply = self._click(request, state)
                elif "evaluate_result" in state:
                    reply["result"] = state["evaluate_result"]
                else:
                    reply["result"] = {
                        "result": {"type": "boolean", "value": state["focus_result"]}
                    }
            elif method == "Extensions.loadUnpacked":
                reply["result"] = {"id": "extension-id"}
        if scenario == "missing":
            yield None
            return
        if scenario == "event-first":
            yield {
                "method": "Target.targetCreated",
                "params": {"targetInfo": {"targetId": "noise"}},
            }
        if scenario == "delayed":
            time.sleep(1)
        yield reply

    def _click(self, request: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Run the real geometry expression against a deterministic DOM."""
        scratch = self.state.path.parent
        result = subprocess.run(
            ["node", str(self.click_fixture), json.dumps(request), str(scratch)],
            capture_output=True,
            text=True,
            env={**os.environ, "FAKE_CLICK_CASE": state["click_case"]},
            check=True,
        )
        return json.loads(result.stdout)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake(tmp_path, monkeypatch):
    state = State(tmp_path / "state.json")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    hyprctl = bin_dir / "hyprctl"
    hyprctl.write_text(f"#!{sys.executable}\n" + HYPRCTL)
    hyprctl.chmod(0o755)
    chrome = Chrome(state, Path(__file__).with_name("click-fixture.cjs"))
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_STATE", str(state.path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("CDP_PORT", str(chrome.port))
    monkeypatch.setenv("SINNIX_CDP_TIMEOUT_SEC", "2")
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    monkeypatch.delenv("CDP_HOST", raising=False)
    yield state
    chrome.close()


@pytest.fixture
def run(capsysbinary):
    def invoke(*argv: str) -> tuple[int, str, str]:
        status = cli.main(list(argv))
        captured = capsysbinary.readouterr()
        return status, captured.out.decode(), captured.err.decode()

    return invoke


def page(
    state: State, target_id: str = "agent-target", title: str = "agent-target"
) -> None:
    with state.edit() as value:
        value["targets"][target_id] = {
            "title": title,
            "url": "https://fixture.test/",
            "workspace": "agentbrowser",
        }
