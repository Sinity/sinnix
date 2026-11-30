"""The live plane: the Unix-socket HTTP API, the `serve` command that starts
it alongside the phone-stream receiver, and the sd_notify/watchdog wiring
systemd's Type=simple + NotifyAccess=main + WatchdogSec expects
(sinnix_lib.systemd: no libsystemd, a datagram to $NOTIFY_SOCKET)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import socketserver
import sys
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

from sinnix_lib.http import RequestBodyError, read_body, read_json_object
from sinnix_lib.ledger import utc_ts
from sinnix_lib.systemd import sd_notify, watchdog_period

from .execute import execute
from .glance import build_glance, build_jobs
from .inbox import InboxFile, confirm_inbox, list_inbox, open_inbox
from .receiver import start_phone_stream_server
from .state import MAX_BODY, MAX_EVENT_BATCH, MAX_UPLOAD, ensure_dirs
from .uploads import append_events, events_cursor, store_upload


class Handler(BaseHTTPRequestHandler):
    server_version = "sinnix-phone-dispatcher/1"

    def log_message(self, fmt: str, *fmt_args: Any) -> None:
        # journald already stamps and routes; a second timestamp per request
        # would double the volume of the least interesting log on the host.
        sys.stderr.write("phone-dispatcher: " + (fmt % fmt_args) + "\n")

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        # The phone polls and uploads every few seconds; a line per successful
        # request was about 4,000 journal entries a day. Requests that fail
        # (4xx/5xx) and errors (log_error) are still logged.
        status = code.value if isinstance(code, HTTPStatus) else code
        if isinstance(status, int) and status < 400:
            return
        super().log_request(code, size)

    def _send(self, status: HTTPStatus, payload: Any) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _route(self) -> str:
        """The path with the API version stripped.

        The hub mounts this behind `handle_path /phone/*`, which removes the
        mount prefix and leaves `/v1/ping`. Stripping the version here rather
        than mounting differently keeps the client's URL honest -- the phone
        asks for /phone/v1/ping, which is what it is -- and matches how the hub
        server sits behind the same kind of route.
        """
        route = self.path.split("?", 1)[0].rstrip("/") or "/"
        for prefix in ("/phone/v1", "/v1"):
            if route == prefix:
                return "/"
            if route.startswith(prefix + "/"):
                return route[len(prefix) :]
        return route

    def _send_bytes(self, body: bytes, sha: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        # The same header the phone sends on the way up, for the same reason:
        # the receiver verifies before it acts on what it got.
        self.send_header("X-Sinnix-Sha256", sha)
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, payload: InboxFile) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(payload.size))
        self.send_header("X-Sinnix-Sha256", payload.sha256)
        self.end_headers()
        remaining = payload.size
        while remaining:
            chunk = payload.stream.read(min(1 << 20, remaining))
            if not chunk:
                raise OSError("inbox entry truncated during download")
            self.wfile.write(chunk)
            remaining -= len(chunk)

    def _native_request(self) -> bool:
        # This API belongs to native phone/drain clients. The hub forwards
        # browser metadata unchanged, even across its Unix-socket proxy.
        if any(
            self.headers.get_all(name)
            for name in (
                "Origin",
                "Sec-Fetch-Site",
                "Sec-Fetch-Mode",
                "Sec-Fetch-Dest",
                "Sec-Fetch-User",
            )
        ):
            self.close_connection = True
            self._send(
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "detail": "browser requests are not admitted on the native phone API",
                },
            )
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's contract
        if not self._native_request():
            return
        route = self._route()
        if route in ("/ping", "/"):
            self._send(HTTPStatus.OK, {"ok": True, "at": utc_ts()})
        elif route == "/glance":
            self._send(HTTPStatus.OK, build_glance())
        elif route == "/jobs":
            self._send(HTTPStatus.OK, build_jobs())
        elif route == "/inbox":
            self._send(*list_inbox())
        elif route == "/inbox/file":
            with open_inbox(self._query().get("name", "")) as (status, payload):
                if isinstance(payload, InboxFile):
                    self._send_file(payload)
                elif isinstance(payload, bytes):
                    self._send_bytes(payload, hashlib.sha256(payload).hexdigest())
                else:
                    self._send(status, payload)
        elif route == "/events":
            # The phone's cursor question: how much of this day does prime
            # already hold? Asked once per day file, so a phone that has been
            # offline knows where to resume without shipping a byte to find
            # out.
            self._send(*events_cursor(self._query().get("day", "")))
        else:
            self._send(HTTPStatus.NOT_FOUND, {"ok": False, "detail": "no such route"})

    def _query(self) -> dict[str, str]:
        _, _, raw = self.path.partition("?")
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items() if v}

    def _read_body(
        self, max_bytes: int, *, json_object: bool = False
    ) -> bytes | dict[str, Any] | None:
        """Read one bounded request body and map framing failures to the API."""
        try:
            if json_object:
                return read_json_object(self.headers, self.rfile, max_bytes=max_bytes)
            return read_body(self.headers, self.rfile, max_bytes=max_bytes)
        except RequestBodyError as error:
            if error.reason == "body_too_large":
                payload: dict[str, Any] = {"ok": False}
                declared = self.headers.get("Content-Length")
                if isinstance(declared, str) and declared.isdecimal():
                    payload["bytes"] = int(declared)
                self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, payload)
            elif json_object and error.reason == "invalid_json":
                self._send(HTTPStatus.BAD_REQUEST, {"ok": False, "detail": "not JSON"})
            elif json_object and error.reason == "json_not_object":
                self._send(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "detail": "expected an object"},
                )
            else:
                self._send(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "detail": str(error)},
                )
            return None

    def do_POST(self) -> None:  # noqa: N802
        if not self._native_request():
            return
        route = self._route()
        if route in {"/intent", "/job-answer"}:
            content_types = self.headers.get_all("Content-Type", [])
            if len(content_types) != 1 or (
                content_types[0].split(";", 1)[0].strip().casefold()
                != "application/json"
            ):
                self.close_connection = True
                self._send(
                    HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                    {
                        "ok": False,
                        "detail": "one application/json Content-Type is required",
                    },
                )
                return

        # An acknowledgement carries no body -- everything it says is in the
        # query -- so it branches before the JSON parse below, which would
        # otherwise reject an empty body as malformed.
        if route == "/inbox/confirm":
            query = self._query()
            self._send(*confirm_inbox(query.get("name", ""), query.get("sha256")))
            return

        # Uploads are raw bytes, so they branch before the JSON parse below --
        # and before MAX_BODY, which sizes an intent, not an archive file.
        if route == "/chunk":
            body = self._read_body(MAX_UPLOAD)
            if body is None:
                return
            query = self._query()
            status, payload = store_upload(
                query.get("lane", "ambient"),
                query.get("name", ""),
                body,
                self.headers.get("X-Sinnix-Sha256"),
            )
            self._send(status, payload)
            return

        if route == "/events":
            body = self._read_body(MAX_EVENT_BATCH)
            if body is None:
                return
            query = self._query()
            try:
                offset = int(query.get("offset", ""))
            except ValueError:
                self._send(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "detail": "offset must be an integer"},
                )
                return
            status, payload = append_events(
                query.get("day", ""),
                offset,
                body,
                self.headers.get("X-Sinnix-Sha256"),
            )
            self._send(status, payload)
            return

        payload = self._read_body(MAX_BODY, json_object=True)
        if payload is None:
            return

        if route == "/intent":
            self._send(HTTPStatus.OK, execute(payload))
        elif route == "/job-answer":
            payload.setdefault("kind", "job_answer")
            self._send(HTTPStatus.OK, execute(payload))
        else:
            self._send(HTTPStatus.NOT_FOUND, {"ok": False, "detail": "no such route"})


class UnixHTTPServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def get_request(self) -> tuple[Any, tuple[str, int]]:
        request, _ = super().get_request()
        # BaseHTTPRequestHandler wants a (host, port) client address and a Unix
        # socket has neither. Anything hashable does; this is the honest label.
        return request, ("unix", 0)


def cmd_serve(args: argparse.Namespace) -> int:
    ensure_dirs()
    sock_path = Path(args.socket)
    sock_path.parent.mkdir(parents=True, exist_ok=True)
    if sock_path.exists():
        sock_path.unlink()
    server = UnixHTTPServer(str(sock_path), Handler)
    # 0600: the hub's Caddy runs in the same user manager, and nothing else on
    # this machine has business executing the phone's intents.
    os.chmod(sock_path, 0o600)

    # The always-on telemetry receiver, absorbed from the retired
    # sinnix-phone-receiver unit. Optional at the CLI level (a host/dev run
    # without a resolved tailscale0 address can still serve the live JSON
    # API), but the systemd unit always passes all three.
    phone_stream_server = None
    if args.phone_stream_host and args.phone_stream_port and args.capture_root:
        phone_stream_server = start_phone_stream_server(
            args.phone_stream_host, args.phone_stream_port, Path(args.capture_root)
        )
    else:
        print(
            "phone-dispatcher: phone-stream: no --phone-stream-host/--phone-stream-port/"
            "--capture-root given, the always-on telemetry receiver is disabled",
            file=sys.stderr,
        )

    # serve_forever() runs on its own thread so the main thread is free to be
    # the sd_notify/watchdog loop below -- calling server.shutdown() from the
    # thread that is itself inside serve_forever() would deadlock, which is
    # why the retired script-era version spawned a one-shot thread per signal
    # instead.
    shutdown_event = threading.Event()

    def request_shutdown(_signum: int, _frame: Any) -> None:
        shutdown_event.set()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)

    server_thread = threading.Thread(
        target=server.serve_forever, daemon=True, name="phone-http"
    )
    server_thread.start()
    print(f"serving on {sock_path}", file=sys.stderr)

    sd_notify("READY=1")
    watchdog = watchdog_period()
    try:
        while not shutdown_event.is_set():
            # Pinged from this loop, not a timer thread: the point of the
            # watchdog is that a wedged process is noticed, and a keepalive
            # ticking on its own thread regardless of what else is happening
            # would defeat that.
            shutdown_event.wait(timeout=watchdog if watchdog else 5.0)
            if watchdog and not shutdown_event.is_set():
                sd_notify("WATCHDOG=1")
    finally:
        server.shutdown()
        server_thread.join()
        server.server_close()
        sock_path.unlink(missing_ok=True)
        if phone_stream_server is not None:
            phone_stream_server.shutdown()
            phone_stream_server.server_close()
    return 0
