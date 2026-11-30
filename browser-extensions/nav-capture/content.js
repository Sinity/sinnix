// sinnix-capture-browser-nav content script.
//
// Records every link the operator follows -- plain click, ctrl+click or
// middle click -- as an origin edge {source, target, anchor_text}, so "how did
// I get here" works whichever gesture opened the link. Purely observational:
// it never prevents the browser's own handling of the click.

function nearestAnchor(node) {
  while (node && node.tagName !== "A") node = node.parentElement;
  return node;
}

let contextLink = null;

function edgePayload(anchor) {
  return {
    source_url: location.href,
    source_title: document.title,
    target_url: anchor.href,
    anchor_text: (anchor.textContent || "").trim().slice(0, 500),
    ts: Date.now() / 1000,
  };
}

function captureLink(payload) {
  const capture_id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
  // Chrome's storage service accepts the observation even when navigation
  // tears down this page before the extension worker has started.
  try {
    chrome.storage.local.set({ [`link:${capture_id}`]: { ...payload, capture_id } }).catch(() => {});
  } catch {
    // The extension may have been reloaded since this document opened.
  }
}

document.addEventListener(
  "contextmenu",
  (ev) => {
    if (!ev.isTrusted) return; // Page-generated events are not operator input.
    const a = nearestAnchor(ev.target);
    contextLink = a && a.href ? edgePayload(a) : null;
  },
  { capture: true }
);

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message?.type !== "link-context") return;
  sendResponse(contextLink || {});
});

document.addEventListener(
  "click",
  (ev) => {
    if (!ev.isTrusted) return; // Page-generated events are not operator input.
    const a = nearestAnchor(ev.target);
    if (!a || !a.href) return;
    captureLink({ ...edgePayload(a), trigger: "click" });
  },
  { capture: true }
);

document.addEventListener(
  "auxclick",
  (ev) => {
    if (!ev.isTrusted) return; // Page-generated events are not operator input.
    if (ev.button !== 1) return; // middle button only
    const a = nearestAnchor(ev.target);
    if (!a || !a.href) return;
    captureLink({ ...edgePayload(a), trigger: "middle-click" });
  },
  { capture: true }
);
