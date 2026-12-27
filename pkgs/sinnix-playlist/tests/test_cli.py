"""The commands as a person uses them, against an invented playlist."""

from __future__ import annotations

import json
import time

import pytest
from conftest import PLAYLIST, thumbnail
from rank_core import Store
from sinnix_playlist import cli, inventory, login, reorder
from sinnix_playlist.home import QUESTIONS, Home, playlist_id

ID = PLAYLIST


@pytest.fixture()
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SINNIX_RANK_ROOT", str(tmp_path / "ranking"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(inventory, "_fetch", thumbnail)
    monkeypatch.setattr(inventory, "read_details", lambda videos: iter(()))
    # The waits for a list that is out of date are tested on their own.
    monkeypatch.setitem(reorder.Runner.__init__.__kwdefaults__, "sleep", lambda s: None)

    def command(*args, code=0):
        got = cli.main(list(args))
        out = capsys.readouterr()
        assert got == code, out.out + out.err
        return out.out + out.err

    return command


@pytest.fixture()
def ready(run, youtube, tmp_path, monkeypatch):
    """A playlist that was set up, logged in to and read once."""
    fake = youtube(count=12)
    fake.video["e7"] = fake.video["e2"]
    client = tmp_path / "client.json"
    client.write_text('{"installed": {"client_id": "a", "client_secret": "b"}}')
    run("setup", ID, "--client-file", str(client))
    monkeypatch.setenv("SINNIX_PLAYLIST_API", fake.base)
    home = Home("music")
    home.token_file.parent.mkdir(parents=True)
    token = {"access_token": "good", "refresh_token": "r"}
    home.token_file.write_text(json.dumps(token | {"expires_at": time.time() + 9999}))
    run("refresh")
    return fake, home


def answer(home, count=55, question="replay", folder=None):
    """Later songs are liked more, without exception."""
    store = Store(folder or home.domain(question))
    videos = [r["video"] for r in home.inventory.entries()]
    ids = list(dict.fromkeys(videos))
    pairs = [(a, b) for a in range(len(ids)) for b in range(a + 1, len(ids))]
    for n, (a, b) in enumerate(pairs[:count]):
        # On both sides, or it reads as a habit of picking one side.
        shown = [ids[a], ids[b]] if n % 2 else [ids[b], ids[a]]
        store.record_comparison(shown, winner=ids[b], provenance={"arm": "random"})


@pytest.fixture()
def typed(monkeypatch):
    """What the person types at a terminal."""
    said = []

    def at_terminal(text):
        monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
        monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
        monkeypatch.setattr("builtins.input", lambda q: said.append(q) or text)

    at_terminal.said = said
    return at_terminal


def plan_of(home):
    return home.book.plans()[-1]


def test_an_address_or_an_id_names_the_playlist():
    url = f"https://www.youtube.com/watch?v=aaaaaaaaaaa&list={ID}&index=2"
    assert playlist_id(url) == playlist_id(ID) == ID
    with pytest.raises(ValueError, match="neither"):
        playlist_id("https://example.org/")


def test_nothing_works_before_setup_and_the_message_says_so(run):
    assert "setup" in run("refresh", code=2)


def test_a_refresh_registers_each_video_once_for_every_question(ready, run):
    fake, home = ready
    for question in QUESTIONS:
        items = Store(home.domain(question)).load_items()
        assert len(items) == 11
        item = items[fake.video["e3"]]
        assert item.meta["content_id"] == f"youtube:{item.id}"
        assert item.meta["page"].endswith(item.id)
        said = json.loads((home.domain(question) / "domain.json").read_text())
        assert said["question"] == QUESTIONS[question]
    assert len(home.inventory.entries()) == 12
    before = Store(home.domain("song")).items_path.read_bytes()
    assert "nothing changed" in run("refresh")
    assert Store(home.domain("song")).items_path.read_bytes() == before


def test_a_video_that_left_keeps_its_answers_and_is_set_aside(ready, run):
    fake, home = ready
    answer(home, 5)
    gone = fake.video["e0"]
    fake.order.remove("e0")
    assert "removed: Song 0" in run("refresh")
    items = Store(home.domain("replay")).load_items()
    assert items[gone].meta["set_aside"] is True
    assert len(Store(home.domain("replay")).load_comparisons()) == 5


def test_reading_falls_back_to_the_public_page(ready, run, monkeypatch):
    fake, _ = ready
    fake.tokens = set()

    def refused(*_):
        raise login.LoginNeeded("The saved login has expired.")

    monkeypatch.setattr(login, "_post", refused)
    entries = [{"id": "v" * 11, "title": "T", "channel_id": "C", "channel": "C"}]
    monkeypatch.setattr(
        inventory, "read_page", lambda p: inventory.from_page({"entries": entries})
    )
    said = run("refresh")
    assert "Read without the login" in said and "from the page" in said


def test_no_order_is_proposed_without_enough_answers(ready, run):
    fake, home = ready
    answer(home, 29)
    assert "29 of at least 30" in run("orders")
    assert "no order to propose" in (home.path / "preview.html").read_text()
    assert "29 of at least 30" in run("plan", "strict", code=2)
    assert not home.book.plans() and fake.writes == 0


def test_answers_to_one_question_are_not_used_for_another(ready, run):
    _, home = ready
    answer(home, question="song")
    assert "0 of at least 30" in run("orders")
    assert "strict" in run("orders", "--question", "song")


def test_any_criterion_orders_the_playlist_by_its_own_answers_only(ready, run):
    fake, home = ready
    words = "How original the story is"
    answer(home)
    said = run("orders", "--criterion", words)
    assert f'0 of at least 30 answers to "{words}"' in said
    assert "How original" not in run("status")
    # Looking has made nothing, and no other wording has the answers.
    assert not home.criteria.path.exists()
    answer(home, folder=home.criteria.prepare(words))
    assert "strict" in run("orders", "--criterion", words)
    page = (home.path / "preview.html").read_text()
    assert (
        json.loads(page.split("const DATA = ")[1].split(";\n")[0])["question"] == words
    )
    assert "0 of at least 30" in run("orders", "--criterion", words.lower())
    assert "0 of at least 30" in run("orders", "--question", "visuals")
    assert f'"{words}": 55 answers' in run("status")
    assert f'strict order by "{words}"' in run("plan", "strict", "--criterion", words)
    assert fake.writes == 0
    # A video that is added later is there as well.
    fake.order.append("e99")
    fake.video["e99"] = "video000099"
    run("refresh")
    assert "video000099" in Store(home.criteria.folder(words)).load_items()


def test_always_picking_one_side_moves_nothing(ready, run):
    _, home = ready
    store = Store(home.domain("replay"))
    ids = list(dict.fromkeys(r["video"] for r in home.inventory.entries()))
    for a in range(len(ids)):
        for b in range(a + 1, len(ids)):
            store.record_comparison([ids[a], ids[b]], winner=ids[b])
    said = json.loads(run("orders", "--json"))["orders"]
    tiers = next(o for o in said if o["order"] == "tiers")
    assert tiers["tiers"] == 1


def test_looking_changes_nothing_on_youtube(ready, run):
    fake, home = ready
    answer(home)
    order = list(fake.order)
    said = run("orders")
    assert all(kind in said for kind in ("strict", "tiers", "variety", "novelty"))
    said = run("plan", "strict")
    assert "Nothing has been sent" in said
    run("show", plan_of(home), "--all")
    run("status")
    assert (fake.order, fake.writes) == (order, 0)


def test_apply_needs_a_terminal_and_the_exact_words(ready, run, typed):
    fake, home = ready
    answer(home)
    run("plan", "strict")
    assert "in a terminal" in run("apply", plan_of(home), code=2)
    for wrong in ("y", "", "move 1"):
        typed(wrong)
        assert "Nothing was sent" in run("apply", plan_of(home), code=1)
    assert fake.writes == 0


def test_plan_apply_and_back_again(ready, run, typed):
    fake, home = ready
    answer(home)
    before = list(fake.order)
    run("plan", "strict")
    plan = plan_of(home)
    count = len(home.book.load(plan).moves)
    typed(f"move {count}")
    assert "Done, and checked" in run("apply", plan)
    assert fake.writes == count and fake.order != before
    assert sorted(fake.order) == sorted(before)
    # The liked ones are first; the second copy of a video is last.
    assert fake.order[0] == "e11" and fake.order[-1] == "e7"
    assert fake.notes == {"e3": "keep me"}
    time.sleep(1.1)  # plans are named by the second
    run("rollback", plan)
    back = plan_of(home)
    assert home.book.load(back).undoes == plan
    typed(f"move {len(home.book.load(back).moves)}")
    run("apply", back)
    assert fake.order == before
    # The first plan's journal says all done, but the playlist does not.
    typed("move 0")
    assert "Nothing was sent" in run("apply", plan, code=1)
    assert f"{count} moves" in typed.said[-1] and fake.order == before
    typed(f"move {count}")
    run("apply", plan)
    assert fake.order[0] == "e11"
    assert "in this order already" in run("apply", plan)


def test_an_interrupted_run_says_how_to_go_on_and_does(ready, run, typed):
    fake, home = ready
    answer(home)
    run("plan", "strict")
    plan = plan_of(home)
    count = len(home.book.load(plan).moves)
    fake.quota = fake.units + 200
    typed(f"move {count}")
    said = run("apply", plan, code=3)
    assert "daily quota" in said and f"apply {plan}" in said
    left = count - home.book.done(plan)
    assert 0 < left < count
    fake.quota = 10_000
    typed(f"move {left}")
    assert "Done, and checked" in run("apply", plan)


def test_a_playlist_changed_meanwhile_is_left_alone(ready, run, typed):
    fake, home = ready
    answer(home)
    run("plan", "strict")
    plan = plan_of(home)
    fake.order.append(fake.order.pop(0))
    order = list(fake.order)
    typed(f"move {len(home.book.load(plan).moves)}")
    said = run("apply", plan, code=3)
    assert "changed by something else" in said and "Continue with" not in said
    assert fake.order == order and fake.writes == 0


def test_someone_elses_playlist_is_not_touched(ready, run, typed, monkeypatch):
    fake, home = ready
    answer(home)
    run("plan", "strict")
    monkeypatch.setattr(cli.Api, "my_channels", lambda self: ["UCother"])
    typed(f"move {len(home.book.load(plan_of(home)).moves)}")
    assert "does not own" in run("apply", plan_of(home), code=2)
    assert fake.writes == 0


def test_no_command_prints_a_token(ready, run):
    _, home = ready
    answer(home)
    said = run("status") + run("plan", "strict") + run("show", plan_of(home))
    assert "good" not in said and '"r"' not in said


def test_the_home_is_private(ready):
    _, home = ready
    assert oct(home.path.stat().st_mode)[-3:] == "700"
    assert oct(home.config_file.stat().st_mode)[-3:] == "600"


def test_setup_can_add_one_thing_later(ready, run, tmp_path):
    _, home = ready
    before = home.config
    run("setup", "--library", str(tmp_path))
    assert home.config == before | {"library": [str(tmp_path)]}


def test_the_runner_gets_every_input_and_both_sides_of_each_prompt(
    ready, run, tmp_path
):
    _, home = ready
    run("vectors", "--jobs", str(tmp_path / "jobs.json"))
    jobs = json.loads((tmp_path / "jobs.json").read_text())
    slots = [j["slot"] for j in jobs.values()]
    assert slots.count("text") == slots.count("image") == 11
    asked = {j["text"] for j in jobs.values() if j["slot"] == "query"}
    assert {"fast music", "slow music", "a bright picture"} <= asked


def test_another_playlist_does_not_take_over_a_name(ready, run):
    assert "another playlist" in run("setup", "PLanotherone", code=2)
