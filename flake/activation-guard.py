"""Refuse a live activation that would stop the desktop session or a slice.

switch-to-configuration stops every unit whose definition disappears from
/etc/systemd, and a stopped slice takes everything inside it with it.
This reads what the new generation's own `dry-activate` would stop or
restart, what its user-manager pass and Home Manager's sd-switch would stop
or restart (both run in their dry-run modes), and which running slices' definitions it would remove (system
and user manager, compared from the two store paths), and
refuses before anything changes. It also prints what the switch will
start and when (starts_report). A planned reboot window passes
SINNIX_SWITCH_ALLOW_DISRUPTION=1 (or uses `boot`, which activates nothing).

usage: activation-guard.py NEW_TOPLEVEL [CURRENT_TOPLEVEL [WAYS_IN_RECORD]]
       activation-guard.py --secrets NEW_TOPLEVEL [CURRENT_TOPLEVEL]
       activation-guard.py --ways-in-active WAYS_IN_RECORD
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

# Units whose stop or restart ends the session, a slice's members, or the
# ability to log in again.
DISRUPTIVE = (
    re.compile(r".*\.slice"),
    re.compile(r"user@\d+\.service"),
    re.compile(r"user-runtime-dir@\d+\.service"),
    re.compile(r"session-.*\.scope"),
    re.compile(r"display-manager\.service"),
    re.compile(r"greetd\.service"),
    re.compile(r"systemd-logind\.service"),
    re.compile(r"dbus(-broker)?\.service"),
)
ACTIONS = {
    "would stop the following units:": "stop",
    "would restart the following units:": "restart",
}
# The same for the user manager: its slices, the session targets, the
# compositor and terminals. Units whose processes include an agent are
# found from their cgroups (agent_holders).
USER_DISRUPTIVE = (
    re.compile(r".*\.slice"),
    re.compile(r".*\.scope"),
    re.compile(r"graphical-session(-pre)?\.target"),
    re.compile(r"wayland-session.*\.target"),
    re.compile(r"wayland-wm.*\.service"),
    re.compile(r".*hyprland.*\.service"),
    re.compile(r".*kitty.*\.service"),
    re.compile(r"dbus(-broker)?\.service"),
)
AGENT_COMMANDS = frozenset({"claude", "codex", "pi", "agy", "gemini"})
USER_ACTIONS = {
    # switch-to-configuration's user pass (dry-activate)
    "would stop the following user units:": "stop",
    "would restart the following user units:": "restart",
    # sd-switch, Home Manager's activation (--dry-run)
    "Stopping units:": "stop",
    "Restarting units:": "restart",
}
OVERRIDE = "SINNIX_SWITCH_ALLOW_DISRUPTION"
# How the operator gets in: listed first when they will restart, and checked
# active again after the activation.
WAYS_IN = (
    "interception-tools.service",
    "greetd.service",
    "display-manager.service",
    "systemd-logind.service",
    "sshd.service",
    "NetworkManager.service",
    "tailscaled.service",
)


def disruptive(unit: str) -> bool:
    return any(pattern.fullmatch(unit) for pattern in DISRUPTIVE)


def parse(output: str) -> list[tuple[str, str]]:
    """(action, unit) for every disruptive unit dry-activate names."""
    found = []
    for line in output.splitlines():
        line = line.strip()
        for prefix, action in ACTIONS.items():
            if line.startswith(prefix):
                units = [u.strip() for u in line[len(prefix) :].split(",")]
                found += [(action, u) for u in units if u and disruptive(u)]
    return found


def parse_user(output: str) -> list[tuple[str, str]]:
    """(action, unit) for every unit the user-manager passes would stop or restart."""
    found = []
    for line in output.splitlines():
        line = line.strip()
        for prefix, action in USER_ACTIONS.items():
            if line.startswith(prefix):
                found += [
                    (action, u.strip())
                    for u in line[len(prefix) :].split(",")
                    if u.strip()
                ]
    return found


def user_disruptive(unit: str) -> bool:
    return any(pattern.fullmatch(unit) for pattern in USER_DISRUPTIVE)


def agent_holders(
    units: list[str],
    cgroup_of=None,
    cgroup_root=Path("/sys/fs/cgroup"),
    proc_root=Path("/proc"),
) -> list[str]:
    """Units whose cgroup holds an agent CLI process."""

    def live_cgroup(unit: str) -> str:
        result = subprocess.run(
            ["systemctl", "--user", "show", "-p", "ControlGroup", "--value", unit],
            capture_output=True,
            text=True,
        )
        return result.stdout.strip()

    cgroup_of = cgroup_of or live_cgroup
    holders = []
    for unit in units:
        cgroup = cgroup_of(unit)
        if not cgroup:
            continue
        procs = cgroup_root / cgroup.lstrip("/") / "cgroup.procs"
        try:
            pids = procs.read_text().split()
        except OSError:
            continue
        for pid in pids:
            try:
                comm = (proc_root / pid / "comm").read_text().strip()
            except OSError:
                continue
            if comm in AGENT_COMMANDS:
                holders.append(unit)
                break
    return holders


def hm_generation(root: Path) -> Path | None:
    """The Home Manager generation a system generation activates."""
    user = os.environ.get("USER") or Path.home().name
    unit = root / "etc/systemd/system" / f"home-manager-{user}.service"
    match = (
        re.search(r"/nix/store/[a-z0-9]+-home-manager-generation", unit.read_text())
        if unit.exists()
        else None
    )
    return Path(match.group(0)) if match else None


def user_dry_run(current: Path, new: Path) -> str:
    """What the user-manager passes of an activation would do, without effect.

    switch-to-configuration's own user pass, run as this user in its
    dry-activate mode, then Home Manager's sd-switch with --dry-run between
    the Home Manager generations the two system generations start.
    """
    binary = (new / "bin/.switch-to-configuration-wrapped").resolve()
    if not binary.is_file():
        raise FileNotFoundError(
            f"{binary}: no switch-to-configuration binary to dry-run the user pass"
        )
    runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    env = {
        "HOME": os.environ.get("HOME", "/"),
        "PATH": "/run/current-system/sw/bin",
        "XDG_RUNTIME_DIR": runtime,
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus",
        "__NIXOS_SWITCH_TO_CONFIGURATION_PARENT_EXE": str(binary),
        "TOPLEVEL": str(new),
        "OLD_TOPLEVEL": str(current),
        "NIXOS_ACTION": "dry-activate",
    }
    output = subprocess.run([str(binary)], capture_output=True, text=True, env=env)
    text = output.stdout + output.stderr
    old_hm, new_hm = hm_generation(current), hm_generation(new)
    if new_hm and old_hm != new_hm:
        sd_switch = re.search(
            r"/nix/store/[^ ]+/bin/sd-switch", (new_hm / "activate").read_text()
        )
        if sd_switch:
            command = [
                sd_switch.group(0),
                "--dry-run",
                "--new-units",
                str(new_hm / "home-files/.config/systemd/user"),
            ]
            if old_hm:
                command[2:2] = [
                    "--old-units",
                    str(old_hm / "home-files/.config/systemd/user"),
                ]
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                env={**os.environ, "XDG_RUNTIME_DIR": runtime},
            )
            text += result.stdout + result.stderr
    return text


def is_active(manager: str, unit: str) -> bool:
    command = [
        "systemctl",
        *(["--user"] if manager == "user" else []),
        "is-active",
        "--quiet",
        unit,
    ]
    return subprocess.run(command).returncode == 0


def removed_slices(
    current: Path, new: Path, manager: str, active=is_active
) -> list[str]:
    """Active slices the running generation defines and the new one does not.

    Compared from the two store paths, as switch-to-configuration compares
    them: a definition that disappears is a unit it stops.
    """

    def slices(root: Path) -> set[str]:
        directory = root / "etc/systemd" / manager
        return (
            {p.name for p in directory.glob("*.slice")} if directory.is_dir() else set()
        )

    return sorted(s for s in slices(current) - slices(new) if active(manager, s))


WANTS_TARGETS = (
    "multi-user",
    "graphical",
    "default",
    "sysinit",
    "basic",
    "graphical-session",
)


def wanted_not_running(
    new: Path, manager: str, show=None, unit_dirs: tuple[Path, ...] = ()
) -> list[str]:
    """Units the new generation's targets want that are not running now.

    unit_dirs adds further unit directories (Home Manager's) whose
    <target>.target.wants count as well.

    The activation's report calls these "new units were started" afterwards,
    and no other list names them beforehand. Oneshots that already ran this
    boot and units skipped by a condition are left out.
    """

    def live_show(unit: str) -> dict[str, str]:
        command = [
            "systemctl",
            *(["--user"] if manager == "user" else []),
            "show",
            unit,
            "-p",
            "ActiveState",
            "-p",
            "Type",
            "-p",
            "Result",
            "-p",
            "ConditionResult",
            "-p",
            "ExecMainExitTimestampMonotonic",
        ]
        out = subprocess.run(command, capture_output=True, text=True).stdout
        return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)

    show = show or live_show
    names = set()
    for root in (new / "etc/systemd" / manager, *unit_dirs):
        for target in WANTS_TARGETS:
            directory = root / f"{target}.target.wants"
            if directory.is_dir():
                names |= {p.name for p in directory.iterdir()}
    found = []
    for unit in sorted(names):
        if unit.endswith("@.service"):
            continue
        props = show(unit)
        if props.get("ActiveState") in ("active", "activating", "reloading"):
            continue
        if props.get("ConditionResult") == "no":
            continue
        ran = props.get("ExecMainExitTimestampMonotonic", "0") not in ("", "0")
        if props.get("Type") == "oneshot" and props.get("Result") == "success" and ran:
            continue
        found.append(unit)
    return found


def listed(output: str, prefix: str) -> list[str]:
    """The units on every line of output that starts with prefix."""
    return sorted(
        {
            u.strip()
            for line in output.splitlines()
            if line.strip().startswith(prefix)
            for u in line.strip()[len(prefix) :].split(",")
            if u.strip()
        }
    )


def starts_report(
    system_wanted: list[str],
    user_wanted: list[str],
    hm_changed: bool,
    user_output: str,
) -> list[str]:
    """What the switch will start, in the order it starts them.

    The system pass starts the active system targets after its reload, which
    starts every unit they want that is not running, on its new definition.
    The user pass then starts only the user units it names (changed units it
    stopped); it leaves the user targets alone (modules/home-manager.nix).
    Home Manager's activation, when its generation changes, links the new
    units, sd-switch starts the stopped units the targets want, and then the
    user targets are started, which starts the NixOS user units they want.
    With Home Manager unchanged nothing starts the user targets.
    """
    lines = []
    ways_in = [u for u in system_wanted if u in WAYS_IN]
    others = [u for u in system_wanted if u not in WAYS_IN]
    if ways_in:
        lines.append(
            "ways in that are not running and will be started (system pass, new definitions): "
            + ", ".join(ways_in)
        )
    if others:
        lines.append(
            "system units wanted and not running, will be started (system pass, new definitions): "
            + ", ".join(others)
        )
    user_pass = listed(user_output, "would start the following user units:")
    if user_pass:
        lines.append(
            "user units the user pass will start after reloading the user manager: "
            + ", ".join(user_pass)
        )
    home = listed(user_output, "Starting units:")
    if home:
        lines.append(
            "user units Home Manager will start once it has linked the new units (sd-switch, new definitions): "
            + ", ".join(home)
        )
    if user_wanted and hm_changed:
        lines.append(
            "NixOS user units wanted and not running, will be started after Home Manager's activation (new definitions): "
            + ", ".join(user_wanted)
        )
    elif user_wanted:
        lines.append(
            "user units wanted and not running that this switch will NOT start (Home Manager unchanged): "
            + ", ".join(user_wanted)
        )
    return lines


def ways_in_restarting(output: str) -> list[str]:
    """Ways in that the system dry run stops or restarts."""
    named = set()
    for line in output.splitlines():
        line = line.strip()
        for prefix in (
            "would stop the following units:",
            "would restart the following units:",
        ):
            if line.startswith(prefix):
                named |= {u.strip() for u in line[len(prefix) :].split(",")}
    return [u for u in WAYS_IN if u in named]


def ways_in_active(path: Path, active=None) -> int:
    """After an activation: every way in recorded as active before still is."""
    active = active or (lambda unit: is_active("system", unit))
    expected = [u for u in path.read_text().split() if u] if path.exists() else []
    down = [u for u in expected if not active(u)]
    for unit in expected:
        print(
            f"sinnix activation: way in {unit}: {'NOT ACTIVE' if unit in down else 'active'}"
        )
    if down:
        print(
            "sinnix activation: FAILED: these ways in are not running after the activation: "
            + ", ".join(down),
            file=sys.stderr,
        )
        return 5
    return 0


def installed_secrets(root: Path) -> set[str]:
    """The secrets a generation's activation script decrypts (agenix)."""
    return set(
        re.findall(
            r'^_truePath="/run/agenix\.d/\$_agenix_generation/([^"]+)"$',
            (root / "activate").read_text(),
            re.MULTILINE,
        )
    )


def secrets_kept(new: Path, current: Path) -> int:
    """Name each secret the new generation no longer installs; refuse if none is left."""
    kept, before = installed_secrets(new), installed_secrets(current)
    for name in sorted(before - kept):
        print(f"sinnix activation guard: secret no longer installed: {name}")
    if before and not kept:
        print(
            "sinnix activation guard: refusing; the new system installs none of the "
            f"{len(before)} secrets of the running one. It was built without the "
            "private secrets map (SINNIX_SECRET_DECLARATIONS).",
            file=sys.stderr,
        )
        return 4
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["--secrets"]:
        return secrets_kept(
            Path(argv[1]), Path(argv[2] if len(argv) > 2 else "/run/current-system")
        )
    if argv[:1] == ["--ways-in-active"]:
        return ways_in_active(Path(argv[1]))
    new = Path(argv[0]).resolve()
    current = Path(argv[1] if len(argv) > 1 else "/run/current-system").resolve()
    record = Path(argv[2]) if len(argv) > 2 else None
    result = subprocess.run(
        ["sudo", "-n", str(new / "bin/switch-to-configuration"), "dry-activate"],
        capture_output=True,
        text=True,
    )
    output = result.stdout + result.stderr
    if result.returncode != 0:
        sys.stderr.write(output)
        print("sinnix activation guard: dry-activate failed; refusing", file=sys.stderr)
        return 2
    restarting = ways_in_restarting(output)
    if restarting:
        print(
            "sinnix activation guard: ways in that will restart: "
            + ", ".join(restarting)
        )
    if record is not None:
        record.write_text(
            "\n".join(u for u in WAYS_IN if is_active("system", u)) + "\n"
        )
    problems = [f"would {a} {u}" for a, u in parse(output)]
    try:
        user_output = user_dry_run(current, new)
        user_changes = parse_user(user_output)
    except OSError as error:
        print(
            f"sinnix activation guard: cannot dry-run the user manager ({error}); refusing",
            file=sys.stderr,
        )
        return 2
    old_hm, new_hm = hm_generation(current), hm_generation(new)
    hm_changed = new_hm is not None and old_hm != new_hm
    hm_units = (new_hm / "home-files/.config/systemd/user",) if new_hm else ()
    for line in starts_report(
        wanted_not_running(new, "system"),
        wanted_not_running(new, "user", unit_dirs=() if hm_changed else hm_units),
        hm_changed,
        user_output,
    ):
        print(f"sinnix activation guard: {line}")
    problems += [f"would {a} user {u}" for a, u in user_changes if user_disruptive(u)]
    problems += [
        f"would stop or restart user {u}, which holds an agent session"
        for u in agent_holders(sorted({u for _, u in user_changes}))
    ]
    for manager in ("system", "user"):
        problems += [
            f"would stop {manager} {s}: running, and its definition disappears"
            for s in removed_slices(current, new, manager)
        ]
    if not problems:
        print(
            "sinnix activation guard: no slice, session or login unit is stopped or restarted"
        )
        return 0
    report = "\n".join(f"  {p}" for p in problems)
    if os.environ.get(OVERRIDE) == "1":
        print(
            f"sinnix activation guard: {OVERRIDE}=1, proceeding despite:\n{report}",
            file=sys.stderr,
        )
        return 0
    print(
        "sinnix activation guard: refusing; this activation would end running "
        f"sessions or slices:\n{report}\n"
        "Keep those definitions in the configuration, or activate at the next "
        f"boot (`boot`), or set {OVERRIDE}=1 in a planned reboot window.",
        file=sys.stderr,
    )
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
