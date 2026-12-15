from __future__ import annotations

import pytest
from sinnix_audio_capture.recorder import _chunk_bytes, pw_record_argv
from sinnix_audio_capture.segment import device_profile


def test_pw_record_argv_no_target():
    # Derived from the profile, not hardcoded: the invariant is that the
    # renderer passes the profile through faithfully, not that a source happens
    # to be at some particular rate. A pinned literal would only fossilise the
    # config and break on deliberate retunes.
    profile = device_profile(1)
    argv = pw_record_argv("pw-record", profile, None)
    assert argv == [
        "pw-record",
        "--rate",
        str(profile.rate),
        "--channels",
        str(profile.channels),
        "--format",
        "s16",
        "-a",
        "-",
    ]


def test_pw_record_argv_includes_target_when_given():
    # A sink is targeted by its own serial: its monitor ports live on the
    # sink node, and no `<sink>.monitor` node exists to name.
    argv = pw_record_argv("pw-record", device_profile(2), "10986")
    assert "--target" in argv
    assert argv[argv.index("--target") + 1] == "10986"
    assert argv[-1] == "-"


@pytest.mark.parametrize("profile", [device_profile(1), device_profile(2)])
def test_chunk_bytes_is_100ms_of_s16_pcm(profile):
    expected = profile.rate * profile.channels * 2 // 10  # 100ms, 2 bytes/sample
    assert _chunk_bytes(profile) == expected


def test_a_reconnect_closes_the_segment_so_the_gap_is_not_spliced():
    import io
    import threading

    from sinnix_audio_capture.recorder import run_capture_stream

    profile = device_profile(1)
    stop = threading.Event()
    restart = threading.Event()
    events: list[str] = []
    children = [0]

    class Child:
        def __init__(self):
            children[0] += 1
            self.stdout = io.BytesIO(b"\0" * _chunk_bytes(profile))

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    class Writer:
        def write(self, data, ts=None):
            events.append("write")

        def maybe_rotate(self, ts):
            return None

        def close(self):
            events.append("close")
            if children[0] >= 2:
                stop.set()

    run_capture_stream(
        profile=profile,
        writer=Writer(),
        target_provider=lambda: "1",
        stop_event=stop,
        restart_event=restart,
        popen=lambda *_a, **_k: Child(),
        idle_sleep=0,
    )
    assert events == ["write", "close", "write", "close"]
