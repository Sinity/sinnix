"""Where agentctl finds its projects and saved job output.

The host renders `/etc/sinnix/agentctl.json`; `AGENTCTL_CONFIG` overrides the
path for tests and checkouts under development. Absent both, the defaults
below describe this workstation.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from .exclusion import INDEPENDENT, ROLES
from .launch_input import POOL_NAME, supported_unit_property
from .limits import MAX_DECLARED_OPERATION_TIMEOUT_SECONDS, valid_timeout_seconds
from .projects import (
    ProjectAdapter,
    ProjectCatalog,
    ProjectConfigError,
    ProjectOperation,
    load_project_adapter,
)

DEFAULT_CONFIG_PATH = Path("/etc/sinnix/agentctl.json")


class ConfigError(ValueError):
    """The configuration file exists but cannot be read as this contract."""


@dataclass(frozen=True)
class OperationSettings:
    """How this host runs one project's operation, over its descriptor.

    A descriptor says what an operation does; the pool it queues in, its
    deadline and its unit limits are this host's scheduling. Unset fields
    keep the descriptor's value.
    """

    pool: str | None = None
    timeout_seconds: int | None = None
    unit_properties: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Config:
    project_roots: tuple[Path, ...]
    event_spool: Path
    state_dir: Path
    agentctl_executable: str
    private_project_catalog: Path | None = None
    pools: Mapping[str, int] = field(default_factory=dict)
    # Every declared pool has its own agent-ctl-<pool>.slice; the host's
    # declaration also decides which of those slices oomd watches.
    # How each declared pool meets a measurement (exclusion.py).
    pool_measurement: Mapping[str, str] = field(default_factory=dict)
    disposable_pools: frozenset[str] = frozenset()
    # Limits every job of a pool's unit gets before its own unit_properties,
    # so one runaway job is reclaimed or killed inside its own unit.
    pool_unit_properties: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # The file this configuration was read from. Every task agentctl queues
    # carries it as AGENTCTL_CONFIG, so the agentctl calls inside a task read
    # the same projects, state directory and event spool as the one that
    # queued it.
    config_path: Path | None = None
    inherited_environment: Mapping[str, str] = field(default_factory=dict)
    # project id -> operation name -> this host's settings for it.
    operations: Mapping[str, Mapping[str, OperationSettings]] = field(
        default_factory=dict
    )

    @property
    def inputs_dir(self) -> Path:
        return self.state_dir / "inputs"

    @property
    def jobs_dir(self) -> Path:
        return self.state_dir / "jobs"

    def catalog(self, *, tolerant: bool = True) -> ProjectCatalog:
        return ProjectCatalog(self.project_roots, tolerant=tolerant)


def default_state_dir() -> Path:
    base = Path(
        os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    )
    return base / "agentctl"


def _default(state_dir: Path | None = None) -> Config:
    return Config(
        project_roots=(),
        event_spool=Path("/realm/state/agentctl/events.jsonl"),
        state_dir=state_dir or default_state_dir(),
        agentctl_executable="/run/current-system/sw/bin/agentctl",
        private_project_catalog=None,
    )


def _paths(value: Any, field: str) -> tuple[Path, ...]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.startswith("/") for item in value
    ):
        raise ConfigError(f"{field} must be a list of absolute paths")
    return tuple(Path(item) for item in value)


def _parallel(name: str, value: Any) -> int:
    """A group's width; 0 is Pueue's unlimited."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ConfigError(f"pools.{name} must be a width, or 0 for no limit")
    return value


def _pools(value: Any) -> tuple[dict[str, int], dict[str, str], frozenset[str]]:
    """Queue widths, measurement roles and interruptible work."""
    if value is None:
        return {}, {}, frozenset()
    if not isinstance(value, Mapping):
        raise ConfigError("pools must map a pueue group name to its declaration")
    parsed: dict[str, int] = {}
    roles: dict[str, str] = {}
    for name, declaration in value.items():
        if not isinstance(name, str) or POOL_NAME.fullmatch(name) is None:
            raise ConfigError(f"pools has an invalid pueue group name: {name!r}")
        if not isinstance(declaration, Mapping):
            raise ConfigError(f"pools.{name} must be an object with `parallel`")
        # A binary older than its configuration (a shell started before an
        # activation) must keep working: an unknown field is a warning.
        unknown = set(declaration) - {"parallel", "disposable", "measurement"}
        if unknown:
            print(
                f"agentctl: pools.{name}: ignoring unknown field(s): "
                + ", ".join(sorted(unknown)),
                file=sys.stderr,
            )
        parsed[name] = _parallel(name, declaration.get("parallel"))
        if not isinstance(declaration.get("disposable", False), bool):
            raise ConfigError(f"pools.{name}.disposable must be a boolean")
        role = declaration.get("measurement", INDEPENDENT)
        if role not in ROLES:
            raise ConfigError(
                f"pools.{name}.measurement must be one of " + ", ".join(sorted(ROLES))
            )
        roles[name] = role
    return parsed, roles, frozenset(k for k, v in value.items() if v.get("disposable"))


def _operation_settings(
    value: Any, pools: Mapping[str, int]
) -> dict[str, dict[str, OperationSettings]]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError("operations must map project ids to their operations")
    parsed: dict[str, dict[str, OperationSettings]] = {}
    for project_id, operations in value.items():
        if not isinstance(project_id, str) or not project_id.isidentifier():
            raise ConfigError(f"operations has an invalid project id: {project_id!r}")
        if not isinstance(operations, Mapping):
            raise ConfigError(f"operations.{project_id} must map operation names")
        rows: dict[str, OperationSettings] = {}
        for name, settings in operations.items():
            where = f"operations.{project_id}.{name}"
            if not isinstance(name, str) or not name.isidentifier():
                raise ConfigError(f"{where} is not an operation name")
            if not isinstance(settings, Mapping):
                raise ConfigError(f"{where} must be an object")
            unknown = set(settings) - {"pool", "timeout_seconds", "unit_properties"}
            if unknown:
                raise ConfigError(
                    f"{where} declares unknown field(s): " + ", ".join(sorted(unknown))
                )
            pool = settings.get("pool")
            if pool is not None and (
                not isinstance(pool, str)
                or POOL_NAME.fullmatch(pool) is None
                or (pools and pool not in pools)
            ):
                raise ConfigError(f"{where}.pool must name a declared pool")
            timeout = settings.get("timeout_seconds")
            if timeout is not None and not valid_timeout_seconds(
                timeout, kind="declared-operation"
            ):
                raise ConfigError(
                    f"{where}.timeout_seconds must be 0 (no runtime deadline) or "
                    f"between 1 and {MAX_DECLARED_OPERATION_TIMEOUT_SECONDS}"
                )
            properties = settings.get("unit_properties")
            if properties is not None and (
                not isinstance(properties, list)
                or not all(
                    isinstance(item, str) and supported_unit_property(item)
                    for item in properties
                )
            ):
                raise ConfigError(
                    f"{where}.unit_properties must list supported task resource or path limits"
                )
            rows[name] = OperationSettings(
                pool=pool,
                timeout_seconds=timeout,
                unit_properties=None if properties is None else tuple(properties),
            )
        parsed[project_id] = rows
    return parsed


def bind_operation(
    config: Config, project_id: str, operation: ProjectOperation
) -> ProjectOperation:
    """The operation as this host runs it: its settings over the descriptor's."""
    settings = config.operations.get(project_id, {}).get(operation.name)
    if settings is None:
        return operation
    changes = {
        name: value
        for name, value in (
            ("pool", settings.pool),
            ("timeout_seconds", settings.timeout_seconds),
            ("unit_properties", settings.unit_properties),
        )
        if value is not None
    }
    return replace(operation, **changes)


def _pool_unit_properties(value: Any) -> dict[str, tuple[str, ...]]:
    """Each pool's default unit limits; a job's own properties come after them.

    A top-level table rather than a field of each pool, so that binaries
    from before it existed, which refused unknown pool fields, still read
    the configuration.
    """
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError("pool_unit_properties must map pools to unit properties")
    parsed: dict[str, tuple[str, ...]] = {}
    for name, properties in value.items():
        if not isinstance(properties, list) or not all(
            isinstance(item, str) and supported_unit_property(item)
            for item in properties
        ):
            raise ConfigError(
                f"pool_unit_properties.{name} must list supported task resource limits"
            )
        if properties:
            parsed[name] = tuple(properties)
    return parsed


def _path(value: Any, field: str, fallback: Path) -> Path:
    if value is None:
        return fallback
    if not isinstance(value, str) or not value.startswith("/"):
        raise ConfigError(f"{field} must be an absolute path")
    return Path(value)


def load_config(path: Path | None = None) -> Config:
    """The file's settings over the defaults; the state directory is only
    resolved (and moved) when the file does not name one."""
    location = path or Path(os.environ.get("AGENTCTL_CONFIG") or DEFAULT_CONFIG_PATH)
    try:
        raw = json.loads(location.read_text())
    except FileNotFoundError:
        return replace(_default(), config_path=location)
    except (OSError, json.JSONDecodeError) as error:
        raise ConfigError(f"could not read {location}: {error}") from error
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{location} must contain an object")
    state_dir = raw.get("state_dir")
    if state_dir is not None and (
        not isinstance(state_dir, str) or not state_dir.startswith("/")
    ):
        raise ConfigError("state_dir must be an absolute path")
    config = _default(Path(state_dir) if state_dir else None)
    private_catalog = raw.get("private_project_catalog")
    if private_catalog is not None and (
        not isinstance(private_catalog, str) or not private_catalog.startswith("/")
    ):
        raise ConfigError("private_project_catalog must be an absolute path")
    private_catalog_path = Path(private_catalog) if private_catalog else None
    project_roots = list(_paths(raw.get("project_roots", []), "project_roots"))
    if private_catalog_path is not None and private_catalog_path.is_file():
        try:
            private_raw = json.loads(private_catalog_path.read_text())
        except (OSError, json.JSONDecodeError) as error:
            raise ConfigError(
                f"could not read private project catalog {private_catalog_path}: {error}"
            ) from error
        if not isinstance(private_raw, Mapping) or set(private_raw) - {
            "projects",
            "links",
        }:
            raise ConfigError(
                "private project catalog may contain projects and links objects"
            )
        rows = private_raw.get("projects", {})
        if not isinstance(rows, Mapping):
            raise ConfigError("private project catalog projects must be an object")
        for project_id, row in rows.items():
            if (
                not isinstance(project_id, str)
                or not project_id
                or not isinstance(row, Mapping)
            ):
                raise ConfigError(
                    "private project catalog entries must map project IDs to objects"
                )
            enabled = row.get("agentctl", False)
            if not isinstance(enabled, bool):
                raise ConfigError(
                    f"private project {project_id} agentctl must be boolean"
                )
            if not enabled:
                continue
            root = row.get("path")
            if not isinstance(root, str) or not root.startswith("/"):
                raise ConfigError(f"private project {project_id} path must be absolute")
            project_roots.append(Path(root))
    if len(project_roots) != len(set(project_roots)):
        raise ConfigError("public and private project roots must be unique")
    inherited_environment = raw.get("inherited_environment", {})
    if not isinstance(inherited_environment, Mapping) or any(
        not isinstance(name, str) or not name or not isinstance(value, str)
        for name, value in inherited_environment.items()
    ):
        raise ConfigError("inherited_environment must map variable names to strings")
    pools, pool_measurement, disposable_pools = _pools(raw.get("pools"))
    return replace(
        config,
        config_path=location,
        project_roots=tuple(project_roots),
        event_spool=_path(raw.get("event_spool"), "event_spool", config.event_spool),
        agentctl_executable=str(raw.get("agentctl") or config.agentctl_executable),
        private_project_catalog=private_catalog_path,
        pools=pools,
        pool_measurement=pool_measurement,
        disposable_pools=disposable_pools,
        pool_unit_properties=_pool_unit_properties(raw.get("pool_unit_properties")),
        inherited_environment=dict(inherited_environment),
        operations=_operation_settings(raw.get("operations"), pools),
    )


def resolve_project_root(selector: str | None, *, cwd: Path | None = None) -> Path:
    """Find a descriptor in the selected directory or its enclosing checkout."""
    current = (cwd or Path.cwd()).resolve()
    selected = (
        (current / Path(selector).expanduser()).resolve() if selector else current
    )
    if selected.is_dir():
        for candidate in (selected, *selected.parents):
            if (candidate / ".agentctl" / "project.toml").is_file():
                return candidate
            if (candidate / ".git").exists():
                break
    raise ConfigError(
        f"could not resolve an AgentCTL project for {selector or current}. "
        "Pass a registered project or a checkout path, or run agentctl project list."
    )


def resolve_project(config: Config, selector: str | None) -> ProjectAdapter:
    """The configured project with that id, else the descriptor at that path.

    A project named by id from inside another checkout of the same project (a
    worktree) is that checkout. A checkout path selects that checkout wherever the caller stands.
    """
    if selector and selector.isidentifier():
        catalog = config.catalog()
        try:
            registered = catalog.get(selector)
        except KeyError as error:
            if "out of service" in str(error):
                raise ProjectConfigError(str(error.args[0])) from error
        else:
            try:
                here = resolve_project_root(None)
            except ConfigError:
                return registered
            if here.resolve() == registered.root.resolve():
                return registered
            try:
                enclosing = load_project_adapter(here)
            except ProjectConfigError:
                return registered
            return enclosing if enclosing.project_id == selector else registered
    return load_project_adapter(resolve_project_root(selector))
