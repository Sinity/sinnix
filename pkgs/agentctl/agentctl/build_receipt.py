"""Run the descriptor's build in its own shell and retain Cargo's exact output."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def build(command, tree, directory):
    flags = command[3:]
    if not any(arg == "--release" or arg.startswith("--profile") for arg in flags):
        flags = [*flags, "--release"]
    toolchain = subprocess.check_output(["rustc", "-Vv"], text=True).strip()
    host = next(
        line[6:] for line in toolchain.splitlines() if line.startswith("host: ")
    )
    target_key = "CARGO_TARGET_" + host.upper().replace("-", "_") + "_RUSTFLAGS"
    env = os.environ.copy()
    if "CARGO_ENCODED_RUSTFLAGS" in env:
        key, separator = "CARGO_ENCODED_RUSTFLAGS", "\x1f"
    else:
        key, separator = ("RUSTFLAGS" if "RUSTFLAGS" in env else target_key), " "
    rustflags = env.get(key, "")
    if "force-frame-pointers=yes" not in rustflags:
        rustflags = (
            rustflags + separator if rustflags else ""
        ) + "-Cforce-frame-pointers=yes"
    env[key] = rustflags
    binaries = set()
    with subprocess.Popen(
        [*command[:3], *flags, "--message-format=json-render-diagnostics"],
        stdout=subprocess.PIPE,
        text=True,
        errors="replace",
        env=env,
    ) as process:
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                print(line, file=sys.stderr, end="")
                continue
            if not isinstance(event, dict) or "reason" not in event:
                print(line, file=sys.stderr, end="")
            elif (
                event["reason"] == "compiler-artifact"
                and event.get("executable")
                and "bin" in event["target"]["kind"]
                and not event["profile"]["test"]
            ):
                binaries.add(Path(event["executable"]))
        if status := process.wait():
            raise SystemExit(status)
    if len(binaries) != 1:
        raise ValueError(
            f"build produced {len(binaries)} executables, select one with --bin NAME"
        )
    source = binaries.pop()
    # A subsequent Cargo invocation can replace its target. Keep the attested
    # executable with the attempt, outside both checkout and command scratch.
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        destination = Path(tmp.name)
        try:
            with source.open("rb") as compiled:
                shutil.copyfileobj(compiled, tmp)
            tmp.flush()
            with destination.open("rb") as saved:
                digest = hashlib.file_digest(saved, "sha256").hexdigest()
            destination.chmod(0o500)
            path = directory / "build.bin"
            destination.replace(path)
        finally:
            destination.unlink(missing_ok=True)
    return {
        "tree": tree,
        "toolchain": toolchain,
        "flags": [*flags, f"{key}={rustflags}"],
        "path": str(path),
        "digest": "sha256:" + digest,
    }


if __name__ == "__main__":
    try:
        print(
            json.dumps(
                build(
                    sys.argv[1:],
                    os.environ["AGENTCTL_BUILD_TREE"],
                    Path(os.environ["AGENTCTL_BUILD_DIRECTORY"]),
                )
            )
        )
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"build receipt failed: {error}")
