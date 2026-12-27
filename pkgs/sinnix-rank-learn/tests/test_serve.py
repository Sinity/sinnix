"""`serve` drives the comparison loop over HTTP against the real store.

Every assertion goes through a running server on a loopback port, because the
surface being tested is the request handling: the routes are what the page
calls, and an in-process call to `Session` would prove nothing about them.
"""

from __future__ import annotations

import json
import pathlib
import struct
import threading
import urllib.error
import urllib.parse
import urllib.request
import zlib

import pytest
from rank_core import Item, Store
from rank_core.store import append_log
from sinnix_rank_learn import serve


# ── fixture images: synthetic PNGs, generated here, never repository content ──
def png(width=8, height=8, rgb=(200, 40, 40)):
    def chunk(tag, payload):
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


@pytest.fixture()
def image_domain(tmp_path):
    """A four-item image roster, each item's file written by this test."""
    store = Store(tmp_path / "ranking" / "wallpaper")
    stash = tmp_path / "stash"
    stash.mkdir()
    items = []
    for index, name in enumerate(("alpha", "beta", "gamma", "delta")):
        path = stash / f"{name}.png"
        path.write_bytes(png(rgb=(40 * index, 200 - 40 * index, 90)))
        items.append(Item(id=name, label=f"{name} 8x8", meta={"image": str(path)}))
    store.add_items(items)
    return store


class Client:
    def __init__(self, base):
        self.base = base

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as response:
            return response.status, response.headers, response.read()

    def json_get(self, path):
        return json.loads(self.get(path)[2])

    def post(self, path, payload):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read())


@pytest.fixture()
def serving(image_domain):
    server, state = serve.build_server("wallpaper", image_domain.domain_dir, seed=7)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield Client(f"http://127.0.0.1:{server.server_port}"), state
    finally:
        server.shutdown()
        thread.join(timeout=10)
        server.server_close()


def raw_records(domain):
    if not domain.comparisons_path.exists():
        return []
    return [
        json.loads(line)
        for line in domain.comparisons_path.read_text().splitlines()
        if line.strip()
    ]


def judgments(domain):
    return [r for r in raw_records(domain) if "delete" not in r]


def test_a_judgment_lands_in_the_store_in_the_domains_own_record_shape(
    serving, image_domain
):
    client, _state = serving
    pair = client.json_get("/next")["pair"]

    client.post(
        "/answer",
        {
            "id": "j1",
            "set": [pair["a"]["id"], pair["b"]["id"]],
            "winner": pair["a"]["id"],
        },
    )

    records = judgments(image_domain)
    assert len(records) == 1
    assert records[0]["kind"] == "pair"
    assert records[0]["set"] == [pair["a"]["id"], pair["b"]["id"]]
    assert records[0]["winner"] == pair["a"]["id"]
    assert records[0]["id"] == "j1"
    assert records[0]["context"].startswith("serve")
    # The store, read back the way every other surface reads it.
    assert len(image_domain.load_comparisons()) == 1


def test_a_resubmitted_judgment_is_appended_once_even_after_it_was_undone(
    serving, image_domain
):
    """Dedup is against every id the log has ever carried, tombstones included.
    Asking `load_comparisons` instead re-appends an undone judgment on every
    retry -- the shape that put 3,045 copies of one record in the live
    wallpaper log."""
    client, _state = serving
    pair = client.json_get("/next")["pair"]
    body = {
        "id": "j1",
        "set": [pair["a"]["id"], pair["b"]["id"]],
        "winner": pair["a"]["id"],
    }

    client.post("/answer", body)
    client.post("/answer", body)
    client.post("/undo", {})
    for _ in range(3):
        client.post("/answer", body)

    assert [r["id"] for r in judgments(image_domain)] == ["j1"]
    assert image_domain.load_comparisons() == []


def test_a_judgment_another_writer_already_appended_is_not_appended_again(
    serving, image_domain
):
    """`sinnix-rank record` can append to the same log while this loop runs,
    so the id set the dedup asks must be re-read from the log rather than
    frozen when the server started."""
    client, _state = serving
    append_log(
        image_domain.comparisons_path,
        {
            "id": "drained-1",
            "kind": "pair",
            "set": ["alpha", "beta"],
            "winner": "alpha",
            "context": "hub",
        },
    )

    client.post(
        "/answer", {"id": "drained-1", "set": ["alpha", "beta"], "winner": "beta"}
    )

    records = judgments(image_domain)
    assert [r["id"] for r in records] == ["drained-1"]
    assert records[0]["winner"] == "alpha"


def test_undo_tombstones_rather_than_rewriting_the_log(serving, image_domain):
    client, _state = serving
    pair = client.json_get("/next")["pair"]
    client.post(
        "/answer",
        {
            "id": "j1",
            "set": [pair["a"]["id"], pair["b"]["id"]],
            "winner": pair["b"]["id"],
        },
    )

    payload = client.post("/undo", {})

    assert [r["id"] for r in judgments(image_domain)] == ["j1"]
    assert [r["delete"] for r in raw_records(image_domain) if "delete" in r] == ["j1"]
    assert payload["status"]["comparisons"] == 0


def test_an_already_judged_pair_is_not_asked_again_while_fresh_ones_remain(
    serving, image_domain
):
    client, _state = serving
    asked = []
    for index in range(5):
        pair = client.json_get("/next")["pair"]
        key = frozenset((pair["a"]["id"], pair["b"]["id"]))
        assert key not in asked, f"pair {sorted(key)} asked twice"
        asked.append(key)
        client.post(
            "/answer",
            {
                "id": f"j{index}",
                "set": [pair["a"]["id"], pair["b"]["id"]],
                "winner": pair["a"]["id"],
            },
        )


def test_a_skip_is_recorded_as_no_judgment_and_asks_something_else(
    serving, image_domain
):
    client, _state = serving
    pair = client.json_get("/next")["pair"]
    shown = [pair["a"]["id"], pair["b"]["id"]]
    payload = client.post("/skip", {"id": "s1", "set": shown})
    assert {payload["pair"]["a"]["id"], payload["pair"]["b"]["id"]} != set(shown)
    (record,) = judgments(image_domain)
    assert (record["kind"], record["winner"], record["set"]) == ("skip", None, shown)
    assert payload["status"]["comparisons"] == 0
    assert client.post("/undo", {})["pair"]["a"]["id"] == shown[0]


def test_a_domain_whose_pairs_are_all_asked_goes_on_answering(serving, image_domain):
    client, _state = serving
    for index in range(9):  # four items make six pairs
        pair = client.json_get("/next")["pair"]
        shown = [pair["a"]["id"], pair["b"]["id"]]
        client.post("/answer", {"id": f"j{index}", "set": shown, "winner": shown[0]})
    assert len(image_domain.load_comparisons()) == 9


def test_an_answer_carries_why_it_was_asked_and_not_to_the_page(serving, image_domain):
    client, state = serving
    payload = client.json_get("/next")
    assert "arm" not in json.dumps(payload)
    pair = payload["pair"]
    asked = state.queue[0]["arm"]
    client.post(
        "/answer",
        {
            "id": "j1",
            "set": [pair["a"]["id"], pair["b"]["id"]],
            "winner": pair["a"]["id"],
            "took_ms": 900,
        },
    )
    origin = judgments(image_domain)[0]["provenance"]
    assert (origin["arm"], origin["surface"], origin["took_ms"]) == (
        asked,
        "serve",
        900,
    )
    assert origin["question"] == "Which do you prefer?"


def test_undo_brings_the_question_back_and_redo_restores_the_answer(
    serving, image_domain
):
    client, _state = serving
    pair = client.json_get("/next")["pair"]
    shown = [pair["a"]["id"], pair["b"]["id"]]
    client.post("/answer", {"id": "j1", "set": shown, "winner": shown[1]})
    again = client.post("/undo", {})
    assert [again["pair"]["a"]["id"], again["pair"]["b"]["id"]] == shown
    assert again["status"]["can_redo"] is True
    after = client.post("/redo", {})
    assert after["status"]["comparisons"] == 1 and after["status"]["can_undo"] is True
    assert {after["pair"]["a"]["id"], after["pair"]["b"]["id"]} != set(shown)
    assert [c.winner for c in image_domain.load_comparisons()] == [shown[1]]


def test_a_picture_whose_file_is_gone_is_not_asked_about(image_domain):
    pathlib.Path(image_domain.load_items()["alpha"].meta["image"]).unlink()
    session = serve.Session("wallpaper", image_domain.domain_dir, seed=1)
    for _ in range(6):
        cards = session.next_payload()["pair"]
        shown = [cards["a"]["id"], cards["b"]["id"]]
        assert "alpha" not in shown
        session.answer(None, shown, shown[0])
    found = session.discover()["groups"]
    assert all(card["id"] != "alpha" for group in found.values() for card in group)


def test_the_reply_does_not_wait_for_learning(serving, monkeypatch):
    client, state = serving
    learn, release = state.learn, threading.Event()

    def slow():
        release.wait(10)
        learn()

    monkeypatch.setattr(state, "learn", slow)
    pair = client.json_get("/next")["pair"]
    shown = [pair["a"]["id"], pair["b"]["id"]]
    reply = client.post("/answer", {"id": "j1", "set": shown, "winner": shown[0]})
    assert reply["status"]["comparisons"] == 1
    assert {reply["pair"]["a"]["id"], reply["pair"]["b"]["id"]} != set(shown)
    release.set()
    client.json_get("/next")
    assert [c.id for c in state.asker.data] == ["j1"]


def test_answers_do_not_wait_while_the_inputs_are_weighed(image_domain, monkeypatch):
    session = serve.Session("wallpaper", image_domain.domain_dir, seed=1)
    before, release = session.strengths, threading.Event()
    fit = serve.Study.fit

    def slow(study, strengths=None):
        if strengths is None:
            assert release.wait(20)
        return fit(study, strengths)

    monkeypatch.setattr(serve.Study, "fit", slow)
    for n in range(14):
        cards = session.next_payload()["pair"]
        shown = sorted([cards["a"]["id"], cards["b"]["id"]])
        session.answer(f"j{n}", shown, shown[0])
    session.catch_up()
    # All answers count already, with the strengths from before.
    assert session.weighing.is_alive() and session.strengths == before
    assert len(session.asker.data) == 14
    release.set()
    session.weighing.join(20)
    # That one knew the first answer only; the next one knows all of them.
    session.catch_up()
    session.weighing.join(20)
    assert session.weighed_at == 14 and session.strengths != before
    # The next sitting starts from there and has nothing to wait for.
    release.clear()
    again = serve.Session("wallpaper", image_domain.domain_dir, seed=2)
    assert again.strengths == session.strengths
    assert again.weighed_at == session.weighed_at


def test_answers_go_on_while_a_report_is_made(image_domain, monkeypatch):
    session = serve.Session("wallpaper", image_domain.domain_dir, seed=1)
    begun, release, made = threading.Event(), threading.Event(), []
    report = serve.Study.report

    def slow(study):
        begun.set()
        assert release.wait(20)
        return report(study)

    monkeypatch.setattr(serve.Study, "report", slow)
    asking = threading.Thread(target=lambda: made.append(session.findings()))
    asking.start()
    assert begun.wait(20)
    cards = session.next_payload()["pair"]
    shown = [cards["a"]["id"], cards["b"]["id"]]
    assert session.answer("j1", shown, shown[0])["status"]["comparisons"] == 1
    assert not made
    release.set()
    asking.join(20)
    assert made[0]["sections"]


def test_inputs_that_come_after_the_answers_are_weighed_at_the_next_opening(world):
    made = world(families=15)
    vectors = made.dir / "derived" / "vectors"
    vectors.rename(aside := made.dir / "vectors of later")
    for _ in range(40):
        pair = [f"i{k}" for k in made.rng.choice(45, 2, replace=False)]
        made.store.record_comparison(pair, winner=made.answer(*pair))

    def opened():
        session = serve.Session("test", made.dir, seed=1)
        first, weighing = session.strengths, session.weighing
        if weighing:
            weighing.join(20)
        return first, bool(weighing), session.strengths

    before, _, _ = opened()
    assert not any("qwen" in name for name in before)
    assert opened() == (before, False, before)
    # The vectors arrive, and nobody has answered anything since.
    aside.rename(vectors)
    first, weighed, after = opened()
    assert first == before and weighed
    assert any("qwen" in name for name in after)
    assert opened() == (after, False, after)
    # A model that lacks some of the items is not used, so its share goes too.
    rows = next(vectors.glob("*/rows.ndjson"))
    rows.write_text("\n".join(rows.read_text().splitlines()[5:]))
    assert not any("qwen" in name for name in opened()[0])


@pytest.mark.parametrize(
    "text", ["{", "[]", '{"strengths": {"an input that is gone": 1.0}, "choices": 3}']
)
def test_remembered_strengths_that_do_not_fit_are_ignored(image_domain, text):
    kept = image_domain.domain_dir / "derived" / "strengths.json"
    kept.parent.mkdir(exist_ok=True)
    kept.write_text(text)
    session = serve.Session("wallpaper", image_domain.domain_dir, seed=1)
    assert "an input that is gone" not in session.strengths
    assert json.loads(kept.read_text())["choices"] == 0


def test_an_item_can_be_put_up_next(serving):
    client, _state = serving
    payload = client.post("/ask", {"id": "gamma"})
    assert "gamma" in (payload["pair"]["a"]["id"], payload["pair"]["b"]["id"])
    with pytest.raises(urllib.error.HTTPError):
        client.post("/ask", {"id": "nobody"})


def test_discover_and_findings_admit_how_little_is_known(serving, image_domain):
    client, _state = serving
    found = client.json_get("/discover")
    assert found["personal"] is False and found["groups"]["likely"] == []
    sections = client.json_get("/findings")["sections"]
    kinds = {s["kind"] for s in sections}
    assert kinds == {"observed", "computed", "hypothesis"}
    text = json.dumps(sections)
    assert "Nothing yet. 0 of at least 30 answers are in." in text
    assert judgments(image_domain) == []


def test_status_counts_only_what_was_answered(serving):
    client, _state = serving
    status = client.json_get("/status")
    assert (status["items"], status["comparisons"], status["judged_items"]) == (4, 0, 0)


def test_images_come_from_the_roster_and_nothing_else(serving, image_domain, tmp_path):
    client, _state = serving
    secret = tmp_path / "secret.png"
    secret.write_bytes(png(rgb=(1, 2, 3)))

    status, headers, body = client.get("/image/alpha")
    assert status == 200
    assert headers["Content-Type"] == "image/png"
    assert body == (tmp_path / "stash" / "alpha.png").read_bytes()

    for path in ("/image/nosuchitem", f"/image/{secret}", "/image/../../etc/passwd"):
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            client.get(path)
        assert excinfo.value.code == 404


def test_the_page_is_served_and_names_its_domain(serving):
    client, _state = serving
    status, headers, body = client.get("/")
    assert status == 200
    assert headers["Content-Type"].startswith("text/html")
    page = body.decode()
    assert '"domain": "wallpaper"' in page
    assert "__CONFIG_JSON__" not in page
    assert "/answer" in page and "arrowleft" in page


def test_a_malformed_judgment_is_refused_and_writes_nothing(serving, image_domain):
    client, _state = serving
    for body in (
        {"id": "x", "set": ["alpha", "alpha"], "winner": "alpha"},
        {"id": "x", "set": ["alpha", "not-an-item"], "winner": "alpha"},
        {"id": "x", "set": ["alpha", "beta"], "winner": "not-in-the-pair"},
    ):
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            client.post("/answer", body)
        assert excinfo.value.code == 400
    assert judgments(image_domain) == []


def test_a_second_run_resumes_from_the_log(serving, image_domain):
    client, _state = serving
    pair = client.json_get("/next")["pair"]
    client.post(
        "/answer",
        {
            "id": "j1",
            "set": [pair["a"]["id"], pair["b"]["id"]],
            "winner": pair["a"]["id"],
        },
    )

    resumed = serve.Session("wallpaper", image_domain.domain_dir, seed=1)

    assert resumed.status()["comparisons"] == 1
    assert "j1" in resumed.refresh()
    assert resumed.recorded == []
    fresh = resumed.next_payload()["pair"]
    assert frozenset((fresh["a"]["id"], fresh["b"]["id"])) != frozenset(
        (pair["a"]["id"], pair["b"]["id"])
    )


def test_quit_reports_the_final_state_and_writes_no_fit(serving, image_domain):
    """The log is the only state; a fit is made again on every read."""
    client, _state = serving
    client.post("/answer", {"id": "j1", "set": ["alpha", "beta"], "winner": "alpha"})

    payload = client.post("/quit", {})

    assert payload["done"] is True
    assert payload["status"]["this_sitting"] == 1
    written = {p.name for p in image_domain.domain_dir.iterdir()}
    assert {"comparisons.jsonl", "items.jsonl"} <= written
    assert not [name for name in written if name.endswith(".json")]


def test_a_tie_is_recorded_as_a_pair_without_a_winner(serving, image_domain):
    client, _state = serving
    client.post("/answer", {"id": "t1", "set": ["alpha", "beta"], "winner": None})

    [comparison] = image_domain.load_comparisons()
    assert comparison.kind == "pair" and comparison.winner is None


@pytest.mark.parametrize(
    "framing, raw",
    [
        ([("Content-Length", "2"), ("Content-Length", "3")], b"{}"),
        ([("Content-Length", "2"), ("Transfer-Encoding", "chunked")], b"{}"),
        ([("Content-Length", "-1")], b"{}"),
        ([("Content-Length", "3")], b"{}"),
        ([("Content-Length", "1")], b"2"),
    ],
)
def test_bad_framing_or_nonobject_cannot_undo(framing, raw):
    import io
    from email.message import Message

    handler = object.__new__(serve.Handler)
    handler.headers = Message()
    handler.headers["Host"] = "127.0.0.1:8080"
    handler.headers["Content-Type"] = "application/json"
    handler.server = type(
        "Server",
        (),
        {"server_address": ("127.0.0.1", 8080), "configured_host": "127.0.0.1"},
    )()
    for key, value in framing:
        handler.headers[key] = value
    handler.rfile = io.BytesIO(raw)
    handler.path = "/undo"

    class State:
        def undo(self):
            raise AssertionError("invalid request reached a domain mutation")

    handler.session_state = State()
    responses = []
    handler._json = lambda body, code=200: responses.append(code)
    handler.do_POST()
    assert responses == [400]


def test_empty_request_preserves_undo_protocol():
    import io
    from email.message import Message

    handler = object.__new__(serve.Handler)
    handler.headers = Message()
    handler.headers["Host"] = "127.0.0.1:8080"
    handler.server = type(
        "Server",
        (),
        {"server_address": ("127.0.0.1", 8080), "configured_host": "127.0.0.1"},
    )()
    handler.rfile = io.BytesIO()
    handler.path = "/undo"
    calls = []

    class State:
        def undo(self):
            calls.append("undo")
            return {"ok": True}

        def catch_up(self):
            calls.append("learn")

    handler.session_state = State()
    handler._json = lambda body, code=200: None
    handler.do_POST()
    assert calls == ["undo", "learn"]


@pytest.mark.parametrize(
    "headers, code",
    [
        ({"Origin": "https://example.invalid"}, 403),
        ({"Origin": "null"}, 403),
        ({"Sec-Fetch-Site": "cross-site"}, 403),
        ({"Sec-Fetch-Site": "same-site"}, 403),
        ({"Host": "rebound.example.invalid:8080"}, 403),
        ({"Host": "@{authority}"}, 403),
        ({"Origin": "http://@{authority}"}, 403),
        ({"Origin": "http://127.0.0.1:0"}, 403),
        ({"Content-Type": "text/plain"}, 415),
    ],
)
def test_forged_browser_post_cannot_append(serving, image_domain, headers, code):
    client, _state = serving
    authority = urllib.parse.urlsplit(client.base).netloc
    headers = {key: value.format(authority=authority) for key, value in headers.items()}
    request = urllib.request.Request(
        client.base + "/answer",
        data=json.dumps(
            {"id": "forged", "set": ["alpha", "beta"], "winner": "alpha"}
        ).encode(),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(request, timeout=10)
    assert error.value.code == code
    assert raw_records(image_domain) == []


def test_same_origin_page_can_append(serving, image_domain):
    client, _state = serving
    request = urllib.request.Request(
        client.base + "/answer",
        data=json.dumps(
            {"id": "same-origin", "set": ["alpha", "beta"], "winner": "alpha"}
        ).encode(),
        headers={
            "Content-Type": "application/json",
            "Origin": client.base,
            "Sec-Fetch-Site": "same-origin",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        assert response.status == 200
    assert len(judgments(image_domain)) == 1


def test_rebinding_host_cannot_read_images(serving):
    client, _state = serving
    request = urllib.request.Request(
        client.base + "/image/alpha", headers={"Host": "rebound.example.invalid"}
    )
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(request, timeout=10)
    assert error.value.code == 403


def test_duplicate_host_is_refused(serving):
    import http.client

    client, _state = serving
    endpoint = urllib.parse.urlsplit(client.base)
    connection = http.client.HTTPConnection(
        endpoint.hostname, endpoint.port, timeout=10
    )
    try:
        connection.putrequest("GET", "/status", skip_host=True)
        connection.putheader("Host", endpoint.netloc)
        connection.putheader("Host", "rebound.example.invalid")
        connection.endheaders()
        response = connection.getresponse()
        assert response.status == 403
        response.read()
    finally:
        connection.close()


def test_explicit_listen_hostname_remains_an_allowed_authority(image_domain):
    server, _state = serve.build_server("wallpaper", image_domain.domain_dir)
    # Model the declared hostname resolving to this listener, without using
    # external DNS or changing the machine's hosts file.
    server.configured_host = "ranking.example.invalid"
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        authority = f"ranking.example.invalid:{server.server_port}"
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/status",
            headers={
                "Host": authority,
                "Origin": "http://" + authority,
                "Sec-Fetch-Site": "same-origin",
            },
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            assert response.status == 200
    finally:
        server.shutdown()
        thread.join(timeout=10)
        server.server_close()
