"""One reading of a synthetic Codex Cloud thread, from a made-up program."""

from __future__ import annotations

import base64
import hashlib
import json
import struct
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agentctl import codex_history
from agentctl.cloud_archive import Log, Unread, deliver, finished
from agentctl.codex_history import fits, observed, records, typed

THREAD = "019b8d99-6900-7000-8000-000000000001"
OTHER = "019b8d99-6900-7000-8000-000000000002"

# --- the provider's encoding, as far as these tests need it ---


def varint(number: int) -> bytes:
    found = bytearray()
    while number > 127:
        found.append(number & 127 | 128)
        number >>= 7
    return bytes([*found, number])


def data(field: int, value: bytes | str) -> bytes:
    raw = value.encode() if isinstance(value, str) else value
    return varint(field << 3 | 2) + varint(len(raw)) + raw


def value(one: Any) -> bytes:
    """A `google.protobuf.Value`."""
    match one:
        case None:
            return bytes([1 << 3, 0])
        case bool():
            return bytes([4 << 3, one])
        case int() | float():
            return bytes([2 << 3 | 1]) + struct.pack("<d", one)
        case str():
            return data(3, one)
        case dict():
            members = (data(1, name) + data(2, value(x)) for name, x in one.items())
            return data(5, b"".join(data(1, member) for member in members))
    return data(6, b"".join(data(1, value(x)) for x in one))


ARGUMENTS = {"query": "Zażółć", "limit": 5, "deep": [{"a": None}, True, []]}
CONTENT = [{"type": "text", "text": "Two results"}]


def call(
    *,
    server: str = "codex_apps",
    tool: str = "notes__search",
    label: str = "search",
    arguments: Any = ARGUMENTS,
    content: Any = CONTENT,
    structured: Any = None,
    more: bytes = b"",
) -> bytes:
    """An MCP call as the provider was seen to store it."""
    result = data(2, b"".join(data(1, value(block)) for block in content))
    if structured is not None:
        result += data(3, value(structured))
    return b"".join(
        [
            data(1, data(1, label)),
            data(2, arguments if isinstance(arguments, bytes) else value(arguments)),
            data(5, "call-1"),
            data(10, result),
            data(11, server),
            data(13, tool),
            more,
        ]
    )


def record(raw: bytes, ordinal: int = 2, **changes: Any) -> dict[str, Any]:
    return {
        "turn_id": "turn-1",
        "ordinal": ordinal,
        "category": "mcp",
        "started_at_ms": 30,
        "completed_at_ms": None,
        "bytes": len(raw),
        "provider_tool_base64": base64.b64encode(raw).decode(),
    } | changes


# --- one reading ---


def entry(item: dict[str, Any], *times: int | None, **more: Any) -> dict[str, Any]:
    started, completed = times or (None, None)
    return {
        "turn_id": "turn-1",
        "started_at_ms": started,
        "completed_at_ms": completed,
        "item": item,
    } | more


ENTRIES = [
    entry({"type": "user", "id": "u1", "client_id": None, "content": [{"text": "Hi"}]}),
    entry(
        {
            "type": "command",
            "id": "c1",
            "command": "true",
            "cwd": "/workspace",
            "output": None,
            "duration_ms": None,
            "exit_code": None,
            "source": "Agent",
            "status": "InProgress",
        },
        10,
        20,
    ),
    entry({"type": "unsupported"}, 30, None, unsupported_category="mcp"),
    entry({"type": "not_exported", "id": "r1"}),
    entry({"type": "unsupported"}, 40, 50, unsupported_category="web_search"),
    entry({"type": "unsupported"}, unsupported_category=None),
    entry({"type": "assistant", "id": "a1", "text": "Private text", "phase": None}),
]
SEARCH = record(
    b"\x0a\x01x", 4, category="web_search", started_at_ms=40, completed_at_ms=50
)


def history(entries: list = ENTRIES, **changes: Any) -> dict[str, Any]:
    turn = {
        "id": "turn-1",
        "status": "Completed",
        "started_at": 1,
        "completed_at": 2,
        "duration_ms": 1000,
        "error": None,
    }
    return {
        "schema": "codex-typed-history/1",
        "provider": "codex",
        "session_id": THREAD,
        "version": "rust-v0.180.0",
        "turns": [turn],
        "items": entries,
    } | changes


def opaque(tools: list, **changes: Any) -> dict[str, Any]:
    return {
        "schema": "codex-cloud-opaque-tools/1",
        "provider": "codex",
        "session_id": THREAD,
        "version": "rust-v0.180.0",
        "history_length": len(ENTRIES),
        "items": tools,
    } | changes


def line(one: Any) -> bytes:
    return json.dumps(one, ensure_ascii=False).encode() + b"\n"


@pytest.fixture
def program(tmp_path: Path) -> Callable[..., list[Log]]:
    """Read through a program that prints this and ends like that."""

    def run(
        *printed: Any, status: int = 0, raw: bytes | None = None, **report: Any
    ) -> list[Log]:
        out = b"".join(map(line, printed)) if raw is None else raw
        counts = {
            "outcome": "read",
            "turns": len(printed[0]["turns"]) if printed else 0,
            "items": len(printed[0]["items"]) if printed else 0,
            "tools": len(printed[1]["items"]) if len(printed) > 1 else 0,
            "running": False,
        }
        (tmp_path / "out").write_bytes(out)
        (tmp_path / "err").write_bytes(b"noise\n" + line(counts | report))
        script = tmp_path / "codex-cloud-history"
        script.write_text(
            f'#!/bin/sh\necho "$@" >{tmp_path}/arguments\ncat {tmp_path}/out\n'
            f"cat {tmp_path}/err >&2\nexit {status}\n"
        )
        script.chmod(0o700)
        return codex_history.read(str(script), THREAD, 20)

    return run


def test_a_reading_gives_the_history_and_its_tool_calls(program, tmp_path) -> None:
    before = datetime.now(UTC)
    raw = call(structured={"n": 1.5})
    printed = history(), opaque([record(raw), SEARCH])
    base, tools, calls = program(*printed, questions=1, unlisted=2)

    assert (tmp_path / "arguments").read_text() == THREAD + "\n"
    # Byte for byte what the program gave.
    assert base.content.bytes() == line(printed[0])
    assert tools.content.bytes() == line(printed[1])
    assert json.loads(calls.content.bytes()) == {
        "schema": "codex-mcp-observed/1",
        "provider": "codex",
        "session_id": THREAD,
        "version": "rust-v0.180.0",
        "status": "inferred_fields",
        "items": [
            {
                "turn_id": "turn-1",
                "ordinal": 2,
                "category": "mcp",
                "started_at_ms": 30,
                "completed_at_ms": None,
                "bytes": len(raw),
                "tool_sha256": hashlib.sha256(raw).hexdigest(),
                "server": "codex_apps",
                "tool": "notes__search",
                "tool_label": "search",
                "candidate_id": "call-1",
                "arguments": ARGUMENTS,
                "content": CONTENT,
                "structured": {"n": 1.5},
            }
        ],
        "refused": 0,
    }
    for one in (base, tools, calls):
        assert (one.provider, one.session_id, one.suffix) == ("codex", THREAD, ".jsonl")
        assert before <= one.retrieved_at <= datetime.now(UTC)
        assert one.content.bytes().count(b"\n") == 1
        assert one.about["client"] == {
            "name": "codex-cloud-client",
            "version": "rust-v0.180.0",
        }
    assert "base_digest" not in base.about
    assert (
        tools.about["base_digest"]
        == calls.about["base_digest"]
        == f"sha256:{base.digest}"
    )
    assert base.about["method"] == "codex-typed-history"
    # What is only marked in it keeps it from being called complete.
    assert "completeness" not in base.about
    said = base.about["evidence"]
    assert "All pages of turns and entries were read" in said
    assert "do not type: mcp 1, unknown 1, web_search 1" in said.replace("does", "do")
    assert "structured questions, which are left out: 1." in said
    assert "Entries of turns that the provider did not list: 2." in said
    assert "Private" not in json.dumps([one.about for one in (base, tools, calls)])


def test_a_thread_without_tool_calls_has_one_file(program) -> None:
    (base,) = program(history([ENTRIES[0]]))
    assert base.about["running"] is None


def test_a_message_that_the_library_cannot_type_is_named(program) -> None:
    lost = entry({"type": "unsupported"}, unsupported_category="user_message_unparsed")
    (base,) = program(history([lost]))
    assert "The text of a user message" in base.about["evidence"]


def test_running_is_said_beside_the_history_and_not_in_it(program) -> None:
    (base,) = program(history([ENTRIES[0]]), running=True)
    assert base.about["running"] is True
    assert b"running" not in base.content.bytes()
    turn = history()["turns"][0] | {"status": "InProgress"}
    (base,) = program(history([ENTRIES[0]], turns=[turn]))
    assert base.about["running"] is True


@pytest.mark.parametrize(
    "status, report, reason, stops",
    [
        (1, {"scope": "thread", "reason": "not_found"}, "not_found", False),
        (1, {"scope": "thread", "reason": "too_many_pages"}, "too_many_pages", False),
        (3, {"scope": "reader", "reason": "signed_out"}, "signed_out", True),
        (3, {"scope": "reader", "reason": "rate_limited"}, "rate_limited", True),
        # Only a fixed word may leave here, and an unclear end stops everything.
        (3, {"scope": "reader", "reason": "Token abc"}, "reader_failed", True),
        (101, {}, "reader_failed", True),
    ],
)
def test_a_failure_is_a_reason_and_not_an_empty_history(
    program, status, report, reason, stops
) -> None:
    outcome = {"outcome": "failed"} if report else {}
    with pytest.raises(Unread) as caught:
        program(status=status, **outcome, **report)
    assert (caught.value.reason, caught.value.stops) == (reason, stops)


def broken(**changes: Any) -> dict[str, Any]:
    return entry({"type": "assistant", "id": "a", "text": "", "phase": None}) | changes


@pytest.mark.parametrize(
    "printed, report, reason",
    [
        ([history(version="rust-v0.181.0")], {}, "other_version"),
        ([history(session_id=OTHER)], {}, "unreadable_history"),
        ([history(schema="codex-typed-history/2")], {}, "unreadable_history"),
        ([history()], {"items": 8}, "unreadable_history"),
        ([history()], {"tools": 1}, "unreadable_history"),
        (
            [history([broken(item={"type": "new", "id": "n"})])],
            {},
            "unreadable_history",
        ),
        ([history([broken(item={"type": "user"})])], {}, "unreadable_history"),
        ([history([broken(started_at_ms="soon")])], {}, "unreadable_history"),
        ([history([broken(unsupported_category="mcp")])], {}, "unreadable_history"),
        ([history([])], {}, "unreadable_history"),
        ([history(turns=history()["turns"] * 2)], {}, "unreadable_history"),
        ([history(), opaque([SEARCH], session_id=OTHER)], {}, "unreadable_history"),
        ([history(), opaque([record(call(), 3)])], {}, "unreadable_history"),
    ],
)
def test_nothing_is_taken_that_is_not_exactly_this_thread(
    program, printed, report, reason
) -> None:
    with pytest.raises(Unread) as caught:
        program(*printed, **report)
    assert caught.value.reason == reason
    assert "Private" not in repr(caught.value.__cause__)


def test_a_cut_output_is_no_history(program) -> None:
    whole = line(history())
    for raw in (whole[:-2], whole[: len(whole) // 2], b""):
        with pytest.raises(Unread, match="unreadable_history"):
            program(raw=raw, turns=1, items=len(ENTRIES), tools=0)


def test_a_program_that_is_missing_or_hangs(tmp_path) -> None:
    with pytest.raises(Unread, match="reader_not_started") as caught:
        codex_history.read(str(tmp_path / "absent"), THREAD, 5)
    assert caught.value.stops
    slow = tmp_path / "slow"
    slow.write_text("#!/bin/sh\necho Private\nexec sleep 30\n")
    slow.chmod(0o700)
    with pytest.raises(Unread, match="too_slow") as caught:
        codex_history.read(str(slow), THREAD, 0.2)
    assert not caught.value.stops
    assert caught.value.__suppress_context__  # it would hold the output


# --- where a record belongs ---


def test_a_record_that_moved_does_not_fit() -> None:
    known = typed(line(history()))
    good = record(call())
    assert fits([good, SEARCH], known)
    for wrong in (
        good | {"ordinal": 5},  # an untyped entry at another time
        good | {"ordinal": 1},
        good | {"ordinal": len(ENTRIES)},
        good | {"ordinal": -5},
        good | {"ordinal": True},
        good | {"turn_id": "turn-2"},
        good | {"started_at_ms": 31},
        good | {"completed_at_ms": 60},
        good | {"category": "dynamic_tool"},
        {name: good[name] for name in good if name != "completed_at_ms"},
    ):
        assert not fits([SEARCH, wrong], known)
    assert not fits([good, good], known)


def test_an_older_history_without_categories_is_checked_by_place() -> None:
    plain = [
        {name: one[name] for name in one if name != "unsupported_category"}
        for one in ENTRIES
    ]
    known = typed(line(history(plain)))
    assert fits([record(call()), SEARCH], known)
    assert not fits([record(call(), 4)], known)


def test_files_from_before_this_reader_are_read_like_new_ones(program) -> None:
    """They have the same list and fewer fields around it."""
    printed = opaque([record(call()), SEARCH])
    base, tools, calls = program(history(), printed)
    known = typed(base.content.bytes())
    made = json.loads(calls.content.bytes())
    for schema, new, names in (
        ("codex-cloud-opaque-tools/1", tools, ("session_id", "history_length")),
        ("codex-mcp-observed/1", calls, ("session_id", "provider", "status")),
    ):
        whole = json.loads(new.content.bytes())
        older = {name: whole[name] for name in ("schema", *names, "items")}
        # Indented, or without a line end: the bytes are not part of the shape.
        found = records(json.dumps(older, indent=1).encode(), schema)
        assert found == records(new.content.bytes(), schema) == (THREAD, whole["items"])
        assert found[1] and fits(found[1], known)
    assert set(made) - {"schema", "session_id", "provider", "status", "items"} == {
        *("version", "refused")
    }


@pytest.mark.parametrize(
    "bad",
    [
        {"schema": "codex-cloud-opaque-tools/2"},
        {"provider": "claude"},
        {"items": None, "tools": [SEARCH]},
        {"items": SEARCH},
        {"items": [1]},
        {"session_id": None},
    ],
)
def test_a_tool_file_of_another_shape_is_an_error(bad) -> None:
    with pytest.raises(ValueError):
        records(line(opaque([SEARCH]) | bad), "codex-cloud-opaque-tools/1")
    with pytest.raises(ValueError):
        records(line([SEARCH]), "codex-cloud-opaque-tools/1")


# --- the strict decoder ---

MEMBER = data(1, data(1, "a") + data(2, value(1)))
NESTED: Any = "end"
for _ in range(80):
    NESTED = [NESTED]


@pytest.mark.parametrize(
    "raw",
    [
        call(server="another"),
        call(label="find"),
        call(arguments=["no", "object"]),
        call(content=[]),
        call(content=[{"text": "no type"}]),
        call(content=["no object"]),
        call(arguments={"deep": NESTED}),
        call(arguments={"n": float("nan")}),
        call(more=data(13, "a second name")),
        call(more=varint(12 << 3 | 3)),  # a group
        call()[:-1],
        call() + b"\x80",
        call().replace(b"notes", b"\xff\xfe\xff\xfe\xff"),
        data(1, data(1, "search")),
        b"",
        # One key twice, a key alone, a map or list with another kind of member,
        # two values in the place of one, a value of an unknown type.
        call(arguments=data(5, MEMBER * 2)),
        call(arguments=data(5, data(1, data(1, "a")))),
        call(arguments=data(5, MEMBER + data(2, "more"))),
        call(arguments=value({"a": 1}) + value({"b": 1})),
        call(arguments=data(5, data(1, data(1, "a") + data(2, data(6, bytes(2)))))),
        call(arguments=data(5, data(1, data(1, "a") + data(2, data(7, "new"))))),
        call(arguments=data(5, data(1, data(1, "a") + data(2, bytes([4 << 3, 2]))))),
    ],
)
def test_another_shape_is_refused_and_counted(raw: bytes) -> None:
    assert observed([record(raw)]) == ([], 1)


def test_the_encoding_of_these_tests_is_the_decoders() -> None:
    """Otherwise the refusals above could have another cause."""
    ((one,), refused) = observed([record(call(arguments=data(5, MEMBER)))])
    assert (one["arguments"], refused) == ({"a": 1}, 0)


def test_fields_that_nobody_knows_are_left_alone() -> None:
    (one,), refused = observed(
        [record(call(more=data(20, "new") + bytes([12 << 3, 1]))), SEARCH]
    )
    assert (one["arguments"], one["structured"], refused) == (ARGUMENTS, None, 0)
    assert observed([record(b"") | {"provider_tool_base64": "no base64!"}]) == ([], 1)


def test_a_refused_call_stays_in_the_undecoded_file(program) -> None:
    odd = call(server="another")
    _, tools, calls = program(history(), opaque([record(odd)]))
    kept = json.loads(tools.content.bytes())["items"]
    assert base64.b64decode(kept[0]["provider_tool_base64"]) == odd
    found = json.loads(calls.content.bytes())
    assert (found["items"], found["refused"]) == ([], 1)
    assert "Calls: 0. Refused for another shape: 1." in calls.about["evidence"]


# --- delivery ---


def test_only_a_changed_history_is_a_new_snapshot(program, tmp_path) -> None:
    """The tool calls are the same bytes, and belong to the longer history too."""
    root = tmp_path / "snapshots"
    tools = opaque([record(call()), SEARCH])
    first = deliver(root, program(history(), tools))
    assert len(first) == 3
    assert deliver(root, program(history(), tools)) == []

    longer = [*ENTRIES, entry({"type": "not_exported", "id": "r2"})]
    second = deliver(root, program(history(longer), tools))
    assert len(second) == 3
    assert deliver(root, program(history(longer), tools)) == []
    there = finished(root, "codex", THREAD)
    assert set(there) == {*first, *second}
    for names in (first, second):
        base, *rest = [there[name] for name in names]
        assert {one["base_digest"] for one in rest} == {base["digest"]}
