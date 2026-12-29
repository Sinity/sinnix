"""Host acceptance. Only the sandbox invokes Wayland clients."""

import argparse
import concurrent.futures
import select
import signal
import subprocess as sp
import tempfile
import threading
import time
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("target", choices=["source", "installed", "decisions"])
parser.add_argument("--out", type=Path, help="retain captures under a fresh directory")
args = parser.parse_args()
runner = "sinnix-ui-run"
if args.target == "decisions":
    # Exercise checkout code with disposable paths in the installed lab.
    with tempfile.TemporaryDirectory() as tmp:
        for name in ("decisions.py", "test_decisions.py"):
            (Path(tmp) / name).write_bytes(
                (Path("pkgs/skwir-decisions") / name).read_bytes()
            )
        sp.run(
            [runner, "--input", tmp, "--", "python3", "-m", "unittest", "-v"],
            check=True,
        )
    raise SystemExit
if args.target == "source":
    store = sp.check_output(
        ["nix", "build", "--no-link", "--print-out-paths", ".#sinnix-ui-run"], text=True
    ).strip()
    runner = store + "/bin/" + runner
print(runner, flush=True)
barrier = threading.Barrier(2, timeout=25)


def exchange(p, command):
    p.stdin.write((command + "\necho ready\n").encode())
    p.stdin.flush()
    if (
        not select.select([p.stdout], [], [], 20)[0]
        or p.stdout.readline() != b"ready\n"
    ):
        raise RuntimeError(f"session failed during {command}")


def skwir(name):
    out = root / name
    with sp.Popen(
        [runner, "--out", out, "--input", fixtures, "--", "bash", "-e"],
        stdin=sp.PIPE,
        stdout=sp.PIPE,
    ) as p:
        try:
            exchange(
                p,
                f"export name={name}\n"
                + r"""
for path in /run/user /run/dbus /dev/input /dev/dri; do test ! -e "$path"; done
test "$(ls /home)" = lab
test -z "${DISPLAY-}${SSH_AUTH_SOCK-}${HYPRLAND_INSTANCE_SIGNATURE-}"
test -z "$(grep -vE '^(Inter-| face| *lo:)' /proc/net/dev)"
test -z "$(pgrep -x 'kitty|nvim|noctalia|skwir' || :)"
test ! -w /input/seed
test "$(cat seed)" = initial
echo "$name" >seed
echo "$name" | wl-copy
mkdir -p /tmp/grid/{Left,Right}
touch /tmp/grid/{Left,Right}/"$name.txt"
skwir --new-instance /tmp/grid >/tmp/app 2>&1 &
title() { swaymsg -rt get_tree | jq -r '..|objects|select(.app_id=="org.skwir.skwir")|.name'; }
await_title() {
  for i in {1..100}; do [[ $(title) == *"$1"* ]] && return 0; sleep .05; done
  title >&2; tail /tmp/app >&2; return 1
}
await_title grid
until grim -g '220,80 40x40' -t ppm - | python3 -c 'from PIL import Image; import sys; r,g,b=Image.open(sys.stdin.buffer).getpixel((15,15)); sys.exit(0 if b-r > 80 else 1)'; do sleep .05; done
""",
            )
            barrier.wait()
            folder, x = ("Left", 275) if name == "Amber" else ("Right", 430)
            exchange(
                p,
                f"""
swaymsg seat seat0 cursor set {x} 135 >/dev/null
wlrctl pointer click left
ui-shot selected.png
wtype -k Return
await_title {folder}
wtype -M ctrl -k f -m ctrl
wtype "$name"
await_title "$name in"
""",
            )
            barrier.wait()
            exchange(
                p,
                f"""
[[ $(title) == "$name in"*{folder}* ]]
[[ $(wl-paste) == "$name" && $(cat seed) == "$name" ]]
ui-shot search.png
""",
            )
            p.stdin.close()
            assert p.wait(timeout=5) == 0
        finally:
            if p.poll() is None:
                p.kill()
    print(
        name,
        folder,
        "pointer, keyboard, search, clipboard and writable copy passed",
        flush=True,
    )


def overview():
    with sp.Popen(
        [runner, "--out", root / "shell", "--size", "3840x2160", "--", "bash", "-e"],
        stdin=sp.PIPE,
        stdout=sp.PIPE,
    ) as p:
        try:
            exchange(
                p,
                """
ui-noctalia >/tmp/app 2>&1 &
until noctalia msg panel-open sinity/sinnix-bar:overview >/dev/null 2>&1; do kill -0 $! || { tail /tmp/app >&2; exit 1; }; sleep .1; done
""",
            )
            for page, point, words in [
                (
                    "overview",
                    None,
                    ["Blocked", "measurement", "Watch", "NVMe", "elapsed"],
                ),
                (
                    "cloud",
                    (1913, 1384),
                    ["need you", "codex/parser", "Look now", "Seen", "log captured"],
                ),
                ("owners", (1638, 1384), ["24 owners", "Blocked", "Watch"]),
                ("last", (2330, 1451), ["worker-23", "Watch"]),
                ("runs", (1822, 1384), ["active/running", "active/exited", "Journal"]),
                ("oldest", (1900, 1800, "scroll 6000 0"), ["sample-oldest"]),
                ("jobs", (1736, 1384), ["measurement", "capacity", "Logs"]),
                ("results", (2490, 1450), ["failed", "succeeded", "Logs"]),
            ]:
                if point:
                    x, y, *act = point
                    exchange(
                        p,
                        f"swaymsg seat seat0 cursor set {x} {y} >/dev/null; sleep .2; wlrctl pointer {act[0] if act else 'click left'}",
                    )
                for _ in range(6):
                    exchange(p, "grim -g '1209,1311 1422x789' /out/panel.png")
                    txt = sp.check_output(
                        ["tesseract", root / "shell/panel.png", "stdout", "--psm", "6"],
                        timeout=8,
                        text=True,
                    )
                    if all(word in txt for word in words):
                        break
                else:
                    raise RuntimeError(f"{page} missing {words}: {txt}")
                exchange(p, f"ui-shot {page}.png")
                print(page, words, flush=True)
            p.stdin.close()
            assert p.wait(timeout=5) == 0
        finally:
            if p.poll() is None:
                p.kill()


def lifecycle():
    for size in ("1600x900", "3840x2160"):
        start = time.monotonic()
        rss = sp.check_output(
            [runner, "--size", size, "--", "ps", "-eo", "rss="], timeout=20
        )
        print(
            size,
            round(time.monotonic() - start, 3),
            "seconds to run and exit;",
            sum(map(int, rss.split())),
            "KiB summed guest RSS",
            flush=True,
        )
    for script, expected in [
        ("exit 37", 37),
        ("kill -KILL $(pgrep -x sway); sleep infinity", 1),
    ]:
        assert (
            sp.run([runner, "--", "bash", "-c", script], timeout=15).returncode
            == expected
        )
    assert sp.run([runner, "--", "missing-application"], timeout=15).returncode == 127
    for sig in (signal.SIGTERM, signal.SIGKILL):
        # Kill the caller itself in the second case.
        parent = (
            ["bash", "-c", '"$@" & wait', "caller"] if sig == signal.SIGKILL else []
        )
        with sp.Popen(
            [
                *parent,
                runner,
                "--",
                "bash",
                "-c",
                "trap '' TERM; echo ready; exec sleep infinity",
            ],
            stdout=sp.PIPE,
        ) as p:
            try:
                assert (
                    select.select([p.stdout], [], [], 15)[0]
                    and p.stdout.readline() == b"ready\n"
                )
                p.send_signal(sig)
                p.wait(timeout=5)
                # A surviving descendant would still hold the pipe open.
                assert (
                    select.select([p.stdout], [], [], 5)[0] and p.stdout.read() == b""
                )
            finally:
                if p.poll() is None:
                    p.kill()
    for options in [["--out", fixtures], ["--size", "bad"], ["--input", root / "link"]]:
        assert sp.run([runner, *options, "--", "true"], timeout=10).returncode != 0
    print(
        "exit, compositor death, cancellation, parent death and invalid startup passed",
        flush=True,
    )


with tempfile.TemporaryDirectory() as tmp:
    fixtures = Path(tmp) / "fixtures"
    fixtures.mkdir()
    (fixtures / "seed").write_text("initial")
    root = args.out or Path(tmp) / "results"
    root.mkdir(mode=0o700)
    (root / "link").symlink_to(fixtures)
    try:
        lifecycle()
    finally:
        (root / "link").unlink()
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        list(pool.map(skwir, ["Amber", "Indigo"]))
    assert (fixtures / "seed").read_text() == "initial"
    assert (root / "Amber/search.png").read_bytes() != (
        root / "Indigo/search.png"
    ).read_bytes()
    overview()
