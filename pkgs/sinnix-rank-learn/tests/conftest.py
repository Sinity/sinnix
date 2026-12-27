"""Synthetic domains with a known preference. Every choice here is simulated
and lives under a temporary directory."""

from __future__ import annotations

import json
import random

import numpy as np
import pytest
from rank_core import Item, Store
from sinnix_rank_learn.ask import Asker
from sinnix_rank_learn.represent import content_id, slug
from sinnix_rank_learn.study import Study

DIMS = 12
CONCEPTS = ["fog", "neon", "castle", "forest", "spiral", "ocean"]


def write_run(root, name, rows: dict[str, np.ndarray], revision="0123456789abcdef"):
    """A run directory exactly as the shared embedding runner writes it."""
    out = root / f"{name}-cuda-{len(list(root.glob('*'))) if root.exists() else 0}"
    out.mkdir(parents=True)
    table = np.stack(list(rows.values())).astype(np.float32)
    table /= np.linalg.norm(table, axis=1, keepdims=True)
    table.astype("<f2").tofile(out / "vectors.bin")
    recipe = {
        "v": 1,
        "set": "test",
        "model": name,
        "revision": revision,
        "dims": table.shape[1],
        "recipe": out.name,
    }
    (out / "recipe.json").write_text(json.dumps(recipe))
    lines = [json.dumps({"id": k, "row": i}) for i, k in enumerate(rows)]
    (out / "rows.ndjson").write_text(
        "\n".join([*lines, '{"id": "gone", "error": "OSError"}'])
    )


class World:
    """Items in families, a vector each, and a person with a hidden taste."""

    def __init__(
        self,
        path,
        seed=0,
        families=60,
        each=3,
        taste="vector",
        strength=3.0,
        noise=True,
        directions=None,
        apart=0.0,
    ):
        rng = self.rng = np.random.default_rng(seed)
        self.dir, self.strength, self.noise = path, strength, noise
        centre = rng.normal(size=(families, DIMS))
        self.latent = np.repeat(centre, each, 0) + 0.15 * rng.normal(
            size=(families * each, DIMS)
        )
        n = len(self.latent)
        self.numbers = rng.normal(size=(n, 3))
        items = [
            Item(
                id=f"i{k}",
                label=f"Item {k}",
                meta={
                    "family": f"f{k // each}",
                    "features": {
                        f"number {j}": float(self.numbers[k, j]) for j in range(3)
                    },
                    "pool": "discovery" if k % 2 else "library",
                },
            )
            for k in range(n)
        ]
        self.store = Store(path)
        self.store.add_items(items)
        self.directions = np.linalg.qr(rng.normal(size=(DIMS, DIMS)))[0]
        if directions is not None:
            self.directions = directions
        # Another kind of thing sits elsewhere in the space (`apart`).
        rows = {
            content_id(item): self.latent[k] + apart for k, item in enumerate(items)
        }
        rows |= {slug(c): self.directions[j] for j, c in enumerate(CONCEPTS)}
        write_run(path / "derived" / "vectors", "qwen-test", rows)
        (path / "concepts.json").write_text(json.dumps(CONCEPTS))
        self.worth = {
            "vector": self.latent @ self.directions[0],
            "number": self.numbers[:, 0],
            "none": np.zeros(n),
        }[taste] * strength

    def answer(self, left: str, right: str) -> str:
        gap = self.worth[int(left[1:])] - self.worth[int(right[1:])]
        if not self.noise and gap:
            return left if gap > 0 else right
        return left if self.rng.random() < 1 / (1 + np.exp(-gap)) else right

    def sitting(self, count: int, arm=None, seed=0, session="test") -> Study:
        """Answer `count` questions the way a session puts them."""
        study = Study("test", self.dir)
        asker = Asker(study.items, study.families, random.Random(seed))
        strengths = None
        for k in range(count):
            if arm == "random" and k:
                fitted = None  # an even draw does not look at the model
            elif k % 20 == 0:
                fitted = study.fit()
                strengths = fitted.strengths
            else:
                fitted = study.fit(strengths)
            asker.update(fitted, study.data, study.asked())
            asker.probes = study.probes(fitted) if fitted else []
            question = asker.next(arm)
            origin = {k: v for k, v in question.items() if k != "set"} | {
                "session": session
            }
            study.store.record_comparison(
                question["set"], winner=self.answer(*question["set"]), provenance=origin
            )
            study.reload()
        return study


@pytest.fixture(autouse=True)
def no_disk_waits(monkeypatch):
    """Thousands of simulated answers need not survive a power cut."""
    monkeypatch.setattr("os.fsync", lambda _fd: None)


@pytest.fixture()
def world(tmp_path):
    return lambda name="domain", **options: World(tmp_path / name, **options)
