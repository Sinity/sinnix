# @sinnix-package: skip
"""Build private, read-only Skwir review batches from explicit collection rules."""

import argparse
import collections
import fcntl
import hashlib
import html
import inspect
import json
import os
import re
import stat
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from PIL import Image


def probe(*args):
    return subprocess.run(
        args, capture_output=True, timeout=15, check=True
    ).stdout.decode("utf8", "replace")


def inspect_file(p):
    with p.open("rb") as f:
        head = f.read(512)
        f.seek(0)
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    facts = {"sha256": digest}
    suffix = p.suffix.lower()
    if head.startswith((b"429:", b"403 ", b"404 ")):
        facts.update(
            problem="HTTP " + head[:3].decode() + " response instead of payload"
        )
    elif suffix == ".pdf":
        if b"%PDF-" not in head:
            facts.update(problem="Missing PDF signature")
        else:
            data = dict(
                line.split(":", 1)
                for line in probe("pdfinfo", p).splitlines()
                if ":" in line
            )
            facts.update(
                detail=data["Pages"].strip()
                + (" page" if data["Pages"].strip() == "1" else " pages"),
                name=data.get("Title", "").strip(),
            )
    elif suffix in (".zip", ".epub"):
        with zipfile.ZipFile(p) as z:
            facts.update(
                detail=f"{len(z.filelist)} ZIP entries, {sum(i.file_size for i in z.filelist):,} unpacked bytes (directory only)"
            )
            if suffix == ".epub":
                meta = next(
                    i
                    for i in z.filelist
                    if i.filename.lower().endswith(".opf") and i.file_size < 2**20
                )
                doc = ElementTree.fromstring(z.read(meta))
                facts.update(
                    name=doc.findtext(".//{*}title") or "",
                    author=doc.findtext(".//{*}creator") or "",
                )
            else:
                facts["detail"] += ", " + ", ".join(
                    sorted(
                        {
                            Path(i.filename).suffix.lower()
                            for i in z.filelist
                            if not i.is_dir()
                        }
                    )[:10]
                )
    elif (
        suffix
        in (
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".gif",
            ".avif",
        )
        or head.startswith((b"\x89PNG", b"\xff\xd8"))
        or head[8:12] == b"WEBP"
    ):
        with Image.open(p) as im:
            if im.width * im.height > 50000000:
                im.verify()
                facts.update(
                    detail=f"{im.format} {im.width}×{im.height}",
                    problem="Large image. Structure checked without pixel comparison. Preview before filing.",
                )
                return facts
            im.load()
            facts.update(detail=f"{im.format} {im.width}×{im.height}", format=im.format)
            if not getattr(im, "is_animated", False):
                rgb = im.convert("RGBA")
                facts["pixels"] = hashlib.sha256(
                    str(rgb.size).encode() + rgb.tobytes()
                ).hexdigest()
                gray = list(rgb.convert("L").resize((9, 8)).get_flattened_data())
                facts["gradient"] = sum(
                    (a > b) << i
                    for i, (a, b) in enumerate(zip(gray, gray[1:], strict=False))
                    if i % 9 != 8
                )
                facts["aspect"] = round(im.width / im.height, 2)
    elif suffix == ".srt":
        facts.update(
            detail=(
                "Subtitle sidecar" if b"-->" in head else "Unrecognized subtitle header"
            )
        )
    else:
        data = json.loads(
            probe(
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-show_entries",
                "format=duration,format_name:format_tags=title,artist:stream=codec_name",
                "-of",
                "json",
                p,
            )
        )
        fmt = data["format"]
        tags = {k.lower(): v for k, v in fmt.get("tags", {}).items()}
        facts.update(
            detail=fmt["format_name"]
            + " "
            + f"{float(fmt['duration']):.1f}s "
            + ", ".join(s.get("codec_name", "attachment") for s in data["streams"]),
            name=tags.get("title", ""),
            author=tags.get("artist", ""),
            format=fmt["format_name"],
        )
    return facts


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def save(path, content, expected=None):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
            if (
                expected is not None
                and (path.read_bytes() if path.exists() else b"") != expected
            ):
                raise ValueError("feed changed during publication")
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def signature(p):
    s = p.lstat()
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_nlink]


def catalog_state(asset, s, digest):
    identity = (asset.get("current_location") or {}).get("identity") or asset[
        "identity"
    ]
    if any(
        identity.get(k) != v
        for k, v in zip(("inode", "size", "mtime_ns"), s[1:4], strict=False)
    ):
        return "catalog metadata differs"
    expected = identity.get("sha256") or asset["identity"].get("sha256")
    if expected:
        return (
            "catalog hash agrees"
            if expected.lower() == digest
            else "catalog hash differs"
        )
    return "catalog inode, size and mtime agree only"


def image_text(p):
    """Keep coarse routing evidence only. OCR misses content and cannot certify privacy."""
    try:
        text = probe("tesseract", p, "stdout", "-l", "eng+pol")
    except (OSError, subprocess.SubprocessError):
        return "OCR unavailable"
    if re.search(
        r"(?i)@\w+\.|\d{9}|password|invoice|patient|account number|pesel|faktura|hasło|rachunek",
        text,
    ):
        return "Possible personal details"
    return (
        "Text-heavy"
        if len(re.findall(r"\w{3,}", text)) >= 20
        else "Little detected text"
    )


def reader_facts(p):
    """Bounded Palm database metadata only. Never decode protected records."""
    with p.open("rb") as stream:
        header = stream.read(94)
        if header[60:68] != b"BOOKMOBI":
            return {
                "problem": "Unrecognized reader container. Check with its original reader."
            }
        offset = int.from_bytes(header[78:82], "big")
        end = int.from_bytes(header[86:90], "big")
        stream.seek(offset)
        record = stream.read(max(0, min(end - offset, 65536)))
    if record[16:20] != b"MOBI" or len(record) < 92:
        return {"problem": "Incomplete MOBI metadata. Check with its original reader."}
    start = int.from_bytes(record[84:88], "big")
    length = int.from_bytes(record[88:92], "big")
    encoding = "utf8" if int.from_bytes(record[28:32], "big") == 65001 else "cp1252"
    title = ""
    if start >= 92 and start + length <= len(record) and length <= 1024:
        title = record[start : start + length].decode(encoding, "replace").strip("\0")
    return {
        "detail": f"MOBI header v{int.from_bytes(record[36:40], 'big')}, {int.from_bytes(header[76:78], 'big')} records",
        "name": title,
    }


def compare_sources(files):
    """Compare transient word sequences within explicit small revision sets."""
    sets = collections.defaultdict(dict)
    for p, item in files.items():
        family = item["rule"].get("revisions")
        if not family:
            continue
        if p.suffix.lower() == ".pdf":
            text = probe("pdftotext", p, "-")
        else:
            text = p.read_text()
            if p.suffix.lower() == ".html":
                text = re.sub(r"(?is)<(style|script)\b.*?</\1>|<[^>]*>", " ", text)
                text = html.unescape(text)
        words = re.findall(r"\w+", text.casefold())
        sets[family][p] = set(zip(words, words[1:], words[2:], strict=False))
    for family in sets.values():
        for p, grams in family.items():
            scores = sorted(
                (
                    (len(grams & other) / len(grams | other), q)
                    for q, other in family.items()
                    if q != p and grams and other
                ),
                reverse=True,
            )
            if scores and scores[0][0] >= 0.15:
                score, q = scores[0]
                files[p]["notes"].append(
                    f"Closest wording: {q.name} ({score:.1%} overlap of distinct word triples)"
                )
                files[p]["closest"] = q


def publish(out, rows, before):
    """Extend an existing queue without changing any previous decision key."""
    with (out.parent / "publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = out.read_bytes() if out.exists() else b""
        if current != before:
            raise ValueError("feed changed during preparation")
        existing = [json.loads(line) for line in current.splitlines()]
        sources = {r["source"]: r for r in existing}
        ids = {r["id"] for r in existing}
        if len(existing) != len(sources) or len(ids) != len(existing):
            raise ValueError("duplicate existing identity")
        additions = []
        for row in rows:
            if row["source"] in sources:
                if sources[row["source"]] != row:
                    raise ValueError("conflicting proposal for existing source")
                continue
            if row["id"] in ids:
                raise ValueError("conflicting proposal ID")
            ids.add(row["id"])
            sources[row["source"]] = row
            additions.append(json.dumps(row) + "\n")
        if additions:
            prefix = current.decode()
            if prefix and not prefix.endswith("\n"):
                prefix += "\n"
            save(out, prefix + "".join(additions), current)


def active_inodes():
    """Best effort for visible processes. Recheck before publishing."""
    result = set()
    for process in Path("/proc").iterdir():
        if process.name.isdecimal():
            try:
                for fd in (process / "fd").iterdir():
                    try:
                        info = fd.stat()
                    except OSError:
                        continue
                    result.add((info.st_dev, info.st_ino))
            except OSError:
                continue
    return result


def catalog_paths(base, ids, catalog, excluded):
    """Visit only explicitly selected current records. Never walk a project."""
    if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
        raise ValueError("expected catalog ID list")
    wanted = set(ids)
    if not wanted or len(wanted) != len(ids):
        raise ValueError("empty or duplicate catalog selection")
    folders = collections.defaultdict(list)
    for p, asset in catalog.items():
        if asset["id"] not in wanted:
            continue
        rel = p.relative_to(base)
        if (
            not rel.parts
            or any(part.startswith(".") or part in excluded for part in rel.parts)
            or asset["location_status"] != "available"
            or p.resolve(strict=True) != p
            or not p.is_file()
            or not os.statvfs(p).f_flag & os.ST_NOATIME
        ):
            raise ValueError("unsafe catalog selection")
        folders[p.parent].append(p.name)
    if sum(map(len, folders.values())) != len(ids):
        raise ValueError("missing or ambiguous catalog selection")
    for folder, names in sorted(folders.items()):
        yield folder, [], names


def article_facts(data):
    """Describe a saved HTML fragment without rendering it or following links."""
    facts = {"sha256": hashlib.sha256(data).hexdigest()}
    try:
        page = data.decode("utf-8-sig")
    except UnicodeError:
        return facts | {"problem": "Unreadable article encoding"}
    heading = re.match(r"\s*<h1>([^<]+)</h1>", page, re.I)
    if not heading or not (title := html.unescape(heading[1]).strip()):
        return facts | {"problem": "Missing article heading"}
    body = page[heading.end() :]
    paragraphs = re.findall(r"<p(?:\s[^>]*)?>(.*?)</p>", body, re.I | re.S)
    text = html.unescape(" ".join(re.sub("<[^>]*>", " ", x) for x in paragraphs))
    words = len(re.findall(r"\b\w+\b", text))
    facts.update(name=title, detail=f"HTML heading · {words} paragraph words")
    if re.search(r"paywall|subscribe to (?:read|continue)|<script\b", page, re.I):
        facts["hold"] = "Access or script marker. Check the offline copy."
    elif words < 250:
        facts["hold"] = "Short capture. Check for an excerpt or a notice."
    return facts


def scan(config, cache, sample):
    active = active_inodes()
    assets = json.loads(Path(config["catalog"]).read_text())["assets"]
    catalog = {Path(a["current_path"]): a for a in assets}
    if "catalog_ids" in config and (
        len(catalog) != len(assets) or len({a["id"] for a in assets}) != len(assets)
    ):
        raise ValueError("ambiguous catalog")
    files = {}
    coverage = {}
    errors = {}
    selection = config.get("catalog_ids")
    if "catalog_ids" in config and (
        not isinstance(selection, dict) or selection.keys() != config["roots"].keys()
    ):
        raise ValueError("select catalog IDs for every root")
    for root, rules in config["roots"].items():
        base = Path(root)
        if rules and not os.statvfs(base).f_flag & os.ST_NOATIME:
            raise ValueError("Use a noatime source mount")
        if not base.is_absolute() or base.resolve(strict=True) != base:
            raise ValueError("unsafe root")
        counts = coverage[root] = collections.Counter()
        if selection is not None:
            if any("destination" in r for r in rules):
                raise ValueError("catalog selections are review only")
            entries = catalog_paths(
                base, selection[root], catalog, config["exclude_dirs"]
            )
        else:
            entries = os.walk(
                base, onerror=lambda e: errors.update({e.filename: "walk"})
            )
        for d, dirs, names in entries:
            if config.get("top_level_only"):
                dirs.clear()
            dirs[:] = sorted(
                x
                for x in dirs
                if not (Path(d) / x).is_symlink()
                and x not in config["exclude_dirs"]
                and not x.startswith(".")
            )
            manifest = Path(d) / "hydrus-manifest.json"
            exports = {}
            if (
                selection is None
                and rules
                and manifest.is_file()
                and not manifest.is_symlink()
            ):
                exports = {
                    i["file"]: i["sha256"] for i in json.loads(manifest.read_text())
                }
                counts["missing export names"] += len(exports.keys() - set(names))
            for name in sorted(names):
                p = Path(d) / name
                s = signature(p)
                if not stat.S_ISREG(p.lstat().st_mode):
                    continue
                counts["files"] += 1
                counts["bytes"] += s[2]
                rule = next(
                    (
                        r
                        for r in rules
                        if re.fullmatch(r["match"], str(p.relative_to(base)), re.I)
                        and s[2] <= r.get("max_bytes", 2**30)
                    ),
                    None,
                )
                if not rule or rule.get("skip"):
                    counts["outside rules" if not rule else "explicit exclusion"] += 1
                    continue
                if s[-1] != 1 or time.time_ns() - s[3] < 86400 * 10**9:
                    counts["linked or recent"] += 1
                    continue
                if tuple(s[:2]) in active:
                    counts["open"] += 1
                    continue
                counts["eligible"] += 1
                if sample and counts["inspected"] >= sample:
                    continue
                saved = cache.get(str(p), {})
                if rule.get("article"):
                    if p.suffix.lower() != ".html" or "destination" in rule:
                        raise ValueError("article rules require review-only HTML")
                    if s[2] > 2**20:
                        counts["oversized article"] += 1
                        continue
                    facts = article_facts(p.read_bytes())
                    if signature(p) != s:
                        raise ValueError("article changed during inspection")
                elif saved.get("signature") == s and not saved.get("article"):
                    facts = saved["facts"]
                    counts["reused"] += 1
                else:
                    try:
                        if p.suffix.lower() in (
                            ".mobi",
                            ".azw",
                            ".azw3",
                            ".md",
                            ".html",
                            ".txt",
                        ):
                            with p.open("rb") as stream:
                                facts = {
                                    "sha256": hashlib.file_digest(
                                        stream, "sha256"
                                    ).hexdigest()
                                }
                            if p.suffix.lower() in (".mobi", ".azw", ".azw3"):
                                facts.update(reader_facts(p))
                            else:
                                facts["detail"] = p.suffix[1:].upper() + " source"
                        else:
                            facts = inspect_file(p)
                    except (
                        OSError,
                        ValueError,
                        KeyError,
                        StopIteration,
                        subprocess.SubprocessError,
                        zipfile.BadZipFile,
                        ElementTree.ParseError,
                        Image.DecompressionBombError,
                    ) as e:
                        errors[str(p)] = type(e).__name__
                        with p.open("rb") as f:
                            facts = {
                                "sha256": hashlib.file_digest(f, "sha256").hexdigest(),
                                "problem": "Could not verify format ("
                                + type(e).__name__
                                + ")",
                            }
                    if s != signature(p):
                        raise ValueError("changed during inspection")
                if facts.get(
                    "problem"
                ) == "Missing PDF signature" and zipfile.is_zipfile(p):
                    with zipfile.ZipFile(p) as z:
                        if (
                            "mimetype" in z.namelist()
                            and z.getinfo("mimetype").file_size < 128
                            and z.read("mimetype") == b"application/epub+zip"
                        ):
                            facts["problem"] = (
                                "EPUB container with PDF extension. Verify reader compatibility and correct the extension."
                            )
                if (
                    facts.get("problem")
                    and p.suffix.lower() == ".epub"
                    and not zipfile.is_zipfile(p)
                ):
                    facts["problem"] = (
                        "Unreadable ZIP directory. Check for truncation and reacquire from the original source."
                    )
                if (
                    rule.get("text_compare")
                    and "problem" not in facts
                    and "text" not in facts
                ):
                    # Compare extracted text without retaining personal excerpts.
                    text = " ".join(probe("pdftotext", p, "-").split())
                    if text:
                        facts["text"] = fingerprint(text)
                        facts["name"] = ""
                if rule.get("ocr") and "pixels" in facts and "ocr" not in facts:
                    facts["ocr"] = image_text(p)
                counts["inspected"] += 1
                counts["inspected bytes"] += s[2]
                notes = []
                context = []
                if p in catalog:
                    note = catalog_state(catalog[p], s, facts["sha256"])
                    counts[note] += 1
                    notes.append(note)
                    if (
                        selection is not None or rule.get("article")
                    ) and "differs" not in note:
                        asset = catalog[p]
                        context.append(f"Catalog {asset['id']} · {asset['title']}")
                        context.append(asset["description"])
                        if asset.get("uncertainties"):
                            context.append(
                                "Caution: " + " ".join(asset["uncertainties"])
                            )
                if name in exports:
                    note = (
                        "export hash agrees"
                        if exports[name] == facts["sha256"]
                        else "export hash differs"
                    )
                    counts[note] += 1
                    notes.append(note)
                if "problem" in facts:
                    counts["format alerts"] += 1
                files[p] = {
                    "facts": facts,
                    "signature": s,
                    "notes": notes,
                    "context": context,
                    "rule": rule,
                    "root": root,
                }
    return files, coverage, errors


def stem(p):
    return re.sub(
        r"\W+",
        "",
        re.split(
            r"--annas|[-_]cdekey",
            re.sub(r"(?: \(\d+\)|\.original|_\d)$", "", p.stem.lower()),
        )[0],
    )


def groups(files):
    index = collections.defaultdict(list)
    for p, item in files.items():
        f = item["facts"]
        for key in ("sha256", "pixels", "text"):
            if key in f:
                index[key, f[key]].append(p)
        if len(stem(p)) >= 6:
            index["stem", stem(p)].append(p)
        if item["rule"].get("series"):
            index["series", item["rule"]["series"]].append(p)
        title = re.sub(r"\W+", "", f.get("name", "").lower())
        if len(title) >= 12:
            index["title", title].append(p)
    pairs = collections.defaultdict(dict)
    for (kind, _), members in index.items():
        for p in members:
            for q in members:
                if p != q:
                    pairs[p].setdefault(q, kind)
    images = [
        (p, i["facts"])
        for p, i in files.items()
        if "gradient" in i["facts"] and i["facts"]["gradient"].bit_count() >= 10
    ]
    for n, (p, f) in enumerate(images):
        for q, g in images[:n]:
            if (
                abs(f["aspect"] - g["aspect"]) <= 0.02
                and (f["gradient"] ^ g["gradient"]).bit_count() <= 3
            ):
                pairs[p].setdefault(q, "similar")
                pairs[q].setdefault(p, "similar")
    return pairs


def proposals(files, coverage, sample=False):
    compare_sources(files)
    pairs = groups(files)
    rows = []
    targets = collections.Counter()
    for p, i in files.items():
        rule = i["rule"]
        if "destination" in rule and not rule.get("reference_only"):
            targets[Path(rule["destination"]) / p.name] += 1
    for p, i in files.items():
        f = i["facts"]
        r = i["rule"]
        if r.get("reference_only"):
            continue
        links = pairs[p]
        if bundle := r.get("bundle"):
            links = {
                q: "companion"
                for q, entry in files.items()
                if q != p and entry["rule"].get("bundle") == bundle
            }
            if len(links) + 1 != r["members"]:
                if sample:
                    continue
                raise ValueError("incomplete comparison set")
            for q in sorted(links):
                other = files[q]["facts"]
                if other.get("problem"):
                    raise ValueError("unverified comparison member")
                if other.get("name") and other["name"] != f.get("name"):
                    i["notes"].append(f"{q.name} reports {other['name'][:100]}")
                if other["sha256"] == f["sha256"]:
                    links[q] = "sha256"
        if "closest" in i:
            links.setdefault(i["closest"], "wording")
        detail = [
            f.get("detail", ""),
            f.get("author", ""),
            f"{i['signature'][2]:,} bytes",
            *i["notes"],
            *i.get("context", []),
        ]
        title = " ".join(f.get("name", "").split())[:120] or p.name
        label = r["label"]
        caution = r.get("caution", "")
        dest = ""
        strong = {q: k for q, k in links.items() if k != "series"}
        issue = re.search(r"_(\d{2,})$", p.stem)
        embedded = re.search(r"\((\d+)\)$", title)
        if issue and embedded and issue[1] != embedded[1]:
            label = "Check issue number"
            detail.append(
                f"Filename issue {issue[1]}, embedded title issue {embedded[1]}"
            )
            caution = "Read the cover before using the embedded title or changing the filename."
        elif f.get("problem") or any("differs" in note for note in i["notes"]):
            label = "Check acquisition or provenance"
            detail.append(f.get("problem", ""))
            caution = "Preserve the source. Verify any replacement independently."
            if f.get("problem", "").startswith("Large image"):
                label = "Preview large images"
        elif r.get("revisions") or r.get("bundle"):
            pass
        elif strong:
            if any(".srt" in (q.suffix, p.suffix) for q in strong):
                label = "Preserve subtitle pairing"
                caution = "Keep the matching basename and directory for automatic subtitle discovery."
            elif "sha256" in strong.values():
                label = "Identical bytes · choose a reference copy"
                caution = "Check metadata, backlinks and backup coverage before consolidating."
            elif "text" in strong.values():
                label = "Compare layouts with matching text"
                caution = "Extracted words agree after whitespace normalization. Layout, graphics and metadata can differ."
            elif "pixels" in strong.values():
                label = "Matching pixels · compare encodings"
                caution = "Metadata or encoding differs. Preserve both until compared."
            elif "similar" in strong.values():
                label = "Similar images · compare versions"
                caution = "Similar luminance gradients and aspect ratio only. Check crop, detail and captions."
            elif "pixels" in f:
                label = "Check numbered image sets"
                caution = "Related filenames, different bytes. Check sequence and preserve distinct frames."
            else:
                label = "Compare titles and editions"
                caution = "Different bytes. Check edition, completeness and sidecars together."
        elif r.get("article"):
            if caution or f.get("hold") or i["notes"] or links:
                caution = " ".join(filter(None, (caution, f.get("hold"))))
                caution = caution or "Check existing references individually."
                label += " · inspect"
            else:
                detail.insert(0, "Keep local article in place")
                caution = ""
        elif r.get("ocr") and f.get("ocr") not in (
            "Text-heavy",
            "Little detected text",
        ):
            label = "Check privacy or unreadable images"
            detail.append(f.get("ocr", "No OCR result"))
            caution = "Review privately. No destination proposed."
        elif "destination" in r:
            target = Path(r["destination"]) / p.name
            if (
                not i["notes"]
                and targets[target] == 1
                and not os.path.lexists(target)
                and target.parent.resolve(strict=True) == target.parent
                and target.parent.stat().st_dev == i["signature"][0]
            ):
                dest = str(target)
                if r.get("ocr"):
                    label += " · " + f["ocr"]
                    detail.append(
                        "Local OCR found "
                        + (
                            "20 or more"
                            if f["ocr"] == "Text-heavy"
                            else "fewer than 20"
                        )
                        + " words of three or more characters"
                    )
            else:
                if i["notes"]:
                    label = "Keep export references intact"
                    detail.append("Candidate collection: " + str(target.parent))
                    caution = "Leave the exported files with their manifest unless all references are updated together."
                else:
                    caution += (
                        " Destination conflict. Check the existing file before filing."
                    )
        elif r.get("compare_only"):
            continue
        elif r.get("clean_name"):
            proposed = (
                re.split(r"--annas|[-_]cdekey", p.stem, flags=re.I)[0].rstrip("- .")
                + p.suffix
            )
            if proposed.lower().endswith(p.suffix.lower() * 2):
                proposed = proposed[: -len(p.suffix)]
            if proposed == p.name:
                continue
            detail.append("Suggested basename: " + proposed)
        if f.get("text"):
            detail.append("Normalized text group " + f["text"][:10])
        if r.get("extension"):
            detail.append(
                "Check extension against detected format: " + f.get("format", "unknown")
            )
        if links:
            detail.extend(
                f"{kind}: {q.name} ({files[q]['facts'].get('detail', 'see related item').split(',')[0]})"
                for q, kind in sorted(links.items())
            )
        row = {
            "id": fingerprint(str(p)),
            "source": str(p),
            "collection": label,
            "title": title,
            "action": "move" if dest else "review",
            "destination": dest,
            "sha256": f["sha256"],
            "evidence": " · ".join(x for x in detail if x),
            "exceptions": caution,
            "related": sorted(map(str, links)),
        }
        row["revision"] = fingerprint(
            [row, [files[q]["facts"]["sha256"] for q in sorted(links)]]
        )
        rows.append(row)
        coverage[i["root"]]["proposed"] += 1
    return sorted(rows, key=lambda row: (row["collection"], row["source"]))


def marker_context(data):
    page = data.decode("utf-8-sig")
    if re.search(r"<script\b", page, re.I):
        return "Active markup", "Script tag present. Inspect offline."
    if re.search(r"subscribe to (?:read|continue)", page, re.I):
        return "Subscription wording", "Check the ending for an access prompt."
    marker = re.search(
        r'<div\b[^>]*data-component-name=["\']PaywallToDOM["\'][^>]*>', page, re.I
    )
    if not marker:
        return "Paywall mention", "Keyword only. No recognized article break."
    paragraphs = re.findall(
        r"<p(?:\s[^>]*)?>(.*?)</p>", page[marker.end() :], re.I | re.S
    )
    text = html.unescape(" ".join(re.sub("<[^>]*>", " ", p) for p in paragraphs))
    words = len(re.findall(r"\b\w+\b", text))
    return (
        "Text after break" if words >= 250 else "Little after break",
        f"{words} paragraph words after the access marker. Completeness unknown.",
    )


def index_rows(db, feed):
    # Read only proposed paths and full digest matches. Never match samples.
    literal = str(feed).replace("'", "''")
    sql = f"""
    SET threads=1;
    SET memory_limit='900MB';
    WITH proposals AS (
      SELECT source, sha256 FROM read_json('{literal}', format='newline_delimited',
        columns={{source:'VARCHAR', sha256:'VARCHAR'}})
    ), wanted AS (
      SELECT source AS path FROM proposals UNION
      SELECT path FROM files SEMI JOIN proposals USING (sha256)
    )
    SELECT w.path, a.path IS NOT NULL AS indexed, a.sha256,
           j.field, j.value, j.via_prefix, j.observation
    FROM wanted w LEFT JOIN all_paths a USING(path)
    LEFT JOIN inherited_judgments j ON j.path=w.path
      AND j.field IN ('topic','subject','role','preservation')
    UNION ALL
    SELECT NULL, false, NULL, field, value, prefix, observation
    FROM prefix_judgments WHERE field IN ('topic','role','preservation')
    """
    raw = subprocess.check_output(
        ["duckdb", "-readonly", "-no-init", "-json", str(db), "-c", sql]
    )
    paths = {}
    prefixes = {}
    for item in json.loads(raw):
        name = item["path"]
        if name is None:
            labels = prefixes.setdefault(item["via_prefix"], {})
        else:
            labels = paths.setdefault(
                name, {"indexed": item["indexed"], "sha256": item["sha256"]}
            )
        if item["field"]:
            labels[item["field"]] = (
                item["value"],
                item["via_prefix"],
                item["observation"],
            )
    for name, labels in paths.items():
        if not labels["indexed"]:
            for parent in Path(name).parents:
                for field, value in prefixes.get(str(parent), {}).items():
                    labels.setdefault(field, value)
    return paths


def context_rows(rows, paths, cache, catalog):
    by_hash = collections.defaultdict(set)
    for name, item in paths.items():
        if item["sha256"]:
            by_hash[item["sha256"]].add(name)
    for row in rows:
        by_hash[row["sha256"]].add(row["source"])
    result = {}
    for row in rows:
        name, digest = row["source"], row["sha256"]
        p = Path(name)
        labels = paths[name]
        indexed = labels["sha256"]
        basis = (
            "Full hash"
            if indexed == digest
            else "Different hash"
            if indexed
            else "Path only"
            if labels["indexed"]
            else "Folder rules only"
        )
        notes = []
        topic = labels.get("topic", ("No topic", None, "unknown"))
        shelf = topic[0] if topic[2] == "known" else "Unknown topic"
        reason = ""
        peers = []
        for field in ("subject", "topic", "role", "preservation"):
            if field in labels:
                value, prefix, observation = labels[field]
                notes.append(
                    f"{field} ({observation}) · {value} ← {prefix or 'digest'}"
                )
        try:
            stamp = signature(p)
            if not stat.S_ISREG(p.lstat().st_mode) or p.resolve(strict=True) != p:
                raise ValueError("Not a regular file")
            saved = cache.get(name, {})
            if saved.get("signature") == stamp and saved["facts"]["sha256"] == digest:
                proof = "Inspection signature unchanged"
            elif stamp[2] <= 320 * 2**20 and os.statvfs(p).f_flag & os.ST_NOATIME:
                with p.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        raise ValueError("Source digest changed")
                proof = "Source hash rechecked"
            else:
                raise ValueError(
                    "No matching inspection signature and outside bounded noatime read"
                )
            if indexed and indexed != digest:
                raise ValueError("Index and proposal disagree")
            if (
                row["exceptions"].startswith("Access or script marker.")
                and stamp[2] <= 2**20
                and os.statvfs(p).f_flag & os.ST_NOATIME
            ):
                reason, detail = marker_context(p.read_bytes())
                notes.insert(0, detail)
            stale = labels.get("preservation", ("",))[0] == "empty at survey time"
            if stale:
                notes.insert(
                    0,
                    "Files now present. The old empty-folder observation cannot guide filing.",
                )
                reason = "Old empty folder · " + (
                    "proposed moves"
                    if row["destination"]
                    else "export links"
                    if "export hash agrees" in row["evidence"]
                    else "compare"
                    if row.get("related")
                    else "loose files"
                )
            for other in sorted(by_hash[digest] - {name}):
                target = Path(other)
                try:
                    other_stamp = signature(target)
                    if (
                        not stat.S_ISREG(target.lstat().st_mode)
                        or other_stamp[2] != stamp[2]
                    ):
                        raise ValueError("Changed type or size")
                except (OSError, ValueError):
                    notes.append(f"Recheck missing or changed match · {other}")
                    reason = "Recheck match"
                    continue
                peer_topic = paths[other].get("topic", ("unknown",))[0]
                same = stamp[:2] == other_stamp[:2]
                relation = "Same inode" if same else "Separate inode"
                notes.append(f"{relation} · {peer_topic} · {other}")
                peers.append(other)
            if peers and reason != "Recheck match":
                topics = {
                    paths[n]["topic"][0] for n in [name, *peers] if "topic" in paths[n]
                }
                reason = (
                    "History match"
                    if all(n.startswith("/realm/archive/") for n in peers)
                    else "Different topics"
                    if len(topics) > 1
                    else "Matching bytes"
                )
                notes.insert(
                    0,
                    "Digest matches at inspection. Preserve history and managed copies. Verify before relying on them.",
                )
            if asset := catalog.get(name):
                state = catalog_state(asset, stamp, digest)
                notes.append(state + " · " + ", ".join(asset["tags"]))
                tags = [t for t in asset["tags"] if t != "reference-collection"]
                if (
                    shelf == "mixed-reading/reference"
                    and tags
                    and not state.endswith("differs")
                ):
                    shelf = "Catalog · " + tags[0]
                    notes.insert(
                        0,
                        "Mixed shelf. Compare the first specific catalog tag with the title and edition.",
                    )
                    reason = reason or "Mixed shelf with tags"
                if state.endswith("differs") or asset["location_status"] != "available":
                    reason = "Recheck catalog"
                for old in asset["previous_paths"]:
                    notes.append("Former catalog path · " + old)
                    if os.path.lexists(old):
                        reason = "Former path occupied"
            if signature(p) != stamp:
                raise ValueError("Changed during comparison")
            notes.insert(0, proof)
        except (OSError, ValueError) as error:
            reason = "Recheck source"
            notes.insert(0, str(error))
        result[name] = {
            "revision": row["revision"],
            "sha256": digest,
            "reason": reason,
            "basis": basis,
            "shelf": shelf,
            "detail": "\n".join(notes),
            "peers": peers,
        }
    return result


def build_context(config, folder, feed, publish_context):
    generation = Path(config["generation"])
    manifest = json.loads((generation / "manifest.json").read_text())
    if manifest["generation"] != generation.name or generation.resolve() != generation:
        raise ValueError("Use a pinned generation directory")
    before = feed.read_bytes()
    rows = [json.loads(line) for line in before.splitlines()]
    cache = {}
    for filename in config["inspections"]:
        cache.update(json.loads((folder / filename).read_text())["files"])
    paths = index_rows(generation / "inventory.duckdb", feed)
    catalog = {
        a["current_path"]: a
        for a in json.loads(Path(config["catalog"]).read_text())["assets"]
        if a.get("current_path") in paths
    }
    entries = context_rows(rows, paths, cache, catalog)
    if len(entries) != len(rows):
        raise ValueError("Duplicate proposal source")
    data = json.dumps({"generation": generation.name, "entries": entries})
    out = (feed.parent if publish_context else folder) / "context.json"
    with (feed.parent / "publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if feed.read_bytes() != before:
            raise ValueError("Proposals changed during comparison")
        save(out, data)
    for field in ("basis", "reason"):
        print(field, collections.Counter(item[field] for item in entries.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--sample", type=int)
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    if args.sample is not None and (args.sample < 1 or args.publish):
        parser.error("Cannot publish samples")
    feed = Path.home() / ".local/share/skwir/decisions/proposals.jsonl"
    before = feed.read_bytes() if args.publish and feed.exists() else b""
    folder = args.plan.parent
    config = json.loads(args.plan.read_text())
    if "generation" in config:
        if args.sample:
            parser.error("Context needs the whole proposal feed")
        return build_context(config, folder, feed, args.publish)
    cache = folder / "inspection.json"
    old = json.loads(cache.read_text()) if cache.exists() else {}
    version = fingerprint(inspect.getsource(inspect_file))
    files, coverage, errors = scan(
        config,
        old.get("files", {}) if old.get("version") == version else {},
        args.sample,
    )
    rows = proposals(files, coverage, args.sample)
    active = active_inodes()
    for p, i in files.items():
        if tuple(i["signature"][:2]) in active or signature(p) != i["signature"]:
            raise ValueError("source changed")
    if not args.sample:
        save(
            cache,
            json.dumps(
                {
                    "version": version,
                    "files": {
                        str(p): {
                            "signature": i["signature"],
                            "facts": i["facts"],
                            "article": bool(i["rule"].get("article")),
                        }
                        for p, i in files.items()
                        if str(p) not in errors
                    },
                }
            ),
        )
    save(
        folder / "coverage.json",
        json.dumps({"coverage": coverage, "errors": errors}, indent=2),
    )
    out = folder / "preview.jsonl"
    if args.publish:
        if not rows or "walk" in errors.values():
            raise ValueError("incomplete scan")
        feed.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        publish(feed, rows, before)
    else:
        save(out, "".join(json.dumps(row) + "\n" for row in rows))
    print(
        len(rows),
        "proposals,",
        len(files),
        "inspected,",
        len(errors),
        "inspection errors",
    )


if __name__ == "__main__":
    main()
