"""Exec `intercept -g DEVICE` only once no key on DEVICE is held.

A key held at the moment of the grab stays pressed for the compositor
forever: it saw the press from the device, and the release then goes only to
the grabber. Hyprland merges keyboards, so later presses of that key from the
remapper's clone are swallowed as repeats of a key already down. On
2026-12-07 a remapper restart during typing left o, i and t stuck this way.

usage: grab-when-released INTERCEPT DEVICE
"""

import fcntl
import os
import sys
import time

KEY_BYTES = 0x300 // 8  # KEY_MAX + 1 bits
EVIOCGKEY = (2 << 30) | (KEY_BYTES << 16) | (ord("E") << 8) | 0x18


def held(fd: int) -> list[int]:
    state = bytearray(KEY_BYTES)
    fcntl.ioctl(fd, EVIOCGKEY, state)
    return [
        i * 8 + b for i, byte in enumerate(state) for b in range(8) if byte >> b & 1
    ]


def main() -> None:
    intercept, device = sys.argv[1], sys.argv[2]
    fd = os.open(device, os.O_RDONLY | os.O_NONBLOCK)
    started, keys = time.monotonic(), held(fd)
    while keys:
        time.sleep(0.02)
        keys = held(fd)
    os.close(fd)
    waited = time.monotonic() - started
    if waited > 0.05:
        print(
            f"grab-when-released: {device}: waited {waited:.2f} s for held keys to be released",
            file=sys.stderr,
        )
    os.execv(intercept, [intercept, "-g", device])


main()
