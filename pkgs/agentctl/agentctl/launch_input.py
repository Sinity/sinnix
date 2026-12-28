"""The launch input: the private JSON document a queued task is named by.

`launch.enqueue` writes it; `agentctl-run` reads it back and refuses anything
that is not this contract. The path is the only argument the task's command
carries, and a launch input may bound its own unit and nothing else.
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

from sinnix_lib.atomic import atomic_publish
from sinnix_lib.secrets import env_name_is_secret

from .assignments import AssignmentError
from .assignments import validate as validate_assignments
from .environment import valid_unset_name
from .limits import LAUNCH_INPUT_RESERVE_BYTES, MAX_LAUNCH_INPUT_BYTES, RESULT_KINDS

REQUIRED_FIELDS = (
    "job_id",
    "project_id",
    "operation",
    "argv",
    "environment",
    "working_directory",
    "timeout_seconds",
    "result_kind",
    "log_path",
)
# Safe group names include underscores used by project identifiers and landing pools.
POOL_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
# The unit settings agentctl passes through to `systemd-run -p`. Each one only
# bounds what the workload may consume or reach, so a launch input can limit
# its own task and nothing else: no capability, no credential, no execution
# setting is reachable from here.
UNIT_PROPERTIES = frozenset(
    {
        "MemoryMax",
        "MemoryHigh",
        "MemorySwapMax",
        "MemoryZSwapMax",
        "TasksMax",
        "CPUWeight",
        "IOWeight",
    }
)
UNIT_PROPERTY_VALUE = re.compile(r"(?:infinity|([0-9]+)([KMGTPE]?))\Z")
# An explicit finite memory ceiling also bounds total job memory.
SWAP_PROPERTY = "MemorySwapMax"
# Path settings: one absolute path per property, optionally `-`-prefixed so
# a missing path is ignored. `ReadWritePaths` only re-opens what a
# `ReadOnlyPaths` on a parent closed.
UNIT_PATH_PROPERTIES = frozenset(
    {"InaccessiblePaths", "ReadOnlyPaths", "ReadWritePaths"}
)
UNIT_PATH_VALUE = re.compile(r"-?/[^\x00-\x20:]+\Z")
UNIT_BANDWIDTH_PROPERTIES = frozenset({"IOReadBandwidthMax", "IOWriteBandwidthMax"})
UNIT_BANDWIDTH_VALUE = re.compile(r"/[^\x00-\x20:]+ [1-9][0-9]*[KMGTPE]?\Z")

# Every job's own scratch directory: created before the command, exported as
# `AGENTCTL_SCRATCH` and `TMPDIR`, then removed when its unit ends. It lives on
# the scratch filesystem, never in RAM: tests and builds can write gigabytes
# there, and files on a tmpfs stay charged to the pool's slice as shared
# memory until someone deletes them. The environment override exists so a
# test owns the root.
SCRATCH_KINDS = frozenset({"nvme"})
SCRATCH_ROOTS = {
    "nvme": (
        "AGENTCTL_NVME_SCRATCH_ROOT",
        "/mnt/nvme-1tb/development/scratch/agentctl",
    ),
}


class QueueInputError(ValueError):
    """The private launch input is absent, malformed, or not this contract."""


def secret_environment_dir() -> Path:
    """Where secret launch environment values live: never on persistent disk.

    Launch inputs persist under the state directory, which is backed up. The
    values of secret-named variables go to the user runtime directory (a
    tmpfs) instead, and the input keeps only their names.
    """
    configured = os.environ.get("AGENTCTL_SECRET_ENV_DIR")
    if configured:
        return Path(configured)
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime and Path(runtime).is_dir():
        return Path(runtime) / "agentctl" / "secret-env"
    return Path(f"/dev/shm/agentctl-{os.getuid()}") / "secret-env"


def _secret_environment_path(
    path: Path, value: Mapping[str, Any] | None = None
) -> Path:
    # The input records where its values went, so a runner whose own runtime
    # directory differs from the launcher's still finds them.
    recorded = (value or {}).get("secret_environment_path")
    if isinstance(recorded, str) and recorded:
        return Path(recorded)
    return secret_environment_dir() / f"{path.stem}.json"


def secret_environment(
    path: Path, value: Mapping[str, Any]
) -> tuple[dict[str, str], list[str]]:
    """The secret values a launch input names, and the names no longer held.

    A value is lost only when the runtime directory is: after a reboot the
    job runs without it.
    """
    names = value.get("secret_environment") or []
    if not names:
        return {}, []
    try:
        stored = json.loads(
            _secret_environment_path(path, value).read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    values = {name: stored[name] for name in names if isinstance(stored.get(name), str)}
    return values, [name for name in names if name not in values]


def supported_unit_property(value: object) -> bool:
    """Whether a launch input may set this on its own unit."""
    if not isinstance(value, str):
        return False
    name, separator, size = value.partition("=")
    if not separator:
        return False
    if name in UNIT_PROPERTIES:
        return UNIT_PROPERTY_VALUE.fullmatch(size) is not None
    if name in UNIT_PATH_PROPERTIES:
        return UNIT_PATH_VALUE.fullmatch(size) is not None
    if name in UNIT_BANDWIDTH_PROPERTIES:
        return UNIT_BANDWIDTH_VALUE.fullmatch(size) is not None
    return False


def _memory_limit_bytes(size: str) -> int:
    match = UNIT_PROPERTY_VALUE.fullmatch(size)
    if match is not None and match[1] is not None:
        digits = match[1].lstrip("0") or "0"
        if len(digits) <= 20:
            exponent = " KMGTPE".index(match[2] or " ")
            amount = int(digits) * 1024**exponent
            # systemd reserves UINT64_MAX for infinity.
            if amount < 2**64 - 1:
                return amount
    raise QueueInputError(
        "expected a finite byte count, optionally suffixed K, M, G, T, P or E"
    )


def excludes_swap(settings: Sequence[str]) -> bool:
    return "MemorySwapMax=0" in settings or any(
        p.startswith("MemoryMax=") and p != "MemoryMax=infinity" for p in settings
    )


def invocation_unit_limits(
    declared: Sequence[str], requested: Sequence[str]
) -> dict[str, int]:
    """Validate a caller's memory restrictions and normalize them to bytes.

    An explicit zero swap restriction matters only on an otherwise uncapped job.
    """
    limits: dict[str, int] = {}
    for setting in requested:
        name, _, size = setting.partition("=")
        if name == SWAP_PROPERTY:
            try:
                swap = _memory_limit_bytes(size)
            except QueueInputError as error:
                raise QueueInputError(f"--unit-limit {name}: {error}") from error
            if swap:
                raise QueueInputError("only MemorySwapMax=0 can disable swap")
            limits[name] = 0
            continue
        if name != "MemoryMax":
            raise QueueInputError("--unit-limit accepts MemoryMax")
        if name in limits:
            raise QueueInputError(f"duplicate --unit-limit for {name}")
        try:
            amount = _memory_limit_bytes(size)
        except QueueInputError as error:
            raise QueueInputError(f"--unit-limit {name}: {error}") from error
        if amount == 0:
            raise QueueInputError("--unit-limit MemoryMax must be positive")
        limits[name] = amount

    for setting in declared:
        name, _, size = setting.partition("=")
        if name in limits and size != "infinity":
            try:
                ceiling = _memory_limit_bytes(size)
            except QueueInputError as error:
                raise QueueInputError(f"descriptor {name}: {error}") from error
            if limits[name] > ceiling:
                raise QueueInputError(
                    f"--unit-limit {name} exceeds descriptor {setting}"
                )
    if "MemoryMax" in limits or excludes_swap(declared):
        limits.pop(SWAP_PROPERTY, None)
    return limits


def scratch_root(kind: str) -> Path | None:
    """The directory holding one tier's job-owned scratch, or None for an unknown tier."""
    declared = SCRATCH_ROOTS.get(kind)
    if declared is None:
        return None
    variable, default = declared
    return Path(os.environ.get(variable) or default)


def scratch_path(kind: str, job_id: str) -> Path:
    """Where the job ``job_id`` owns its scratch under ``kind``'s root."""
    root = scratch_root(kind)
    if root is None:
        raise QueueInputError(f"scratch kind must be one of {sorted(SCRATCH_KINDS)}")
    return root / job_id


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    # chmod updates metadata even when the directory already has this mode.
    if stat.S_IMODE(path.stat().st_mode) != 0o700:
        path.chmod(0o700)


def write_input(
    path: Path, document: Mapping[str, Any], *, submission: bool = False
) -> None:
    """Atomically publish a private input so acknowledgement cannot tear it.

    A `submission` must leave room under the read bound for the fields
    acknowledgement and cleanup add later; otherwise it is refused unwritten.

    A launch environment's secret-named values never reach this file: they go
    to the runtime directory and the input records their names.
    """
    _private_directory(path.parent)
    environment = document.get("environment")
    if isinstance(environment, Mapping):
        # An empty value holds nothing and records intent (a worker's blanked
        # GH_TOKEN), so it stays in the input.
        secrets = {
            key: item
            for key, item in environment.items()
            if isinstance(key, str) and env_name_is_secret(key) and item
        }
        if secrets:
            sidecar = _secret_environment_path(path, document)
            _private_directory(sidecar.parent)
            held = {}
            try:
                held = json.loads(sidecar.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
            if isinstance(held, dict):
                secrets = {**held, **secrets}
            atomic_publish(
                sidecar,
                json.dumps(secrets, sort_keys=True).encode(),
                fsync=False,
                mode=0o600,
            )
            document = {
                **document,
                "environment": {
                    key: item for key, item in environment.items() if key not in secrets
                },
                "secret_environment": sorted(
                    {*document.get("secret_environment", ()), *secrets}
                ),
                "secret_environment_path": str(sidecar),
            }
    # Serialize before publishing so malformed values leave an existing input
    # untouched.  launch inputs retain their crash-durable file and directory
    # fsync contract and private mode.
    payload = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    if (
        submission
        and len(payload) > MAX_LAUNCH_INPUT_BYTES - LAUNCH_INPUT_RESERVE_BYTES
    ):
        raise QueueInputError(
            f"launch input of {len(payload)} bytes exceeds the "
            f"{MAX_LAUNCH_INPUT_BYTES - LAUNCH_INPUT_RESERVE_BYTES}-byte submission bound"
        )
    atomic_publish(path, payload, fsync=True, mode=0o600)


def read_input(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as error:
        raise QueueInputError(f"launch input is unreadable: {error}") from error
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise QueueInputError("launch input is not JSON") from error
    if not isinstance(value, dict):
        raise QueueInputError("launch input is not an object")
    missing = [field for field in REQUIRED_FIELDS if field not in value]
    if missing:
        raise QueueInputError(f"launch input omits {', '.join(sorted(missing))}")
    argv = value["argv"]
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(item, str) for item in argv)
    ):
        raise QueueInputError("launch input argv must be a non-empty list of strings")
    environment = value["environment"]
    if not isinstance(environment, dict) or not all(
        isinstance(key, str) and isinstance(item, str)
        for key, item in environment.items()
    ):
        raise QueueInputError("launch input environment must be a string map")
    unset_names = value.get("unset_environment", [])
    if not isinstance(unset_names, list) or not all(
        valid_unset_name(name) for name in unset_names
    ):
        raise QueueInputError(
            "launch input unset_environment must be a list of variable names"
        )
    secret_names = value.get("secret_environment", [])
    if not isinstance(secret_names, list) or not all(
        isinstance(name, str) for name in secret_names
    ):
        raise QueueInputError("launch input secret_environment must be a list of names")
    secret_path = value.get("secret_environment_path")
    if secret_path is not None and (
        not isinstance(secret_path, str)
        or not PurePosixPath(secret_path).is_absolute()
        or Path(secret_path).name != f"{path.stem}.json"
    ):
        raise QueueInputError(
            "launch input secret_environment_path must name this input's values"
        )
    if value["result_kind"] not in RESULT_KINDS:
        raise QueueInputError(f"unknown result kind: {value['result_kind']!r}")
    timeout = value["timeout_seconds"]
    if (
        not isinstance(timeout, int)
        or isinstance(timeout, bool)
        or timeout < 0
        or (timeout == 0 and value.get("kind") != "declared-operation")
    ):
        raise QueueInputError(
            "launch input timeout_seconds must be positive, or zero for a declared operation"
        )
    pool = value.get("pool")
    if pool is not None and (
        not isinstance(pool, str) or POOL_NAME.fullmatch(pool) is None
    ):
        raise QueueInputError("launch input pool must be a lowercase pueue group name")
    properties = value.get("unit_properties")
    if properties is not None and (
        not isinstance(properties, list)
        or not all(supported_unit_property(item) for item in properties)
    ):
        raise QueueInputError(
            "launch input unit_properties must be "
            f"{'/'.join(sorted(UNIT_PROPERTIES | UNIT_PATH_PROPERTIES | UNIT_BANDWIDTH_PROPERTIES))} settings"
        )
    declared = value.get("assignments")
    if declared is not None:
        try:
            validate_assignments(declared)
        except AssignmentError as error:
            raise QueueInputError(f"launch input {error}") from error
    scratch = value.get("scratch")
    if not isinstance(scratch, dict):
        raise QueueInputError("launch input scratch must be an object")
    kind = scratch.get("kind")
    root = scratch_root(kind) if isinstance(kind, str) else None
    if root is None:
        raise QueueInputError(
            f"launch input scratch kind must be one of {sorted(SCRATCH_KINDS)}"
        )
    path = scratch.get("path")
    # The wrapper creates this directory and removes it afterwards, so a
    # path outside the tier's own root is refused rather than trusted.
    if (
        not isinstance(path, str)
        or not PurePosixPath(path).is_absolute()
        or Path(path).parent != root
    ):
        raise QueueInputError(f"launch input scratch path must be under {root}")
    return value
