"""Select expired links from the NixOS system profile."""

import argparse
import re
import subprocess
from datetime import date, datetime, timedelta
from pathlib import Path


def expired(profile: Path, protected: set[Path], today: date) -> list[int]:
    generations = []
    for link in profile.parent.glob(f"{profile.name}-*-link"):
        match = re.fullmatch(rf"{re.escape(profile.name)}-(\d+)-link", link.name)
        if match and link.is_symlink():
            generations.append((int(match[1]), link))
    generations.sort(reverse=True)

    this_monday = today - timedelta(days=today.weekday())
    older_weeks = set()
    remove = []
    for number, link in generations[15:]:
        day = datetime.fromtimestamp(link.lstat().st_mtime).date()
        monday = day - timedelta(days=day.weekday())
        age = (this_monday - monday).days
        if 7 <= age <= 56 and monday not in older_weeks:
            older_weeks.add(monday)
            continue
        if link.resolve() not in protected:
            remove.append(number)
    return sorted(remove)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nix-env", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    profile = Path("/nix/var/nix/profiles/system")
    protected = {
        path.resolve(strict=True)
        for path in (profile, Path("/run/current-system"), Path("/run/booted-system"))
    }
    remove = expired(profile, protected, date.today())
    if not remove:
        return
    print("Expired NixOS generations:", *remove, flush=True)
    if args.apply:
        subprocess.run(
            [
                args.nix_env,
                "--profile",
                str(profile),
                "--delete-generations",
                *map(str, remove),
            ],
            check=True,
        )


if __name__ == "__main__":
    main()
