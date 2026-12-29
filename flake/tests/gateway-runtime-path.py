"""Exercise a gateway's installed wrapper, not the development shell's PATH.

No live services, credentials, projects or queue are accessed. The stdio server
is launched in an empty temporary home; only executable version/help probes run.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

COMMANDS = {
    "bash": "--version",
    "pueue": "--version",
    "agentctl-run": "--help",
    "git": "--version",
    "gh": "--version",
    "bd": "--version",
    "nix": "--version",
    "systemd-run": "--version",
    "systemctl": "--version",
}


def main(executable: str) -> None:
    executable = str(Path(executable).resolve())
    with tempfile.TemporaryDirectory(prefix="gateway-runtime-path-") as tmp:
        root = Path(tmp)
        config = root / "gateway.json"
        config.write_text(json.dumps({"stateDir": str(root / "state"), "projects": {}}))
        with (root / "stdout").open("wb") as out, (root / "stderr").open("wb") as err:
            proc = subprocess.Popen(
                [
                    executable,
                    "--config",
                    str(config),
                    "--principal",
                    "operator",
                    "serve",
                ],
                env={"HOME": tmp, "PATH": "/no-inherited-tools", "LANG": "C.UTF-8"},
                cwd=tmp,
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=err,
            )
            child_env: dict[str, str] = {}
            child_exe = ""
            try:
                deadline = time.monotonic() + 8.0
                # Observe the final Python interpreter, not the short-lived wrapper.
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        raise AssertionError((root / "stderr").read_text())
                    proc_root = Path(f"/proc/{proc.pid}")
                    try:
                        exe = proc_root.joinpath("exe").resolve()
                        if "python" in exe.name:
                            fields = (
                                proc_root.joinpath("environ").read_bytes().split(b"\0")
                            )
                            child_env = {
                                k.decode(): v.decode()
                                for entry in fields
                                if b"=" in entry
                                for k, v in [entry.split(b"=", 1)]
                            }
                            child_exe = str(exe)
                            break
                    except FileNotFoundError:
                        pass
                    time.sleep(0.025)
                assert child_env, "could not observe installed gateway interpreter"
                paths = {
                    name: shutil.which(name, path=child_env.get("PATH", ""))
                    for name in COMMANDS
                }
                missing = [name for name, path in paths.items() if path is None]
                assert not missing, (
                    f"installed gateway misses runtime tools: {missing}; "
                    f"compared {sorted(COMMANDS)} against its PATH "
                    f"{child_env.get('PATH', '')}"
                )
                for name, arg in COMMANDS.items():
                    probe = subprocess.run(
                        [paths[name], arg],
                        env=child_env,
                        cwd=tmp,
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    assert probe.returncode == 0, (
                        f"{name}: {probe.returncode}: {probe.stderr}"
                    )
                print(
                    json.dumps(
                        {"result": "pass", "tools": paths, "interpreter": child_exe},
                        sort_keys=True,
                    )
                )
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: gateway-runtime-path.py INSTALLED_GATEWAY")
    main(sys.argv[1])
