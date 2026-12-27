// Runs inside a frozen variant. It has no access to the page around it, so it
// tells that page where it is scrolled to and which reply key was pressed, and
// scrolls when asked.
(() => {
  const say = told => parent.postMessage({rank: 1, ...told}, "*");
  const room = node => node.scrollHeight - node.clientHeight;
  // Some pages scroll as a whole, some in a large part of them.
  function scroller() {
    const root = document.scrollingElement || document.documentElement;
    if (room(root) > 8) return root;
    const inner = [...document.querySelectorAll("*")].filter(node =>
      room(node) > 8 && /auto|scroll/.test(getComputedStyle(node).overflowY));
    return inner.sort((a, b) => b.clientWidth * b.clientHeight - a.clientWidth * a.clientHeight)[0] || root;
  }
  let moved = 0, waiting = false;
  addEventListener("scroll", () => {
    if (waiting || performance.now() - moved < 250) return;
    waiting = true;
    requestAnimationFrame(() => {
      waiting = false;
      const node = scroller();
      say({at: room(node) > 0 ? node.scrollTop / room(node) : 0});
    });
  }, {capture: true, passive: true});
  addEventListener("message", event => {
    if (event.source !== parent || typeof event.data?.to !== "number") return;
    const node = scroller();
    moved = performance.now();
    node.scrollTop = event.data.to * room(node);
  });
  addEventListener("keydown", event => {
    const writing = event.target.closest?.("input, textarea, select, [contenteditable]");
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || writing) return;
    if (/^[12tnsufr]$/i.test(event.key)) say({key: event.key.toLowerCase()});
  });
  // A frozen page leads nowhere.
  addEventListener("click", event => {
    const link = event.target.closest?.("a[href]");
    if (!link || event.defaultPrevented || link.getAttribute("href").startsWith("#")) return;
    event.preventDefault();
    say({link: link.href});
  });
  addEventListener("submit", event => event.preventDefault());
})();
