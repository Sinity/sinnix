import json
import os
import subprocess
import sys
import time

import prepare_previews
from prepare_previews import CollectionPreviews, catalog_entry
from previews import PERCENTAGES
from session import Item


def video(id, **projection):
    return Item(
        id,
        "Fixture",
        path=f"/unavailable/{id}.mp4",
        size=2048,
        kind="video",
        scene_id=id,
        identity={
            "mod_time": "2026-01-01T12:00:00+01:00",
            "projection_settings": projection,
        },
    )


def test_cached_frames_require_only_catalog_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("SINNIX_RANK_PREVIEW_ROOT", str(tmp_path))
    cache = CollectionPreviews("/fixture/plugins/ranker/desktop_adapter.py")
    original = catalog_entry(video("1", projection="flat"))
    changed = catalog_entry(video("1", projection="fisheye"))
    empty = catalog_entry(video("2", projection="flat"))
    assert original["key"] != changed["key"]
    assert original["stamp"] == "2048\t1767265200"
    frame = tmp_path / "frames" / original["key"] / "5.jpg"
    frame.parent.mkdir(parents=True)
    frame.write_bytes(b"published image")
    assert cache.frames(original) == {5: str(frame)}
    assert cache.frames(changed) == {}
    assert cache.frames(empty) == {}


def test_worker_prepares_full_sheet_and_resumes_partial_work(tmp_path, monkeypatch):
    script = tmp_path / "media-preview-cache"
    script.write_text(
        f"#!{sys.executable}\n"
        + """
import pathlib, sys
assert sys.argv[1:3] == ['batch', '--publish-dir']
target = pathlib.Path(sys.argv[3])
target.mkdir(parents=True, exist_ok=True)
for pct in sys.argv[5:]:
    (target / f'{pct}.jpg').write_bytes(b'new')
"""
    )
    script.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("SINNIX_RANK_PREVIEW_ROOT", str(tmp_path))
    cache = CollectionPreviews("/fixture/plugins/ranker/desktop_adapter.py")
    workers = []

    def start():
        workers.append(
            subprocess.Popen([sys.executable, prepare_previews.__file__, str(tmp_path)])
        )

    # Run the same systemd entry point in a subprocess the test owns.
    monkeypatch.setattr(cache, "start", start)
    current, next_item, bulk = (video(str(index)) for index in range(3))
    entry = catalog_entry(current)
    prepared = tmp_path / "frames" / entry["key"] / "5.jpg"
    prepared.parent.mkdir(parents=True)
    prepared.write_bytes(b"previous worker")
    collection = [bulk, next_item, current]
    cache.set_collection("vr", [current, next_item], collection, paused=True)

    def wait_ready(count):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if cache.status().get("ready") == count:
                return
            time.sleep(0.05)
        raise AssertionError(json.dumps(cache.status()))

    try:
        wait_ready(2)
        assert set(cache.frames(entry)) == set(PERCENTAGES)
        assert prepared.read_bytes() == b"previous worker"
        assert cache.frames(catalog_entry(bulk)) == {}
        assert workers[0].wait(timeout=5) == 0
        collection_version = cache.collection_file.stat().st_ino
        cache.set_collection("vr", [current, next_item], collection, paused=False)
        wait_ready(3)
        assert workers[1].wait(timeout=5) == 0
        assert cache.collection_file.stat().st_ino == collection_version
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.terminate()
                worker.wait(timeout=5)


def test_visible_videos_prepare_together_ahead_of_the_bulk_fill(tmp_path, monkeypatch):
    log = tmp_path / "log"
    script = tmp_path / "media-preview-cache"
    script.write_text(
        f"#!{sys.executable}\n"
        + """
import pathlib, sys, time
target = pathlib.Path(sys.argv[sys.argv.index('--publish-dir') + 1])
target.mkdir(parents=True, exist_ok=True)
with open(%r, 'a') as log:
    log.write(f'start {target.name}\\n')
time.sleep(0.6)
for pct in sys.argv[sys.argv.index('--publish-dir') + 3:]:
    (target / f'{pct}.jpg').write_bytes(b'new')
"""
        % str(log)
    )
    script.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("SINNIX_RANK_PREVIEW_ROOT", str(tmp_path))
    cache = CollectionPreviews("/fixture/plugins/ranker/desktop_adapter.py")
    workers = []
    monkeypatch.setattr(
        cache,
        "start",
        lambda: workers.append(
            subprocess.Popen([sys.executable, prepare_previews.__file__, str(tmp_path)])
        ),
    )
    items = [video(str(index)) for index in range(8)]
    left, right = items[6], items[7]
    cache.set_collection("flat", [left, right], items)
    try:
        deadline = time.monotonic() + 8
        while cache.status().get("ready") != len(items) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert cache.status().get("ready") == len(items)
        started = log.read_text().split("\n")
        # Both visible videos start in the first wave, alongside a bounded bulk fill.
        wave = {line.split()[1] for line in started[:5]}
        assert {catalog_entry(left)["key"], catalog_entry(right)["key"]} <= wave
        assert len(wave) == 5
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.terminate()
                worker.wait(timeout=5)
