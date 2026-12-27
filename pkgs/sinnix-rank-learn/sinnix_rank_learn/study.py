"""One domain, read and learned from: the same path for every command."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import asdict
from functools import cache, cached_property
from importlib import resources
from pathlib import Path

import numpy as np
from rank_core.store import Store, read_log
from sinnix_lib.ledger import append_jsonl, utc_ts

from . import contrasts, evaluate, explain, hypotheses, images, represent, settings
from .model import (
    Fit,
    alike_columns,
    fit,
    gapped_kernel,
    kernel,
    moderated,
    slopes,
)
from .observed import Choice, changed_since, choices, cite, digest

#: The parts that decide what a report says about the same inputs.
METHOD = (
    "observed",
    "represent",
    "images",
    "model",
    "contrasts",
    "evaluate",
    "explain",
    "hypotheses",
    "study",
)
SEED = 20261227
#: Below this no statement about a preference is made at all.
MIN_CHOICES = 30
#: An input fewer items have than this is left out and reported as missing.
MIN_WITH_INPUT = 10
#: More separate inputs than this would only be told apart by luck.
MOST_RARE = 3
ALONE = "this item alone"
CONTROLS = "controls only"


def _of(part: str, name: str) -> str:
    return f"{name} ({part})" if part else name


@cache
def method() -> str:
    """A hash of the source that computes reports."""
    here = resources.files(__package__)
    text = [here.joinpath(f"{name}.py").read_text() for name in METHOD]
    return hashlib.sha256("\0".join(text).encode()).hexdigest()[:16]


class Study:
    def __init__(self, domain: str, domain_dir: Path):
        self.domain, self.dir = domain, Path(domain_dir)
        self.derived = self.dir / "derived"
        self.settings = settings.load(self.dir)
        self.store = Store(self.dir)
        self.items = self.store.load_items()
        self.ids = list(self.items)
        self.index = {item_id: i for i, item_id in enumerate(self.ids)}
        # Filled in as inputs are read: which run a matrix came from, which
        # items have an input, which input it is, and inputs too few items have.
        self.vector_runs, self.known, self.scarce = {}, {}, {}
        self.input_of: dict[str, str] = {}
        self.reload()

    @cached_property
    def usable(self) -> set[str]:
        """Items that can be shown: all but those set aside, as no longer part
        of the domain, and pictures whose file is gone."""
        return {
            i
            for i, item in self.items.items()
            if not item.meta.get("set_aside")
            and (not item.meta.get("image") or Path(item.meta["image"]).is_file())
        }

    @property
    def answers(self) -> int:
        """Judgments given. A pick among six is one of them, though the model
        reads it as five pairs."""
        return len({c.id for c in self.data})

    def reload(self) -> None:
        self.comparisons = self.store.load_comparisons()
        self.data = choices(self.items, self.comparisons)
        self.__dict__.pop("not_known", None)

    @property
    def noun(self) -> str:
        image = any(item.meta.get("image") for item in self.items.values())
        return self.settings.noun or ("picture" if image else "item")

    @cached_property
    def not_known(self) -> set[str]:
        """Items the person last said they do not know."""
        last = {}
        for c in sorted(self.comparisons, key=lambda c: c.at):
            named = (
                (c.provenance or {}).get("unknown", []) if c.kind == "unknown" else []
            )
            for item in c.set:
                if c.kind in ("skip", "remark"):
                    continue
                if c.kind != "unknown" or item in named:
                    last[item] = c.kind
        return {i for i, kind in last.items() if kind == "unknown" and i in self.items}

    # What is known about the items; none of it depends on the choices.
    @cached_property
    def vectors(self) -> dict[str, np.ndarray]:
        """One matrix per embedding model and input; `known` has its mask."""
        inputs = sorted(
            {p for i in self.items.values() for p in represent.fragments(i)}
        )
        found = {}
        for model, run in represent.load_vectors(self.derived / "vectors").items():
            for part in inputs:
                rows = represent.item_matrix(self.items, run, part)
                name = f"{part} by {model}" if part else model
                if rows is None:
                    continue
                # An unnamed input is the item itself, so it must be complete.
                if rows[1].sum() < (MIN_WITH_INPUT if part else len(self.ids)):
                    self.scarce[name] = int(rows[1].sum())
                    continue
                found[name], self.known[name] = rows
                self.vector_runs[name], self.input_of[name] = run, part
        return found

    @cached_property
    def pictures(self) -> dict[str, dict]:
        """Measured picture features by content, computed once per file."""
        cache = self.derived / f"{images.FEATURE_RECIPE}.jsonl"
        known = {}
        if cache.exists():
            rows = (json.loads(line) for line in cache.read_text().splitlines())
            known = {row["sha256"]: row["features"] for row in rows}
        for item in self.items.values():
            image, name = item.meta.get("image"), represent.content_id(item)
            if image and name not in known and Path(image).is_file():
                known[name] = images.measure(image)
                append_jsonl(cache, {"sha256": name, "features": known[name]})
        return known

    @cached_property
    def features(self) -> tuple[list[str], np.ndarray]:
        return represent.feature_table(
            self.items, self.pictures, leave_out=self.settings.controls
        )

    @cached_property
    def controls(self) -> dict[str, np.ndarray]:
        """One kernel per control the items state."""
        found = {}
        for key in self.settings.controls:
            if rows := represent.control_rows(self.items, key):
                self.known[f"control: {key}"] = rows[1]
                found[f"control: {key}"] = kernel(*rows)
        return found

    @cached_property
    def phrases(self) -> list[str]:
        """Everything asked of the vectors: single phrases and matched pairs."""
        return list(
            dict.fromkeys(
                represent.concept_phrases(self.dir, self.items)
                + contrasts.phrases(self.contrasts)
            )
        )

    @cached_property
    def contrasts(self) -> list[contrasts.Contrast]:
        return contrasts.load(self.dir, self.items)

    def _asked_of(self) -> dict[str, list[str]]:
        """For every input the vectors that also have the phrases."""
        found: dict[str, list[str]] = {}
        for name in self.vector_names:
            rows = self.vector_runs[name].rows
            if any(represent.slug(p) in rows for p in self.phrases):
                found.setdefault(self.input_of[name], []).append(name)
        return found

    @cached_property
    def prompts(self) -> tuple[list[str], np.ndarray, dict[str, dict]]:
        """The contrasts of every input, and how each of them was checked."""
        names, table = self.features
        measured = {name: table[:, k] for k, name in enumerate(names)}
        said, columns, checks = [], [], {}
        for part, vectors in self._asked_of().items():
            readings = {
                self.vector_runs[name].name: contrasts.read(
                    contrasts.asked_of(self.contrasts, part),
                    self.vectors[name],
                    self.known[name],
                    self.vector_runs[name],
                    measured,
                    SEED,
                    tries=len(vectors),
                )
                for name in vectors
            }
            found, values, checked = contrasts.best(readings)
            said += [_of(part, n) for n in found]
            columns += values
            checks |= {_of(part, n): c for n, c in checked.items()}
        table = np.stack(columns, 1) if columns else np.zeros((len(self.ids), 0))
        return said, table, checks

    @cached_property
    def concepts(self) -> tuple[list[str], np.ndarray]:
        phrases = represent.concept_phrases(self.dir, self.items)
        said, columns = [], [np.zeros((len(self.ids), 0))]
        for part, (name, *_) in self._asked_of().items():
            found, values = represent.concept_table(
                phrases, self.vectors[name], self.known[name], self.vector_runs[name]
            )
            said += [_of(part, n) for n in found]
            columns.append(values)
        return said, np.hstack(columns)

    @cached_property
    def properties(self) -> tuple[list[str], np.ndarray]:
        """Everything with a name: measured features and labels, contrasts and
        concepts. NaN where an item has no value."""
        (a, x), (b, y, _), (c, z) = self.features, self.prompts, self.concepts
        return a + b + c, np.hstack([x, y, z])

    @property
    def vector_names(self) -> list[str]:
        """Freely licensed models first, then by name."""
        return sorted(self.vectors, key=lambda name: ("qwen" not in name, name))

    @property
    def complete(self) -> list[str]:
        """Vectors every item has, usable to compare any two items."""
        return [n for n in self.vector_names if self.known[n].all()]

    @cached_property
    def groupings(self) -> dict[str, dict[str, str]]:
        names = self.complete
        close = names and self.settings.near_copies
        matrix = self.vectors[names[0]] if close else None
        return {
            by: represent.families(self.items, matrix, by=by)
            for by in self.settings.hold_out
        }

    @property
    def families(self) -> dict[str, str]:
        return next(iter(self.groupings.values()))

    @cached_property
    def kernels(self) -> dict[str, np.ndarray]:
        """Every input by itself, the controls first."""
        parts = {}
        if self.settings.separate:
            facts = represent.feature_table(
                self.items, {}, leave_out=self.settings.controls
            )
            look = represent.feature_table(self.items, self.pictures, given=False)
            sources = {"features": facts, "measured picture": look}
            for name, (names, table) in sources.items():
                for part, columns in self._inputs_in(name, names, table).items():
                    known = ~np.isnan(table[:, columns]).all(1)
                    if known.sum() < MIN_WITH_INPUT:
                        self.scarce[part] = int(known.sum())
                        continue
                    self.known[part] = known
                    parts[part] = gapped_kernel(table[:, columns])
        elif self.features[0]:
            parts["features"] = gapped_kernel(self.features[1])
        parts = self.controls | parts
        for name in self.vector_names:
            parts[name] = kernel(self.vectors[name], self.known[name])
        return parts

    def _inputs_in(self, name, names, table) -> dict[str, np.ndarray]:
        """Columns that fewer than half of the items have, such as what was
        measured in the few files at hand, are an input of their own."""
        rare = (~np.isnan(table)).mean(0) < 0.5
        groups = [np.flatnonzero(rare)[ks] for ks, _ in alike_columns(table[:, rare])]
        groups.sort(key=len, reverse=True)
        out = {}
        for columns in groups[:MOST_RARE]:
            said = [names[k] for k in columns]
            more = f" and {len(said) - 2} more" if len(said) > 2 else ""
            out[", ".join(said[:2]) + more] = columns
        apart = set(np.concatenate([*out.values()])) if out else set()
        rest = np.array([k for k in range(len(names)) if k not in apart], int)
        return ({name: rest} if len(rest) else {}) | out

    def has(self, source: str) -> np.ndarray:
        """Which items have this input."""
        _ = self.kernels
        return self.known.get(source, np.ones(len(self.ids), bool))

    # Fits.
    @cached_property
    def _own(self) -> np.ndarray:
        return 0.5 * np.eye(len(self.ids))

    @cached_property
    def either(self) -> list[list[str]]:
        """The vector models of each input, of which one is used at a time."""
        groups: dict[str, list[str]] = {}
        for name in self.vector_names:
            groups.setdefault(self.input_of[name], []).append(name)
        return list(groups.values())

    def parts(self, names) -> dict[str, np.ndarray]:
        return {k: self._own if k == ALONE else self.kernels[k] for k in names}

    def fit(self, strengths: dict[str, float] | None = None) -> Fit:
        """The model used for asking and recommending: all sources together.

        Of several vector models each input uses the one that explains the
        choices best, since one may be good at sounds and another at pictures.
        Without choices it is the preferred one, and every source gets the
        same strength.
        """
        parts = self.parts(strengths or [*self.kernels, ALONE])
        return fit(self.ids, parts, self.data, strengths, self.either)

    # Reports.
    def recipe(self) -> dict:
        _ = self.vectors
        return {
            "code": f"rank-learn:{method()}",
            "seed": SEED,
            "features": images.FEATURE_RECIPE if self.pictures else "given",
            "asked": digest([json.dumps(self._asked())])[:16],
            "vectors": sorted(
                {
                    f"{name}:{r['recipe']}"
                    for name in self.vectors
                    for r in self.vector_runs[name].recipes
                }
            ),
        }

    def _asked(self) -> list:
        """What the domain states that changes a report on the same choices."""
        s = self.settings
        return [
            represent.concept_phrases(self.dir, self.items),
            [asdict(c) for c in self.contrasts],
            [s.controls, s.hold_out, s.near_copies, s.separate],
        ]

    def inputs(self) -> dict:
        def named(ids):
            return {"count": len(ids), "sha256": digest(ids), "ids": sorted(ids)}

        names, table = self.features
        measured = [
            names,
            *(
                [i, *row]
                for i, row in zip(self.ids, table.round(6).tolist(), strict=True)
            ),
        ]
        used = {c.id for c in self.data}
        rest = [c for c in self.comparisons if c.id not in used]
        return {
            "choices": named(used),
            "skips": named({c.id for c in rest if c.kind == "skip"}),
            # Wanting neither, remarks, items not known, and answers about
            # items that are not registered: counted, but not learned from.
            "others": named({c.id for c in rest if c.kind != "skip"}),
            "items": {
                "count": len(self.ids),
                "sha256": digest(map(cite, self.items.values())),
                # A corrected feature is a changed input too.
                "features_sha256": digest(map(json.dumps, measured)),
            },
        }

    @cached_property
    def cited(self) -> dict[str, str]:
        """The item id behind each name used in records and reports."""
        found: dict[str, str] = {}
        for item_id, item in self.items.items():
            found.setdefault(cite(item), item_id)
        return found

    def _cite_cases(self, node):
        """The same report with items named as in the exported records."""
        if isinstance(node, list):
            return [self._cite_cases(x) for x in node]
        if isinstance(node, dict):
            return {
                k: cite(self.items[v])
                if k in ("picked", "over")
                else self._cite_cases(v)
                for k, v in node.items()
            }
        return node

    def observed(self) -> dict:
        return {
            "kind": "observed",
            "choices": self.answers,
            "skipped": sum(c.kind == "skip" for c in self.comparisons),
            "neither": sum(c.kind == "neither" for c in self.comparisons),
            "said": sum(bool(c.said) for c in self.comparisons),
            # Different wordings may be different questions. An answer that
            # does not say how it was asked is not counted here.
            "questions": sorted(
                {q for c in self.comparisons if (q := c.provenance.get("question"))}
            ),
            "changed_since": changed_since(self.items, self.comparisons),
            "not_known": len(self.not_known),
            "sessions": len({c.session for c in self.data if c.session}),
            "items_seen": len({i for c in self.data for i in (c.left, c.right)}),
            "by_reason": dict(Counter({c.id: c.arm for c in self.data}.values())),
        } | evaluate.reliability(self.data)

    def report(self) -> dict:
        report = {
            "v": 1,
            "domain": self.domain,
            "made_at": utc_ts(),
            "recipe": self.recipe(),
            "inputs": self.inputs(),
            "observed": self.observed(),
            "computed": self._cite_cases(self.computed()),
            "hypotheses": self.tests(),
        }
        name = digest(
            [json.dumps(report[k], sort_keys=True) for k in ("recipe", "inputs")]
        )
        return {"run": name[:16]} | report

    def computed(self) -> dict:
        n, families = self.answers, len(set(self.families.values()))
        if n < MIN_CHOICES:
            return {
                "kind": "computed",
                "status": "too few choices",
                "have": n,
                "need": MIN_CHOICES,
            }
        if families < evaluate.MIN_FAMILIES:
            return {
                "kind": "computed",
                "status": "too few families to hold any out",
                "have": families,
                "need": evaluate.MIN_FAMILIES,
            } | self._explanations(None)
        random_arm = np.array([c.arm in ("random", "repeat") for c in self.data])
        repeats_of_random = {c.id for c in self.data if c.arm == "random"}
        random_arm &= np.array(
            [c.arm == "random" or c.repeat_of in repeats_of_random for c in self.data]
        )
        # Every input is tried beside the controls, and must beat them alone.
        sets = {
            name: self.controls | {name: part}
            for name, part in self.kernels.items()
            if name not in self.controls
        }
        if self.controls:
            sets[CONTROLS] = dict(self.controls)
        vectors = self.vector_names
        used = [k for k in self.fit().strengths if k != ALONE]
        if len(used) > 1:
            sets["everything"] = dict(self.kernels)
        if len(used) > 1 and self.settings.separate:
            for name in used:
                gone = next((g for g in self.either if name in g), [name])
                rest = {k: v for k, v in self.kernels.items() if k not in gone}
                sets[f"all but {name}"] = rest
        chances, models = self._scored(sets, self.families, random_arm)
        out = {
            "kind": "computed",
            "status": "evaluated",
            "held_out": next(iter(self.groupings)),
            "families": families,
            "models": models,
        }
        only = lambda name: np.where(random_arm, chances[name], np.nan)  # noqa: E731
        if self.controls:
            out["controls"] = list(self.settings.controls)
            for name in chances:
                if name != CONTROLS and not name.startswith("all but "):
                    row = evaluate.compare(only(name), only(CONTROLS), self.data)
                    models[name]["over_controls"] = row
        if vectors and "features" in chances:
            out["vectors_against_features"] = {
                name: evaluate.compare(only(name), only("features"), self.data)
                for name in vectors
            }
        if "everything" in sets and self.settings.separate:
            out["inputs"] = self._inputs(used, only)
        for by, groups in list(self.groupings.items())[1:]:
            wanted = {k: sets[k] for k in ("everything", "features") if k in sets}
            count = len(set(groups.values()))
            out.setdefault("also_held_out", {})[by] = {"groups": count} | (
                {"models": self._scored(wanted, groups, random_arm)[1]}
                if count >= evaluate.MIN_FAMILIES
                else {"status": "too few groups"}
            )
        out["known_items"] = self._known(sets.get("everything"), random_arm)
        tried = [k for k in chances if k != CONTROLS] or [CONTROLS]
        best = max(
            tried, key=lambda k: models[k]["all_questions"].get("bits_saved", -9)
        )
        strengths = fit(self.ids, sets[best], self.data, None, self.either).strengths
        out["learning_curve"] = {
            "model": best,
            "points": evaluate.learning_curve(
                self.ids,
                sets[best],
                self.data,
                self.families,
                strengths,
                random_arm,
                SEED,
            ),
        }
        return out | self._explanations(chances[best])

    def _scored(self, sets, groups, random_arm) -> tuple[dict, dict]:
        chances, models = {}, {}
        for name, parts in sets.items():
            chance = evaluate.unseen_predictions(
                self.ids, parts, self.data, groups, either=self.either
            )
            chances[name] = chance
            unbiased = evaluate.score(np.where(random_arm, chance, np.nan), self.data)
            models[name] = {
                "random_questions": unbiased,
                "all_questions": evaluate.score(chance, self.data),
                "verdict": evaluate.verdict(unbiased),
            }
        return chances, models

    def _inputs(self, used: list[str], only) -> dict:
        """What each input adds, on choices where both items have it."""
        out = {}
        for name in used:
            has = self.has(name)
            both = np.array(
                [
                    has[self.index[c.left]] and has[self.index[c.right]]
                    for c in self.data
                ]
            )
            full = np.where(both, only("everything"), np.nan)
            out[name] = {
                "items_with_it": int(has.sum()),
                "choices_with_it": int(both.sum()),
                "adds": evaluate.compare(full, only(f"all but {name}"), self.data),
            }
        for name, count in self.scarce.items():
            out[name] = {"items_with_it": count, "choices_with_it": 0, "adds": None}
        return out

    def _known(self, whole: dict | None, random_arm) -> dict:
        """How well known items can be placed, by themselves and with help
        from what they share. New items have only the shared part."""
        shared = whole or self.kernels
        sets = {
            "item_alone": {ALONE: self._own},
            "with_shared": shared | {ALONE: self._own},
        }
        return {
            name: evaluate.score(
                np.where(
                    random_arm,
                    evaluate.known_predictions(
                        self.ids, parts, self.data, either=self.either
                    ),
                    np.nan,
                ),
                self.data,
            )
            for name, parts in sets.items()
        }

    def split(self, model: Fit) -> dict[str, np.ndarray]:
        """Each item's worth by where it comes from.

        What a kernel says about an item that lacks that input is about the
        item alone, so it is counted there.
        """
        out = {k: v.copy() for k, v in model.parts.items()}
        own = out.setdefault(ALONE, np.zeros(len(self.ids)))
        for name in list(out):
            if name != ALONE:
                missing = ~self.has(name)
                own[missing] += out[name][missing]
                out[name][missing] = 0
        return out

    def _explanations(self, chance: np.ndarray | None) -> dict:
        names, table = self.properties
        found = explain.stable_properties(
            names, table, self.index, self.data, seed=SEED
        )
        solid = explain.beyond_chance(names, table, self.index, self.data, seed=SEED)
        # Beside the controls and every item's own worth.
        beside = self.controls | {ALONE: self._own}
        columns = table[:, [names.index(row["property"]) for row in found]]
        steps = slopes(
            self.ids,
            beside,
            fit(self.ids, beside, self.data).strengths,
            self.data,
            columns,
        )
        for row, (step, spread) in zip(found, steps, strict=True):
            row["counted"] = explain.evidence_for(
                row["property"],
                names,
                table,
                self.index,
                self.data,
                np.sign(row["weight"]),
            )
            low, high = step - 1.96 * spread, step + 1.96 * spread
            row["worth_per_step"] = round(step, 3)
            row["worth_per_step_interval"] = [round(low, 3), round(high, 3)]
            # Claimed only if better than the luckiest of all properties, and
            # not explained by a few liked items or by a control. A weaker
            # pattern may still be put forward as a guess to test.
            sign = int(np.sign(row["weight"]))
            apart = (low if sign > 0 else -high) > 0
            row["clear"] = solid.get(row["property"]) == sign and apart
            row["suggestive"] = row["counted"]["share_interval"][0] > 0.5
        out = {"properties": found, "prompts": self.prompts[2]}
        if chance is not None:
            blocks = {i: evaluate.block_of(f) for i, f in self.families.items()}
            sparse, held_out = explain.on_unseen(
                names, table, self.index, self.data, blocks
            )
            for row in found:
                row["on_unseen"] = held_out.get(row["property"])
            out["properties_alone"] = evaluate.score(sparse, self.data)
            out["missed"] = explain.missed(
                names,
                table,
                self.index,
                self.data,
                chance,
                {r["property"] for r in found},
                SEED,
            )
        return out

    # Hypotheses.
    def level(self, prop: str) -> np.ndarray | None:
        names, table = self.properties
        return table[:, names.index(prop)] if prop in names else None

    def tests(self) -> list[dict]:
        return [
            hypotheses.test(row, self.level(row["property"]), self.index, self.data)
            for row in hypotheses.load(self.dir)
        ]

    def probes(self, model: Fit) -> list[dict]:
        """What the question chooser needs for each hypothesis under test."""
        out = []
        for row in self.tests():
            level = self.level(row["property"])
            if row["retired"] or row["status"] != "being tested" or level is None:
                continue
            flat = np.nan_to_num(level)
            slope = float(flat @ model.mean) / max(float(flat @ flat), 1e-9)
            out.append(
                {
                    "id": row["id"],
                    "level": level,
                    "rest": model.mean - slope * flat,
                    "remaining": row["planned"] - row["answers"],
                }
            )
        return out

    def propose(self, report: dict) -> list[dict]:
        """State the report's explanations as hypotheses, a few at a time."""
        rows = hypotheses.load(self.dir)
        open_now = sum(not row["retired"] for row in rows)
        stated = {(row["property"], row["direction"]) for row in rows}
        computed = report["computed"]
        ideas = [
            (r["property"], int(np.sign(r["weight"])), "recurring property")
            for r in computed.get("properties", [])
            if r["clear"] or r["suggestive"]
        ]
        ideas += [
            (r["property"], r["direction"], "what the model missed")
            for r in computed.get("missed", {}).get("properties", [])
        ]
        out = []
        for prop, direction, source in ideas:
            if open_now + len(out) >= hypotheses.MOST_OPEN:
                break
            if direction and (prop, direction) not in stated:
                out.append(
                    hypotheses.state(
                        self.dir, prop, direction, self.data, source, noun=self.noun
                    )
                )
        return out

    # Derived runs on disk.
    def save(self, report: dict) -> Path:
        path = self.derived / "runs" / report["run"] / "report.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(".part")
        partial.write_text(json.dumps(report, indent=1, ensure_ascii=False))
        partial.replace(path)
        return path

    def runs(self) -> list[dict]:
        found = [
            json.loads(p.read_text()) for p in self.derived.glob("runs/*/report.json")
        ]
        return sorted(found, key=lambda r: r["made_at"])

    def standing(self, report: dict) -> dict:
        """Whether a saved report still speaks about the choices as they are."""
        log = read_log(self.store.comparisons_path)
        live = {r["id"] for r in log.live}
        then, now = report["inputs"], self.inputs()

        def ids(inputs):
            kinds = ("choices", "skips", "others")
            return {i for kind in kinds for i in inputs.get(kind, {}).get("ids", [])}

        gone = ids(then) - live
        items = then["items"] != now["items"]
        recipe = report["recipe"] != self.recipe()
        # New and restored answers leave the report true but incomplete.
        newer = ids(now) - ids(then)
        stale = bool(gone) or items or recipe
        return {
            "state": "stale" if stale else "behind" if newer else "current",
            "stale": stale,
            "undone_choices_used": len(gone),
            "items_changed": items,
            "recipe_changed": recipe,
            "newer_choices": len(newer),
        }

    # Recommendations.
    def discover(
        self, model: Fit, count: int = 12, pool: str | None = "discovery"
    ) -> dict:
        """Items in groups that answer different wishes, unjudged ones mostly."""
        seen = {i for c in self.data for i in (c.left, c.right)}
        skipped = {i for c in self.comparisons if c.kind == "skip" for i in c.set}
        free = [
            i
            for i in self.ids
            if i not in seen
            and i in self.usable
            and i not in self.not_known
            and (pool is None or self.items[i].meta.get("pool") == pool)
        ]
        free.sort(key=lambda i: i in skipped)
        spread = np.sqrt(np.maximum(np.diag(model.covariance), 0))
        typical = float(model.mean.mean())
        known = [i for i in self.ids if i in seen and i in self.usable]
        worth = {i: float(model.mean[self.index[i]]) for i in free + known}
        unsure = {i: float(spread[self.index[i]]) for i in free + known}
        names = self.complete
        near = self.kernels[names[0]] if names else self.kernels.get("features")
        taken: set[str] = set()

        def pick(score, n):
            """The best first, at most one per family, avoiding look-alikes."""
            chosen: list[str] = []
            left = dict(score)
            while left and len(chosen) < n:
                best = max(left, key=left.get)
                del left[best]
                if best in taken or self.families[best] in {
                    self.families[c] for c in chosen
                }:
                    continue
                chosen.append(best)
                taken.add(best)
                if near is not None:
                    row = near[self.index[best]]
                    for other in left:
                        left[other] -= 0.5 * max(0.0, float(row[self.index[other]]))
            return chosen

        def closest(item):
            return max(
                (float(near[self.index[item], self.index[s]]) for s in seen),
                default=0.0,
            )

        def card(item):
            row = self.items[item]
            return {
                "id": item,
                "label": row.label,
                "chance_against_typical": round(
                    float(moderated(worth[item] - typical, unsure[item] ** 2)), 2
                ),
                "uncertainty": round(unsure[item], 2),
            } | {
                k: row.meta[k]
                for k in ("found_by", "creator", "licence", "page", "image")
                if k in row.meta
            }

        enough = self.answers >= MIN_CHOICES
        third = max(1, count // 3)
        wide = (
            {i: -closest(i) for i in free}
            if near is not None
            else dict.fromkeys(free, 0.0)
        )
        hopeful = {i: worth[i] + 2 * unsure[i] for i in free}
        # Before there is anything personal to say, only show variety.
        groups = {
            "likely": [
                card(i) for i in pick({i: worth[i] for i in free}, count - 2 * third)
            ]
            if enough
            else [],
            "unsure": [card(i) for i in pick(hopeful, third)] if enough else [],
            "different": [card(i) for i in pick(wide, third if enough else count)],
            # Judged often enough to be sure of, not merely lucky once.
            "favourites": [
                card(i) for i in pick({i: worth[i] - unsure[i] for i in known}, third)
            ]
            if enough
            else [],
        }
        return {
            "kind": "computed",
            "personal": enough,
            "choices": self.answers,
            "unjudged": len(free),
            "groups": groups,
        }

    def asked(self) -> set[frozenset[str]]:
        return {frozenset(c.set) for c in self.comparisons}


def fresh(data: list[Choice], before: int) -> bool:
    """Whether kernel strengths deserve another look after this many answers."""
    return (
        before == 0 or len(data) >= before + max(10, before // 5) or len(data) < before
    )
