"""A YouTube that can fail. Everything here is invented: no real playlist,
title or account appears in these tests, and nothing leaves this machine."""

from __future__ import annotations

import io
import json
import socket
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PIL import Image
from sinnix_playlist.youtube import Api

PLAYLIST = "PLsynthetic"


def thumbnail(url: str) -> bytes | None:
    """A small picture in a colour of its own; the largest size is missing."""
    if "maxres" in url:
        return None
    shade = sum(url.encode()) % 256
    out = io.BytesIO()
    Image.new("RGB", (64, 36), (shade, 255 - shade, 90)).save(out, "JPEG")
    return out.getvalue()


def number(entry: str) -> int:
    return int(entry[1:])


class FakeYouTube:
    """The playlist part of the API, with faults to switch on.

    `faults` maps the count of a write (from 1) to what happens to it:
    `lost` applies it and drops the reply, `dropped` fails before applying it,
    or a `(status, reason)` refusal. `stale` full reads after a write still
    show the order from before it.
    """

    def __init__(self, count=12, videos=None, page=5):
        self.order = [f"e{i}" for i in range(count)]
        self.video = {
            e: (videos or {}).get(e, f"video{number(e):06d}") for e in self.order
        }
        self.notes = {"e3": "keep me"}
        self.unseen: set[str] = set()
        #: Entries whose video was deleted: still listed, but not to be moved.
        self.gone: set[str] = set()
        self.page = page
        self.faults: dict[int, object] = {}
        self.reads_fail: list[object] = []
        self.stale = self.stale_left = 0
        self.old: list[str] = list(self.order)
        #: An order that every reading shows, however long ago it was.
        self.frozen: list[str] | None = None
        self.writes = self.units = self.revision = 0
        self.quota = 10_000
        self.manual, self.check_tags, self.honest = True, True, True
        self.tokens = {"good"}
        self.on_write = lambda count: None
        self.log: list[tuple[str, dict]] = []

    # What the service holds.
    def resource(self, entry: str, order: list[str]) -> dict:
        at = order.index(entry)
        gone = entry in self.gone
        return {
            "id": entry,
            "etag": f"tag-{entry}-{at}",
            "snippet": {
                "playlistId": PLAYLIST,
                "position": at,
                "title": "[Deleted video]" if gone else f"Song {number(entry)}",
                "publishedAt": "2026-01-01T00:00:00Z",
                "resourceId": {"kind": "youtube#video", "videoId": self.video[entry]},
            }
            | (
                {}
                if gone
                else {
                    "videoOwnerChannelTitle": f"Channel {number(entry) % 4}",
                    "videoOwnerChannelId": f"UC{number(entry) % 4}",
                }
            ),
            "contentDetails": {"note": self.notes.get(entry, "")},
            "status": {"privacyStatus": "public"},
        }

    def shown(self) -> list[str]:
        if self.frozen:
            return self.frozen
        if self.stale_left:
            return self.old
        return self.order

    def get(self, path, query):
        answer = self.found(path, query)
        if answer and answer[0] == 200 and not answer[1]["items"]:
            del answer[1]["items"]  # as Google does
        return answer

    def found(self, path, query):
        if self.reads_fail:
            fault = self.reads_fail.pop(0)
            if fault:
                return fault
        if path == "playlistItems" and "id" in query:
            order = self.shown()
            found = [query["id"]] if query["id"] in order else []
            return 200, {"items": [self.resource(e, order) for e in found]}
        if path == "playlistItems":
            start = int(query.get("pageToken", 0))
            order = self.shown()
            visible = [e for e in order if e not in self.unseen]
            rows = visible[start : start + self.page]
            reply = {"items": [self.resource(e, order) for e in rows]}
            if start + self.page < len(visible):
                reply["nextPageToken"] = str(start + self.page)
            elif self.stale_left:
                self.stale_left -= 1
            return 200, reply
        if path == "playlists":
            return 200, {
                "items": [
                    {
                        "id": PLAYLIST,
                        "snippet": {"channelId": "UCme", "title": "Synthetic"},
                        "contentDetails": {"itemCount": len(self.order)},
                    }
                ]
            }
        if path == "channels":
            return 200, {"items": [{"id": "UCme"}]}
        return 404, "notFound"

    def put(self, body, tag):
        self.writes += 1
        self.on_write(self.writes)
        fault = self.faults.get(self.writes)
        if isinstance(fault, tuple):
            return fault
        if fault == "dropped":
            return None
        if not self.manual:
            return 400, "manualSortRequired"
        entry, snippet = body["id"], body["snippet"]
        if entry not in self.order:
            return 404, "playlistItemNotFound"
        if entry in self.gone:
            return 404, "videoNotFound"
        at = self.order.index(entry)
        if tag and (not self.check_tags or tag != f"tag-{entry}-{at}"):
            return 412, "conditionNotMet"
        assert snippet["playlistId"] == PLAYLIST
        assert snippet["resourceId"]["videoId"] == self.video[entry]
        to = snippet.get("position", 0)
        if to >= len(self.order):
            return 400, "invalidPlaylistItemPosition"
        self.old, self.stale_left = list(self.order), self.stale
        moved = [e for e in self.order if e != entry]
        moved.insert(to, entry)
        if self.honest:
            self.order = moved
        self.log.append((entry, {"to": to}))
        return None if fault == "lost" else (200, self.resource(entry, moved))


class Handler(BaseHTTPRequestHandler):
    fake: FakeYouTube

    def log_message(self, *_):
        pass

    def _reply(self, answer):
        if answer is None:
            self.close_connection = True
            self.connection.close()
            return
        status, body = answer
        if status != 200:
            body = {
                "error": {
                    "code": status,
                    "message": f"refused: {body}",
                    "errors": [{"reason": body}],
                }
            }
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self, cost, work):
        fake = self.fake
        if self.headers["Authorization"].removeprefix("Bearer ") not in fake.tokens:
            return self._reply((401, "authError"))
        if fake.units + cost > fake.quota:
            fake.units += 1
            return self._reply((403, "quotaExceeded"))
        fake.units += cost
        return self._reply(work())

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        self._handle(1, lambda: self.fake.get(url.path.strip("/"), query))

    def do_PUT(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self._handle(50, lambda: self.fake.put(body, self.headers.get("If-Match")))


@pytest.fixture()
def youtube():
    """`youtube(count=12)` starts a service and returns it with a client."""
    servers = []

    def start(**options):
        fake = FakeYouTube(**options)
        handler = type("Bound", (Handler,), {"fake": fake})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(
            target=server.serve_forever, args=(0.01,), daemon=True
        )
        thread.start()
        servers.append((server, thread))
        fake.base = f"http://127.0.0.1:{server.server_port}"
        fake.renewed = []

        def token(renew):
            fake.renewed.append(renew)
            return "good"

        fake.api = lambda book=None: Api(
            token,
            book.spend if book else (lambda units, call: None),
            base=fake.base,
            timeout=5,
        )
        return fake

    yield start
    for server, thread in servers:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.fixture(autouse=True)
def nothing_leaves_this_machine(monkeypatch):
    real = socket.getaddrinfo

    def only_here(host, *args, **options):
        assert host in ("127.0.0.1", "localhost"), f"a test asked for {host}"
        return real(host, *args, **options)

    monkeypatch.setattr(socket, "getaddrinfo", only_here)


@pytest.fixture(autouse=True)
def no_disk_waits(monkeypatch):
    monkeypatch.setattr("os.fsync", lambda _fd: None)
