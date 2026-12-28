"""Where shell.run places a command: direct sessions and host controls are independent."""

import pytest
from sinnix_agent_gateway import shell_pools


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["claude", "-p", "review the diff"], "codex"),
        (["/run/current-system/sw/bin/codex", "exec", "x"], "codex"),
        (["pi", "-p", "x"], "codex"),
        (["claude"], "codex"),
        # The launcher's own helper invocations are not sessions.
        (["codex", "--version"], "disposable"),
        (["claude", "--help"], "disposable"),
        (["codex", "app-server", "proxy"], "disposable"),
        # Scripts and wrappers are ordinary disposable commands.
        (["bash", "-lc", "claude -p review"], "disposable"),
        (["env", "X=1", "codex", "exec", "x"], "disposable"),
        (["rg", "claude", "docs"], "disposable"),
        (["make", "all"], "disposable"),
    ],
)
def test_group_follows_the_launched_program(argv: list[str], expected: str) -> None:
    assert shell_pools.placement(argv) == (expected, None)


@pytest.mark.parametrize(
    "argv",
    [
        ["agentctl", "start", "fixture", "worker", "--brief", "read a file"],
        ["agentctl", "agent", "identify"],
        ["agentctl", "cloud", "codex", "fixture", "--brief", "review the change"],
        ["agentctl", "cloud", "claude", "fixture", "--dry-run"],
        ["agentctl", "cloud", "status"],
        ["agentctl", "ls"],
        ["agentctl", "job", "list", "--active"],
        ["agentctl", "job", "get", "42"],
        ["bash", "-c", "agentctl start fixture worker --brief 'read a file'"],
    ],
)
def test_owner_control_does_not_wait_for_a_measurement(argv: list[str]) -> None:
    group, host = shell_pools.placement(argv)
    assert group == "codex" and host and host[0] == "agentctl"


@pytest.mark.parametrize(
    "argv",
    [
        ["agentctl", "job", "start", "fixture", "compile"],
        ["bash", "-c", "agentctl ls; make"],
        ["bash", "-c", "agentctl ls | head"],
        ["bash", "-c", "agentctl start fixture owner --brief $(cat file)"],
        ["bash", "-c", "agentctl ls >out"],
        ["bash", "-c", "agentctl start '"],
        ["bash", "-c", "agentctl ls", "extra"],
    ],
)
def test_scripts_and_builds_still_yield(argv: list[str]) -> None:
    assert shell_pools.placement(argv) == ("disposable", None)
