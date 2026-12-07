"""The activation guard refuses what ended the session on 2026-12-07."""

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

# The dry-activate lines of the activation that ended the session.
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
    allowed = subprocess.run(
        [sys.executable, guard_path, tmp, str(current)],
        capture_output=True,
        text=True,
        env={**env, "SINNIX_SWITCH_ALLOW_DISRUPTION": "1"},
    )
    assert allowed.returncode == 0, allowed
print("activation guard: refuses slice, session and login stops; override passes")
