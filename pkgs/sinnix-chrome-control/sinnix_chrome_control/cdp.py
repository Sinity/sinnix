"""Chrome DevTools Protocol over the browser's HTTP and WebSocket endpoints.

ONE browser: the operator's own Chrome, on the CDP port it already exposes,
with the operator's profile. "If I am authenticated somewhere, you are too"
holds only by sharing the profile (a seeded copy drifts), and a real window
answers bot checks honestly where headless Chrome announces itself. Agent work
is isolated by a window parked on a hidden workspace, not by a profile.

Every request opens its own WebSocket, matches its response by a positive
signed 32-bit request ID, ignores unsolicited events and gives up at a
deadline (`SINNIX_CDP_TIMEOUT_SEC`, five seconds by default). The client
speaks just enough RFC 6455 for a local DevTools endpoint: masked text frames,
fragmentation, ping, pong and close.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from typing import Any

# Chrome accepts command IDs as signed 32-bit integers; the sequence wraps.
REQUEST_ID_MAX = 2**31 - 1
TIMED_OUT = 124
_sequence = 0


class Failure(Exception):
    """End the command: print *message* (if any) to stderr, exit *status*."""

    def __init__(self, message: str | None, status: int = 1):
        super().__init__(message)
        self.message = message
        self.status = status


def next_request_id() -> int:
    global _sequence
    _sequence = _sequence % REQUEST_ID_MAX + 1
    return _sequence


def response_timeout() -> int:
    raw = os.environ.get("SINNIX_CDP_TIMEOUT_SEC", "5")
    if not (raw.isascii() and raw.isdigit() and raw[0] != "0"):
        raise Failure(f"SINNIX_CDP_TIMEOUT_SEC must be a positive integer: {raw}", 2)
    return int(raw)


def base_url() -> str:
    host = os.environ.get("CDP_HOST") or "127.0.0.1"
    port = os.environ.get("CDP_PORT") or "9222"
    return f"http://{host}:{port}"


def pretty(value: Any) -> str:
    """jq's default rendering."""
    return json.dumps(value, indent=2, ensure_ascii=False)


def compact(value: Any) -> str:
    """jq -c's rendering."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def raw(value: Any) -> str:
    """jq -r's rendering: strings bare, everything else as JSON."""
    return value if isinstance(value, str) else pretty(value)


def alternative(*values: Any) -> Any:
    """jq's `a // b`: the first value that is neither null nor false."""
    for value in values:
        if value is not None and value is not False:
            return value
    return values[-1]


def dig(value: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def warn(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# -- HTTP endpoints ------------------------------------------------------


def http(path: str, *, method: str = "GET", timeout: float = 2) -> str:
    url = base_url() + path
    request = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        raise Failure(f"{url}: HTTP {error.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as error:
        reason = getattr(error, "reason", error)
        raise Failure(f"{url}: {reason}") from None


def http_json(path: str, *, timeout: float = 2) -> Any:
    text = http(path, timeout=timeout)
    try:
        return json.loads(text)
    except ValueError:
        raise Failure(f"{base_url()}{path}: not JSON") from None


def targets(*, timeout: float = 2) -> list[dict[str, Any]]:
    value = http_json("/json", timeout=timeout)
    return value if isinstance(value, list) else []


def browser_ws_url() -> str:
    try:
        url = http_json("/json/version").get("webSocketDebuggerUrl")
    except (Failure, AttributeError):
        url = None
    if not url:
        raise Failure(f"browser websocket unavailable: {base_url()}")
    return url


def page_ws_url(page_id: str) -> str | None:
    for target in targets():
        if target.get("id") == page_id:
            return target.get("webSocketDebuggerUrl")
    return None


# -- WebSocket -------------------------------------------------------------


class Closed(Exception):
    pass


def apply_mask(data: bytes, mask: bytes) -> bytes:
    size = len(data)
    key = (mask * (size // 4 + 1))[:size]
    return (int.from_bytes(data) ^ int.from_bytes(key)).to_bytes(size)


class WebSocket:
    def __init__(self, url: str, deadline: float):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "ws" or not parts.hostname:
            raise Failure(f"unsupported CDP WebSocket URL: {url}")
        self.deadline = deadline
        self._buffer = b""
        try:
            self.socket = socket.create_connection(
                (parts.hostname, parts.port or 80), timeout=self._remaining()
            )
        except OSError as error:
            raise Failure(f"CDP connection to {url} failed: {error}") from None
        key = base64.b64encode(os.urandom(16)).decode()
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        host = parts.netloc
        self._send_raw(
            (
                f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        head = self._read_until(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status + b" ":
            self.close()
            raise Failure(
                f"CDP WebSocket handshake refused: {status.decode(errors='replace')}"
            )

    def _remaining(self) -> float:
        return self.deadline - time.monotonic()

    def _send_raw(self, data: bytes) -> None:
        self.socket.settimeout(max(self._remaining(), 0.001))
        self.socket.sendall(data)

    def _fill(self) -> None:
        remaining = self._remaining()
        if remaining <= 0:
            raise TimeoutError
        self.socket.settimeout(remaining)
        chunk = self.socket.recv(65536)
        if not chunk:
            raise Closed
        self._buffer += chunk

    def _read_exact(self, size: int) -> bytes:
        while len(self._buffer) < size:
            self._fill()
        data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data

    def _read_until(self, marker: bytes) -> bytes:
        while marker not in self._buffer:
            self._fill()
        data, _, self._buffer = self._buffer.partition(marker)
        return data

    def _frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        size = len(payload)
        if size < 126:
            header = struct.pack("!BB", 0x80 | opcode, 0x80 | size)
        elif size < 65536:
            header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, size)
        else:
            header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, size)
        self._send_raw(header + mask + apply_mask(payload, mask))

    def send(self, text: str) -> None:
        self._frame(0x1, text.encode())

    def receive(self) -> str:
        """The next complete text message; answers pings on the way."""
        fragments: list[bytes] = []
        while True:
            first, second = self._read_exact(2)
            opcode, final = first & 0x0F, bool(first & 0x80)
            size = second & 0x7F
            if size == 126:
                (size,) = struct.unpack("!H", self._read_exact(2))
            elif size == 127:
                (size,) = struct.unpack("!Q", self._read_exact(8))
            mask = self._read_exact(4) if second & 0x80 else b""
            payload = self._read_exact(size)
            if mask:
                payload = apply_mask(payload, mask)
            if opcode == 0x9:
                self._frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x8:
                raise Closed
            fragments.append(payload)
            if final:
                return b"".join(fragments).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.socket.close()
        except OSError:
            pass


class Session:
    """One WebSocket carrying several request/response exchanges."""

    def __init__(self, url: str):
        self.url = url
        self.timeout = response_timeout()
        self.socket: WebSocket | None = None

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *_: object) -> None:
        if self.socket:
            self.socket.close()

    def open(self, seconds: float) -> WebSocket:
        if self.socket is None:
            self.socket = WebSocket(self.url, time.monotonic() + seconds)
        return self.socket

    def request(
        self, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """The raw response message matching this request's ID."""
        request_id = next_request_id()
        deadline = time.monotonic() + self.timeout
        timed_out = Failure(
            f"timed out waiting for CDP response id {request_id} ({method}) after {self.timeout}s",
            TIMED_OUT,
        )
        try:
            if self.socket is None:
                self.socket = WebSocket(self.url, deadline)
            self.socket.deadline = deadline
            message = {"id": request_id, "method": method, "params": params or {}}
            try:
                self.socket.send(json.dumps(message, ensure_ascii=False))
            except OSError:
                raise Failure(
                    f"failed to send CDP request {request_id} ({method})"
                ) from None
            while True:
                line = self.socket.receive()
                try:
                    response = json.loads(line)
                except ValueError:
                    response = None
                if isinstance(response, dict) and response.get("id") == request_id:
                    return response
                warn(
                    f"CDP message without matching id while waiting for {request_id} ({method}): {line}"
                )
        except (TimeoutError, socket.timeout):
            raise timed_out from None
        except Closed:
            raise Failure(
                f"CDP connection closed while waiting for response id {request_id} ({method})"
            ) from None
        except OSError as error:
            raise Failure(f"CDP connection failed for {method}: {error}") from None

    def result(
        self, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """The response's result; a protocol error ends the command."""
        response = self.request(method, params)
        if response.get("error") not in (None, False):
            raise Failure(pretty(response))
        value = response.get("result")
        return value if isinstance(value, dict) else {}

    def events(self, seconds: float) -> Iterator[dict[str, Any]]:
        """Messages received until *seconds* have passed."""
        assert self.socket is not None
        self.socket.deadline = time.monotonic() + seconds
        while True:
            try:
                line = self.socket.receive()
            except (TimeoutError, socket.timeout, Closed, OSError):
                return
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict):
                yield message


def send(url: str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    with Session(url) as session:
        return session.request(method, params)


def send_with_result(
    url: str, method: str, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    with Session(url) as session:
        return session.result(method, params)
