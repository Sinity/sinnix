"""Sources and resumable comparison sessions for the desktop ranker."""

from __future__ import annotations

import fcntl
import hashlib
import json
import mimetypes
import os
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from rank_core import (
    Comparison,
    Store,
    append_log,
    build_selector,
    fit,
    read_log,
)
from rank_core import (
    Item as RankItem,
)
from rank_core.fit import FitResult, ItemFit
from rank_core.store import domain_path
from sinnix_lib.atomic import atomic_publish


def digest(value):
    return hashlib.sha256(os.fsencode(value)).hexdigest()


def rank_root():
    return Path(os.environ.get("SINNIX_RANK_ROOT", "/realm/activity/shared/ranking"))


def session_root():
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return Path(
        os.environ.get("SINNIX_RANK_DESKTOP_STATE", state / "sinnix-rank-desktop")
    )


def largest_first(item):
    # Stash IDs are decimal. Other sources use arbitrary stable IDs.
    return (
        (-item.size, 0, int(item.id))
        if item.id.isdecimal()
        else (-item.size, 1, item.id)
    )


def media_kind(path):
    if path:
        mime = mimetypes.guess_type(path)[0] or ""
        if mime.startswith(("image/", "video/")):
            return mime.split("/", 1)[0]
        if Path(path).suffix.lower() in {".mkv", ".mov", ".m4v", ".m2ts", ".ts"}:
            return "video"
    return "text"


@dataclass(frozen=True)
class Item:
    id: str
    label: str
    path: str | None = None
    size: int = 0
    kind: str = "text"
    description: str = ""
    image: str | None = None
    projection_kind: str = "unknown"
    projection: dict = field(default_factory=dict)
    scene_id: str | None = None
    scene_url: str | None = None
    play_count: int = 0
    duration: float | None = None
    versions: tuple[dict, ...] = ()
    identity: dict = field(default_factory=dict, repr=False)


def comparison_title(collection, pair):
    parts = ["Compare"]
    if collection:
        parts.append(" ".join(collection.split()))
    if any(pair):
        for side, item in zip(("L", "R"), pair, strict=False):
            if item is None:
                parts.append(f"{side} empty")
                continue
            label = " ".join(item.label.split())
            if len(label) > 60:
                label = label[:24] + "…" + label[-35:]
            identity = f" #{item.id}" if item.scene_id is not None else ""
            parts.append(f"{side}{identity} {label}")
    return " · ".join(parts)


class DomainSource:
    order = "informative"
    can_delete = False
    can_scope = False
    scope = "all"

    def __init__(self, domain):
        self.store = Store(domain_path(rank_root(), domain))
        self.key = str(self.store.domain_dir)
        self.title = domain

    def load(self, _scope):
        items = []
        for entry in self.store.load_items().values():
            meta = entry.meta
            image = meta.get("image")
            path = meta.get("path") or meta.get("video") or image
            size = meta.get("size")
            if size is None and path:
                try:
                    size = Path(path).stat().st_size
                except OSError:
                    pass
            items.append(
                Item(
                    entry.id,
                    entry.label,
                    path=path,
                    size=int(size or 0),
                    kind=media_kind(path),
                    description=str(meta.get("description") or ""),
                    image=image,
                    duration=meta.get("duration"),
                )
            )
        return items, None

    def comparisons(self):
        return self.store.load_comparisons()

    def record(self, pair, winner, operation_id):
        if operation_id not in read_log(self.store.comparisons_path).seen_ids:
            append_log(
                self.store.comparisons_path,
                {
                    "id": operation_id,
                    "kind": "pair",
                    "set": [item.id for item in pair],
                    "winner": winner,
                    "context": "desktop",
                },
            )
        return True

    def undo(self, operation_id):
        self.store.undo(operation_id)


class LocalSource(DomainSource):
    order = "largest"

    def __init__(self, paths):
        self.paths = tuple(sorted({Path(path).resolve() for path in paths}))
        if not self.paths:
            raise ValueError("Select at least one file or directory.")
        key = digest("\0".join(map(str, self.paths)))
        super().__init__(f"local/{key}")
        self.title = self.paths[0].name or str(self.paths[0])
        if len(self.paths) > 1:
            self.title = f"{self.title} and {len(self.paths) - 1} more"

    def load(self, _scope):
        items = {}
        for source in self.paths:
            if not source.exists():
                raise FileNotFoundError(source)
            for path in source.rglob("*") if source.is_dir() else [source]:
                if media_kind(str(path)) == "text" and source.is_dir():
                    continue
                if not path.is_file():
                    continue
                resolved = path.resolve()
                file = resolved.stat()
                identity = f"{resolved}\0{file.st_dev}:{file.st_ino}:{file.st_size}:{file.st_mtime_ns}"
                item = Item(
                    digest(identity),
                    resolved.name,
                    path=str(resolved),
                    size=file.st_size,
                    kind=media_kind(str(resolved)),
                    description=str(resolved.parent),
                )
                items[item.id] = item
        registered = self.store.load_items()
        self.store.add_items(
            [
                RankItem(
                    item.id,
                    item.label,
                    {
                        "path": item.path,
                        "size": item.size,
                        "description": item.description,
                    },
                )
                for item in items.values()
                if item.id not in registered
            ]
        )
        return list(items.values()), None


class StashSource:
    title = "Stashbox"
    order = "largest"
    can_delete = True
    can_scope = True

    def __init__(self, executable, scope=None):
        self.command = (
            [os.fspath(executable)]
            if isinstance(executable, (str, os.PathLike))
            else list(executable)
        )
        self.requested_scope = scope
        self.scope = scope or "vr"
        self.key = json.dumps(["stash", os.path.realpath(self.command[-1])])
        self.rows = []
        self.scene_aliases = {}
        self.last_prediction = None
        self.prediction_task = None
        self.prediction_pair = None
        self.files = {}
        self.tags = {}
        self.facets = {}
        self.passes = None

    def call(self, op, **fields):
        result = subprocess.run(
            self.command,
            input=json.dumps({"op": op, **fields}) + "\n",
            text=True,
            capture_output=True,
            timeout=90,
        )
        try:
            response = json.loads(result.stdout)
        except ValueError:
            raise RuntimeError(
                "Stashbox adapter returned an invalid response."
            ) from None
        if result.returncode or response.get("error"):
            raise RuntimeError(
                response.get("error") or "Stashbox adapter returned an error."
            )
        return response

    def reconcile(self, scenes=None):
        data = self.call("roster", scenes=scenes)
        if "scene_aliases" in data:
            self.scene_aliases = data["scene_aliases"]
        if scenes is None:
            self.tags = {}
            self.facets = {}
            self.files = {}
            self.rows = data["comparisons"]
            self.passes = data["passes"]
        else:
            self.files = {
                key: item
                for key, item in self.files.items()
                if item.scene_id not in scenes
            }
            for scene in scenes:
                self.tags.pop(scene, None)
                self.facets.pop(scene, None)
        for group in data["groups"]:
            scene = str(group["id"])
            tags = group.get("tags", [])
            self.tags[scene] = tags
            self.facets[scene] = group.get(
                "facets",
                {f"tag:{tag['id']}": tag["name"] for tag in tags}
                if tags
                else {"untagged": "No tags"},
            )
            versions = tuple(group["files"])
            for row in versions:
                key = str(row["id"])
                self.files[key] = Item(
                    id=key,
                    label=row["basename"],
                    path=row["path"],
                    kind="video",
                    size=int(row["size"]),
                    projection_kind=row["kind"],
                    scene_id=scene,
                    scene_url=f"{data['origin']}/scenes/{scene}",
                    play_count=group["play_count"] or 0,
                    duration=row.get("duration"),
                    versions=versions,
                    identity=row,
                    projection=row.get("projection_settings")
                    or {"projection": row["projection"]},
                )

    def load(self, scope, collection=""):
        if self.passes is None:
            self.reconcile()
        by_scene = {}
        for item in self.files.values():
            facets = self.facets.get(item.scene_id, {})
            if collection and any(part not in facets for part in collection.split("+")):
                continue
            if (
                scope == "all"
                or (
                    item.projection_kind == scope
                    and item.identity.get("projection") != "unknown"
                )
                or (scope == "unknown" and item.identity.get("projection") == "unknown")
            ):
                prior = by_scene.get(item.scene_id)
                key = (not item.identity.get("primary"), largest_first(item))
                if prior is None or key < (
                    not prior.identity.get("primary"),
                    largest_first(prior),
                ):
                    by_scene[item.scene_id] = item
        return list(by_scene.values()), None if collection else self.passes.get(scope)

    def collections(self, scope):
        rows = {}
        untagged = 0
        items, _ = self.load(scope)
        for item in items:
            tags = self.tags.get(item.scene_id, [])
            untagged += not tags
            for tag in tags:
                key = f"tag:{tag['id']}"
                entry = rows.setdefault(
                    key,
                    {
                        "id": key,
                        "label": tag["name"],
                        "count": 0,
                        "aliases": tag.get("aliases", []),
                    },
                )
                entry["count"] += 1
        return [
            {"id": "", "label": "All tags", "count": len(items), "aliases": []},
            {"id": "untagged", "label": "No tags", "count": untagged, "aliases": []},
            *sorted(
                rows.values(), key=lambda row: (row["label"].casefold(), row["id"])
            ),
        ]

    def saved_views(self, request=None):
        rows = self.call("views", request=request)["views"]
        return [view for view in rows if view["kind"] in ("video", "vr")]

    def scene(self, scene_id):
        seen = set()
        while scene_id in self.scene_aliases and scene_id not in seen:
            seen.add(scene_id)
            scene_id = self.scene_aliases[scene_id]
        return scene_id

    def selection_evidence(self, items, scope):
        if scope not in ("flat", "vr"):
            return [], FitResult({})
        by_scene = {item.scene_id: item.id for item in items.values()}

        def file(scene_id):
            return by_scene.get(self.scene(str(scene_id)))

        comparisons = []
        for row in self.rows:
            if row.get("ranking_domain") != scope:
                continue
            if row.get("kind") == "set-bottom":
                members = list(
                    dict.fromkeys(
                        self.scene(str(scene_id)) for scene_id in row.get("set", ())
                    )
                )
                loser = self.scene(str(row.get("loser")))
                if loser in members and len(members) > 1 and (low := file(loser)):
                    weight = 1 / (len(members) - 1)
                    for member in members:
                        if member != loser and (high := file(member)) and high != low:
                            comparisons.append(
                                Comparison(
                                    f"{row['id']}:{member}",
                                    row.get("at", ""),
                                    "pair",
                                    [high, low],
                                    high,
                                    weight,
                                )
                            )
                continue
            if row.get("kind") == "user4" and row.get("set"):
                members = list(dict.fromkeys(file(scene_id) for scene_id in row["set"]))
                members = [member for member in members if member is not None]
                winner = file(row.get("winner"))
                kind = "choice_set"
                if len(members) < 2 or winner not in members:
                    continue
            else:
                left, right = file(row.get("a")), file(row.get("b"))
                outcome = row.get("outcome")
                if not left or not right or left == right or outcome not in (1, 0, 0.5):
                    continue
                winner = {1: left, 0: right, 0.5: None}[outcome]
                members, kind = [left, right], "pair"
            comparisons.append(
                Comparison(str(row["id"]), row.get("at", ""), kind, members, winner)
            )
        records = {}
        for row in self.results(scope)["leaderboard"]:
            if key := by_scene.get(row["id"]):
                records[key] = ItemFit(
                    key, row["theta"], row["se"], row["userMatches"], row["component"]
                )
        return comparisons, FitResult(records)

    def results(self, scope, collection=""):
        return self.call("results", scope=scope, filter=collection)

    def prepare_prediction(self, pair, executor):
        if not all(pair) or pair[0].scene_id == pair[1].scene_id:
            return
        key = (pair[0].id, pair[1].id, self.rows[-1]["id"] if self.rows else None)
        if key == self.prediction_pair:
            return
        if self.prediction_task:
            self.prediction_task.cancel()
        self.prediction_pair = key
        self.prediction_task = executor.submit(
            self.call, "predict", left=key[0], right=key[1]
        )

    def record(self, pair, winner, operation_id):
        left, right = pair
        if left.scene_id == right.scene_id:
            return False
        prediction = None
        if self.prediction_task and self.prediction_pair[:2] == (left.id, right.id):
            try:
                prediction = self.prediction_task.result()
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
        self.last_prediction = None
        response = self.call(
            "record",
            left=left.id,
            right=right.id,
            winner=winner,
            id=operation_id,
            prediction=prediction,
        )
        if not response.get("recorded"):
            return False
        if "comparisons" in response:
            self.rows = response["comparisons"]
            self.last_prediction = next(
                (row for row in self.rows if row["id"] == operation_id),
                None,
            )
        else:
            outcome = "tie" if winner is None else "a" if winner == left.id else "b"
            self.rows.append(
                {
                    "id": operation_id,
                    "a": left.scene_id,
                    "b": right.scene_id,
                    "outcome": outcome,
                }
            )
        return True

    def undo(self, operation_id):
        response = self.call("undo", id=operation_id)
        self.rows = response.get(
            "comparisons", [row for row in self.rows if row["id"] != operation_id]
        )

    def delete(self, files):
        fields = ("id", "scene_id", "path", "size", "mod_time")
        return self.call(
            "delete",
            files=[{key: file[key] for key in fields} for file in files],
            id=str(uuid.uuid4()),
        )["files"]


class Session:
    """One current pair per source, scope and ordering."""

    def __init__(self, source, *, state_root=None):
        self.source = source
        self.order = source.order
        self.scope = source.scope
        self.collection = ""
        self.collections = []
        self.saved_views = []
        self.title = source.title
        self.can_delete = source.can_delete
        self.can_scope = source.can_scope
        self.path = (Path(state_root) if state_root else session_root()) / (
            digest(source.key) + ".json"
        )
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(
            self.path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600
        )
        self.lock = os.fdopen(descriptor, "rb")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.close()
            raise RuntimeError("This comparison source is already open.") from None
        self.items = {}
        self.status = ""
        self.progress = (0, 0)
        self.progress_label = ""
        try:
            try:
                self.state = json.loads(self.path.read_text())
            except FileNotFoundError:
                self.state = {}
            if isinstance(source, StashSource) and source.requested_scope is None:
                self.scope = self.state.get("scope", self.scope)
            self.order = self.state.get("order", self.order)
            self.collection = self.state.get("collections", {}).get(self.scope, "")
            self.refresh(reconcile=False)
        except BaseException:
            self.close()
            raise

    def close(self):
        self.lock.close()

    def slot_key(self, order):
        key = f"{self.scope}/{order}"
        return f"{key}/{self.collection}" if self.collection else key

    @property
    def slot(self):
        passes = self.state.setdefault("passes", {})
        return passes.setdefault(
            self.slot_key(self.order),
            {
                "current": [None, None],
                "seen": [],
                "pairs": [],
                "undo": None,
                "failed": False,
            },
        )

    @property
    def pair(self):
        left, right = self.slot["current"]
        return self.items.get(left), self.items.get(right)

    @property
    def can_undo(self):
        return self.slot["undo"] is not None

    def save(self):
        self.state["scope"] = self.scope
        self.state["order"] = self.order
        self.state.setdefault("collections", {})[self.scope] = self.collection
        if isinstance(self.source, StashSource):
            # Passes still name the exact file to resume. Keep its scene too
            # so a replacement can inherit that place after a copy is removed.
            prior_scenes = self.state.get("file_scenes", {})
            file_scenes = {}
            for slot in self.state.get("passes", {}).values():
                for position in (slot, slot.get("undo")):
                    if not position:
                        continue
                    ids = set(position["current"]) | set(position["seen"])
                    ids.update(file for pair in position["pairs"] for file in pair)
                    for key in ids:
                        item = self.source.files.get(key)
                        scene = item.scene_id if item else prior_scenes.get(key)
                        if scene is not None:
                            file_scenes[key] = self.source.scene(scene)
            self.state["file_scenes"] = file_scenes
        atomic_publish(self.path, json.dumps(self.state).encode(), fsync=True)

    def comment(self, file_id):
        return self.state.get("file_comments", {}).get(file_id, "")

    def save_comment(self, file_id, text):
        comments = self.state.setdefault("file_comments", {})
        previous = comments.pop(file_id, None)
        if text.strip():
            comments[file_id] = text
        try:
            self.save()
        except OSError:
            comments.pop(file_id, None)
            if previous is not None:
                comments[file_id] = previous
            raise

    def load(self):
        if isinstance(self.source, StashSource):
            items, imported = self.source.load(self.scope, self.collection)
            self.collections = self.source.collections(self.scope)
        else:
            items, imported = self.source.load(self.scope)
        self.items = {item.id: item for item in items}
        key = self.slot_key("largest")
        passes = self.state.setdefault("passes", {})
        if imported and key not in passes:
            pair = imported.get("pair") or {}
            passes[key] = {
                "current": [
                    str(pair[side]) if pair.get(side) else None
                    for side in ("left", "right")
                ],
                "seen": [str(item) for item in imported.get("seen", [])],
                "failed": bool(imported.get("failed")),
                "pairs": [],
                "undo": None,
            }
        if isinstance(self.source, StashSource):
            representatives = {item.scene_id: item.id for item in self.items.values()}

            prior_scenes = self.state.get("file_scenes", {})

            def representative(item_id):
                if item_id is None:
                    return None
                item = self.source.files.get(item_id)
                scene = item.scene_id if item else prior_scenes.get(item_id)
                return representatives.get(self.source.scene(scene))

            def migrate(slot):
                slot["current"] = [
                    representative(item_id) for item_id in slot["current"]
                ]
                if slot["current"][0] == slot["current"][1]:
                    slot["current"][1] = None
                slot["seen"] = list(
                    dict.fromkeys(
                        key
                        for item_id in slot["seen"]
                        if (key := representative(item_id))
                    )
                )
                slot["pairs"] = [
                    keys
                    for pair in slot["pairs"]
                    if (keys := [representative(item_id) for item_id in pair])
                    and all(keys)
                    and keys[0] != keys[1]
                ]

            for order in ("largest", "informative"):
                if slot := passes.get(self.slot_key(order)):
                    migrate(slot)
                    if slot.get("undo"):
                        migrate(slot["undo"])

    def refresh(self, reconcile=True):
        if reconcile and isinstance(self.source, StashSource):
            self.source.reconcile()
        self.load()
        if self._resume_pending():
            return
        if not self.slot.get("failed"):
            self.advance()
        self.finish()

    def finish(self, status=""):
        """Record what the last action did and recompute progress through the pass."""
        current = sum(item is not None for item in self.pair)
        if self.order == "largest":
            reviewed = len(set(self.slot["seen"]).intersection(self.items))
            self.progress = (reviewed, len(self.items))
            self.progress_label = f"{reviewed} of {len(self.items)} shown"
            if reviewed == len(self.items) and current < 2:
                self.progress_label += " · pass complete"
        else:
            self.progress = (0, 0)
            self.progress_label = (
                f"{len(self.slot['pairs'])} pairs shown · {len(self.items)} items"
            )
        self.status = status
        self.save()

    def set_order(self, value):
        if value not in ("largest", "informative"):
            raise ValueError("Unknown comparison order.")
        if self.order != value:
            self.order = value
            if not self.slot.get("failed"):
                self.advance()
            self.finish()

    def set_scope(self, value):
        if value not in ("vr", "flat", "unknown", "all"):
            raise ValueError("Unknown library filter.")
        if self.can_scope and self.scope != value:
            previous = self.scope, self.collection
            self.scope = value
            self.collection = self.state.get("collections", {}).get(value, "")
            try:
                self.refresh(reconcile=False)
            except Exception:
                self.scope, self.collection = previous
                raise

    def refresh_saved_views(self):
        if isinstance(self.source, StashSource):
            self.saved_views = self.source.saved_views()

    def save_view(self, name):
        if self.scope not in ("flat", "vr") or not isinstance(self.source, StashSource):
            raise ValueError("Choose a video collection first.")
        self.saved_views = self.source.saved_views(
            {
                "action": "save",
                "name": name,
                "kind": "video" if self.scope == "flat" else self.scope,
                "order": self.order,
                "filter": self.collection,
            }
        )

    def open_view(self, name):
        view = next((row for row in self.saved_views if row["name"] == name), None)
        if view is None:
            raise ValueError("That saved view is unavailable.")
        previous = self.scope, self.collection, self.order
        self.scope = "flat" if view["kind"] == "video" else view["kind"]
        self.collection = view["filter"]
        self.order = view["order"]
        try:
            self.refresh(reconcile=False)
        except Exception:
            self.scope, self.collection, self.order = previous
            raise

    def set_collection(self, value):
        if not any(row["id"] == value for row in self.collections):
            raise ValueError("Unknown collection.")
        if self.collection != value:
            previous, self.collection = self.collection, value
            try:
                self.refresh(reconcile=False)
            except Exception:
                self.collection = previous
                raise

    @property
    def can_vote(self):
        return not isinstance(self.source, StashSource) or self.scope in ("vr", "flat")

    def advance(self):
        current = [
            item_id if item_id in self.items else None
            for item_id in self.slot["current"]
        ]
        if self.order == "largest":
            seen = set(self.slot["seen"]) | {item_id for item_id in current if item_id}
            available = iter(
                sorted(
                    (item for item in self.items.values() if item.id not in seen),
                    key=largest_first,
                )
            )
            for index, item_id in enumerate(current):
                if item_id is None and (item := next(available, None)) is not None:
                    current[index] = item.id
                    self.slot["seen"].append(item.id)
        elif isinstance(self.source, StashSource) and current.count(None) == 1:
            surviving = next(key for key in current if key is not None)
            asked = {frozenset(pair) for pair in self.slot["pairs"]}
            candidates = sorted(
                (item for item in self.items.values() if item.id != surviving),
                key=largest_first,
            )
            if candidates:
                challenger = next(
                    (
                        item
                        for item in candidates
                        if frozenset((surviving, item.id)) not in asked
                    ),
                    candidates[0],
                )
                current[current.index(None)] = challenger.id
                if frozenset(current) not in asked:
                    self.slot["pairs"].append(current)
        elif None in current:
            ids = list(self.items)
            if len(ids) > 1:
                if isinstance(self.source, StashSource):
                    comparisons, scores = self.source.selection_evidence(
                        self.items, self.scope
                    )
                else:
                    comparisons = []
                    for comparison in self.source.comparisons():
                        members = [
                            member for member in comparison.set if member in self.items
                        ]
                        if len(members) > 1 and (
                            comparison.winner is None or comparison.winner in members
                        ):
                            comparisons.append(
                                Comparison(
                                    comparison.id,
                                    comparison.at,
                                    comparison.kind,
                                    members,
                                    comparison.winner,
                                    comparison.weight,
                                    comparison.context,
                                )
                            )
                    scores = fit(ids, comparisons)
                selector = build_selector(ids, comparisons, scores)
                selector.seen_sets.update(
                    frozenset(pair) for pair in self.slot["pairs"]
                )
                current, _strategy = selector.pick_set()
                if (
                    current not in self.slot["pairs"]
                    and current[::-1] not in self.slot["pairs"]
                ):
                    self.slot["pairs"].append(current)
            else:
                current = [next(iter(ids), None), None]
        self.slot["current"] = current

    def decide(self, winner, *, skip=False):
        pair = self.pair
        if None in pair and not skip:
            raise ValueError("Show two items before comparing.")
        if not skip and not self.can_vote:
            raise ValueError("Select Flat or VR to record a preference.")
        # The decision and its identity are durable before the comparison
        # owner sees it, so a crash at any later point resumes this same
        # decision instead of letting a repeat produce a second vote.
        self.slot["pending"] = {
            "current": list(self.slot["current"]),
            "winner": winner,
            "skip": skip,
            "operation_id": None if skip else str(uuid.uuid4()),
        }
        self.save()
        self._complete_pending()

    def _resume_pending(self):
        """Finish a decision interrupted after it was persisted."""
        pending = self.slot.get("pending")
        if not pending:
            return False
        if pending["current"] != self.slot["current"] or (
            not pending["skip"] and None in self.pair
        ):
            # The shown pair no longer exists; nothing can be finished.
            self.slot.pop("pending", None)
            return False
        self._complete_pending()
        return True

    def _complete_pending(self):
        pending = self.slot["pending"]
        winner, skip = pending["winner"], pending["skip"]
        pair = self.pair
        action = (
            "skip"
            if skip
            else "tie"
            if winner is None
            else ("prefer left" if winner == pair[0].id else "prefer right")
        )
        previous = {
            "action": action,
            "current": self.slot["current"],
            "seen": list(self.slot["seen"]),
            "pairs": list(self.slot["pairs"]),
            "comparison": None,
            "failed": self.slot.get("failed", False),
        }
        if not skip:
            operation_id = pending["operation_id"]
            if self.source.record(pair, winner, operation_id):
                previous["comparison"] = operation_id
        self.slot.pop("pending", None)
        self.slot["undo"] = previous
        self.slot["failed"] = False
        self.slot["current"] = [
            item.id
            if item is not None and self.order == "largest" and item.id == winner
            else None
            for item in pair
        ]
        self.advance()
        if winner is None:
            status = "Skipped" if skip else "Recorded a tie"
        elif isinstance(self.source, StashSource):
            status = (
                f"Preferred {next(item.label for item in pair if item.id == winner)}"
            )
        else:
            status = "Preferred " + action.removeprefix("prefer ")
        if winner and self.order == "largest":
            kept = 0 if pair[0].id == winner else 1
            if self.pair[1 - kept]:
                status += " · next file on " + ["right", "left"][kept]
        self.finish(status)

    def prefer(self, side):
        if side not in (0, 1) or self.pair[side] is None:
            raise ValueError("Choose a displayed side.")
        self.decide(self.pair[side].id)

    def tie(self):
        self.decide(None)

    def skip(self):
        self.decide(None, skip=True)

    def undo(self):
        previous = self.slot["undo"]
        if previous is None:
            return
        if previous["comparison"]:
            self.source.undo(previous["comparison"])
        self.slot.update(
            {
                "current": previous["current"],
                "seen": previous["seen"],
                "pairs": previous["pairs"],
                "undo": None,
                "failed": previous["failed"],
            }
        )
        if not self.slot["failed"]:
            self.advance()
        self.finish("Undid " + previous["action"])

    def delete(self, ids):
        if not self.can_delete:
            raise ValueError("This source does not provide permanent deletion.")
        pair = self.pair
        files = {}
        for item in pair:
            if item is None:
                continue
            files[item.id] = item.identity
            files.update((version["id"], version) for version in item.versions)
        ids = list(dict.fromkeys(map(str, ids)))
        if not 1 <= len(ids) <= 2 or any(item_id not in files for item_id in ids):
            raise ValueError("The selected files are outside the displayed pair.")
        results = self.source.delete([files[item_id] for item_id in ids])
        removed = [
            item_id for item_id in ids if results.get(item_id, {}).get("removed")
        ]
        failed = [
            results.get(item_id, {}).get("error") or "Removal was not verified."
            for item_id in ids
            if item_id not in removed
        ]
        self.slot["failed"] = bool(failed)
        if removed:
            # Save the verified outcome before refreshing the external library.
            self.slot["undo"] = None
            if not isinstance(self.source, StashSource):
                self.slot["current"] = [
                    item.id if item is not None and item.id not in removed else None
                    for item in pair
                ]
            for item_id in removed:
                self.items.pop(item_id, None)
            self.finish(f"Removed {len(removed)} of {len(ids)} files")
            if isinstance(self.source, StashSource):
                scenes = sorted({str(files[key]["scene_id"]) for key in ids})
                self.source.reconcile(scenes)
            self.load()
        if not failed:
            self.advance()
        self.finish(
            " · ".join(
                f"{Path(files[key]['path']).name}: "
                + (
                    results.get(key, {}).get("error")
                    or ("deleted" if key in removed else "removal unverified")
                )
                for key in ids
            )
        )
