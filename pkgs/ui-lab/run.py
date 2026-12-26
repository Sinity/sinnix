"""Host boundary. Replace ourselves so the caller owns bwrap's lifetime."""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys

_, bwrap, manifest, config, *args = sys.argv
p = argparse.ArgumentParser(
    epilog="PTY: sinnix-ui-run --out /absolute/new-dir -- bash -i, then ui-shot view.png and view_image /absolute/new-dir/view.png. Exit ends all clients. Software Sway only, no host integrations.",
    prog="sinnix-ui-run",
    description="Private software Wayland desktop. Use -- bash -i in a PTY or -- PROGRAM ARGS. Inside: swaymsg -t get_tree, wtype, wlrctl pointer, ui-shot NAME.png, ui-noctalia, skwir --new-instance.",
)
p.add_argument("--size", default="1600x900", help="WIDTHxHEIGHT, e.g. 3840x2160")
p.add_argument(
    "--input",
    type=Path,
    help="Dedicated regular-file fixture directory copied into /work",
)
p.add_argument(
    "--out",
    type=Path,
    help="New private directory for /out (view_image on DIR/NAME.png)",
)
p.add_argument("command", nargs=argparse.REMAINDER)
a = p.parse_args(args)
command = a.command[1:] if a.command[:1] == ["--"] else a.command
if not command or not re.fullmatch("[1-9][0-9]{1,3}x[1-9][0-9]{1,3}", a.size):
    p.error("expected WIDTHxHEIGHT and -- PROGRAM [ARGS...]")
c = json.loads(Path(config).read_text())
opts = [
    "--unshare-all",
    "--die-with-parent",
    "--new-session",
    "--hostname",
    "ui-lab",
    "--proc",
    "/proc",
    "--dev",
    "/dev",
    "--tmpfs",
    "/dev/shm",
    "--tmpfs",
    "/tmp",
    "--dir",
    "/home/lab",
    "--dir",
    "/work",
    "--symlink",
    c["shell"],
    "/bin/sh",
    "--symlink",
    c["shell"],
    "/bin/bash",
    "--symlink",
    c["env"],
    "/usr/bin/env",
    "--chdir",
    "/work",
]
for path in Path(manifest).read_text().splitlines():
    opts.extend(["--ro-bind", path, path])


def dedicated(path):
    original = path
    path = Path(os.path.abspath(path))
    if (
        ".." in original.parts
        or path.resolve() != path
        or path == Path.home()
        or len(path.parts) < 3
    ):
        p.error(f"need a dedicated directory without symlinks: {path}")
    return path


if a.input:
    sensitive = {
        ".git",
        ".ssh",
        ".gnupg",
        ".aws",
        ".config",
        ".env",
        ".netrc",
        ".codex",
        ".claude",
        ".kube",
        ".local",
    }
    source = dedicated(a.input)
    if sensitive.intersection(source.parts) or source.parts[1] in {
        "sys",
        "dev",
        "proc",
        "run",
        "etc",
        "nix",
    }:
        p.error("use a dedicated fixture directory, not system or credential paths")
    for root, dirs, files in os.walk(source, onerror=lambda e: p.error(str(e))):
        for name in dirs + files:
            item = Path(root) / name
            mode = item.lstat().st_mode
            if (
                name in sensitive
                or name.startswith(".env.")
                or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))
            ):
                p.error(f"unsafe fixture: {item}")
    if not source.is_dir():
        p.error("input must be a directory")
    opts.extend(["--ro-bind", str(source), "/input"])
if a.out:
    out = dedicated(a.out)
    if a.input and out.is_relative_to(source):
        p.error("output inside input")
    try:
        out.mkdir(mode=0o700)
    except OSError as e:
        p.error(str(e))
    opts.extend(["--bind", str(out), "/out"])
else:
    opts.extend(["--dir", "/out"])
os.closerange(3, os.sysconf("SC_OPEN_MAX"))
fd = os.memfd_create("mounts", 0)
os.write(fd, b"".join(os.fsencode(arg) + b"\0" for arg in opts))
os.lseek(fd, 0, 0)
os.execve(
    bwrap,
    [bwrap, "--args", str(fd), "--", "python3", c["guest"], config, a.size, *command],
    {
        "PATH": c["path"],
        "HOME": "/home/lab",
        "USER": "lab",
        "LANG": "C.UTF-8",
        "TERM": "xterm-256color",
    },
)
