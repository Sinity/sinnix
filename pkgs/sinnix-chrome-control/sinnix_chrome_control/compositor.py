"""Hyprland access for agent windows: state snapshots, rules and focus.

The agent workspace is an inactive named workspace. A special workspace is an
overlay and cannot be the isolation boundary: shown, it hides every ordinary
workspace. The name and the F7 binding must match
modules/features/desktop/hyprland/{rules,bindings}.nix.
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import subprocess
import time
from typing import Any

from .cdp import Failure

AGENT_CLASSES = "^(google-chrome|google-chrome-unstable|chromium-browser|Chromium)$"
RULE = "windowrule[sinnix-agent-window-guard]"
LUA_DISABLE = (
    "if sinnix_agent_window_guard ~= nil then "
    "sinnix_agent_window_guard:set_enabled(false); sinnix_agent_window_guard = nil end"
)
SUMMON_BINDING = "F7"


def agent_workspace() -> str:
    return os.environ.get("SINNIX_AGENT_BROWSER_WORKSPACE") or "agentbrowser"


def lua_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _environment() -> dict[str, str]:
    # A wrapped caller's library path must not reach the compositor client.
    environment = dict(os.environ)
    environment.pop("LD_LIBRARY_PATH", None)
    return environment


def find_hyprctl() -> str | None:
    """The first hyprctl that sees a running compositor instance."""
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        user = str(os.getuid())
    for candidate in (
        shutil.which("hyprctl"),
        f"/etc/profiles/per-user/{user}/bin/hyprctl",
        "/run/current-system/sw/bin/hyprctl",
    ):
        if not candidate or not os.access(candidate, os.X_OK):
            continue
        try:
            listed = subprocess.run(
                [candidate, "instances", "-j"],
                capture_output=True,
                text=True,
                env=_environment(),
                timeout=5,
            ).stdout
            if json.loads(listed or "[]"):
                return candidate
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
    return None


class Hyprctl:
    def __init__(self, executable: str):
        self.executable = executable

    def run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.executable, *arguments],
            capture_output=True,
            text=True,
            env=_environment(),
            timeout=10,
        )

    def text(self, *arguments: str) -> str:
        return self.run(*arguments).stdout.strip()

    def json(self, *arguments: str) -> Any:
        result = self.run(*arguments)
        if result.returncode:
            return None
        try:
            return json.loads(result.stdout)
        except ValueError:
            return None

    def clients(self) -> list[dict[str, Any]]:
        value = self.json("clients", "-j")
        return value if isinstance(value, list) else []

    def active_address(self) -> str | None:
        value = self.json("activewindow", "-j")
        return value.get("address") if isinstance(value, dict) else None

    def state(self) -> dict[str, Any]:
        monitors = self.json("monitors", "-j")
        return {
            "active_window": {"address": self.active_address()},
            "active_workspaces": [
                {
                    "monitor": monitor.get("name"),
                    "workspace": (monitor.get("activeWorkspace") or {}).get("name"),
                }
                for monitor in (monitors if isinstance(monitors, list) else [])
            ],
        }

    def provider(self) -> str:
        value = self.json("-j", "status")
        return (value or {}).get("configProvider") or ""


class Transaction:
    """Compositor side of one agent-window creation.

    The guard rules are installed before CDP creates the target, so the new
    Chrome client maps on the hidden workspace without activation; the helper
    never focuses or moves a live client after creation. Any change to the
    operator's focus or visible workspaces aborts the transaction.
    """

    def __init__(self, hyprctl: Hyprctl):
        self.hyprctl = hyprctl
        self.focus_before: str | None = None
        self.state_before: dict[str, Any] | None = None
        self.provider: str | None = None
        self.rules_installed = False

    def record(self) -> None:
        self.state_before = self.hyprctl.state()
        self.focus_before = self.state_before["active_window"]["address"]

    def focused_client_present(self) -> bool:
        return any(
            c.get("address") == self.focus_before for c in self.hyprctl.clients()
        )

    def restore_focus(self) -> None:
        """Return focus to the operator's client if only focus moved."""
        if not self.focus_before or not self.state_before:
            return
        if not self.focused_client_present():
            return
        current = self.hyprctl.state()
        if current["active_window"]["address"] == self.focus_before:
            return
        if current["active_workspaces"] != self.state_before["active_workspaces"]:
            return
        window = lua_quote(f"address:{self.focus_before}")
        self.hyprctl.text("eval", f"hl.dispatch(hl.dsp.focus({{ window = {window} }}))")
        for _ in range(10):
            if self.hyprctl.active_address() == self.focus_before:
                return
            time.sleep(0.05)

    def assert_unchanged(self, phase: str) -> None:
        current = self.hyprctl.state()
        if current != self.state_before:
            self.restore_focus()
            current = self.hyprctl.state()
        if current != self.state_before:
            raise Failure(
                f"compositor state changed {phase}: before={_compact(self.state_before)} "
                f"after={_compact(current)}"
            )
        if self.focus_before and not self.focused_client_present():
            raise Failure(
                f"focused compositor client disappeared {phase}: address={self.focus_before}"
            )

    def clear_stale_rules(self) -> None:
        provider = self.hyprctl.provider()
        if provider == "hyprlang":
            self.hyprctl.text("keyword", f"{RULE}:enable", "false")
        elif provider == "lua":
            self.hyprctl.text("eval", LUA_DISABLE)
        else:
            raise Failure(
                f"unsupported Hyprland config provider: {provider or 'unknown'}"
            )

    def install_rules(self) -> None:
        provider = self.hyprctl.provider()
        target = f"name:{agent_workspace()} silent"
        if provider == "hyprlang":
            for field, value in (
                ("match:class", AGENT_CLASSES),
                ("workspace", target),
                ("tile", "true"),
                ("no_initial_focus", "true"),
                ("focus_on_activate", "false"),
                ("suppress_event", "activate activatefocus"),
                ("enable", "true"),
            ):
                self.hyprctl.text("keyword", f"{RULE}:{field}", value)
        elif provider == "lua":
            name = lua_quote(f"sinnix-agent-window-guard-{os.getpid()}")
            self.hyprctl.text(
                "eval",
                f"sinnix_agent_window_guard = hl.window_rule({{name = {name}, "
                f"match = {{initial_class = {lua_quote(AGENT_CLASSES)}}}, "
                f"workspace = {lua_quote(target)}, tile = true, no_initial_focus = true, "
                "focus_on_activate = false, suppress_event = 'activate activatefocus'})",
            )
        else:
            raise Failure(
                f"unsupported Hyprland config provider: {provider or 'unknown'}"
            )
        self.provider = provider
        self.rules_installed = True

    def disable_rules(self) -> None:
        if not self.rules_installed:
            return
        if self.provider == "hyprlang":
            output = self.hyprctl.text("keyword", f"{RULE}:enable", "false")
        else:
            output = self.hyprctl.text("eval", LUA_DISABLE)
        if output not in ("ok", ""):
            raise Failure("failed to disable temporary agent-window compositor rules")
        self.rules_installed = False


def _compact(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def toggle_agent_workspace() -> None:
    executable = find_hyprctl()
    if executable is None:
        raise Failure("hyprctl unavailable")
    hyprctl = Hyprctl(executable)
    active = (hyprctl.json("activeworkspace", "-j") or {}).get("name")
    workspace = agent_workspace()
    target = lua_quote("previous" if active == workspace else f"name:{workspace}")
    result = hyprctl.run(
        "eval", f"hl.dispatch(hl.dsp.focus({{ workspace = {target} }}))"
    )
    print(result.stdout, end="")
    if result.returncode:
        raise Failure(result.stderr.strip() or None, result.returncode)
