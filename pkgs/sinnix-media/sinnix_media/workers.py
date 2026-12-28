"""Run an inference program in its own pinned environment.

Each worker is a locked uv project shipped with the package. Its environment is
built once per lock file in the user's cache, so an update never changes an
environment that a running job uses.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .errors import MediaError
from .media import sha256

SOURCE = Path(
    os.environ.get("SINNIX_MEDIA_WORKERS", Path(__file__).parent.parent / "workers")
)
CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "sinnix-media"
GPU_BUSY = 75


def environment(name: str) -> Path:
    """The worker's Python, built from its lock file when it is not there yet."""
    project = SOURCE / name
    folder = CACHE / f"{name}-{sha256(project / 'uv.lock')[:12]}"
    ready = folder / ".sinnix-ready"
    CACHE.mkdir(parents=True, exist_ok=True)
    with (CACHE / f"{name}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not ready.is_file():
            env = {**_clean(), "UV_PROJECT_ENVIRONMENT": str(folder)}
            interpreter = os.environ.get("SINNIX_MEDIA_PYTHON")
            if interpreter:
                env.update(UV_PYTHON=interpreter, UV_PYTHON_DOWNLOADS="never")
            run = subprocess.run(
                [
                    "uv",
                    "sync",
                    "--frozen",
                    "--no-dev",
                    "--no-build",
                    "--project",
                    str(project),
                ],
                env=env,
                capture_output=True,
                text=True,
                cwd="/",
            )
            if run.returncode:
                raise MediaError(
                    f"Cannot build the {name} environment.", hint=run.stderr[-800:]
                )
            ready.touch()
    return folder / "bin/python"


def _clean() -> dict[str, str]:
    """The caller's shell may hold another project's Python settings."""
    return {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "PYTHONPATH",
            "PYTHONHOME",
            "VIRTUAL_ENV",
            "UV_PROJECT",
            "LD_LIBRARY_PATH",
            "UV_PROJECT_ENVIRONMENT",
            "FONTCONFIG_FILE",
        }
    }


def model(name: str) -> tuple[Path, dict[str, Any]]:
    """The folder that holds a declared model, with every file checked."""
    catalog = os.environ.get("SINNIX_MEDIA_MODELS")
    if not catalog:
        raise MediaError("The model list is missing. Use the installed `sinnix media`.")
    known = json.loads(Path(catalog).read_text(encoding="utf-8"))
    if name not in known["models"]:
        raise MediaError(
            f"Unknown model {name}. Known: {', '.join(sorted(known['models']))}."
        )
    entry = known["models"][name]
    folder = Path(known["root"]) / entry["folder"]
    for file, digest in entry["files"].items():
        if not (folder / file).is_file():
            raise MediaError(
                f"{folder / file} is missing. `sinnix media models --fetch {name}` "
                f"downloads {entry['repo']} at {entry['revision'][:12]}."
            )
        if sha256(folder / file) != digest:
            raise MediaError(f"{folder / file} is not the declared file.")
    return folder, entry


def status(name: str | None = None) -> dict[str, str]:
    known = json.loads(
        Path(os.environ["SINNIX_MEDIA_MODELS"]).read_text(encoding="utf-8")
    )
    states = {}
    for each in [name] if name else sorted(known["models"]):
        try:
            states[each] = str(model(each)[0])
        except MediaError as exc:
            states[each] = f"unavailable: {exc}"
    return states


def fetch(name: str) -> dict[str, Any]:
    """Download the declared revision. Nothing else ever downloads a model."""
    known = json.loads(
        Path(os.environ["SINNIX_MEDIA_MODELS"]).read_text(encoding="utf-8")
    )
    entry = known["models"].get(name)
    if entry is None:
        raise MediaError(
            f"Unknown model {name}. Known: {', '.join(sorted(known['models']))}."
        )
    folder = Path(known["root"]) / entry["folder"]
    for file, digest in entry["files"].items():
        target = folder / file
        if target.is_file() and sha256(target) == digest:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".partial")
        subprocess.run(
            [
                "curl",
                "-fL",
                "--retry",
                "3",
                "-C",
                "-",
                "-o",
                str(partial),
                f"https://huggingface.co/{entry['repo']}/resolve/{entry['revision']}/{file}",
            ],
            check=True,
        )
        if sha256(partial) != digest:
            partial.unlink()
            raise MediaError(f"The download of {file} does not match its digest.")
        partial.replace(target)
    return {"model": name, "folder": str(folder)}


def run(worker: str, program: str, *arguments: str, gpu: bool = True) -> None:
    """Run a worker. On the GPU it waits its turn and has the card to itself."""
    python = environment(worker)
    env = {
        **_clean(),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "PYTHONNOUSERSITE": "1",
        "LD_LIBRARY_PATH": os.environ.get("SINNIX_MEDIA_LIBRARIES", ""),
    }
    command = [str(python), "-I", str(SOURCE / worker / program), *arguments]
    turn = shutil.which("sinnix-ai-models")
    if gpu and turn:
        command = [turn, "batch", "--", *command]
    elif gpu:
        print("No GPU queue on this host: running without one.", file=sys.stderr)
    elif not gpu:
        env["CUDA_VISIBLE_DEVICES"] = ""
    done = subprocess.run(command, env=env)
    if done.returncode == GPU_BUSY:
        raise MediaError(
            "The GPU stayed busy. Nothing was changed; run the same command later."
        )
    if done.returncode:
        raise MediaError(
            f"The {worker} worker failed with exit code {done.returncode}."
        )
