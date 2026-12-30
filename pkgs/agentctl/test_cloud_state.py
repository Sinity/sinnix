"""What recorded evidence says of a hosted session, and what it does not say."""

from datetime import UTC, datetime

import pytest
from agentctl import cloud_receipts, cloud_state

NOW = datetime(2026, 1, 5, 12, tzinfo=UTC)
OLD, NEW, NEWER = ("a" * 40, "b" * 40, "c" * 40)


def at(clock):
    return f"2026-01-05T{clock}:00.000+00:00"


def turn(state, clock):
    return {"state": state, "started_at": at("10:01"), "observed_at": at(clock)}


def client(outcome, ended=None, heard=None):
    return {
        "outcome": outcome,
        "exit_code": None,
        "ended_at": ended and at(ended),
        "heard_at": heard and at(heard),
    }


def seen(state, clock, how=None):
    return {
        "state": state,
        "turn": how,
        "began_at": at(clock),
        "observed_at": at(clock),
    }


def missed(source, clock, reason="signed_out"):
    return {source: {"at": at(clock), "reason": reason}}


def branch(head, clock, *, before=None, last=None):
    look = {
        "observed_at": at(clock),
        "head": head,
        "changed": head not in (None, before),
        "committed_at": None,
    }
    return {"delivery": look, "delivered": last or (look if look["changed"] else None)}


def pull(state, head):
    return {"number": 7, "state": state, "head": head, "closed_at": None}


def checks(state, commit, clock="11:30"):
    return {"commit": commit, "state": state, "observed_at": at(clock)}


def receipt(kind, provider, clock, live=False, **known):
    known = {
        "created_at": at(clock),
        "submitted_at": at(clock),
        "updated_at": at(clock),
        "submission": "submitted",
        "session_id": "known",
        "client": client(None if live else "exited", None if live else "10:30"),
        **known,
    }
    record = cloud_receipts.blank(kind, f"cloud-{kind}-{clock}", provider, **known)
    return {**cloud_receipts.view(record, live=live), "follow_ups": []}


def launched(provider="codex", *messages, live=False, **known):
    known = {"result_branch": "work", **known}
    row = receipt("submission", provider, "10:00", live, **known)
    return {**row, "follow_ups": list(messages)}


def message(provider, clock, live=False, before=None, seen=True, **known):
    known = {"result_before": before, "result_seen": seen, **known}
    return receipt("follow_up", provider, clock, live, **known)


def adopted(provider, **known):
    return receipt(
        "adopted",
        provider,
        "10:00",
        submission="external",
        submitted_at=None,
        client=client(None),
        **known,
    )


def claude(*messages, **known):
    return launched("claude", *messages, **known)


ENDED = turn("completed", "10:29")
LOST = turn("disconnected", "10:30")
PUSHED = branch(NEW, "11:30")
UNSENT = {"submission": "uncertain", "submitted_at": None, "session_id": None}
REFUSED = {
    "submission": "rejected",
    "submitted_at": None,
    "submission_reason": "session_archived",
}


@pytest.mark.parametrize(
    ("session", "level", "reason", "as_of", "words"),
    [
        # Handing over, and a client that is connected.
        (
            launched(live=True, submission="submitting", submitted_at=None),
            *("working", "submitting", "10:00", ""),
        ),
        (
            launched(live=True, client=client(None, heard="11:55")),
            *("working", "running", "11:55", ""),
        ),
        (
            launched(
                live=True,
                turn=turn("running", "10:01"),
                client=client(None, heard="11:20"),
            ),
            *("unknown", "silent", "11:20", "has said nothing"),
        ),
        # The connection is gone. Only a later look can tell more.
        (launched(turn=LOST), "unknown", "stream_lost", "10:30", ""),
        (
            launched(turn=LOST, activity=seen("active", "11:50")),
            *("working", "running", "11:50", ""),
        ),
        (
            launched(turn=LOST, activity=seen("active", "11:00")),
            *("unknown", "stale", "11:00", "when it was last seen"),
        ),
        (
            launched(
                turn=LOST,
                activity=seen("active", "11:00"),
                looked=missed("provider", "11:55"),
            ),
            *("unknown", "stale", "11:00", "The last look failed: signed out."),
        ),
        (
            launched(turn=LOST, looked=missed("provider", "11:55")),
            *("unknown", "look_failed", "11:55", "signed out"),
        ),
        (
            launched(turn=LOST, activity=seen("blocked", "11:00")),
            *("act", "waiting_for_person", "11:00", "approval"),
        ),
        (
            launched(turn=turn("blocked", "10:30")),
            *("act", "waiting_for_person", "10:30", ""),
        ),
        # An end is not a delivery, and a delivery is not an end.
        (launched(turn=ENDED), "unknown", "not_checked", "10:29", ""),
        (
            launched(turn=ENDED, looked=missed("github", "11:00", "timeout")),
            *("unknown", "not_checked", "10:29", "GitHub could not be read: timeout."),
        ),
        (
            launched(turn=ENDED, **branch(None, "10:30")),
            *("act", "nothing_pushed", "10:30", ""),
        ),
        (
            launched(turn=ENDED, **branch(OLD, "10:30"), result_before=OLD)
            | {"delivery": branch(OLD, "10:30", before=OLD)["delivery"]},
            *("act", "nothing_pushed", "10:30", ""),
        ),
        (
            launched(turn=ENDED, result_branch=None),
            *("review", "finished", "10:29", "No result branch is known."),
        ),
        (
            launched(turn=turn("failed", "10:29"), **PUSHED),
            *("act", "turn_failed", "10:29", "bbbbbbbbb is on work."),
        ),
        (
            launched(turn=ENDED, checks=checks("passing", NEW), **PUSHED),
            *("review", "pushed", "11:30", "Its checks pass. The turn has ended."),
        ),
        (
            launched(turn=LOST, checks=checks("none", NEW), **PUSHED),
            *("review", "pushed", "11:30", "Whether the turn has ended is not known."),
        ),
        (
            launched(turn=ENDED, checks=checks("failing", NEW), **PUSHED),
            *("act", "checks_failing", "11:30", "bbbbbbbbb is on work."),
        ),
        (
            launched(turn=ENDED, checks=checks("failing", OLD), **PUSHED),
            *("review", "pushed", "11:30", "Its checks were not looked at."),
        ),
        # A person decided about the work.
        (
            launched(turn=LOST, pull_request=pull("merged", NEW), **PUSHED),
            *("settled", "merged", "11:30", ""),
        ),
        (
            launched(turn=ENDED, pull_request=pull("closed", NEW), **PUSHED),
            *("settled", "closed", "11:30", ""),
        ),
        (
            launched(turn=ENDED, pull_request=pull("merged", OLD), **PUSHED),
            *("review", "pushed", "11:30", "Pull request 7 is merged."),
        ),
        (
            launched(
                turn=ENDED,
                **branch(None, "11:40", last=branch(NEW, "11:00")["delivery"]),
            ),
            *("settled", "branch_deleted", "11:40", ""),
        ),
        (
            launched(
                turn=ENDED, pull_request=pull("merged", NEW), **branch(None, "11:40")
            ),
            *("settled", "merged", "11:40", ""),
        ),
        # Claude's client never reports a turn, so only silence can be noticed.
        (claude(), "unknown", "not_reported", "10:00", ""),
        (
            claude(**branch(None, "10:10")),
            *("unknown", "not_reported", "10:10", "work has nothing new."),
        ),
        (
            claude(**branch(None, "11:59")),
            *("unknown", "quiet", "11:59", "wait for an approval"),
        ),
        (
            claude(result_branch=None, looked={"searched_at": at("11:30")}),
            *("unknown", "quiet", "11:30", "No branch names this session"),
        ),
        (
            claude(looked=missed("github", "11:00", "client_missing")),
            *("unknown", "not_reported", "10:00", "could not be read: client missing."),
        ),
        (
            claude(checks=checks("pending", NEW), **PUSHED),
            *("review", "pushed", "11:30", "Its checks still run. Whether the turn"),
        ),
        # Adopted sessions were never seen from here.
        (adopted("codex"), "unknown", "never_observed", "10:00", ""),
        (adopted("claude"), "unknown", "not_reported", "10:00", ""),
        (
            adopted("codex", activity=seen("idle", "11:00")),
            *("review", "finished", "11:00", "No result branch is known."),
        ),
        # What went wrong with the last submission comes before everything else.
        (claude(**UNSENT), "act", "submission_uncertain", "10:30", ""),
        (
            launched(**{**UNSENT, "submission": "rejected"}),
            *("act", "submission_refused", "10:30", ""),
        ),
        (
            claude(message("claude", "11:00", **REFUSED), **PUSHED),
            *("act", "message_refused", "10:30", "session archived"),
        ),
        (
            claude(message("claude", "11:00", submission="uncertain"), **PUSHED),
            *("act", "message_uncertain", "10:30", "before you send"),
        ),
    ],
)
def test_attention_names_the_first_thing_that_matters(
    session, level, reason, as_of, words
):
    need = cloud_state.attention(session, NOW)
    assert (need["level"], need["reason"]) == (level, reason), need
    assert need["as_of"] == at(as_of)
    assert words in need["text"]


def test_a_failed_look_never_replaces_older_evidence():
    session = launched(turn=ENDED, looked=missed("provider", "11:55"), **PUSHED)
    assert cloud_state.attention(session, NOW)["reason"] == "pushed"
    assert cloud_state.evidence(session)["turn"]["state"] == "completed"


def test_the_four_questions_are_answered_apart():
    session = launched(
        turn=LOST,
        activity=seen("idle", "11:10"),
        checks=checks("failing", NEW, "11:40"),
        **PUSHED,
    )
    answers = cloud_state.evidence(session)
    # The local client ended, the turn ended later, work is there, and it fails.
    assert {name: (one["state"], one["as_of"]) for name, one in answers.items()} == {
        "client": ("ended", at("10:30")),
        "turn": ("ended", at("11:10")),
        "work": ("new", at("11:30")),
        "checks": ("failing", at("11:40")),
    }
    # None of them is success. An idle session may have failed or been stopped.
    ended = launched(turn=turn("failed", "10:29"), activity=seen("idle", "11:10"))
    assert cloud_state.evidence(ended)["turn"]["state"] == "failed"
    ended = launched(turn=LOST, activity=seen("terminal", "11:10", "error"))
    assert cloud_state.attention(ended, NOW)["reason"] == "turn_failed"


def test_evidence_from_before_the_last_message_says_nothing_about_its_turn():
    merged = {"pull_request": pull("merged", NEW), **PUSHED}
    assert cloud_state.attention(claude(**merged), NOW)["reason"] == "merged"
    # The merge settled the earlier work, not what was asked for afterwards.
    asked = claude(message("claude", "11:40", before=NEW), **merged)
    assert cloud_state.attention(asked, NOW)["reason"] == "not_reported"
    later = claude(message("claude", "11:40", before=NEW), **branch(NEWER, "11:50"))
    assert cloud_state.attention(later, NOW)["reason"] == "pushed"

    idle = {"turn": ENDED, "activity": seen("idle", "11:00")}
    after = message("codex", "11:10", turn=turn("disconnected", "11:15"))
    session = launched("codex", after, **idle)
    assert cloud_state.attention(session, NOW)["reason"] == "stream_lost"
    idle["activity"] = seen("idle", "11:20")
    session = launched("codex", after, **idle, **branch(None, "11:21"))
    # A message may ask only a question, so nothing pushed is no fault.
    need = cloud_state.attention(session, NOW)
    assert (need["level"], need["reason"]) == ("review", "finished")


def test_the_headline_leaves_out_what_the_four_answers_show():
    known = {"checks": checks("passing", NEW, "11:40"), **PUSHED}
    need = cloud_state.attention(launched(turn=ENDED, **known), NOW)
    assert need["headline"] == "New work is on GitHub."
    assert need["text"].startswith("New work is on GitHub. bbbbbbbbb is on ")
    assert "Its checks pass." in need["text"]
    # What only this reason knows stays in both.
    refused = cloud_state.attention(
        claude(message("claude", "11:00", **REFUSED), **PUSHED), NOW
    )
    assert "Reason: session archived." in refused["headline"]


def test_a_push_of_unknown_age_is_not_credited_to_the_last_message():
    session = claude(message("claude", "11:10", seen=False), **PUSHED)
    need = cloud_state.attention(session, NOW)
    assert need["reason"] == "pushed"
    assert "may be older than the last message" in need["text"]


def seen_by_operator(session, clock="11:45"):
    known = {"at": at(clock), "mark": cloud_state.mark(session)}
    return {**session, "acknowledged": known}


def test_what_was_seen_stays_settled_until_something_new_is_known():
    session = seen_by_operator(claude(checks=checks("pending", NEW), **PUSHED))

    def reason(**changes):
        return cloud_state.attention({**session, **changes}, NOW)["reason"]

    assert cloud_state.attention(session, NOW)["level"] == "settled"
    # The same commit looked at again, or checks that pass, bring nothing up.
    assert reason(**branch(NEW, "11:59")) == "acknowledged"
    assert reason(checks=checks("passing", NEW)) == "acknowledged"
    assert reason(checks=checks("failing", NEW)) == "checks_failing"
    assert reason(**branch(NEWER, "11:59")) == "pushed"
    later = [message("claude", "11:50", before=NEW)]
    assert reason(follow_ups=later) == "not_reported"


def test_a_refused_message_can_be_put_aside():
    refused = message("claude", "11:00", before=NEW, **REFUSED)
    session = seen_by_operator(claude(refused, **branch(NEW, "10:50")))
    assert cloud_state.attention(session, NOW)["reason"] == "acknowledged"
    # Later work of the session is news again, and the old refusal is not.
    session |= branch(NEWER, "11:59")
    assert cloud_state.attention(session, NOW)["reason"] == "pushed"


def test_a_lost_launcher_leaves_doubt_and_no_result():
    record = cloud_receipts.blank(
        "submission",
        "cloud-lost",
        "codex",
        created_at=at("10:00"),
        updated_at=at("10:00"),
    )
    session = {**cloud_receipts.view(record, live=False), "follow_ups": []}
    assert cloud_state.attention(session, NOW)["reason"] == "submission_uncertain"
    record |= {"submission": "submitted", "submitted_at": at("10:01")}
    record["turn"] = turn("running", "10:02")
    session = {**cloud_receipts.view(record, live=False), "follow_ups": []}
    assert cloud_state.attention(session, NOW)["reason"] == "stream_lost"


def test_receipts_of_an_earlier_version_can_still_be_read():
    record = cloud_receipts.blank("submission", "cloud-old", "codex")
    known = {
        *("schema_version", "id", "kind", "request", "provider", "repository"),
        *("remote", "checkout", "base", "environment", "model", "effort", "allowed"),
        *("result_branch", "result_before", "job_id", "session_id", "delivery"),
        "delivered",
    }
    record = {name: value for name, value in record.items() if name in known} | {
        "created_at": at("10:00"),
        "updated_at": at("10:30"),
        "submission": "submitted",
        "submitted_at": at("10:00"),
        "turn": {"state": "completed", "observed_at": at("10:29")},
        "client": {"outcome": "exited", "exit_code": 0, "ended_at": at("10:30")},
    }
    session = {**cloud_receipts.view(record, live=False), "follow_ups": []}
    shown = cloud_state.present(session, NOW)
    assert shown["attention"]["reason"] == "finished"


def test_the_most_urgent_come_first_and_every_level_is_counted():
    rows = [
        cloud_state.present(session, NOW)
        for session in (claude(), launched(**UNSENT), claude(**PUSHED), claude())
    ]
    ordered = [row["attention"]["level"] for row in cloud_state.urgent_first(rows)]
    assert ordered == ["act", "review", "unknown", "unknown"]
    assert cloud_state.counts(rows) == {
        "act": 1,
        "review": 1,
        "unknown": 2,
        "working": 0,
        "settled": 0,
    }
    # Each reason has one level that the counts know.
    assert {level for level, _ in cloud_state.REASONS.values()} == set(
        cloud_state.LEVELS
    )
