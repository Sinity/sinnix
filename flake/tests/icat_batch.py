"""Run icat on a private PTY that advertises every image transport."""

import errno
import fcntl
import os
import select
import struct
import subprocess
import sys
import tempfile
import termios
import time
import zlib
from pathlib import Path


def chunk(kind, value):
    return (
        struct.pack(">I", len(value))
        + kind
        + value
        + struct.pack(">I", zlib.crc32(kind + value))
    )


def preview(kitten, folder):
    master, slave = os.openpty()

    def control():
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 640, 480))

    with subprocess.Popen(
        [kitten, "icat", "."],
        cwd=folder,
        stdin=slave,
        stdout=slave,
        preexec_fn=control,
        env={**os.environ, "TERM": "xterm-kitty", "TMUX": ""},
    ) as child:
        os.close(slave)
        try:
            output = b""
            deadline = time.monotonic() + 8
            while b"\x1b[c" not in output:
                if not select.select(
                    [master], [], [], max(0, deadline - time.monotonic())
                )[0]:
                    raise TimeoutError("no device query")
                output += os.read(master, 4096)
            # Direct, temporary file, shared memory, then device attributes.
            os.write(
                master,
                b"".join(b"\x1b_Gi=%d;OK\x1b\\" % n for n in (1, 2, 3)) + b"\x1b[?1;2c",
            )
            frames = bytearray()
            while select.select([master], [], [], max(0, deadline - time.monotonic()))[
                0
            ]:
                try:
                    block = os.read(master, 4096)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break  # slave closed
                    raise
                if not block:
                    break
                frames.extend(block)
            assert child.wait(timeout=2) == 0
            return frames
        finally:
            if child.poll() is None:
                child.kill()
            os.close(master)


def main(kitten):
    if "/" in kitten:
        kitten = str(Path(kitten).resolve())
    with tempfile.TemporaryDirectory() as folder:
        for i in range(2):
            # Trigger conversion so the default shared-memory path is eligible.
            (Path(folder) / f"{i}.png").write_bytes(
                b"\x89PNG\r\n\x1a\n"
                + chunk(b"IHDR", struct.pack(">2I5B", 1280, 16, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress((b"\0" + bytes([i]) * 3840) * 16))
                + chunk(b"IEND", b"")
            )
        frames = preview(kitten, folder)
        assert frames.count(b"\x1b_Ga=T") == 2, frames[:100]
        assert b"t=s" not in frames and b"t=f" not in frames and b"t=t" not in frames
        print("Two batch frames streamed through a terminal offering shared memory.")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "kitten")
