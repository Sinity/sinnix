"""A web page as one file that needs nothing else.

What a person compares must be what was kept, so styles, scripts and pictures
from the page's own server are written into it. Whatever comes from elsewhere
is left out and reported.
"""

from __future__ import annotations

import base64
import html
import re
import urllib.parse
import urllib.request
from html.parser import HTMLParser

LONGEST = 20_000_000
CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)"'\s]*))\s*\)""")
CSS_IMPORT = re.compile(
    r"""@import\s+(?:url\()?\s*["']?([^"')\s;]+)["']?\s*\)?[^;]*;"""
)
CSS_BLOCK = re.compile(r"(<style\b[^>]*>)(.*?)(</style)", re.DOTALL | re.IGNORECASE)
IMPORTS = re.compile(r"""^\s*import\s*(?:[\w{*][^;]*?from\s*)?["']""", re.MULTILINE)


def fetch(url: str) -> tuple[bytes, str]:
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise ValueError(f"not a web address: {url}")
    request = urllib.request.Request(url, headers={"Accept": "text/html,*/*"})
    with urllib.request.urlopen(request, timeout=60) as reply:
        body = reply.read(LONGEST + 1)
        if len(body) > LONGEST:
            raise ValueError(f"{url} is larger than {LONGEST // 1_000_000} MB")
        return body, reply.headers.get("Content-Type") or "application/octet-stream"


class _Tags(HTMLParser):
    """Where the start tags are that name another file."""

    def __init__(self, text: str):
        super().__init__(convert_charrefs=True)
        self.starts = [0]
        for line in text.splitlines(keepends=True):
            self.starts.append(self.starts[-1] + len(line))
        self.found: list[tuple[int, str, str, dict[str, str]]] = []
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        row, column = self.getpos()
        told = {k: v or "" for k, v in attrs}
        raw = self.get_starttag_text() or ""
        self.found.append((self.starts[row - 1] + column, raw, tag, told))


class _Page:
    def __init__(self, url: str):
        self.url, self.notes = url, []

    def own(self, address: str, base: str) -> str | None:
        """The full address, if the page's own server has it."""
        full = urllib.parse.urljoin(base, address)
        here, there = map(urllib.parse.urlsplit, (self.url, full))
        if (here.scheme, here.netloc) == (there.scheme, there.netloc):
            return full
        self.notes.append(f"left out, from another server: {full}")
        return None

    def data(self, address: str, base: str) -> str:
        """A file as a `data:` address; what cannot be read becomes empty."""
        if address.startswith(("data:", "#")) or not address:
            return address
        if full := self.own(address, base):
            try:
                body, kind = fetch(full)
            except OSError as error:
                self.notes.append(f"left out, {error}: {full}")
            else:
                kind = kind.partition(";")[0]
                return f"data:{kind};base64,{base64.b64encode(body).decode()}"
        return "data:,"

    def text(self, address: str) -> tuple[str, str] | None:
        if full := self.own(address, self.url):
            try:
                return fetch(full)[0].decode(errors="replace"), full
            except OSError as error:
                self.notes.append(f"left out, {error}: {full}")
        return None

    def style(self, text: str, base: str, deep: int = 0) -> str:
        def imported(match):
            got = self.text(urllib.parse.urljoin(base, match[1])) if deep < 4 else None
            return self.style(*got, deep + 1) if got else ""

        def named(match):
            return f'url("{self.data(match[1] or match[2] or match[3] or "", base)}")'

        return CSS_URL.sub(named, CSS_IMPORT.sub(imported, text))

    def replaced(self, raw: str, tag: str, told: dict[str, str]) -> str:
        """The start tag as it stands in the frozen page."""
        rel = told.get("rel", "").lower().split()
        if tag == "link" and "stylesheet" in rel and told.get("href"):
            got = self.text(told["href"])
            media = told.get("media")
            head = f'<style media="{html.escape(media)}">' if media else "<style>"
            style = self.style(*got).replace("</style", "<\\/style") if got else ""
            return f"{head}{style}</style>"
        if tag == "link" and set(rel) & {
            "icon",
            "preload",
            "modulepreload",
            "manifest",
        }:
            return ""
        if tag == "base" or (tag == "meta" and "http-equiv" in told):
            return ""
        if tag == "script" and told.get("src"):
            got = self.text(told["src"])
            if got and IMPORTS.search(got[0]):
                self.notes.append(f"left out, it loads other scripts: {got[1]}")
                got = None
            kind = "module" if told.get("type") == "module" else "text/javascript"
            # An ordinary deferred script runs after the page is read, as a
            # module does and one written into the page would not.
            if "defer" in told or "async" in told:
                kind = "module"
            code = got[0].replace("</script", "<\\/script") if got else ""
            return f'<script type="{kind}">{code}'
        if tag in ("img", "source", "video", "audio") and told.get("src"):
            address = html.escape(self.data(told["src"], self.url))
            raw = _without(raw, "srcset")
            return re.sub(
                r"""(\ssrc\s*=\s*)("[^"]*"|'[^']*'|[^\s>]+)""",
                lambda m: f'{m[1]}"{address}"',
                raw,
                count=1,
                flags=re.IGNORECASE,
            )
        return raw


def _without(raw: str, name: str) -> str:
    pattern = rf"""\s{name}\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)"""
    return re.sub(pattern, "", raw, flags=re.IGNORECASE)


def page_from(url: str) -> tuple[bytes, str, list[str]]:
    """What is at `url` as bytes that stand alone, its type, and what of it
    was left out."""
    body, kind = fetch(url)
    if not kind.startswith("text/html"):
        return body, kind, []
    page = _Page(url)
    text = CSS_BLOCK.sub(
        lambda m: m[1] + page.style(m[2], url) + m[3], body.decode(errors="replace")
    )
    out, at = [], 0
    for start, raw, tag, told in _Tags(text).found:
        new = page.replaced(raw, tag, told)
        if new != raw:
            out += [text[at:start], new]
            at = start + len(raw)
    return "".join([*out, text[at:]]).encode(), "text/html", page.notes
