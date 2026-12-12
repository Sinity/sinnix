from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

DEFAULT_PATH = "/run/current-system/sw/bin"
_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def valid_unset_name(name: object) -> bool:
    return isinstance(name, str) and _VARIABLE_NAME.fullmatch(name) is not None


def cargo_cache_root(source: Mapping[str, str] = os.environ) -> Path:
    return Path(
        source.get("SINNIX_CARGO_CACHE_ROOT", "/mnt/nvme-1tb/development/cargo")
    )


def managed_cargo_target(source: Mapping[str, str]) -> bool:
    """Recognize the selector's per-checkout slot even before its first build."""
    target = Path(source.get("CARGO_TARGET_DIR", ""))
    if target.name != "target" or not re.fullmatch("[0-9a-f]{32}", target.parent.name):
        return False
    # A long-lived caller can still have the previous host root.
    return any(
        target.parent.parent == cargo_cache_root(env) / str(os.getuid())
        for env in (source, os.environ)
    )


def build_environment(
    *,
    inherit: Iterable[str] = (),
    unset: Iterable[str] = (),
    values: Mapping[str, str] | None = None,
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build an env -i environment without conflating missing and empty values."""

    inherited = os.environ if source is None else source
    removed = set(unset)
    environment = {
        key: inherited[key]
        for key in inherit
        if key in inherited and key not in removed
    }
    if "PATH" not in removed and "PATH" not in environment:
        environment["PATH"] = inherited["PATH"] if "PATH" in inherited else DEFAULT_PATH
    for key, value in (values or {}).items():
        if key not in removed:
            environment[key] = value
    return environment
