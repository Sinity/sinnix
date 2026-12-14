"""Render an explicit inspection in a Kitty overlay scoped to its source window."""

import asyncio
import os
import sys
import tempfile
from pathlib import Path


async def inspect(text):
    window = os.environ.get("KITTY_WINDOW_ID", "")
    socket = os.environ.get("KITTY_LISTEN_ON", "")
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if (
        not window.isascii()
        or not window.isdecimal()
        or not socket.startswith("unix:")
        or not runtime
    ):
        return False
    fd, path = tempfile.mkstemp(prefix="sinnix-shell-view-", dir=runtime)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(text)
        process = await asyncio.create_subprocess_exec(
            "kitty",
            "@",
            "--to",
            socket,
            "launch",
            "--type=overlay",
            "--match",
            f"window_id:{window}",
            "--source-window",
            f"id:{window}",
            "--title",
            "Shell assistant",
            "--cwd",
            "current",
            sys.executable,
            __file__,
            path,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            if await asyncio.wait_for(process.wait(), 2) != 0:
                return False
            # The viewer opens the file immediately and unlinks it before drawing.
            for _ in range(20):
                if not Path(path).exists():
                    return True
                await asyncio.sleep(0.05)
            return False
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    except (OSError, TimeoutError):
        return False
    finally:
        Path(path).unlink(missing_ok=True)


if __name__ == "__main__":
    path = Path(sys.argv[1])
    data = path.read_text(encoding="utf-8")
    path.unlink()
    os.environ["LESSSECURE"] = "1"
    os.environ.pop("LESSOPEN", None)
    os.environ.pop("LESSCLOSE", None)
    # A private anonymous pipe feeds less. No shell or edit/execute action.
    import subprocess

    subprocess.run(["less", "-X", "--"], input=data.encode(), check=False)
