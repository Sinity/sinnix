"""Stock Beads over its own HTTP API (`bd serve`), one request per call.

Each served task store runs stock `bd serve` behind a loopback activation
socket (modules/services/agent-gateway.nix). Reads use the API's GET
endpoints only; writes are the three POST/PATCH operations the gateway
publishes. Results keep stock's shapes; a refused request returns stock's
problem object unchanged under ``details.owner_error``.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Mapping

from .config import GatewayConfig, ProjectConfig, TaskAuthorityConfig
from .results import ProtocolError, ResultError, ResultService


class BeadsError(ProtocolError):
    """An owner-backed failure which remains typed at the protocol boundary."""

    def __init__(
        self,
        message: str,
        code: str = "invalid_request",
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(code, message, details=details)


_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
# Stock's problem codes, as the gateway's protocol names them.
_CODES = {
    "not_found": "not_found",
    "precondition_failed": "precondition_failed",
    "invalid_argument": "invalid_request",
    "not_closable": "conflict",
    "conflict": "conflict",
}
# What stock's views are. `query` takes the caller's expression; stock's
# query endpoint requires one, so the `all` view uses a predicate every issue
# satisfies.
_VIEW_EXPRESSIONS = {
    "all": "priority>=0",
    "open": "status=open",
    "recent": "status!=closed",
    "deferred": "status=deferred",
    "epic_progress": "type=epic AND status!=closed",
}
# A list is read whole, because stock has no way to continue one. The caller
# gets it in pages of a stored snapshot, so this bounds one owner read and
# not a response.
MAX_LIST_BYTES = 64 * 1024 * 1024
_SUMMARY_DROPS = ("description", "design", "acceptance_criteria", "notes")
_WRITES = {
    "applyBatch": ("POST", "/v0/beads/issues:batchApply"),
    "createIssue": ("POST", "/v0/beads/issues"),
    "removeDependency": ("POST", "/v0/beads/dependencies:remove"),
}
_FILTER_OPS = {
    "=": "=",
    "eq": "=",
    "!=": "!=",
    "ne": "!=",
    ">": ">",
    "gt": ">",
    ">=": ">=",
    "ge": ">=",
    "<": "<",
    "lt": "<",
    "<=": "<=",
    "le": "<=",
    # Stock's text fields compare by substring.
    "contains": "=",
    "like": "=",
}
_FILTER_FIELDS = {
    "issue_type": "type",
    "created_at": "created",
    "updated_at": "updated",
    "closed_at": "closed",
}


def filters_to_expression(node: Mapping[str, Any]) -> str:
    """Spell the gateway's filter tree in stock's query language."""
    parts = []
    for key in sorted(node):
        value = node[key]
        if key in {"and", "or"}:
            if not isinstance(value, list) or not value:
                raise BeadsError(f"filter {key} needs a list of filters")
            return (
                "("
                + f" {key.upper()} ".join(
                    filters_to_expression(child) for child in value
                )
                + ")"
            )
        if key == "not":
            if not isinstance(value, Mapping):
                raise BeadsError("filter not needs one filter")
            return f"NOT ({filters_to_expression(value)})"
        op = "="
        if isinstance(value, Mapping):
            op = str(value.get("op", "="))
            if op not in _FILTER_OPS:
                raise BeadsError(f"unsupported filter op {op!r}")
            value = value.get("value")
            if _FILTER_OPS[op] == "=" and op == "like" and isinstance(value, str):
                value = value.strip("%")
            op = _FILTER_OPS[op]
        if not isinstance(value, (str, int, float, bool)):
            raise BeadsError(f"filter {key} needs a scalar value")
        text = str(value).lower() if isinstance(value, bool) else str(value)
        if not re.fullmatch(r"[A-Za-z0-9_.:*-]+", text):
            text = '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
        parts.append(f"{_FILTER_FIELDS.get(key, key)}{op}{text}")
    if not parts:
        raise BeadsError("filters must name at least one field")
    return parts[0] if len(parts) == 1 else "(" + " AND ".join(parts) + ")"


class BeadsService:
    """Typed adapter over each task store's stock HTTP API."""

    def __init__(
        self,
        config: GatewayConfig,
        results: ResultService | None = None,
        *,
        token_dir: Path | None = None,
    ):
        self.config = config
        self.results = results or ResultService(config)
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        self.token_dir = token_dir or Path(runtime_dir) / "beads-serve"

    @staticmethod
    def project_ref(project_id: str) -> str:
        return f"sinnix://projects/{project_id}"

    @classmethod
    def bead_ref(cls, project_id: str, bead_id: str) -> str:
        return f"{cls.project_ref(project_id)}/beads/{bead_id}"

    @staticmethod
    def _id(value: Any) -> str:
        if not isinstance(value, str) or not _ID_RE.fullmatch(value):
            raise BeadsError("bead id is malformed")
        return value

    def _authority(self, project_id: str) -> tuple[ProjectConfig, TaskAuthorityConfig]:
        project = self.config.projects.get(project_id)
        if project is None:
            raise BeadsError(f"unknown project: {project_id}")
        authority = project.task_authority
        if authority is None or authority.serve_port is None:
            raise BeadsError(f"project has no served Beads task store: {project_id}")
        return project, authority

    def _request(
        self,
        project_id: str,
        method: str,
        path: str,
        query: Mapping[str, Any] | None = None,
        body: Any = None,
        *,
        max_bytes: int | None = None,
    ) -> Any:
        max_bytes = max_bytes or self.config.max_result_bytes
        _, authority = self._authority(project_id)
        try:
            token = (self.token_dir / f"{project_id}.token").read_text().strip()
        except OSError as exc:
            raise BeadsError(
                f"the {project_id} task store's bd serve token is missing; is its socket unit running?",
                "unavailable",
            ) from exc
        url = f"http://127.0.0.1:{authority.serve_port}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(
                {
                    k: (str(v).lower() if isinstance(v, bool) else v)
                    for k, v in query.items()
                    if v is not None
                }
            )
        request = urllib.request.Request(
            url,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read(max_bytes + 1)
                # A short body is not an error to http.client when a size is given.
                if len(raw) <= max_bytes and response.length:
                    raise http.client.IncompleteRead(raw, response.length)
        except urllib.error.HTTPError as exc:
            raw = exc.read(self.config.max_result_bytes)
            try:
                problem = json.loads(raw)
            except ValueError:
                problem = None
            if not isinstance(problem, dict):
                raise BeadsError(
                    f"Beads answered HTTP {exc.code}", "owner_failed"
                ) from exc
            code = _CODES.get(str(problem.get("code")), "owner_failed")
            raise BeadsError(
                str(
                    problem.get("detail") or problem.get("title") or f"HTTP {exc.code}"
                ),
                code,
                details={"owner_error": problem},
            ) from exc
        except http.client.HTTPException as exc:
            raise BeadsError(
                f"the {project_id} task store's response was interrupted", "unavailable"
            ) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise BeadsError(
                f"the {project_id} task store's bd serve is unreachable: {exc}",
                "unavailable",
            ) from exc
        if len(raw) > max_bytes:
            raise BeadsError(
                f"Beads response exceeded its {max_bytes} byte bound", "response_bound"
            )
        try:
            return json.loads(raw) if raw else None
        except ValueError as exc:
            raise BeadsError(
                "Beads response could not be decoded", "owner_failed"
            ) from exc

    def _read(
        self,
        project_id: str,
        path: str,
        query: Mapping[str, Any] | None = None,
        *,
        max_bytes: int | None = None,
    ) -> Any:
        # Reads reach only GET endpoints, so a read action cannot write.
        return self._request(project_id, "GET", path, query, max_bytes=max_bytes)

    # ----------------------------------------------------------------- status

    def task_authority_status(self, project_id: str) -> dict[str, Any]:
        project, authority = self._authority(project_id)
        # Configuration pins the store; a checkout redirect may only agree.
        redirect = project.path / ".beads" / "redirect"
        try:
            if redirect.exists():
                target = Path(redirect.read_text().strip())
                if not target.is_absolute():
                    target = redirect.parent / target
                if target.resolve() != authority.workspace:
                    raise BeadsError(
                        "task_authority_mismatch: checkout redirect names another workspace"
                    )
            observed_uuid = None
            if authority.project_uuid is not None:
                observed_uuid = json.loads(
                    (authority.workspace / "metadata.json").read_text()
                ).get("project_id")
                if observed_uuid != authority.project_uuid:
                    raise BeadsError(
                        "task_authority_mismatch: Beads project identity does not match configuration"
                    )
        except BeadsError:
            raise
        except (OSError, ValueError, AttributeError) as exc:
            raise BeadsError(
                "task_authority_mismatch: Beads identity cannot be verified"
            ) from exc
        latest = self._read(
            project_id,
            "/v0/beads/issues:query",
            {"q": _VIEW_EXPRESSIONS["all"], "all": True, "sort": "updated", "limit": 1},
        )
        items = latest.get("items") if isinstance(latest, Mapping) else None
        row = items[0] if items else {}
        stats = self._read(project_id, "/v0/beads/stats")
        return {
            "project_id": project_id,
            "ref": self.project_ref(project_id),
            "owner": authority.owner,
            "publication_policy": authority.publication_policy,
            "project_uuid": observed_uuid,
            # The newest update changes on every issue write; it is an
            # observation for change notices, not a snapshot identity.
            "revision": f"{row.get('updated_at', '')}|{row.get('id', '')}",
            "summary": stats.get("summary") if isinstance(stats, Mapping) else None,
            "attested": True,
        }

    # ------------------------------------------------------------------ reads

    def get(
        self, project_id: str, bead_id: str, *, includes: Iterable[str] = ()
    ) -> dict[str, Any]:
        includes = set(includes)
        unsupported = includes - {
            "comments",
            "dependencies",
            "dependents",
            "children",
            "blockers",
        }
        if unsupported:
            raise BeadsError(
                "stock's HTTP API has no "
                + ", ".join(sorted(unsupported))
                + " include; `bd history` serves history on the command line",
                "unsupported_capability",
            )
        return self._read(
            project_id,
            f"/v0/beads/issues/{urllib.parse.quote(self._id(bead_id), safe='')}",
            {
                "include_comments": "comments" in includes or None,
                "include_dependents": bool(includes & {"dependents", "children"})
                or None,
            },
        )

    def rows(
        self,
        project_id: str,
        *,
        view: str = "query",
        filters: Mapping[str, Any] | None = None,
        expression: str | None = None,
        order: Mapping[str, Any] | None = None,
        limit: int = 0,
    ) -> list[dict[str, Any]]:
        """One stock list request for a view; `limit` 0 returns every row."""
        if view == "ready":
            if expression or filters:
                raise BeadsError("the ready view takes no expression or filters")
            query = {"limit": limit, "sort": (order or {}).get("field")}
            value = self._read(
                project_id, "/v0/beads/ready", query, max_bytes=MAX_LIST_BYTES
            )
        else:
            if view == "query":
                if expression and filters:
                    raise BeadsError("give expression or filters, not both")
                expression = expression or (
                    filters_to_expression(filters) if filters else None
                )
                if not expression:
                    raise BeadsError("the query view needs an expression or filters")
            elif view in _VIEW_EXPRESSIONS:
                base = _VIEW_EXPRESSIONS[view]
                extra = expression or (
                    filters_to_expression(filters) if filters else None
                )
                expression = f"({base}) AND ({extra})" if extra else base
            else:
                raise BeadsError(
                    f"stock Beads has no {view!r} list over HTTP",
                    "unsupported_capability",
                )
            field = (order or {}).get("field") or (
                "updated" if view == "recent" else None
            )
            value = self._read(
                project_id,
                "/v0/beads/issues:query",
                {
                    "q": expression,
                    "all": view in {"query", "all"} or None,
                    "sort": field,
                    "reverse": bool((order or {}).get("reverse")) or None,
                    "limit": limit,
                },
                max_bytes=MAX_LIST_BYTES,
            )
        items = value.get("items") if isinstance(value, Mapping) else None
        if not isinstance(items, list):
            raise BeadsError("Beads list response has no items", "owner_failed")
        return items

    @staticmethod
    def shape(
        rows: list[dict[str, Any]], projection: str, aggregate: Mapping[str, Any] | None
    ) -> dict[str, Any]:
        if aggregate is not None:
            group_by = aggregate.get("group_by") or []
            group_by = [group_by] if isinstance(group_by, str) else list(group_by)
            columns = [{"type": "issue_type"}.get(field, field) for field in group_by]
            counts = Counter(
                tuple(row.get(column) for column in columns) for row in rows
            )
            return {
                "groups": [
                    {**dict(zip(group_by, key, strict=True)), "count": count}
                    for key, count in sorted(
                        counts.items(),
                        key=lambda item: json.dumps(item[0], default=str),
                    )
                ],
                "total": len(rows),
            }
        if projection == "summary":
            rows = [
                {k: v for k, v in row.items() if k not in _SUMMARY_DROPS}
                for row in rows
            ]
        return {"items": rows, "count": len(rows)}

    def query(
        self,
        *,
        project_ids: list[str],
        view: str = "query",
        filters: Mapping[str, Any] | None = None,
        expression: str | None = None,
        order: Mapping[str, Any] | None = None,
        limit: int = 50,
        cursor: str | None = None,
        projection: str = "summary",
        aggregate: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Stock lists, one request per project, paged from a gateway snapshot."""
        request = {
            "projects": sorted(project_ids),
            "view": view,
            "filters": filters,
            "expression": expression,
            "order": order,
            "projection": projection,
            "aggregate": aggregate,
        }
        key = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        try:
            if cursor:
                page = self.results.continue_snapshot(
                    cursor, query_sha256=key, page_size=limit
                )
            else:
                rows: list[dict[str, Any]] = []
                for project_id in project_ids:
                    for row in self.rows(
                        project_id,
                        view=view,
                        filters=filters,
                        expression=expression,
                        order=order,
                    ):
                        rows.append({**row, "project_id": project_id})
                shaped = self.shape(rows, projection, aggregate)
                if aggregate is not None:
                    return {"kind": "bead_query", "aggregate": shaped, "items": []}
                writer = self.results.start_snapshot(
                    query_sha256=key,
                    source_revision=hashlib.sha256(
                        json.dumps(
                            shaped["items"], sort_keys=True, default=str
                        ).encode()
                    ).hexdigest(),
                    page_size=limit,
                )
                try:
                    for row in shaped["items"]:
                        writer.append(row)
                    page = self.results.finish_snapshot(writer)
                except Exception:
                    writer.abort()
                    raise
        except ResultError as exc:
            raise BeadsError(str(exc), exc.failure_class) from exc
        items = page.pop("rows")
        page.pop("metadata", None)
        return {
            "kind": "bead_query",
            "items": items,
            "page": {"total": page.pop("row_count"), **page},
        }

    def find_by_title(self, project_id: str, text: str) -> list[dict[str, Any]]:
        return self.rows(
            project_id,
            view="query",
            filters={"title": {"op": "contains", "value": text}},
        )

    def dependency_tree(
        self,
        project_id: str,
        root: str,
        *,
        direction: str = "down",
        max_depth: int = 3,
        status: str | None = None,
    ) -> dict[str, Any]:
        return self._read(
            project_id,
            "/v0/beads/dependencies/tree",
            {
                "root_id": self._id(root),
                "direction": direction,
                "max_depth": max_depth,
                "status": status,
            },
        )

    # ----------------------------------------------------------------- writes

    def write(
        self, project_id: str, operation: str, body: Mapping[str, Any], *, actor: str
    ) -> Any:
        """Send one stock write attributed to the gateway's own caller.

        Stock Beads takes `actor` from the request body and otherwise falls back
        to the serving checkout's Git user, so the gateway always supplies the
        identity of the authenticated connection and refuses a body naming
        anyone else.
        """
        if not isinstance(actor, str) or not actor.strip():
            raise BeadsError(
                "Beads write has no authenticated actor", "invalid_request"
            )
        claimed = body.get("actor")
        if claimed is not None and claimed != actor:
            raise BeadsError(
                f"Beads writes are attributed to the authenticated caller {actor!r}; "
                "omit `actor` from the body",
                "invalid_request",
            )
        method, path = _WRITES[operation]
        return self._request(project_id, method, path, body={**body, "actor": actor})
