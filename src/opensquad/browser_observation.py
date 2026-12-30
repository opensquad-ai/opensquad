"""Bounded, document-local browser observations for non-visual and visual agents."""

from __future__ import annotations

from typing import Any

# Keep actual nodes on the Playwright side. Re-running a selector (or using nth)
# after a re-render can silently click a different item. No attributes or scripts
# are installed in the site's DOM. Never read passwords or dump the document HTML.
_INSPECT = r"""
({previous, next, limit, query, textLimit}) => {
  const ids = previous?.ids || new WeakMap();
  const nodes = new Map();
  const clean = (v, n = 100) => String(v || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const selector = 'a[href],button,input:not([type=hidden]),textarea,select,summary,[contenteditable=true],'
    + '[role=button],[role=link],[role=checkbox],[role=radio],[role=combobox],[role=searchbox],'
    + '[role=textbox],[role=menuitem],[role=switch],[role=option],[role=tab],[role=slider],'
    + '[tabindex]:not([tabindex="-1"]),[onclick]';
  function describe(el) {
    const tag = el.localName;
    const type = el.type;
    const role = el.getAttribute('role') || ({a:'link', button:'button', select:'combobox',
      textarea:'textbox', summary:'button', input:({button:'button',submit:'button',reset:'button',
      checkbox:'checkbox',radio:'radio',range:'slider',search:'searchbox'})[type] || 'textbox'
    })[tag] || (el.isContentEditable ? 'textbox' : 'button');
    const labels = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
    const name = clean(el.getAttribute('aria-label') ||
      labels.map(id => el.getRootNode().getElementById(id)?.textContent).join(' ').trim() ||
      el.labels?.[0]?.innerText || el.alt ||
      (tag === 'input' && role === 'button' && ['button','submit','reset'].includes(type) ? el.value : '') ||
      (!['select','textarea','input'].includes(tag) && !el.isContentEditable ? el.innerText : '') ||
      el.title || el.placeholder || el.getAttribute('name') || el.id);
    return {role, name};
  }
  function signature(el) {
    const {role, name} = describe(el);
    return JSON.stringify([el.localName, el.type, el.id, el.getAttribute('name'), role, name, el.href]);
  }
  const elements = [], links = [], roots = [document];
  let scanned = 0, partial = false;
  outer: for (const root of roots) {
    for (const el of root.querySelectorAll('*')) {
      if (++scanned > 30000 || nodes.size >= 800) { partial = true; break outer; }
      if (el.shadowRoot) roots.push(el.shadowRoot);
      if (!el.matches(selector) || el.closest('[hidden],[inert],[aria-hidden="true"]')) continue;
      const rect = el.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0 || getComputedStyle(el).visibility !== 'visible') continue;
      const {role, name} = describe(el);
      if (links.length < 40 && el.localName === 'a' && /^(https?|file):/.test(el.href))
        links.push(el.href.slice(0, 512));
      const sig = signature(el);
      let id = ids.get(el);
      if (!id || id.sig !== sig) {
        id = {ref: 'e' + next++, sig};
        ids.set(el, id);
      }
      nodes.set(id.ref, {el, sig});
      if (query && ![role,name,el.placeholder,el.id].join(' ').toLowerCase().includes(query)) continue;
      const item = {ref:id.ref, role, name};
      if (el.matches(':focus')) item.focused = true;
      if (el.matches(':disabled,[aria-disabled=true]')) item.disabled = true;
      if (el.matches(':read-only') && el.readOnly) item.readonly = true;
      if (el.required || el.getAttribute('aria-required') === 'true') item.required = true;
      if (el.placeholder && el.placeholder !== name) item.placeholder = clean(el.placeholder);
      if (el.localName === 'input') item.type = el.type;
      if (el.localName === 'select') {
        item.options = Array.from(el.options).slice(0, 15).map(o => clean(o.label, 48));
        item.selected = clean(el.selectedOptions[0]?.label);
      }
      if (el.matches('input[type=checkbox],input[type=radio]')) item.checked = el.checked;
      for (const prop of ['checked','expanded','pressed','selected','invalid']) {
        const value = el.getAttribute('aria-' + prop);
        if (value !== null) item[prop] = clean(value, 16);
      }
      if (el.autocomplete?.match(/password|cc-|one-time-code/) || el.type === 'password')
        item.sensitive = true;
      if (rect.top >= innerHeight || rect.bottom <= 0 || rect.left >= innerWidth || rect.right <= 0)
        item.offscreen = true;
      elements.push(item);
    }
  }
  const score = i => i.focused ? -1 : i.offscreen ? 1 : 0;
  elements.sort((a,b) => score(a) - score(b));
  const body = document.body?.innerText || '';
  const data = {
    next, elements:elements.slice(0, limit), links,
    text:body.slice(0, textLimit).trim(), truncated:partial || body.length > textLimit,
    more:partial || elements.length > limit, scroll:{x:scrollX,y:scrollY,height:document.documentElement.scrollHeight}
  };
  return {ids, nodes, signature, data};
}
"""

_RESOLVE = """
(state, ref) => {
    const entry = state.nodes.get(ref);
    if (!entry || !entry.el.isConnected || entry.el.ownerDocument !== document ||
        state.signature(entry.el) !== entry.sig) return null;
    return entry.el;
}
"""


class PageObservation:
    def __init__(self) -> None:
        self._frames: dict[Any, Any] = {}
        self._next = 1

    def clear(self) -> None:
        for handle in self._frames.values():
            try:
                handle.dispose()
            except Exception:
                pass  # the document may already be gone
        self._frames.clear()

    def read(self, page: Any, *, brief: bool = False, query: str = "") -> dict[str, Any]:
        remaining = 1200 if brief else 20000
        limit = 16 if brief else 80
        texts: list[str] = []
        elements: list[dict[str, Any]] = []
        links: list[str] = []
        frames = page.frames[:12]
        more = truncated = len(frames) < len(page.frames)
        scroll = {}
        previous, self._frames = self._frames, {}
        for i, frame in enumerate(frames):
            old = previous.get(frame)
            args = {"previous": old, "next": self._next, "limit": limit, "query": query.lower(), "textLimit": remaining}
            try:
                try:
                    handle = frame.evaluate_handle(_INSPECT, args)
                except Exception:
                    if old is None:
                        raise
                    # A navigation destroyed the old execution context.
                    handle = frame.evaluate_handle(_INSPECT, {**args, "previous": None})
                self._frames[frame] = handle
                data = handle.evaluate("state => state.data")
            except Exception:
                truncated = True
                continue
            self._next = data["next"]
            if i == 0:
                scroll = data["scroll"]
            for item in data["elements"]:
                if i:
                    item["frame"] = i
                elements.append(item)
            links.extend(data["links"])
            texts.append(data["text"])
            remaining = max(0, remaining - len(data["text"]))
            more |= data["more"]
            truncated |= data["truncated"]
        for handle in previous.values():
            try:
                handle.dispose()
            except Exception:
                pass
        if not texts:
            raise RuntimeError("Page changed during observation. Read browser_snapshot again.")
        elements.sort(key=lambda item: (not item.get("focused"), bool(item.get("offscreen"))))
        result: dict[str, Any] = {
            "text": "\n".join(filter(None, texts)),
            "elements": elements[:limit],
            "scroll": scroll,
            "truncated": truncated,
            "more_elements": more or len(elements) > limit,
        }
        if not brief:
            result["links"] = links[:40]
        return result

    def resolve(self, page: Any, ref: str) -> Any:
        for frame, state in self._frames.items():
            if frame.page is not page or frame.is_detached():
                continue
            try:
                handle = state.evaluate_handle(_RESOLVE, ref.removeprefix("@"))
                element = handle.as_element()
                if element is not None:
                    return element
                handle.dispose()
            except Exception:
                continue
        raise ValueError("Stale element ref. Read browser_snapshot and choose a current ref.")
