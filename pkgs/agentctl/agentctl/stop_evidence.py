"""Only attribute a SIGKILL when the pressure service named the exact unit."""

import subprocess


def pressure_stop(outcome, ended):
    unit = outcome.get("unit")
    if not unit or not ended or outcome.get("exit_code") != 137:
        return False
    try:
        log = subprocess.run(
            [
                "journalctl",
                "--user",
                "_SYSTEMD_USER_UNIT=sinnix-pressure.service",
                "--since",
                f"@{int(ended) - 60}",
                "--until",
                f"@{int(ended) + 60}",
                "--no-pager",
                "-o",
                "cat",
            ],
            capture_output=True,
            # An uncached journal took over 3 s, and a host short of memory
            # is when this is asked. Only exit 137 pays for it.
            timeout=20,
            text=True,
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if log.returncode:
        return False
    automatic = False
    for line in log.stdout.splitlines():
        if line.startswith("  stopped "):
            if automatic and line.startswith(f"  stopped {unit} "):
                return True
        else:
            automatic = line.startswith("pressure memory=")
    return False
