import json

import pytest
from conftest import page
from sinnix_chrome_control import cdp


def request_ids(state):
    return [request["id"] for request in state.read()["requests"]]


def assert_valid_ids(state):
    assert all(1 <= value <= 2**31 - 1 for value in request_ids(state))


def assert_rules_cleaned(state):
    current = state.read()
    assert current["rules_disabled"] and not current["rules"]


def test_request_ids_wrap_inside_signed_32_bits(monkeypatch):
    monkeypatch.setattr(cdp, "_sequence", cdp.REQUEST_ID_MAX - 1)
    assert [cdp.next_request_id() for _ in range(3)] == [cdp.REQUEST_ID_MAX, 1, 2]


@pytest.mark.parametrize("provider", ["lua", "hyprlang"])
@pytest.mark.parametrize("scenario", ["match", "event-first", "delayed"])
def test_agent_window_parks_before_navigating(fake, run, provider, scenario):
    fake.set(provider=provider, scenario=scenario)
    status, out, err = run("agent-window", "--url", "https://example.test")
    assert status == 0, err
    assert json.loads(out) == {
        "id": "agent-target",
        "url": "https://example.test",
        "parked": True,
        "workspace": "agentbrowser",
        "show_with": "F7",
    }
    state = fake.read()
    assert state["navigated"] == "https://example.test"
    assert not state["stolen"]
    assert state["focus_actions"] == []
    assert not any(call.startswith("dispatch") for call in state["hyprctl"])
    assert "agent-target" in state["targets"]
    assert_rules_cleaned(fake)
    assert_valid_ids(fake)


def rolled_back(state):
    current = state.read()
    assert "agent-target" not in current["targets"]
    assert current["closed"] == ["agent-target"]
    assert "navigated" not in current
    assert_rules_cleaned(state)


def test_missing_response_times_out_and_rolls_back(fake, run):
    fake.set(scenario="missing")
    status, _, err = run("agent-window", "--url", "https://example.test")
    assert status == cdp.TIMED_OUT
    assert "timed out waiting for CDP response" in err
    # The close request also goes unanswered; the marker still names it.
    current = fake.read()
    assert any(r["method"] == "Target.closeTarget" for r in current["requests"])
    assert_rules_cleaned(fake)
    assert_valid_ids(fake)


@pytest.mark.parametrize(
    "layout",
    [
        {"map": False},
        {"floating": True},
        {"pinned": True},
        {"fullscreen": 1},
        {"visible": True},
    ],
)
def test_unverified_placement_closes_only_the_created_target(fake, run, layout):
    page(fake, "operator-tab", "operator page")
    fake.set(**layout)
    status, _, err = run("agent-window", "--url", "https://example.test")
    assert status == 1
    assert "not verified on agentbrowser" in err or "compositor state changed" in err
    rolled_back(fake)
    assert "operator-tab" in fake.read()["targets"]


def test_operator_disappearing_aborts_before_navigation(fake, run):
    fake.set(operator_disappears=True)
    status, _, err = run("agent-window", "--url", "https://example.test")
    assert status == 1
    assert (
        "compositor state changed after CDP target creation" in err
        or "focused compositor client disappeared after CDP target creation" in err
    )
    rolled_back(fake)


def test_focus_moved_by_creation_is_returned_to_the_operator(fake, run):
    fake.set(focus_change=True)
    status, out, err = run("agent-window", "--url", "https://example.test")
    assert status == 0, err
    state = fake.read()
    assert state["active_window"] == "0xoperator"
    assert state["focus_actions"] == [
        'hl.dispatch(hl.dsp.focus({ window = "address:0xoperator" }))'
    ]
    assert state["closed"] == []
    assert_rules_cleaned(fake)


def test_agent_window_requires_a_focused_operator_client(fake, run):
    fake.set(active_window=None)
    status, _, err = run("agent-window")
    assert status == 1
    assert "requires a live Hyprland compositor with a focused operator client" in err
    assert fake.read()["requests"] == []


def test_without_rules_creation_steals_focus(fake):
    """The fixture reproduces the activation the guard rules prevent."""
    browser = cdp.browser_ws_url()
    cdp.send(
        browser,
        "Target.createTarget",
        {"url": "data:text/html,<title>x</title>", "newWindow": True},
    )
    state = fake.read()
    assert state["stolen"] and state["active_window"] == "0xagent"


def test_toggle_agent_workspace(fake, run):
    assert run("toggle-agent-workspace")[0] == 0
    fake.set(active_workspace="agentbrowser")
    assert run("toggle-agent-workspace")[0] == 0
    assert fake.read()["focus_actions"] == [
        'hl.dispatch(hl.dsp.focus({ workspace = "name:agentbrowser" }))',
        'hl.dispatch(hl.dsp.focus({ workspace = "previous" }))',
    ]


def test_inject_text_inserts_exact_text_once(fake, run, tmp_path):
    page(fake)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text(
        'Unicode: żółw 🤖; quotes: "hello"; literal: $() `cmd`\n' + "0" * 6000 + "\n\n"
    )
    status, out, err = run(
        "inject-text",
        "agent-target",
        "--selector",
        "[contenteditable=true]",
        "--text-file",
        str(prompt),
    )
    assert (status, out) == (0, "ok\n"), err
    state = fake.read()
    assert state["inserted"] == prompt.read_text()
    assert [r["method"] for r in state["requests"]] == [
        "Runtime.evaluate",
        "Input.insertText",
    ]

    fake.set(requests=[])
    assert run("inject-text", "agent-target", "--text", "direct: żółw 🤖\n")[0] == 0
    assert fake.read()["inserted"] == "direct: żółw 🤖\n"

    fake.set(requests=[], focus_result=False)
    status, _, err = run(
        "inject-text", "agent-target", "--selector", "#missing", "--text", "x"
    )
    assert status == 1 and "text target could not be focused" in err
    assert [r["method"] for r in fake.read()["requests"]] == ["Runtime.evaluate"]

    fake.set(insert_error=True)
    status, out, err = run("inject-text", "agent-target", "--text", "x")
    assert (status, out) == (1, "") and "fixture insertion rejected" in err


@pytest.mark.parametrize(
    "arguments",
    [
        ["--text", "x", "--text-file", "PROMPT"],
        ["--text-file", "MISSING"],
        ["--text-file", "EMPTY"],
    ],
)
def test_inject_text_rejects_invalid_input_before_cdp(fake, run, tmp_path, arguments):
    page(fake)
    (tmp_path / "prompt").write_text("x")
    (tmp_path / "empty").write_text("")
    names = {"PROMPT": "prompt", "MISSING": "missing", "EMPTY": "empty"}
    arguments = [str(tmp_path / names[a]) if a in names else a for a in arguments]
    assert run("inject-text", "agent-target", *arguments)[0] == 2
    assert fake.read()["requests"] == []


@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "scrolled",
        "offscreen",
        "hidden",
        "disabled",
        "covered",
        "missing",
        "protocol",
    ],
)
def test_click_geometry(fake, run, tmp_path, case):
    page(fake)
    fake.set(click_case=case)
    status, out, err = run("click", "agent-target", "--selector", "#target")
    mouse = [
        r for r in fake.read()["requests"] if r["method"] == "Input.dispatchMouseEvent"
    ]
    if case in ("normal", "scrolled", "offscreen"):
        assert status == 0, err
        assert out == "clicked: #target at (20, 25)\n"
        assert [m["params"]["type"] for m in mouse] == ["mousePressed", "mouseReleased"]
        assert all((m["params"]["x"], m["params"]["y"]) == (20, 25) for m in mouse)
        assert case != "offscreen" or (tmp_path / "scrolled").exists()
    elif case == "protocol":
        assert status == 1 and "fixture mouse rejected" in err and "clicked:" not in out
        assert len(mouse) == 1
    else:
        assert status == 1 and mouse == []


def test_listing_status_info_and_close(fake, run):
    page(fake, "A" * 32, "First\ttab")
    status, out, _ = run("status")
    assert status == 0 and json.loads(out)["Browser"] == "Fixture/1.0"
    status, out, _ = run("list-tabs")
    assert out.splitlines() == [
        "PAGE_ID\tTITLE\tURL\tTYPE",
        f"{'A' * 32}\tFirst\\ttab\thttps://fixture.test/\tpage",
    ]
    status, out, _ = run("list", "--json")
    assert json.loads(out) == [
        {
            "id": "A" * 32,
            "title": "First\ttab",
            "url": "https://fixture.test/",
            "type": "page",
        }
    ]
    status, out, _ = run("info", "first")
    assert json.loads(out)["id"] == "A" * 32
    status, out, _ = run("close", "A" * 32)
    assert json.loads(out) == {"id": "A" * 32, "closed": True}
    assert run("info", "A" * 32)[0] == 1


def test_unreachable_browser(monkeypatch, run):
    monkeypatch.setenv("CDP_PORT", "9")
    status, _, err = run("status")
    assert status == 1 and err.strip() == "unavailable: http://127.0.0.1:9"


def test_invalid_timeout_and_unknown_command(monkeypatch, run):
    monkeypatch.setenv("SINNIX_CDP_TIMEOUT_SEC", "0")
    assert run("status")[0] == 2
    monkeypatch.setenv("SINNIX_CDP_TIMEOUT_SEC", "5")
    status, _, err = run("no-such-command")
    assert status == 2 and err.startswith("unknown command: no-such-command")


def test_evaluate_follows_jq_alternatives(fake, run):
    page(fake)
    fake.set(evaluate_result={"result": {"type": "object", "value": {"a": [1]}}})
    assert (
        run("evaluate", "agent-target", "--js", "x")[1]
        == '{\n  "a": [\n    1\n  ]\n}\n'
    )
    fake.set(
        evaluate_result={
            "result": {"type": "object", "subtype": "error"},
            "exceptionDetails": {
                "text": "Uncaught",
                "lineNumber": 0,
                "exception": {"description": "Error: boom"},
            },
        }
    )
    status, out, err = run("evaluate", "agent-target", "--js", "x")
    assert (status, out, err) == (1, "", "Error: boom  (line 0)\n")


def test_await_times_out_with_124(fake, run):
    page(fake)
    fake.set(evaluate_result={"result": {"type": "boolean", "value": False}})
    status, _, err = run(
        "await", "agent-target", "--js", "x", "--timeout-sec", "0", "--interval-ms", "1"
    )
    assert status == 124 and "await timed out after 0s" in err
    fake.set(evaluate_result={"result": {"type": "string", "value": "ready"}})
    assert run("wait-selector", "agent-target", "--selector", "main")[1] == "ready\n"


def test_background_tab_and_extension(fake, run, tmp_path):
    status, out, _ = run("new-tab", "--background", "--url", "https://example.test")
    assert json.loads(out) == {
        "id": "background-tab",
        "title": "",
        "url": "https://example.test",
        "background": True,
    }
    status, _, err = run("load-extension", "--path", str(tmp_path))
    assert status == 1 and "has no manifest.json" in err
    (tmp_path / "manifest.json").write_text("{}")
    status, out, _ = run("load-extension", "--path", str(tmp_path))
    assert json.loads(out) == {"id": "extension-id", "path": str(tmp_path)}
