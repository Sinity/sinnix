"""Where agentctl finds its projects and saved job output.

The host renders `/etc/sinnix/agentctl.json`; `AGENTCTL_CONFIG` overrides the
path for tests and checkouts under development.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Mapping

from .exclusion import INDEPENDENT, ROLES
from .launch_input import POOL_NAME
from .projects import (
    ProjectAdapter,
    ProjectCatalog,
    ProjectConfigError,
    load_project_adapter,
)

DEFAULT_CONFIG_PATH = Path("/etc/sinnix/agentctl.json")


class ConfigError(ValueError):
    """The configuration file exists but cannot be read as this contract."""


def _state_home() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")


@dataclass(frozen=True)
class CloudLogs:
    """Where the logs of hosted sessions go, and where they come from.

    A source without a path is not used. The two that ask a provider,
    `codex_history` and `teleport`, are off until the host sets them.
    """

    sessions: Path
    snapshots: Path
    claude_projects: Path
    # Where clones were or are made to copy a Claude session. Only the history of
    # these is searched, because the whole one is very large. The runtime directory,
    # where `claude_teleport` makes them, is always one of these places.
    claude_clones: tuple[Path, ...] = ()
    # What the operator collected before: confirmed messages, threads that Codex
    # exported, and typed histories with the undecoded tool records of each.
    submissions: Path | None = None
    codex_exports: Path | None = None
    codex_manifest: Path | None = None
    codex_tools: Path | None = None
    # The program of pkgs/codex-cloud-history.
    codex_history: Path | None = None
    teleport: bool = False


def _cloud_logs() -> CloudLogs:
    shared = _state_home() / "polylogue" / "cloud"
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return CloudLogs(
        shared / "sessions",
        shared / "snapshots",
        claude / "projects",
        (Path(runtime),) if runtime else (),
    )


@dataclass(frozen=True)
class Config:
    project_roots: tuple[Path, ...]
    event_spool: Path
    state_dir: Path
    agentctl_executable: str
    private_project_catalog: Path | None = None
    test_tmpfs: frozenset[tuple[str, str]] = frozenset()
    pools: Mapping[str, int] = field(default_factory=dict)
    # Every declared pool has its own agent-ctl-<pool>.slice; the host's
    # declaration also decides which pools are disposable.
    # How each declared pool meets a measurement (exclusion.py).
    pool_measurement: Mapping[str, str] = field(default_factory=dict)
    # The file this configuration was read from. Every task agentctl queues
    # carries it as AGENTCTL_CONFIG, so the agentctl calls inside a task read
    # the same projects, state directory and event spool as the one that
    # queued it.
    config_path: Path | None = None
    inherited_environment: Mapping[str, str] = field(default_factory=dict)
    # project id -> operation name -> this host's settings for it.
    operations: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    turns: Mapping[tuple[str, str], OperationTurn] = field(default_factory=dict)
    cloud: CloudLogs = field(default_factory=_cloud_logs)

    @property
    def inputs_dir(self) -> Path:
        return self.state_dir / "inputs"

    @property
    def jobs_dir(self) -> Path:
        return self.state_dir / "jobs"

    def catalog(self, *, tolerant: bool = True) -> ProjectCatalog:
        return ProjectCatalog(self.project_roots, tolerant=tolerant)


def default_state_dir() -> Path:
    return _state_home() / "agentctl"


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
        unknown = set(declaration) - {"parallel", "disposable", "measurement"}
        if unknown:
            raise ConfigError(
                f"pools.{name}: unknown field(s): " + ", ".join(sorted(unknown))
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


# When an operation that declares `turn` takes it: always, only on a snapshot,
# or only when the caller asks. A job can always ask (`job start --turn`).
TURN_FOR = ("always", "snapshot", "request")
REQUESTED_TURN = 9.0


@dataclass(frozen=True)
class OperationTurn:
    memory_gib: float
    when: str
    except_args: frozenset[str] = frozenset()


def _operation_settings(
    value: Any, pools: Mapping[str, int]
) -> tuple[dict[str, dict[str, str]], dict[tuple[str, str], OperationTurn]]:
    turns: dict[tuple[str, str], OperationTurn] = {}
    if value is None:
        return {}, turns
    if not isinstance(value, Mapping):
        raise ConfigError("operations must map project ids to their operations")
    parsed: dict[str, dict[str, str]] = {}
    for project_id, operations in value.items():
        if not isinstance(project_id, str) or not project_id.isidentifier():
            raise ConfigError(f"operations has an invalid project id: {project_id!r}")
        if not isinstance(operations, Mapping):
            raise ConfigError(f"operations.{project_id} must map operation names")
        rows: dict[str, str] = {}
        for name, settings in operations.items():
            where = f"operations.{project_id}.{name}"
            if not isinstance(name, str) or not name.isidentifier():
                raise ConfigError(f"{where} is not an operation name")
            if not isinstance(settings, Mapping):
                raise ConfigError(f"{where} must be an object")
            unknown = set(settings) - {"pool", "turn", "turnFor", "turnExcept"}
            if unknown:
                raise ConfigError(
                    f"{where} declares unknown field(s): " + ", ".join(sorted(unknown))
                )
            pool = settings.get("pool")
            if (
                not isinstance(pool, str)
                or POOL_NAME.fullmatch(pool) is None
                or (pools and pool not in pools)
            ):
                raise ConfigError(f"{where}.pool must name a declared pool")
            rows[name] = pool
            exempt = settings.get("turnExcept", [])
            if not isinstance(exempt, list) or not all(
                isinstance(arg, str) and arg.strip() for arg in exempt
            ):
                raise ConfigError(f"{where}.turnExcept must list literal arguments")
            if (need := settings.get("turn")) is not None:
                when = settings.get("turnFor", "always")
                if (
                    not isinstance(need, (int, float))
                    or isinstance(need, bool)
                    or need <= 0
                    or when not in TURN_FOR
                ):
                    raise ConfigError(f"{where}.turn must be GiB, for {TURN_FOR}")
                # A job waiting for the turn keeps its queue slot. The holder
                # could then wait for a slot that only opens after it.
                if pools.get(pool, 0) != 0:
                    raise ConfigError(f"{where}.turn needs a pool without a limit")
                turns[project_id, name] = OperationTurn(
                    float(need), when, frozenset(exempt)
                )
        parsed[project_id] = rows
    return parsed, turns


def operation_pool(config: Config, project_id: str, name: str) -> str:
    return config.operations.get(project_id, {}).get(name, "disposable")


def turn_memory(
    config: Config,
    project_id: str,
    name: str,
    *,
    snapshot: bool,
    requested: bool,
    arguments: tuple[str, ...] = (),
) -> float | None:
    """GiB the job wants free when it takes the compile turn (turn.py), or None."""
    declared = config.turns.get((project_id, name))
    if requested:
        return declared.memory_gib if declared else REQUESTED_TURN
    if declared and (
        declared.when == "always" or (declared.when == "snapshot" and snapshot)
    ):
        # Flags alone can build the default target. Only a wholly known
        # selection with an explicit target can run beside a compiler.
        if (
            declared.except_args
            and set(arguments) <= declared.except_args
            and any(not arg.startswith("-") for arg in arguments)
        ):
            return None
        return declared.memory_gib
    return None


def _test_tmpfs(value):
    if not isinstance(value, dict) or not all(
        project.isidentifier()
        and isinstance(names, list)
        and all(isinstance(op, str) and op.isidentifier() for op in names)
        for project, names in value.items()
    ):
        raise ConfigError("test_tmpfs must map project IDs to operation lists")
    return frozenset((project, op) for project, names in value.items() for op in names)


def _path(value: Any, field: str, fallback: Path) -> Path:
    if value is None:
        return fallback
    if not isinstance(value, str) or not value.startswith("/"):
        raise ConfigError(f"{field} must be an absolute path")
    return Path(value)


def _cloud(value: Any) -> CloudLogs:
    if not isinstance(value, Mapping):
        raise ConfigError("cloud must be an object")
    if unknown := set(value) - {one.name for one in fields(CloudLogs)}:
        raise ConfigError(f"cloud: unknown field(s): {', '.join(sorted(unknown))}")
    given = {name: one for name, one in value.items() if one is not None}
    found: dict[str, Any] = {}
    if "claude_clones" in given:
        clones = _paths(given.pop("claude_clones"), "cloud.claude_clones")
        every = (*_cloud_logs().claude_clones, *clones)
        found["claude_clones"] = tuple(dict.fromkeys(every))
    if not isinstance(teleport := given.pop("teleport", False), bool):
        raise ConfigError("cloud.teleport must be a boolean")
    for name, one in given.items():
        found[name] = _path(one, f"cloud.{name}", Path())
    return replace(_cloud_logs(), teleport=teleport, **found)


def load_config(path: Path | None = None) -> Config:
    """The file's settings over the defaults; the state directory is only
    resolved (and moved) when the file does not name one."""
    location = path or Path(os.environ.get("AGENTCTL_CONFIG") or DEFAULT_CONFIG_PATH)
    try:
        # A host switch repoints /etc/static. Queue the same generation we
        # actually parsed, including for a later Pueue restart.
        location = location.resolve()
        raw = json.loads(location.read_text())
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
    pools, pool_measurement, _disposable = _pools(raw.get("pools"))
    operations, turns = _operation_settings(raw.get("operations"), pools)
    return replace(
        config,
        config_path=location,
        project_roots=tuple(project_roots),
        event_spool=_path(raw.get("event_spool"), "event_spool", config.event_spool),
        agentctl_executable=str(raw.get("agentctl") or config.agentctl_executable),
        private_project_catalog=private_catalog_path,
        test_tmpfs=_test_tmpfs(raw.get("test_tmpfs", {})),
        pools=pools,
        pool_measurement=pool_measurement,
        inherited_environment=dict(inherited_environment),
        operations=operations,
        turns=turns,
        cloud=_cloud(raw.get("cloud", {})),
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
