import io
import sqlite3
import struct
from contextlib import closing

from machine_telemetry import collector
from machine_telemetry import fragmentation as frag


def test_separate_zone_minima_keep_short_empty_intervals():
    zones = frag.buddy("Node 0, zone Normal 90 12 3 2 0 1\nNode 0, zone DMA32 0 0 0 5")
    window = {}
    assert frag.observe(window, zones)
    assert window["0:Normal"] == [1, 3, 0]
    zones["0:Normal"] = [900, 45, 98, 0]
    assert frag.observe(window, zones)
    assert window == {"0:Normal": [2, 0, 1], "0:DMA32": [2, 5, 0]}
    assert not frag.observe({}, {"0:DMA": [1, 0, 0, 0]})


def test_trace_distinguishes_failed_calls_and_preserves_overrun(monkeypatch):
    monkeypatch.setattr(
        frag, "process_name", lambda tid: "example" if tid == "9" else None
    )
    data = frag.aggregate(
        [
            "# entries-in-buffer/entries-written: 4/6   #P:2",
            "tokio-worker-9 [002] ..... 9: mm_page_alloc: page=0 pfn=0x0 order=9",
            "tokio-worker-9 [002] ..... 9: mm_page_alloc: page=1 pfn=0x4 order=3",
            "kcompactd0-76 [002] ... 9: mm_compaction_migratepages: nr_migrated=25 nr_failed=4",
            "worker-15 [002] ... 9: mm_page_alloc_extfrag: alloc_order=3 fallback_order=5 alloc_migratetype=1 fallback_migratetype=0",
        ]
    )
    assert data["buffered/written"] == "4/6"
    assert data["events"]["page_alloc/3"] == 1
    assert data["top_actors"]["example page_alloc_failed/9"] == 1
    assert data["events"]["page_alloc_extfrag/3/1<-0"] == 1
    assert (data["migrated"], data["failed"]) == (25, 4)


def test_page_groups_and_holes():
    flags = [0] * 1024
    flags[0] = 1 << 7
    flags[7] = flags[8] = 1 << 26
    flags[512] = 1 << 20
    counts = frag.sample_pages(
        "Node 0, zone Normal\n spanned 1024\n start_pfn: 0\n",
        io.BytesIO(struct.pack("=1024Q", *flags)),
    )
    assert counts["blocks"] == 1 and counts["groups"] == 64
    assert counts["slab_pt_groups"] == 2 and counts["slab_pt_blocks"] == 1
    assert counts["pgtable_pages"] == 2


def test_slab_allocation_includes_slack_and_uses_positive_growth():
    raw = "cache 3 4 1000 2 8 : tunables 0 0 0 : slabdata 1 2 0"
    current = frag.slab_bytes(raw, 4096)
    assert current == {"cache": 65536}
    assert frag.slab_leaders(current, {})["growth_bytes"] == {}
    assert frag.slab_leaders(current, {"cache": 32768})["growth_bytes"] == {
        "cache": 32768
    }


def test_collector_batch_report_and_boot_boundary(tmp_path):
    path = tmp_path / "telemetry.sqlite"
    sampler = frag.Sampler()
    with collector.writer_guard(path), closing(sqlite3.connect(path)) as db:
        collector.init_db(db)
        collector.init_db(db)
        for boot, i in [("old", 50), ("new", 1), ("new", 9)]:
            sampler.emit(
                "sample",
                {
                    "defrag": "never",
                    "enabled": "madvise",
                    "buddy": {"0:Normal": [200, 30, 0, 15]},
                    "window": {"0:Normal": [20, 0, 3]},
                    "vm": {"compact_stall": i},
                },
                f"2026-01-01T00:00:{i:02}+00:00",
            )
            sampler.flush(db, "test", boot)
        db.commit()
    assert not sampler.pending
    output = frag.report(path, "new", "2026-01-01")
    assert "compact_stall 8" in output and "empty 6/40" in output
    assert "No recent" in frag.report(path, "other", "2026-01-01")


def test_trigger_keeps_simultaneous_zones_and_owner(monkeypatch):
    import json

    sampler = frag.Sampler()
    zones = {"0:Normal": [512, 16, 0, 0], "0:DMA32": [0, 0, 0, 29]}
    monkeypatch.setattr(frag.os, "readlink", lambda path: "/bin/python")
    monkeypatch.setattr(
        frag.Path, "read_text", lambda path: "0::/system.slice/verify.service\n"
    )
    monkeypatch.setattr(frag, "composition", lambda: {})
    monkeypatch.setattr(
        frag,
        "trace",
        lambda: frag.aggregate(
            ["python-8 [001] . 2: mm_vmscan_wakeup_kswapd: order=6"]
        ),
    )
    sampler.incident("low_normal", zones, "2026-01-01")
    at, kind, raw = sampler.pending.pop()
    result = json.loads(raw)
    assert (at, kind) == ("2026-01-01", "incident")
    assert result["buddy_at_trigger"] == zones
    assert result["trace"]["top_actors"] == {
        "python@verify.service vmscan_wakeup_kswapd/6": 1
    }
