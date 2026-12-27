"""Questions that nobody declared before, in words of their own."""

from __future__ import annotations

import json
import threading
import urllib.error

import pytest
from rank_core import Item, Store
from sinnix_rank_learn import cli, criteria, serve
from test_serve import Client, image_domain  # noqa: F401

WORDS = "Originality of the idea"


@pytest.fixture()
def opened(image_domain):  # noqa: F811
    """Starts the page as often as asked, as after closing it."""
    running = []

    def start(domain_dir=image_domain.domain_dir, domain="wallpaper"):
        server, _ = serve.build_server(domain, domain_dir, seed=3)
        thread = threading.Thread(
            target=server.serve_forever, args=(0.01,), daemon=True
        )
        thread.start()
        running.append((server, thread))
        return Client(f"http://127.0.0.1:{server.server_port}")

    yield start
    for server, thread in running:
        server.shutdown()
        thread.join(timeout=10)
        server.server_close()


def config(client, path="/"):
    page = client.get(path)[2].decode()
    return json.JSONDecoder().raw_decode(page.split("const CONFIG = ", 1)[1])[0]


def test_a_criterion_is_asked_in_its_own_words_and_kept_apart(opened, image_domain):  # noqa: F811
    client = opened()
    href = client.post("/criterion", {"wording": f"  {WORDS} "})["href"]
    base = href.rstrip("/")
    seen = client.json_get(base + "/next")
    assert seen["status"]["question"] == WORDS
    assert seen["lead"] == "Which has more of it?"
    shown = [card["id"] for card in seen["cards"]]
    client.post(base + "/answer", {"id": "c1", "set": shown, "winner": shown[1]})
    again = [c["id"] for c in client.json_get(base + "/next")["cards"]]
    client.post(base + "/answer", {"id": "c2", "set": again, "winner": None})
    third = [c["id"] for c in client.json_get(base + "/next")["cards"]]
    body = {"id": "c3", "set": third, "which": [third[0]]}
    assert client.post(base + "/unknown", body)["status"]["not_known"] == 1

    log = Store(
        criteria.Place.beside("wallpaper", image_domain.domain_dir).folder(WORDS)
    )
    won, tie, unknown = log.load_comparisons()
    assert (won.winner, tie.winner, unknown.kind) == (shown[1], None, "unknown")
    for row in (won, tie, unknown):
        assert row.provenance["question"] == WORDS
        assert row.provenance["lead"] == "Which has more of it?"
    # What was on the screen is in the answer itself.
    raw = json.loads(log.comparisons_path.read_text().splitlines()[0])
    assert [item["id"] for item in raw["shown"]] == shown
    # The domain itself has learned nothing from this.
    assert not image_domain.comparisons_path.exists()
    assert client.json_get("/status")["comparisons"] == 0
    assert client.json_get("/next")["lead"] == ""


def test_what_was_asked_before_is_offered_again_and_a_look_is_not(opened):
    client = opened()
    href = client.post("/criterion", {"wording": WORDS})["href"]
    client.post("/criterion", {"wording": "Something nobody answered"})
    pair = [c["id"] for c in client.json_get(href + "next")["cards"]]
    client.post(href + "answer", {"id": "c1", "set": pair, "winner": pair[0]})

    later = opened()
    offered = config(later)["questions"]
    assert [q["name"] for q in offered] == ["wallpaper", WORDS]
    assert offered[1]["href"] == href and offered[0]["here"]
    page = config(later, href)
    assert page["criterion"] and [q.get("here") for q in page["questions"]] == [
        None,
        True,
    ]
    assert later.json_get(href + "status")["comparisons"] == 1


def test_other_words_are_another_criterion(image_domain):  # noqa: F811
    place = criteria.Place.beside("wallpaper", image_domain.domain_dir)
    names = {
        place.folder(w).name
        for w in (WORDS, WORDS.lower(), WORDS + "?", "Oryginalność", "独創性", "…")
    }
    assert len(names) == 6 and all(criteria.FOLDER.fullmatch(n) for n in names)
    assert not place.path.exists()
    folder = place.prepare("Oryginalność pomysłu")
    assert serve.question_for(folder) == "Oryginalność pomysłu"
    assert place.prepare("Oryginalność pomysłu") == folder


@pytest.mark.parametrize("wording", [None, "", "  ", "two\nlines", "x" * 301])
def test_what_is_not_a_criterion_is_refused(opened, wording):
    client = opened()
    with pytest.raises(urllib.error.HTTPError) as refused:
        client.post("/criterion", {"wording": wording})
    assert refused.value.code == 400 and b"criterion" in refused.value.read()


def test_a_criterion_follows_the_items_of_its_domain(opened, image_domain, tmp_path):  # noqa: F811
    place = criteria.Place.beside("wallpaper", image_domain.domain_dir)
    folder = place.prepare(WORDS)
    picture = next(iter(image_domain.load_items().values())).meta["image"]
    image_domain.add_items([Item("late", "Late", {"image": picture})])
    assert "late" in Store(folder).load_items()
    # Asked from the page of a criterion, the next one is beside it, not in it.
    client = opened(folder, place.name(folder))
    client.post("/criterion", {"wording": "Calm"})
    assert place.folder("Calm").is_dir() and not (folder / "asked").exists()
    # These words are what the page is about already.
    assert client.post("/criterion", {"wording": WORDS})["href"] == "/"


def test_an_address_opens_no_other_folder(opened, image_domain):  # noqa: F811
    client = opened()
    (image_domain.domain_dir / "asked").mkdir()
    for path in ("/asked/", "/../", "/nothing-00000000/"):
        with pytest.raises(urllib.error.HTTPError) as refused:
            client.get(path)
        assert refused.value.code == 404


def run(monkeypatch, root, *args):
    import argparse

    called = []
    monkeypatch.setattr(serve, "run", lambda *a, **k: called.append((a, k)) or 0)
    parser = argparse.ArgumentParser()
    cli.add_commands(parser.add_subparsers(dest="command"))
    return cli.dispatch(parser.parse_args(args), lambda name: root / name), called


def test_the_command_line_asks_by_any_words(image_domain, monkeypatch, capsys):  # noqa: F811
    root = image_domain.domain_dir.parent
    code, called = run(monkeypatch, root, "serve", "wallpaper", "--criterion", WORDS)
    (domain, folder, *_), options = called[0]
    assert code == 0 and domain == f"wallpaper/asked/{folder.name}"
    assert serve.question_for(folder) == WORDS
    assert options["also"] == {"wallpaper": ("wallpaper", image_domain.domain_dir)}
    # The domain keeps its own question, and an empty one is not a criterion.
    assert serve.question_for(image_domain.domain_dir) != WORDS
    code, called = run(monkeypatch, root, "serve", "wallpaper", "--criterion", "")
    assert code == 2 and not called and "needs words" in capsys.readouterr().err


def test_a_question_with_answers_is_not_reworded(image_domain, monkeypatch, capsys):  # noqa: F811
    root = image_domain.domain_dir.parent
    asked = ("serve", "wallpaper", "--question")
    assert run(monkeypatch, root, *asked, "Which one for a small screen?")[0] == 0
    a, b = list(image_domain.load_items())[:2]
    image_domain.record_comparison([a, b], winner=a)
    code, called = run(monkeypatch, root, *asked, "Which is calmer?")
    assert code == 2 and not called and "--criterion" in capsys.readouterr().err
    assert serve.question_for(image_domain.domain_dir).endswith("small screen?")
    assert run(monkeypatch, root, *asked, "Which one for a small screen?")[0] == 0
