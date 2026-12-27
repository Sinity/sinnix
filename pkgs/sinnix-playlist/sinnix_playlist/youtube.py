"""The few YouTube Data API calls a playlist needs, with their quota cost.

A write whose outcome is not known raises `Uncertain`: the caller has to read
the playlist before it sends anything again.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

API = "https://youtube.googleapis.com/youtube/v3"
#: Units per call, and the default units a project gets per day (Pacific time).
READ, WRITE, DAILY = 1, 50, 10_000
PAGE = 50


#: The titles YouTube gives entries whose video cannot be seen any more.
GONE = {
    "[Private video]": "private",
    "[Deleted video]": "deleted",
    "Private video": "private",
    "Deleted video": "deleted",
}


class ApiError(Exception):
    """The service refused the request. Nothing was changed."""

    def __init__(self, status: int, reason: str, message: str, wait: float = 0):
        super().__init__(f"{message} ({status} {reason})")
        self.status, self.reason, self.wait = status, reason, wait


class Uncertain(Exception):
    """A request was sent and no usable answer came back."""


@dataclass(frozen=True)
class Listed:
    """One playlist entry as the API shows it."""

    id: str
    position: int
    video: str
    title: str
    etag: str
    note: str = ""
    channel: str | None = None
    channel_id: str | None = None
    added: str | None = None
    published: str | None = None
    privacy: str | None = None

    @property
    def state(self) -> str:
        gone = GONE.get(self.title) if self.channel_id is None else None
        return gone or "ok"


def _listed(raw: dict) -> Listed:
    snippet, details = raw["snippet"], raw.get("contentDetails", {})
    return Listed(
        id=raw["id"],
        position=snippet["position"],
        video=snippet["resourceId"]["videoId"],
        title=snippet.get("title", ""),
        etag=raw.get("etag", ""),
        note=details.get("note", ""),
        channel=snippet.get("videoOwnerChannelTitle"),
        channel_id=snippet.get("videoOwnerChannelId"),
        added=snippet.get("publishedAt"),
        published=details.get("videoPublishedAt"),
        privacy=raw.get("status", {}).get("privacyStatus"),
    )


class Api:
    """`token(renew)` gives an access token; `spent(units, call)` keeps count."""

    def __init__(
        self,
        token: Callable[[bool], str],
        spent: Callable[[int, str], None] = lambda units, call: None,
        base: str = API,
        timeout: float = 30,
    ):
        self.token, self.spent, self.base, self.timeout = token, spent, base, timeout

    def _send(self, method, path, params, body, headers, renew=False) -> dict:
        request = urllib.request.Request(
            f"{self.base}/{path}?{urllib.parse.urlencode(params)}",
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Authorization": f"Bearer {self.token(renew)}",
                "Accept": "application/json",
            }
            | ({"Content-Type": "application/json"} if body is not None else {})
            | headers,
            method=method,
        )
        # Counted before the reply: a lost reply and a refusal cost units too.
        self.spent(READ if method == "GET" else WRITE, f"{method} {path}")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as reply:
                return json.loads(reply.read())
        except urllib.error.HTTPError as error:
            refused = _refusal(error)
            if refused.status == 401 and not renew:
                return self._send(method, path, params, body, headers, renew=True)
            if refused.status >= 500:
                raise Uncertain(str(refused)) from None
            raise refused from None
        except (OSError, http.client.HTTPException, ValueError) as error:
            # Never quote the request: it carries the token.
            raise Uncertain(f"no answer from YouTube: {type(error).__name__}") from None

    def _get(self, path, **params) -> dict:
        return self._send("GET", path, params, None, {})

    def playlist(self, playlist: str) -> dict | None:
        rows = _items(
            self._get("playlists", part="snippet,contentDetails,status", id=playlist)
        )
        return rows[0] if rows else None

    def count(self, playlist: str) -> int | None:
        """How many entries it has, for one unit."""
        rows = _items(self._get("playlists", part="contentDetails", id=playlist))
        return rows[0]["contentDetails"]["itemCount"] if rows else None

    def my_channels(self) -> list[str]:
        return [r["id"] for r in _items(self._get("channels", part="id", mine="true"))]

    def entries(self, playlist: str) -> list[Listed]:
        """One pass over all pages, in playlist order."""
        rows, page = [], {}
        while True:
            reply = self._get(
                "playlistItems",
                part="id,snippet,contentDetails,status",
                playlistId=playlist,
                maxResults=PAGE,
                **page,
            )
            rows += [_listed(raw) for raw in _items(reply)]
            if not reply.get("nextPageToken"):
                return sorted(rows, key=lambda row: row.position)
            page = {"pageToken": reply["nextPageToken"]}

    def entry(self, entry: str) -> Listed | None:
        try:
            rows = _items(self._get("playlistItems", part="id,snippet", id=entry))
        except ApiError as error:
            if error.status != 404:
                raise
            rows = []
        return _listed(rows[0]) if rows else None

    def videos(self, ids: list[str]) -> list[dict]:
        out = []
        for start in range(0, len(ids), PAGE):
            out += _items(
                self._get(
                    "videos",
                    part="snippet,contentDetails,statistics,status",
                    id=",".join(ids[start : start + PAGE]),
                )
            )
        return out

    def move(
        self, playlist: str, entry: str, video: str, to: int, etag: str = ""
    ) -> Listed:
        """Put one entry at a position. Only `snippet` is sent, so a note on
        the entry, which lives in another part, is left alone."""
        body = {
            "id": entry,
            "snippet": {
                "playlistId": playlist,
                "resourceId": {"kind": "youtube#video", "videoId": video},
                "position": to,
            },
        }
        reply = self._send(
            "PUT",
            "playlistItems",
            {"part": "snippet"},
            body,
            {"If-Match": etag} if etag else {},
        )
        try:
            return _listed(reply)
        except (KeyError, TypeError):
            raise Uncertain("YouTube's answer to a move was incomplete") from None


def _items(reply: dict) -> list[dict]:
    """Google leaves an empty list out of an answer."""
    return reply.get("items") or []


def _refusal(error: urllib.error.HTTPError) -> ApiError:
    try:
        body = json.loads(error.read())["error"]
        reason = (body.get("errors") or [{}])[0].get("reason") or body.get("status", "")
        message = body.get("message", "")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        reason, message = "", ""
    wait = error.headers.get("Retry-After", "") if error.headers else ""
    return ApiError(
        error.code,
        reason or "unknown",
        message or "YouTube refused the request",
        float(wait) if wait.isdigit() else 0,
    )
