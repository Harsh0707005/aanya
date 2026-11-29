/**
 * Update a container to new HTML by changing only what differs.
 *
 * Replacing innerHTML on every update re-creates every node: animations that
 * play on insert (the answer's settle-in, work-log rows fading in, the live
 * dots) restart, images reload and the whole block visibly flickers. morph()
 * walks the old and new trees side by side and keeps every node that is the
 * same, edits text and attributes in place, and only inserts what's new.
 *
 * Returns the newly inserted top-level element nodes, so a caller can animate
 * just those.
 */
(function (root) {
  'use strict';

  function sameShell(a, b) {
    return a.nodeType === b.nodeType && a.nodeName === b.nodeName
      && (a.nodeType !== 1 || (a.getAttribute('class') || '') === (b.getAttribute('class') || ''));
  }

  function syncAttrs(from, to) {
    for (const { name } of [...to.attributes]) if (!from.hasAttribute(name)) to.removeAttribute(name);
    for (const { name, value } of [...from.attributes]) if (to.getAttribute(name) !== value) to.setAttribute(name, value);
  }

  function patch(cur, next) {
    if (cur.isEqualNode(next)) return;
    // A drawing the reader has zoomed or panned is left alone while its content is unchanged.
    if (cur.nodeType === 1 && next.nodeType === 1 && cur.classList.contains('dg-wrap') && next.classList.contains('dg-wrap')
      && cur.getAttribute('data-sig') && cur.getAttribute('data-sig') === next.getAttribute('data-sig')) return;
    if (cur.nodeType === 3 || cur.nodeType === 8) {
      if (cur.nodeValue !== next.nodeValue) cur.nodeValue = next.nodeValue;
      return;
    }
    syncAttrs(next, cur);
    // Media and form fields keep their own live state; replace them whole if they differ.
    if (/^(IMG|VIDEO|AUDIO|IFRAME|INPUT|TEXTAREA|SELECT|CANVAS|SVG)$/i.test(cur.nodeName)) {
      if (!cur.isEqualNode(next)) cur.replaceWith(next.cloneNode(true));
      return;
    }
    patchChildren(cur, [...next.childNodes]);
  }

  function patchChildren(parent, nextNodes) {
    const added = [];
    const cur = [...parent.childNodes];
    nextNodes.forEach((n, i) => {
      const c = cur[i];
      if (!c) {
        const node = n.cloneNode(true);
        parent.appendChild(node);
        if (node.nodeType === 1) added.push(node);
      } else if (sameShell(c, n)) {
        patch(c, n);
      } else {
        const node = n.cloneNode(true);
        parent.replaceChild(node, c);
        if (node.nodeType === 1) added.push(node);
      }
    });
    for (let i = cur.length - 1; i >= nextNodes.length; i--) cur[i].remove();
    return added;
  }

  function morph(el, html) {
    const tpl = document.createElement('template');
    tpl.innerHTML = html;
    return patchChildren(el, [...tpl.content.childNodes]);
  }

  /** Same, from a list of already-built nodes (keeps old nodes that are equal). */
  function morphNodes(el, nodes) {
    return patchChildren(el, nodes);
  }

  const api = { morph, morphNodes };
  root.AanyaMorph = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
