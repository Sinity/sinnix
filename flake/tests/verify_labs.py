"""Live, disposable lab probes. No product contents are printed."""

import re
import subprocess as sp
import sys
import time
from pathlib import Path

sp.run(
    ["nix", "build", "--no-link", ".#checks.x86_64-linux.check-discovery"], check=True
)
sp.run(
    [sys.executable, "flake/tests/format_guard_test.py", "flake/format-guard.py"],
    check=True,
)
probe = """
import os, socket, sys, time, shutil
assert shutil.which("perf")
from pathlib import Path
assert os.getuid() != 0
assert socket.if_nameindex() == [(1, "lo")]
assert not Path('/run/user').exists()
assert not Path('/var/lib/sinex-current').exists()
assert not Path('/home/' + os.environ['USER']).exists()
for name in sys.argv[1:]:
    file = Path('/lab') / name
    assert file.is_file(), file
    with file.open('rb') as f: assert f.read(1)
    (file.parent / '.lab-write').touch()
if sys.argv[1].startswith("postgresql"):
    assert not Path("/lab/postgresql/postmaster.pid").exists()
    Path("/lab/daemon/store/.lab-write").touch()
else:
    scratch = Path("/lab/data/polylogue/scratch")
    assert not any(scratch.iterdir())
    (scratch / ".lab-write").touch()
assert os.access("/lab", os.W_OK)
print('ready', flush=True)
time.sleep(60)
"""


def verify(labd):
    root = Path(sp.check_output([*labd, "root"], text=True).strip())
    pg = """
set -eu
nats-server --version
echo "local all all trust" > /tmp/hba
echo "listen_addresses=''
unix_socket_directories='/tmp'
hba_file='/tmp/hba'
shared_preload_libraries='timescaledb,pg_stat_statements,auto_explain'
timescaledb.telemetry_level='off'
timescaledb.max_background_workers=0" > /tmp/postgresql.conf
pg_ctl -D /lab/postgresql -w -l /tmp/log -o '-c config_file=/tmp/postgresql.conf' start || { grep -E 'FATAL|PANIC' /tmp/log >&2; exit 1; }
psql -X -h /tmp -U postgres -d sinex -Atc 'select 1' | grep -qx 1
pg_ctl -D /lab/postgresql -w -m fast stop
"""
    sp.run([*labd, "run", "sinex", "--", "/bin/sh", "-c", pg], check=True)

    for product, files in [
        ("sinex", ["postgresql/PG_VERSION", "postgresql/global/pg_control"]),
        (
            "polylogue",
            ["data/polylogue/archive/inputs.db", "data/polylogue/index/index.db"],
        ),
    ]:
        started = time.monotonic()
        with sp.Popen(
            [
                *labd,
                "run",
                product,
                "--",
                "/run/current-system/sw/bin/python3",
                "-c",
                probe,
                *files,
            ],
            stdout=sp.PIPE,
            stderr=sp.PIPE,
            text=True,
        ) as client:
            line = client.stderr.readline()
            print(line, flush=True)
            match = re.fullmatch(r"labd unit=(lab-[a-f0-9]{32}).service\n", line)
            if not match or client.stdout.readline().strip() != "ready":
                raise RuntimeError(client.stderr.read())
            elapsed = time.monotonic() - started
            token = match[1]
            sp.run(
                ["sudo", "-n", "systemctl", "kill", "-s", "KILL", token + ".service"],
                check=True,
            )
            assert client.wait(timeout=15) != 0
            assert (
                sp.run(["sudo", "-n", "test", "!", "-e", root / token]).returncode == 0
            )
            print(
                f"{product}: ready in {elapsed:.2f}s, isolated, removed after kill",
                flush=True,
            )
            # A fork, not a copy: copying Polylogue's archive takes longer than
            # this. The time itself says little about labd, because creating a
            # snapshot also waits for the drive to finish what others wrote.
            assert elapsed < 60

    print("VERDICT PASS both labs, kill cleanup, PostgreSQL recovery, format refusal")


if __name__ == "__main__":
    package = sp.check_output(
        [
            "nix",
            "build",
            "--impure",
            "--no-link",
            "--print-out-paths",
            ".#nixosConfigurations.sinnix-prime.config.system.build.labd",
        ],
        text=True,
    ).strip()
    verify([str(Path(package) / "bin/labd")])
