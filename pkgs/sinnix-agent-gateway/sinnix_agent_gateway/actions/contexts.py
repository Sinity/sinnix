"""Current project evidence and the bounded view of its immutable snapshot."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, Mapping

import anyio
from pydantic import Field, TypeAdapter

from ..action import RequestControls
from ..locators import ProjectLocator, project_ref
from ..payloads import canonical_size
from ..results import ProtocolError
from ..schemas import GatewayModel
from .products import Availability

if TYPE_CHECKING:
    from ..runtime import Runtime


class ContextInput(RequestControls):
    target: ProjectLocator
    intent: Literal["project.overview", "project.triage"] = "project.overview"
    evidence: list[Literal["sinex", "polylogue"]] = Field(
        default_factory=list,
        max_length=2,
        description="Optional live product status reads for project overview or triage.",
    )


class ContextComponent(GatewayModel):
    name: str
    # The owner's terminal state, not a two-way reachability flag: see
    # `products.Availability`.
    status: Availability
    source_revision: str | None = None
    revision_kind: Literal["owner", "observation"] = "owner"
    coverage: dict[str, Any] = Field(default_factory=dict)
    required: bool = True
    observed_at: str | None = None
    snapshot_ref: str
    source_ref: str | None = None
    data: Any = None
    reason: str | None = None
    # The owner's own per-component gap names, preserved verbatim.
    component_failures: dict[str, str] = Field(default_factory=dict)
    # Set when this component's data did not fit `total_budget_bytes` and was
    # left in the snapshot instead; `snapshot_ref` reads the complete value.
    inline_omitted: bool = False
    presentation: Literal["full", "compact", "unavailable"] = "full"
    full_product_pointer: str | None = Field(
        default=None,
        description="JSON pointer in snapshot_ref to the complete owner product; compact owner pointers are relative to it.",
    )


class ProjectContext(GatewayModel):
    ref: str
    project_ref: str
    project_id: str
    intent: Literal["project.overview", "project.triage"]
    target_ref: str
    snapshot_ref: str = Field(
        description="sinnix://results/<id>; readable through results.get or MCP resources."
    )
    context_schema: str | None = None
    components: list[ContextComponent]
    component_plan: list[dict[str, Any]] = Field(default_factory=list)
    total_budget_bytes: int
    availability: Availability = "available"
    next_actions: list[str] = Field(default_factory=list)


def _resolve_project(runtime: Runtime, locator: Any) -> str:
    project = locator.resolve(runtime)
    runtime.projects._project(project)
    return project


async def project_context(runtime: Runtime, inp: ContextInput) -> ProjectContext:
    from ..beads import BeadsError
    from ..payloads import source_revision
    from ..projects import ProjectError
    from .products import owner_product

    project = await anyio.to_thread.run_sync(_resolve_project, runtime, inp.target)
    ref = project_ref(project)
    components: dict[str, dict[str, Any]] = {}

    async def observe(name: str, source_ref: str, fn: Any) -> None:
        try:
            data = await anyio.to_thread.run_sync(fn)
            revision = data.get("revision")
            coverage: dict[str, Any] = {
                "complete": not bool(data.get("truncated")),
                "scope": "current project",
            }
            if name == "git":
                revision = source_revision(data)
            elif name == "agentctl":
                revision = (data.get("snapshot") or {}).get("source_revision")
                # Current execution is the active jobs. Finished history is
                # paged by design; a cursor over it is not missing coverage.
                active = (data.get("coverage") or {}).get("active")
                if active is not None:
                    coverage = {
                        "complete": active.get("returned") == active.get("total"),
                        "scope": "active jobs of the current project",
                        "terminal_history": (data.get("coverage") or {}).get(
                            "terminal"
                        ),
                    }
            elif name == "owners":
                coverage["scope"] = (
                    "live engineering owners working in this project's checkouts"
                )
            elif name == "hosted":
                coverage["scope"] = (
                    "recorded hosted sessions of this project that are not settled; "
                    "each has its own as_of"
                )
            components[name] = {
                "name": name,
                "status": "available" if coverage["complete"] else "degraded",
                "data": data,
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "source_ref": source_ref,
                "source_revision": revision or source_revision(data),
                "revision_kind": (
                    "owner" if revision and name != "git" else "observation"
                ),
                "coverage": coverage,
            }
        except (BeadsError, ProjectError, ProtocolError, OSError) as exc:
            components[name] = {
                "name": name,
                "status": "unavailable",
                "source_ref": source_ref,
                "reason": str(exc),
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "coverage": {"complete": False},
            }

    async with anyio.create_task_group() as group:
        group.start_soon(observe, "git", ref, lambda: runtime.projects.summary(project))
        group.start_soon(
            observe,
            "beads",
            f"{ref}/task-authority",
            lambda: runtime.beads.task_authority_status(project),
        )
        group.start_soon(
            observe,
            "agentctl",
            ref,
            lambda: runtime.jobs.list(project_id=project, limit=20),
        )
        group.start_soon(
            observe,
            "owners",
            "sinnix://agents",
            lambda: _project_owners(runtime, project),
        )
        group.start_soon(
            observe,
            "hosted",
            "sinnix://cloud",
            lambda: _hosted_sessions(runtime, project),
        )
    for name in ("sinex", "polylogue"):
        tool = f"{name}_read"
        requested = name in inp.evidence
        component: dict[str, Any] = {
            "name": name,
            "status": "unavailable",
            "required": False,
            "source_ref": f"sinnix://mcp/{name}/tools/{tool}",
            "coverage": {
                "requested": requested,
                "scope": "global product status; project attribution unknown",
            },
            "reason": "Optional product evidence was not requested",
        }
        if requested:
            product = await owner_product(
                runtime,
                name,
                tool,
                {"operation": "status", "format": "json", "arguments": {}},
                deadline_at=inp.deadline_at,
            )
            component.update(
                observed_at=datetime.now(timezone.utc).isoformat(),
                status=product.availability,
                data=product.model_dump(),
                reason=product.reason,
                component_failures=product.component_failures,
            )
            if product.data is not None:
                value = product.data.get("value")
                position = (
                    value.get("commit_seq")
                    if name == "sinex" and isinstance(value, dict)
                    else None
                )
                component.update(
                    source_revision=(
                        str(position)
                        if position is not None
                        else source_revision(product.data)
                    ),
                    revision_kind="owner" if position is not None else "observation",
                )
        components[name] = component
    ordered = [
        components[name]
        for name in (
            *("git", "beads", "agentctl", "owners", "hosted"),
            *("sinex", "polylogue"),
        )
    ]
    required = [c for c in ordered if c.get("required", True)]
    failures = [
        c
        for c in ordered
        if c["status"] in {"unavailable", "degraded"}
        and (c.get("required", True) or c["coverage"].get("requested"))
    ]
    availability: Availability = (
        "available"
        if not failures
        else (
            "degraded"
            if any(c["status"] == "available" for c in required)
            else "unavailable"
        )
    )
    # Measure exactly the project view the caller receives, including navigation
    # and typed defaults. Only its inline copy may omit large owner data.
    context = {
        "schema": "sinnix.native-project-context.v1",
        "ref": ref,
        "project_ref": ref,
        "project_id": project,
        "target_ref": ref,
        "intent": inp.intent,
        "availability": availability,
        "next_actions": [
            "projects.get",
            "beads.query",
            "projects.diff",
            "projects.tree",
            "cloud.get",
        ],
        "total_budget_bytes": runtime.config.max_result_bytes,
        "component_plan": [
            {"name": c["name"], "required": c.get("required", True)} for c in ordered
        ],
        "components": ordered,
    }
    for row in ordered:
        component = ContextComponent.model_validate({"snapshot_ref": "pending", **row})
        row.update(component.model_dump(exclude={"data"}))
    await anyio.to_thread.run_sync(runtime.persist_context, context)
    context["context_schema"] = context.pop("schema")
    return ProjectContext.model_validate(_within_budget(context))


def _project_owners(runtime: Runtime, project: str) -> dict[str, Any]:
    """Live AgentCTL owners whose terminal works in one of the project's checkouts.

    Interactive owners are not queued jobs, so an empty job list does not mean
    nobody is working on the project.
    """
    from agentctl import agents

    roots = [row["path"] for row in runtime.projects.checkout_candidates(project)]
    try:
        rows = list(agents.listing(within=roots))
    except agents.AgentError as exc:
        raise ProtocolError("owner_failed", str(exc)) from exc
    except subprocess.SubprocessError as exc:
        raise ProtocolError(
            "owner_failed", f"Owner terminals unavailable ({type(exc).__name__})"
        ) from exc
    return {"owners": rows, "checkouts": roots}


def _hosted_sessions(runtime: Runtime, project: str) -> dict[str, Any]:
    """Hosted sessions of the project that somebody may still have to act on.

    They run at a provider, so neither the job list nor the owners show them.
    """
    from .cloud import listing

    found = listing(runtime, project, limit=100)
    sessions = [row for row in found["sessions"] if row["level"] != "settled"]
    return {
        "sessions": sessions[:20],
        "counts": found["counts"],
        "unreadable": found["unreadable"],
        "truncated": len(sessions) > 20 or bool(found["unreadable"]),
    }


def _native_json(value: Any, active: set[int] | None = None) -> bool:
    if value is None or isinstance(value, (str, int, float, bool)):
        return True
    if not isinstance(value, (dict, list, tuple)):
        return False
    active = set() if active is None else active
    identity = id(value)
    if identity in active:
        return False
    active.add(identity)
    try:
        if isinstance(value, dict):
            return all(
                (key is None or isinstance(key, (str, int, float, bool)))
                and _native_json(child, active)
                for key, child in value.items()
            )
        return all(_native_json(child, active) for child in value)
    finally:
        active.remove(identity)


_COMPONENT_DATA = TypeAdapter(Any)


def _presentation_size(context: Mapping[str, Any]) -> int:
    model = ProjectContext.model_validate(context)
    # Include typed defaults while keeping native owner data shared. Non-JSON
    # values still follow Pydantic's Any serialization, as in the full dump.
    serialized = model.model_dump(exclude={"components": {"__all__": {"data"}}})
    for row, component in zip(serialized["components"], model.components, strict=True):
        data = component.data
        row["data"] = data if _native_json(data) else _COMPONENT_DATA.dump_python(data)
    return canonical_size(serialized, default=str)


def _within_budget(context: Mapping[str, Any]) -> dict[str, Any]:
    """Bound inline component data while retaining the complete immutable snapshot."""
    budget = int(context["total_budget_bytes"])
    budget -= min(4096, max(1, budget // 2))

    size = _presentation_size

    if size(context) <= budget:
        return dict(context)
    bounded = dict(context)
    components = [dict(component) for component in context["components"]]
    bounded["components"] = components
    for entry in sorted(
        components,
        key=lambda c: canonical_size(c.get("data"), default=str),
        reverse=True,
    ):
        if size(bounded) <= budget:
            break
        if entry.get("data") is None:
            continue
        entry["data"] = None
        entry["inline_omitted"] = True
        entry["presentation"] = "unavailable"
        entry["status"] = "unavailable"
        entry["component_failures"] = {}
        entry["reason"] = (
            entry.get("reason")
            or f"inline data omitted: over the {budget}-byte context budget"
        )
        bounded["availability"] = (
            "degraded"
            if any(
                c.get("data") is not None
                and c["status"] in {"available", "degraded", "empty"}
                for c in components
            )
            else "unavailable"
        )
    if size(bounded) > budget:
        # Even metadata can exceed one frame. Let the common result transport
        # retain the complete original and return its resumable artifact ref.
        return dict(context)
    return bounded
