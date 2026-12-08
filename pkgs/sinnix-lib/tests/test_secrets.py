"""The shared secret-name rule and offset-preserving value masks."""

from __future__ import annotations

from pathlib import Path

from sinnix_lib.secrets import (
    env_name_is_secret,
    mask_file,
    mask_secret_values,
    masked_window,
    secret_values,
)

SECRET = b"sk-fixture-0123456789abcdef"


def test_secret_names_are_word_tokens() -> None:
    assert env_name_is_secret("OPENAI_API_KEY")
    assert env_name_is_secret("GH_TOKEN")
    assert not env_name_is_secret("KEYBOARD")
    assert not env_name_is_secret("GIT_CONFIG_KEY_0")
    assert not env_name_is_secret("PATH")


def test_only_long_secret_named_values_are_masked() -> None:
    values = secret_values(
        {
            "GH_TOKEN": SECRET.decode(),
            "PASS": "1",
            "PATH": "/bin:/x",
            "SSH_AUTH_SOCK": "/run/user/1000/ssh-agent",
        }
    )
    assert values == (SECRET,)


def test_a_mask_keeps_the_length_and_hides_the_value() -> None:
    masked = mask_secret_values(b"a " + SECRET + b" b", (SECRET,))
    assert SECRET not in masked and len(masked) == len(SECRET) + 4
    assert masked.startswith(b"a [REDACTED")


def test_a_window_masks_a_value_split_across_pages() -> None:
    """Fails if paging at an offset inside a secret returns part of it."""
    data = b"head " + SECRET + b" tail"

    def read(start: int, length: int) -> bytes:
        return data[start : start + length]

    cut = 5 + 7
    first = masked_window(read, 0, cut, (SECRET,))
    second = masked_window(read, cut, 100, (SECRET,))
    assert first + second == mask_secret_values(data, (SECRET,))
    assert SECRET[:7] not in first and SECRET[7:] not in second


def test_a_file_is_masked_in_place_across_block_boundaries(tmp_path: Path) -> None:
    """Fails if a value split between two blocks survives, or if masking
    moves a byte that is not part of a value."""
    path = tmp_path / "output.log"
    # Every alignment of the value against a 16-byte block.
    data = b"".join(b"." * pad + SECRET + b"\n" for pad in range(40))
    path.write_bytes(data)
    inode = path.stat().st_ino

    assert mask_file(path, (SECRET,), block_bytes=16)

    assert path.read_bytes() == mask_secret_values(data, (SECRET,))
    assert path.stat().st_ino == inode


def test_overlapping_values_leave_no_byte_of_either(tmp_path: Path) -> None:
    """Fails if masking one value hides the other from the search and leaves
    its tail in the file."""
    first, second = b"alpha-0123456789", b"0123456789-omega"
    path = tmp_path / "output.log"
    path.write_bytes(b"x " + first + b"-omega y")

    assert mask_file(path, (first, second), block_bytes=8)

    masked = path.read_bytes()
    assert masked.startswith(b"x [") and masked.endswith(b"] y")
    assert b"alpha" not in masked and b"omega" not in masked
    assert len(masked) == len(first) + 10


def test_a_file_without_the_value_is_not_written(tmp_path: Path) -> None:
    path = tmp_path / "output.log"
    data = b"nothing secret here\n" * 10
    path.write_bytes(data)
    before = path.stat().st_mtime_ns

    assert not mask_file(path, (SECRET,), block_bytes=16)
    assert not mask_file(path, ())

    assert path.read_bytes() == data and path.stat().st_mtime_ns == before
