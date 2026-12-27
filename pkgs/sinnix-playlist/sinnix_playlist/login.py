"""The owner's consent for one tool to rearrange a playlist.

The browser flow for desktop applications: a one-time listener on this
machine, a proof key, and a refresh token kept in a private file. The token is
used for this tool only and is never printed or logged.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from sinnix_lib.atomic import atomic_publish

from .youtube import Uncertain

#: The narrowest scope that may change a playlist.
SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
REVOKE = "https://oauth2.googleapis.com/revoke"


class LoginNeeded(Exception):
    pass


def _client(path: Path) -> dict:
    try:
        client = json.loads(Path(path).read_text())["installed"]
        return {k: client[k] for k in ("client_id", "client_secret")}
    except (OSError, ValueError, KeyError, TypeError):
        raise LoginNeeded(
            f"{path} is not a Google OAuth client file of the type Desktop app"
        ) from None


def _post(url: str, fields: dict) -> dict:
    data = urllib.parse.urlencode(fields).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=30) as reply:
            return json.loads(reply.read() or b"{}")
    except urllib.error.HTTPError as error:
        if error.code == 429 or error.code >= 500:
            raise Uncertain(f"Google is not ready to answer ({error.code})") from None
        try:
            reason = str(json.loads(error.read()).get("error", ""))[:60]
        except (ValueError, AttributeError):
            reason = ""
        raise LoginNeeded(
            f"Google refused the login ({error.code} {reason}). Log in again."
            if reason != "invalid_grant"
            else "The saved login has expired or was withdrawn. Log in again. "
            "Google ends logins of projects in testing after seven days."
        ) from None
    except (OSError, http.client.HTTPException, ValueError) as error:
        # The login may be fine. Never quote the request: it carries secrets.
        raise Uncertain(f"no answer from Google: {type(error).__name__}") from None


class Login:
    def __init__(
        self,
        client_file: Path,
        token_file: Path,
        *,
        authorize: str = AUTHORIZE,
        token: str = TOKEN,
        revoke: str = REVOKE,
    ):
        self.client_file, self.token_file = Path(client_file), Path(token_file)
        self.authorize, self.token_url, self.revoke_url = authorize, token, revoke

    @property
    def present(self) -> bool:
        return self.token_file.is_file()

    def _save(self, row: dict) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_publish(
            self.token_file, json.dumps(row).encode(), fsync=True, mode=0o600
        )

    def access(self, renew: bool = False) -> str:
        """A usable access token, renewed when it is old or was refused."""
        if not self.present:
            raise LoginNeeded("There is no YouTube login for this playlist yet.")
        row = json.loads(self.token_file.read_text())
        if renew or row.get("expires_at", 0) < time.time() + 60:
            fresh = _post(
                self.token_url,
                _client(self.client_file)
                | {
                    "grant_type": "refresh_token",
                    "refresh_token": row["refresh_token"],
                },
            )
            row |= {
                "access_token": fresh["access_token"],
                "expires_at": time.time() + fresh.get("expires_in", 0),
            }
            row["refresh_token"] = fresh.get("refresh_token", row["refresh_token"])
            self._save(row)
        return row["access_token"]

    def ask(self, show, wait: float = 300) -> None:
        """Run the consent flow. `show(url)` puts the address before the
        person; nothing is opened from here."""
        client = _client(self.client_file)
        verifier = secrets.token_urlsafe(64)
        state = secrets.token_urlsafe(32)
        answers: list[dict] = []

        class Listener(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                query = dict(
                    urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query)
                )
                ours = secrets.compare_digest(query.get("state", ""), state)
                if ours:
                    answers.append(query)
                text = (
                    "This window can be closed. The rest is in the terminal."
                    if ours
                    else "Not a reply to this login."
                )
                self.send_response(200 if ours else 400)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(text.encode())

        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        with HTTPServer(("127.0.0.1", 0), Listener) as server:
            redirect = f"http://127.0.0.1:{server.server_port}"
            show(
                self.authorize
                + "?"
                + urllib.parse.urlencode(
                    {
                        "client_id": client["client_id"],
                        "redirect_uri": redirect,
                        "response_type": "code",
                        "scope": SCOPE,
                        "code_challenge": challenge.rstrip(b"=").decode(),
                        "code_challenge_method": "S256",
                        "state": state,
                        # Without these a second login brings no lasting token.
                        "access_type": "offline",
                        "prompt": "consent",
                    }
                )
            )
            server.timeout, end = 1, time.monotonic() + wait
            while not answers and time.monotonic() < end:
                server.handle_request()
        if not answers:
            raise LoginNeeded("No reply came from the browser.")
        if "code" not in answers[0]:
            raise LoginNeeded("The login was declined.")
        reply = _post(
            self.token_url,
            client
            | {
                "grant_type": "authorization_code",
                "code": answers[0]["code"],
                "code_verifier": verifier,
                "redirect_uri": redirect,
            },
        )
        if SCOPE not in reply.get("scope", "").split():
            raise LoginNeeded("Permission to change playlists was not given.")
        if not reply.get("refresh_token"):
            raise LoginNeeded("Google gave no lasting login. Log in again.")
        self._save(
            {
                "refresh_token": reply["refresh_token"],
                "access_token": reply["access_token"],
                "expires_at": time.time() + reply.get("expires_in", 0),
            }
        )

    def forget(self, withdraw: bool = False) -> None:
        """Delete the saved login. Withdrawing the consent at Google also
        ends the logins of every other tool in the same Google project."""
        if withdraw and self.present:
            row = json.loads(self.token_file.read_text())
            try:
                # Without an answer the login is kept, to ask again with.
                _post(self.revoke_url, {"token": row["refresh_token"]})
            except LoginNeeded:
                pass  # Google does not know it any more.
        self.token_file.unlink(missing_ok=True)
