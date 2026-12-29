"""The activation guard refuses an activation that would end the session."""

import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

guard_path = sys.argv[1]
spec = importlib.util.spec_from_file_location("activation_guard", guard_path)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

# Dry-activate lines of an activation that stops system and user slices.
incident = """would stop the following units: below.service, memory-stall-killer.service, nix-build.slice, nix.slice, postgresql.service, system-critical.slice, system.slice, user-1000.slice
would NOT stop the following changed units: user@1000.service
would activate the configuration...
would reload the following units: dbus-broker.service, firewall.service
would restart the following units: home-manager-sinity.service, nix-daemon.service, sshd.service
would start the following units: below.service, postgresql.service
"""
assert guard.parse(incident) == [
    ("stop", "nix-build.slice"),
    ("stop", "nix.slice"),
    ("stop", "system-critical.slice"),
    ("stop", "system.slice"),
    ("stop", "user-1000.slice"),
], guard.parse(incident)

benign = """would stop the following units: below.service, postgresql.service
would NOT stop the following changed units: user@1000.service
would reload the following units: dbus-broker.service
would restart the following units: nix-daemon.service, sshd.service
"""
assert guard.parse(benign) == []
for unit in (
    "user@1000.service",
    "session-3.scope",
    "display-manager.service",
    "greetd.service",
    "systemd-logind.service",
    "dbus-broker.service",
):
    assert guard.parse(f"would restart the following units: {unit}\n"), unit

# The user-manager passes: switch-to-configuration's user dry run and
# Home Manager's sd-switch --dry-run, as they print.
user_output = """would stop the following user units: agentctl-pools.service, nix-build.slice
would NOT restart the following user units: wayland-wm@start\\x2dhyprland.service
would restart the following user units: graphical-session.target
Stopping units: sinnix-capture-screen.service, agent-cli.slice
Restarting units: kitty.service
Starting units: app-chatgpt.service
"""
changes = guard.parse_user(user_output)
assert ("stop", "nix-build.slice") in changes and (
    "stop",
    "agent-cli.slice",
) in changes, changes
assert ("restart", "graphical-session.target") in changes and (
    "restart",
    "kitty.service",
) in changes
assert ("stop", "app-chatgpt.service") not in changes and all(
    u != "app-chatgpt.service" for _, u in changes
)
assert sorted(u for _, u in changes if guard.user_disruptive(u)) == [
    "agent-cli.slice",
    "graphical-session.target",
    "kitty.service",
    "nix-build.slice",
]
assert not guard.user_disruptive("sinnix-capture-screen.service")
assert guard.user_disruptive("wayland-wm@start\\x2dhyprland.service")

# Ways in: listed when the dry run restarts them, and checked afterwards.
assert guard.ways_in_restarting(
    incident + "would restart the following units: sshd.service\n"
) == ["sshd.service"]
assert guard.ways_in_restarting(
    "would stop the following units: interception-tools.service, postgresql.service\n"
) == ["interception-tools.service"]
with tempfile.TemporaryDirectory() as tmp:
    wants = Path(tmp, "etc/systemd/system/multi-user.target.wants")
    wants.mkdir(parents=True)
    for unit in (
        "interception-tools.service",
        "sshd.service",
        "ran-once.service",
        "skipped.service",
        "getty@.service",
    ):
        (wants / unit).write_text("")
    states = {
        "interception-tools.service": {
            "ActiveState": "inactive",
            "Type": "simple",
            "Result": "success",
        },
        "sshd.service": {"ActiveState": "active"},
        "ran-once.service": {
            "ActiveState": "inactive",
            "Type": "oneshot",
            "Result": "success",
            "ExecMainExitTimestampMonotonic": "123",
        },
        "skipped.service": {"ActiveState": "inactive", "ConditionResult": "no"},
    }
    found = guard.wanted_not_running(
        Path(tmp), "system", show=lambda u: states.get(u, {})
    )
    assert found == ["interception-tools.service"], found

# Home Manager's wants count when given (its unit directory is not under
# etc/systemd/user).
with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp, "home/default.target.wants")
    home.mkdir(parents=True)
    (home / "polylogue-live.service").write_text("")
    assert (
        guard.wanted_not_running(
            Path(tmp), "user", show=lambda u: {"ActiveState": "inactive"}
        )
        == []
    )
    assert guard.wanted_not_running(
        Path(tmp),
        "user",
        show=lambda u: {"ActiveState": "inactive"},
        unit_dirs=(Path(tmp, "home"),),
    ) == ["polylogue-live.service"]

# A stopped Home Manager unit the user targets want: Home Manager starts it
# once, on the new definition; the user pass does not.
dry = """would restart the following user units: sinnix-agent-gateway-mcp.service
Stopping units: sinnix-agent-gateway-mcp.service
Starting units: nm-applet.service, polylogue-live.service
"""
report = guard.starts_report(
    ["interception-tools.service", "nix-gc.service"],
    ["phone-compare.service"],
    True,
    dry,
)
assert report == [
    "ways in that are not running and will be started (system pass, new definitions): interception-tools.service",
    "system units wanted and not running, will be started (system pass, new definitions): nix-gc.service",
    "user units Home Manager will start once it has linked the new units (sd-switch, new definitions): nm-applet.service, polylogue-live.service",
    "NixOS user units wanted and not running, will be started after Home Manager's activation (new definitions): phone-compare.service",
], report
unchanged = guard.starts_report([], ["polylogue-live.service"], False, "")
assert unchanged == [
    "user units wanted and not running that this switch will NOT start (Home Manager unchanged): polylogue-live.service"
], unchanged
assert guard.starts_report(
    [], [], False, "would start the following user units: foo.service\n"
) == [
    "user units the user pass will start after reloading the user manager: foo.service"
]

with tempfile.TemporaryDirectory() as tmp:
    record = Path(tmp, "ways-in")
    record.write_text("sshd.service\ninterception-tools.service\n")
    assert guard.ways_in_active(record, active=lambda unit: True) == 0
    assert guard.ways_in_active(record, active=lambda unit: unit != "sshd.service") == 5

with tempfile.TemporaryDirectory() as tmp:
    cgroups, proc = Path(tmp, "cgroup"), Path(tmp, "proc")
    for unit, pid, comm in (
        ("holder.service", "41", "claude"),
        ("plain.service", "42", "python3"),
    ):
        (cgroups / unit).mkdir(parents=True)
        (cgroups / unit / "cgroup.procs").write_text(f"{pid}\n")
        (proc / pid).mkdir(parents=True)
        (proc / pid / "comm").write_text(f"{comm}\n")
    assert guard.agent_holders(
        ["holder.service", "plain.service", "gone.service"],
        cgroup_of=lambda unit: "" if unit == "gone.service" else f"/{unit}",
        cgroup_root=cgroups,
        proc_root=proc,
    ) == ["holder.service"]

with tempfile.TemporaryDirectory() as tmp:
    current, new = Path(tmp, "current"), Path(tmp, "new")
    for root, names in (
        (current, ["agent.slice", "nix-build.slice"]),
        (new, ["agent.slice"]),
    ):
        (root / "etc/systemd/user").mkdir(parents=True)
        for name in names:
            (root / "etc/systemd/user" / name).write_text("[Slice]\n")

    def running(_manager, _unit):
        return True

    def idle(_manager, _unit):
        return False

    assert guard.removed_slices(current, new, "user", running) == ["nix-build.slice"]
    assert guard.removed_slices(current, new, "user", idle) == []
    assert guard.removed_slices(new, new, "user", running) == []
    assert guard.removed_slices(current, new, "system", running) == []

    # The command line: a refusal exits 3 and names the units; the override
    # lets a planned reboot window through.
    tool = Path(tmp, "bin/switch-to-configuration")
    tool.parent.mkdir()
    tool.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write({incident!r})\n")
    tool.chmod(0o755)
    user_tool = Path(tmp, "bin/.switch-to-configuration-wrapped")
    user_tool.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stderr.write('would stop the following user units: sinex-session.service\\n')\n"
    )
    user_tool.chmod(0o755)
    fake_sudo = Path(tmp, "sudo-bin/sudo")
    fake_sudo.parent.mkdir()
    fake_sudo.write_text('#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n')
    fake_sudo.chmod(0o755)
    fake_systemctl = fake_sudo.parent / "systemctl"
    fake_systemctl.write_text("#!/bin/sh\nexit 0\n")
    fake_systemctl.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_sudo.parent}:{os.environ.get('PATH', '')}"}
    env.pop("SINNIX_SWITCH_ALLOW_DISRUPTION", None)
    refused = subprocess.run(
        [sys.executable, guard_path, tmp, str(current)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert refused.returncode == 3, refused
    for unit in ("system.slice", "user-1000.slice", "nix-build.slice"):
        assert unit in refused.stderr, refused.stderr
    # A clean system pass with a user pass that would stop an agent slice.
    tool.write_text(
        f"#!{sys.executable}\nprint('would restart the following units: sshd.service')\n"
    )
    user_tool.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stderr.write('would stop the following user units: agent-cli.slice\\n')\n"
    )
    user_refused = subprocess.run(
        [sys.executable, guard_path, tmp, str(new)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert user_refused.returncode == 3, user_refused
    assert "would stop user agent-cli.slice" in user_refused.stderr, user_refused.stderr
    user_tool.unlink()
    missing = subprocess.run(
        [sys.executable, guard_path, tmp, str(new)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert missing.returncode == 2, missing
    user_tool.write_text(f"#!{sys.executable}\n")
    user_tool.chmod(0o755)
    tool.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write({incident!r})\n")
    allowed = subprocess.run(
        [sys.executable, guard_path, tmp, str(current)],
        capture_output=True,
        text=True,
        env={**env, "SINNIX_SWITCH_ALLOW_DISRUPTION": "1"},
    )
    assert allowed.returncode == 0, allowed

# Secrets: each one that is gone is named; a system with none is refused.
with tempfile.TemporaryDirectory() as tmp:
    systems = {"full": ("api-key", "backup-key"), "fewer": ("api-key",), "none": ()}
    for name, secrets in systems.items():
        Path(tmp, name).mkdir()
        Path(tmp, name, "activate").write_text(
            "#!/bin/sh\n"
            + "".join(
                f'_truePath="/run/agenix.d/$_agenix_generation/{secret}"\n'
                for secret in secrets
            )
        )

    def compare(new, current):
        return subprocess.run(
            [
                sys.executable,
                guard_path,
                "--secrets",
                f"{tmp}/{new}",
                f"{tmp}/{current}",
            ],
            capture_output=True,
            text=True,
        )

    fewer = compare("fewer", "full")
    assert fewer.returncode == 0 and "no longer installed: backup-key" in fewer.stdout
    assert "api-key" not in fewer.stdout, fewer.stdout
    none = compare("none", "full")
    assert none.returncode == 4, none
    assert "SINNIX_SECRET_DECLARATIONS" in none.stderr, none.stderr
    assert "api-key" in none.stdout and "backup-key" in none.stdout, none.stdout
    assert compare("none", "none").returncode == 4
    assert compare("full", "full").stdout == ""
    assert compare("full", "none").returncode == 0
print(
    "activation guard: refuses slice, session and login stops and a system without secrets"
)
