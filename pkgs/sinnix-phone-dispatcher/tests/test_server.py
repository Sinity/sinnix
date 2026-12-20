"""HTTP framing at the phone dispatcher's domain boundary."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tracemalloc
import uuid
from email.message import Message
from http import HTTPStatus
from types import MethodType

import pytest
import sinnix_phone_dispatcher.execute as execute_mod
import sinnix_phone_dispatcher.server as server_mod
import sinnix_phone_dispatcher.uploads as uploads_mod


@pytest.mark.parametrize("disconnect", [False, True])
def test_inbox_download_streams_and_closes_files(isolated_state_dirs, disconnect):
    directory = isolated_state_dirs["decks_dir"]
    directory.mkdir(parents=True)
    path = directory / "large.deck"
    chunk = b"synthetic download\n" * 4096
    expected = hashlib.sha256()
    with path.open("wb") as handle:
        for _ in range(160):
            handle.write(chunk)
            expected.update(chunk)
    size = path.stat().st_size
    handler, _ = _handler("/v1/inbox/file?name=decks/large.deck", b"", None)
    headers = {}
    handler.send_response = lambda status: headers.update(status=status)
    handler.send_header = lambda name, value: headers.update({name: value})
    handler.end_headers = lambda: None
    received = hashlib.sha256()
    count = 0

    class Sink:
        def write(self, body):
            nonlocal count
            if disconnect:
                raise BrokenPipeError("synthetic client disconnect")
            count += len(body)
            received.update(body)

    handler.wfile = Sink()
    before = set(os.listdir("/proc/self/fd"))
    tracemalloc.start()
    try:
        if disconnect:
            with pytest.raises(BrokenPipeError):
                handler.do_GET()
        else:
            handler.do_GET()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert set(os.listdir("/proc/self/fd")) == before
    assert headers["status"] == HTTPStatus.OK
    assert headers["Content-Length"] == str(size)
    assert headers["X-Sinnix-Sha256"] == expected.hexdigest()
    if not disconnect:
        assert count == size and received.hexdigest() == expected.hexdigest()
    assert path.stat().st_size == size
    assert peak < 3 * 1024 * 1024, f"inbox download allocated {peak} bytes"


def _handler(path: str, body: bytes, content_length: str | None):
    handler = object.__new__(server_mod.Handler)
    handler.path = path
    handler.rfile = io.BytesIO(body)
    headers = Message()
    if content_length is not None:
        headers["Content-Length"] = content_length
    if path.split("?", 1)[0].rstrip("/").endswith(("/intent", "/job-answer")):
        headers["Content-Type"] = "application/json; charset=utf-8"
    handler.headers = headers
    sent: list[tuple[HTTPStatus, object]] = []
    handler._send = MethodType(
        lambda self, status, payload: sent.append((status, payload)), handler
    )
    return handler, sent


def test_oversized_event_batch_is_refused_before_reading(monkeypatch):
    from sinnix_phone_dispatcher.state import MAX_EVENT_BATCH

    class UnreadableBody:
        def read(self, *_args):
            raise AssertionError("oversized event body must not be read")

    size = MAX_EVENT_BATCH + 1
    handler, sent = _handler("/v1/events?day=20260101&offset=0", b"", str(size))
    handler.rfile = UnreadableBody()
    monkeypatch.setattr(
        server_mod,
        "append_events",
        lambda *_args: (_ for _ in ()).throw(AssertionError("domain was called")),
    )
    handler.do_POST()
    assert sent == [(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"ok": False, "bytes": size})]


def test_malformed_content_length_is_rejected_before_intent(monkeypatch):
    handler, sent = _handler("/v1/intent", b'{"kind":"ping"}', "wat")
    called = False

    def execute(_payload):
        nonlocal called
        called = True
        return {"ok": True}

    monkeypatch.setattr(server_mod, "execute", execute)
    handler.do_POST()

    assert sent == [
        (HTTPStatus.BAD_REQUEST, {"ok": False, "detail": "invalid Content-Length"})
    ]
    assert not called


def test_negative_content_length_is_rejected_before_intent(monkeypatch):
    handler, sent = _handler("/v1/intent", b'{"kind":"ping"}', "-1")
    monkeypatch.setattr(
        server_mod,
        "execute",
        lambda _payload: (_ for _ in ()).throw(AssertionError("domain was called")),
    )

    handler.do_POST()

    assert sent[0][0] == HTTPStatus.BAD_REQUEST
    assert sent[0][1]["ok"] is False


def test_intent_uses_bounded_json_reader(monkeypatch):
    handler, sent = _handler("/v1/intent", b'{"kind":"ping"}', "15")
    received = []
    monkeypatch.setattr(
        server_mod, "execute", lambda payload: received.append(payload) or {"ok": True}
    )

    handler.do_POST()

    assert received == [{"kind": "ping"}]
    assert sent == [(HTTPStatus.OK, {"ok": True})]


def test_chunk_body_is_framed_before_upload(monkeypatch):
    handler, sent = _handler("/v1/chunk?lane=ambient&name=clip", b"abc", "3")
    received = []
    monkeypatch.setattr(
        server_mod,
        "store_upload",
        lambda lane, name, body, digest: (
            received.append((lane, name, body, digest)) or (HTTPStatus.OK, {"ok": True})
        ),
    )
    handler.headers["X-Sinnix-Sha256"] = "digest"

    handler.do_POST()

    assert received == [("ambient", "clip", b"abc", "digest")]
    assert sent == [(HTTPStatus.OK, {"ok": True})]


def test_truncated_chunk_never_reaches_upload(monkeypatch):
    handler, sent = _handler("/v1/chunk?lane=ambient&name=clip", b"ab", "3")
    monkeypatch.setattr(
        server_mod,
        "store_upload",
        lambda *_args: (_ for _ in ()).throw(AssertionError("upload was called")),
    )

    handler.do_POST()

    assert sent[0][0] == HTTPStatus.BAD_REQUEST
    assert sent[0][1]["ok"] is False


def _post_json(path: str, payload: dict):
    body = json.dumps(payload).encode()
    handler, sent = _handler(path, body, str(len(body)))
    handler.do_POST()
    return sent[0]


def test_http_intent_outcomes_are_200_with_typed_refusals(monkeypatch):
    """The phone app treats any non-2xx as "unreachable" and re-posts the head
    of its outbox forever; refusals must arrive as 200 + ok:false so it can set
    them aside. Anti-vacuity: the conflicting post must not reach the effect."""
    calls = []
    monkeypatch.setattr(
        execute_mod,
        "deliver_job_answer",
        lambda intent: calls.append(intent) or {"ok": True, "detail": "ok"},
    )

    def resolve(item):
        return {
            "kind": "job_answer",
            "job_id": item,
            "answer": "yes",
            "send_token": "http-token",
        }

    first = _post_json("/v1/intent", resolve("a"))
    conflict = _post_json("/v1/intent", resolve("b"))
    repeat = _post_json("/v1/intent", resolve("a"))
    unknown = _post_json("/v1/intent", {"kind": "nope", "send_token": "t2"})

    assert first[0] == conflict[0] == repeat[0] == unknown[0] == HTTPStatus.OK
    assert first[1]["ok"] is True and first[1]["outcome"] == "completed"
    assert conflict[1]["ok"] is False and conflict[1]["outcome"] == "conflict"
    assert conflict[1].get("duplicate") is not True
    assert repeat[1]["ok"] is True and repeat[1]["duplicate"] is True
    assert unknown[1]["ok"] is False and unknown[1]["outcome"] == "failed"
    assert len(calls) == 1


def test_http_job_answer_needs_no_send_token(monkeypatch, tmp_path):
    """HubClient.answerJob posts only job_id and answer."""
    monkeypatch.setenv("SINNIX_AGENT_ANSWER_DIR", str(tmp_path / "answers"))
    status, answer = _post_json("/v1/job-answer", {"job_id": "42", "answer": "yes"})
    assert status == HTTPStatus.OK and answer["ok"] is True
    assert json.loads((tmp_path / "answers" / "42.json").read_text())["answer"] == "yes"


def _post_chunk(name: str, body: bytes):
    handler, sent = _handler(f"/v1/chunk?lane=camera&name={name}", body, str(len(body)))
    handler.headers["X-Sinnix-Sha256"] = hashlib.sha256(body).hexdigest()
    handler.do_POST()
    return sent[0]


def test_http_upload_receipt_describes_retained_bytes(monkeypatch, tmp_path):
    """A same-length different payload under a taken name is kept beside the
    original, never folded into it. Anti-vacuity: the old size-only duplicate
    check answered ok for `other` while retaining only `first`."""
    lane = tmp_path / "camera"
    monkeypatch.setattr(uploads_mod, "UPLOAD_LANES", {"camera": lane})

    status, landed = _post_chunk("clip", b"first")
    assert status == HTTPStatus.OK and landed["duplicate"] is False
    status, conflict = _post_chunk("clip", b"other")
    assert status == HTTPStatus.OK and conflict["conflict"] is True
    status, retry = _post_chunk("clip", b"first")
    assert status == HTTPStatus.OK and retry["duplicate"] is True
    status, conflict_retry = _post_chunk("clip", b"other")
    assert status == HTTPStatus.OK and conflict_retry["duplicate"] is True

    assert (lane / "clip").read_bytes() == b"first"
    kept = lane / f"clip.conflict-{hashlib.sha256(b'other').hexdigest()}"
    assert kept.read_bytes() == b"other"
    for receipt, path in (
        (landed, lane / "clip"),
        (retry, lane / "clip"),
        (conflict, kept),
        (conflict_retry, kept),
    ):
        retained = path.read_bytes()
        assert receipt["path"] == str(path)
        assert receipt["bytes"] == len(retained)
        assert receipt["sha256"] == hashlib.sha256(retained).hexdigest()
    assert conflict["conflicts_with"] == hashlib.sha256(b"first").hexdigest()


def test_camera_configured_home_over_unix_socket(monkeypatch, tmp_path):
    import http.client
    import runpy
    import socket
    import threading

    import sinnix_phone_dispatcher.state as state

    camera = tmp_path / "photo" / "DCIM"
    lake = tmp_path / "telemetry"
    monkeypatch.setenv("SINNIX_PHONE_CAMERA_DIR", str(camera))
    monkeypatch.setenv("SINNIX_PHONE_LAKE", str(lake))
    configured = runpy.run_path(state.__file__)["UPLOAD_LANES"]
    assert configured["camera"] == camera
    assert configured["ambient"] == lake / "ambient"
    monkeypatch.setattr(uploads_mod, "UPLOAD_LANES", configured)
    # Managed scratch paths can exceed Linux's 108-byte pathname limit.
    # An isolated abstract Unix address exercises the same HTTP transport.
    address = "\0sinnix-test-" + uuid.uuid4().hex
    server = server_mod.UnixHTTPServer(address, server_mod.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    connection = http.client.HTTPConnection("localhost", timeout=5)
    try:
        connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.sock.connect(address)
        body = b"synthetic camera payload"
        digest = hashlib.sha256(body).hexdigest()
        connection.request(
            "POST",
            "/v1/chunk?lane=camera&name=Camera/fixture.jpg",
            body,
            {"X-Sinnix-Sha256": digest},
        )
        response = connection.getresponse()
        receipt = json.loads(response.read())
        assert response.status == HTTPStatus.OK
        assert receipt["path"] == str(camera / "Camera" / "fixture.jpg")
        assert (camera / "Camera" / "fixture.jpg").read_bytes() == body
        assert not (lake / "camera").exists()
    finally:
        connection.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_camera_default_is_independent_of_telemetry_root(monkeypatch, tmp_path):
    import runpy

    import sinnix_phone_dispatcher.state as state

    monkeypatch.delenv("SINNIX_PHONE_CAMERA_DIR", raising=False)
    monkeypatch.setenv("SINNIX_PHONE_LAKE", str(tmp_path / "telemetry"))
    configured = runpy.run_path(state.__file__)["UPLOAD_LANES"]
    assert str(configured["camera"]) == "/realm/personal/photo/phone-dispatcher/DCIM"
    assert configured["download"] == tmp_path / "telemetry" / "download"


@pytest.mark.parametrize(
    "path",
    [
        "/v1/intent",
        "/v1/job-answer",
        "/v1/inbox/confirm?name=neutral",
        "/v1/chunk?name=neutral",
        "/v1/events?day=20260101&offset=0",
    ],
)
@pytest.mark.parametrize(
    "header,value",
    [
        ("Origin", "https://example.invalid"),
        ("Origin", "null"),
        ("Origin", ""),
        ("Sec-Fetch-Site", "same-origin"),
        ("Sec-Fetch-Mode", "navigate"),
        ("Sec-Fetch-Dest", "image"),
        ("Sec-Fetch-User", "?1"),
    ],
)
def test_browser_requests_are_refused_before_body_or_owner(
    path, header, value, monkeypatch
):
    handler, sent = _handler(path, b"", "100")
    handler.headers[header] = value

    class UnreadableBody:
        def read(self, *_args):
            raise AssertionError("refused body was read")

    handler.rfile = UnreadableBody()

    def refused(*_args, **_kwargs):
        raise AssertionError("refused request reached owner")

    for name in ("execute", "confirm_inbox", "store_upload", "append_events"):
        monkeypatch.setattr(server_mod, name, refused)
    handler.do_POST()
    assert sent[0][0] == HTTPStatus.FORBIDDEN
    assert handler.close_connection


def test_browser_private_get_is_refused_before_owner(monkeypatch):
    handler, sent = _handler("/v1/glance", b"", None)
    handler.headers["Sec-Fetch-Site"] = "same-origin"
    monkeypatch.setattr(
        server_mod,
        "build_glance",
        lambda: (_ for _ in ()).throw(AssertionError("private owner read")),
    )
    handler.do_GET()
    assert sent[0][0] == HTTPStatus.FORBIDDEN


def test_http_browser_refusal_does_not_wait_for_body_and_native_client_works(
    monkeypatch,
):
    import http.client
    import threading
    from http.server import ThreadingHTTPServer

    received = []
    monkeypatch.setattr(
        server_mod, "execute", lambda payload: received.append(payload) or {"ok": True}
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), server_mod.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = http.client.HTTPConnection(*server.server_address, timeout=2)
        client.putrequest("POST", "/v1/intent")
        client.putheader("Origin", "https://example.invalid")
        client.putheader("Content-Length", "1000000")
        client.endheaders()
        response = client.getresponse()
        assert response.status == 403
        response.read()
        client.close()
        assert received == []
        client = http.client.HTTPConnection(*server.server_address, timeout=2)
        client.request(
            "POST",
            "/v1/intent",
            body=b'{"kind":"ping"}',
            headers={"Content-Type": "application/json"},
        )
        response = client.getresponse()
        assert response.status == 200
        response.read()
        client.close()
        assert received == [{"kind": "ping"}]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("path", ["/v1/intent", "/phone/v1/job-answer/", "/intent///"])
@pytest.mark.parametrize(
    "types", [[], ["text/plain"], ["application/json", "application/json"]]
)
def test_action_media_type_refused_before_body_and_owner(path, types, monkeypatch):
    handler, sent = _handler(path, b"", "1000000")
    del handler.headers["Content-Type"]
    for value in types:
        handler.headers["Content-Type"] = value

    class Unreadable:
        def read(self, *_):
            raise AssertionError("media refusal read the body")

    handler.rfile = Unreadable()
    monkeypatch.setattr(server_mod, "execute", lambda *_: pytest.fail("owner called"))
    handler.do_POST()
    assert sent[0][0] == HTTPStatus.UNSUPPORTED_MEDIA_TYPE
    assert handler.close_connection


def test_successful_requests_are_not_logged_but_failures_are(capsys):
    handler = server_mod.Handler.__new__(server_mod.Handler)
    handler.requestline = "POST /v1/events HTTP/1.1"
    handler.client_address = ("phone", 0)
    handler.log_request(HTTPStatus.OK)
    handler.log_request(204)
    assert capsys.readouterr().err == ""
    handler.log_request(HTTPStatus.BAD_REQUEST)
    handler.log_request(500)
    err = capsys.readouterr().err.splitlines()
    assert len(err) == 2
    assert all(line.startswith("phone-dispatcher: ") for line in err)
    assert '"POST /v1/events HTTP/1.1" 400' in err[0]


def _serve_until(trigger):
    """Run cmd_serve on this (main) thread; `trigger` runs once it serves."""
    import argparse
    import signal
    import tempfile
    import threading
    import time

    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    # Managed scratch paths can exceed AF_UNIX's 108-byte limit; this
    # directory holds only the short-lived socket.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="phone-") as directory:
        sock = os.path.join(directory, "dispatcher.sock")

        def fire():
            deadline = time.monotonic() + 5
            while not os.path.exists(sock) and time.monotonic() < deadline:
                time.sleep(0.01)
            trigger()

        threading.Thread(target=fire, daemon=True).start()
        args = argparse.Namespace(
            socket=sock,
            phone_stream_host=None,
            phone_stream_port=None,
            capture_root=None,
        )
        try:
            status = server_mod.cmd_serve(args)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        assert not os.path.exists(sock)
    return status


def test_serve_exits_cleanly_on_sigterm():
    import signal

    assert _serve_until(lambda: os.kill(os.getpid(), signal.SIGTERM)) == 0


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_serve_fails_when_a_serving_loop_dies(monkeypatch, capsys):
    import threading

    die = threading.Event()

    def service_actions(self):
        if die.is_set():
            raise RuntimeError("synthetic serving-loop failure")

    monkeypatch.setattr(server_mod.UnixHTTPServer, "service_actions", service_actions)
    assert _serve_until(die.set) == 1
    assert "phone-http serving loop ended" in capsys.readouterr().err
