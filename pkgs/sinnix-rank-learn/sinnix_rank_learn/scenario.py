"""A design question as controlled variants: named dimensions with levels.

Whoever wants to know describes the scenario in one JSON file: the question in
its exact words, the dimensions and their levels, a default with its reason,
and how one combination of levels is made (an address, a command or files).
Nothing here knows what the variants show.

Every variant that is shown is first frozen: its bytes are kept in `variants/`
under their hash, and the item that stands for them states its levels. A level
is only a name. What it stands for is told in the file and never interpreted.

How a variant is made can be a command. A scenario is therefore made only where
somebody ran `scenario make` on it: an imported one can be read and answered,
but it runs nothing.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import string
import subprocess
import urllib.parse
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from rank_core import Comparison, Item, Store
from sinnix_lib.atomic import atomic_publish

from . import settings
from .freeze import page_from

FILE = "scenario.json"
#: Which way of making variants was allowed on this machine. In `derived/`
#: because that is never exported or imported.
ALLOWED = Path("derived") / "scenario-allowed"
NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
#: More combinations than this are not weighed; pin a dimension instead.
MOST = 20_000
#: How long looking at one question is taken to cost until answers show it.
SECONDS = 20.0


class NotAllowed(ValueError):
    """The scenario came from elsewhere, so it may not make variants here."""


#: One variant by the level it has in each dimension that applies to it.
Levels = Mapping[str, str]


@dataclass(frozen=True)
class Dimension:
    name: str
    #: What differs, in words the person reads: "where the evidence stands".
    what: str
    #: Level names with what each does. The order means nothing.
    levels: dict[str, str]
    #: Applies only where another dimension has one of these levels.
    within: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: How many later choices are likely to use the same answer.
    reuse: float = 0.0
    #: Seconds of attention one question about it is expected to take.
    seconds: float = SECONDS


@dataclass(frozen=True)
class Scenario:
    question: str
    dimensions: dict[str, Dimension]
    default: dict[str, str]
    #: Why the default is the default. Shown while there are no answers.
    because: str = ""
    #: What the choice is for, shown above the question.
    context: str = ""
    pinned: dict[str, str] = field(default_factory=dict)
    #: Combinations that make no sense: every one that has all these levels.
    excluded: tuple[dict[str, tuple[str, ...]], ...] = ()
    #: Dimensions whose levels may only make sense together.
    together: tuple[tuple[str, str], ...] = ()
    variant: dict = field(default_factory=dict)
    #: What the choice would do, with levels in braces. Shown, never run.
    use: str = ""
    #: Questions in one sitting before the person is asked whether to go on.
    sitting: int = 12
    #: Known only from answers: the combinations that were shown.
    seen: tuple[tuple[tuple[str, str], ...], ...] | None = None

    # -- combinations ------------------------------------------------------
    def fitted(self, levels: Levels) -> dict[str, str]:
        """These levels without the dimensions that do not apply to them, and
        with the default for those that do and were not given."""
        chosen: dict[str, str] = {}
        for name, dim in self.dimensions.items():
            if all(chosen.get(k) in v for k, v in dim.within.items()):
                chosen[name] = levels.get(name, self.default.get(name, ""))
        return chosen

    def allowed(self, levels: Levels) -> bool:
        return not any(
            all(levels.get(k) in v for k, v in rule.items()) for rule in self.excluded
        ) and all(levels.get(k, v) == v for k, v in self.pinned.items())

    def combinations(self) -> list[dict[str, str]]:
        """Every variant that may be shown, each once."""
        if self.seen is not None:
            return [dict(row) for row in self.seen]
        found: list[dict[str, str]] = [{}]
        for name, dim in self.dimensions.items():
            grown = []
            for row in found:
                if not all(row.get(k) in v for k, v in dim.within.items()):
                    grown.append(row)
                    continue
                pin = self.pinned.get(name)
                grown += [row | {name: x} for x in dim.levels if pin in (None, x)]
            if len(grown) > MOST:
                raise ValueError(
                    f"more than {MOST} combinations; pin a dimension or ask about "
                    "fewer at a time"
                )
            found = grown
        return [row for row in found if self.allowed(row)]

    def nearest(self, base: Levels, change: Levels, among: list[dict]) -> dict | None:
        """The variant with these levels that differs least from `base`."""
        fit = [c for c in among if all(c.get(k) == v for k, v in change.items())]
        return min(fit, key=lambda c: len(differing(base, c)), default=None)

    # -- one variant -------------------------------------------------------
    def _filled(self, text: str, levels: Levels, quote=str) -> str:
        """`{name}` is a level and `{levels}` all of them as `name=level&…`."""
        full = self.default | dict(levels)
        full["levels"] = urllib.parse.urlencode(dict(levels))
        return string.Formatter().vformat(
            text, (), {k: v if k == "levels" else quote(v) for k, v in full.items()}
        )

    def _path(self, files: str, levels: Levels) -> Path:
        return Path(self.variant.get("from", ".")) / self._filled(files, levels)

    def make(self, levels: Levels) -> tuple[bytes, str, list[str], list[str]]:
        """The variant's bytes, their suffix, its references and any notes."""
        how, refs, notes = self.variant, [], []
        if address := how.get("address"):
            url = self._filled(address, levels, urllib.parse.quote)
            body, kind, notes = page_from(url)
            refs = [url]
        elif command := how.get("command"):
            argv = [self._filled(word, levels) for word in command]
            done = subprocess.run(
                argv,
                capture_output=True,
                timeout=how.get("timeout", 120),
                cwd=how.get("from"),
                check=False,
            )
            if done.returncode:
                last = done.stderr.decode(errors="replace").strip().splitlines()[-1:]
                raise ValueError(f"{argv[0]} failed: {' '.join(last)}")
            body, kind = done.stdout, how.get("type") or _sniffed(done.stdout)
        elif files := how.get("files"):
            path = self._path(files, levels)
            body = path.read_bytes()
            kind = mimetypes.guess_type(path.name)[0] or "text/plain"
            if kind == "text/markdown":
                kind = "text/plain"
        else:
            raise ValueError("the scenario does not say how a variant is made")
        if not body.strip():
            raise ValueError(f"the variant {named(levels)} is empty")
        return body, SUFFIX.get(kind.partition(";")[0], ".txt"), refs, notes

    def label(self, levels: Levels) -> str:
        """What is not as in the default, in the file's own words."""
        other = [
            f"{name}: {level}"
            for name, level in levels.items()
            if level != self.fitted(self.default).get(name)
        ]
        return ", ".join(other) or "the default"


SUFFIX = {
    "text/html": ".html",
    "text/plain": ".txt",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
}


def _sniffed(body: bytes) -> str:
    start = body.lstrip()[:200].lower()
    if start.startswith((b"<!doctype html", b"<html")):
        return "text/html"
    if start.startswith(b"\x89png"):
        return "image/png"
    return "image/svg+xml" if start.startswith(b"<svg") else "text/plain"


def differing(a: Levels, b: Levels) -> list[str]:
    """Dimensions in which two variants differ, those that apply to one only
    included."""
    return [k for k in {**a, **b} if a.get(k) != b.get(k)]


def varied(scenario: Scenario, a: Levels, b: Levels) -> list[str]:
    """The dimensions a comparison is about: those that differ, without the
    ones that only come or go with another."""
    return [k for k in scenario.dimensions if k in a and k in b and a[k] != b[k]]


def named(levels: Levels) -> str:
    return ".".join(levels.values()) or "variant"


# -- the file ---------------------------------------------------------------
def parse(row: dict) -> Scenario:
    """A scenario from its JSON, or a ValueError that says what to correct."""
    known = {
        "question", "context", "default", "because", "dimensions", "pinned",
        "excluded", "together", "variant", "use", "sitting",
    }  # fmt: skip
    if unknown := set(row) - known:
        raise ValueError(f"unknown key: {', '.join(sorted(unknown))}")
    if not str(row.get("question") or "").strip():
        raise ValueError("a scenario needs its question, in the words to be shown")
    dimensions: dict[str, Dimension] = {}
    for told in row.get("dimensions") or []:
        name = told.get("name")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError(f"a dimension's name is like `density`, not {name!r}")
        if name in dimensions or name == "levels":
            raise ValueError(f"the dimension name {name!r} is taken")
        levels = told.get("levels") or {}
        if isinstance(levels, list):
            levels = dict.fromkeys(levels, "")
        if len(levels) < 2 or not all(NAME.fullmatch(level) for level in levels):
            raise ValueError(f"{name}: needs two or more levels named like `compact`")
        within = _choices(told.get("within") or {}, dimensions, f"{name}: within")
        dimensions[name] = Dimension(
            name,
            str(told.get("what") or name),
            {k: str(v) for k, v in levels.items()},
            within,
            max(float(told.get("reuse", 0)), 0.0),
            max(float(told.get("seconds", SECONDS)), 1.0),
        )
    if not dimensions:
        raise ValueError("a scenario needs dimensions")

    def one_each(key: str) -> dict[str, str]:
        chosen = dict(row.get(key) or {})
        for name, level in chosen.items():
            _choices({name: level}, dimensions, key)
        return chosen

    default = one_each("default")
    if missing := set(dimensions) - set(default):
        raise ValueError(f"the default has no {', '.join(sorted(missing))}")
    pinned = one_each("pinned")
    together = tuple(tuple(pair) for pair in row.get("together") or [])
    if any(len(p) != 2 or not set(p) <= set(dimensions) for p in together):
        raise ValueError("`together` lists pairs of dimensions")
    variant = dict(row.get("variant") or {})
    if len(set(variant) & {"address", "command", "files"}) != 1:
        raise ValueError("`variant` is one of `address`, `command` or `files`")
    if unknown := set(variant) - {
        "address", "command", "files", "type", "timeout", "width", "mono",
        "from",
    }:  # fmt: skip
        raise ValueError(f"unknown key in `variant`: {', '.join(sorted(unknown))}")
    scenario = Scenario(
        question=row["question"].strip(),
        dimensions=dimensions,
        default=default,
        because=str(row.get("because") or ""),
        context=str(row.get("context") or ""),
        pinned=pinned,
        excluded=tuple(
            _choices(rule, dimensions, "excluded") for rule in row.get("excluded") or []
        ),
        together=together,
        variant=variant,
        use=str(row.get("use") or ""),
        sitting=max(int(row.get("sitting", 12)), 1),
    )
    for text in [scenario.use, *_templates(variant)]:
        _check_template(text, dimensions)
    start = scenario.fitted(default | pinned)
    if not scenario.allowed(start):
        raise ValueError("the default, with what is pinned, is an excluded combination")
    if len(scenario.combinations()) < 2:
        raise ValueError("nothing is left to compare")
    return scenario


def _choices(rule: dict, dimensions: dict, where: str) -> dict[str, tuple[str, ...]]:
    out = {}
    for name, levels in rule.items():
        levels = (levels,) if isinstance(levels, str) else tuple(levels)
        if name not in dimensions:
            raise ValueError(f"{where}: no dimension {name!r} (before this one)")
        if wrong := [x for x in levels if x not in dimensions[name].levels]:
            raise ValueError(f"{where}: {name} has no level {wrong[0]!r}")
        out[name] = levels
    return out


def _templates(variant: dict) -> list[str]:
    command = variant.get("command") or []
    if not isinstance(command, list):
        raise ValueError("`command` is a list of words, not one text")
    return [variant.get("address") or "", variant.get("files") or "", *command]


def _check_template(text: str, dimensions: dict) -> None:
    try:
        used = {name for _, name, _, _ in string.Formatter().parse(text) if name}
    except ValueError as error:
        raise ValueError(f"{text!r}: {error}") from None
    if unknown := used - {*dimensions, "levels"}:
        raise ValueError(f"{text!r} names no dimension: {', '.join(sorted(unknown))}")


# -- where it is kept -------------------------------------------------------
def home_of(domain_dir: Path) -> Path:
    """The folder with the scenario and its variants. Another criterion about
    the same variants has its answers in a folder of its own."""
    domain_dir = Path(domain_dir)
    if not (domain_dir / FILE).exists() and settings.load(domain_dir).criterion:
        return (domain_dir / "items.jsonl").resolve().parent
    return domain_dir


def exists(domain_dir: Path) -> bool:
    return (home_of(domain_dir) / FILE).exists()


def load(domain_dir: Path) -> Scenario:
    """The scenario as kept, with what the person pinned. Without the file, as
    much of it as the answers tell."""
    home = home_of(domain_dir)
    path = home / FILE
    if not path.exists():
        return from_answers(Store(domain_dir).load_comparisons())
    row = json.loads(path.read_text())
    if home != Path(domain_dir):
        row["question"] = settings.load(domain_dir).question
    row["pinned"] = (row.get("pinned") or {}) | pins(domain_dir)
    return parse(row)


def pins(domain_dir: Path) -> dict[str, str]:
    path = Path(domain_dir) / "domain.json"
    return (json.loads(path.read_text()) if path.exists() else {}).get("pinned") or {}


def pin(domain_dir: Path, name: str, level: str | None) -> Scenario:
    """Keep one level whatever the answers say, or stop keeping it."""
    path = Path(domain_dir) / "domain.json"
    before = path.read_text() if path.exists() else "{}"
    kept = {k: v for k, v in pins(domain_dir).items() if k != name}
    kept |= {name: level} if level else {}
    _publish(path, json.loads(before) | {"pinned": kept})
    try:
        return load(domain_dir)
    except ValueError:
        atomic_publish(path, before.encode(), fsync=True, mode=0o600)
        raise


def _publish(path: Path, row: dict) -> None:
    text = json.dumps(row, indent=2, ensure_ascii=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_publish(path, text.encode(), fsync=True, mode=0o600)


def keep(domain_dir: Path, source: Path) -> Scenario:
    """Make `source` the domain's scenario. Other words are another domain."""
    row = json.loads(source.read_text())
    if not isinstance(row, dict):
        raise ValueError("a scenario is a JSON object")
    if isinstance(row.get("variant"), dict):
        # Files and commands are named relative to the file that names them.
        row["variant"].setdefault("from", str(source.parent.resolve()))
    scenario = parse(row)
    if files := scenario.variant.get("files"):
        # Not every combination needs a file; those without one are not shown.
        missing = [
            c for c in scenario.combinations() if not scenario._path(files, c).is_file()
        ]
        if scenario.fitted(scenario.default | scenario.pinned) in missing:
            raise ValueError("there is no file for the default")
        row["excluded"] = [*(row.get("excluded") or []), *missing]
        scenario = parse(row)
    asked = {
        (c.provenance or {}).get("question")
        for c in Store(domain_dir).load_comparisons()
    }
    if asked - {scenario.question, None}:
        raise ValueError(
            "the domain has answers to other words, and they would be read as "
            "answers to these. Use a new domain, or `serve --criterion`"
        )
    path = Path(domain_dir) / "domain.json"
    told = json.loads(path.read_text()) if path.exists() else {}
    _publish(path, told | {"question": scenario.question, "across": True})
    _publish(Path(domain_dir) / FILE, row)
    allowed = Path(domain_dir) / ALLOWED
    allowed.parent.mkdir(exist_ok=True, mode=0o700)
    atomic_publish(allowed, _recipe(row).encode(), fsync=True, mode=0o600)
    return scenario


def _recipe(row: dict) -> str:
    text = json.dumps(row.get("variant"), sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def from_answers(comparisons: Iterable[Comparison]) -> Scenario:
    """What a log without its scenario still tells: the levels that were shown
    and the last question. There is no default and nothing more to ask."""
    levels: dict[str, dict[str, str]] = {}
    seen, question = [], ""
    for c in comparisons:
        question = (c.provenance or {}).get("question") or question
        for told in shown_levels(c, {}):
            for name, level in told.items():
                levels.setdefault(name, {}).setdefault(level, "")
            row = tuple(told.items())
            if row and row not in seen:
                seen.append(row)
    return Scenario(
        question=question,
        dimensions={k: Dimension(k, k, v) for k, v in levels.items()},
        default={},
        seen=tuple(seen),
    )


def shown_levels(c: Comparison, items: dict[str, Item]) -> list[dict[str, str]]:
    """The levels of what an answer showed, as it was then."""
    told = {s["id"]: s.get("meta") for s in c.shown}
    metas = [told.get(i) or (items[i].meta if i in items else {}) for i in c.set]
    return [
        {k: v for k, v in (m.get("features") or {}).items() if isinstance(v, str)}
        for m in metas
    ]


class Variants:
    """The variants of a scenario as they were made, one file per content."""

    def __init__(self, domain_dir: Path):
        self.home = home_of(domain_dir)
        self.store = Store(self.home)
        self.items = self.store.load_items()
        self.notes: list[str] = []

    def path(self, item_id: str) -> Path | None:
        item = self.items.get(item_id)
        name = Path(str(item.meta.get("path") or "")).name if item else ""
        return self.home / "variants" / name if name else None

    def made(self, levels: Levels) -> Item | None:
        """The newest variant with these levels whose file is still there."""
        for item in reversed(list(self.items.values())):
            path = self.path(item.id)
            if item.meta.get("features") == dict(levels) and path and path.is_file():
                return item
        return None

    def may_make(self) -> bool:
        try:
            row = json.loads((self.home / FILE).read_text())
            return (self.home / ALLOWED).read_text() == _recipe(row)
        except FileNotFoundError:
            return False

    def get(self, scenario: Scenario, levels: Levels, again: bool = False) -> Item:
        """The variant with these levels, made and frozen if it is new."""
        if not again and (item := self.made(levels)):
            return item
        if not self.may_make():
            raise NotAllowed(
                "this scenario was imported; `scenario make FILE` lets it make "
                "variants on this machine"
            )
        body, suffix, refs, notes = scenario.make(levels)
        self.notes += [n for n in notes if n not in self.notes]
        digest = hashlib.sha256(body).hexdigest()
        path = self.home / "variants" / f"{digest}{suffix}"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic_publish(path, body, fsync=True, mode=0o600)
        item = Item(
            # Another content is another thing to have an opinion about.
            f"{named(levels)}-{digest[:8]}",
            scenario.label(levels),
            {"features": dict(levels), "sha256": digest, "path": path.name}
            | ({"refs": refs} if refs else {})
            | ({"image": str(path)} if suffix in (".png", ".jpg", ".webp") else {}),
        )
        if self.items.get(item.id) != item:
            self.store.add_items([item])
        # The newest last, also when an earlier content comes back.
        self.items.pop(item.id, None)
        self.items[item.id] = item
        return item
