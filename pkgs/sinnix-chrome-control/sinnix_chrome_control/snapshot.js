(() => {
  const MAXT = __MAXT__, MAXE = __MAXE__;
  const gen = (window.__sinnixGen = (window.__sinnixGen || 0) + 1);
  const sel = 'a[href],button,input,select,textarea,[role=button],[role=link],[role=textbox],[role=checkbox],[role=menuitem],[role=tab],[contenteditable=true],summary,[onclick]';
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const trim = (v, n) => String(v == null ? '' : v).trim().slice(0, n);
  const els = []; let n = 0;
  for (const e of document.querySelectorAll('[data-sinnix-ref]')) e.removeAttribute('data-sinnix-ref');
  for (const e of document.querySelectorAll(sel)) {
    if (!vis(e)) continue;
    if (n >= MAXE) break;
    n++;
    const ref = 'g' + gen + 'e' + n;
    e.setAttribute('data-sinnix-ref', ref);
    const r = e.getBoundingClientRect();
    els.push({
      ref, tag: e.tagName.toLowerCase(), type: e.getAttribute('type'), role: e.getAttribute('role'),
      name: trim(e.getAttribute('aria-label') || e.getAttribute('name') || e.getAttribute('placeholder'), 200),
      text: trim(e.innerText || e.textContent, 200), href: e.href || null,
      value: (e.tagName === 'INPUT' || e.tagName === 'TEXTAREA' || e.tagName === 'SELECT') ? trim(e.value, 200) : null,
      disabled: !!e.disabled,
      rect: { x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height) }
    });
  }
  const links = Array.from(document.querySelectorAll('a[href]')).slice(0, MAXE)
    .map(a => ({ text: trim(a.innerText, 200), href: a.href, ref: a.getAttribute('data-sinnix-ref') }));
  const forms = Array.from(document.forms).map((f, i) => ({
    index: i, id: f.id || null, name: f.getAttribute('name'), action: f.action || null, method: f.method || null,
    ref: f.getAttribute('data-sinnix-ref'),
    fields: Array.from(f.elements).filter(vis).slice(0, 100).map(e => ({
      ref: e.getAttribute('data-sinnix-ref'), tag: e.tagName.toLowerCase(), type: e.type || null,
      name: e.name || null, value: trim(e.value, 200)
    }))
  }));
  const body = (document.body && document.body.innerText) || '';
  return JSON.stringify({
    generation: gen, url: location.href, title: document.title, ready_state: document.readyState,
    text: body.slice(0, MAXT), text_truncated: body.length > MAXT, elements: els, links, forms
  });
})()
