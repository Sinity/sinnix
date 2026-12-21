"""Human output fits the terminal it is written to, and pipes keep one row per line."""

from __future__ import annotations

import io
from datetime import UTC, datetime

import pytest
from agentctl import agents, build_output, operator_view, owners, style
from agentctl.operator_view import DETAIL, WRAP, table

WIDTHS = (80, 120, 160)
SESSION = "claude-code:e7339e03-84ad-4b6c-9753-8605156557aa"
CHECKOUT = "/mnt/fixture/development/worktree/maintenance-seal-checkout"


@pytest.fixture(autouse=True)
def plain(monkeypatch):
    monkeypatch.delenv("COLUMNS", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")


def owner(name, *, claims=(), state="working", session=SESSION, cwd=CHECKOUT):
    return {
        "owner": name,
        "harness": "claude",
        "attached": 0,
        "state": state,
        "activity_age_seconds": 300,
        "claims": list(claims),
        "scope": "brief",
        "session": session,
        "cwd": cwd,
    }


def busy():
    return [
        owner(
            "maint-backup",
            claims=[
                "fixture-gxn3",
                "fixture-wne87.35",
                "fixture-wne87.6",
                "fixture-abcde.12",
            ],
        ),
        owner("maint-output", claims=["fixture-xsdtv"]),
        owner("maint-idle", state="waiting at the workspace trust prompt"),
        owner("scout", claims=[], session=None),
        owner("codex-one", session="codex:01a293cb-dd9f-70c3-a8b8-4aa3dcb5e56b"),
    ]


def widest(text):
    return max(style.width(line) for line in text.split("\n"))


@pytest.mark.parametrize("width", WIDTHS)
def test_busy_owner_listing_fits_and_keeps_references_whole(width):
    text = agents.render_listing(busy(), width=width)
    lines = text.split("\n")

    assert widest(text) <= width
    # The heading is one line naming the primary columns.
    assert lines[0].split()[:6] == [
        "owner",
        "CLI",
        "clients",
        "state",
        "last",
        "claims",
    ]
    # Each exact reference is whole on one physical line.
    for reference in (SESSION, CHECKOUT, "codex:01a293cb-dd9f-70c3-a8b8-4aa3dcb5e56b"):
        assert any(reference in line for line in lines)
    for claim in (
        "fixture-gxn3",
        "fixture-wne87.35",
        "fixture-wne87.6",
        "fixture-abcde.12",
    ):
        assert any(claim in line for line in lines)
    # Each owner begins its own row at the left margin.
    starts = [
        line.split()[0] for line in lines[1:-1] if line and not line.startswith(" ")
    ]
    assert starts == [row["owner"] for row in busy()]


def test_claims_continue_aligned_under_their_column():
    text = agents.render_listing(busy(), width=80)
    lines = text.split("\n")
    column = lines[0].index("claims")
    first = next(i for i, line in enumerate(lines) if line.startswith("maint-backup"))
    assert lines[first][column:].startswith("fixture-gxn3,")
    continued = lines[first + 1]
    assert continued[:column].strip() == ""
    assert continued[column:].startswith("fixture-")


def test_detail_lines_are_labelled_and_absent_values_are_skipped():
    text = agents.render_listing(busy(), width=80)
    assert f"session  {SESSION}" in text
    assert f"checkout {CHECKOUT}" in text
    scout = text.split("\n").index(
        next(line for line in text.split("\n") if line.startswith("scout"))
    )
    following = text.split("\n")[scout + 1]
    assert "session" not in following and "checkout" in following


def test_wide_terminal_keeps_every_owner_on_one_line():
    rows = busy()
    text = agents.render_listing(rows, width=400)
    assert len(text.split("\n")) == len(rows) + 2  # heading, rows, hint
    assert widest(text) <= 400


def test_a_pipe_keeps_the_unbounded_layout():
    rows = busy()
    text = agents.render_listing(rows, width=None)
    assert len(text.split("\n")) == len(rows) + 2
    assert all(SESSION in line or "-" in line for line in text.split("\n")[1:-1])


def test_empty_listing_and_table():
    assert agents.render_listing([], width=80).startswith("No live owners.")
    assert table(("id", "label"), [], width=80) == "id  label"


def test_colour_does_not_count_toward_width(monkeypatch):
    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("FORCE_COLOR", "1")
    text = agents.render_listing(busy(), width=80)
    assert "\x1b[" in text
    assert widest(text) <= 80
    # A wrapped painted cell repaints each fragment and resets it.
    for line in text.split("\n"):
        assert line.count("\x1b[0m") >= line.count("\x1b[") // 2


def test_unicode_display_width():
    assert style.width("日本語") == 6
    assert style.width("é") == 1
    assert style.width("\x1b[1mab\x1b[0m") == 2
    text = table(("name", "note"), [("日本", "x"), ("ab", "y")], width=None)
    one, two = text.split("\n")[1:]
    assert style.width(one.split("x")[0]) == style.width(two.split("y")[0])


def test_wrap_column_never_cuts_a_word_and_honours_the_header():
    rows = [("op", "a description that goes on for quite a while with words")]
    text = table(("operation", "description"), rows, fit={1: WRAP}, width=40)
    assert widest(text) <= 40
    words = " ".join(line[11:] for line in text.split("\n")[1:]).split()
    assert words == rows[0][1].split()


def test_keep_columns_never_change():
    rows = [("x" * 50, "y" * 50)]
    assert table(("a", "b"), rows, width=60) == table(("a", "b"), rows, width=None)


def test_detail_moves_rightmost_first():
    rows = [("id-1", "short", "/a/long/path/" + "p" * 40, "/another/" + "q" * 40)]
    text = table(
        ("id", "state", "first", "second"), rows, fit={2: DETAIL, 3: DETAIL}, width=80
    )
    heading = text.split("\n")[0]
    assert "first" in heading and "second" not in heading
    assert widest(text) <= 80


def test_columns_follow_terminal_or_explicit_request(monkeypatch):
    assert style.columns(io.StringIO()) is None
    monkeypatch.setenv("COLUMNS", "97")
    assert style.columns(io.StringIO()) == 97


def test_flow_folds_clauses_without_splitting_them():
    job = {
        "task_id": 22699,
        "label": "fixture:check_focused",
        "phase": "running",
        "started_at": "2026-12-20T22:20:00+00:00",
        "project_root": "/mnt/fixture/development/project/fixture/repo",
        "descriptor_path": "/mnt/fixture/development/project/fixture/repo/.agentctl/project.toml",
        "working_directory": CHECKOUT,
        "timeout_seconds": 6376,
        "queue": {"group": "disposable", "reason": "running"},
    }
    line = operator_view.Output(as_json=False).job_line(job)
    for width in WIDTHS:
        folded = style.flow(line, width)
        assert widest(folded) <= max(
            width, style.width("  workspace " + CHECKOUT + ";")
        )
        assert CHECKOUT in folded
        assert folded.replace(";\n  ", "; ") == line


def test_flow_leaves_pipes_alone():
    assert style.flow("a; b; c", None) == "a; b; c"


@pytest.mark.parametrize("width", WIDTHS)
def test_jobs_table_moves_cwd_under_the_row(width, monkeypatch):
    rows = [
        {
            "task_id": 22690 + n,
            "label": "fixture:test_package",
            "group": "disposable",
            "phase": "dependency-failed" if n == 2 else "running",
            # Another day's start carries its date: the widest stamp.
            "started_at": "2026-09-03T22:12:00+00:00",
            "exit_code": None,
            "path": CHECKOUT + f"-{n}",
        }
        for n in range(3)
    ]
    monkeypatch.setenv("COLUMNS", str(width))
    output = operator_view.Output(as_json=False)
    # Ages are relative to the clock: pin it so the age column stays fixed.
    output.now = datetime(2026, 9, 5, 1, 0, tzinfo=UTC)
    text = output.jobs_table(rows)
    assert widest(text) <= width
    for row in rows:
        assert any(row["path"] in line for line in text.split("\n"))


def test_jobs_table_in_a_pipe_has_one_line_per_job():
    rows = [
        {"task_id": n, "label": "fixture:x", "phase": "running", "path": CHECKOUT}
        for n in range(3)
    ]
    assert len(operator_view.Output(as_json=False).jobs_table(rows).split("\n")) == 4


@pytest.mark.parametrize("width", WIDTHS)
def test_build_output_report_wraps_its_state(width):
    listing = {
        "worktrees": [
            {
                "name": "fixture-counters",
                "bytes": 0,
                "outputs": [],
                "last_used_at": "2026-12-20T21:09:00+00:00",
                "idle_days": 0.0,
                "live": [
                    "4 process(es) work here (first pid 1026547)",
                    "job #22688 fixture:lint running",
                    "job #22689 fixture:focused running",
                    "job #22690 fixture:focused running",
                ],
            }
        ]
    }
    text = build_output.render_report(listing, width=width)
    assert widest(text) <= width
    assert "job #22690 fixture:focused running" in " ".join(text.split())


def test_owner_report_keeps_paths_whole():
    path = "/mnt/fixture/scratch/claude/" + "-mnt-fixture-project-repo/" + "a" * 36
    listing = {
        "sections": {
            "scratch": [
                {
                    "path": path,
                    "owner": "session " + "a" * 36,
                    "state": "session stopped without ending; kept until resumed and ended",
                }
            ]
        },
        "unowned": 0,
    }
    text = owners.render(listing, width=100)
    assert f"  {path}" in text.split("\n")
    assert widest(text) <= 100


def test_a_reference_wider_than_the_terminal_stays_whole():
    path = "/mnt/fixture/" + "deep/" * 30
    text = agents.render_listing([owner("solo", cwd=path)], width=80)
    assert any(line.endswith(path) for line in text.split("\n"))
