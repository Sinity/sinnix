"""What GitHub shows of hosted work, asked once per repository.

`branches` reads the tip of each named branch, the checks of that commit and the
pull request from it. `authors` reads the last commit of every `claude/` branch.
Claude Code ends its commits with the address of the session that wrote them, so
a branch leads to its session although Claude's client never names the branch.
That line is a claim: anyone who can push can write one.

Both are one read through the signed-in `gh`. They fetch no objects and change
nothing.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from .cloud_receipts import CLAUDE_SESSION, CLAUDE_URL, canonical, now
from .github import GithubError, gh_json

CLAUDE_PREFIX = "refs/heads/claude/"
TIMEOUT_SECONDS = 30
# One request stays far below GitHub's node limit with these.
BRANCHES_PER_REQUEST = 40
PAGE_SIZE = 100
MAX_PAGES = 5

_TRAILER = re.compile(r"Claude-Session:\s*(\S+)", re.IGNORECASE)
_TIP = "target { oid ... on Commit { committedDate %s } }"
_BRANCH = (
    "b%d: ref(qualifiedName: $r%d) { "
    + _TIP % "statusCheckRollup { state }"
    + " } p%d: pullRequests(headRefName: $n%d, first: 10,"
    " orderBy: {field: CREATED_AT, direction: DESC})"
    " { nodes { number state isCrossRepository headRefOid closedAt } }"
)
_AUTHORS = (
    "refs(refPrefix: $prefix, first: $size, after: $after)"
    " { pageInfo { hasNextPage endCursor } nodes { name " + _TIP % "message" + " } }"
)
_CHECKS = {
    "SUCCESS": "passing",
    "FAILURE": "failing",
    "ERROR": "failing",
    "PENDING": "pending",
    "EXPECTED": "pending",
}
# What `gh` says, in the order in which it is tried.
_REASONS = (
    ("is not installed", "client_missing"),
    ("timed out", "timeout"),
    ("gh auth login", "signed_out"),
    ("Could not resolve to a Repository", "repository_not_found"),
    ("rate limit", "rate_limited"),
    ("error connecting", "offline"),
)


def reason(error: GithubError) -> str:
    """Why GitHub gave no answer, in one stable word."""
    text = str(error).lower()
    return next((name for words, name in _REASONS if words.lower() in text), "failed")


def _ask(
    repository: str, types: Mapping[str, str], fields: str, values: Mapping[str, Any]
) -> Mapping[str, Any]:
    owner, name = repository.split("/")
    declared = "".join(f", ${key}: {kind}" for key, kind in types.items())
    document = (
        f"query($owner: String!, $name: String!{declared}) "
        f"{{ repository(owner: $owner, name: $name) {{ {fields} }} }}"
    )
    arguments = ["api", "graphql", "-f", f"query={document}"]
    for key, value in {"owner": owner, "name": name, **values}.items():
        # -f keeps text as it is. -F would read a number, or a file after "@".
        flag = "-F" if types.get(key) == "Int!" else "-f"
        arguments += [flag, f"{key}={value}"]
    answer = gh_json(arguments, cwd=Path("/"), timeout=TIMEOUT_SECONDS)
    try:
        found = answer["data"]["repository"]
    except (KeyError, TypeError) as error:
        raise GithubError("GitHub's answer has no repository") from error
    if not isinstance(found, Mapping):
        raise GithubError("Could not resolve to a Repository")
    return found


def branches(repository: str, names: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Each branch with its tip, that commit's checks and its pull request.

    A branch that does not exist has the head None. Its pull request is still
    found, because GitHub keeps the name.
    """
    seen: dict[str, dict[str, Any]] = {}
    for start in range(0, len(names), BRANCHES_PER_REQUEST):
        some = names[start : start + BRANCHES_PER_REQUEST]
        numbers = range(len(some))
        # Taken before the question: a push during it may or may not be in it.
        observed_at = now()
        found = _ask(
            repository,
            {f"{kind}{n}": "String!" for n in numbers for kind in "rn"},
            " ".join(_BRANCH % (n, n, n, n) for n in numbers),
            {f"r{n}": f"refs/heads/{some[n]}" for n in numbers}
            | {f"n{n}": some[n] for n in numbers},
        )
        for n in numbers:
            tip = (found.get(f"b{n}") or {}).get("target") or {}
            seen[some[n]] = {
                "observed_at": observed_at,
                "head": tip.get("oid"),
                "committed_at": tip.get("committedDate"),
                "checks": _checks(tip) if tip else None,
                "pull_request": _pull_request(found.get(f"p{n}")),
            }
    return seen


def _checks(tip: Mapping[str, Any]) -> str:
    rollup = tip.get("statusCheckRollup")
    return _CHECKS.get(rollup["state"], "unknown") if rollup else "none"


def _pull_request(found: Any) -> dict[str, Any] | None:
    # A fork can use the same branch name for something else.
    own = [
        node
        for node in (found or {}).get("nodes") or []
        if node and not node["isCrossRepository"]
    ]
    if not own:
        return None
    node = next((one for one in own if one["state"] == "OPEN"), own[0])
    return {
        "number": node["number"],
        "state": node["state"].lower(),
        "head": node["headRefOid"],
        "closed_at": node["closedAt"],
    }


def author(message: str) -> str | None:
    """The one Claude session that the closing lines of a commit name."""
    closing = message.replace("\r\n", "\n").strip().split("\n\n")[-1]
    named = set()
    for line in closing.split("\n"):
        trailer = _TRAILER.fullmatch(line.strip())
        address = trailer and CLAUDE_URL.fullmatch(trailer[1])
        if address and CLAUDE_SESSION.fullmatch(address[1]):
            named.add(canonical("claude", address[1]))
    return named.pop() if len(named) == 1 else None


def authors(repository: str) -> dict[str, Any]:
    """The Claude session behind each `claude/` branch whose last commit names one."""
    observed_at, after, found = now(), None, []
    for _ in range(MAX_PAGES):
        types = {"prefix": "String!", "size": "Int!"}
        values: dict[str, Any] = {"prefix": CLAUDE_PREFIX, "size": PAGE_SIZE}
        fields = _AUTHORS
        if after is None:
            fields = fields.replace(", after: $after", "")
        else:
            types["after"], values["after"] = "String!", after
        refs = _ask(repository, types, fields, values).get("refs") or {}
        for node in refs.get("nodes") or []:
            tip = (node or {}).get("target") or {}
            if session := author(tip.get("message") or ""):
                found.append(
                    {
                        "session_id": session,
                        "branch": CLAUDE_PREFIX.removeprefix("refs/heads/")
                        + node["name"],
                        "head": tip["oid"],
                        "committed_at": tip.get("committedDate"),
                    }
                )
        page = refs.get("pageInfo") or {}
        after = page.get("endCursor") if page.get("hasNextPage") else None
        if after is None:
            break
    found.sort(key=lambda one: (one["committed_at"] or "", one["branch"]), reverse=True)
    return {
        "observed_at": observed_at,
        "complete": after is None,
        "branches": found,
    }
