"""sinnix-chrome-control: the command table, argument rules and target commands."""

from __future__ import annotations

import json
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

from . import cdp, pages
from .agent_window import agent_window
from .cdp import Failure, compact, pretty
from .compositor import toggle_agent_workspace

USAGE = """\
Usage: sinnix-chrome-control <command> [options]

Drives the operator's own Chrome, so the agent is authenticated wherever the
operator is. Do agent work in an `agent-window`, which is parked on a hidden
workspace (F7 shows it) and leaves the operator's tabs alone.

Commands:
  status                          Probe the browser
  agent-window [--url <url>]      Open a new window and park it on the hidden
                                  agent workspace; prints its page id
  toggle-agent-workspace          Switch to the agent workspace, or back to the
                                  previous workspace when already there
  list [--json]                   List all open pages (id, title, url, type)
  list-tabs [--json]              List only page-type targets
  page-snapshot <page_id> [--max-text <n>] [--max-elements <n>]
                                  JSON: url, title, text, links, forms and interactive
                                  elements tagged with data-sinnix-ref ids for this generation
  key <page_id> --key <Enter|Tab|Escape|...|single char> [--mod ctrl|shift|alt|meta ...]
                                  Press one key through CDP Input.dispatchKeyEvent
  download <page_id> --url <url> --out <file>
                                  Fetch a URL with the page's credentials into a local file
  info <page_id>                  Get detailed info for a page
  new-tab [--url <url>] [--background]
                                  Open a new tab without activating it when requested
  close <page_id>                 Close a page/tab
  activate <page_id>              Bring a page to the front
  load-extension --path <dir>     Runtime-load an unpacked extension into the selected browser

  screenshot <page_id> [--format png|jpeg] [--quality 80] [--full-page] [--out <file>]
                                  Take a screenshot of a page via CDP

  network-log <page_id> [--seconds 15] [--filter <regex>]
                                  Stream CDP Network request/response events

  evaluate <page_id> --js <javascript> [--out <file>]
                                  Evaluate JavaScript in a page, return result

  navigate <page_id> --url <url>  Navigate a page to a new URL
  reload <page_id>                Reload a page

  inject-text <page_id> (--text <text> | --text-file <path>) [--selector <css>]
                                  Insert UTF-8 text in one CDP operation, without changing the clipboard

  click <page_id> --selector <css>   Click an element matching CSS selector
  get-text <page_id> [--selector <css>]
                                  Get text content of the page or a specific element

  get-html <page_id> [--selector <css>] [--out <file>]
                                  Get inner or outer HTML of page/element

  fill-form <page_id> --selector <css> --value <text>
                                  Set the value of a form field and dispatch input event
  upload-files <page_id> --selector <css> --file <path> [--file <path> ...]
                                  Attach local files to a file input through CDP

  wait-selector <page_id> --selector <css> [--timeout-sec <n>] [--interval-ms <n>]
                                  Wait until an element matching CSS selector exists

  await <page_id> --js <javascript> [--timeout-sec <n>] [--interval-ms <n>]
                                  Poll a JS expression until it returns truthy

Environment: CDP_HOST, CDP_PORT, SINNIX_CDP_TIMEOUT_SEC (seconds per CDP
response, default 5), SINNIX_AGENT_BROWSER_WORKSPACE.

Examples:
  sinnix-chrome-control agent-window --url https://example.com
  sinnix-chrome-control list
  sinnix-chrome-control screenshot <id> --out /tmp/page.png
  sinnix-chrome-control evaluate <id> --js 'document.title'
  sinnix-chrome-control new-tab --background --url https://example.com
  sinnix-chrome-control upload-files <id> --selector 'input[type=file]' --file /path/to/report.md
  sinnix-chrome-control fill-form <id> --selector '#search' --value 'my query'
  sinnix-chrome-control inject-text <id> --selector '[contenteditable=true]' --text-file /path/to/prompt.txt
  sinnix-chrome-control click <id> --selector 'button.submit'
  sinnix-chrome-control navigate <id> --url 'https://example.com'
  sinnix-chrome-control load-extension --path ~/.local/share/polylogue/extension
"""

FLAG, VALUE, MANY = "flag", "value", "many"


def parse(
    arguments: list[str], options: dict[str, str], page: bool = True
) -> tuple[str, dict[str, Any]]:
    """Options anywhere, one positional page ID; the script's error texts."""
    page_id = ""
    values: dict[str, Any] = {
        name: [] for name, kind in options.items() if kind == MANY
    }
    rest = list(arguments)
    while rest:
        word = rest.pop(0)
        kind = options.get(word)
        if kind == FLAG:
            values[word] = True
        elif kind in (VALUE, MANY):
            if not rest or rest[0] == "":
                raise Failure(f"missing {word.removeprefix('--')}", 2)
            value = rest.pop(0)
            if kind == MANY:
                values[word].append(value)
            else:
                values[word] = value
        elif page and not page_id:
            page_id = word
        else:
            raise Failure(f"unknown arg: {word}", 2)
    return page_id, values


def integer(value: Any, name: str, default: int, minimum: int = 0) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except ValueError:
        number = minimum - 1
    if number < minimum:
        raise Failure(f"{name} must be an integer of at least {minimum}: {value}", 2)
    return number


def status() -> None:
    try:
        print(pretty(cdp.http_json("/json/version")))
    except Failure:
        raise Failure(f"unavailable: {cdp.base_url()}") from None


def list_targets(only_pages: bool, arguments: list[str]) -> None:
    as_json = bool(arguments) and arguments[0] == "--json"
    try:
        found = cdp.targets()
    except Failure:
        if as_json:
            raise
        print("PAGE_ID\tTITLE\tURL\tTYPE")
        raise Failure(None) from None
    if only_pages:
        found = [target for target in found if target.get("type") == "page"]
    if as_json:
        print(
            compact(
                [
                    {key: target.get(key) for key in ("id", "title", "url", "type")}
                    for target in found
                ]
            )
        )
        return
    print("PAGE_ID\tTITLE\tURL\tTYPE")
    for target in found:
        cells = [
            target.get("id"),
            (target.get("title") or "")[:80]
            if target.get("title") is not None
            else None,
            (target.get("url") or "")[:100] if target.get("url") is not None else None,
            target.get("type"),
        ]
        print("\t".join(_tsv(cell) for cell in cells))


def _tsv(value: Any) -> str:
    """jq's @tsv cell."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value)
    return (
        text.replace("\\", "\\\\")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


def info(arguments: list[str]) -> None:
    if not arguments:
        raise Failure("info requires page_id", 2)
    page_id = pages.resolve(arguments[0])
    found = cdp.targets(timeout=cdp.response_timeout())
    for target in found:
        if target.get("id") == page_id:
            print(pretty(target))
            return
    raise Failure(f"page not found: {page_id}")


def new_tab(arguments: list[str]) -> None:
    _, values = parse(arguments, {"--url": VALUE, "--background": FLAG}, page=False)
    url = values.get("--url", "about:blank")
    if values.get("--background"):
        response = cdp.send(
            cdp.browser_ws_url(),
            "Target.createTarget",
            {"url": url, "background": True},
        )
        if response.get("error") not in (None, False):
            raise Failure(pretty(response))
        print(
            pretty(
                {
                    "id": cdp.dig(response, "result", "targetId"),
                    "title": "",
                    "url": url,
                    "background": True,
                }
            )
        )
        return
    text = cdp.http(f"/json/new?{url}", method="PUT")
    try:
        created = json.loads(text)
    except ValueError:
        raise Failure(f"unexpected /json/new response: {text}") from None
    print(pretty({key: created.get(key) for key in ("id", "title", "url")}))


def close(arguments: list[str]) -> None:
    if not arguments:
        raise Failure("close requires page_id", 2)
    page_id = pages.resolve(arguments[0])
    cdp.http(f"/json/close/{urllib.parse.quote(page_id, safe='')}")
    for _ in range(50):
        listed = cdp.http_json("/json/list")
        if not any(target.get("id") == page_id for target in listed or []):
            print(compact({"id": page_id, "closed": True}))
            return
        time.sleep(0.1)
    raise Failure(f"CDP accepted close but target remained present: {page_id}")


def activate(arguments: list[str]) -> None:
    if not arguments:
        raise Failure("activate requires page_id", 2)
    page_id = pages.resolve(arguments[0])
    text = cdp.http(f"/json/activate/{urllib.parse.quote(page_id, safe='')}")
    try:
        print(pretty(json.loads(text)))
    except ValueError:
        print(text)


def load_extension(arguments: list[str]) -> None:
    _, values = parse(arguments, {"--path": VALUE}, page=False)
    path = values.get("--path")
    if not path:
        raise Failure("load-extension requires --path", 2)
    directory = Path(path)
    if not directory.is_dir():
        raise Failure(f"extension path is not a directory: {path}")
    if not (directory / "manifest.json").is_file():
        raise Failure(f"extension path has no manifest.json: {path}")
    response = cdp.send(cdp.browser_ws_url(), "Extensions.loadUnpacked", {"path": path})
    if response.get("error") not in (None, False):
        raise Failure(pretty(response))
    print(pretty({"id": cdp.dig(response, "result", "id"), "path": path}))


def page_command(name: str, arguments: list[str]) -> None:
    def need(page_id: str, *required: Any, message: str) -> None:
        if not page_id or not all(required):
            raise Failure(message, 2)

    if name == "page-snapshot":
        page, v = parse(arguments, {"--max-text": VALUE, "--max-elements": VALUE})
        need(page, message="page-snapshot requires page_id")
        pages.page_snapshot(
            page,
            integer(v.get("--max-text"), "--max-text", 20000),
            integer(v.get("--max-elements"), "--max-elements", 300),
        )
    elif name == "key":
        page, v = parse(arguments, {"--key": VALUE, "--mod": MANY})
        need(page, v.get("--key"), message="key requires page_id and --key")
        pages.key(page, v["--key"], v["--mod"])
    elif name == "download":
        page, v = parse(arguments, {"--url": VALUE, "--out": VALUE})
        need(
            page,
            v.get("--url"),
            v.get("--out"),
            message="download requires page_id, --url and --out",
        )
        pages.download(page, v["--url"], Path(v["--out"]))
    elif name == "screenshot":
        page, v = parse(
            arguments,
            {
                "--format": VALUE,
                "--quality": VALUE,
                "--full-page": FLAG,
                "--out": VALUE,
            },
        )
        need(page, message="screenshot requires page_id")
        out = v.get("--out")
        pages.screenshot(
            page,
            v.get("--format", "png"),
            integer(v.get("--quality"), "--quality", 80),
            bool(v.get("--full-page")),
            Path(out) if out else None,
        )
    elif name == "evaluate":
        page, v = parse(arguments, {"--js": VALUE, "--out": VALUE})
        need(page, v.get("--js"), message="evaluate requires page_id and --js")
        out = v.get("--out")
        pages.evaluate(page, v["--js"], Path(out) if out else None)
    elif name == "network-log":
        page, v = parse(arguments, {"--seconds": VALUE, "--filter": VALUE})
        need(page, message="network-log requires page_id")
        pages.network_log(
            page, integer(v.get("--seconds"), "--seconds", 15), v.get("--filter", "")
        )
    elif name == "navigate":
        page, v = parse(arguments, {"--url": VALUE})
        need(page, v.get("--url"), message="navigate requires page_id and --url")
        pages.navigate(page, v["--url"])
    elif name == "reload":
        if not arguments:
            raise Failure("reload requires page_id", 2)
        pages.reload(arguments[0])
    elif name == "inject-text":
        page, v = parse(
            arguments, {"--text": VALUE, "--text-file": VALUE, "--selector": VALUE}
        )
        if not page or (("--text" in v) == ("--text-file" in v)):
            raise Failure(
                "inject-text requires page_id and exactly one of --text or --text-file",
                2,
            )
        if "--text-file" in v:
            path = Path(v["--text-file"])
            try:
                text = path.read_text(encoding="utf-8") if path.is_file() else ""
            except OSError:
                text = ""
            if not text:
                raise Failure(f"text file must be a readable, nonempty file: {path}", 2)
        else:
            text = v["--text"]
        pages.inject_text(page, text, v.get("--selector"))
    elif name == "click":
        page, v = parse(arguments, {"--selector": VALUE})
        need(page, v.get("--selector"), message="click requires page_id and --selector")
        pages.click(page, v["--selector"])
    elif name == "get-text":
        page, v = parse(arguments, {"--selector": VALUE})
        need(page, message="get-text requires page_id")
        pages.get_text(page, v.get("--selector"))
    elif name == "get-html":
        page, v = parse(arguments, {"--selector": VALUE, "--out": VALUE})
        need(page, message="get-html requires page_id")
        out = v.get("--out")
        pages.get_html(page, v.get("--selector"), Path(out) if out else None)
    elif name == "fill-form":
        page, v = parse(arguments, {"--selector": VALUE, "--value": VALUE})
        need(
            page,
            v.get("--selector"),
            v.get("--value"),
            message="fill-form requires page_id, --selector, --value",
        )
        pages.fill_form(page, v["--selector"], v["--value"])
    elif name == "upload-files":
        page, v = parse(arguments, {"--selector": VALUE, "--file": MANY})
        need(
            page,
            v.get("--selector"),
            v["--file"],
            message="upload-files requires page_id, --selector, and at least one --file",
        )
        pages.upload_files(page, v["--selector"], v["--file"])
    elif name in ("wait-selector", "await"):
        field = "--selector" if name == "wait-selector" else "--js"
        page, v = parse(
            arguments, {field: VALUE, "--timeout-sec": VALUE, "--interval-ms": VALUE}
        )
        need(page, v.get(field), message=f"{name} requires page_id and {field}")
        timeout = integer(v.get("--timeout-sec"), "--timeout-sec", 30)
        interval = integer(v.get("--interval-ms"), "--interval-ms", 500)
        if name == "await":
            pages.await_expression(page, v["--js"], timeout, interval)
        else:
            pages.wait_selector(page, v["--selector"], timeout, interval)


PAGE_COMMANDS = {
    "page-snapshot",
    "key",
    "download",
    "screenshot",
    "evaluate",
    "network-log",
    "navigate",
    "reload",
    "inject-text",
    "click",
    "get-text",
    "get-html",
    "fill-form",
    "upload-files",
    "wait-selector",
    "await",
}


def run(argv: list[str]) -> None:
    cdp.response_timeout()
    while argv and argv[0] in ("--help", "-h"):
        print(USAGE, end="")
        return
    command, arguments = (argv[0], argv[1:]) if argv else ("", [])
    if command in ("help", ""):
        print(USAGE, end="")
    elif command == "status":
        status()
    elif command == "agent-window":
        _, values = parse(arguments, {"--url": VALUE}, page=False)
        agent_window(values.get("--url", "about:blank"))
    elif command == "toggle-agent-workspace":
        toggle_agent_workspace()
    elif command in ("list", "list-tabs"):
        list_targets(command == "list-tabs", arguments)
    elif command == "info":
        info(arguments)
    elif command == "new-tab":
        new_tab(arguments)
    elif command == "close":
        close(arguments)
    elif command == "activate":
        activate(arguments)
    elif command == "load-extension":
        load_extension(arguments)
    elif command in PAGE_COMMANDS:
        page_command(command, arguments)
    else:
        print(f"unknown command: {command}", file=sys.stderr)
        print(USAGE, end="", file=sys.stderr)
        raise Failure(None, 2)


def main(argv: list[str] | None = None) -> int:
    try:
        run(sys.argv[1:] if argv is None else argv)
    except Failure as failure:
        if failure.message:
            print(failure.message, file=sys.stderr, flush=True)
        return failure.status
    except BrokenPipeError:
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
