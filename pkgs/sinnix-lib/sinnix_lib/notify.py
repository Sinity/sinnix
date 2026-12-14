"""Desktop notifications across sessions and curated phone inbox notifications.

System-manager callers deliver on the recipient's bus as the recipient.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

USER_BUS_ROOT = Path("/run/user")
# Replaced with the Nix store path of libnotify's notify-send at build time;
# falls back to PATH when run from a source checkout.
NOTIFY_SEND = "@notifySend@"
SETPRIV = "@setpriv@"


def _session_delivery(
    args: list[str], bus: Path
) -> tuple[list[str], dict[str, str]] | None:
    """Use the receiving account's identity and its explicit session bus."""
    env = dict(
        os.environ,
        DBUS_SESSION_BUS_ADDRESS=f"unix:path={bus}",
        XDG_RUNTIME_DIR=str(bus.parent),
    )
    if os.geteuid() != 0:
        return args, env
    import pwd

    bridge = SETPRIV if not SETPRIV.startswith("@") else shutil.which("setpriv")
    if bridge is None:
        return None
    try:
        uid = int(bus.parent.name)
        if uid <= 0 or str(uid) != bus.parent.name:
            return None
        account = pwd.getpwuid(uid)
    except (ValueError, KeyError, OverflowError):
        return None
    env.update(HOME=account.pw_dir, USER=account.pw_name, LOGNAME=account.pw_name)
    return [
        bridge,
        f"--reuid={account.pw_uid}",
        f"--regid={account.pw_gid}",
        "--init-groups",
        "--",
        *args,
    ], env


def _desktop_delivery(args: list[str], env: dict[str, str] | None = None) -> bool:
    try:
        return (
            subprocess.run(
                args, check=False, capture_output=True, env=env, timeout=2
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def notify_desktop(
    title: str,
    body: str,
    *,
    urgency: str = "normal",
    app_name: str = "sinnix",
    user_bus_root: Path = USER_BUS_ROOT,
) -> bool:
    """Best-effort desktop notification; True when at least one delivery
    succeeded. Never raises — notification is advisory by definition.
    """
    exe = (
        NOTIFY_SEND if not NOTIFY_SEND.startswith("@") else shutil.which("notify-send")
    )
    if exe is None:
        return False
    args = [exe, f"--urgency={urgency}", f"--app-name={app_name}", title, body]
    if os.geteuid() != 0 and os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        return _desktop_delivery(args)
    delivered = False
    for bus in sorted(user_bus_root.glob("*/bus")):
        uid = bus.parent.name
        if uid == "0" or not bus.is_socket():
            continue
        delivery = _session_delivery(args, bus)
        if delivery is not None and _desktop_delivery(*delivery):
            delivered = True
    return delivered


def notify_phone(title: str, body: str, *, key: str, window: int = 300) -> bool:
    """Queue a curated phone alarm once per key/window, without network IO.

    Dispatcher notify writes the existing durable inbox; the phone drains it
    later. Bound even the local command and never retry from the caller.
    """
    import hashlib
    import json
    import time

    from .atomic import atomic_publish
    from .lock import LockBusy, flock
    from .paths import runtime_dir, user_runtime_dir

    try:
        exe = shutil.which("sinnix-phone-dispatcher")
        if exe is None:
            return False
        command = [exe, "notify", title, body]
        env = None
        if os.geteuid() == 0:
            # System OnFailure paths enqueue as the graphical session owner,
            # so the phone drain can read and remove the inbox files.
            buses = [
                bus
                for bus in sorted(USER_BUS_ROOT.glob("*/bus"))
                if bus.parent.name != "0" and bus.is_socket()
            ]
            if not buses:
                return False
            delivery = _session_delivery(command, buses[0])
            if delivery is None:
                return False
            command, env = delivery
            root = runtime_dir() / "phone-notifications"
        else:
            root = user_runtime_dir() / "sinnix/phone-notifications"
        root.mkdir(parents=True, exist_ok=True)
        with flock(root / "lock", blocking=False):
            state = root / "recent.json"
            now = time.time()
            try:
                recent = json.loads(state.read_text())
            except (OSError, ValueError):
                recent = {}
            if not isinstance(recent, dict):
                recent = {}
            recent = {
                k: v
                for k, v in recent.items()
                if isinstance(v, (int, float)) and 0 <= now - v < window
            }
            token = hashlib.sha256(key.encode()).hexdigest()
            if token in recent:
                return False
            # Reserve before delivery, so an unavailable sink cannot cause a
            # burst of attempts. State contains hashes, never notification text.
            recent[token] = now
            atomic_publish(state, json.dumps(recent).encode(), fsync=False, mode=0o600)
            return (
                subprocess.run(
                    command,
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2,
                    env=env,
                ).returncode
                == 0
            )
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, LockBusy):
        return False
