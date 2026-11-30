"""Beads task actions over each store's stock HTTP API (`bd serve`)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, model_validator

from ..action import Action, Example, MutationControls, RequestControls
from ..contracts import VerbFamily
from ..locators import BeadLocator, ProjectLocator, project_ref
from ..results import ProtocolError
from ..schemas import GatewayModel

if TYPE_CHECKING:
    from ..runtime import Runtime

View = Literal["query", "ready", "open", "all", "recent", "deferred", "epic_progress"]
Include = Literal["comments", "dependencies", "dependents", "children", "blockers"]
OrderField = Literal[
    "priority",
    "created",
    "updated",
    "closed",
    "status",
    "id",
    "title",
    "type",
    "assignee",
]
_KINDS = ("project", "bead", "task_authority")
_DATED = frozenset({"created", "updated", "closed"})
_VIEWS = (
    "Views are stock Beads' lists, the same ones `bd` shows coding agents: "
    "ready is `bd ready`; open, deferred and epic_progress select status open, "
    "status deferred and open epics; recent is unclosed work newest-updated first; "
    "all includes closed; query takes `expression` (stock query language) or `filters`."
)


class Order(GatewayModel):
    """Result order. The direction is named, never inferred."""

    field: OrderField
    direction: (
        Literal["newest_first", "oldest_first", "ascending", "descending"] | None
    ) = Field(
        default=None,
        description="created, updated and closed take newest_first (the default) or oldest_first; the other fields take ascending (the default; priority 0 first) or descending.",
    )

    @model_validator(mode="after")
    def direction_fits_field(self) -> Order:
        dated = self.field in _DATED
        if self.direction is not None and dated != (
            self.direction in {"newest_first", "oldest_first"}
        ):
            raise ValueError(
                f"order {self.field!r} takes "
                + (
                    "newest_first or oldest_first"
                    if dated
                    else "ascending or descending"
                )
            )
        return self

    def stock(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "reverse": self.direction in {"oldest_first", "descending"},
        }


class ListSelection(GatewayModel):
    view: View = Field(default="query", description=_VIEWS)
    filters: dict[str, Any] | None = Field(
        default=None,
        description="Filter tree: field=value or field={op,value} with op =, !=, <, <=, >, >=, contains; combine with and/or/not.",
    )
    expression: str | None = Field(
        default=None,
        min_length=1,
        max_length=4_000,
        description="Stock Beads query language, e.g. `status!=closed AND priority<=1`.",
    )
    order: Order | None = None
    projection: Literal["summary", "full"] = Field(
        default="summary",
        description="summary omits description, design, acceptance criteria and notes.",
    )
    aggregate: dict[str, Any] | None = Field(
        default=None,
        description="Count the matching issues; `group_by` names status, priority, type, assignee or owner (one or a list).",
    )


class QueryInput(RequestControls, ListSelection):
    projects: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=32,
        description="Project ids; omitted means every project with a task store.",
    )
    limit: int = Field(
        default=50,
        ge=1,
        le=1_000,
        description="Page size. Follow page.next_cursor for the rest of the same result.",
    )
    cursor: str | None = Field(default=None, min_length=1, max_length=4_096)


class BeadQuery(GatewayModel):
    kind: Literal["bead_query"]
    project_refs: list[str]
    items: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Stock Beads issue rows, each with its project_id.",
    )
    page: dict[str, Any] | None = None
    aggregate: dict[str, Any] | None = None
    next_actions: list[str] = Field(default_factory=list)


def _query(runtime: Runtime, inp: QueryInput) -> BeadQuery:
    projects = inp.projects or sorted(
        project_id
        for project_id, project in runtime.config.projects.items()
        if project.task_authority is not None
    )
    for project_id in projects:
        ProjectLocator(project=project_id).resolve(runtime)
    result = runtime.beads.query(
        project_ids=projects,
        view=inp.view,
        filters=inp.filters,
        expression=inp.expression,
        order=inp.order.stock() if inp.order else None,
        limit=inp.limit,
        cursor=inp.cursor,
        projection=inp.projection,
        aggregate=inp.aggregate,
    )
    return BeadQuery(
        project_refs=[project_ref(p) for p in projects],
        next_actions=["beads.get", "beads.changeset", "projects.context"],
        **result,
    )


class GetInput(RequestControls):
    target: BeadLocator
    projection: Literal["summary", "notes"] = Field(
        default="summary",
        description="summary: the issue as stock returns it; notes: only title, status, notes, description, design and acceptance.",
    )
    includes: list[Include] = Field(
        default_factory=list,
        max_length=8,
        description="comments and dependents (children are dependents of type parent-child); dependencies always come with the issue.",
    )
    as_of: str | None = Field(
        default=None,
        max_length=256,
        description="Not served: stock's HTTP API reads the current state only.",
    )


class Bead(GatewayModel):
    ref: str
    project_ref: str
    project_id: str
    bead_id: str
    projection: Literal["summary", "notes"]
    bead: dict[str, Any] = Field(
        description="The issue as stock Beads returns it; `revision` is its version token for expected_version."
    )
    next_actions: list[str] = Field(default_factory=list)


_NOTES = (
    "id",
    "title",
    "status",
    "notes",
    "description",
    "design",
    "acceptance_criteria",
    "revision",
)


def _get(runtime: Runtime, inp: GetInput) -> Bead:
    if inp.as_of is not None:
        raise ProtocolError(
            "unsupported_capability",
            "stock Beads' HTTP API has no historical read; `bd show --as-of <commit>` on the command line reads one",
        )
    project_id, bead_id, ref = inp.target.resolve(runtime)
    bead = runtime.beads.get(project_id, bead_id, includes=inp.includes)
    if inp.projection == "notes":
        bead = {key: bead[key] for key in _NOTES if key in bead}
    return Bead(
        ref=ref,
        project_ref=project_ref(project_id),
        project_id=project_id,
        bead_id=bead_id,
        projection=inp.projection,
        bead=bead,
        next_actions=["beads.changeset", "beads.query", "projects.context"],
    )


class ReadInput(RequestControls, ListSelection):
    project: ProjectLocator
    limit: int = Field(
        default=100,
        ge=0,
        le=100_000,
        description="Rows to return; 0 returns every match.",
    )


class NativeResult(GatewayModel):
    project_ref: str
    owner_operation: str
    owner_result: Any = None
    next_actions: list[str] = Field(
        default_factory=lambda: ["beads.get", "beads.query"]
    )


def _read(runtime: Runtime, inp: ReadInput) -> NativeResult:
    project_id = inp.project.resolve(runtime)
    rows = runtime.beads.rows(
        project_id,
        view=inp.view,
        filters=inp.filters,
        expression=inp.expression,
        order=inp.order.stock() if inp.order else None,
        limit=0 if inp.aggregate is not None else inp.limit,
    )
    return NativeResult(
        project_ref=project_ref(project_id),
        owner_operation="read",
        owner_result=runtime.beads.shape(rows, inp.projection, inp.aggregate),
    )


class WriteInput(MutationControls):
    project: ProjectLocator
    body: dict[str, Any] = Field(
        description="The stock Beads request body; see the action's example."
    )


_WRITES = {
    "beads.changeset": (
        "applyBatch",
        "Apply one project's ordered create/update/close/dependency items atomically.",
        "Stock `POST /v0/beads/issues:batchApply`: every item applies or none does. "
        "Guard an update or close with `expected_version` (the issue's `revision` string from beads.get) and, for updates, "
        "`expected_status`/`expected_assignee`; a stale guard refuses the whole batch with precondition_failed and stock's "
        "problem under details.owner_error. Add to notes with `patch.append_notes`, which never overwrites another writer's text; "
        "`patch.notes` replaces them.",
        {
            "actor": "example-worker",
            "items": [
                {
                    "kind": "update",
                    "update": {
                        "target": {"id": "sinnix-abc1"},
                        "expected_version": "7676050782776413602",
                        "patch": {
                            "title": "Bounded result paging",
                            "append_notes": "Checks passed.",
                        },
                    },
                },
                {
                    "kind": "close",
                    "close": {
                        "target": {"id": "sinnix-abc2"},
                        "reason": "Superseded by sinnix-abc1",
                    },
                },
                {
                    "kind": "dep_add",
                    "dep_add": {
                        "source": {"id": "sinnix-abc2"},
                        "target": {"id": "sinnix-abc1"},
                        "type": "supersedes",
                    },
                },
            ],
        },
    ),
    "beads.create": (
        "createIssue",
        "Create one issue.",
        "Stock `POST /v0/beads/issues`.",
        {
            "actor": "example-worker",
            "title": "Add bounded result paging",
            "issue_type": "task",
            "priority": 2,
        },
    ),
    "beads.dependencies.remove": (
        "removeDependency",
        "Remove one dependency edge.",
        "Stock `POST /v0/beads/dependencies:remove`.",
        {
            "actor": "example-worker",
            "issue_id": "sinnix-abc2",
            "depends_on_id": "sinnix-abc1",
        },
    ),
}


def _write_action(name: str) -> Action:
    operation, summary, documentation, example = _WRITES[name]

    def handler(runtime: Runtime, inp: WriteInput) -> NativeResult:
        if inp.preconditions:
            raise ProtocolError(
                "invalid_request",
                "Put guards in the stock request body (expected_version, expected_status)",
            )
        project_id = inp.project.resolve(runtime)
        return NativeResult(
            project_ref=project_ref(project_id),
            owner_operation=operation,
            owner_result=runtime.beads.write(project_id, operation, inp.body),
        )

    return Action(
        name=name,
        family=VerbFamily.CHANGE,
        owner="beads",
        summary=summary,
        Input=WriteInput,
        Output=NativeResult,
        handler=handler,
        resource_kinds=_KINDS,
        next_actions=("beads.get", "beads.query"),
        documentation=documentation,
        examples=(
            Example(
                title=summary,
                input={
                    "project": {"project": "sinnix"},
                    "body": example,
                    "idempotency_key": f"example-{operation}-1",
                },
            ),
        ),
    )


ACTIONS: tuple[Action, ...] = (
    Action(
        name="beads.query",
        family=VerbFamily.QUERY,
        owner="beads",
        summary="List beads by stock view, query expression or filters, paged; or count them.",
        Input=QueryInput,
        Output=BeadQuery,
        handler=_query,
        resource_kinds=_KINDS,
        next_actions=("beads.get", "beads.changeset", "projects.context"),
        aliases=(
            "tasks",
            "issues",
            "todo",
            "ready work",
            "bd list",
            "bd ready",
            "backlog",
        ),
        documentation=_VIEWS
        + " A query that stock refuses returns its error; it is never an empty list.",
        examples=(
            Example(
                title="Ready work in one project",
                input={"projects": ["sinnix"], "view": "ready", "limit": 10},
            ),
            Example(
                title="Open P0-P1",
                input={
                    "projects": ["polylogue"],
                    "expression": "status=open AND priority<=1",
                },
            ),
            Example(
                title="Title search",
                input={
                    "projects": ["sinnix"],
                    "filters": {"title": {"op": "contains", "value": "gateway"}},
                },
            ),
        ),
    ),
    Action(
        name="beads.get",
        family=VerbFamily.GET,
        owner="beads",
        summary="Read one bead by ref, id or title fragment, with optional comments and dependents.",
        Input=GetInput,
        Output=Bead,
        handler=_get,
        resource_kinds=("bead",),
        next_actions=("beads.changeset", "beads.query"),
        aliases=("show task", "bd show", "issue details", "task notes"),
        examples=(
            Example(
                title="By id",
                input={
                    "target": {"id": "sinnix-abc1"},
                    "includes": ["comments", "dependents"],
                },
            ),
            Example(
                title="By title",
                input={
                    "target": {
                        "project": "sinnix",
                        "title_contains": "gateway overhaul",
                    },
                    "projection": "notes",
                },
            ),
        ),
    ),
    Action(
        name="beads.read",
        family=VerbFamily.QUERY,
        owner="beads",
        summary="One project's stock list or count in a single response, without paging.",
        Input=ReadInput,
        Output=NativeResult,
        handler=_read,
        resource_kinds=_KINDS,
        next_actions=("beads.get", "beads.query"),
        documentation=_VIEWS,
        examples=(
            Example(
                title="Open work grouped by status and priority",
                input={
                    "project": {"project": "sinnix"},
                    "expression": "status!=closed",
                    "aggregate": {"group_by": ["status", "priority"]},
                },
            ),
        ),
    ),
    *(_write_action(name) for name in _WRITES),
)
