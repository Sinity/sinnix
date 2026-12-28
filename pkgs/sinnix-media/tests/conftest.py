import subprocess

import pytest


@pytest.fixture(scope="session")
def footage(tmp_path_factory):
    """Six seconds of picture with a 300 Hz tone as the original sound."""
    path = tmp_path_factory.mktemp("footage") / "source.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=640x360:r=25:d=6",
            "-f",
            "lavfi",
            "-i",
            "sine=300:r=48000:d=6",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-metadata:s:a:0",
            "language=eng",
            str(path),
        ],
        check=True,
    )
    return path
