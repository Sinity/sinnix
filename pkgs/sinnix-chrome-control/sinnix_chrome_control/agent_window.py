"""Open a browser window for agent work and park it on the hidden workspace.

Agents share the operator's cookie jar, so the isolation boundary is a
window: agent work never navigates a tab the operator reads and never takes
focus. The window opens on a marker page, is identified by that marker in the
compositor, must stay tiled, unpinned, non-fullscreen and invisible on the
agent workspace for three consecutive checks, and only then navigates to the
requested URL. Any failure closes only the created target, disables the
temporary rules and returns focus to the operator's client. Transactions are
serialized so concurrent markers cannot compete for rule handles.
"""

from __future__ import annotations

import fcntl
import os
import random
import time
from pathlib import Path

from . import cdp
from .cdp import Failure, compact, pretty, warn
from .compositor import (
    SUMMON_BINDING,
    Hyprctl,
    Transaction,
    agent_workspace,
    find_hyprctl,
)

LOCK_SECONDS = 15


def _lock() -> int:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    handle = os.open(
        Path(runtime) / "sinnix-chrome-agent-window.lock",
        os.O_WRONLY | os.O_CREAT,
        0o600,
    )
    deadline = time.monotonic() + LOCK_SECONDS
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(handle)
                raise Failure(
                    "timed out waiting to create an agent browser window"
                ) from None
            time.sleep(0.05)


def _marker_targets(marker: str) -> list[str]:
    return sorted(
        {
            target["id"]
            for target in cdp.targets()
            if marker in (target.get("title") or "")
            or marker in (target.get("url") or "")
        }
    )


def agent_window(url: str) -> None:
    browser = cdp.browser_ws_url()
    lock = _lock()
    try:
        _transaction(browser, url)
    finally:
        os.close(lock)


def _connect() -> tuple[Transaction, str]:
    executable = find_hyprctl()
    instances: list | None = None
    transaction = None
    if executable:
        hyprctl = Hyprctl(executable)
        instances = hyprctl.json("instances", "-j") or []
        if len(instances) == 1:
            os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = instances[0].get("instance", "")
        if (
            os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
            and hyprctl.run("clients", "-j").returncode == 0
        ):
            transaction = Transaction(hyprctl)
            transaction.record()
    if transaction is None or not transaction.focus_before:
        signature = (
            "set" if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") else "missing"
        )
        raise Failure(
            "agent-window requires a live Hyprland compositor with a focused operator client; "
            f"hyprctl={executable or 'unavailable'}; "
            f"instances={len(instances) if instances is not None else 'unknown'}; "
            f"signature={signature}; "
            f"focus={(transaction and transaction.focus_before) or 'unavailable'}"
        )
    return (
        transaction,
        f"hyprctl={executable}; instances={len(instances or [])}; signature=set",
    )


def _transaction(browser: str, url: str) -> None:
    compositor, diagnostics = _connect()
    try:
        compositor.clear_stale_rules()
    except Failure as failure:
        warn(failure.message or "")
        raise Failure("failed to clear stale agent-window compositor rules") from None
    compositor.record()
    if not compositor.focus_before:
        raise Failure(
            "focused operator client disappeared while clearing stale agent-window rules"
        )

    marker = f"sinnix-agent-window-{os.getpid()}-{random.randrange(32768)}-{random.randrange(32768)}"
    page_id = ""
    retained = False
    try:
        try:
            compositor.install_rules()
        except Failure as failure:
            warn(failure.message or "")
            raise Failure(
                "failed to install temporary agent-window compositor rules"
            ) from None
        compositor.assert_unchanged("before CDP target creation")

        try:
            response = cdp.send(
                browser,
                "Target.createTarget",
                {
                    "url": f"data:text/html,<title>{marker}</title>",
                    "newWindow": True,
                    "background": True,
                },
            )
        except Failure as failure:
            if failure.message:
                warn(failure.message)
            raise Failure(
                f"failed to create agent browser target (status {failure.status})",
                failure.status,
            ) from None
        if response.get("error") not in (None, False):
            raise Failure(pretty(response))
        page_id = cdp.dig(response, "result", "targetId") or ""
        if not page_id:
            raise Failure(
                f"CDP created no target ID for agent window\n{pretty(response)}"
            )
        compositor.assert_unchanged("after CDP target creation")

        address = None
        for _ in range(40):
            time.sleep(0.1)
            compositor.assert_unchanged("while identifying target")
            matches = {
                client.get("address")
                for client in compositor.hyprctl.clients()
                if client.get("class") == "google-chrome"
                and marker in (client.get("title") or "")
            }
            if len(matches) == 1:
                address = matches.pop()
                break

        parked = False
        stable = 0
        observed: dict | None = None
        visible = None
        if address:
            workspace = agent_workspace()
            for _ in range(20):
                time.sleep(0.1)
                compositor.assert_unchanged("while verifying target placement")
                client = next(
                    (
                        c
                        for c in compositor.hyprctl.clients()
                        if c.get("address") == address
                    ),
                    None,
                )
                observed = client and {
                    "workspace": (client.get("workspace") or {}).get("name"),
                    "floating": client.get("floating"),
                    "pinned": client.get("pinned"),
                    "fullscreen": client.get("fullscreen"),
                }
                monitors = compositor.hyprctl.json("monitors", "-j") or []
                visible = any(
                    (m.get("activeWorkspace") or {}).get("name") == workspace
                    for m in monitors
                )
                if (
                    observed
                    and observed["workspace"] == workspace
                    and not visible
                    and observed["floating"] is False
                    and observed["pinned"] is False
                    and observed["fullscreen"] == 0
                ):
                    stable += 1
                    if stable >= 3:
                        parked = True
                        break
                else:
                    stable = 0

        if not parked:
            raise Failure(
                f"window {page_id} opened but was not verified on {agent_workspace()}; "
                f"last compositor state: {compact(observed) if observed else 'unavailable'}; "
                f"visible={'unknown' if visible is None else str(visible).lower()}; "
                f"stable_checks={stable}; focus_before={compositor.focus_before}; {diagnostics}"
            )

        page = cdp.page_ws_url(page_id)
        if not page:
            raise Failure("parked agent target disappeared before navigation")
        try:
            navigated = cdp.send(page, "Page.navigate", {"url": url})
        except Failure as failure:
            if failure.message:
                warn(failure.message)
            raise Failure(
                f"failed to navigate parked agent target {page_id} (status {failure.status})",
                failure.status,
            ) from None
        if navigated.get("error") not in (None, False):
            raise Failure(pretty(navigated))
        compositor.assert_unchanged("after navigating agent window")

        compositor.disable_rules()
        compositor.assert_unchanged("after agent-window transaction")
        print(
            compact(
                {
                    "id": page_id,
                    "url": url,
                    "parked": True,
                    "workspace": agent_workspace(),
                    "show_with": SUMMON_BINDING,
                }
            )
        )
        retained = True
    finally:
        if not retained:
            _roll_back(compositor, browser, page_id, marker)


def _roll_back(
    compositor: Transaction, browser: str, page_id: str, marker: str
) -> None:
    """Undo a failed transaction: rules, the created target, operator focus."""
    try:
        compositor.disable_rules()
    except Failure as failure:
        warn(failure.message or "")
    if not page_id:
        try:
            found = _marker_targets(marker)
        except Failure:
            found = []
        page_id = found[0] if len(found) == 1 else ""
    if page_id:
        try:
            cdp.send(browser, "Target.closeTarget", {"targetId": page_id})
        except Failure:
            warn(f"failed to close created agent target: {page_id}")
    compositor.restore_focus()
