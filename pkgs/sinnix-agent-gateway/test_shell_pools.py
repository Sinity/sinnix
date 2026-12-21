"""Where shell.run places a command: only direct agent sessions are independent."""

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
    assert shell_pools.group(argv) == expected
