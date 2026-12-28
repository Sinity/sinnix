import os
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path

SOURCE = Path(os.environ["QUIET"])

with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
    root = Path(tmp)
    tools, runtime = root / "bin", root / "run"
    tools.mkdir()
    runtime.mkdir()
    # Drops the isolation options and runs the command with nothing hidden.
    (tools / "bwrap").write_text(
        '#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n'
    )
    (tools / "bwrap").chmod(0o755)
    # The machine running this check may have a sound card. Pretend it has none.
    ls = shutil.which("ls")
    (tools / "ls").write_text(
        f'#!/bin/sh\ncase "$2" in /dev/snd|/proc/asound) exit 0;; esac\nexec {ls} "$@"\n'
    )
    (tools / "ls").chmod(0o755)

    def run():
        env = {
            **os.environ,
            "PATH": f"{tools}:{os.environ['PATH']}",
            "XDG_RUNTIME_DIR": str(runtime),
        }
        return subprocess.run(
            ["bash", str(SOURCE), "echo", "PLAYED"],
            env=env,
            capture_output=True,
            text=True,
        )

    free = run()
    assert free.returncode == 0 and "PLAYED" in free.stdout, free
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(runtime / "pipewire-0"))
        held = run()
    assert held.returncode == 97 and "PLAYED" not in held.stdout, held
    (runtime / "pipewire-0").unlink()
    (runtime / "pulse").mkdir()
    (runtime / "pulse/native").touch()
    held = run()
    assert held.returncode == 97 and "PLAYED" not in held.stdout, held
