"""Transient, offline Btrfs forks of the two declared product stores."""

import hashlib
import json
import os
import pwd
import re
import runpy
import select
import subprocess as sp
import sys
import tempfile
import time
import uuid
from pathlib import Path

SW = Path("/run/current-system/sw")
BIN = SW / "bin"
PRODUCTS = {"polylogue": "polylogue", "sinex": "sinexd"}
ARCHIVE = Path("data/polylogue/archive")
SCRATCH = Path("data/polylogue/scratch")
INDEX = Path("data/polylogue/index")
CONFIG = json.loads(Path(sys.argv[1]).read_text())
# A snapshot stays on the filesystem of its source, so every volume has a cut
# directory. ROOT, one of them, also holds the links and the receipts.
ROOTS = {Path(volume): Path(root) for volume, root in CONFIG["roots"].items()}
ROOT = Path(CONFIG["root"])
OWNER = pwd.getpwnam(CONFIG["user"])
SELF = [sys.executable, "-I", str(Path(__file__).resolve()), sys.argv[1]]
os.environ["PATH"] = str(BIN)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def subvolume(*args):
    sp.run(["btrfs", "-q", "subvolume", *args], check=True)


def usable(root):
    root.mkdir(exist_ok=True)
    require(
        root.resolve() == root
        and root.stat().st_uid == 0
        and root.stat().st_mode & 0o077 == 0,
        f"unsafe lab directory: {root}",
    )
    return root


def root_for(path):
    """The cut directory on the volume that holds PATH."""
    volumes = [volume for volume in ROOTS if path.is_relative_to(volume)]
    require(volumes, f"no cut directory is declared for the volume of {path}")
    return usable(ROOTS[max(volumes, key=lambda volume: len(volume.parts))])


def place(token, name):
    """Where one part of a cut lies, or None when the cut has no such part."""
    found = [root / token / name for root in ROOTS.values()]
    return next((part for part in found if part.exists()), None)


def parts_of(product, source, readonly):
    """The subvolumes of one product, in the order in which they are cut."""
    # Cut the index first. The archive may be ahead of it, never behind.
    parts = [(product, source)]
    if product == "polylogue":
        if (source / INDEX).is_symlink():
            parts.append(("index", (source / INDEX).resolve(strict=True)))
        parts.append(("archive", source / ARCHIVE))
        # The reader empties scratch on open. Only rollback preserves it.
        if readonly:
            parts.append(("scratch", source / SCRATCH))
    return parts


def cut(token, product, readonly=False, source=None, prefix=""):
    source = source or Path(CONFIG[product])
    if product == "sinex":
        require(
            not (source / "maintenance-hold").exists(),
            f"Sinex maintenance hold: {source}/maintenance-hold exists",
        )
        pg = source / "postgresql"
        require(not any((pg / "pg_tblspc").iterdir()), "external tablespaces")
        for name in ("pg_wal", "base", "global"):
            part = pg / name
            require(
                part.resolve(strict=True) == part
                and part.stat().st_dev == source.stat().st_dev,
                f"external PostgreSQL storage: {part}",
            )
    for name, path in parts_of(product, source, readonly):
        require(
            path.resolve(strict=True) == path and path.stat().st_ino == 256,
            f"expected a subvolume: {path}",
        )
        dest = root_for(path) / token
        dest.mkdir(exist_ok=True)
        subvolume(
            "snapshot", *(["-r"] if readonly else []), path, dest / (prefix + name)
        )


def remove(token):
    for directory in [root / token for root in ROOTS.values()]:
        if not directory.exists():
            continue
        for part in directory.iterdir():
            require(
                part.name.removeprefix("new-")
                in (*PRODUCTS, "index", "archive", "scratch"),
                "unexpected lab entry",
            )
            subvolume("delete", "-R", part)
        directory.rmdir()


def snapshot():
    token = "cut-" + uuid.uuid4().hex
    (ROOT / token).mkdir()
    try:
        for product in PRODUCTS:
            cut(token, product, True)
    except BaseException:
        remove(token)
        raise
    print(token)


def publish_cut(token, *, awaiting_upgrade=False):
    require(re.fullmatch("cut-[a-f0-9]{32}", token), "invalid cut")
    for name in (*PRODUCTS, "archive", "scratch"):
        part = place(token, name)
        require(part and part.stat().st_ino == 256, "incomplete cut")
    rotate(token, awaiting_upgrade)


def rotate(token, awaiting_upgrade):
    upgrade = ROOT / "pre-upgrade"
    if upgrade.is_symlink():
        # Repeated failed starts must not replace the only pre-migration cut.
        if awaiting_upgrade:
            return
        token = str(upgrade.readlink())
        require(re.fullmatch("cut-[a-f0-9]{32}", token), "invalid upgrade cut")
        require((ROOT / token).is_dir(), "missing upgrade cut")
    pending = ROOT / ("next-" + uuid.uuid4().hex)
    pending.symlink_to(token)
    if awaiting_upgrade:
        pending.replace(upgrade)
        return
    pending.replace(ROOT / "rollback")
    upgrade.unlink(missing_ok=True)
    for old in {old.name for root in ROOTS.values() for old in root.glob("cut-*")}:
        if old != token:
            remove(old)


def expire_index(hours):
    """Drop the index from older cuts; it can be built again from the archive.

    A live index that is refilled shares ever less with its cut, which could
    then hold as much space as the whole index.
    """
    for old in {old for root in ROOTS.values() for old in root.glob("cut-*")}:
        # Adding the last part set this time; cutting takes seconds.
        if time.time() - old.stat().st_mtime < hours * 3600:
            continue
        part = place(old.name, "index") or place(old.name, "polylogue")
        if part and part.parent == old:
            subvolume("delete", "-R", part)
            print(f"{old.name}: dropped {part.name}", flush=True)


def mapped(path):
    info = path.stat()
    sp.run(
        [
            "mount",
            "--bind",
            "--map-users",
            f"{info.st_uid}:{OWNER.pw_uid}:1",
            "--map-groups",
            f"{info.st_gid}:{OWNER.pw_gid}:1",
            path,
            path,
        ],
        check=True,
    )
    require(path.stat().st_uid == OWNER.pw_uid, "idmapped mount failed")


def polylogue_mounts(token, prefix, lab):
    state = place(token, prefix + "polylogue")
    scratch = Path(tempfile.mkdtemp(dir=state))
    os.chown(scratch, OWNER.pw_uid, OWNER.pw_gid)
    index = place(token, prefix + "index")
    mounts = []
    if index:
        # The copied link still names the live index. Show the cut instead.
        (state / INDEX).unlink()
        (state / INDEX).mkdir()
        mounts = ["--bind", index, f"{lab}/{INDEX}"]
    return [
        *("--bind", state / "data", lab + "/data"),
        *mounts,
        *("--bind", place(token, prefix + "archive"), f"{lab}/{ARCHIVE}"),
        *("--bind", scratch, f"{lab}/{SCRATCH}"),
    ]


def serve(token, product, client_pid, cwd, beside, *command):
    # The client stays in the submitting job's cgroup. Losing it also
    # terminates this unit, including when the whole job gets SIGKILL.
    client = os.pidfd_open(int(client_pid))
    cut(token, product)
    # A second Polylogue state to show under /lab/new, or "-".
    beside = None if beside == "-" else Path(beside)
    if beside:
        cut(token, product, source=beside, prefix="new-")
    state = place(token, product)
    # Use the disposable snapshot's lifetime. Creating another subvolume
    # would wait for a filesystem transaction before the client can start.
    work = Path(tempfile.mkdtemp(dir=state))
    os.chown(work, OWNER.pw_uid, OWNER.pw_gid)
    runtime = work / "home"
    runtime.mkdir()
    os.chown(runtime, OWNER.pw_uid, OWNER.pw_gid)
    group = Path("/proc/self/cgroup").read_text().strip().split("::/")[1]
    cg = Path("/sys/fs/cgroup") / group
    search = CONFIG["perf"] + "/bin:" + str(BIN)
    mounts = ["--bind", work, "/lab", "--ro-bind", cg, cg]
    # Prebuilt executables may live in a shared Cargo target outside cwd.
    for value in command:
        path = Path(value)
        if (
            path.is_absolute()
            and not path.is_relative_to(cwd)
            and path.is_relative_to(CONFIG["development"])
            and path.is_file()
            and path.resolve().is_relative_to(CONFIG["development"])
            and path.stat().st_uid == OWNER.pw_uid
            and os.access(path, os.X_OK)
        ):
            mounts.extend(["--ro-bind", path, path])
    if product == "sinex":
        pg = state / "postgresql"
        # pg_ctl resolves its symlink into vanilla PostgreSQL. Select the
        # matching server wrapper explicitly so TimescaleDB is loaded.
        server = Path(CONFIG["postgres"]) / "bin/postgres"
        helper = work / "tools"
        helper.mkdir(mode=0o755)
        helper.chmod(0o755)
        ctl = helper / "pg_ctl"
        ctl.write_text(f'#!/bin/sh\nexec {BIN}/pg_ctl -p {server} "$@"\n')
        ctl.chmod(0o755)
        search = "/lab/tools:" + CONFIG["nats"] + "/bin:" + search
        (pg / "postmaster.pid").unlink(missing_ok=True)
        for part in ("postgresql", "daemon/store"):
            mapped(state / part)
            mounts.extend(["--bind", state / part, "/lab/" + part])
    else:
        mounts.extend(polylogue_mounts(token, "", "/lab"))
        if beside:
            mounts.extend(polylogue_mounts(token, "new-", "/lab/new"))
    # Only the checkout, immutable software and fork enter the namespace.
    # Drop privilege before interpreting any caller-supplied command.
    parents = [
        "/nix",
        "/run",
        "/run/current-system",
        "/etc",
        "/usr",
        "/usr/bin",
        "/bin",
        "/lab",
        *(str(p) for p in Path(cwd).parents if p != Path("/")),
    ]
    for source in [
        cg,
        *(Path(mounts[i + 1]) for i, arg in enumerate(mounts) if arg == "--ro-bind"),
    ]:
        parents.extend(
            str(p) for p in source.parents if p != Path("/") and str(p) not in parents
        )
    if product == "sinex":
        parents.append("/lab/daemon")
    if beside:
        parents.append("/lab/new")
    args = [
        "bwrap",
        "--unshare-pid",
        "--unshare-ipc",
        "--die-with-parent",
        "--ro-bind",
        "/nix/store",
        "/nix/store",
        "--ro-bind",
        SW,
        SW,
        "--ro-bind",
        "/etc/passwd",
        "/etc/passwd",
        "--ro-bind",
        "/etc/group",
        "/etc/group",
        # Products key path identity on it (Polylogue reads it at startup).
        "--ro-bind",
        "/etc/machine-id",
        "/etc/machine-id",
        "--symlink",
        str(BIN / "sh"),
        "/bin/sh",
        "--symlink",
        str(BIN / "env"),
        "/usr/bin/env",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/dev/shm",
        "--chmod",
        "1777",
        "/dev/shm",
        "--bind",
        runtime,
        "/tmp",
        "--ro-bind",
        cwd,
        cwd,
        "--chdir",
        cwd,
        *mounts,
        *[arg for parent in parents for arg in ("--chmod", "0755", parent)],
        "--clearenv",
        "--setenv",
        "HOME",
        "/tmp",
        "--setenv",
        "PATH",
        search,
        "--setenv",
        "USER",
        OWNER.pw_name,
        "--setenv",
        "PGCTLTIMEOUT",
        "240",
        "--setenv",
        "LAB_STATE",
        "/lab",
        "--setenv",
        "LANG",
        "C.UTF-8",
        # Polylogue refuses a day setting without the host's named zone.
        "--setenv",
        "TZ",
        str(Path("/etc/localtime").readlink()).partition("zoneinfo/")[2],
        "--",
        BIN / "setpriv",
        "--no-new-privs",
        "--reuid",
        str(OWNER.pw_uid),
        "--regid",
        str(OWNER.pw_gid),
        "--clear-groups",
        "--inh-caps=-all",
        "--bounding-set=-all",
        "--",
        *command,
    ]
    os.umask(0o022)  # bwrap creates the namespace parent directories as root.
    child = sp.Popen(args)
    poll = select.poll()
    poll.register(client, select.POLLIN)
    poll.register(os.pidfd_open(child.pid), select.POLLIN)
    if any(fd == client for fd, _ in poll.poll()):
        sys.exit("lab client exited")
    sys.exit(child.wait() or 0)


def launch(client_pid, product, cwd, command, beside="-"):
    require(
        product in PRODUCTS and command and command[0].startswith("/"),
        "expected PRODUCT -- /absolute/program ...",
    )
    require(
        Path(cwd).resolve(strict=True).is_relative_to(CONFIG["development"]),
        "run from a development checkout",
    )
    token = "lab-" + uuid.uuid4().hex
    print(f"labd unit={token}.service", file=sys.stderr, flush=True)
    properties = [
        "PrivateNetwork=yes",
        "PrivateMounts=yes",
        "KillMode=control-group",
        "OOMPolicy=kill",
        "ExecStopPost=" + " ".join([*SELF, "clean", token]),
    ]
    # A system unit cannot join a user manager's slice. Preserve the job's
    # effective ceiling even when a pool or an ancestor supplied the bound.
    group = (
        Path("/sys/fs/cgroup")
        / Path(f"/proc/{client_pid}/cgroup").read_text().strip().split("::/")[1]
    )
    for file, prop in [
        ("memory.max", "MemoryMax"),
        ("memory.swap.max", "MemorySwapMax"),
    ]:
        values = [
            int(v)
            for parent in (group, *group.parents)
            if (parent / file).is_file()
            and (v := (parent / file).read_text().strip()) != "max"
        ]
        if values:
            properties.append(f"{prop}={min(values)}")
    return [
        "systemd-run",
        "--wait",
        "--pipe",
        "--collect",
        "--quiet",
        "--expand-environment=no",
        "--unit=" + token,
        *["--property=" + p for p in properties],
        "--",
        *SELF,
        "serve",
        token,
        product,
        client_pid,
        cwd,
        beside,
        *command,
    ]


def completed(output, rehearsal="rehearse-upgrade"):
    return output.rstrip().split("\n")[-1].startswith(f"VERDICT PASS {rehearsal} ")


def releases(product, package):
    """The running, the displaced and the candidate executable."""
    binary = PRODUCTS[product]
    deployed = (BIN / binary).resolve(strict=True)
    rollback = (Path("/nix/var/nix/profiles/system/sw/bin") / binary).resolve(
        strict=True
    )
    candidate = (Path(package) / "bin" / binary).resolve(strict=True)
    require(
        candidate.parent.parent.parent == Path("/nix/store"), "expected a Nix package"
    )
    return deployed, rollback, candidate


def qualify(name, command, rehearsal, binaries, **facts):
    """Run a rehearsal and write its receipt, only if it passed."""
    result = sp.run(command, stdout=sp.PIPE, text=True)
    print(result.stdout, end="", flush=True)
    result.check_returncode()
    require(completed(result.stdout, rehearsal), "incomplete rehearsal")
    receipts = ROOT / "receipts"
    receipts.mkdir(exist_ok=True)
    pending = receipts / uuid.uuid4().hex
    roles = zip(("deployed", "rollback", "candidate"), binaries, strict=True)
    pending.write_text(
        json.dumps(
            {role: str(binary.parent.parent) for role, binary in roles}
            | {"completed": time.time()}
            | facts
        )
    )
    pending.replace(receipts / f"{name}.json")


def rehearse(client_pid, product, package, *options):
    binaries = releases(product, package)
    candidate = binaries[2]
    facts = {}
    if product == "sinex":
        require(
            len(options) == 1 and Path(options[0]).name == "xtask",
            "expected the product xtask",
        )
        command = [options[0], "rehearse-upgrade", "--candidate", str(candidate)]
    else:
        audit = len(options) == 3 and options[1] == "--full-audit"
        require(
            (len(options) == 1 or audit)
            and int(options[0]) > 0
            and (not audit or int(options[2]) > 0),
            "expected work seconds and optionally --full-audit VERIFY_SECONDS",
        )
        guard = runpy.run_path(CONFIG["formatGuard"])
        require(
            audit
            or guard["unchanged_archive"](
                *(binary.parent.parent for binary in binaries)
            ),
            "durable or unknown Polylogue transition: stop for recovery review; no automatic full scan",
        )
        script = Path(__file__).resolve().parent / "rehearse_polylogue.py"
        command = [str(BIN / "python3"), str(script), str(candidate), *options]
        facts["comparison"] = "full-audit" if audit else "bounded"
    qualify(
        product,
        launch(client_pid, product, os.getcwd(), command),
        "rehearse-upgrade",
        binaries,
        **facts,
    )


def new_store(home):
    """The state directory of a new archive, laid out like the live one."""
    home = Path(home)
    require(home.is_absolute() and home.resolve(strict=True) == home, "unsafe path")
    source = home.parent.parent
    require(home / "archive" == source / ARCHIVE, f"expected STATE/{ARCHIVE.parent}")
    require(source != Path(CONFIG["polylogue"]), "that is the old archive")
    require(
        source.stat().st_uid == OWNER.pw_uid, "the new archive is not the operator's"
    )
    return source


def rehearse_store(client_pid, package, home, comparison, seconds):
    binaries = releases("polylogue", package)
    deployed, _, candidate = binaries
    source = new_store(home)
    require(int(seconds) > 0, "supply the longest time for one step in seconds")
    program = Path(comparison)
    require(
        program.is_absolute() and program.is_file(), "expected a comparison program"
    )
    script = Path(__file__).resolve().parent / "rehearse_polylogue_store.py"
    command = [BIN / "python3", script, candidate, deployed, program, seconds]
    qualify(
        "polylogue-store",
        launch(client_pid, "polylogue", os.getcwd(), [*map(str, command)], str(source)),
        "rehearse-store",
        binaries,
        archive=home,
        old_archive=str(Path(CONFIG["polylogue"]) / ARCHIVE.parent),
        comparison=str(program),
        comparison_sha256=hashlib.sha256(program.read_bytes()).hexdigest(),
    )


def main(action, *args):
    if action == "root":
        print(ROOT)
        return
    if os.geteuid():
        require(
            os.getuid() == OWNER.pw_uid
            and action in ("run", "rehearse", "rehearse-store"),
            "expected run, rehearse or rehearse-store",
        )
        sys.exit(
            sp.call(
                ["/run/wrappers/bin/sudo", "-n", *SELF, action, str(os.getpid()), *args]
            )
        )
    os.umask(0o077)
    usable(ROOT)
    if action == "snapshot":
        snapshot()
    elif action == "commit":
        publish_cut(*args)
    elif action == "await-upgrade":
        publish_cut(*args, awaiting_upgrade=True)
    elif action == "expire-index":
        expire_index(float(*args))
    elif action in ("serve", "clean"):
        token, *rest = args
        require(re.fullmatch("lab-[a-f0-9]{32}", token), "invalid lab identifier")
        if action == "clean":
            remove(token)
        else:
            serve(token, *rest)
    elif action == "rehearse":
        rehearse(*args)
    elif action == "rehearse-store":
        require(
            args and args[-1] == "--full-audit",
            "new store requires explicit recovery review and --full-audit",
        )
        rehearse_store(*args[:-1])
    elif action == "run":
        client_pid, product, separator, *command = args
        require(separator == "--", "expected -- before command")
        sys.exit(sp.call(launch(client_pid, product, os.getcwd(), command)))
    else:
        raise ValueError("expected run PRODUCT -- /program ...")


if __name__ == "__main__":
    try:
        main(*sys.argv[2:])
    except (OSError, ValueError, sp.CalledProcessError) as error:
        sys.exit(f"labd: {error}")
