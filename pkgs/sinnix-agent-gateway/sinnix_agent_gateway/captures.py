from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sinnix_lib.layout import ACTIVITY_LANES, capture_lane_path

from .config import GatewayConfig


class CaptureInventoryUnavailableError(RuntimeError):
    """The capture authority could not be read or interpreted."""


@dataclass(frozen=True)
class CaptureLane:
    """One runtime-declared capture lane and its exact native contract."""

    name: str
    path: Path
    native_contract: str
    root: Path | None = None
    native_lane: str | None = None

    @property
    def progress_path(self) -> Path | None:
        if self.native_contract == "sinnix-capture-v1-sidecar":
            if self.root is None or self.native_lane is None:
                return None
            return self.path / f"{self.native_lane}-index.jsonl"
        if self.path.is_file():
            return self.path
        return None


def capture_lanes(runtime_inventory: Path) -> dict[str, CaptureLane]:
    """Resolve progress files using the declared paths and native layout.

    A direct file has its own timestamp. A directory only has a known
    progress record when the shared layout resolves to the same lane.
    """
    try:
        inventory = json.loads(runtime_inventory.read_text())
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise CaptureInventoryUnavailableError(
            f"capture runtime inventory unavailable: {error}"
        ) from error
    if not isinstance(inventory, dict) or not isinstance(
        inventory.get("captures"), list
    ):
        raise CaptureInventoryUnavailableError(
            "capture runtime inventory must contain a captures list"
        )
    captures = inventory["captures"]
    declarations: dict[str, Path] = {}
    for row in captures:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        path = row.get("path")
        if not isinstance(name, str) or not name or not isinstance(path, str):
            continue
        lane_path = Path(path)
        if not lane_path.is_absolute():
            continue
        declarations[name] = lane_path
    lanes: dict[str, CaptureLane] = {}
    for name, lane_path in declarations.items():
        native_lane = lane_path.name
        root = lane_path.parent
        for identity, relative in ACTIVITY_LANES.items():
            parts = Path(relative).parts
            if lane_path.parts[-len(parts) :] == parts:
                native_lane = identity
                root = lane_path.parents[len(parts) - 1]
                break
        # A retired flat path must not inherit another directory’s progress.
        matches_owner = capture_lane_path(root, native_lane) == lane_path
        index_path = lane_path / f"{native_lane}-index.jsonl"
        if matches_owner and index_path.is_file():
            lanes[name] = CaptureLane(
                name=name,
                path=lane_path,
                native_contract="sinnix-capture-v1-sidecar",
                root=root,
                native_lane=native_lane,
            )
        else:
            lanes[name] = CaptureLane(
                name=name,
                path=lane_path,
                native_contract="runtime-declared-path",
            )
    return lanes


class CaptureService:
    """Report lane freshness from metadata without reading capture contents."""

    def __init__(self, config: GatewayConfig):
        self.config = config

    def _lane(self, name: str) -> CaptureLane:
        try:
            return capture_lanes(self.config.runtime_inventory)[name]
        except KeyError as exc:
            raise ValueError(
                "capture lane is not declared by runtime inventory"
            ) from exc

    def lane(self, name: str) -> dict[str, Any]:
        """Return one canonical lane's inventory-derived native contract."""
        lane = self._lane(name)
        return {
            "ref": f"sinnix://captures/{name}",
            "name": lane.name,
            "path": str(lane.path),
            "native_contract": lane.native_contract,
            **(
                {"capture_root": str(lane.root), "native_lane": lane.native_lane}
                if lane.root is not None
                else {}
            ),
        }

    def freshness(self, name: str) -> dict[str, Any]:
        """Return freshness from the lane's actual capture progress record."""
        lane = self._lane(name)
        progress_path = lane.progress_path
        if progress_path is None:
            return {
                "available": False,
                "reason": "capture lane has no admitted progress record",
                "lane": name,
            }
        try:
            stat = progress_path.stat()
        except FileNotFoundError:
            return {
                "available": False,
                "reason": "capture progress record is missing",
                "lane": name,
                "progress_path": str(progress_path),
            }
        mtime = stat.st_mtime
        return {
            "available": True,
            "lane": name,
            "progress_path": str(progress_path),
            "mtime": mtime,
            "mtime_ns": stat.st_mtime_ns,
            "size": stat.st_size,
        }
