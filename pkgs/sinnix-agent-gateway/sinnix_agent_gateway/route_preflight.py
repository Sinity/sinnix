from __future__ import annotations

import json
from typing import Any, Callable

from .captures import (
    CaptureInventoryUnavailableError,
    capture_lanes,
)
from .config import GatewayConfig
from .owner_execution import (
    EnvironmentProfile,
    ExecutionProfile,
    ExecutionResult,
    OwnerExecution,
    OwnerRoute,
)


class GatewayRoutePreflight:
    """Probe bounded direct owner routes without returning owner payloads."""

    def __init__(
        self, config: GatewayConfig, execution: OwnerExecution | None = None
    ) -> None:
        self.config = config
        self.execution = execution or OwnerExecution()

    def _probe(
        self,
        name: str,
        command: list[str],
        route: OwnerRoute,
        decoder: str,
        decode: Callable[[ExecutionResult], Any],
        valid: Callable[[Any], bool],
        timeout_seconds: int = 5,
        max_stdout_bytes: int = 16_384,
    ) -> dict[str, Any]:
        result = self.execution.run(
            command,
            ExecutionProfile(
                route=route,
                timeout_seconds=timeout_seconds,
                max_stdout_bytes=max_stdout_bytes,
            ),
        )
        evidence = {
            "route": name,
            "command": list(result.command),
            "decoder": decoder,
            "timeout_seconds": timeout_seconds,
            "stdout_bytes": len(result.stdout),
            "stderr_bytes": len(result.stderr),
            "exit_status": result.exit_status,
        }
        if result.failure_class is not None:
            return {
                **evidence,
                "status": (
                    "unavailable"
                    if result.failure_class.startswith("command_unavailable:")
                    or result.failure_class.startswith("environment_unavailable:")
                    else "degraded"
                ),
                "failure_class": result.failure_class,
            }
        try:
            payload = decode(result)
        except json.JSONDecodeError:
            return {
                **evidence,
                "status": "degraded",
                "failure_class": "malformed_output",
            }
        if not valid(payload):
            return {
                **evidence,
                "status": "degraded",
                "failure_class": "unexpected_output_shape",
            }
        return {**evidence, "status": "pass"}

    @staticmethod
    def _is_json_object(value: Any, key: str) -> bool:
        return isinstance(value, dict) and key in value

    def _capture_probe(self) -> dict[str, Any]:
        try:
            lanes = capture_lanes(self.config.runtime_inventory)
        except CaptureInventoryUnavailableError as error:
            return {
                "route": "capture.roots",
                "status": "unavailable",
                "failure_class": "capture_inventory_unavailable",
                "detail": str(error),
            }
        if not lanes:
            return {
                "route": "capture.roots",
                "status": "unavailable",
                "failure_class": "capture_lane_unavailable",
            }

        # Discover sidecars by metadata alone. Neither a route check nor a
        # wait needs to read a capture payload or scan the index.
        roots = sorted(
            {str(lane.root) for lane in lanes.values() if lane.root is not None}
        )
        if not roots:
            return {
                "route": "capture.roots",
                "status": "unavailable",
                "failure_class": "no_admitted_sidecar_lane",
            }
        return {"route": "capture.roots", "status": "pass", "probed_roots": roots}

    def run(self) -> dict[str, Any]:
        routes = [
            self._probe(
                "machine.observe",
                [
                    self.config.observe_command,
                    "--format",
                    "json",
                    "--section",
                    "pressure",
                    "--limit",
                    "1",
                ],
                OwnerRoute("machine-observe", EnvironmentProfile.USER_BUS_OPTIONAL),
                "json_object_with_schema",
                ExecutionResult.decode_json,
                lambda value: self._is_json_object(value, "schema"),
            ),
            self._probe(
                # Exercises the same route and environment profile that
                # machine.units.* uses for scope="user", so a pass here means
                # that action can reach the user manager.
                "machine.units.user",
                [
                    self.config.systemctl_command,
                    "--user",
                    "show",
                    "--property=Version",
                    "--no-pager",
                ],
                OwnerRoute("machine-units", EnvironmentProfile.USER_BUS),
                "non_empty_text",
                ExecutionResult.decode_json_or_text,
                lambda value: isinstance(value, str) and value.startswith("Version="),
            ),
            self._capture_probe(),
            self._probe(
                "desktop.hypr",
                [self.config.hypr_control_command, "screenshot-probe"],
                OwnerRoute("desktop-hypr", EnvironmentProfile.WAYLAND),
                "json_object_with_focused",
                ExecutionResult.decode_json,
                lambda value: self._is_json_object(value, "focused"),
            ),
            self._probe(
                "desktop.screenshot",
                [self.config.screenshot_control_command, "probe"],
                OwnerRoute("desktop-screenshot", EnvironmentProfile.WAYLAND),
                "json_object_with_tools",
                ExecutionResult.decode_json,
                lambda value: self._is_json_object(value, "tools"),
            ),
            self._probe(
                "terminal.kitty",
                [self.config.kitty_control_command, "list", "--json"],
                OwnerRoute("terminal-kitty", EnvironmentProfile.TERMINAL),
                "json_list",
                ExecutionResult.decode_json,
                lambda value: isinstance(value, list),
                # A kitty inventory costs roughly 4 KiB per OS window, so a
                # 16 KiB bound truncates the JSON during ordinary desktop use
                # and reports a reachable terminal as degraded.
                max_stdout_bytes=262_144,
            ),
            self._probe(
                "browser.chrome",
                [self.config.chrome_control_command, "status"],
                OwnerRoute("browser-chrome"),
                "json_object_with_browser",
                ExecutionResult.decode_json,
                lambda value: self._is_json_object(value, "Browser"),
            ),
        ]
        if any(
            server.get("brokered") for server in self.config.mcp_broker_servers.values()
        ):
            environment, missing = self.execution.environment_for(
                OwnerRoute("mcp-user-bus", EnvironmentProfile.USER_BUS)
            )
            routes.append(
                {
                    "route": "mcp.user_bus",
                    "status": "pass" if missing is None else "degraded",
                    "failure_class": (
                        None if missing is None else "user_bus_environment_missing"
                    ),
                    "dbus_session_bus_address": "DBUS_SESSION_BUS_ADDRESS"
                    in environment,
                    "xdg_runtime_dir": "XDG_RUNTIME_DIR" in environment,
                }
            )
        return {
            "status": (
                "ready"
                if all(row["status"] == "pass" for row in routes)
                else "degraded"
            ),
            "routes": routes,
        }
