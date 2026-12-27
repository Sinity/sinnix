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

from .observed import content_id, grouped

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
    "content_id",
    "fragments",
    "about",
    "set_aside",
}


def fragments(item: Item) -> dict[str, list[str]]:
    """The vector ids of each input an item has. Most have one, unnamed; an
    item with a sound and a picture states ids for each, several if the input
    was read in parts, such as windows of a song."""
    stated = item.meta.get("fragments") or {"": content_id(item)}
    return {k: [v] if isinstance(v, str) else list(v) for k, v in stated.items()}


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


def embedding_jobs(items: dict[str, Item], phrases: list[str]) -> dict[str, dict]:
    """The lookup file the shared embedding runner reads. Items that state ids
    for their inputs have those embedded by whoever prepared them."""
    jobs: dict[str, dict] = {}
    for item in items.values():
        image = item.meta.get("image")
        if item.meta.get("fragments"):
            continue
        if image and Path(image).is_file():
            jobs[content_id(item)] = {"slot": "image", "file": str(image)}
        elif not image:
            text = "\n".join(filter(None, (item.label, item.meta.get("description"))))
            jobs[content_id(item)] = {"slot": "text", "text": text}
    for phrase in phrases:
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


def item_matrix(
    items: dict[str, Item], vectors: Vectors, part: str = ""
) -> tuple[np.ndarray, np.ndarray] | None:
    """Rows in item order and which of them are known; None if none is.

    The row of an item without this input is zero and must not be read as a
    vector: `kernel` needs the mask to treat it as unknown. An input in parts
    is the mean of the parts that have a vector.
    """
    rows = []
    for item in items.values():
        ids = fragments(item).get(part, ())
        found = [vectors.rows[i] for i in ids if i in vectors.rows]
        rows.append(np.mean(found, axis=0) if found else None)
    known = np.array([row is not None for row in rows])
    if not known.any():
        return None
    empty = np.zeros_like(next(row for row in rows if row is not None))
    return np.stack([empty if row is None else row for row in rows]), known


def feature_table(
    items: dict[str, Item],
    pictures: dict[str, dict],
    given: bool = True,
    leave_out: tuple[str, ...] = (),
) -> tuple[list[str], np.ndarray]:
    """Named numeric columns: measured or given numbers, and common labels.
    Without `given`, only what was measured in the pictures.

    A label becomes one column per value, if at least two items share it and
    there are not too many values to read. What an item does not state is NaN.
    `leave_out` names what is a control here and not a property to like.
    """
    numbers: list[dict[str, float]] = []
    labels: list[dict[str, str]] = []
    for item in items.values():
        stated = item.meta if given else {}
        found = (stated.get("features") or {}) | pictures.get(content_id(item), {})
        row = {
            k: float(v)
            for k, v in found.items()
            if isinstance(v, (int, float)) and k not in leave_out
        }
        words = {
            k: v
            for k, v in found.items()
            if isinstance(v, str) and v and k not in leave_out
        }
        for key, value in stated.items():
            if key in (*NOT_FEATURES, *leave_out) or value in (None, ""):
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
            names.append(key)
            columns.append([row.get(key, np.nan) for row in numbers])
    for key in sorted({k for row in labels for k in row}):
        counts = Counter(row[key] for row in labels if key in row)
        common = sorted(value for value, n in counts.items() if n >= 2)
        if len(counts) <= 40 and len(common) > 1:
            for value in common:
                names.append(f"{key} = {value}")
                columns.append(
                    [
                        float(row[key] == value) if key in row else np.nan
                        for row in labels
                    ]
                )
    table = np.array(columns, float).T if columns else np.zeros((len(items), 0))
    return names, standardize(table)


def standardize(table: np.ndarray) -> np.ndarray:
    """Every column with mean 0 and spread 1 over the rows that have a value."""
    spread = np.nanstd(table, 0)
    return (table - np.nanmean(table, 0)) / np.where(spread > 1e-9, spread, 1.0)


def concept_table(
    phrases: list[str], matrix: np.ndarray, known: np.ndarray, vectors: Vectors
) -> tuple[list[str], np.ndarray]:
    """How much each item looks like each phrase, compared with other items.

    Text and pictures sit apart in the shared space, and all phrases share a
    common part. Removing the phrases' mean and standardizing each column over
    the items leaves what distinguishes this phrase and this item. An item
    without this input has no value (NaN).
    """
    said = [p for p in phrases if slug(p) in vectors.rows]
    if len(said) < 2:
        return [], np.zeros((len(matrix), 0))
    text = np.stack([vectors.rows[slug(p)] for p in said]).astype(float)
    table = np.full((len(matrix), len(said)), np.nan)
    rows = matrix[known] - matrix[known].mean(0)
    table[known] = standardize(rows @ (text - text.mean(0)).T)
    return said, table


def control_rows(
    items: dict[str, Item], key: str
) -> tuple[np.ndarray, np.ndarray] | None:
    """What the items state under `key`, as columns, and which of them do.

    A number is one column and a label one column per value. How often
    something was met, `{"times": n, "sure": 0..1}`, counts on a log scale and
    pulls towards the average the less sure it is. Unstated means unknown.
    """
    values = []
    for item in items.values():
        value = item.meta.get(key, (item.meta.get("features") or {}).get(key))
        values.append(None if value == "" else value)
    known = np.array([v is not None for v in values])
    said = [v for v in values if v is not None]
    if len({str(v) for v in said}) < 2:
        return None
    sure = np.ones(len(values))
    if all(isinstance(v, dict) for v in said):
        sure = np.array([v.get("sure", 1.0) if v else 1.0 for v in values])
        values = [None if v is None else np.log1p(v["times"]) for v in values]
        said = [v for v in values if v is not None]
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in said):
        column = [[np.nan if v is None else float(v)] for v in values]
        return np.nan_to_num(standardize(np.array(column))) * sure[:, None], known
    kinds = sorted({str(v) for v in said})
    return np.array([[float(str(v) == k) for k in kinds] for v in values]), known


def families(
    items: dict[str, Item],
    matrix: np.ndarray | None,
    near: float = 0.999,
    by: str = "family",
) -> dict[str, str]:
    """Group near-related items under the name of their first member.

    A stated `family` counts, and so do items whose vectors are closer than
    all but the closest `1 - near` share of pairs, or closer than all but 2%
    if the same creator made both. Grouping `by` "creator" also joins
    everything one creator made.
    """
    ids = list(items)
    keys: list[list] = [
        [(k, str(item.meta[k])) for k in {"family", by} if item.meta.get(k)]
        for item in items.values()
    ]
    if matrix is not None and len(ids) > 2:
        unit = matrix - matrix.mean(0)
        unit = unit / np.maximum(np.linalg.norm(unit, axis=1, keepdims=True), 1e-9)
        alike = unit @ unit.T
        upper = np.triu_indices(len(ids), 1)
        close, related = np.quantile(alike[upper], [near, 0.98])
        makers = [item.meta.get("creator") for item in items.values()]
        for i, j in zip(*np.where(np.triu(alike, 1) >= related), strict=True):
            if alike[i, j] >= close or (makers[i] and makers[i] == makers[j]):
                keys[i].append(("close", int(i), int(j)))
                keys[j].append(("close", int(i), int(j)))
    return {item_id: ids[g] for item_id, g in zip(ids, grouped(keys), strict=True)}
