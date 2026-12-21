from __future__ import annotations

import json
import time
from typing import Any

from .artifacts import ArtifactService
from .config import GatewayConfig
from .owner_execution import (
    EnvironmentProfile,
    ExecutionProfile,
    OwnerExecution,
    OwnerRoute,
)


class ObserveService:
    _ARRAY_OPERATIONS = {
        "units": "systemd_units",
        "workloads": "workload_rows",
        "slices": "resource_slices",
        "blocked_tasks": "blocked_tasks",
    }
    _SECTION_OPERATIONS = {
        "overview": (
            "sections",
            "live_pressure",
            "system_generation",
            "storage",
            "below",
        ),
        "pressure": ("live_pressure",),
        "runtime_inventory": ("runtime_inventory",),
        "gateway": ("agent_gateway",),
        "browser": ("chrome_io",),
        "storage": ("storage",),
        "ingestion": ("polylogue_status",),
    }

    def __init__(
        self,
        config: GatewayConfig,
        artifacts: ArtifactService | None = None,
    ):
        self.config = config
        self.artifacts = artifacts or ArtifactService(config)
        self.execution = OwnerExecution()

    def _collector_bound(self) -> int:
        return min(max(self.config.max_result_bytes * 8, 1_048_576), 8_388_608)

    def _collect_report(
        self, operation: str, cursor: int = 0, page_limit: int = 100
    ) -> dict[str, Any]:
        timeout_seconds = 20
        result = self.execution.run(
            [
                self.config.observe_command,
                # The collector gives optional probes only the time left
                # before this call's timeout and reports what it omitted.
                "--deadline",
                str(time.time() + timeout_seconds),
                "--format",
                "json",
                "--limit",
                "20",
                "--section",
                operation,
                "--cursor",
                str(cursor),
                "--page-limit",
                str(page_limit),
            ],
            ExecutionProfile(
                route=OwnerRoute(
                    "machine-observe", EnvironmentProfile.USER_BUS_OPTIONAL
                ),
                timeout_seconds=timeout_seconds,
                max_stdout_bytes=self._collector_bound(),
            ),
        )
        if result.failure_class == "command_timeout":
            return {
                "available": False,
                "failure_class": "collector_timeout",
                "reason": "sinnix-observe timed out",
                "command": list(result.command),
            }
        if result.failure_class == "command_output_bound":
            return {
                "available": False,
                "failure_class": "collector_response_bound",
                "reason": "sinnix-observe exceeded collector bound",
                "command": list(result.command),
            }
        if result.failure_class is not None:
            return {
                "available": False,
                "failure_class": "collector_failed",
                "reason": result.stderr_excerpt() or "sinnix-observe failed",
                "command": list(result.command),
            }
        try:
            return {"available": True, "report": result.decode_json()}
        except json.JSONDecodeError:
            return {
                "available": False,
                "failure_class": "malformed_report",
                "reason": "sinnix-observe returned malformed JSON",
                "command": list(result.command),
            }

    def _within_response_bound(
        self, response: dict[str, Any], *, artifact_on_overflow: bool = False
    ) -> dict[str, Any]:
        encoded = json.dumps(response, separators=(",", ":")).encode()
        if len(encoded) <= self.config.max_result_bytes:
            return response
        if not artifact_on_overflow:
            return {
                "available": False,
                "failure_class": "response_bound",
                "reason": "selected machine response exceeded response bound",
            }
        artifact = self.artifacts.register_json(
            response,
            kind="machine-query",
            owner_id="machine",
            source="sinnix-observe",
            target={"operation": response.get("operation")},
        )
        return {
            "available": True,
            "operation": response.get("operation"),
            "source": response.get("source", {}),
            "truncated": True,
            "artifact": artifact,
        }

    def machine_query(
        self, operation: str, cursor: int = 0, limit: int = 100
    ) -> dict[str, Any]:
        if cursor < 0:
            raise ValueError("cursor must be non-negative")
        if limit < 1 or limit > 500:
            raise ValueError("limit must be 1-500")
        available = self._ARRAY_OPERATIONS | self._SECTION_OPERATIONS
        if operation not in available:
            raise ValueError(
                f"unknown machine operation {operation!r}; available: {sorted(available)}"
            )
        if operation not in self._ARRAY_OPERATIONS and cursor:
            raise ValueError("cursor is only valid for array machine operations")
        if operation in self._ARRAY_OPERATIONS:
            key = self._ARRAY_OPERATIONS[operation]
            page_limit = limit
            while True:
                collected = self._collect_report(operation, cursor, page_limit)
                if collected["available"]:
                    break
                if (
                    collected.get("failure_class") != "collector_response_bound"
                    or page_limit == 1
                ):
                    return collected
                page_limit = max(1, page_limit // 2)
            report = collected["report"]
            source = {
                "schema": report.get("schema"),
                "generated_at": report.get("generated_at"),
                "window": report.get("window"),
            }
            page = report.get(key)
            if not isinstance(page, dict):
                return {
                    "available": False,
                    "failure_class": "malformed_report",
                    "reason": f"sinnix-observe section {key} is not a page",
                }
            rows = page.get("rows")
            total = page.get("total")
            next_cursor = page.get("next_cursor")
            if (
                not isinstance(rows, list)
                or not isinstance(total, int)
                or not isinstance(page.get("cursor"), int)
                or page["cursor"] != cursor
                or (next_cursor is not None and not isinstance(next_cursor, int))
            ):
                return {
                    "available": False,
                    "failure_class": "malformed_report",
                    "reason": f"sinnix-observe section {key} has an invalid page",
                }

            # The collector result is one observation. Trim its selected rows
            # locally so response sizing does not rerun that observation.
            def response_for(count: int) -> dict[str, Any]:
                selected_next_cursor = cursor + count
                return {
                    "available": True,
                    "operation": operation,
                    "source": source,
                    "total": total,
                    "cursor": cursor,
                    "next_cursor": (
                        selected_next_cursor if selected_next_cursor < total else None
                    ),
                    "rows": rows[:count],
                }

            low, high = 0, len(rows)
            while low < high:
                middle = (low + high + 1) // 2
                if (
                    len(
                        json.dumps(response_for(middle), separators=(",", ":")).encode()
                    )
                    <= self.config.max_result_bytes
                ):
                    low = middle
                else:
                    high = middle - 1
            if rows and low == 0:
                return {
                    "available": False,
                    "failure_class": "response_bound",
                    "reason": "one machine row exceeded response bound",
                }
            return self._within_response_bound(response_for(low))
        collected = self._collect_report(operation)
        if not collected["available"]:
            return collected
        report = collected["report"]
        source = {
            "schema": report.get("schema"),
            "generated_at": report.get("generated_at"),
            "window": report.get("window"),
        }
        keys = self._SECTION_OPERATIONS[operation]
        response = {
            "available": True,
            "operation": operation,
            "source": source,
            "sections": {key: report.get(key) for key in keys},
        }
        return self._within_response_bound(response, artifact_on_overflow=True)

    def gateway_status(
        self,
        live_manifest_hash: str,
        transport: str = "stdio",
    ) -> dict[str, Any]:
        inventory_available = self.config.runtime_inventory.is_file()
        approved_hash = None
        if self.config.package_manifest_path is not None:
            try:
                artifact = json.loads(self.config.package_manifest_path.read_text())
                approved_hash = artifact.get("manifest", {}).get("sha256")
            except (OSError, ValueError):
                approved_hash = None
        return {
            "status": "ready",
            "tool_manifest_hash": live_manifest_hash,
            "package_manifest_hash": approved_hash,
            "runtime_inventory": "available" if inventory_available else "unavailable",
            "transport": transport,
        }
