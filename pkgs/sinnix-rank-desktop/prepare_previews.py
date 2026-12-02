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
        self.collection_file = self.root / "collection.json"
        self.request = self.root / "priority.json"
        self.plan_lock = self.root / "plan.lock"
        self.collection = None
        self.status_file = self.root / "status.json"
        self.plan = read_json(self.request)
        self.worker = None

    def set_collection(self, scope, foreground, collection, *, lookahead=(), paused=None, retry=False):
        visible = [entry for item in foreground if (entry := catalog_entry(item))]
        next_entries = [entry for item in lookahead if (entry := catalog_entry(item))]
        plan = {
            "scope": scope,
            "visible": visible,
            "next": next_entries,
            "paused": self.plan.get("paused", False) if paused is None else paused,
            "retry": time.time_ns() if retry else self.plan.get("retry", 0),
        }
        with self.plan_lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            collection_changed = self.collection is not collection
            if collection_changed:
                entries = [entry for item in collection if (entry := catalog_entry(item))]
                publish(self.collection_file, entries)
                self.collection = collection
            if collection_changed or plan != self.plan:
                publish(self.request, plan)
                self.plan = plan
                status = self.status()
                complete = "total" in status and status["ready"] == status["total"]
                visible_ready = all(len(self.frames(entry)) == len(PERCENTAGES) for entry in visible)
                if collection_changed or retry or not visible_ready or not (complete or plan["paused"]):
                    self.wake()

    def wake(self):
        # An exiting worker releases this lock while it still holds plan.lock.
        # New work either sees that release or is read by the existing worker.
        with (self.root / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
        self.start()

    def start(self):
        unit = hashlib.sha256(os.fsencode(self.root)).hexdigest()[:16]
        command = [
            "systemd-run", "--user", "--collect", "--quiet",
            f"--unit=compare-previews-{unit}-{time.time_ns()}",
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
        if self.worker is not None and self.worker.poll() and status.get("retry") != self.plan.get("retry"):
            status["error"] = "Preview preparation could not start."
        return {**status, "paused": self.plan.get("paused", False)}


def available_frames(root, key):
    directory = root / "frames" / key
    return {pct: str(path) for pct in PERCENTAGES if (path := directory / f"{pct}.jpg").is_file()}


def prepare(root):
    request = root / "priority.json"
    status = root / "status.json"
    plan_lock = root / "plan.lock"
    with (root / "worker.lock").open("a") as lock:
        # Bootstrap processes may briefly overlap. Only the lock holder decodes.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        run_preparation(root, request, status, lock, plan_lock)


def run_preparation(root, request, status, worker_lock, plan_lock):
    signature = None
    old_status = read_json(status)
    failures = set(old_status.get("failed_keys", []))
    plan = {"scope": old_status.get("scope"), "retry": old_status.get("retry")}
    collection_signature = None
    progress = None
    job = None
    active = None
    deadline = 0
    active_count = 0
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
                with plan_lock.open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    signature = request.stat().st_mtime_ns
                    updated = read_json(request)
                    collection_file = root / "collection.json"
                    collection_modified = collection_file.stat().st_mtime_ns
                    collection_changed = collection_modified != collection_signature
                    if collection_changed:
                        collection_signature = collection_modified
                        collection = read_json(collection_file)
                if collection_changed:
                    keys = {entry["key"] for entry in collection}
                    ready = {
                        entry["key"] for entry in collection
                        if len(available_frames(root, entry["key"])) == len(PERCENTAGES)
                    }
                if updated["scope"] != plan.get("scope") or updated["retry"] != plan.get("retry"):
                    failures.clear()
                plan = updated
                work = plan["visible"] + ([] if plan["paused"] else plan["next"] + collection)
            if job is not None:
                prepared_count = len(available_frames(root, active["key"]))
                if prepared_count > active_count:
                    active_count = prepared_count
                    deadline = time.monotonic() + 120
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
                active_count = len(PERCENTAGES) - len(missing)
                deadline = time.monotonic() + 120
            current = {
                "scope": plan["scope"],
                "total": len(keys),
                "ready": len(keys & ready),
                "failed": len(keys & failures),
                "failed_keys": sorted(failures),
                "retry": plan["retry"],
                "failed_visible": [entry["key"] for entry in plan["visible"] if entry["key"] in failures],
            }
            if current != progress:
                publish(status, current)
                progress = current
            if job is None and following is None:
                with plan_lock.open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    if request.stat().st_mtime_ns == signature:
                        fcntl.flock(worker_lock, fcntl.LOCK_UN)
                        return
            time.sleep(0.25)
    finally:
        if job is not None:
            stop_job()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    prepare(Path(sys.argv[1]))
