"""Collect freely licensed pictures from Wikimedia Commons into a pool.

The pool is a directory of its own: files named by their SHA-256, and one
manifest row per picture with its page, creator and licence. Nothing in it is
part of the wallpaper rotation. A run can stop anywhere and continue later.
"""

from __future__ import annotations

import argparse
import collections
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from importlib import resources
from pathlib import Path

from sinnix_lib.ledger import append_jsonl, utc_ts

from . import images

API = "https://commons.wikimedia.org/w/api.php"
HOSTS = re.compile(r"(^|\.)wikimedia\.org$")
AGENT = "sinnix-wallpaper-gather/1.0 (one-machine wallpaper collection; python-urllib)"
DEFAULT_POOL = (
    Path(os.environ.get("SINNIX_WALLPAPER_CORPUS", "/realm/library/image/wallpaper"))
    / "discovery"
)
#: Licence codes Commons reports that allow keeping, changing and sharing.
#: Anything else, an unknown code included, is refused.
LICENCE = re.compile(r"(cc0|pd|cc-pd)([-. ].*)?|cc-by(-sa)?-[1-4]\.[05]([-,].*)?")
UNSUITABLE = re.compile(
    r"\b(nude|naked|corpse|dead|portrait|self-portrait|crucifixion|logo|flag|"
    r"coat of arms|diagram|poster|stamp|banknote|swastika|execution|verso|sketch)\b",
    re.IGNORECASE,
)
FILE_LIMIT = 16_000_000
#: Bits of 64 within which two pictures are taken for the same one.
NEAR_COPY = 8


class Refused(Exception):
    """A picture that does not qualify; the message is the counted reason."""


class Client:
    """One request at a time, spaced out, backing off when asked to."""

    def __init__(
        self, spacing: float = 1.5, open_url=urllib.request.urlopen, sleep=time.sleep
    ):
        self.spacing, self.open_url, self.sleep = spacing, open_url, sleep
        self.ready = 0.0

    def get(self, url: str, limit: int) -> bytes:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or not HOSTS.search(parts.hostname or ""):
            raise Refused("other host")
        request = urllib.request.Request(url, headers={"User-Agent": AGENT})
        for attempt in range(5):
            self.sleep(max(0.0, self.ready - time.monotonic()))
            self.ready = time.monotonic() + self.spacing
            try:
                with self.open_url(request, timeout=60) as response:
                    body = response.read(limit + 1)
                if len(body) > limit:
                    raise Refused("file too large")
                return body
            except urllib.error.HTTPError as error:
                if error.code not in (429, 500, 502, 503, 504):
                    raise Refused(f"HTTP {error.code}") from error
                asked = error.headers.get("Retry-After") or ""
                wait = int(asked) if asked.isdigit() else 10 * 2**attempt
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                wait = 10 * 2**attempt
            self.sleep(min(wait, 300))
        raise Refused("server busy")

    def search(self, query: str, count: int = 50) -> list[dict]:
        parameters = {
            "action": "query",
            "format": "json",
            "formatversion": 2,
            "maxlag": 5,
            "generator": "search",
            "gsrsearch": query,
            "gsrnamespace": 6,
            "gsrsort": "random",
            "gsrlimit": count,
            "prop": "imageinfo",
            "iiprop": "url|size|mime|sha1|extmetadata",
            "iiurlwidth": images.SCREEN[0],
        }
        for wait in (5, 10, 0):
            body = self.get(f"{API}?{urllib.parse.urlencode(parameters)}", 20_000_000)
            answer = json.loads(body)
            # A busy search answers 200 with an error inside, not with a status.
            # The caller has other searches to go on with, so give up soon.
            if "error" not in answer:
                return answer.get("query", {}).get("pages", [])
            self.sleep(wait)
        raise Refused(f"search failed: {answer['error'].get('code')}")


def plain(value: object, limit: int = 300) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", str(value or "")))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def describe(page: dict, rule: dict) -> dict:
    """The manifest row for a search hit, or `Refused` with the reason."""
    info = (page.get("imageinfo") or [{}])[0]
    meta = {k: v.get("value") for k, v in (info.get("extmetadata") or {}).items()}
    code = str(meta.get("License") or meta.get("LicenseShortName") or "").lower()
    if code == "public domain":
        code = "pd"
    if not LICENCE.fullmatch(code):
        raise Refused("licence")
    if plain(meta.get("Restrictions")):
        raise Refused("other restriction")
    if info.get("mime") not in ("image/jpeg", "image/png", "image/tiff"):
        raise Refused("format")
    width, height = info.get("width") or 0, info.get("height") or 0
    if width < images.SCREEN[0] or height < 2100:
        raise Refused("too small")
    if not rule.get("min_aspect", 1.3) <= width / height <= 2.0:
        raise Refused("shape")
    title = re.sub(r"\.\w+$", "", page["title"].removeprefix("File:"))
    if UNSUITABLE.search(title) or UNSUITABLE.search(plain(meta.get("ObjectName"))):
        raise Refused("subject")
    creator = plain(meta.get("Artist"), 120) or "unknown"
    if creator == "unknown" and code.startswith("cc-by"):
        raise Refused("no creator to credit")
    url = info.get("thumburl") if width > images.SCREEN[0] else info.get("url")
    if not url:
        raise Refused("no rendition")
    return {
        "title": title,
        "kind": rule["kind"],
        "creator": creator,
        "credit": plain(meta.get("Credit"), 200),
        "description": plain(meta.get("ImageDescription")),
        "date": plain(meta.get("DateTimeOriginal"), 60),
        "licence": plain(meta.get("LicenseShortName") or code, 60),
        "licence_url": plain(meta.get("LicenseUrl"), 200),
        "source": "Wikimedia Commons",
        "page": info["descriptionurl"],
        "url": urllib.parse.urlsplit(url)._replace(query="").geturl(),
        "original": {"sha1": info.get("sha1"), "width": width, "height": height},
    }


class Pool:
    def __init__(self, root: Path, limit: int, avoid: list[str]):
        self.root, self.limit = root, limit
        self.files, self.manifest = root / "files", root / "manifest.jsonl"
        self.refusals = root / "refused.jsonl"
        self.files.mkdir(parents=True, exist_ok=True)
        self.rows = read_pool(root)
        everything = read_rows(self.manifest)
        self.seen = {r["page"] for r in everything + read_rows(self.refusals)}
        self.hashes = [r["phash"] for r in everything] + avoid
        self.bytes = sum(r["bytes"] for r in self.rows)
        self.creators = collections.Counter(
            (r["kind"], r["creator"]) for r in self.rows
        )

    def add(self, row: dict, body: bytes) -> dict:
        picture = images.decode(body)
        width, height = picture.size
        fit = images.screen_fit(width, height)
        if fit["enlarge"] > 1.2:
            raise Refused("rendition too small")
        phash = images.perceptual_hash(picture)
        if any(
            images.hash_distance(phash, other) <= NEAR_COPY for other in self.hashes
        ):
            raise Refused("near copy")
        digest = images.hashlib.sha256(body).hexdigest()
        name = digest + (".png" if body[:4] == b"\x89PNG" else ".jpg")
        partial = self.files / f"{name}.part"
        partial.write_bytes(body)
        partial.replace(self.files / name)
        row = (
            row
            | fit
            | {
                "at": utc_ts(),
                "sha256": digest,
                "file": name,
                "bytes": len(body),
                "width": width,
                "height": height,
                "phash": phash,
            }
        )
        append_jsonl(self.manifest, row)
        self.rows.append(row)
        self.hashes.append(phash)
        self.bytes += len(body)
        self.creators[row["kind"], row["creator"]] += 1
        return row

    def refuse(self, page: str, reason: str) -> None:
        self.seen.add(page)
        append_jsonl(self.refusals, {"at": utc_ts(), "page": page, "reason": reason})


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def read_pool(root: Path) -> list[dict]:
    """The pictures in the pool: the manifest without those withdrawn later."""
    gone = {
        r["page"]
        for r in read_rows(root / "refused.jsonl")
        if r["reason"].startswith("withdrawn")
    }
    return [r for r in read_rows(root / "manifest.jsonl") if r["page"] not in gone]


def withdraw(root: Path, names: list[str], reason: str) -> list[str]:
    """Take pictures out for good. Their pages are not collected again."""
    done = []
    for name in names:
        found = [
            r
            for r in read_pool(root)
            if len(name) >= 8 and r["sha256"].startswith(name)
        ]
        if len(found) != 1:
            raise SystemExit(f"{name}: names {len(found)} pictures of the pool")
        append_jsonl(
            root / "refused.jsonl",
            {
                "at": utc_ts(),
                "page": found[0]["page"],
                "reason": f"withdrawn: {reason}",
            },
        )
        (root / "files" / found[0]["file"]).unlink(missing_ok=True)
        done.append(found[0]["title"])
    return done


def memory_stalling(threshold: float = 10.0) -> bool:
    try:
        text = Path("/proc/pressure/memory").read_text()
    except OSError:
        return False
    found = re.search(r"^full .*?avg60=([\d.]+)", text, re.MULTILINE)
    return bool(found) and float(found.group(1)) > threshold


def gather(
    pool: Pool, client: Client, plan: dict, add_limit: int, say=print
) -> collections.Counter:
    """Fill every kind a little at a time, so an early stop is still varied."""
    tally: collections.Counter = collections.Counter()
    have = collections.Counter(r["kind"] for r in pool.rows)
    queues: dict[str, list[dict]] = {}
    turn: collections.Counter = collections.Counter()
    dry: collections.Counter = collections.Counter()
    added = 0
    while True:
        open_kinds = [
            rule
            for rule in plan["kinds"]
            if have[rule["kind"]] < rule["want"]
            and dry[rule["kind"]] < 3 * len(rule["search"]) + 5
        ]
        if not open_kinds:
            return tally
        for rule in open_kinds:
            kind = rule["kind"]
            if not queues.get(kind):
                # One search per refill, taking the kind's searches in turn.
                query = rule["search"][turn[kind] % len(rule["search"])]
                turn[kind] += 1
                try:
                    pages = client.search(
                        query.replace("{featured}", plan["featured"])
                        + " filew:>3839 fileh:>2100"
                    )
                except Refused as reason:
                    tally[str(reason)] += 1
                    pages = []
                queues[kind] = [
                    page
                    for page in pages
                    if (page.get("imageinfo") or [{}])[0].get("descriptionurl")
                    and page["imageinfo"][0]["descriptionurl"] not in pool.seen
                ]
                dry[kind] = 0 if queues[kind] else dry[kind] + 1
            taken = 0
            while queues[kind] and taken < 5 and have[kind] < rule["want"]:
                page = queues[kind].pop(0)
                url = page["imageinfo"][0]["descriptionurl"]
                if url in pool.seen:
                    continue
                try:
                    row = describe(page, rule)
                    if pool.creators[kind, row["creator"]] >= rule.get(
                        "per_creator", 6
                    ):
                        raise Refused("enough from this creator")
                    while memory_stalling():
                        client.sleep(20)
                    row = pool.add(row, client.get(row["url"], FILE_LIMIT))
                except (Refused, OSError, ValueError, SyntaxError) as reason:
                    label = (
                        str(reason)
                        if isinstance(reason, Refused)
                        else "does not decode"
                    )
                    tally[label] += 1
                    if label != "server busy":
                        pool.refuse(url, label)
                    continue
                pool.seen.add(url)
                have[kind] += 1
                taken += 1
                added += 1
                tally["added"] += 1
                if added >= add_limit or pool.bytes >= pool.limit:
                    break
            say(
                f"{kind}: {have[kind]}/{rule['want']}, pool {len(pool.rows)} "
                f"pictures, {pool.bytes / 1e9:.2f} GB",
                flush=True,
            )
            if added >= add_limit or pool.bytes >= pool.limit:
                return tally


def items(pool_dir: Path) -> list[dict]:
    """The pool as items for `sinnix rank add`, labels kept distinct."""
    rows, out, labels = read_pool(pool_dir), [], set()
    for row in rows:
        label = f"{row['title']} ({row['creator']})"[:160]
        if label in labels:
            label += f" [{row['sha256'][:6]}]"
        labels.add(label)
        out.append(
            {
                "id": row["sha256"][:12],
                "label": label,
                "image": str(pool_dir / "files" / row["file"]),
                "sha256": row["sha256"],
                "pool": "discovery",
                # The search that found it, which says little about the picture.
                "found_by": row["kind"],
                "creator": row["creator"],
                "licence": row["licence"],
                "page": row["page"],
            }
        )
    return out


def verify(pool_dir: Path) -> list[str]:
    """Every problem with the pool: bytes, decode, provenance, near copies."""
    problems, rows = [], read_pool(pool_dir)
    for row in rows:
        path = pool_dir / "files" / row["file"]
        name = row["sha256"][:12]
        if not path.is_file() or images.sha256_file(path) != row["sha256"]:
            problems.append(f"{name}: file missing or changed")
            continue
        try:
            if list(images.decode(path).size) != [row["width"], row["height"]]:
                problems.append(f"{name}: size differs")
        except (OSError, ValueError, SyntaxError):
            problems.append(f"{name}: does not decode")
        if not all(row.get(k) for k in ("page", "licence", "creator", "source")):
            problems.append(f"{name}: provenance incomplete")
    for index, row in enumerate(rows):
        for other in rows[:index]:
            if images.hash_distance(row["phash"], other["phash"]) <= NEAR_COPY:
                problems.append(
                    f"{row['sha256'][:12]}: near copy of {other['sha256'][:12]}"
                )
    known = {row["file"] for row in rows}
    for path in (pool_dir / "files").glob("*"):
        if path.name not in known:
            problems.append(f"{path.name}: not in the manifest")
    return problems


def summary(pool_dir: Path) -> dict:
    rows = read_pool(pool_dir)
    count = lambda key: dict(collections.Counter(r[key] for r in rows).most_common())  # noqa: E731
    return {
        "pictures": len(rows),
        "bytes": sum(r["bytes"] for r in rows),
        "creators": len({r["creator"] for r in rows}),
        "at_least_4k_wide": sum(r["width"] >= images.SCREEN[0] for r in rows),
        "fills_4k_without_enlarging": sum(r["enlarge"] <= 1 for r in rows),
        "by_kind": count("kind"),
        "by_licence": count("licence"),
        "refused": dict(
            collections.Counter(
                r["reason"] for r in read_rows(pool_dir / "refused.jsonl")
            ).most_common()
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sinnix-wallpaper gather", description=__doc__
    )
    parser.add_argument("--pool", type=Path, default=DEFAULT_POOL)
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser(
        "fetch", help="download until the planned counts are reached"
    )
    fetch.add_argument(
        "--add", type=int, default=2000, help="stop after this many new pictures"
    )
    fetch.add_argument(
        "--max-gb", type=float, default=5.0, help="size cap for the whole pool"
    )
    fetch.add_argument(
        "--plan", type=Path, help="JSON plan in place of the shipped one"
    )
    fetch.add_argument(
        "--avoid",
        type=Path,
        action="append",
        default=[],
        help="directory whose pictures must not be collected again",
    )
    sub.add_parser("items", help="JSON lines for `sinnix rank add wallpaper --items -`")
    out = sub.add_parser(
        "withdraw", help="take pictures out and never collect them again"
    )
    out.add_argument("names", nargs="+", help="start of the file name, as in `items`")
    out.add_argument("--reason", required=True)
    sub.add_parser("verify", help="re-read every file and its provenance")
    sub.add_parser("summary", help="counts by kind and licence")
    args = parser.parse_args(argv)
    if args.command == "items":
        for item in items(args.pool):
            print(json.dumps(item, ensure_ascii=False))
        return 0
    if args.command == "withdraw":
        for title in withdraw(args.pool, args.names, args.reason):
            print(f"withdrawn: {title}")
        return 0
    if args.command == "verify":
        problems = verify(args.pool)
        print("\n".join(problems) or f"{len(read_pool(args.pool))} pictures verified")
        return 1 if problems else 0
    if args.command == "summary":
        print(json.dumps(summary(args.pool), indent=2, ensure_ascii=False))
        return 0
    plan_text = (
        args.plan.read_text()
        if args.plan
        else resources.files(__package__).joinpath("wallpaper_sources.json").read_text()
    )
    avoid = [
        images.perceptual_hash(images.decode(path))
        for root in args.avoid
        for path in sorted(root.iterdir())
        if path.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")
    ]
    pool = Pool(args.pool, int(args.max_gb * 1e9), avoid)
    tally = gather(pool, Client(), json.loads(plan_text), args.add)
    print(json.dumps(dict(tally.most_common()), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
