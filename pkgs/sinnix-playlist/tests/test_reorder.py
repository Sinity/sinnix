"""The runner against a service that loses replies, lags, refuses and is
changed by others. Each test looks at what the service holds afterwards."""

from __future__ import annotations

import random

import pytest
from conftest import PLAYLIST
from sinnix_lib.lock import flock
from sinnix_playlist import reorder
from sinnix_playlist.reorder import Book, Runner, Stopped
from sinnix_playlist.youtube import Uncertain


@pytest.fixture()
def book(tmp_path):
    return Book(tmp_path / "reorders")


def shuffled(fake, seed=1):
    return random.Random(seed).sample(fake.order, len(fake.order))


def plan_for(fake, book, wanted, **options):
    rows = reorder.read(fake.api(book), PLAYLIST, lambda _s: None)
    plan = reorder.make(PLAYLIST, rows, wanted, "test", **options)
    book.save(plan)
    return book.load(plan.id)


def go(fake, book, plan, **options):
    waited = []
    runner = Runner(plan, fake.api(book), book, sleep=waited.append, **options)
    runner.run()
    return waited


def last(book, plan):
    return book.events(plan.id)[-1]


def test_the_whole_order_arrives_with_one_write_per_planned_move(youtube, book):
    fake = youtube(count=12)
    wanted = shuffled(fake)
    plan = plan_for(fake, book, wanted)

    go(fake, book, plan)

    assert fake.order == wanted
    assert fake.writes == len(plan.moves)
    assert fake.notes == {"e3": "keep me"}
    assert last(book, plan)["event"] == "finished"


def test_two_entries_of_the_same_video_stay_two_entries(youtube, book):
    fake = youtube(count=8, videos={"e2": "same", "e6": "same"})
    wanted = ["e6", "e0", "e1", "e3", "e4", "e5", "e7", "e2"]
    go(fake, book, plan_for(fake, book, wanted))
    assert fake.order == wanted
    assert [fake.video[e] for e in fake.order].count("same") == 2


def test_running_a_finished_plan_again_writes_nothing(youtube, book):
    fake = youtube()
    plan = plan_for(fake, book, shuffled(fake))
    go(fake, book, plan)
    writes = fake.writes
    go(fake, book, plan)
    assert fake.writes == writes


def test_a_lost_reply_is_settled_by_reading_and_not_sent_twice(youtube, book):
    fake = youtube()
    wanted = shuffled(fake)
    plan = plan_for(fake, book, wanted)
    fake.faults = {2: "lost", 4: "dropped"}
    go(fake, book, plan)
    assert fake.order == wanted
    # The lost one had landed; only the dropped one is sent again.
    assert fake.writes == len(plan.moves) + 1


@pytest.mark.parametrize(
    "fault",
    [(503, "backendError"), (403, "rateLimitExceeded"), (409, "conflict")],
)
def test_passing_refusals_are_waited_out(youtube, book, fault):
    fake = youtube()
    wanted = shuffled(fake)
    plan = plan_for(fake, book, wanted)
    fake.faults = {1: fault, 2: fault, 5: fault}
    waited = go(fake, book, plan)
    assert fake.order == wanted
    assert max(waited) >= 4


def test_a_service_that_keeps_failing_ends_the_run_in_a_known_state(youtube, book):
    fake = youtube()
    wanted = shuffled(fake)
    plan = plan_for(fake, book, wanted)
    fake.faults = dict.fromkeys(range(3, 50), (503, "backendError"))
    with pytest.raises(Stopped) as stopped:
        go(fake, book, plan)
    assert stopped.value.kind == "unsettled"
    assert fake.order == plan.states[2]
    fake.faults = {}
    go(fake, book, plan)
    assert fake.order == wanted


def test_an_old_copy_of_the_list_is_not_taken_for_someone_elses_change(youtube, book):
    fake = youtube()
    fake.stale = 2
    wanted = shuffled(fake)
    go(fake, book, plan_for(fake, book, wanted))
    assert fake.order == wanted


@pytest.mark.parametrize("change", ["moved", "removed", "added"])
def test_a_change_from_outside_stops_before_the_next_write(youtube, book, change):
    fake = youtube()
    plan = plan_for(fake, book, shuffled(fake))

    def someone(count):
        if count != 3:
            return
        if change == "moved":
            fake.order.insert(0, fake.order.pop())
        elif change == "removed":
            fake.order.remove(plan.moves[-1].entry)
        else:
            fake.order.insert(0, "e99")
            fake.video["e99"] = "new"

    fake.on_write = someone
    with pytest.raises(Stopped) as stopped:
        go(fake, book, plan)
    assert stopped.value.kind == "changed"
    # The write that raced with the change carried a tag and was refused.
    assert len(fake.log) == 2
    assert last(book, plan) == last(book, plan) | {"event": "stopped", "why": "changed"}


def test_a_change_before_the_start_means_nothing_is_written(youtube, book):
    fake = youtube()
    plan = plan_for(fake, book, shuffled(fake))
    fake.order.insert(0, fake.order.pop())
    with pytest.raises(Stopped, match="Make a new plan"):
        go(fake, book, plan)
    assert fake.writes == 0


def test_running_out_of_quota_pauses_and_the_next_day_continues(youtube, book):
    fake = youtube()
    wanted = shuffled(fake)
    plan = plan_for(fake, book, wanted)
    fake.quota = fake.units + 180
    with pytest.raises(Stopped) as stopped:
        go(fake, book, plan)
    assert stopped.value.kind == "quota"
    done = book.done(plan.id)
    assert 0 < done < len(plan.moves)
    assert fake.order == plan.states[done]
    fake.quota = 10_000
    go(fake, book, plan)
    assert fake.order == wanted
    assert fake.writes == len(plan.moves)


def test_the_days_budget_is_kept_with_room_for_the_closing_read(youtube, book):
    fake = youtube()
    plan = plan_for(fake, book, shuffled(fake))
    with pytest.raises(Stopped) as stopped:
        go(fake, book, plan, budget=200)
    assert stopped.value.kind == "budget"
    assert book.spent() == fake.units <= 200


def test_the_forecast_covers_what_an_undisturbed_run_costs(youtube, book):
    fake = youtube(count=60, page=50)
    plan = plan_for(fake, book, shuffled(fake))
    before = fake.units
    go(fake, book, plan)
    cost = fake.units - before
    assert cost <= plan.units() <= cost * 1.1


def test_a_kill_between_sending_and_noting_is_settled_on_the_next_run(youtube, book):
    fake = youtube()
    wanted = shuffled(fake)
    plan = plan_for(fake, book, wanted)
    real = book.note

    def dies(name, event, **details):
        if event == "moved" and details["move"] == 3:
            raise KeyboardInterrupt
        real(name, event, **details)

    book.note = dies
    with pytest.raises(KeyboardInterrupt):
        go(fake, book, plan)
    book.note = real
    assert last(book, plan)["event"] == "sending"
    go(fake, book, plan)
    assert fake.order == wanted
    assert fake.writes == len(plan.moves)


def test_tags_the_service_wrongly_refuses_are_dropped_after_a_full_read(youtube, book):
    fake = youtube()
    fake.check_tags = False
    wanted = shuffled(fake)
    plan = plan_for(fake, book, wanted)
    go(fake, book, plan)
    assert fake.order == wanted
    assert fake.writes == len(plan.moves) + 1


def test_a_service_that_only_claims_success_is_not_believed(youtube, book):
    fake = youtube()
    plan = plan_for(fake, book, shuffled(fake))
    fake.honest = False
    with pytest.raises(Stopped) as stopped:
        go(fake, book, plan)
    assert stopped.value.kind == "unsettled"
    assert fake.writes <= 5


def test_a_playlist_sorted_by_a_rule_is_left_alone(youtube, book):
    fake = youtube()
    fake.manual = False
    plan = plan_for(fake, book, shuffled(fake))
    with pytest.raises(Stopped, match="Manual"):
        go(fake, book, plan)
    assert fake.log == []


def test_entries_the_api_does_not_show_keep_their_places_straight(youtube, book):
    fake = youtube()
    fake.unseen = {"e0", "e4", "e5"}
    visible = [e for e in fake.order if e not in fake.unseen]
    wanted = random.Random(4).sample(visible, len(visible))
    go(fake, book, plan_for(fake, book, wanted))
    assert [e for e in fake.order if e not in fake.unseen] == wanted


def test_undoing_is_a_plan_back_to_the_recorded_order(youtube, book):
    fake = youtube()
    first = list(fake.order)
    plan = plan_for(fake, book, shuffled(fake))
    go(fake, book, plan)
    # An entry added since keeps its neighbour; a removed one is not missed.
    fake.order.insert(fake.order.index("e5") + 1, "e99")
    fake.video["e99"] = "new"
    fake.order.remove("e7")
    back = plan_for(fake, book, plan.order, undoes=plan.id)
    go(fake, book, back)
    assert [e for e in fake.order if e != "e99"] == [e for e in first if e != "e7"]
    assert fake.order.index("e99") == fake.order.index("e5") + 1


def test_undoing_half_a_run_works_from_where_it_stopped(youtube, book):
    fake = youtube()
    first = list(fake.order)
    plan = plan_for(fake, book, shuffled(fake))
    with pytest.raises(Stopped):
        go(fake, book, plan, budget=250)
    assert fake.order != first
    go(fake, book, plan_for(fake, book, plan.order, undoes=plan.id))
    assert fake.order == first


def test_two_runs_at_once_are_refused(youtube, book):
    fake = youtube()
    plan = plan_for(fake, book, shuffled(fake))
    with (
        flock(book.root / "run.lock"),
        pytest.raises(Stopped, match="another run"),
    ):
        go(fake, book, plan)
    assert fake.writes == 0


def test_a_refused_login_is_renewed_once_and_then_reported(youtube, book):
    fake = youtube()
    plan = plan_for(fake, book, shuffled(fake))
    fake.tokens = set()
    with pytest.raises(Stopped) as stopped:
        go(fake, book, plan)
    assert stopped.value.kind == "login"
    assert fake.renewed[-2:] == [False, True]


def test_being_offline_when_the_login_is_due_pauses_and_continues(youtube, book):
    fake = youtube(count=9)
    wanted = fake.order[::-1]
    plan, asked = plan_for(fake, book, wanted), []
    api = fake.api(book)

    def token(renew):
        asked.append(renew)
        if len(asked) > 9:
            raise Uncertain("no answer from Google: URLError")
        return "good"

    api.token = token
    with pytest.raises(Stopped) as stopped:
        Runner(plan, api, book, sleep=lambda s: None).run()
    assert stopped.value.kind == "unsettled"
    assert fake.order in plan.states and fake.order != wanted
    go(fake, book, plan)
    assert fake.order == wanted


def test_no_more_moves_are_sent_than_were_agreed_to(youtube, book):
    fake = youtube(count=8)
    before, plan = list(fake.order), plan_for(fake, book, fake.order[::-1])
    runner = Runner(plan, fake.api(book), book, sleep=lambda s: None)
    with pytest.raises(Stopped, match="7 moves are left now, not the 3"):
        runner.run(agreed=3)
    assert fake.order == before and not fake.writes
    runner.run(agreed=runner.left())
    assert runner.left() == 0


def test_random_trouble_never_leaves_an_order_outside_the_plan(youtube, tmp_path):
    kinds = ["lost", "dropped", (503, "backendError"), (403, "rateLimitExceeded")]
    for seed in range(12):
        rng = random.Random(seed)
        fake = youtube(count=20)
        fake.stale = rng.choice([0, 1])
        book = Book(tmp_path / str(seed))
        wanted = shuffled(fake, seed)
        plan = plan_for(fake, book, wanted)
        fake.faults = {n: rng.choice(kinds) for n in range(1, 60) if rng.random() < 0.3}
        for _ in range(10):
            try:
                go(fake, book, plan)
                break
            except Stopped as stopped:
                assert stopped.kind == "unsettled"
                assert fake.order in plan.states
        assert fake.order == wanted
