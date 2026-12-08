// CGPA isolated-world script. Runs in a CDP isolated world ("cgpa"), so page scripts cannot read its
// state or tamper with the built-ins it captured at document start.
(() => {
  if (globalThis.__cgpa) return;

  const matches = Element.prototype.matches;
  const getComputedStyleFn = globalThis.getComputedStyle;
  const nowFn = performance.now.bind(performance);
  const addListener = EventTarget.prototype.addEventListener;
  const rectOf = Element.prototype.getBoundingClientRect;

  // Elements an agent may target. A <label> forwards activation to its control (handled separately).
  const INTERACTIVE = [
    'a[href]', 'area[href]', 'button', 'input:not([type=hidden])', 'select', 'textarea', 'summary', 'option',
    '[contenteditable=""]', '[contenteditable="true"]',
    '[role=button]', '[role=link]', '[role=checkbox]', '[role=radio]', '[role=switch]', '[role=tab]',
    '[role=menuitem]', '[role=menuitemcheckbox]', '[role=menuitemradio]', '[role=option]', '[role=combobox]',
    '[role=textbox]', '[role=searchbox]', '[role=slider]', '[role=spinbutton]', '[role=treeitem]',
  ].join(',');
  const FORM_ACTION = new Set(['submit', 'reset', 'image']);

  // Composed parent within one document: hops from a shadow root to its host.
  function up(n) {
    const p = n && n.parentNode;
    if (!p) return null;
    if (p.nodeType === 11 && p.host) return p.host;
    return p;
  }
  // The element a node belongs to. A hit test can return a CSS pseudo-element (::before/::after), which is
  // not a Node: it belongs to its originating element.
  function elementOf(n) {
    if (!n) return null;
    if (n.nodeType === 1) return n;
    if (n.nodeType === undefined && n.element && n.element.nodeType === 1) return n.element;
    return up(n);
  }

  // True if a click on e runs a browser default action (Chrome, measured): follow a link, toggle a box,
  // submit or reset a form, focus a field, open a picker. A <button> without a form, an input of type
  // button, and ARIA widgets have none: the click passes up to the nearest ancestor that has one.
  function hasDefaultAction(e) {
    const tag = e.localName;
    if (tag === 'a' || tag === 'area') return e.hasAttribute('href');
    if (tag === 'button') return !!e.form && FORM_ACTION.has(e.type);
    if (tag === 'input') return e.type === 'button' ? false : FORM_ACTION.has(e.type) ? !!e.form : true;
    if (tag === 'select' || tag === 'textarea' || tag === 'summary' || tag === 'option') return true;
    return e.isContentEditable === true && matches.call(e, INTERACTIVE);
  }

  // True if `inner` covers most of `outer`: it is the outer control's body, not a separate control in it.
  function fills(inner, outer) {
    const a = rectOf.call(inner), b = rectOf.call(outer);
    const w = Math.min(a.right, b.right) - Math.max(a.left, b.left);
    const h = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
    const area = b.width * b.height;
    return area > 0 && w > 0 && h > 0 && w * h >= 0.8 * area;
  }

  // The control a click on n would activate, or null if none. Walk up to the nearest element with a default
  // action; a scripted control on the way (formless button, ARIA widget) wins only if it is a distinct part
  // of that element (e.g. a small "save" button on a card link), not its whole body. Scripted controls nested
  // in each other with the inner one filling the outer (Twitch: <button><button>) are one control: the click
  // bubbles to both, and it is named for the outermost.
  function activation(n) {
    let inner = null, outer = null, extending = true;
    for (let e = elementOf(n); e && e.nodeType === 1; e = up(e)) {
      if (e.localName === 'label') {
        const c = e.control;
        if (c) return inner && !fills(inner, e) ? outer : c;
        continue;
      }
      if (!matches.call(e, INTERACTIVE)) continue;
      if (hasDefaultAction(e)) return inner && !fills(inner, e) ? outer : e;
      if (!inner) inner = outer = e;
      else if (extending && fills(inner, e)) outer = e;
      else extending = false;
    }
    return outer;
  }

  // True if n is anc or lies below it in the composed tree.
  function composedContains(anc, n) {
    for (let e = n; e; e = up(e)) if (e === anc) return true;
    return false;
  }

  // True if `host` is a shadow host whose (possibly closed) shadow tree contains `inner`.
  function insideShadowOf(host, inner) {
    let crossed = false;
    for (let e = inner; e; ) {
      const p = e.parentNode;
      if (!p) return false;
      if (p.nodeType === 11 && p.host) { crossed = true; e = p.host; } else { e = p; }
      if (e === host) return crossed;
    }
    return false;
  }

  function effectiveOpacity(el) {
    let op = 1;
    for (let e = elementOf(el); e && e.nodeType === 1; e = up(e)) {
      const s = getComputedStyleFn(e);
      if (s.display === 'none' || s.visibility === 'hidden' || s.visibility === 'collapse') return 0;
      op *= parseFloat(s.opacity);
    }
    return op;
  }

  // The part of the viewport where el can be seen through its ancestors' overflow clipping (padding boxes of
  // ancestors with overflow other than visible), in this frame's viewport coordinates, or null if none clips it.
  // An absolutely positioned element escapes clipping ancestors below its containing block; a fixed one, all.
  // html and body are skipped: their overflow applies to the viewport, which CGPA checks separately.
  function clipRect(el) {
    const e = elementOf(el);
    if (!e) return null;
    let pos = getComputedStyleFn(e).position;
    if (pos === 'fixed') return null;
    let skip = pos === 'absolute';
    let x0 = -Infinity, y0 = -Infinity, x1 = Infinity, y1 = Infinity, clipped = false;
    const root = e.ownerDocument.documentElement, body = e.ownerDocument.body;
    for (let a = up(e); a && a.nodeType === 1 && a !== root && a !== body; a = up(a)) {
      const s = getComputedStyleFn(a);
      const positioned = s.position !== 'static' || s.transform !== 'none';
      if (skip && !positioned) continue;
      skip = false;
      if (s.overflowX !== 'visible' || s.overflowY !== 'visible') {
        const r = rectOf.call(a);
        const l = r.left + a.clientLeft, t = r.top + a.clientTop;
        x0 = Math.max(x0, l); y0 = Math.max(y0, t);
        x1 = Math.min(x1, l + a.clientWidth); y1 = Math.min(y1, t + a.clientHeight);
        clipped = true;
      }
      if (s.position === 'fixed') break;
      if (s.position === 'absolute') skip = true;
    }
    return clipped ? [x0, y0, x1, y1] : null;
  }

  // For an invisible target (opacity below the threshold): is what is drawn under its click point (x, y) its own
  // stand-in? Returns null if so: its <label>, or a visible element that is neither an ancestor nor a control (the
  // styled circle of a custom radio). Otherwise a reason: any other visible control anywhere in the stack under the
  // point (an invisible button over a visible one is clickjacking), or nothing visible at all.
  // Only in a top-level document: in a subframe the pixels under a transparent frame belong to another document.
  // Limitation: elementsFromPoint skips pointer-events:none elements, so a decoy made inert is not seen here (stage 3
  // still reads its text).
  function beneath(el, x, y, minOpacity) {
    const e = elementOf(el);
    if (!e) return 'no element';
    if (globalThis.top !== globalThis) return 'in a subframe';
    let standIn = false;
    for (const b of e.ownerDocument.elementsFromPoint(x, y)) {
      if (composedContains(e, b)) continue;
      const anc = composedContains(b, e);
      const a = activation(b);
      if (a === e) { standIn = true; continue; }
      if (anc) continue;
      if (effectiveOpacity(b) < minOpacity) continue;
      if (a !== null) return describe(b);
      standIn = true;
    }
    return standIn ? null : 'nothing visible';
  }

  // True if a click on n would activate a control lying wholly inside rect [x0, y0, x1, y1] (a clear button or
  // a search icon inside a text field), in this frame's viewport coordinates.
  function adornmentWithin(n, x0, y0, x1, y1) {
    const a = activation(n);
    if (!a) return false;
    const r = rectOf.call(a);
    return r.width > 0 && r.left >= x0 - 1 && r.top >= y0 - 1 && r.right <= x1 + 1 && r.bottom <= y1 + 1;
  }

  // Controls drawn wholly inside the target's box but not part of it (a search field's own button): their text is
  // theirs, not the target's label. [l, t, r, b] in the target frame's viewport.
  const CONTROL_SEL = 'a[href],button,input,select,textarea,summary,[role=button],[role=link],[role=checkbox],' +
    '[role=radio],[role=switch],[role=tab],[role=menuitem],[role=option]';
  function adornmentRects(t) {
    const me = activation(t) || t, r0 = rectOf.call(t), out = [];
    for (const e of t.getRootNode().querySelectorAll(CONTROL_SEL)) {
      if (e === t || e === me || activation(e) !== e || composedContains(e, t)) continue;
      const r = rectOf.call(e);
      if (r.width < 1 || r.height < 1 || r.width * r.height >= 0.8 * r0.width * r0.height) continue;
      if (r.left >= r0.left - 1 && r.top >= r0.top - 1 && r.right <= r0.right + 1 && r.bottom <= r0.bottom + 1) {
        out.push([r.left, r.top, r.right, r.bottom]);
        if (out.length >= 20) break;
      }
    }
    return out;
  }

  // What pressing `key` would activate, from the focused element: {node, how} where node is the control (or null),
  // or {ambiguous: [names]} for Enter in a form field when the form has several submit buttons (implicit submission
  // then sends the first one in tree order, whatever is drawn first).
  const TEXTY = new Set(['text', 'search', 'email', 'url', 'tel', 'password', 'number', 'date', 'time',
                         'datetime-local', 'month', 'week']);
  function isSubmit(e) {
    return (e.localName === 'button' && e.type === 'submit') ||
           (e.localName === 'input' && (e.type === 'submit' || e.type === 'image'));
  }
  function keyTarget(key) {
    const a = deepActiveElement();
    if (!a || a === document.body || a === document.documentElement) return {node: null, how: 'nothing focused'};
    const enter = key === 'Enter', space = key === ' ' || key === 'Space';
    if (!enter && !space) return {node: null, how: 'not an activation key'};
    if (a.localName === 'iframe' || a.localName === 'frame') return {node: null, how: 'frame'};
    if (a.localName === 'textarea' || a.isContentEditable) return {node: null, how: 'text editing'};
    if (a.localName === 'input' && TEXTY.has(a.type)) {
      if (!enter || !a.form) return {node: null, how: 'text field'};
      const subs = Array.from(a.form.elements).filter(isSubmit);
      if (subs.length > 1) {
        const names = subs.map(b => (b.getAttribute('aria-label') || (b.localName === 'input' ? b.value : b.textContent) || '').replace(/\s+/g, ' ').trim());
        return {ambiguous: names, node: subs[0], how: 'implicit submission'};
      }
      return {node: subs[0] || null, how: 'implicit submission'};
    }
    const act = activation(a);
    if (act && (enter ? (act.localName !== 'input' || !['checkbox', 'radio'].includes(act.type)) : true)) {
      return {node: act, how: enter ? 'Enter on the focused control' : 'Space on the focused control'};
    }
    return {node: null, how: 'no control focused'};
  }

  function deepActiveElement() {
    let a = document.activeElement;
    while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement;
    return a;
  }

  function describe(n) {
    const e = elementOf(n);
    if (!e) return String(n && n.nodeName);
    const id = e.id ? '#' + e.id : '';
    const text = (e.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 40);
    return `<${e.localName}${id}> ${text}`;
  }

  // ---- Dispatch fence --------------------------------------------------------------------------
  // While armed, every trusted pointer (or input) event in this frame must land on the armed target.
  // Any other target is cancelled before page listeners run (the listener is registered at document start).
  const POINTER = new Set(['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click', 'auxclick', 'dblclick', 'contextmenu']);
  const INPUT = new Set(['keydown', 'keypress', 'beforeinput', 'input', 'keyup']);
  let armed = null;   // {expect, expectA, deadline, kind, id}
  let log = [];
  let seq = 0;
  const WORLD = Math.random().toString(36).slice(2);
  const stringify = JSON.stringify;
  // Each decision also leaves the page at once through a CDP binding (added by CGPA for this world only), so it
  // survives the navigation a correct click often causes. The in-page log is the fallback.
  function report(entry) {
    try { const f = globalThis.__cgpaFence; if (typeof f === 'function') f(stringify(entry)); } catch (_) {}
  }

  function fence(e) {
    if (!armed || !e.isTrusted) return;
    if (nowFn() > armed.deadline) { armed = null; return; }
    if (!(armed.kind === 'pointer' ? POINTER : INPUT).has(e.type)) return;
    const t = e.composedPath()[0];
    let ok = false;
    if (armed.expect) {
      if (armed.kind === 'input') {
        ok = t === armed.expect || composedContains(armed.expect, t) || insideShadowOf(t, armed.expect);
      } else {
        const a = activation(t);
        ok = (armed.expectA !== null && a === armed.expectA)
          || (armed.expectA === null && a === null && composedContains(armed.expect, t))
          || insideShadowOf(t, armed.expect);
      }
    }
    const entry = {type: e.type, ok, target: describe(t), arm: armed.id, world: WORLD, seq: ++seq};
    log.push(entry);
    report(entry);
    if (!ok) { e.preventDefault(); e.stopImmediatePropagation(); }
  }
  for (const type of [...POINTER, ...INPUT]) addListener.call(globalThis, type, fence, {capture: true});

  globalThis.__cgpa = {
    activation, composedContains, effectiveOpacity, deepActiveElement, describe, insideShadowOf,
    clipRect, beneath, adornmentWithin, adornmentRects, keyTarget,
    ownedBy(doc) { return this.ownerDocument === doc; },
    arm(expect, ttlMs, kind, id) {
      armed = {expect, expectA: expect ? activation(expect) : null, deadline: nowFn() + ttlMs, kind, id};
      log = [];
    },
    disarm() { armed = null; const l = log; log = []; return l; },
    extend(id, ttlMs) { if (armed && armed.id === id) armed.deadline = nowFn() + ttlMs; },
  };
})();
