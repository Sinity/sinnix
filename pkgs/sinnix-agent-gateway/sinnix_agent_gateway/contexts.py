from __future__ import annotations

import hashlib
import json
from typing import Any

from .payloads import canonical_chunks


def canonical_bytes(value: Any) -> bytes:
    """The one canonical encoding of an observation: its revision and its size."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), default=str
    ).encode()


def source_revision(value: Any) -> str:
    """Return a stable revision for an owner observation.

    The gateway does not assign semantic revisions to owners. When an owner
    gives us no revision, this digest identifies exactly the bounded value we
    observed and is marked as an observation revision in the context output.
    """

    digest = hashlib.sha256()
    for chunk in canonical_chunks(value, default=str):
        digest.update(chunk)
    return digest.hexdigest()
