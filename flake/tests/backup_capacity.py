"""Forecast from free space after each compaction, not from nightly swings."""

import runpy
import sys

script = runpy.run_path(sys.argv[1])
trend, alert, growth = script["trend"], script["alert"], script["growth"]
gib = 1024**3
day = 86400


def week(start_day, after_compaction, nightly_drop, compacted):
    # Free space right after compaction, then a fall every night until the
    # next compaction returns it.
    return [
        {
            "filesystem_uuid": "synthetic-a",
            "epoch": (start_day + night) * day,
            "available_bytes": after_compaction - night * nightly_drop,
            "compacted_epoch": compacted,
        }
        for night in range(7)
    ]


# The live pattern: about 10 GiB a night returned weekly, flat between
# compactions. Nothing grows, so no forecast and no alert, although the
# nightly figures would project exhaustion within two months.
rows = (
    week(0, 661 * gib, 10 * gib, 0)
    + week(7, 663 * gib, 10 * gib, 7 * day)
    + week(14, 662 * gib, 10 * gib, 14 * day)
)
flat = trend(rows[:-1], rows[-1])
assert flat["status"] == "observed"
assert flat["weekly_drop_bytes"] == 60 * gib
assert flat["days_remaining"] is None or flat["days_remaining"] > 1000
assert not alert(flat)

# Real growth: post-compaction free space falls 70 GiB a week, 10 GiB a day.
growing = (
    week(0, 450 * gib, 10 * gib, 0)
    + week(7, 380 * gib, 10 * gib, 7 * day)
    + week(14, 310 * gib, 10 * gib, 14 * day)
)
forecast = trend(growing[:-1], growing[-1])
assert forecast["net_bytes_per_day"] == 10 * gib
assert forecast["days_remaining"] == 25
assert "full in 25 days" in alert(forecast)
# A large offload changes headroom immediately, even before compaction.
freed = dict(growing[-1], available_bytes=800 * gib)
revised = trend(growing[:-1], freed)
assert revised["days_remaining"] == 80
assert not alert(revised)

# A persistent timer catches up after a multi-week pause. Its old marker
# cannot anchor a new trend, even after the first successful compaction.
resumed = week(40, 900 * gib, 5 * gib, 14 * day)
first = week(47, 880 * gib, 5 * gib, 47 * day)
second = week(54, 866 * gib, 5 * gib, 54 * day)
paused = trend(growing, resumed[0])
assert paused["status"] == "insufficient_history"
assert paused["compaction_points"] == 0
assert not alert(paused)
# The pace seen before the pause still guards what is left.
assert alert(trend(growing, dict(resumed[0], available_bytes=10 * gib)))
assert trend(growing + resumed, first[0])["compaction_points"] == 1
assert trend(growing + resumed + first, second[0])["net_bytes_per_day"] == 2 * gib

# One night archives 500 GiB, then ordinary weeks follow. Enough is left for
# an ordinary week, so it never alerts and does not change either pace.
surge = rows + [
    row
    for n in range(3, 6)
    for row in week(7 * n, 160 * gib, 10 * gib, 7 * n * day)
]
for end in range(len(rows), len(surge)):
    assert not alert(trend(surge[:end], surge[end]))
after = trend(surge[:-1], surge[-1])
assert after["weekly_drop_bytes"] == 60 * gib
assert after["days_remaining"] is None or after["days_remaining"] > 1000

# The same free space alerts early in the week and not just before compaction.
tight = week(21, 50 * gib, 0, 21 * day)
assert "before the next compaction" in alert(trend(rows, tight[0]))
assert not alert(trend(rows + tight[:-1], tight[-1]))
# Freed space clears it at once.
assert not alert(trend(rows, dict(tight[0], available_bytes=100 * gib)))

# Without a finished week the current one gives the pace.
early = trend(week(0, 100 * gib, 10 * gib, 0)[:-1], dict(growing[6], available_bytes=10 * gib))
assert early["status"] == "insufficient_history"
assert early["weekly_drop_bytes"] == 90 * gib
assert alert(early)

# The message names what grew, largest first, over the weeks compared.
sized = [
    {"filesystem_uuid": "a", "epoch": n * day, "repository_allocated_bytes": sizes}
    for n, sizes in (
        (0, {"old": 0}),
        (40, {"small": 10, "large": 10, "shrunk": 9}),
        (60, {"small": 11, "large": 30, "shrunk": 5, "new": 7}),
    )
]
assert growth(sized[:-1], sized[-1]) == (
    40 * day,
    [("large", 20), ("new", 7), ("small", 1)],
)

# Another destination starts a new history.
other = [dict(row, filesystem_uuid="synthetic-b") for row in rows[:-1]]
assert trend(other, rows[-1])["status"] == "insufficient_history"
print("capacity forecasts from post-compaction free space")
