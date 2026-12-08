"""Browse candidate groups while keeping the comparison pair in place."""

from itertools import combinations


class CopyReview:
    def __init__(self, session, candidates, preferred):
        self.files = session.source.files
        self.favorite = str(preferred)
        self.completed = {
            frozenset(pair)
            for pair in candidates.get("kept_pairs", ())
            if self.favorite not in pair
        }
        self.index = 0
        self.coverage = (candidates["fingerprinted"], candidates["total"])
        attached = {}
        for item in self.files.values():
            attached.setdefault(item.scene_id, []).append(item.id)
        in_scope = {item.scene_id for item in session.items.values()}
        self.groups = [
            (False, files)
            for scene, files in attached.items()
            if len(files) > 1 and scene in in_scope
        ]
        dismissed = set(candidates["dismissed"])
        matches = {
            (left, right)
            for group in candidates["groups"]
            for left, right in combinations(group, 2)
            if left in attached
            and right in attached
            and (left in in_scope or right in in_scope)
            and f"{left}:{right}" not in dismissed
        }
        self.groups.extend(
            (True, attached[left] + attached[right]) for left, right in sorted(matches)
        )
        self.groups.sort(
            key=lambda group: (
                self.favorite not in group[1],
                group[0],
                -max(self.files[key].size for key in group[1]),
            )
        )

    def choose(self, key):
        self.favorite = key

    def next_group(self):
        self.favorite = None
        self.index += 1

    def pair(self):
        while self.index < len(self.groups):
            suspected, group = self.groups[self.index]
            items = [self.files[key] for key in group if key in self.files]
            items.sort(
                key=lambda item: (
                    item.id != self.favorite,
                    not item.identity.get("primary"),
                    -item.size,
                )
            )
            if items:
                left = items[0]
                right = next(
                    (
                        item
                        for item in items[1:]
                        if (item.scene_id != left.scene_id) == suspected
                        and frozenset((left.id, item.id)) not in self.completed
                    ),
                    None,
                )
                if right:
                    return left, right
            self.next_group()
        return None, None

    def keep_both(self, left, right):
        self.completed.add(frozenset((left.id, right.id)))
