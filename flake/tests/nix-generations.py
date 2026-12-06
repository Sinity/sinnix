"""Generation selection with synthetic profile links and two protected systems."""

from datetime import date, datetime
import os
from pathlib import Path
import runpy
import sys

expired = runpy.run_path(sys.argv[1])["expired"]
profile = Path.cwd() / "system"


def link_generation(number, day):
    link = profile.with_name(f"system-{number}-link")
    target = profile.with_name(f"store-{number}")
    target.mkdir()
    link.symlink_to(target)
    time = datetime.fromisoformat(day + "T12:00:00").timestamp()
    os.utime(link, (time, time), follow_symlinks=False)
    return target


booted = link_generation(1, "2026-08-01")
link_generation(2, "2026-09-01")
link_generation(3, "2026-11-17")
link_generation(4, "2026-11-21")
link_generation(5, "2026-11-22")
activated = link_generation(6, "2026-12-03")
link_generation(7, "2026-12-03")
for number in range(8, 23):
    link_generation(number, "2026-12-06")
profile.symlink_to("system-22-link")

assert expired(profile, {booted, activated, profile.resolve()}, date(2026, 12, 6)) == [
    2,
    3,
    4,
    7,
]
