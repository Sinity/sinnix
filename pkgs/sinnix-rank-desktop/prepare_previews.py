"""Prepare a catalog collection using a single resumable user service."""

from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from previews import PERCENTAGES
from sinnix_lib.atomic import atomic_publish


def read_json(path):
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}


def publish(path, value):
    atomic_publish(path, json.dumps(value, separators=(",", ":")).encode(), fsync=False)


def catalog_entry(item):
    if not (item.path and item.kind == "video" and item.scene_id):
        return None
    mtime = item.identity.get("mod_time")
    if not mtime:
        return None
    try:
        timestamp = int(datetime.fromisoformat(mtime).timestamp())
    except (TypeError, ValueError, OverflowError):
        return None
    projection = item.identity.get("projection_settings")
    identity = json.dumps([1, item.id, item.path, item.size, mtime, projection, PERCENTAGES], sort_keys=True)
    return {
        "key": hashlib.sha256(identity.encode()).hexdigest(),
        "path": item.path,
        "stamp": f"{item.size}\t{timestamp}",
        "projection": projection,
    }


class CollectionPreviews:
    def __init__(self, adapter):
        # The installed adapter belongs to the source's state directory.
        # An isolated desktop session keeps its generated data with its fixture.
        session = os.environ.get("SINNIX_RANK_DESKTOP_STATE")
        override = os.environ.get("SINNIX_RANK_PREVIEW_ROOT")
        default = Path(session) if session else Path(adapter).resolve().parents[2] / "ranker"
        self.root = (Path(override) if override else default / "previews").absolute()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.request = self.root / "collection.json"
        self.status_file = self.root / "status.json"
        self.plan = read_json(self.request)
        self.worker = None

    def set_collection(self, scope, foreground, collection, *, paused=None, retry=False):
        visible = [entry for item in foreground if (entry := catalog_entry(item))]
        entries = [entry for item in collection if (entry := catalog_entry(item))]
        plan = {
            "scope": scope,
            "visible": visible,
            "collection": entries,
            "paused": self.plan.get("paused", False) if paused is None else paused,
            "retry": time.time_ns() if retry else self.plan.get("retry", 0),
        }
        if plan != self.plan:
            publish(self.request, plan)
            self.plan = plan
        if self.worker is None or retry:
            self.start()

    def start(self):
        if self.worker is not None and self.worker.poll() is None:
            return
        unit = hashlib.sha256(os.fsencode(self.root)).hexdigest()[:16]
        command = [
            "systemd-run", "--user", "--collect", "--quiet",
            f"--unit=compare-previews-{unit}",
            "--property=Nice=10", "--property=IOSchedulingClass=best-effort",
            "--property=IOSchedulingPriority=7", "--property=UMask=0077",
        ]
        for name in ("PATH", "HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
            if name in os.environ:
                command.append(f"--setenv={name}={os.environ[name]}")
        command.extend([sys.executable, str(Path(__file__).resolve()), str(self.root)])
        self.worker = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def frames(self, entry):
        return available_frames(self.root, entry["key"])

    def status(self):
        status = read_json(self.status_file)
        if status.get("scope") != self.plan.get("scope"):
            status = {}
        if self.worker is not None and self.worker.poll() and not status:
            status["error"] = "Preview preparation could not start."
        return {**status, "paused": self.plan.get("paused", False)}


def available_frames(root, key):
    directory = root / "frames" / key
    return {pct: str(path) for pct in PERCENTAGES if (path := directory / f"{pct}.jpg").is_file()}


def prepare(root):
    request = root / "collection.json"
    status = root / "status.json"
    with (root / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run_preparation(root, request, status)


def run_preparation(root, request, status):
    signature = None
    failures = set()
    plan = {}
    progress = None
    job = None
    active = None
    deadline = 0
    ready = set()

    def stop_job():
        if job.poll() is None:
            os.killpg(job.pid, signal.SIGTERM)
            try:
                job.wait(1)
            except subprocess.TimeoutExpired:
                os.killpg(job.pid, signal.SIGKILL)
                job.wait()

    try:
        while True:
            modified = request.stat().st_mtime_ns
            if modified != signature:
                signature = modified
                updated = read_json(request)
                scope_changed = updated.get("scope") != plan.get("scope")
                if scope_changed or updated.get("retry") != plan.get("retry"):
                    failures.clear()
                if updated.get("collection") != plan.get("collection"):
                    ready = {
                        entry["key"] for entry in updated["collection"]
                        if len(available_frames(root, entry["key"])) == len(PERCENTAGES)
                    }
                plan = updated
                collection = plan["collection"]
                keys = {entry["key"] for entry in collection}
                work = plan["visible"] + ([] if plan["paused"] else collection)
            if job is not None:
                if job.poll() is not None or time.monotonic() >= deadline:
                    stop_job()
                    if len(available_frames(root, active["key"])) == len(PERCENTAGES):
                        ready.add(active["key"])
                    else:
                        failures.add(active["key"])
                    job = None
            following = next((entry for entry in work if entry["key"] not in ready and entry["key"] not in failures), None)
            if job is not None and following != active:
                stop_job()
                job = None
            if following is not None and job is None:
                active = following
                key = active["key"]
                missing = sorted(set(PERCENTAGES) - available_frames(root, key).keys())
                if not missing:
                    ready.add(key)
                    continue
                directory = root / "frames" / key
                environment = dict(os.environ, MEDIA_PREVIEW_EXPECTED_FILE=active["stamp"])
                if active["projection"]:
                    environment["MEDIA_PREVIEW_PROJECTION"] = json.dumps(active["projection"])
                job = subprocess.Popen(
                    ["media-preview-cache", "batch", "--publish-dir", str(directory),
                     active["path"], *map(str, missing)],
                    env=environment, start_new_session=True,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                deadline = time.monotonic() + 120
            current = {
                "scope": plan["scope"],
                "total": len(keys),
                "ready": len(keys & ready),
                "failed": len(keys & failures),
                "failed_visible": [entry["key"] for entry in plan["visible"] if entry["key"] in failures],
            }
            if current != progress:
                publish(status, current)
                progress = current
            time.sleep(0.25 if job is not None else 1)
    finally:
        if job is not None:
            stop_job()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    prepare(Path(sys.argv[1]))
