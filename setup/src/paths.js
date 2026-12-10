// SPDX-License-Identifier: AGPL-3.0-only
// Menu paths ("Settings ▸ Secrets") and other short UI references, written with menu() and kept whole on screen.
//
// Every one on the page is made by menu(), which also remembers it; keepWhole() (run on everything the page shows,
// by watchPaths() in main.js) puts each remembered path it finds in a text into <span class="ui-path">. style.css
// makes that span an inline-block whose items do not wrap: the path moves to the next line whole, and only one
// wider than the line breaks, and then right after a ▸, never inside an item. Text stays exactly as written
// (textContent, copy and paste). A literal ▸ anywhere else in setup/src is refused by test/paths.test.mjs.

export const SEP = ' ▸ ';
const known = new Set();

// menu('Settings', 'Secrets') -> 'Settings ▸ Secrets'. Also one item: menu('Gmail and Calendar') is kept whole too.
export function menu(...items) {
  const path = items.join(SEP);
  known.add(path);
  return path;
}

export function knownPaths() {
  return [...known].sort((a, b) => b.length - a.length);
}

const SKIP = 'code, pre, script, style, textarea, select, option, .ui-path';
const GLUE = '.,;:!?)';

// The first known path in TEXT at or after FROM, the longest of those starting there: [start, end] or null.
export function findPath(text, from = 0, paths = knownPaths()) {
  let best = null;
  for (const p of paths) {
    const i = text.indexOf(p, from);
    if (i >= 0 && (!best || i < best[0] || (i === best[0] && i + p.length > best[1]))) best = [i, i + p.length];
  }
  return best;
}

function pathSpan(text, doc) {
  const span = doc.createElement('span');
  span.className = 'ui-path';
  const parts = text.split(SEP);
  parts.forEach((part, i) => {
    const item = doc.createElement('span');
    item.className = 'ui-path-item';
    item.textContent = i < parts.length - 1 ? part + SEP.trimEnd() : part;
    span.append(item);
    if (i < parts.length - 1) span.append(doc.createTextNode(' '));
  });
  return span;
}

// Wrap every known path in the text nodes under ROOT (a text node or an element). Returns how many it wrapped.
export function keepWhole(root, doc = root.ownerDocument) {
  const paths = knownPaths();
  if (!paths.length || !root) return 0;
  const texts = [];
  if (root.nodeType === 3) texts.push(root);
  else if (root.nodeType === 1 && !root.closest(SKIP)) {
    const walker = doc.createTreeWalker(root, 4);
    for (let t = walker.nextNode(); t; t = walker.nextNode()) texts.push(t);
  }
  let wrapped = 0;
  for (const node of texts) {
    const parent = node.parentElement;
    if (!parent || parent.closest(SKIP) || !node.data.includes(SEP.trim())) continue;
    let rest = node;
    for (let found = findPath(rest.data, 0, paths); found; found = findPath(rest.data, 0, paths)) {
      let [start, end] = found;
      while (end < rest.data.length && GLUE.includes(rest.data.charAt(end))) end += 1;
      if (start > 0 && rest.data.charAt(start - 1) === '(') start -= 1;
      const pathNode = rest.splitText(start);
      rest = pathNode.splitText(end - start);
      const text = pathNode.data;
      const lead = text.startsWith('(') ? '(' : '';
      let cut = text.length;
      while (cut > lead.length && GLUE.includes(text.charAt(cut - 1))) cut -= 1;
      const trail = text.slice(cut);
      const core = text.slice(lead.length, cut);
      const span = pathSpan(core, doc);
      if (lead) span.firstChild.textContent = lead + span.firstChild.textContent;
      if (trail) span.lastChild.textContent += trail;
      pathNode.replaceWith(span);
      wrapped += 1;
    }
  }
  return wrapped;
}

// Keep every path under ROOT whole now and whenever the page changes (cards re-render their text freely).
export function watchPaths(root) {
  keepWhole(root);
  const observer = new MutationObserver((records) => {
    for (const r of records) {
      if (r.type === 'characterData') keepWhole(r.target);
      else for (const n of r.addedNodes) if (n.isConnected) keepWhole(n);
    }
  });
  observer.observe(root, { childList: true, subtree: true, characterData: true });
  return observer;
}
