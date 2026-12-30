"""Look at hosted sessions now and keep what was seen in their receipts.

A refresh happens only when somebody asks for one. It asks GitHub once per
repository, and it opens a Codex thread only while the end of its turn is not
known. It sends no message, starts no work and touches no checkout. A look that
fails is recorded beside the older evidence, which it never replaces.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from sinnix_lib.lock import LockBusy, flock

from . import cloud_github, cloud_observe, cloud_receipts, cloud_state
from .agents import AgentError
from .config import Config
from .github import GithubError

# Opening a thread takes 5 to 15 seconds. A running one is watched to the end.
LOOK_SECONDS = 30.0
PARALLEL_LOOKS = 4
MAX_LOOKS = 12
# What a look can establish. Any other answer is a look that failed.
INFORMATIVE = frozenset({"active", "blocked", "idle", "terminal"})

Row = dict[str, Any]
Change = Callable[[Row], None]


def refresh(config: Config, rows: Iterable[Row], *, every: bool = False) -> Row:
    """Look at these sessions and return what happened, by receipt.

    ``every`` also opens Codex threads whose turn has a known end, because
    somebody can have continued one elsewhere.
    """
    directory = cloud_receipts.directory(config)
    try:
        with flock(directory / "refresh.lock", timeout=0):
            return _refresh(config, list(rows), every)
    except LockBusy:
        raise AgentError("another refresh is running; nothing was looked at") from None


def _refresh(config: Config, rows: list[Row], every: bool) -> Row:
    # A launcher that still follows its client holds the receipt.
    free = [row for row in rows if row["session_id"] and row["launcher"] != "running"]
    skipped = {
        row["id"]: "launcher_running" if row["session_id"] else "no_session"
        for row in rows
        if row not in free
    }
    asked = [row for row in free if row["provider"] == "codex" and _open(row, every)]
    # Those that waited longest come first, so that none is always left out.
    asked.sort(key=_last_look)
    skipped |= {row["id"]: "too_many_threads" for row in asked[MAX_LOOKS:]}
    changes: dict[str, list[Change]] = defaultdict(list)
    failed: dict[str, dict[str, str]] = defaultdict(dict)
    with ThreadPoolExecutor(PARALLEL_LOOKS) as pool:
        for row, seen in pool.map(_look, asked[:MAX_LOOKS]):
            changes[row["id"]].append(_activity(seen))
            if seen["state"] not in INFORMATIVE:
                failed[row["id"]]["provider"] = seen["reason"] or seen["state"]
    for repository, some in _by_repository(free).items():
        for row, change, reason in _github(repository, some):
            changes[row["id"]].append(change)
            if reason:
                failed[row["id"]]["github"] = reason
    looked = []
    for receipt, made in changes.items():
        saved = cloud_receipts.update(config, receipt, _all(made))
        if saved is None:  # a launcher took it in the meantime
            skipped[receipt] = "launcher_running"
        else:
            looked.append(receipt)
    return {"looked": looked, "failed": dict(failed), "skipped": skipped}


def _open(row: Row, every: bool) -> bool:
    """Whether opening the thread can tell anything that is not known yet."""
    if any(one["launcher"] == "running" for one in row["follow_ups"]):
        return False  # that client hears more than a look would
    ended = ("completed", "failed", "ended")
    return every or cloud_state.evidence(row)["turn"]["state"] not in ended


def _last_look(row: Row) -> str:
    failed = (row.get("looked") or {}).get("provider") or {"at": ""}
    seen = row.get("activity") or {"observed_at": ""}
    return max(failed["at"], seen["observed_at"])


def _all(changes: list[Change]) -> Change:
    def change(record: Row) -> None:
        for one in changes:
            one(record)

    return change


def _look(row: Row) -> tuple[Row, Row]:
    """One read of the thread through Codex, with the time at which it began."""
    began = cloud_receipts.now()
    root = Path(row["checkout"] or "/")
    try:
        seen = cloud_observe.observe(
            "codex",
            row["session_id"],
            # The worktree a task was sent from can be gone.
            cwd=root if root.is_dir() else Path.home(),
            timeout=LOOK_SECONDS,
        )
    except (OSError, ValueError) as error:
        # An ID from an old client, for example, that Codex could not resolve.
        seen = {"state": "unavailable", "reason": "unreadable", "detail": str(error)}
    return row, {"began_at": began, "observed_at": cloud_receipts.now(), **seen}


def _activity(seen: Row) -> Change:
    def change(record: Row) -> None:
        looked = record.setdefault("looked", {})
        if seen["state"] in INFORMATIVE:
            names = ("state", "turn", "began_at", "observed_at")
            record["activity"] = {name: seen.get(name) for name in names}
            looked["provider"] = None
        else:
            looked["provider"] = {
                "at": seen["began_at"],
                "reason": seen["reason"] or seen["state"],
            }

    return change


def _by_repository(rows: list[Row]) -> dict[str, list[Row]]:
    found: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        # GitHub ignores the case of a name.
        found[row["repository"].lower()].append(row)
    return {some[0]["repository"]: some for some in found.values()}


def _github(
    repository: str, rows: list[Row]
) -> Iterable[tuple[Row, Change, str | None]]:
    """What GitHub shows of each session, or why it shows nothing."""
    try:
        wanted = [row for row in rows if _nameless(row)]
        named = cloud_github.authors(repository) if wanted else None
        found = {row["id"]: _claimed(row, named) for row in wanted}
        names = {row["result_branch"] for row in rows} | set(found.values())
        tips = cloud_github.branches(repository, sorted(names - {None}))
    except GithubError as error:
        why = cloud_github.reason(error)
        return [(row, _unanswered(why), why) for row in rows]
    return [
        (row, _published(found.get(row["id"]), named, tips), None)
        for row in rows
        if row["result_branch"] or row["id"] in found
    ]


def _nameless(row: Row) -> bool:
    """Whether only a commit can tell where this session pushes.

    Claude picks a branch of its own, sometimes also when the task names one.
    """
    if row["provider"] != "claude":
        return False
    if row["result_branch"] is None or row.get("result_source") == "commit_trailer":
        return True
    return row.get("result_tracked_at") is None and not row["delivered"]


def _claimed(row: Row, named: Row | None) -> str | None:
    """Another branch whose last commit names this session, if one stands out.

    Of several it is the one with the newest commit. A branch made from another
    names the same session until it has a commit of its own, so two with the same
    last commit say nothing.
    """
    own = [
        one
        for one in (named or {"branches": []})["branches"]
        if one["session_id"] == row["session_id"]
    ]
    newest = {one["branch"] for one in own if one["head"] == own[0]["head"]}
    if len(newest) != 1 or row["result_branch"] in newest:
        return None
    return newest.pop()


def _unanswered(why: str) -> Change:
    at = cloud_receipts.now()

    def change(record: Row) -> None:
        record.setdefault("looked", {})["github"] = {"at": at, "reason": why}

    return change


def _published(claimed: str | None, named: Row | None, tips: dict[str, Row]) -> Change:
    def change(record: Row) -> None:
        looked = record.setdefault("looked", {})
        looked["github"] = None
        if named and named["complete"]:
            looked["searched_at"] = named["observed_at"]
        asked = record["result_branch"]
        if asked and asked not in tips:
            return  # somebody named another branch in the meantime
        found = record.get("result_source") == "commit_trailer"
        # A branch that was asked for counts first, as soon as it exists.
        if claimed and (found or not (asked and tips[asked]["head"])):
            if asked and not found:
                record["result_requested"] = asked
            record["result_branch"] = claimed
            # Its commits name the session, so all of them count as its work.
            record["result_before"] = None
            record["result_source"] = "commit_trailer"
        if tip := tips.get(record["result_branch"]):
            _tip(record, tip)

    return change


def _tip(record: Row, tip: Row) -> None:
    head = tip["head"]
    cloud_receipts.deliver(
        record,
        {
            "observed_at": tip["observed_at"],
            "head": head,
            "changed": head is not None and head != record["result_before"],
            "committed_at": tip["committed_at"],
        },
    )
    record["pull_request"] = tip["pull_request"]
    if head:  # the checks of a deleted branch stay those of its last commit
        record["checks"] = {
            "commit": head,
            "state": tip["checks"],
            "observed_at": tip["observed_at"],
        }
