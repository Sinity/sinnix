"""One canonical encoding identifies an owner observation."""

from __future__ import annotations

import pytest


@pytest.mark.parametrize(
    "value", [{"unicode": "界😀", "nested": [True, None]}, {2: "two", 10: "ten"}]
)
def test_streamed_revision_matches_existing_canonical_identity(value):
    import hashlib

    from sinnix_agent_gateway.contexts import canonical_bytes, source_revision

    assert source_revision(value) == hashlib.sha256(canonical_bytes(value)).hexdigest()
