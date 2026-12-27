"""Questions in any wording, asked when somebody thinks of them.

A criterion such as "originality of the idea" is a domain of its own, in a
folder beside the answers of the domain whose items it is about. Its answers
never count as preferences there, and those never count for it. Nothing has to
be declared before: the folders are the list of what was asked. Another wording
is another criterion. Whether two mean the same can be measured with
`sinnix rank transfer`; it is not decided here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from sinnix_lib.atomic import atomic_publish

from . import settings

LONGEST = 300
FOLDER = re.compile(r"[a-z0-9-]+-[0-9a-f]{8}")
#: What a criterion shares with the domain it asks about.
SHARED = ("items.jsonl", "derived/vectors", "contrasts.json", "concepts.json")


def worded(text: str) -> str:
    """The exact words, without the space around them."""
    wording = str(text or "").strip()
    if not wording:
        raise ValueError("a criterion needs words")
    if len(wording) > LONGEST:
        raise ValueError(f"a criterion has at most {LONGEST} characters")
    if any(unicodedata.category(c) == "Cc" for c in wording):
        raise ValueError("a criterion is one line of text")
    return wording


def folder_name(wording: str) -> str:
    """Readable, and different for every wording."""
    plain = unicodedata.normalize("NFKD", wording).encode("ascii", "ignore").decode()
    short = "-".join(re.findall(r"[a-z0-9]+", plain.lower()))[:40].strip("-")
    return f"{short or 'criterion'}-{hashlib.sha256(wording.encode()).hexdigest()[:8]}"


@dataclass(frozen=True)
class Place:
    """Where the criteria about the items of one domain are kept."""

    #: Name of the domain that `path` would be, as in `music/asked`.
    domain: str
    path: Path
    #: The folder of the domain whose items are asked about.
    of: Path

    @classmethod
    def beside(cls, domain: str, domain_dir: Path) -> Place:
        """The usual place. For a criterion it is the one it is in itself."""
        domain_dir = Path(domain_dir)
        if settings.load(domain_dir).criterion:
            of = (domain_dir / "items.jsonl").resolve().parent
            return cls(domain.rpartition("/")[0], domain_dir.parent, of)
        return cls(f"{domain}/asked", domain_dir / "asked", domain_dir)

    def name(self, folder: Path) -> str:
        return f"{self.domain}/{folder.name}"

    def folder(self, wording: str) -> Path:
        """Where this wording belongs, whether or not it was ever asked."""
        return self.path / folder_name(worded(wording))

    def prepare(self, wording: str) -> Path:
        """The folder of this wording, made if it is new."""
        wording, folder = worded(wording), self.folder(wording)
        (folder / "derived").mkdir(parents=True, exist_ok=True, mode=0o700)
        for name in SHARED:
            link, target = folder / name, self.of / name
            if target.exists() and not link.exists():
                link.symlink_to(os.path.relpath(target, link.parent))
        # Measuring hundreds of pictures again would only take time.
        for cache in (self.of / "derived").glob("picture-features-*.jsonl"):
            if not (own := folder / "derived" / cache.name).exists():
                shutil.copyfile(cache, own)
        path = self.of / "domain.json"
        row = json.loads(path.read_text()) if path.exists() else {}
        row |= {"question": wording, "criterion": True, "unknown": True}
        text = (json.dumps(row, indent=1, ensure_ascii=False) + "\n").encode()
        own = folder / "domain.json"
        if not own.exists() or own.read_bytes() != text:
            atomic_publish(own, text, fsync=True, mode=0o600)
        return folder

    def asked(self) -> dict[str, str]:
        """The wordings that have an answer, by the name of their folder."""
        logs = self.path.glob("*/comparisons.jsonl")
        found = {p.parent.name: settings.load(p.parent).question for p in logs}
        return dict(sorted(found.items(), key=lambda row: row[1].casefold()))
