"""The hub's pages, rendered on request from the hub server's own state.

Every page is complete HTML: the browser fetches no data to show state. That
is deliberate -- a phone on a flaky link, or a page left open overnight, still
shows the system as of a timestamp it prints, rather than an empty skeleton
waiting on XHR. Only the *action* buttons need JavaScript, and they talk to the
bounded action API this same process serves.

Five routes, one shell:

  /              the three-second read: a verdict, a row of tiles, then detail
  /state/        agent work across every project, from the operator-state engine
  /work/         what is *running* -- named workloads, not a process list
  /services/     every attested runtime surface, with lifecycle controls
  /reports/      served by Caddy off disk; the pages only link to it

The route table itself lives in shell.PAGES, with a line of prose per route.

These used to be written to static files by a 60s render-on-timer job. They
are rendered on request instead because the hub server already holds the state
they show: a page load reads the live snapshot rather than whatever the last
timer tick happened to catch, and there is no window of pages describing a
system that has since moved on.

Rendering never fails the request on a missing input: a degraded dashboard that
says "hub snapshot unavailable" is more useful than no dashboard.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from .dashboard import render_dashboard
from .probes import load_json
from .services import render_services
from .shell import PAGES, esc
from .state import render_state
from .work import render_work

MANIFEST_SCHEMA = "sinnix-hub-manifest-v1"

ROUTES = (
    "/",
    "/state/",
    "/work/",
    "/services/",
)

# `/work` without the slash is what a person types; Caddy redirects those, but
# a direct client of this socket gets the same courtesy here.
ALIASES = {path.rstrip("/"): path for path in ROUTES if path != "/"}


def is_page_route(path: str) -> bool:
    return path in ROUTES or path in ALIASES


def canonical(path: str) -> str:
    return ALIASES.get(path, path)


def load_manifest(path: Path | None) -> dict[str, Any]:
    """The Nix-generated hub manifest, or an empty one.

    An empty manifest is a renderable state, not an error: every page reads it
    with .get() defaults, so a host with no hub configured still gets pages
    that describe the system rather than a 500.
    """
    if path is None:
        return {}
    manifest, _error = load_json(path)
    if manifest is None or manifest.get("schema") != MANIFEST_SCHEMA:
        return {}
    return manifest


def render(
    path: str,
    manifest: dict[str, Any],
    snapshot: dict[str, Any] | None,
    inventory: dict[str, Any] | None,
    snapshot_error: str | None = None,
    operator_state: dict[str, Any] | None = None,
) -> str:
    generated = (
        dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")
    )
    route = canonical(path)
    if route == "/state/":
        # The engine's own document; the snapshot's observation notice does
        # not describe it.
        return render_state(manifest, operator_state, generated)
    if route == "/work/":
        document = render_work(manifest, snapshot, inventory, generated)
    elif route == "/services/":
        document = render_services(manifest, inventory, generated)
    else:
        document = render_dashboard(
            manifest, snapshot, snapshot_error, inventory, generated
        )
    return observation_notice(document, snapshot)


def observation_notice(document: str, snapshot: dict[str, Any] | None) -> str:
    if not isinstance(snapshot, dict):
        return document
    sections = snapshot.get("sections") or {}
    rows = []
    for name, state in sections.items():
        if not isinstance(state, dict):
            continue
        stamp = state.get("observed_at") or "never observed"
        status = "available" if state.get("available") else "unavailable"
        reason = state.get("degradation")
        rows.append(
            f"<li>{esc(name)}: {status}, {esc(stamp)}{(': ' + esc(str(reason))) if reason else ''}</li>"
        )
    if not rows:
        return document
    notice = (
        '<details class="card"><summary>Observation times and availability</summary><ul>'
        + "".join(rows)
        + "</ul></details>"
    )
    return document.replace("<main>", "<main>" + notice, 1)


__all__ = [
    "ALIASES",
    "MANIFEST_SCHEMA",
    "PAGES",
    "ROUTES",
    "canonical",
    "is_page_route",
    "load_manifest",
    "render",
]
