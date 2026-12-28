"""Runs only inside the new mount and PID namespaces."""

import json
import os
import shutil
import subprocess as sp
import sys
import time
import uuid
from pathlib import Path

_, config, size, *command = sys.argv
c = json.loads(Path(config).read_text())
home = Path.home()
runtime = Path("/run/lab")
if "DBUS_SESSION_BUS_ADDRESS" not in os.environ:
    os.umask(0o077)
    runtime.mkdir(parents=True)
    Path("/etc").mkdir(exist_ok=True)
    Path("/etc/machine-id").write_text(uuid.uuid4().hex + "\n")
    Path("/etc/passwd").write_text(
        f"lab:x:{os.getuid()}:{os.getgid()}::{home}:/bin/bash\n"
    )
    Path("/etc/group").write_text(f"lab:x:{os.getgid()}:\n")
    for key, sub in {
        "CONFIG": ".config",
        "DATA": ".local/share",
        "CACHE": ".cache",
        "STATE": ".local/state",
    }.items():
        (home / sub).mkdir(parents=True)
        os.environ[f"XDG_{key}_HOME"] = str(home / sub)
    os.environ.update(
        XDG_RUNTIME_DIR=str(runtime),
        XDG_DATA_DIRS=c["data"],
        XDG_SESSION_TYPE="wayland",
        __EGL_VENDOR_LIBRARY_DIRS=str(
            Path(c["drivers"]).parents[1] / "share/glvnd/egl_vendor.d"
        ),
        FONTCONFIG_FILE=c["fonts"],
        SHELL="/bin/bash",
        WLR_BACKENDS="headless",
        WLR_HEADLESS_OUTPUTS="1",
        WLR_RENDERER="pixman",
        LIBGL_ALWAYS_SOFTWARE="1",
        LIBGL_DRIVERS_PATH=c["drivers"],
        GDK_BACKEND="wayland",
        QT_QPA_PLATFORM="wayland",
        PATH="/bin:" + os.environ["PATH"],
    )
    if Path("/input").exists():
        shutil.copytree("/input", "/work", dirs_exist_ok=True)
        for item in [Path("/work"), *Path("/work").rglob("*")]:
            item.chmod(item.stat().st_mode | 0o200)
    Path("/bin/ui-shot").write_text("""#!/bin/bash
set -eu
[[ $1 =~ ^[a-zA-Z0-9_-]+[.]png$ ]] || exit 2
grim -t png /tmp/frame-$$.png
trap 'rm -f /out/.$$.tmp /tmp/frame-$$.png' EXIT
cp /tmp/frame-$$.png /out/.$$.tmp
mv -T /out/.$$.tmp "/out/$1"
""")
    Path("/bin/ui-shot").chmod(0o700)
    Path("/bin/ui-noctalia").write_text(f"""#!/bin/bash
exec python3 {c["example"]} {config}
""")
    Path("/bin/ui-noctalia").chmod(0o700)
    os.execvp(
        "dbus-run-session",
        ["dbus-run-session", "--config-file=" + c["bus"], "--", "python3", *sys.argv],
    )

Path("/tmp/sway").write_text(
    f"xwayland disable\noutput * bg #171921 solid_color\noutput * mode {size} scale 1\nseat seat0 fallback true\n"
)
sway = sp.Popen(["sway", "-c", "/tmp/sway"], stdin=sp.DEVNULL)
deadline = time.monotonic() + 10
while sway.poll() is None and time.monotonic() < deadline:
    try:
        os.environ["SWAYSOCK"] = str(next(runtime.glob("sway-ipc*.sock")))
        os.environ["WAYLAND_DISPLAY"] = next(
            x.name for x in runtime.glob("wayland-*") if x.is_socket()
        )
        outputs = json.loads(
            sp.check_output(["swaymsg", "-rt", "get_outputs"], timeout=2)
        )
        rect = outputs[0]["rect"]
        if f"{rect['width']}x{rect['height']}" == size:
            sp.run(["grim", "-t", "ppm", "-"], stdout=sp.DEVNULL, check=True, timeout=2)
            break
    except (StopIteration, IndexError, sp.SubprocessError):
        pass
    time.sleep(0.03)
else:
    sys.exit("ui-lab: Sway exited or failed IPC/output/capture readiness")
# Some clients require continuous seat capabilities and an initial XKB map.
# Prime it before any application connects. Each wtype invocation then
# supplies its own temporary map.
pointer = sp.Popen([c["pointer"]])
# Keep stdin open without consuming any of the caller's PTY.
keyboard = sp.Popen(["wtype", "-k", "Escape", "-"], stdin=sp.PIPE)
while time.monotonic() < deadline:
    inputs = json.loads(sp.check_output(["swaymsg", "-rt", "get_inputs"], timeout=1))
    if any(i["type"] == "pointer" for i in inputs) and any(
        i.get("xkb_layout_names") for i in inputs
    ):
        break
    time.sleep(0.025)
else:
    sys.exit("virtual seat failed")
try:
    child = sp.Popen(command)
except OSError as e:
    print(f"ui-lab: {e}", file=sys.stderr)
    sys.exit(127 if isinstance(e, FileNotFoundError) else 126)
while True:
    pid, status = os.wait()
    if pid in (sway.pid, pointer.pid, keyboard.pid):
        sys.exit("ui-lab: Sway or virtual input exited during command")
    if pid == child.pid:
        code = os.waitstatus_to_exitcode(status)
        sys.exit(code if code >= 0 else 128 - code)
