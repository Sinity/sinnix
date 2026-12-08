"""Exercise disposable thumbnail staging and actual warm failure propagation."""

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/media-preview-cache"


@pytest.fixture
def cache(tmp_path):
    binary = tmp_path / "bin"
    binary.mkdir()
    tool = binary / "ffmpegthumbnailer"
    tool.write_text(
        f"#!{sys.executable}\n"
        + """
import os, pathlib, sys, time
args = sys.argv[1:]
source = pathlib.Path(args[args.index('-i') + 1])
output = pathlib.Path(args[args.index('-o') + 1])
mode = os.environ['THUMBNAIL_MODE']
output.write_bytes(b'' if mode == 'empty' else b'fixture thumbnail')
(pathlib.Path(os.environ['CALLS']) / source.name).touch()
if mode == 'wait':
    time.sleep(30)
sys.exit(7 if mode == 'fail' else 0)
"""
    )
    tool.chmod(0o755)
    calls = tmp_path / "calls"
    calls.mkdir()
    videos = tmp_path / "videos"
    videos.mkdir()
    for name in ("first.mp4", "second.mp4"):
        (videos / name).write_bytes(b"synthetic source")
    env = {
        "PATH": f"{binary}:{SCRIPT.parent}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "THUMBNAIL_MODE": "success",
        "CALLS": str(calls),
        "MEDIA_PREVIEW_JOBS": "2",
    }
    return tmp_path, videos, calls, env


def run(cache, *args, mode="success"):
    root, _videos, _calls, env = cache
    result = subprocess.run(
        ["bash", str(SCRIPT), *map(str, args)],
        env={**env, "THUMBNAIL_MODE": mode},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert not list((root / "cache").rglob("*.tmp.*")), "disposable staging file leaked"
    return result


def test_indexed_batch_reuses_compatible_shared_frame_and_checks_file(cache):
    root, videos, calls, env = cache
    source = videos / "first.mp4"
    assert run(cache, "ensure", source, 5).returncode == 0
    (calls / "first.mp4").unlink()
    target = root / "indexed"
    stat = source.stat()
    env["MEDIA_PREVIEW_EXPECTED_FILE"] = f"{stat.st_size}\t{int(stat.st_mtime)}"
    result = run(cache, "batch", "--publish-dir", target, source, 5, mode="fail")
    assert result.returncode == 0
    assert result.stdout.strip() == f"5\t{target}/5.jpg"
    assert (target / "5.jpg").read_bytes() == b"fixture thumbnail"
    assert not (calls / "first.mp4").exists()
    source.write_bytes(b"replaced since catalog read")
    result = run(cache, "batch", "--publish-dir", target, source, 22)
    assert result.returncode != 0
    assert not (target / "22.jpg").exists()


def test_generator_failure_removes_partial_stage_and_preserves_source(cache):
    _root, videos, _calls, _env = cache
    source = videos / "first.mp4"
    result = run(cache, "ensure", source, mode="fail")
    assert result.returncode == 7
    assert not result.stdout
    assert source.read_bytes() == b"synthetic source"


def test_empty_generator_output_is_not_published(cache):
    _root, videos, _calls, _env = cache
    result = run(cache, "ensure", videos / "first.mp4", mode="empty")
    assert result.returncode != 0
    assert not result.stdout


def test_successful_cached_result_is_reused_without_generator(cache):
    _root, videos, calls, _env = cache
    first = run(cache, "ensure", videos / "first.mp4")
    assert first.returncode == 0, first.stderr
    output = Path(first.stdout.strip())
    before = (output.read_bytes(), output.stat().st_ino, output.stat().st_mtime_ns)
    (calls / "first.mp4").unlink()
    second = run(cache, "ensure", videos / "first.mp4", mode="fail")
    assert second.returncode == 0 and second.stdout == first.stdout
    assert not list(calls.iterdir())
    assert (
        output.read_bytes(),
        output.stat().st_ino,
        output.stat().st_mtime_ns,
    ) == before


@pytest.mark.parametrize("mode", ["fail", "success"])
def test_warm_attempts_all_files_and_reports_failure(cache, mode):
    _root, videos, calls, _env = cache
    result = run(cache, "warm", videos, mode=mode)
    assert (result.returncode == 0) == (mode == "success")
    assert {p.name for p in calls.iterdir()} == {"first.mp4", "second.mp4"}


def test_terminated_generation_removes_disposable_stage(cache):
    root, videos, calls, env = cache
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), "ensure", str(videos / "first.mp4")],
        env={**env, "THUMBNAIL_MODE": "wait"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 5
        while not (calls / "first.mp4").exists():
            assert proc.poll() is None, (
                "generator exited before cancellation fixture was ready"
            )
            assert time.monotonic() < deadline, (
                "generator never entered its staging phase"
            )
            time.sleep(0.01)
        os.killpg(proc.pid, signal.SIGTERM)
        proc.communicate(timeout=5)
        assert proc.returncode != 0
        assert not list((root / "cache").rglob("*.tmp.*"))
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate(timeout=5)


def test_trailing_newline_filename_has_distinct_identity(cache):
    _root, videos, calls, _env = cache
    ordinary = videos / "first.mp4"
    newline = videos / "first.mp4\n"
    newline.write_bytes(b"different synthetic source")
    first = run(cache, "thumb-path", ordinary)
    second = run(cache, "thumb-path", newline)
    assert first.returncode == second.returncode == 0
    assert first.stdout != second.stdout
    generated = run(cache, "ensure", newline)
    assert generated.returncode == 0, generated.stderr
    assert {p.name for p in calls.iterdir()} == {"first.mp4\n"}


def test_warm_preserves_trailing_newline_directory(cache):
    _root, videos, calls, _env = cache
    renamed = videos.with_name("videos\n")
    videos.rename(renamed)
    result = run(cache, "warm", renamed)
    assert result.returncode == 0, result.stderr
    assert {p.name for p in calls.iterdir()} == {"first.mp4", "second.mp4"}


def test_ordinary_paths_retain_existing_cache_keys(cache):
    _root, videos, _calls, env = cache
    source = videos / "first.mp4"
    metadata = source.stat()
    data = f"{source.resolve()}\t{metadata.st_size}\t{int(metadata.st_mtime)}\t{int(metadata.st_ctime)}\t10\n"
    digest = hashlib.sha256(data.encode()).hexdigest()
    expected = (
        Path(env["XDG_CACHE_HOME"])
        / "media-preview-cache/v1/video"
        / digest[:2]
        / f"{digest}.jpg"
    )
    result = run(cache, "thumb-path", source)
    assert result.returncode == 0
    assert result.stdout == str(expected) + "\n"


def test_missing_input_does_not_invoke_generator(cache):
    _root, videos, calls, _env = cache
    result = run(cache, "ensure", videos / "absent.mp4")
    assert result.returncode != 0
    assert not result.stdout
    assert not list(calls.iterdir())


def projection(cache, *args):
    _root, _videos, _calls, env = cache
    return subprocess.run(
        [str(SCRIPT.with_name("video-projection")), *map(str, args)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout


def test_projected_preview_uses_single_eye_and_override_changes_cache(cache):
    root, _videos, _calls, _env = cache
    source = root / "grid_LR_180.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=128x128:d=1",
            "-f",
            "lavfi",
            "-i",
            "color=blue:s=128x128:d=1",
            "-filter_complex",
            "[0:v][1:v]hstack",
            "-c:v",
            "libx264",
            str(source),
        ],
        check=True,
        timeout=10,
    )
    first = run(cache, "ensure", source)
    assert first.returncode == 0, first.stderr
    projection(
        cache,
        "set",
        source,
        "--projection",
        "fisheye",
        "--layout",
        "sbs",
        "--hfov",
        190,
        "--swap",
    )
    second = run(cache, "ensure", source)
    assert second.returncode == 0, second.stderr
    assert first.stdout != second.stdout

    def center_pixel(path):
        return subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                path,
                "-vf",
                "scale=2:2,format=rgb24",
                "-frames:v",
                "1",
                "-f",
                "rawvideo",
                "-",
            ],
            timeout=10,
        )[:3]

    red = center_pixel(first.stdout.strip())
    blue = center_pixel(second.stdout.strip())
    assert red[0] > 230 and red[2] < 20
    assert blue[2] > 230 and blue[0] < 20
    projection(cache, "clear", source)
    assert run(cache, "thumb-path", source).stdout == first.stdout


@pytest.mark.parametrize(
    ("filename", "settings"),
    [
        ("grid_180x180_3DH.mp4", ("equirect", "sbs", 180, "vr")),
        ("grid_VR360_TB.mp4", ("equirect", "tb", 360, "vr")),
        ("grid_mkx_200.mp4", ("fisheye", "sbs", 200, "vr")),
        ("grid_fisheye190.mp4", ("fisheye", "sbs", 190, "vr")),
        ("grid_VR.mp4", ("unknown", "mono", 180, "vr")),
        ("grid_1920x960.mp4", ("flat", "mono", 180, "flat")),
    ],
)
def test_filename_conventions(cache, filename, settings):
    actual = json.loads(projection(cache, "inspect", "--quick", filename))
    assert (
        tuple(actual[key] for key in ("projection", "layout", "hfov", "kind"))
        == settings
    )


def test_embedded_projection_and_eye_order_merge_with_filename_span(cache):
    root, videos, calls, _env = cache
    probe = root / "bin/ffprobe"
    probe.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib\n"
        "(pathlib.Path(os.environ['CALLS']) / 'probe').touch()\n"
        'print(\'{"streams": [{"side_data_list": ['
        '{"side_data_type": "Spherical Mapping", "projection": "equirectangular"},'
        '{"side_data_type": "Stereo 3D", "type": "side by side", "inverted": 1}'
        "]}]}')\n"
    )
    probe.chmod(0o755)
    source = videos / "grid_LR_180.mp4"
    source.touch()
    expected = {
        "projection": "equirect",
        "layout": "sbs",
        "swap": True,
        "hfov": 180,
        "kind": "vr",
    }
    assert json.loads(projection(cache, "inspect", source)) == expected
    (calls / "probe").unlink()
    env = cache[3]
    bulk = subprocess.run(
        [
            str(SCRIPT.with_name("video-projection")),
            "inspect",
            "--quick",
            "--paths-from-stdin",
        ],
        env=env,
        input=json.dumps([str(source)]),
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert json.loads(bulk.stdout)[str(source)] == expected
    assert not (calls / "probe").exists()


def stub_probe(root, width, height):
    probe = root / "bin/ffprobe"
    probe.write_text(
        f"#!{sys.executable}\n"
        f'print(\'{{"streams": [{{"width": {width}, "height": {height}}}]}}\')\n'
    )
    probe.chmod(0o755)


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        ((8192, 4096), ("equirect", "sbs", 180, "shape")),
        ((3840, 3840), ("equirect", "tb", 180, "shape")),
        ((1920, 1080), ("unknown", "mono", 180, None)),
    ],
)
def test_undetermined_vr_projection_follows_frame_shape(cache, size, expected):
    root, videos, _calls, _env = cache
    stub_probe(root, *size)
    source = videos / "scene_vr.mp4"
    source.touch()
    actual = json.loads(projection(cache, "inspect", source))
    assert (
        actual["projection"],
        actual["layout"],
        actual["hfov"],
        actual.get("source"),
    ) == expected
    assert actual["kind"] == "vr"


@pytest.mark.parametrize(
    ("size", "projection_name"), [((8192, 4096), "equirect"), ((3840, 1080), "unknown")]
)
def test_named_side_by_side_with_square_eyes_is_vr(cache, size, projection_name):
    root, videos, _calls, _env = cache
    stub_probe(root, *size)
    source = videos / "scene_LR.mp4"
    source.touch()
    actual = json.loads(projection(cache, "inspect", source))
    assert (actual["projection"], actual["layout"]) == (projection_name, "sbs")


def test_library_vr_evidence_and_overrides_with_frame_shape(cache):
    root, videos, _calls, env = cache
    stub_probe(root, 1920, 1080)
    tagged, plain, corrected = (
        videos / name for name in ("tagged.mp4", "plain.mp4", "corrected_vr.mp4")
    )
    for path in (tagged, plain, corrected):
        path.touch()
    projection(cache, "set", corrected, "--projection", "flat")
    entries = [
        {"path": str(tagged), "vr": True, "width": 5400, "height": 2700},
        {"path": str(corrected), "vr": True, "width": 5400, "height": 2700},
        str(plain),
    ]
    bulk = json.loads(
        subprocess.run(
            [
                str(SCRIPT.with_name("video-projection")),
                "inspect",
                "--quick",
                "--paths-from-stdin",
            ],
            env=env,
            input=json.dumps(entries),
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
    )
    assert (bulk[str(tagged)]["projection"], bulk[str(tagged)]["layout"]) == (
        "equirect",
        "sbs",
    )
    assert bulk[str(corrected)]["projection"] == "flat"
    assert bulk[str(plain)]["kind"] == "flat"
    assert (
        json.loads(projection(cache, "inspect", "--vr", plain))["projection"]
        == "unknown"
    )


def test_catalog_uses_local_projection_index_without_media_path(cache):
    root, videos, _calls, env = cache
    source = videos / "scene.mp4"
    source.touch()
    projection(cache, "set", source, "--projection", "flat")
    identity = source.stat()
    entry = {
        "path": str(source),
        "size": identity.st_size,
        "mod_time": datetime.fromtimestamp(
            identity.st_mtime_ns // 10**9, UTC
        ).isoformat(),
    }
    cache_dir = Path(env["XDG_CACHE_HOME"]) / "video-projection" / "v1"
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(os.fsencode(source)).hexdigest()
    settings = {
        "projection": "equirect",
        "layout": "sbs",
        "swap": False,
        "hfov": 180,
        "kind": "vr",
    }
    (cache_dir / (key + ".json")).write_text(
        json.dumps(
            {
                "identity": [
                    identity.st_dev,
                    identity.st_ino,
                    identity.st_size,
                    identity.st_mtime_ns,
                    identity.st_ctime_ns,
                ],
                "result": settings,
            }
        )
    )
    source.unlink()

    def catalog(row):
        return json.loads(
            subprocess.run(
                [
                    str(SCRIPT.with_name("video-projection")),
                    "inspect",
                    "--catalog",
                    "--paths-from-stdin",
                ],
                env=env,
                input=json.dumps([row]),
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            ).stdout
        )[str(source)]

    assert catalog(entry)["source"] == "override"
    projection(cache, "clear", source)
    assert catalog(entry) == settings
    assert catalog({**entry, "size": identity.st_size + 1})["kind"] == "flat"
    assert catalog({**entry, "mod_time": "2020-01-01T00:00:00Z"})["kind"] == "flat"
    assert "v360=input=equirect" in projection(
        cache, "thumbnail-filter", source, "--settings", json.dumps(settings)
    )


def test_batch_generates_every_frame_and_reports_them_in_order(cache):
    root, videos, _calls, _env = cache
    source = videos / "first.mp4"
    target = root / "sheet"
    result = run(cache, "batch", "--publish-dir", target, source, 5, 22, 39)
    assert result.returncode == 0
    assert result.stdout.splitlines() == [
        f"{pct}\t{target}/{pct}.jpg" for pct in (5, 22, 39)
    ]
    assert all((target / f"{pct}.jpg").is_file() for pct in (5, 22, 39))
