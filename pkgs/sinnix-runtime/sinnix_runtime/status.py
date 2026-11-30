"""`sinnix status` -- one-call system status for agents.

Thin, read-only composition over sources that are already authoritative
elsewhere: systemd's failed and activating units in both managers, the health
sweep's believed status per key (/run/sinnix/health-state.json), the runtime
inventory's acknowledged outages, and this repo's Beads workspace, resolved
from the caller's CWD. No new state -- a source that is unreachable renders as
one "unavailable" line rather than a traceback.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from sinnix_lib.ledger import utc_ts

from sinnix_lib.atomic_json import read_json

from . import inventory as runtime_inventory
from .health import current_state, delivery_path

SCHEMA = "sinnix-status-v1"

SYSTEMCTL_TIMEOUT = 3.0
BD_TIMEOUT = 8.0
BD_HEAD_LIMIT = 5
TITLE_MAX = 88


def list_attention_units(
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[dict[str, Any]] | None:
    """Failed and activating units of both managers, from systemctl's JSON
    listing. None when neither manager answered."""
    units: list[dict[str, Any]] = []
    answered = False
    for manager in ("system", "user"):
        argv = ["systemctl", *(["--user"] if manager == "user" else [])]
        argv += [
            "list-units",
            "--all",
            "--state=failed,activating",
            "--output=json",
            "--no-pager",
        ]
        try:
            result = runner(
                argv,
                capture_output=True,
                text=True,
                timeout=SYSTEMCTL_TIMEOUT,
                check=False,
            )
            rows = json.loads(result.stdout) if result.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            rows = None
        if not isinstance(rows, list):
            continue
        answered = True
        units.extend(
            {
                "unit": row.get("unit"),
                "manager": manager,
                "active_state": row.get("active"),
                "sub_state": row.get("sub"),
            }
            for row in rows
            if isinstance(row, dict) and row.get("active") in {"failed", "activating"}
        )
    return units if answered else None


def read_static_inventory(path: Path) -> dict[str, Any] | None:
    return runtime_inventory.load(path)[0]


# Lane statuses that mean something is wrong now, as opposed to "unknown"
# (not yet sampled) or "healthy".
FAILING_LANE_STATUSES = frozenset({"failed", "stale", "degraded", "stuck", "error"})


def failing_lanes(freshness: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        row
        for row in freshness.get("non_healthy") or []
        if row.get("status") in FAILING_LANE_STATUSES
    ]


def desktop_delivery(path: Path | None = None) -> dict[str, Any]:
    value = read_json(path or delivery_path(), {})
    return value if isinstance(value, dict) else {}


def system_verdict(
    units: list[dict[str, Any]],
    lanes: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """(status, one-line summary) -- the three-second read."""
    failed = [u for u in units if u.get("active_state") == "failed"]
    activating = [u for u in units if u.get("active_state") == "activating"]
    problems: list[str] = []
    if failed:
        names = ", ".join(str(u["unit"]) for u in failed[:3])
        problems.append(
            f"{len(failed)} unit{'s' if len(failed) != 1 else ''} failed ({names})"
        )
    if activating:
        problems.append(
            f"{len(activating)} unit{'s' if len(activating) != 1 else ''} stuck activating"
        )
    if lanes:
        names = ", ".join(str(row["key"]) for row in lanes[:3])
        problems.append(
            f"{len(lanes)} health lane{'s' if len(lanes) != 1 else ''} failing ({names})"
        )
    if problems:
        return "attention", "Needs attention: " + "; ".join(problems) + "."
    return "healthy", "The system is healthy."


def acknowledged_outages(inventory: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(inventory, dict):
        return []
    units = inventory.get("units")
    if not isinstance(units, dict):
        return []
    rows = []
    for name, unit in sorted(units.items()):
        if not isinstance(unit, dict):
            continue
        reason = unit.get("expectedDown")
        if not isinstance(reason, str) or not reason:
            continue
        rows.append({"surface": name, "unit": unit.get("unit"), "reason": reason})
    return rows


def capture_freshness(keys: dict[str, Any] | None) -> dict[str, Any]:
    """Counts plus the non-healthy list from the health sweep's state
    (capture/payload/publisher/service/socket/mount keys alike)."""
    if not isinstance(keys, dict) or not keys:
        return {"available": False}
    non_healthy = sorted(
        (
            {"key": key, "status": value.get("status")}
            for key, value in keys.items()
            if isinstance(value, dict) and value.get("status") not in (None, "healthy")
        ),
        key=lambda row: row["key"],
    )
    return {
        "available": True,
        "total": len(keys),
        "healthy": len(keys) - len(non_healthy),
        "non_healthy": non_healthy,
    }


def bd_ready_head(
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    limit: int = BD_HEAD_LIMIT,
    timeout: float = BD_TIMEOUT,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, Any]:
    """Head of `bd ready --json`. `{"available": False}` on any failure --
    no resolvable workspace, `bd` missing, a timeout, malformed output --
    which is deliberately indistinguishable at this layer: every one of
    those means "nothing to show", never a traceback."""
    try:
        result = runner(
            ["bd", "ready", "--json"],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"available": False}
    if result.returncode != 0:
        return {"available": False}
    try:
        items = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {"available": False}
    if not isinstance(items, list):
        return {"available": False}
    head = [
        {
            "id": item.get("id"),
            "title": item.get("title"),
            "priority": item.get("priority"),
        }
        for item in items[:limit]
        if isinstance(item, dict)
    ]
    return {"available": True, "total": len(items), "ready": head}


def compose(
    *,
    static_inventory_path: Path | None = None,
    list_units: Callable[[], list[dict[str, Any]] | None] = list_attention_units,
    read_health: Callable[[], dict[str, Any]] = current_state,
    read_static: Callable[[Path], dict[str, Any] | None] = read_static_inventory,
    bd_head: Callable[[], dict[str, Any]] = bd_ready_head,
    read_delivery: Callable[[], dict[str, Any]] = desktop_delivery,
) -> dict[str, Any]:
    if static_inventory_path is None:
        static_inventory_path = runtime_inventory.default_path()
    inventory = read_static(static_inventory_path)
    units = list_units()

    result: dict[str, Any] = {"schema": SCHEMA, "generated_at": utc_ts()}
    freshness = capture_freshness(read_health())
    result["desktop_delivery"] = read_delivery()
    if units is None:
        result["system"] = {
            "status": "unavailable",
            "summary": "systemd did not answer for either manager",
        }
    else:
        status, summary = system_verdict(units, failing_lanes(freshness))
        result["system"] = {
            "status": status,
            "summary": summary,
            "failed_units": [u for u in units if u["active_state"] == "failed"],
            "attention_units": [u for u in units if u["active_state"] == "activating"],
        }
    result["acknowledged_outages"] = acknowledged_outages(inventory)
    result["capture_freshness"] = freshness
    result["beads"] = bd_head()
    return result


def _truncate(text: Any, width: int = TITLE_MAX) -> str:
    text = str(text)
    return text if len(text) <= width else text[: width - 1] + "…"


def render_human(data: dict[str, Any]) -> str:
    lines: list[str] = []
    system = data.get("system") or {}
    lines.append(f"sinnix status — {data.get('generated_at', '?')}")
    lines.append("")
    delivery = data.get("desktop_delivery") or {}
    if delivery.get("status") == "failed":
        lines.append(
            "Desktop notices are not being delivered (last attempt failed at "
            f"{delivery.get('at', '?')}: notify-send missing or no session bus)."
        )
        lines.append("")
    lines.append(str(system.get("summary", "system status unknown")))
    for unit in system.get("failed_units") or []:
        lines.append(f"  FAILED      {unit.get('unit')} ({unit.get('manager')})")
    for unit in system.get("attention_units") or []:
        lines.append(f"  ACTIVATING  {unit.get('unit')} ({unit.get('manager')})")

    acked = data.get("acknowledged_outages") or []
    if acked:
        lines.append("")
        lines.append(
            f"Acknowledged outages ({len(acked)}, do not re-report as incidents):"
        )
        for row in acked:
            lines.append(
                f"  - {row['surface']} ({row.get('unit') or '?'}) — {row['reason']}"
            )

    freshness = data.get("capture_freshness") or {}
    if freshness.get("available"):
        lines.append("")
        lines.append(
            f"Capture/health lanes: {freshness['healthy']}/{freshness['total']} healthy"
        )
        for row in freshness.get("non_healthy", []):
            lines.append(f"  - {row['key']} — {row['status']}")
    else:
        lines.append("")
        lines.append("Capture/health lanes: unavailable")

    beads = data.get("beads") or {}
    if beads.get("available"):
        lines.append("")
        lines.append(f"Beads ready ({len(beads['ready'])} of {beads['total']}):")
        for item in beads["ready"]:
            lines.append(f"  - {item['id']}  {_truncate(item['title'])}")

    return "\n".join(lines) + "\n"


def render_attention(data: dict[str, Any]) -> str:
    """The machine part of the session-start context: only what needs
    attention, one line each; empty when the machine is healthy."""
    lines: list[str] = []
    delivery = data.get("desktop_delivery") or {}
    if delivery.get("status") == "failed":
        lines.append(
            f"- desktop notices failing since {delivery.get('at', '?')} "
            "(alerts are not reaching the operator)"
        )
    system = data.get("system") or {}
    if system.get("status") == "unavailable":
        lines.append(f"- {system.get('summary')}")
    for unit in system.get("failed_units") or []:
        lines.append(f"- unit failed: {unit.get('unit')} ({unit.get('manager')})")
    for unit in system.get("attention_units") or []:
        lines.append(f"- unit stuck activating: {unit.get('unit')}")
    for row in failing_lanes(data.get("capture_freshness") or {}):
        lines.append(f"- health lane {row['status']}: {row['key']}")
    acked = data.get("acknowledged_outages") or []
    if not lines and not acked:
        return ""
    out = []
    if lines:
        out.append("Machine needs attention (`sinnix status` for detail):")
        out.extend(lines)
    if acked:
        out.append(
            "Known-down on purpose (do not re-report): "
            + ", ".join(f"{row['surface']} ({row['reason']})" for row in acked)
        )
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sinnix status")
    parser.add_argument(
        "--json", action="store_true", help="Emit the composed document as JSON."
    )
    parser.add_argument(
        "--attention",
        action="store_true",
        help=(
            "Print only what needs attention, one line each (the session-start "
            "context); silent when the machine is healthy."
        ),
    )
    parser.add_argument(
        "--inventory", type=Path, default=runtime_inventory.default_path()
    )
    args = parser.parse_args(argv)

    if args.attention:
        data = compose(
            static_inventory_path=args.inventory,
            bd_head=lambda: {"available": False},
        )
        text = render_attention(data)
        if text:
            sys.stdout.write(text)
        return 0

    data = compose(static_inventory_path=args.inventory)
    if args.json:
        print(json.dumps(data, sort_keys=True))
    else:
        sys.stdout.write(render_human(data))
    return 0
