"""Consent against an invented Google. No real address is ever opened."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from sinnix_playlist.login import SCOPE, Login, LoginNeeded
from sinnix_playlist.youtube import Uncertain


class FakeGoogle:
    def __init__(self):
        self.scope, self.refuse, self.posts = SCOPE, None, []
        self.challenge = self.redirect = None
        self.gone: list[str] = []
        self.status = 400

    def post(self, path, form):
        self.posts.append(form)
        if self.refuse:
            return self.status, {"error": self.refuse}
        if path == "/revoke":
            self.gone.append(form["token"])
            return 200, {}
        if form["grant_type"] == "authorization_code":
            proof = hashlib.sha256(form["code_verifier"].encode()).digest()
            sent = base64.urlsafe_b64encode(proof).rstrip(b"=").decode()
            if sent != self.challenge or form["redirect_uri"] != self.redirect:
                return 400, {"error": "invalid_grant"}
            return 200, {
                "access_token": "first",
                "refresh_token": "lasting",
                "expires_in": 3600,
                "scope": self.scope,
            }
        return 200, {"access_token": "renewed", "expires_in": 3600}


def test_no_answer_from_google_is_not_taken_for_a_lost_login(google, capsys):
    google.login._save({"refresh_token": "hush-too"})
    google.login.token_url = "http://127.0.0.1:9/token"
    with pytest.raises(Uncertain, match="no answer from Google") as failed:
        google.login.access()
    assert "hush" not in str(failed.value)
    assert google.login.present


@pytest.fixture()
def google(tmp_path):
    fake = FakeGoogle()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            size = int(self.headers["Content-Length"])
            form = dict(urllib.parse.parse_qsl(self.rfile.read(size).decode()))
            status, body = fake.post(self.path, form)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    client = tmp_path / "client.json"
    client.write_text(
        json.dumps({"installed": {"client_id": "me", "client_secret": "hush"}})
    )
    fake.login = Login(
        client,
        tmp_path / "state" / "token.json",
        authorize=f"{base}/auth",
        token=f"{base}/token",
        revoke=f"{base}/revoke",
    )
    yield fake
    server.shutdown()
    thread.join(timeout=5)
    server.server_close()


def browser(fake, answer, **changed):
    """A person who follows the address and answers the question there."""

    def show(url):
        asked = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        fake.challenge, fake.redirect = asked["code_challenge"], asked["redirect_uri"]
        fake.asked = asked
        back = urllib.parse.urlencode({"state": asked["state"]} | answer | changed)

        def reply():
            try:
                urllib.request.urlopen(f"{asked['redirect_uri']}/?{back}").read()
            except urllib.error.HTTPError:
                pass

        threading.Thread(target=reply, daemon=True).start()

    return show


def test_consent_gives_a_private_lasting_login(google):
    google.login.ask(browser(google, {"code": "one-time"}))
    assert google.asked["scope"] == SCOPE
    assert google.asked["redirect_uri"].startswith("http://127.0.0.1:")
    assert google.login.access() == "first"
    assert oct(google.login.token_file.stat().st_mode)[-3:] == "600"
    assert "hush" not in google.login.token_file.read_text()


def test_an_old_or_refused_token_is_renewed(google):
    google.login.ask(browser(google, {"code": "one-time"}))
    assert google.login.access(renew=True) == "renewed"
    row = json.loads(google.login.token_file.read_text())
    assert row["refresh_token"] == "lasting"
    google.login.token_file.write_text(json.dumps(row | {"expires_at": 0}))
    assert google.login.access() == "renewed"


def test_an_answer_to_another_login_is_not_taken(google):
    with pytest.raises(LoginNeeded, match="No reply"):
        google.login.ask(browser(google, {"code": "x"}, state="forged"), wait=1.5)
    assert not google.login.present and not google.posts


def test_no_is_an_answer(google):
    with pytest.raises(LoginNeeded, match="declined"):
        google.login.ask(browser(google, {"error": "access_denied"}))
    assert not google.login.present


def test_less_permission_than_needed_is_not_kept(google):
    google.scope = "https://www.googleapis.com/auth/youtube.readonly"
    with pytest.raises(LoginNeeded, match="was not given"):
        google.login.ask(browser(google, {"code": "one-time"}))
    assert not google.login.present


def test_a_withdrawn_login_is_explained_without_secrets(google):
    google.login.ask(browser(google, {"code": "one-time"}))
    google.refuse = "invalid_grant"
    with pytest.raises(LoginNeeded, match="expired or was withdrawn") as error:
        google.login.access(renew=True)
    assert not {"lasting", "hush", "first"} & set(str(error.value).split())


def test_logging_out_leaves_other_tools_alone_unless_asked(google):
    google.login.ask(browser(google, {"code": "one-time"}))
    google.login.forget()
    assert not google.login.present and not google.gone
    google.login.ask(browser(google, {"code": "one-time"}))
    google.login.forget(withdraw=True)
    assert google.gone == ["lasting"] and not google.login.present


def test_a_login_is_kept_until_google_has_withdrawn_it(google):
    google.login.ask(browser(google, {"code": "one-time"}))
    revoke, google.login.revoke_url = google.login.revoke_url, "http://127.0.0.1:9/"
    with pytest.raises(Uncertain):
        google.login.forget(withdraw=True)
    assert google.login.present
    google.login.revoke_url, google.refuse = revoke, "invalid_token"
    google.login.forget(withdraw=True)
    assert not google.login.present
    # A damaged file can still be deleted, also without the client file.
    google.login.token_file.write_text("{")
    google.login.client_file = google.login.client_file / "missing"
    google.login.forget()
    assert not google.login.present


def test_a_busy_google_is_not_a_refusal(google):
    google.login._save({"refresh_token": "hush-too"})
    google.refuse, google.status = "unavailable", 503
    with pytest.raises(Uncertain, match="503"):
        google.login.access()


def test_a_web_client_file_is_refused(google):
    google.login.client_file.write_text('{"web": {"client_id": "x"}}')
    with pytest.raises(LoginNeeded, match="Desktop app"):
        google.login.ask(lambda url: pytest.fail("nothing to show"))
