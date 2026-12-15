"""Commands that act on one page target: read, input, capture and transfer."""

from __future__ import annotations

import base64
import json
import re
import sys
import time
from importlib import resources
from pathlib import Path
from typing import Any

from . import cdp
from .cdp import TIMED_OUT, Failure, alternative, compact, dig, pretty, raw

PAGE_ID = re.compile(r"[A-F0-9]{32}")


def resolve(page: str) -> str:
    """A full target ID as given, otherwise the first title or URL match."""
    if not page:
        raise Failure("empty page id", 2)
    if PAGE_ID.fullmatch(page):
        return page
    try:
        pattern = re.compile(page, re.IGNORECASE)
        candidates = cdp.targets()
    except (re.error, Failure):
        return ""
    for target in candidates:
        if pattern.search(target.get("title") or "") or pattern.search(
            target.get("url") or ""
        ):
            return target.get("id") or ""
    return ""


def connect(page: str) -> tuple[str, str]:
    page_id = resolve(page)
    url = cdp.page_ws_url(page_id) if page_id else None
    if not url:
        raise Failure(f"page not found: {page_id}")
    return page_id, url


def evaluate_value(url: str, expression: str, **options: Any) -> Any:
    result = cdp.send_with_result(
        url,
        "Runtime.evaluate",
        {"expression": expression, "returnByValue": True, **options},
    )
    return dig(result, "result", "value")


def print_value(value: Any) -> None:
    """`jq -r '.result.value // empty'`."""
    if value is not None and value is not False:
        print(raw(value))


def number(value: float) -> int | float:
    return int(value) if float(value).is_integer() else value


def page_snapshot(page: str, max_text: int, max_elements: int) -> None:
    _, url = connect(page)
    script = (
        resources.files(__package__)
        .joinpath("snapshot.js")
        .read_text()
        .replace("__MAXT__", str(max_text))
        .replace("__MAXE__", str(max_elements))
    )
    print_value(evaluate_value(url, script))


KEYS = {
    "Enter": ("Enter", "Enter", 13, "\r"),
    "Return": ("Enter", "Enter", 13, "\r"),
    "Tab": ("Tab", "Tab", 9, ""),
    "Escape": ("Escape", "Escape", 27, ""),
    "Esc": ("Escape", "Escape", 27, ""),
    "Backspace": ("Backspace", "Backspace", 8, ""),
    "Delete": ("Delete", "Delete", 46, ""),
    "Space": (" ", "Space", 32, " "),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "Left": ("ArrowLeft", "ArrowLeft", 37, ""),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""),
    "Up": ("ArrowUp", "ArrowUp", 38, ""),
    "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
    "Right": ("ArrowRight", "ArrowRight", 39, ""),
    "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
    "Down": ("ArrowDown", "ArrowDown", 40, ""),
    "Home": ("Home", "Home", 36, ""),
    "End": ("End", "End", 35, ""),
    "PageUp": ("PageUp", "PageUp", 33, ""),
    "PageDown": ("PageDown", "PageDown", 34, ""),
}
MODIFIERS = {"alt": 1, "ctrl": 2, "control": 2, "meta": 4, "super": 4, "shift": 8}


def key(page: str, name: str, modifiers: list[str]) -> None:
    page_id, url = connect(page)
    mask = 0
    for modifier in modifiers:
        if modifier.lower() not in MODIFIERS:
            raise Failure(f"unknown modifier: {modifier}", 2)
        mask |= MODIFIERS[modifier.lower()]
    if name in KEYS:
        key_value, code, virtual, text = KEYS[name]
    elif len(name) == 1:
        upper = name.upper()
        key_value, code, virtual = name, f"Key{upper}", ord(upper)
        text = name if mask in (0, 8) else ""
    else:
        raise Failure(f"unsupported key: {name}", 2)
    with cdp.Session(url) as session:
        for kind in ("keyDown", "keyUp"):
            params = {
                "type": kind,
                "key": key_value,
                "code": code,
                "windowsVirtualKeyCode": virtual,
                "nativeVirtualKeyCode": virtual,
                "modifiers": mask,
            }
            if kind == "keyDown" and text:
                params["text"] = text
            session.result("Input.dispatchKeyEvent", params)
    print(
        compact({"id": page_id, "key": key_value, "modifiers": mask, "pressed": True})
    )


def download(page: str, source: str, out: Path) -> None:
    page_id, url = connect(page)
    expression = (
        f'fetch({json.dumps(source)}, {{credentials: "include"}}).then(async r => {{ '
        'const b = new Uint8Array(await r.arrayBuffer()); let s = ""; '
        "for (let i = 0; i < b.length; i++) s += String.fromCharCode(b[i]); "
        'return JSON.stringify({status: r.status, type: r.headers.get("content-type"), '
        "bytes: b.length, b64: btoa(s)}); })"
    )
    payload = evaluate_value(url, expression, awaitPromise=True)
    if not payload:
        raise Failure("download produced no payload")
    record = json.loads(payload)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(base64.b64decode(record.pop("b64")))
    print(compact({**record, "id": page_id, "url": source, "out": str(out)}))


def screenshot(
    page: str, form: str, quality: int, full_page: bool, out: Path | None
) -> None:
    _, url = connect(page)
    params: dict[str, Any] = {"format": form}
    if form != "png":
        params["quality"] = quality
    if full_page:
        params["captureBeyondViewport"] = True
    result = cdp.send_with_result(url, "Page.captureScreenshot", params)
    if not result.get("data"):
        raise Failure("screenshot failed")
    data = base64.b64decode(result["data"])
    if out is None:
        sys.stdout.buffer.write(data)
        sys.stdout.flush()
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    print(f"saved: {out} ({len(data)} bytes)")


def evaluate(page: str, expression: str, out: Path | None) -> None:
    """Await promises, allow gesture-gated APIs, and fail on exceptions.

    Exceptions arrive as exceptionDetails, which returnByValue alone would
    discard as a silent null.
    """
    _, url = connect(page)
    result = cdp.send_with_result(
        url,
        "Runtime.evaluate",
        {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
            "userGesture": True,
        },
    )
    if out is not None:
        out.write_text(pretty({"expression": expression, "result": result}) + "\n")
        print(f"saved: {out}")
        return
    details = result.get("exceptionDetails")
    if details not in (None, False):
        message = alternative(
            dig(details, "exception", "description"),
            details.get("text"),
            "evaluation failed",
        )
        line = details.get("lineNumber")
        if line is not None and line is not False:
            message += f"  (line {line})"
        raise Failure(message)
    print(
        raw(
            alternative(
                dig(result, "result", "value"),
                dig(result, "result", "description"),
                result,
            )
        )
    )


def network_log(page: str, seconds: float, pattern: str) -> None:
    """Network-domain requests and responses for a bounded window.

    Page-level fetch hooks miss requests issued before they install, other
    origins and non-fetch transports; the Network domain sees all of them.
    """
    _, url = connect(page)
    selected = re.compile(pattern) if pattern else None
    with cdp.Session(url) as session:
        socket = session.open(seconds)
        socket.send(
            json.dumps(
                {"id": cdp.next_request_id(), "method": "Network.enable", "params": {}}
            )
        )
        for message in session.events(seconds):
            params = message.get("params") or {}
            if message.get("method") == "Network.requestWillBeSent":
                request = params.get("request") or {}
                row = {
                    "phase": "request",
                    "method": request.get("method"),
                    "url": request.get("url"),
                    "type": params.get("type"),
                    "id": params.get("requestId"),
                }
            elif message.get("method") == "Network.responseReceived":
                response = params.get("response") or {}
                row = {
                    "phase": "response",
                    "status": response.get("status"),
                    "url": response.get("url"),
                    "mime": response.get("mimeType"),
                    "type": params.get("type"),
                    "id": params.get("requestId"),
                }
            else:
                continue
            if selected is None or selected.search(row["url"] or ""):
                print(compact(row), flush=True)


def navigate(page: str, target: str) -> None:
    _, url = connect(page)
    print(pretty(cdp.send_with_result(url, "Page.navigate", {"url": target})))


def reload(page: str) -> None:
    _, url = connect(page)
    print(pretty(cdp.send_with_result(url, "Page.reload")))


def inject_text(page: str, text: str, selector: str | None) -> None:
    """Insert text as browser-native editing: one operation, no clipboard."""
    _, url = connect(page)
    with cdp.Session(url) as session:
        if selector:
            # Fail before insertion if the field cannot receive focus.
            focused = session.result(
                "Runtime.evaluate",
                {
                    "expression": (
                        f"(()=>{{const e=document.querySelector({json.dumps(selector)});"
                        "if(!e)return false;e.focus();"
                        "return document.activeElement===e||e.contains(document.activeElement);})()"
                    ),
                    "returnByValue": True,
                },
            )
            if (
                dig(focused, "result", "value") is not True
                or focused.get("exceptionDetails") is not None
            ):
                raise Failure(f"text target could not be focused: {selector}")
        session.result("Input.insertText", {"text": text})
    print("ok")


# Viewport-relative coordinates: scroll first, refuse an obscured point.
CLICK_JS = """(selector => {
  const e = document.querySelector(selector);
  if (!e) return null;
  if (e.matches(":disabled") || e.getAttribute("aria-disabled") === "true")
    return {error: "element is disabled"};
  e.scrollIntoView({block: "center", inline: "center", behavior: "instant"});
  const r = e.getBoundingClientRect();
  if (!(r.width > 0 && r.height > 0)) return {error: "element has no visible box"};
  const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
  if (!hit || (hit !== e && !e.contains(hit))) return {error: "click point is obscured"};
  return {x: r.x, y: r.y, w: r.width, h: r.height};
})"""


def click(page: str, selector: str) -> None:
    _, url = connect(page)
    with cdp.Session(url) as session:
        box = dig(
            session.result(
                "Runtime.evaluate",
                {
                    "expression": f"{CLICK_JS}({json.dumps(selector)})",
                    "returnByValue": True,
                },
            ),
            "result",
            "value",
        )
        if box is None:
            raise Failure(f"element not found: {selector}")
        if box.get("error"):
            raise Failure(f"cannot click {selector}: {box['error']}")
        x = number(box["x"] + box["w"] / 2)
        y = number(box["y"] + box["h"] / 2)
        for kind in ("mousePressed", "mouseReleased"):
            session.result(
                "Input.dispatchMouseEvent",
                {"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1},
            )
    print(f"clicked: {selector} at ({x}, {y})")


def get_text(page: str, selector: str | None) -> None:
    _, url = connect(page)
    if selector:
        node = f"document.querySelector({json.dumps(selector)})"
        expression = f"{node}?.innerText ?? {node}?.textContent ?? ''"
    else:
        expression = "document.body?.innerText ?? document.body?.textContent ?? ''"
    print_value(evaluate_value(url, expression))


def get_html(page: str, selector: str | None, out: Path | None) -> None:
    _, url = connect(page)
    if selector:
        expression = f"document.querySelector({json.dumps(selector)})?.outerHTML ?? ''"
    else:
        expression = "document.documentElement?.outerHTML ?? ''"
    value = evaluate_value(url, expression)
    html = "" if value is None or value is False else raw(value)
    if out is not None:
        out.write_text(html + "\n")
        print(f"saved: {out}")
    else:
        print(html)


def fill_form(page: str, selector: str, value: str) -> None:
    """Set a field through the native setter so controlled inputs notice."""
    _, url = connect(page)
    expression = (
        f"((v)=>{{const e=document.querySelector({json.dumps(selector)});if(!e)return'NOT_FOUND';"
        "const n=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value');"
        "if(n&&n.set){n.set.call(e,v);}else{e.value=v;}"
        "e.dispatchEvent(new Event('input',{bubbles:true}));"
        "e.dispatchEvent(new Event('change',{bubbles:true}));return'OK';})"
        f"({json.dumps(value, ensure_ascii=False)})"
    )
    value = evaluate_value(url, expression)
    print("" if value is None or value is False else raw(value))


def upload_files(page: str, selector: str, files: list[str]) -> None:
    """Attach files to a file input without focus or a native picker."""
    paths = []
    for file in files:
        path = Path(file)
        if not path.is_file():
            raise Failure(f"upload file not found: {file}")
        paths.append(str(path.resolve()))
    page_id, url = connect(page)
    with cdp.Session(url) as session:
        try:
            resolved = session.request(
                "Runtime.evaluate",
                {"expression": f"document.querySelector({json.dumps(selector)})"},
            )
        except Failure as failure:
            cdp.warn(failure.message or "")
            raise Failure("CDP failed while resolving file input") from None
        object_id = dig(resolved, "result", "result", "objectId")
        if not object_id:
            raise Failure(f"file input selector did not resolve: {selector}")
        try:
            attached = session.request(
                "DOM.setFileInputFiles", {"objectId": object_id, "files": paths}
            )
        except Failure as failure:
            cdp.warn(failure.message or "")
            raise Failure("CDP failed while attaching files") from None
        if attached.get("error") not in (None, False):
            raise Failure(pretty(attached))
        try:
            dispatched = session.request(
                "Runtime.callFunctionOn",
                {
                    "objectId": object_id,
                    "functionDeclaration": (
                        'function(){this.dispatchEvent(new Event("input",{bubbles:true}));'
                        'this.dispatchEvent(new Event("change",{bubbles:true}));return this.files.length}'
                    ),
                    "returnByValue": True,
                },
            )
        except Failure as failure:
            cdp.warn(failure.message or "")
            raise Failure("CDP failed while dispatching file events") from None
    count = alternative(dig(dispatched, "result", "result", "value"), 0)
    print(compact({"id": page_id, "selector": selector, "attached": count}))


def await_expression(
    page: str, expression: str, timeout: int, interval_ms: int
) -> None:
    """Poll until the expression yields a value other than null, false, "" or 0."""
    _, url = connect(page)
    deadline = time.time() + timeout
    while True:
        value = evaluate_value(url, expression)
        text = "" if value is None or value is False else raw(value)
        if text not in ("null", "false", "", "0"):
            print(text)
            return
        if time.time() >= deadline:
            raise Failure(f"await timed out after {timeout}s", TIMED_OUT)
        time.sleep(interval_ms / 1000)


def wait_selector(page: str, selector: str, timeout: int, interval_ms: int) -> None:
    await_expression(
        page,
        f"document.querySelector({json.dumps(selector)}) !== null",
        timeout,
        interval_ms,
    )
