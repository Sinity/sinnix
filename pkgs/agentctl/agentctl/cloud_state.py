"""What a hosted session needs, from recorded evidence alone.

Four questions have separate answers, each with its own time: does the local
client still run, has the provider's turn ended, was new work pushed, and do its
checks pass. `evidence` answers them for one row of `cloud_receipts.sessions`.
`attention` reads the answers together, names the first thing that matters and
the time of the evidence behind it. What nobody knows stays unknown, with the
reason. Nothing here contacts anyone or changes a receipt.
"""

from __future__ import annotations

import shlex
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any, Iterable

from .cloud_receipts import digest
from .operator_view import parse_stamp

# A running turn that was seen this long ago may have ended since.
STALE = timedelta(minutes=30)
# Claude's client never says what a session does. After this long without a new
# commit it is worth a look.
QUIET = timedelta(hours=1)

LEVELS = ("act", "review", "unknown", "working", "settled")
REASONS = {
    "submission_uncertain": (
        "act",
        "The provider may have this task. Look for its session there first.",
    ),
    "submission_refused": ("act", "The task was never submitted."),
    "message_uncertain": (
        "act",
        "The last message may have arrived. Look at the session before you send "
        "it again.",
    ),
    "message_refused": ("act", "The provider's client refused the last message."),
    "waiting_for_person": (
        "act",
        "The session waits for a person, for example for an approval.",
    ),
    "turn_failed": ("act", "The turn ended with an error."),
    "checks_failing": ("act", "Checks fail on the pushed commit."),
    "nothing_pushed": (
        "act",
        "The turn ended, and the result branch has no new commit.",
    ),
    "pushed": ("review", "New work is on GitHub."),
    "finished": ("review", "The turn ended."),
    "not_checked": (
        "unknown",
        "The turn ended. The result branch was not looked at since.",
    ),
    "stale": ("unknown", "A turn was running when it was last seen."),
    "silent": ("unknown", "The connected client has said nothing for a while."),
    "stream_lost": ("unknown", "The connection ended before the turn did."),
    "look_failed": ("unknown", "The last look at the session failed."),
    "not_reported": (
        "unknown",
        "The provider's client does not say what the session does now.",
    ),
    "quiet": (
        "unknown",
        "Nothing new was pushed for a while. The session may still work, or wait "
        "for an approval or an answer that only its own page asks for.",
    ),
    "never_observed": ("unknown", "Nobody has looked at this session yet."),
    "submitting": ("working", "The client is handing it over."),
    "running": ("working", "A turn is running."),
    "merged": ("settled", "Its pull request is merged."),
    "closed": ("settled", "Its pull request is closed."),
    "branch_deleted": ("settled", "Its branch is gone after new commits."),
    "acknowledged": (
        "settled",
        "You marked this as seen. Nothing new was recorded since.",
    ),
}


def submitted(session: dict[str, Any]) -> list[dict[str, Any]]:
    """The launch and the later messages that AgentCTL sent, oldest first."""
    first = [] if session["kind"] == "adopted" else [session]
    return first + session["follow_ups"]


def _delivered(session: dict[str, Any]) -> dict[str, Any] | None:
    """The newest one of them that can have reached the session."""
    sent = [one for one in submitted(session) if one["submission"] != "rejected"]
    return sent[-1] if sent else None


def _after(stamp: str | None, other: str | None) -> bool:
    """Whether evidence from ``stamp`` is no older than ``other``."""
    left, right = parse_stamp(stamp), parse_stamp(other)
    return left is not None and (right is None or left >= right)


def _older(stamp: str | None, limit: timedelta, now: datetime) -> bool:
    moment = parse_stamp(stamp)
    return moment is None or now - moment >= limit


def _turn(session: dict[str, Any], newest: dict[str, Any] | None) -> dict[str, Any]:
    """Whether the last turn has ended, by the newest statement about it."""
    codex = session["provider"] == "codex"
    since = newest and (newest["submitted_at"] or newest["created_at"])
    event = newest["turn"] if newest else {"state": None, "observed_at": None}
    connected = codex and newest is not None and newest["launcher"] == "running"
    state, as_of, reason = "unknown", None, None
    if event["state"] in ("completed", "failed", "blocked"):
        state, as_of = event["state"], event["observed_at"]
    elif connected:
        state, as_of = "running", newest["client"].get("heard_at") or since
    seen, failed = session.get("activity"), _failed(session, "provider")
    # A look that began before the last message says nothing about its turn.
    if seen and _after(seen["began_at"], since) and _after(seen["observed_at"], as_of):
        as_of = seen["observed_at"]
        if seen["state"] == "idle":
            # An idle session does not say how its last turn ended.
            state = state if state in ("completed", "failed") else "ended"
        elif seen["state"] == "terminal":
            state = "failed" if seen["turn"] == "error" else "completed"
        else:
            state = "running" if seen["state"] == "active" else "blocked"
    if state == "unknown":
        if failed and _after(failed["at"], since):
            reason, as_of = failed["reason"], failed["at"]
        elif not codex:
            reason, as_of = "not_reported", since or session["created_at"]
        elif newest:
            reason = "stream_lost"
            as_of = event["observed_at"] or newest["client"]["ended_at"] or since
        else:
            reason, as_of = "never_observed", session["created_at"]
    return {"state": state, "as_of": as_of, "reason": reason}


def _failed(session: dict[str, Any], source: str) -> dict[str, Any] | None:
    """The last look at this source, if it failed."""
    return (session.get("looked") or {}).get(source)


def _work(session: dict[str, Any], newest: dict[str, Any] | None) -> dict[str, Any]:
    """The newest known commit, and whether it is newer than the last message."""
    look, last = session["delivery"], session["delivered"]
    pull = session.get("pull_request")
    head = (look and look["head"]) or (pull and pull["head"]) or (last and last["head"])
    base = newest if newest and newest["kind"] == "follow_up" else session
    state, fate = "unknown", None
    if head and not base.get("result_seen", True):
        state = "undated"
    elif head:
        state = "same" if head == base["result_before"] else "new"
    elif look:
        state = "none"
    if head and pull and pull["head"] == head and pull["state"] != "open":
        fate = pull["state"]
    elif head and look and look["head"] is None:
        fate = "branch_deleted"
    return {
        "state": state,
        "branch": session["result_branch"],
        "head": head,
        "committed_at": next(
            (
                one.get("committed_at")
                for one in (look, last)
                if one and head and one["head"] == head
            ),
            None,
        ),
        "pull_request": pull and {name: pull[name] for name in ("number", "state")},
        "fate": fate,
        "as_of": look and look["observed_at"],
    }


def evidence(session: dict[str, Any]) -> dict[str, Any]:
    """Four separate answers, each with the time it was true."""
    newest = _delivered(session)
    work = _work(session, newest)
    checks = session.get("checks")
    client = {"state": None, "as_of": None}
    if newest:
        running = newest["launcher"] == "running"
        heard, ended = newest["client"].get("heard_at"), newest["client"]["ended_at"]
        client = {
            "state": newest["launcher"],
            "as_of": (heard or newest["created_at"]) if running else ended,
        }
    # Checks belong to one commit. Those of an older one say nothing of this.
    current = checks is not None and checks["commit"] == work["head"]
    return {
        "client": client,
        "turn": _turn(session, newest),
        "work": work,
        "checks": {
            "state": checks["state"] if current else "unknown",
            "as_of": checks["observed_at"] if current else None,
        },
    }


def mark(session: dict[str, Any]) -> str:
    """Changes when something new is known about a session, never with time.

    Checks that pass after you saw the commit are not news. Failing ones are.
    """
    seen = session.get("activity") or {}
    answers = evidence(session)
    return digest(
        [[one["id"], one["submission"], one["turn"]] for one in submitted(session)],
        [seen.get("state"), seen.get("turn")],
        [answers["work"][name] for name in ("branch", "head", "fate")],
        answers["checks"]["state"] == "failing",
    )


def attention(session: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """The level, the reason, the time of its evidence and some sentences.

    ``text`` says everything. ``headline`` leaves out what the four answers show.
    """
    reason, as_of, *notes = _reason(session, now or datetime.now(UTC))
    level, meaning = REASONS[reason]
    headline = [meaning, *filter(None, notes)]
    return {
        "level": level,
        "reason": reason,
        "as_of": as_of,
        "headline": " ".join(headline),
        "text": " ".join([*headline, *_answers(session, reason)]),
    }


def _answers(session: dict[str, Any], reason: str) -> list[str]:
    """The answers that belong to this reason, in words."""
    answers = evidence(session)
    turn, work, checks = answers["turn"], answers["work"], answers["checks"]
    if work["state"] not in ("new", "undated"):
        return []
    if reason == "pushed":
        return [_push(work), _checks(checks), _end(turn)]
    if reason in ("waiting_for_person", "turn_failed", "checks_failing"):
        return [_push(work)]
    return []


def _reason(session: dict[str, Any], now: datetime) -> tuple[Any, ...]:
    known = session.get("acknowledged")
    if known and known["mark"] == mark(session):
        return "acknowledged", known["at"]
    sent = submitted(session)
    if sent and (trouble := _trouble(sent[-1], known)):
        return trouble
    answers = evidence(session)
    turn, work, checks = answers["turn"], answers["work"], answers["checks"]
    if turn["state"] == "running" and not _older(turn["as_of"], STALE, now):
        return "running", turn["as_of"]
    # A person decided about this work after it was pushed.
    if work["fate"] and work["state"] == "new":
        return work["fate"], work["as_of"]
    if turn["state"] == "blocked":
        return "waiting_for_person", turn["as_of"]
    if turn["state"] == "failed":
        return "turn_failed", turn["as_of"]
    if work["state"] in ("new", "undated"):
        if checks["state"] == "failing":
            return "checks_failing", checks["as_of"]
        return "pushed", work["as_of"]
    if turn["state"] == "running":
        connected = answers["client"]["state"] == "running"
        failed = _failed(session, "provider")
        return (
            "silent" if connected else "stale",
            turn["as_of"],
            failed
            and _after(failed["at"], turn["as_of"])
            and f"The last look failed: {_words(failed['reason'])}.",
        )
    if turn["state"] in ("completed", "ended"):
        return _ended(session, turn, work)
    if turn["reason"] == "not_reported":
        return _unreported(session, turn, work)
    if turn["reason"] in ("stream_lost", "never_observed"):
        return turn["reason"], turn["as_of"]
    return "look_failed", turn["as_of"], f"Reason: {_words(turn['reason'])}."


def _trouble(
    last: dict[str, Any], known: dict[str, Any] | None
) -> tuple[Any, ...] | None:
    """What is wrong with the last submission itself, unless you know already."""
    if last["submission"] == "submitting":
        return "submitting", last["created_at"]
    if last["submission"] not in ("uncertain", "rejected"):
        return None
    if known and _after(known["at"], last["created_at"]):
        return None
    what = "message" if last["kind"] == "follow_up" else "submission"
    fate = "refused" if last["submission"] == "rejected" else "uncertain"
    why = last.get("submission_reason")
    return (
        f"{what}_{fate}",
        last["client"]["ended_at"] or last["updated_at"],
        why and f"Reason: {_words(why)}.",
    )


def _ended(
    session: dict[str, Any], turn: dict[str, Any], work: dict[str, Any]
) -> tuple[Any, ...]:
    newest = _delivered(session)
    if work["branch"] is None:
        return "finished", turn["as_of"], "No result branch is known."
    if newest is None:
        return "finished", turn["as_of"], f"{work['branch']} has nothing new."
    if not _after(work["as_of"], turn["as_of"]):
        return "not_checked", turn["as_of"], _github(session)
    if newest["kind"] == "follow_up":  # it may not have asked for a push
        return "finished", work["as_of"], f"{work['branch']} has nothing new."
    return "nothing_pushed", work["as_of"]


def _unreported(
    session: dict[str, Any], turn: dict[str, Any], work: dict[str, Any]
) -> tuple[Any, ...]:
    """A session whose client reports no state, so only silence can be noticed."""
    if work["branch"]:
        look, where = work["as_of"], f"{work['branch']} has nothing new."
    else:
        look = (session.get("looked") or {}).get("searched_at")
        where = "No branch names this session in its last commit."
    began, looked = parse_stamp(turn["as_of"]), parse_stamp(look)
    if began and looked and looked - began >= QUIET:
        return "quiet", look, where
    if looked and began and looked >= began:
        return "not_reported", look, where
    return "not_reported", turn["as_of"], _github(session)


def _push(work: dict[str, Any]) -> str:
    text = f"{work['head'][:9]} is on {work['branch']}."
    if work["state"] == "undated":
        text += " It may be older than the last message."
    if pull := work["pull_request"]:
        text += f" Pull request {pull['number']} is {pull['state']}."
    return text


def _checks(checks: dict[str, Any]) -> str:
    return {
        "passing": "Its checks pass.",
        "pending": "Its checks still run.",
        "none": "It has no checks.",
    }.get(checks["state"], "Its checks were not looked at.")


def _end(turn: dict[str, Any]) -> str:
    if turn["state"] in ("completed", "ended"):
        return "The turn has ended."
    return "Whether the turn has ended is not known."


def _github(session: dict[str, Any]) -> str | None:
    failed = _failed(session, "github")
    return failed and f"GitHub could not be read: {_words(failed['reason'])}."


def _words(reason: str) -> str:
    return reason.replace("_", " ")


def present(session: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """The row for a reader: recorded facts, the four answers and what to do."""
    return {
        **session,
        "evidence": evidence(session),
        "attention": attention(session, now),
        "mark": mark(session),
    }


def urgent_first(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Presented rows by level. Within one level the given order stays."""
    return sorted(rows, key=lambda row: LEVELS.index(row["attention"]["level"]))


def counts(rows: Iterable[dict[str, Any]]) -> dict[str, int]:
    found = Counter(row["attention"]["level"] for row in rows)
    return {level: found[level] for level in LEVELS}


def overview(
    sessions: Iterable[dict[str, Any]],
    limit: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Sessions for a reader, those that need somebody first."""
    rows = urgent_first(present(one, now) for one in sessions)
    return {
        "receipts": rows if limit is None else rows[: max(limit, 0)],
        "total": len(rows),
        "counts": counts(rows),
    }


def brief(row: dict[str, Any]) -> dict[str, Any]:
    """The part of a presented session that a panel or another agent shows.

    ``client``, ``turn``, ``work`` and ``checks`` are the four separate answers,
    and ``text`` says what they do not.
    """
    facts, native, need = row["evidence"], row["native"], row["attention"]
    work = facts["work"]
    return {
        "receipt": row["id"],
        "kind": row["kind"],
        "provider": row["provider"],
        "session_id": row["session_id"],
        "project": row.get("project"),
        "repository": row["repository"],
        "level": need["level"],
        "reason": need["reason"],
        "as_of": need["as_of"],
        "text": need["headline"],
        "client": facts["client"]["state"],
        "turn": facts["turn"]["state"],
        "work": work["state"],
        "branch": work["branch"],
        "head": work["head"],
        "pull_request": work["pull_request"],
        "checks": facts["checks"]["state"],
        "created_at": row["created_at"],
        "follow_ups": len(row["follow_ups"]),
        "log": row.get("log")
        and {name: row["log"][name] for name in ("state", "as_of", "text")},
        "open": opening(native),
        "mark": row["mark"],
    }


def opening(native: dict[str, Any] | None) -> str | None:
    """The address or command with which a person opens the session itself.

    Claude's own command would move the conversation to this machine and change
    a checkout, so its page comes first.
    """
    return native and (native.get("url") or shlex.join(native["open"]))
