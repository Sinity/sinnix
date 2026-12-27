"""A page that shows what each order would do, before anything is sent."""

from __future__ import annotations

import json
from pathlib import Path

from sinnix_lib.atomic import atomic_publish

from .moves import staying
from .orders import Order

WORDS = {
    "strict": (
        "Strict",
        "Highest first, by estimate. Neighbours can be a coin toss.",
    ),
    "tiers": (
        "Tiers",
        "Only clear differences count. Within a tier today's order stays.",
    ),
    "variety": (
        "Variety",
        "The tiers, with videos by one maker spread out inside each.",
    ),
    "novelty": (
        "Novelty",
        "The tiers, with what played least lately first inside each.",
    ),
}

PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Playlist preview</title>
<style>
:root { --bg: #565656; --panel: #2e2e2e; --ink: #f4f4f4; --quiet: #d8d8d8; --line: #7a7a7a; }
* { box-sizing: border-box; }
html { font-size: clamp(16px, .625vw, 28px); }
body { margin: 0; background: var(--bg); color: var(--ink); font: .9375rem/1.45 "Noto Sans", sans-serif; }
header { position: sticky; top: 0; background: var(--panel); padding: .75rem 1.25rem; z-index: 1; }
h1 { font: 400 1.5rem/1.2 "Noto Serif", serif; margin: 0 0 .25rem; }
p { margin: .125rem 0; color: var(--quiet); max-width: 80ch; }
nav { display: flex; flex-wrap: wrap; gap: .25rem; margin-top: .5rem; }
button { font: inherit; color: var(--ink); background: none; border: 1px solid var(--line); border-radius: 3px; padding: .25rem .875rem; cursor: pointer; }
button[aria-pressed=true] { background: var(--ink); color: #000; }
:focus-visible { outline: 3px solid #fff; outline-offset: 2px; }
label { margin-left: auto; align-self: center; }
main { max-width: 75rem; margin: 0 auto; padding: 1rem 1.25rem 4rem; }
h2 { font: 400 1.125rem/1.3 "Noto Serif", serif; margin: 1.25rem 0 .375rem; border-bottom: 1px solid var(--line); }
ol { list-style: none; margin: 0; padding: 0; }
li { display: grid; grid-template-columns: 3rem 7.5rem minmax(0, 1fr) 12rem; gap: .875rem; align-items: center; padding: .25rem 0; }
li.stays { color: var(--quiet); }
.at { text-align: right; font-variant-numeric: tabular-nums; }
img, .none { width: 7.5rem; aspect-ratio: 16/9; object-fit: cover; background: var(--panel); display: block; }
.title { overflow-wrap: anywhere; }
small { color: var(--quiet); font-size: .8125rem; }
@media (max-width: 640px) { li { grid-template-columns: 2.25rem 5rem minmax(0, 1fr); row-gap: 0; padding: .5rem 0; } li > :last-child { grid-column: 3; } img, .none { width: 5rem; } }
</style>
<header><h1 id="name"></h1><p id="about"></p><p id="cost"></p><nav id="kinds"></nav></header>
<main id="list"></main>
<script>
const DATA = __DATA__;
const $ = id => document.getElementById(id);
const el = (tag, props, ...kids) => { const n = Object.assign(document.createElement(tag), props); n.append(...kids); return n; };
let kind = DATA.orders.length ? DATA.orders[0].kind : null, moved = false;
function draw() {
  const order = DATA.orders.find(o => o.kind === kind);
  $("name").textContent = order ? order.title : "The playlist now";
  $("about").textContent = order ? `By “${DATA.question}” ${order.about}` : DATA.why;
  $("cost").textContent = order ? order.cost : "";
  $("kinds").replaceChildren(...DATA.orders.map(o => {
    const b = el("button", {onclick: () => { kind = o.kind; draw(); }}, o.title);
    b.setAttribute("aria-pressed", o.kind === kind); return b; }),
    ...(order ? [el("label", {}, el("input", {type: "checkbox", checked: moved, onchange: e => { moved = e.target.checked; draw(); }}), " only what moves")] : []));
  const names = order ? order.entries : DATA.entries.map(e => e.name);
  const at = Object.fromEntries(DATA.entries.map((e, i) => [e.name, i]));
  const stays = new Set(order ? order.stays : names), heads = order ? order.heads : {};
  const box = $("list"); box.replaceChildren(); let list = null;
  names.forEach((name, i) => {
    if (heads[i] || !list) { if (heads[i]) box.append(el("h2", {}, heads[i])); box.append(list = el("ol", {})); }
    if (moved && stays.has(name)) return;
    const e = DATA.entries[at[name]], was = at[name] + 1;
    list.append(el("li", {className: stays.has(name) ? "stays" : ""},
      el("span", {className: "at"}, String(i + 1)),
      e.picture ? el("img", {src: e.picture, alt: "", loading: "lazy"}) : el("span", {className: "none"}),
      el("span", {className: "title"}, e.title, el("br", {}), el("small", {}, e.by + (e.note ? " · " + e.note : ""))),
      el("small", {}, stays.has(name) ? (was === i + 1 ? "" : "was " + was + ", not moved itself") : "moves from " + was)));
  });
}
draw();
</script></html>
"""


def heads(order: Order) -> dict[int, str]:
    """Headings by the place they stand before."""
    out, passed = {}, 0
    # Entries that cannot move stand between the others and belong to no tier.
    at = [i for i, name in enumerate(order.entries) if name not in order.fixed]
    for n, tier in enumerate(order.tiers, 1):
        if order.kind != "strict":
            count = f"{len(tier)} video" + ("" if len(tier) == 1 else "s")
            out[at[passed]] = f"Tier {n}, {count}"
        passed += len(tier)
    if order.tail:
        out[at[passed]] = "At the end: further copies"
    return out


def write(
    path: Path,
    rows: list[dict],
    orders: list[tuple[Order, str]],
    why: str,
    picture,
    question: str = "",
) -> Path:
    """`orders` come with a sentence about their cost; `picture` gives a
    thumbnail's file or None."""
    now = [r["name"] for r in rows]
    seen = set()
    entries = []
    for row in rows:
        file = picture(row["video"])
        note = f"{row['state']}, cannot be moved" if row["state"] != "ok" else ""
        if not note and row["video"] in seen:
            note = "another copy"
        seen.add(row["video"])
        entries.append(
            {
                "name": row["name"],
                "title": row["title"] or f"({row['state']})",
                "by": row.get("channel") or "",
                "note": note,
                "picture": Path(file).as_uri() if file else None,
            }
        )
    data = {
        "why": why,
        "question": question,
        "entries": entries,
        "orders": [
            {
                "kind": order.kind,
                "title": WORDS[order.kind][0],
                "about": WORDS[order.kind][1],
                "cost": cost,
                "entries": order.entries,
                "heads": heads(order),
                "stays": sorted(staying(now, order.entries, order.fixed)),
            }
            for order, cost in orders
        ],
    }
    text = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    page = PAGE.replace("__DATA__", text)
    atomic_publish(path, page.encode(), fsync=False, mode=0o600)
    return path
