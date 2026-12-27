"""Design questions as controlled variants. Every answer here is made up by a
simulated person with a known preference and lives in a temporary directory."""

from __future__ import annotations

import json
import random
import shutil
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import pytest
from rank_core import Comparison, Store, portable, readings
from sinnix_rank_learn import decide, freeze, scenario, workbench

QUESTION = "Which notice would you rather get at night?"


def told(**more) -> dict:
    """A scenario about the wording of a notice, made by one command."""
    return {
        "question": QUESTION,
        "context": "A backup failed and will be tried again in the morning.",
        "because": "It is what other notices look like.",
        "dimensions": [
            {
                "name": "first",
                "what": "what comes first",
                "levels": {"fact": "what happened", "action": "what to do"},
            },
            {"name": "detail", "levels": ["none", "short", "full"]},
            {
                "name": "log",
                "levels": ["tail", "link"],
                "within": {"detail": ["full"]},
            },
            {"name": "sign", "levels": ["plain", "marked"]},
        ],
        "default": {"first": "fact", "detail": "short", "log": "tail", "sign": "plain"},
        "variant": {"command": ["printf", "%s", "{levels}"]},
        "use": "notices --set {levels}",
    } | more


def keep(root, name="notices", **more):
    source = root / f"{name}.json"
    source.write_text(json.dumps(told(**more)))
    scenario.keep(root / name, source)
    return root / name


# -- the file ---------------------------------------------------------------
@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"question": " "}, "needs its question"),
        ({"default": {"first": "fact"}}, "the default has no detail"),
        ({"pinned": {"detail": "huge"}}, "detail has no level 'huge'"),
        ({"variant": {}}, "one of `address`, `command` or `files`"),
        ({"variant": {"command": ["printf", "{tone}"]}}, "names no dimension: tone"),
        ({"excluded": [{"first": "fact"}]}, "the default, with what is pinned"),
        ({"dimension": []}, "unknown key: dimension"),
        (
            {"pinned": {"first": "fact", "detail": "short", "sign": "plain"}},
            "nothing is left to compare",
        ),
    ],
)
def test_a_wrong_scenario_is_refused_with_what_to_correct(change, says):
    with pytest.raises(ValueError, match=says):
        scenario.parse(told(**change))


def test_a_dimension_applies_only_where_it_says():
    combinations = scenario.parse(told()).combinations()

    # Two first, two signs, and full detail in two forms beside two without.
    assert len(combinations) == 2 * 2 * 4
    assert all(("log" in c) == (c["detail"] == "full") for c in combinations)


def test_pinned_levels_never_vary_and_excluded_ones_are_never_shown():
    design = scenario.parse(
        told(
            pinned={"sign": "marked"},
            excluded=[{"first": "action", "detail": ["none", "short"]}],
        )
    )
    log, rng = [], random.Random(3)
    shown = []
    for n in range(12):
        belief = decide.Belief(
            design, decide.read(design, log, {}), design.combinations()
        )
        question = belief.next(rng)
        if "stop" in question:
            break
        shown += question["set"]
        log.append(answered(n, question["set"], n % 2))

    assert shown
    assert {c["sign"] for c in shown} == {"marked"}
    assert not [c for c in shown if c["first"] == "action" and c["detail"] != "full"]


def test_two_variants_differ_in_one_dimension_where_the_scenario_allows_it():
    design = scenario.parse(told())
    belief = decide.Belief(design, [], design.combinations())

    pairs = belief.contrasts()
    assert pairs
    assert {len(scenario.varied(design, a, b)) for a, b in pairs} == {1}

    # Action first exists only with full detail: detail has to go along, and
    # nothing else.
    bound = scenario.parse(
        told(excluded=[{"first": "action", "detail": ["none", "short"]}])
    )
    belief = decide.Belief(bound, [], bound.combinations())
    pairs = [
        scenario.varied(bound, a, b)
        for a, b in belief.contrasts()
        if a["first"] != b["first"]
    ]
    assert pairs == [["first"]] or pairs == [["first", "detail"]]


# -- the choice ---------------------------------------------------------------
def answered(n, pair, winner, question=QUESTION, **more) -> Comparison:
    ids = [f"{scenario.named(c)}-{i}" for i, c in enumerate(pair)]
    return Comparison(
        f"answer-{n}",
        f"2026-01-01T00:{n:02d}:00Z",
        more.pop("kind", "pair"),
        ids,
        None if winner is None else ids[winner],
        provenance={"question": question},
        shown=[
            {"id": i, "meta": {"features": dict(c)}}
            for i, c in zip(ids, pair, strict=True)
        ],
        **more,
    )


def believe(design, log):
    return decide.Belief(design, decide.read(design, log, {}), design.combinations())


def with_first(level, **more):
    return {"first": level, "detail": "short", "sign": "plain"} | more


def test_without_answers_the_default_stands_with_its_reason():
    result = believe(scenario.parse(told()), []).result()

    assert result["is_default"]
    assert result["choice"] == with_first("fact")
    assert result["because"] == "It is what other notices look like."
    assert {d["standing"] for d in result["dimensions"]} == {
        "not asked",
        "does not apply",
    }
    assert result["use"] == "notices --set first=fact&detail=short&sign=plain"


def test_answers_move_the_choice_also_to_a_combination_nobody_saw():
    log = [
        answered(0, [with_first("fact"), with_first("action")], 1),
        answered(1, [with_first("fact"), with_first("fact", sign="marked")], 1),
    ]
    result = believe(scenario.parse(told()), log).result()

    assert result["choice"] == with_first("action", sign="marked")
    assert result["seen_whole"] is False
    first = result["dimensions"][0]
    assert first["answers"] == ["answer-0"]
    assert "action was picked in 1 of 1" in first["told"]


def test_a_tie_closes_the_question_and_keeps_the_default():
    design = scenario.parse(told())
    pair = [with_first("action"), with_first("fact")]
    belief = believe(design, [answered(0, pair, None)])

    assert belief.choice["first"] == "fact"
    assert belief.result()["dimensions"][0]["standing"] == "no difference"
    assert not [
        1 for a, b in belief.contrasts() if scenario.varied(design, a, b) == ["first"]
    ]


@pytest.mark.parametrize("kind", ["skip", "neither"])
def test_a_skip_and_neither_prefer_nothing_but_are_not_asked_again(kind):
    design = scenario.parse(told())
    pair = [with_first("action"), with_first("fact")]
    belief = believe(design, [answered(0, pair, None, kind=kind)])

    assert belief.choice == with_first("fact")
    assert belief.result()["answers_not_used"] == {kind: 1}
    assert frozenset(frozenset(c.items()) for c in pair) not in {
        frozenset(frozenset(c.items()) for c in found) for found in belief.contrasts()
    }


@pytest.mark.parametrize(
    ("question", "why"), [("Which is shorter?", "other wording"), (None, "no wording")]
)
def test_answers_to_other_words_are_told_and_not_counted(question, why):
    pair = [with_first("fact"), with_first("action")]
    result = believe(
        scenario.parse(told()), [answered(0, pair, 1, question=question)]
    ).result()

    assert result["is_default"]
    assert result["answers_not_used"] == {why: 1}


def test_a_dimension_other_choices_reuse_is_asked_first():
    dims = told()["dimensions"]
    dims[3] = dims[3] | {"reuse": 3}
    design = scenario.parse(told(dimensions=dims))

    assert believe(design, []).next(random.Random(0))["about"] == ["sign"]


def test_a_dimension_that_costs_more_attention_is_asked_later():
    dims = told()["dimensions"]
    dims[0] = dims[0] | {"seconds": 300}
    design = scenario.parse(told(dimensions=dims))
    pairs = [
        scenario.varied(design, *believe(design, []).next(random.Random(n))["set"])
        for n in range(5)
    ]
    assert ["first"] not in pairs


class Person:
    """Somebody whose worth of every level is known, and who errs like people."""

    def __init__(self, design, seed, size, tie=0.0):
        self.rng, self.tie = np.random.default_rng(seed), tie
        self.levels = {
            (d.name, x): size * self.rng.normal() / np.sqrt(2)
            for d in design.dimensions.values()
            for x in d.levels
        }

    def worth(self, levels):
        return sum(self.levels[item] for item in levels.items())

    def picks(self, a, b):
        gap = self.worth(a) - self.worth(b)
        if abs(gap) < self.tie:
            return None
        return 0 if self.rng.random() < 1 / (1 + np.exp(-gap)) else 1


def sitting(design, person, seed, most, chosen=True):
    """(what the choice misses after each answer, questions asked)."""
    rng, log, missed = random.Random(seed), [], []
    best = max(map(person.worth, design.combinations()))
    while True:
        belief = believe(design, log)
        missed.append(best - person.worth(belief.choice))
        question = belief.next(rng) if chosen else {"set": belief._elsewhere(rng)}
        if len(log) == most or not question.get("set"):
            break
        log.append(answered(len(log), question["set"], person.picks(*question["set"])))
    return missed + missed[-1:] * (most + 1 - len(missed)), len(log)


@pytest.fixture(scope="module")
def six():
    """Six dimensions, 144 combinations."""
    sizes = {"a": 3, "b": 3, "c": 2, "d": 2, "e": 2, "f": 2}
    return scenario.parse(
        {
            "question": QUESTION,
            "dimensions": [
                {"name": name, "levels": [f"{name}{i}" for i in range(n)]}
                for name, n in sizes.items()
            ],
            "default": {name: f"{name}0" for name in sizes},
            "variant": {"command": ["true"]},
        }
    )


def test_chosen_questions_need_fewer_answers_than_random_ones(six):
    people = range(40)
    ours, theirs = (
        np.mean(
            [sitting(six, Person(six, n, 2.5), n, 12, chosen)[0] for n in people], 0
        )
        for chosen in (True, False)
    )
    # Eight chosen questions leave less to gain than twelve random ones.
    assert ours[8] < theirs[12]
    assert ours[12] < 0.25 * ours[0]


def test_asking_stops_by_itself_also_when_nothing_is_preferred(six):
    asked = {
        name: np.median(
            [sitting(six, Person(six, n, size, tie), n, 40)[1] for n in range(20)]
        )
        for name, size, tie in (
            ("clear", 2.5, 0),
            ("guesses", 0, 0),
            ("says so", 0, 0.1),
        )
    }
    # 144 combinations; one question per two levels of a dimension is ten.
    assert asked["clear"] <= 18
    assert asked["guesses"] <= 18
    assert asked["says so"] <= 10


# -- the page and the log -------------------------------------------------------
@pytest.fixture()
def bench(tmp_path):
    server, state = workbench.build_server("notices", keep(tmp_path), seed=1)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()

    def call(path, body=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}{path}",
            data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=10) as reply:
            return json.loads(reply.read())

    call.port, call.state, call.dir = server.server_port, state, tmp_path / "notices"
    yield call
    server.shutdown()
    server.server_close()


def lines(call):
    return [
        json.loads(line)
        for line in (call.dir / "comparisons.jsonl").read_text().splitlines()
    ]


def test_an_answer_keeps_the_words_the_order_the_context_and_the_content(bench):
    asked = bench("/state")["ask"]
    after = bench(
        "/answer",
        {
            "id": "one",
            "kind": "pair",
            "set": asked["set"],
            "winner": asked["set"][1],
            "said": "I can act on it",
            "took_ms": 4000,
            "presentation": {"shown": "in turn"},
        },
    )
    (row,) = lines(bench)

    assert row["set"] == asked["set"]
    assert (row["winner"], row["said"]) == (asked["set"][1], "I can act on it")
    origin = row["provenance"]
    assert origin["question"] == QUESTION
    assert origin["context"] == told()["context"]
    assert origin["arm"] == "decide"
    assert origin["presentation"] == {"shown": "in turn"}
    for shown in row["shown"]:
        digest = shown["content"].removeprefix("sha256:")
        kept = (bench.dir / "variants" / f"{digest}.txt").read_text()
        levels = shown["meta"]["features"].items()
        assert sorted(kept.split("&")) == sorted(f"{k}={v}" for k, v in levels)
    assert after["asked"] == 1
    assert after["ask"]["set"] != asked["set"]


def test_each_kind_of_reply_is_stored_apart_and_can_be_undone(bench):
    def reply(kind, **more):
        asked = bench("/state")["ask"]
        return bench("/answer", {"kind": kind, "set": asked["set"]} | more)

    reply("skip")
    reply("neither")
    reply("remark", said="both are long")
    last = bench("/state")["ask"]["set"]
    after = reply("pair")
    assert [r["kind"] for r in lines(bench)] == ["skip", "neither", "remark", "pair"]
    assert lines(bench)[-1]["winner"] is None
    assert after["result"]["answers_used"] == 1

    undone = bench("/undo", {})
    assert undone["ask"]["set"] == last
    assert undone["result"]["answers_used"] == 0
    assert bench("/redo", {})["result"]["answers_used"] == 1
    # Nothing is rewritten: an undo and its undo are lines of their own.
    assert len(lines(bench)) == 6


def test_a_repeated_request_adds_nothing(bench):
    body = {"id": "one", "kind": "skip", "set": bench("/state")["ask"]["set"]}
    bench("/answer", body)
    bench("/answer", body)
    assert len(lines(bench)) == 1


def test_a_vote_for_something_that_was_not_shown_is_refused(bench):
    asked = bench("/state")["ask"]["set"]
    for body in (
        {"kind": "pair", "set": asked, "winner": "other"},
        {"kind": "pair", "set": [asked[0], asked[0]]},
        {"kind": "best", "set": asked},
    ):
        with pytest.raises(urllib.error.HTTPError) as refused:
            bench("/answer", body)
        assert refused.value.code == 400
    assert not (bench.dir / "comparisons.jsonl").exists()


def test_a_person_can_keep_a_level_and_build_a_combination(bench):
    kept = bench("/pin", {"dimension": "sign", "level": "marked"})
    assert kept["result"]["choice"]["sign"] == "marked"
    assert scenario.load(bench.dir).pinned == {"sign": "marked"}

    wanted = {"first": "action", "detail": "full", "log": "link", "sign": "marked"}
    look = bench("/look", {"levels": wanted})["look"]
    assert look["text"] == "first=action&detail=full&log=link&sign=marked"
    asked = bench("/look", {"levels": wanted, "against": True})["ask"]
    assert look["id"] in asked["set"]
    bench("/answer", {"kind": "pair", "set": asked["set"], "winner": look["id"]})
    assert lines(bench)[-1]["provenance"]["arm"] == "chosen by the person"

    with pytest.raises(urllib.error.HTTPError):
        bench("/look", {"levels": wanted | {"sign": "plain"}})


def test_a_sitting_ends_and_goes_on_when_the_person_wants_to(tmp_path):
    state = workbench.Workbench("notices", keep(tmp_path, sitting=2), seed=1)
    for _ in range(2):
        state.answer({"kind": "skip", "set": state.question["set"]})
    assert state.state()["stop"] == "sitting"
    assert state.go_on()["ask"]


def test_an_interpretation_is_marked_when_its_answer_is_undone(bench):
    asked = bench("/state")["ask"]["set"]
    bench("/answer", {"id": "one", "kind": "pair", "set": asked, "winner": asked[0]})
    store = Store(bench.dir)
    reading = readings.add(store, ["one"], "a model", "short is liked", "detail")
    assert bench("/state")["readings"][0]["rests_on_undone"] == []

    bench("/undo", {"id": "one"})
    assert bench("/state")["readings"][0]["rests_on_undone"] == ["one"]
    readings.withdraw(store, reading)
    assert bench("/state")["readings"] == []


def test_the_same_report_comes_from_the_log_alone_and_from_an_export(bench, tmp_path):
    for winner in (0, 1, 1):
        asked = bench("/state")["ask"]["set"]
        bench("/answer", {"kind": "pair", "set": asked, "winner": asked[winner]})

    def report(folder):
        design = scenario.load(folder)
        items = Store(folder).load_items()
        found = decide.read(design, Store(folder).load_comparisons(), items)
        return decide.Belief(design, found, design.combinations()).result()

    before = report(bench.dir)
    assert before["answers_used"] == 3

    whole = tmp_path / "whole"
    portable.merge(
        Store(whole), json.loads(json.dumps(list(portable.lines(Store(bench.dir)))))
    )
    assert report(whole) == before

    # Items, variants and settings are gone; so is anything derived.
    alone = tmp_path / "alone"
    alone.mkdir()
    shutil.copy(bench.dir / "comparisons.jsonl", alone)
    bare = report(alone)
    assert bare["answers_used"] == 3
    counts = {
        d["name"]: {x["name"]: x["picked"] for x in d["levels"] if x["shown"]}
        for d in before["dimensions"]
    }
    for d in bare["dimensions"]:
        assert {x["name"]: x["picked"] for x in d["levels"] if x["shown"]} == (
            counts[d["name"]]
        )


def test_an_imported_scenario_can_be_read_but_runs_nothing(bench, tmp_path):
    ran = tmp_path / "ran"
    folder = keep(
        tmp_path,
        "first",
        variant={"command": ["sh", "-c", f"touch {ran}; echo {{levels}}"]},
    )
    state = workbench.Workbench("first", folder, seed=1)
    asked = state.question["set"]
    state.answer({"kind": "pair", "set": asked, "winner": asked[0]})
    ran.unlink()

    second = tmp_path / "second"
    portable.merge(Store(second), list(portable.lines(Store(folder))))
    # What it says is the same, and so are the answers.
    there = workbench.Workbench("second", second).state()
    assert there["stop"] == "imported"
    assert there["result"]["answers_used"] == 1
    with pytest.raises(scenario.NotAllowed, match="was imported"):
        scenario.Variants(second).get(scenario.load(second), with_first("fact"))
    assert not ran.exists()

    # Whoever makes it here allows it, and only as it was read.
    scenario.keep(second, tmp_path / "first.json")
    assert workbench.Workbench("second", second).question.get("set")
    assert ran.exists()
    ran.unlink()
    row = json.loads((second / scenario.FILE).read_text())
    row["variant"]["command"][2] += "; true"
    (second / scenario.FILE).write_text(json.dumps(row))
    assert not scenario.Variants(second).may_make()


def test_combinations_without_a_file_are_not_shown(tmp_path):
    for name in ("fact-short", "fact-none", "action-short"):
        (tmp_path / f"{name}.txt").write_text(name)
    files = {"files": "{first}-{detail}.txt"}
    folder = keep(tmp_path, variant=files, pinned={"sign": "plain"})
    shown = scenario.load(folder).combinations()

    assert [(c["first"], c["detail"]) for c in shown] == [
        ("fact", "none"),
        ("fact", "short"),
        ("action", "short"),
    ]
    (tmp_path / "fact-short.txt").unlink()
    with pytest.raises(ValueError, match="no file for the default"):
        keep(tmp_path, variant=files)


def test_a_changed_variant_is_a_new_one_and_old_answers_keep_theirs(tmp_path):
    folder = keep(tmp_path)
    design, variants = scenario.load(folder), scenario.Variants(folder)
    old = variants.get(design, with_first("fact"))
    keep(tmp_path, variant={"command": ["printf", "%s", "New: {levels}"]})
    design = scenario.load(folder)
    new = variants.get(design, with_first("fact"), again=True)

    assert old.id != new.id
    assert variants.path(old.id).read_text() == "first=fact&detail=short&sign=plain"
    assert variants.made(with_first("fact")).id == new.id


def test_other_words_need_another_domain(tmp_path):
    folder = keep(tmp_path)
    state = workbench.Workbench("notices", folder)
    state.answer({"kind": "skip", "set": state.question["set"]})
    with pytest.raises(ValueError, match="other words"):
        keep(tmp_path, question="Which is shorter?")


def test_another_criterion_has_its_own_answers_about_the_same_variants(tmp_path):
    from sinnix_rank_learn.criteria import Place

    folder = keep(tmp_path)
    first = workbench.Workbench("notices", folder, seed=1)
    first.answer({"kind": "skip", "set": first.question["set"]})
    asked = Place.beside("notices", folder).prepare("Which is calmer?")
    other = workbench.Workbench("calmer", asked, seed=1)
    other.answer({"kind": "pair", "set": other.question["set"]})

    assert other.state()["result"]["question"] == "Which is calmer?"
    assert len(Store(folder).load_comparisons()) == 1
    assert len(Store(asked).load_comparisons()) == 1
    assert not (asked / "variants").exists()


# -- keeping a page as it was -----------------------------------------------------
@pytest.fixture()
def site():
    files = {
        "/page": (
            "text/html; charset=utf-8",
            '<!doctype html><link rel="stylesheet" href="/look.css">'
            '<link rel="icon" href="/icon.png"><p class="a">Śnieg &amp; ice</p>'
            '<img alt="x" src="/dot.png" srcset="/dot2.png 2x">'
            '<img src="http://elsewhere.invalid/spy.png">'
            '<script type="module" src="/own.js"></script>'
            '<script type="module" src="/more.js"></script>',
        ),
        "/look.css": ("text/css", '@import "base.css"; .a{background:url(dot.png)}'),
        "/base.css": ("text/css", ".b{color:red}"),
        "/dot.png": ("image/png", "PNG"),
        "/own.js": ("text/javascript", 'document.title = "</script>";'),
        "/more.js": ("text/javascript", 'import x from "./own.js";'),
    }

    class Site(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            kind, text = files.get(self.path.partition("?")[0], (None, ""))
            self.send_response(200 if kind else 404)
            self.send_header("Content-Type", kind or "text/plain")
            self.end_headers()
            self.wfile.write(text.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_a_kept_page_needs_nothing_from_its_server(site):
    body, kind, notes = freeze.page_from(site + "/page")
    page = body.decode()

    assert kind == "text/html"
    assert "Śnieg &amp; ice" in page
    assert ".b{color:red}" in page
    assert page.count("data:image/png;base64,UE5H") == 2
    assert 'document.title = "<\\/script>";' in page
    assert site not in page
    assert "srcset" not in page
    assert "/icon.png" not in page
    assert "elsewhere.invalid" not in page
    assert [n.partition(":")[0] for n in notes] == [
        "left out, from another server",
        "left out, it loads other scripts",
    ]


def test_an_address_makes_a_variant_and_is_its_reference(site, tmp_path):
    folder = keep(tmp_path, variant={"address": site + "/page?{levels}"})
    variants = scenario.Variants(folder)
    item = variants.get(scenario.load(folder), with_first("fact"))

    assert item.meta["refs"] == [f"{site}/page?first=fact&detail=short&sign=plain"]
    assert variants.path(item.id).suffix == ".html"
