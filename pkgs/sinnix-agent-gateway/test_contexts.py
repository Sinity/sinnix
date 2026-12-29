"""One canonical encoding identifies an owner observation."""

from __future__ import annotations

import pytest


@pytest.mark.parametrize(
    "value", [{"unicode": "界😀", "nested": [True, None]}, {2: "two", 10: "ten"}]
)
def test_streamed_revision_matches_existing_canonical_identity(value):
    import hashlib
    import json

    from sinnix_agent_gateway.payloads import source_revision

    assert (
        source_revision(value)
        == hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
