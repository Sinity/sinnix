"""What the learner knows about items: named features, vectors, families.

Vectors come from the shared local models as run directories in the format of
the retrieval manifest, version 1 (`recipe.json`, `rows.ndjson`, `vectors.bin`
in f16). They are keyed by an item's content hash, so a moved file keeps its
vector and a changed file has none.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

import numpy as np
from rank_core import Item

from .observed import content_id

#: Item fields that say where an item came from, not what it is.
NOT_FEATURES = {
    "image",
    "image_since",
    "sha256",
    "pool",
    "creator",
    "licence",
    "page",
    "path",
    "url",
    "features",
    "family",
    "description",
    "found_by",
}


def slug(phrase: str) -> str:
    return "concept:" + re.sub(r"[^a-z0-9]+", "-", phrase.lower()).strip("-")


def concept_phrases(domain_dir: Path, items: dict[str, Item]) -> list[str]:
    """The domain's own `concepts.json`, else the shipped list for pictures."""
    own = domain_dir / "concepts.json"
    if own.exists():
        return json.loads(own.read_text())
    if any(item.meta.get("image") for item in items.values()):
        shipped = resources.files(__package__).joinpath("picture_concepts.json")
        return json.loads(shipped.read_text())
    return []


def embedding_jobs(domain_dir: Path, items: dict[str, Item]) -> dict[str, dict]:
    """The lookup file the shared embedding runner reads."""
    jobs: dict[str, dict] = {}
    for item in items.values():
        image = item.meta.get("image")
        if image and Path(image).is_file():
            jobs[content_id(item)] = {"slot": "image", "file": str(image)}
        elif not image:
            text = "\n".join(filter(None, (item.label, item.meta.get("description"))))
            jobs[content_id(item)] = {"slot": "text", "text": text}
    for phrase in concept_phrases(domain_dir, items):
        jobs[slug(phrase)] = {"slot": "query", "text": phrase}
    return jobs


@dataclass
class Vectors:
    """One or more runs of the same model and revision, merged by id."""

    name: str
    recipes: list[dict] = field(default_factory=list)
    rows: dict[str, np.ndarray] = field(default_factory=dict)


def load_vectors(root: Path) -> dict[str, Vectors]:
    found: dict[str, Vectors] = {}
    for recipe_path in sorted(root.glob("*/recipe.json")):
        recipe = json.loads(recipe_path.read_text())
        if recipe.get("v") != 1:
            raise ValueError(
                f"{recipe_path}: unknown vector format {recipe.get('v')!r}"
            )
        name = f"{recipe['model']}@{recipe['revision'][:8]}"
        table = np.fromfile(recipe_path.with_name("vectors.bin"), "<f2")
        table = table.reshape(-1, recipe["dims"]).astype(np.float32)
        vectors = found.setdefault(name, Vectors(name))
        vectors.recipes.append(recipe)
        for line in recipe_path.with_name("rows.ndjson").read_text().splitlines():
            row = json.loads(line)
            if "row" in row:
                vectors.rows[row["id"]] = table[row["row"]]
    return found


def item_matrix(items: dict[str, Item], vectors: Vectors) -> np.ndarray | None:
    """Rows in item order; None unless every item has a vector."""
    rows = [vectors.rows.get(content_id(item)) for item in items.values()]
    return None if any(row is None for row in rows) else np.stack(rows)


def feature_table(
    items: dict[str, Item], pictures: dict[str, dict]
) -> tuple[list[str], np.ndarray]:
    """Named numeric columns: measured or given numbers, and common labels.

    A label becomes one column per value, if at least three items share it and
    there are not too many values to read. Missing numbers take the mean.
    """
    numbers: list[dict[str, float]] = []
    labels: list[dict[str, str]] = []
    for item in items.values():
        given = pictures.get(content_id(item)) or item.meta.get("features") or {}
        row = {k: float(v) for k, v in given.items() if isinstance(v, (int, float))}
        words = {}
        for key, value in item.meta.items():
            if key in NOT_FEATURES or value in (None, ""):
                continue
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                row[key] = float(value)
            elif isinstance(value, (str, bool)):
                words[key] = str(value)
        numbers.append(row)
        labels.append(words)
    names, columns = [], []
    for key in sorted({k for row in numbers for k in row}):
        present = [row[key] for row in numbers if key in row]
        if len(set(present)) > 1:
            middle = sum(present) / len(present)
            names.append(key)
            columns.append([row.get(key, middle) for row in numbers])
    for key in sorted({k for row in labels for k in row}):
        counts = Counter(row[key] for row in labels if key in row)
        common = sorted(value for value, n in counts.items() if n >= 3)
        if len(counts) <= 40 and len(common) > 1:
            for value in common:
                names.append(f"{key} = {value}")
                columns.append([float(row.get(key) == value) for row in labels])
    table = np.array(columns, float).T if columns else np.zeros((len(items), 0))
    return names, standardize(table)


def standardize(table: np.ndarray) -> np.ndarray:
    spread = table.std(0)
    return (table - table.mean(0)) / np.where(spread > 1e-9, spread, 1.0)


def concept_table(phrases: list[str], matrix: np.ndarray, vectors: Vectors):
    """How much each item looks like each phrase, compared with other items.

    Text and pictures sit apart in the shared space, and all phrases share a
    common part. Removing the phrases' mean and standardizing each column over
    the items leaves what distinguishes this phrase and this item.
    """
    known = [p for p in phrases if slug(p) in vectors.rows]
    if len(known) < 2:
        return [], np.zeros((len(matrix), 0))
    text = np.stack([vectors.rows[slug(p)] for p in known]).astype(float)
    return known, standardize((matrix - matrix.mean(0)) @ (text - text.mean(0)).T)


def families(
    items: dict[str, Item], matrix: np.ndarray | None, near: float = 0.999
) -> dict[str, str]:
    """Group near-related items under the name of their first member.

    A stated `family` counts, and so do items whose vectors are closer than
    all but the closest `1 - near` share of pairs, or closer than all but 2%
    if the same creator made both.
    """
    ids = list(items)
    parent = list(range(len(ids)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def join(i, j):
        a, b = sorted((root(i), root(j)))
        parent[b] = a

    stated: dict[str, int] = {}
    for i, item in enumerate(items.values()):
        if item.meta.get("family"):
            join(stated.setdefault(str(item.meta["family"]), i), i)
    if matrix is not None and len(ids) > 2:
        unit = matrix - matrix.mean(0)
        unit = unit / np.maximum(np.linalg.norm(unit, axis=1, keepdims=True), 1e-9)
        alike = unit @ unit.T
        upper = np.triu_indices(len(ids), 1)
        close, related = np.quantile(alike[upper], [near, 0.98])
        makers = [item.meta.get("creator") for item in items.values()]
        for i, j in zip(*np.where(np.triu(alike, 1) >= related), strict=True):
            if alike[i, j] >= close or (makers[i] and makers[i] == makers[j]):
                join(int(i), int(j))
    return {item_id: ids[root(i)] for i, item_id in enumerate(ids)}
