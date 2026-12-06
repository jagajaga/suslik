// SPDX-License-Identifier: AGPL-3.0-only
// Lint: the page's code must not be able to reach the network on its own. Only
// src/gate-host.js may call fetch (and use prototype/defineProperty to lock the network down);
// links.js may make anchors and navigate; ui.js inputs; qr.js SVG.
//   node setup/check-network.mjs [--root DIR] [files...]   exit 1 and `file:line: rule` lines
//
// The JS rules run on a token stream (comments, strings and template literals are tokenised, so
// their contents are free and rules work across line breaks). Fail closed, no guessing:
//  - outside vendor/, regex literals are banned (write `new RegExp('...')`): a `/` is division
//    only after a name (a non-keyword identifier, or any word after `.`/`?.`, but not a label
//    after break/continue), number, string, template or `]`; anywhere else it is a violation;
//  - \r, U+2028 and U+2029 are rejected (they end a // comment in JS but not here);
//  - a `[` in member or computed-key position (after a name, number, string, `)`, `]`, `}`,
//    template, `?.`, `of` used as a binding, or after `{`/`,` when the innermost open bracket
//    is a `{` that is not a block) must hold only a single identifier, number, plain
//    non-banned string or `id++`, or a comma list of them; a `[` anywhere else starts an array
//    literal and is free (its contents are checked token by token like any other code). `of`
//    is the for-of keyword only inside `(` after a name, `]` or `}` on the same line;
//  - vendor/ is tokenised with a regex heuristic, and only for files whose sha256 matches the
//    pinned list in vendor/coaurora/VERSION, so the heuristic sees only reviewed bytes.
//
// Stated limit: a banned name reached through an alias and a variable index
// (`const k = 'fetch'; g[k]()`) is not visible to a lint. It is closed at run time, where
// src/gate-host.js neuters the network globals before any other page code runs.
import { createHash } from 'node:crypto';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join, relative, resolve } from 'node:path';

const here = import.meta.dirname;
const SVG_NS = 'http://www.w3.org/2000/svg';
// Literal tags page code may create. `input` only in src/ui.js, `a` only in src/links.js.
const ALLOWED_TAGS = new Set([
  'div', 'span', 'p', 'section', 'header', 'footer', 'main', 'h1', 'h2', 'h3', 'ul', 'ol', 'li',
  'button', 'label', 'select', 'option', 'textarea', 'pre', 'code', 'strong', 'em', 'small',
  'canvas', 'details', 'summary', 'fieldset', 'legend',
  // a line-break opportunity in a long command (ui.js codeBlock): no attribute, no content, nothing to load
  'wbr',
]);
const SVG_TAGS = new Set(['svg', 'rect', 'path', 'g']);
const BAD_ATTRS = new Set(['src', 'href', 'action', 'formaction', 'srcset', 'poster', 'data', 'ping', 'xlink:href']);
const URL_PARTS = new Set(['host', 'hostname', 'pathname', 'search', 'protocol', 'port', 'hash']);

// --- tokenizer ------------------------------------------------------------------------------

const PUNCT = ['>>>=', '...', '===', '!==', '**=', '<<=', '>>=', '>>>', '&&=', '||=', '??=', '=>', '==', '!=', '<=', '>=',
  '&&', '||', '??', '?.', '++', '--', '+=', '-=', '*=', '/=', '%=', '&=', '|=', '^=', '**', '<<', '>>'];
const ASSIGN = new Set(['=', '+=', '-=', '*=', '/=', '%=', '**=', '||=', '&&=', '??=', '<<=', '>>=', '>>>=', '&=', '|=', '^=']);
const KEYWORDS = new Set(['default', 'const', 'let', 'var', 'return', 'typeof', 'instanceof', 'in', 'of', 'new', 'delete', 'void', 'throw', 'case', 'do', 'else', 'yield', 'await',
  'extends', 'break', 'continue', 'debugger']);
// A `{` after these opens a block, never an object literal or pattern.
const BLOCK_AFTER = new Set(['else', 'do', 'try', 'finally']);
const isP = (t, v) => t?.type === 'punct' && t.value === v;
// toks[j] is an identifier that names a value: not a keyword, or any word after `.`/`?.`.
const isName = (toks, j) => toks[j]?.type === 'id'
  && (!KEYWORDS.has(toks[j].value) || isP(toks[j - 1], '.') || isP(toks[j - 1], '?.'));
const OPENERS = new Set(['(', '[', '{', '${']);
const ID_START = /[\p{ID_Start}$_]/u, ID_PART = /[\p{ID_Continue}$‌‍]/u;

export function tokenize(src, strict = true) {
  const toks = [], errors = [];
  let i = 0, line = 1;
  const ch = () => String.fromCodePoint(src.codePointAt(i));
  // Each token records the innermost bracket token open before it (`(`, `[`, `{` or `${`), or
  // null. A `{` records whether it opens a block (after `)`, `=>`, else, do, try, finally).
  const stack = [];
  const push = (type, value, at) => {
    const prev = toks[toks.length - 1];
    const tok = { type, value, line: at, inner: stack.at(-1) ?? null };
    if (isP(tok, '{')) {
      tok.block = isP(prev, ')') || isP(prev, '=>')
        || (prev?.type === 'id' && BLOCK_AFTER.has(prev.value) && !isP(toks[toks.length - 2], '.') && !isP(toks[toks.length - 2], '?.'));
    }
    toks.push(tok);
    if (type !== 'punct') return;
    if (OPENERS.has(value)) stack.push(tok);
    else if (value === ')' || value === ']' || value === '}') stack.pop();
  };
  const regexOk = () => {
    const prev = toks[toks.length - 1];
    if (!prev) return true;
    if (prev.type === 'punct') return ![')', ']', '}', '++', '--'].includes(prev.value);
    return prev.type === 'id' && KEYWORDS.has(prev.value);
  };
  function template(at) {
    push('tpl', null, at);
    i++;
    while (i < src.length) {
      const c = src[i];
      if (c === '\\') { if (src[i + 1] === '\n') line++; i += 2; }
      else if (c === '`') { i++; push('tplend', null, line); return; }
      else if (c === '$' && src[i + 1] === '{') { i += 2; push('punct', '${', line); code(true); }
      else { if (c === '\n') line++; i++; }
    }
  }
  function code(inTemplate) {
    let depth = 0;
    while (i < src.length) {
      const c = src[i], at = line;
      if (c === '\n') { line++; i++; continue; }
      if (/\s/.test(c)) { i++; continue; }
      if (c === '/' && src[i + 1] === '/') { while (i < src.length && src[i] !== '\n') i++; continue; }
      if (c === '/' && src[i + 1] === '*') {
        const end = src.indexOf('*/', i + 2), stop = end < 0 ? src.length : end + 2;
        line += (src.slice(i, stop).match(/\n/g) ?? []).length;
        i = stop;
        continue;
      }
      if (c === '"' || c === "'") {
        let raw = '';
        i++;
        while (i < src.length && src[i] !== c && src[i] !== '\n') {
          if (src[i] === '\\') { raw += src[i] + (src[i + 1] ?? ''); if (src[i + 1] === '\n') line++; i += 2; }
          else raw += src[i++];
        }
        i++;
        push('str', raw, at);
        continue;
      }
      if (c === '`') { template(at); continue; }
      if (inTemplate) {
        if (c === '{') depth++;
        else if (c === '}') { if (depth === 0) { i++; stack.pop(); return; } depth--; }
      }
      if (c === '\\' || ID_START.test(ch())) {
        const start = i;
        while (i < src.length) {
          if (src[i] === '\\') {
            i++;
            if (src[i] === 'u' && src[i + 1] === '{') { const e = src.indexOf('}', i); i = e < 0 ? src.length : e + 1; }
          } else if (ID_PART.test(ch())) i += ch().length;
          else break;
        }
        if (i === start) i++;
        const value = src.slice(start, i);
        if (value.includes('\\')) errors.push({ line: at, rule: 'unicode escape in identifier' });
        push('id', value, at);
        continue;
      }
      if (/[0-9]/.test(c) || (c === '.' && /[0-9]/.test(src[i + 1] ?? ''))) {
        const start = i;
        while (i < src.length && /[0-9a-zA-Z_.]/.test(src[i])) i++;
        push('num', src.slice(start, i), at);
        continue;
      }
      if (c === '/' && strict) {
        // A label after break/continue ends the statement, so a `/` after it starts a regex.
        const prev = toks[toks.length - 1], pp = toks[toks.length - 2];
        const label = pp?.type === 'id' && (pp.value === 'break' || pp.value === 'continue');
        const division = prev && (prev.type === 'num' || prev.type === 'str' || prev.type === 'tplend'
          || (isName(toks, toks.length - 1) && !label) || (prev.type === 'punct' && prev.value === ']'));
        if (!division) errors.push({ line: at, rule: 'regex literal: use new RegExp' });
        const p = PUNCT.find((q) => src.startsWith(q, i)) ?? '/';
        i += p.length;
        push('punct', p, at);
        continue;
      }
      if (c === '/' && regexOk()) {
        i++;
        let inClass = false;
        while (i < src.length && src[i] !== '\n') {
          if (src[i] === '\\') { i += 2; continue; }
          if (src[i] === '[') inClass = true;
          else if (src[i] === ']') inClass = false;
          else if (src[i] === '/' && !inClass) break;
          i++;
        }
        i++;
        while (i < src.length && ID_PART.test(ch())) i += ch().length;
        push('regex', null, at);
        continue;
      }
      let p = PUNCT.find((q) => src.startsWith(q, i));
      if (p === '?.' && /[0-9]/.test(src[i + 2] ?? '')) p = '?';
      p ??= c;
      i += p.length;
      push('punct', p, at);
    }
  }
  code(false);
  return { toks, errors };
}

// --- rules on the token stream --------------------------------------------------------------

// Rule for an identifier name on its own, or null. `rel` carries the path exceptions.
function nameRule(v, rel) {
  if (/^fetch/.test(v)) return rel === 'src/gate-host.js' ? null : 'fetch';
  // The host captures built-ins off their prototypes and locks the network APIs down for good.
  if ((v === 'prototype' || v === 'defineProperty') && rel === 'src/gate-host.js') return null;
  if (/RTCPeerConnection/.test(v)) return 'RTCPeerConnection';
  switch (v) {
    case 'XMLHttpRequest': case 'WebSocket': case 'WebTransport': case 'EventSource': case 'sendBeacon':
    case 'Worker': case 'SharedWorker': case 'serviceWorker': case 'Reflect': case 'atob': case 'defineProperty':
    case 'dispatchEvent': case 'ping': case 'srcset': case 'open': case 'location':
    case 'navigation': case 'navigate': case 'attributes': case 'getAttributeNode': case 'setAttributeNode':
    case 'setAttributeNodeNS': case 'createAttribute': case 'createAttributeNS':
      return v;
    case 'assign': return rel.startsWith('vendor/') ? null : 'assign';
    case 'submit': case 'requestSubmit': return '.submit()';
    case 'click': return rel === 'src/links.js' ? null : '.click()';
    case 'innerHTML': case 'outerHTML': case 'insertAdjacentHTML': return 'innerHTML/outerHTML/insertAdjacentHTML';
    case 'write': case 'writeln': return 'document.write';
    case 'prototype': return 'prototype';
    default: return null;
  }
}

// Strings that must not be a computed index, whatever follows.
const badIndex = (v) => nameRule(v, '') !== null || v === 'src' || v === 'href' || URL_PARTS.has(v);

// The argument token lists of the call whose `(` is at toks[open], and the index of its `)`.
function callArgs(toks, open) {
  const args = [[]];
  let depth = 0, j = open;
  for (; j < toks.length; j++) {
    const t = toks[j];
    if (t.type === 'punct' && '([{'.includes(t.value)) { if (++depth === 1) continue; }
    else if (t.type === 'punct' && ')]}'.includes(t.value)) { if (--depth === 0) break; }
    else if (t.type === 'punct' && t.value === ',' && depth === 1) { args.push([]); continue; }
    args[args.length - 1].push(t);
  }
  return { args, end: j };
}
const literal = (arg) => (arg?.length === 1 && arg[0].type === 'str' && !arg[0].value.includes('\\') ? arg[0].value : null);

function vendorPinned(rel, text, root) {
  const prefix = 'vendor/coaurora/';
  if (!rel.startsWith(prefix)) return false;
  let list;
  try { list = readFileSync(join(root, prefix, 'VERSION'), 'utf8').trim().split('\n').slice(1); } catch { return false; }
  const hash = createHash('sha256').update(text, 'utf8').digest('hex');
  return list.some((l) => { const [h, f] = l.split(/\s+/); return f === rel.slice(prefix.length) && h === hash; });
}

function checkJs(rel, text, report, root = here) {
  const vendor = rel.startsWith('vendor/');
  if (vendor && !vendorPinned(rel, text, root)) { report(1, 'vendored file does not match VERSION'); return; }
  if (!vendor) {
    for (const m of text.matchAll(/[\r\u2028\u2029]/g)) report(text.slice(0, m.index).split('\n').length, 'line terminator other than \\n');
  }
  const { toks, errors } = tokenize(text, !vendor);
  for (const e of errors) report(e.line, e.rule);
  const isAssign = (t) => t?.type === 'punct' && ASSIGN.has(t.value);
  const svgDeclared = toks.some((t, k) => t.type === 'id' && t.value === 'SVG_NS' && toks[k - 1]?.value === 'const'
    && isP(toks[k + 1], '=') && toks[k + 2]?.type === 'str' && toks[k + 2].value === SVG_NS);

  toks.forEach((t, k) => {
    const prev = toks[k - 1], next = toks[k + 1], at = t.line;
    if (t.type === 'punct' && t.value === '[') {
      if (isP(prev, '?.')) report(at, 'optional computed access');
      const member = prev && (prev.type === 'num' || prev.type === 'str' || prev.type === 'tplend'
        || (prev.type === 'id' && !KEYWORDS.has(prev.value)) || isP(prev, ')') || isP(prev, ']'));
      if (!vendor) {
        // Member access or a computed key (object literal, destructuring pattern, class body).
        // `}` counts as member access even after a block: fail closed. `of` is the for-of
        // keyword only inside `(` after a name, `]` or `}` on the same line; else a binding.
        const objectOpen = (o) => isP(o, '{') && !o.block;
        const before = toks[k - 2];
        const forOf = prev?.type === 'id' && prev.value === 'of' && prev.inner?.value === '(' && before
          && before.line === prev.line && (isName(toks, k - 2) || isP(before, ']') || isP(before, '}'));
        const ofBinding = prev?.type === 'id' && prev.value === 'of' && !forOf;
        const keyed = isName(toks, k - 1) || ofBinding || (prev && (prev.type === 'num' || prev.type === 'str'
          || prev.type === 'tplend')) || isP(prev, ')') || isP(prev, ']') || isP(prev, '}') || isP(prev, '?.')
          || objectOpen(prev) || (isP(prev, ',') && objectOpen(prev.inner));
        if (!keyed) return;
        const { args } = callArgs(toks, k);
        const partOk = (part) => (part.length === 1 && (part[0].type === 'num' || part[0].type === 'id'
          || (part[0].type === 'str' && !part[0].value.includes('\\') && !badIndex(part[0].value))))
          || (part.length === 2 && part[0].type === 'id' && (isP(part[1], '++') || isP(part[1], '--')));
        if (!args.every(partOk)) report(at, 'computed member access');
      } else if (member) {
        const { args, end } = callArgs(toks, k);
        const inner = toks.slice(k + 1, end);
        const one = inner.length === 1 ? inner[0] : null;
        const counter = inner.length === 2 && inner[0].type === 'id' && (isP(inner[1], '++') || isP(inner[1], '--'));
        const ok = counter || one && (one.type === 'num' || one.type === 'id'
          || (one.type === 'str' && !one.value.includes('\\') && !badIndex(one.value)));
        if (!ok || args.length !== 1) report(at, 'computed member access');
      }
      return;
    }
    if (t.type !== 'id') return;
    const v = t.value;
    if (v === 'location') {
      const originRead = isP(next, '.') && toks[k + 2]?.value === 'origin' && toks[k + 2].type === 'id' && !isAssign(toks[k + 3]);
      if (!originRead) report(at, 'location');
      return;
    }
    const rule = nameRule(v, rel);
    if (rule) report(at, rule);
    if (v === 'import' && isP(next, '(')) report(at, 'import()');
    if (isP(prev, '.') && isAssign(next)) {
      if (v === 'src') report(at, '.src =');
      if (v === 'href' && rel !== 'src/links.js') report(at, '.href =');
      if (URL_PARTS.has(v) && rel !== 'src/links.js') report(at, 'url component assignment');
    }
    if (v === 'createElement') {
      const tag = isP(next, '(') ? literal(callArgs(toks, k + 1).args[0])?.toLowerCase() : null;
      if (tag == null) report(at, 'createElement with a non-literal tag');
      else if (!(ALLOWED_TAGS.has(tag) || (tag === 'a' && rel === 'src/links.js') || (tag === 'input' && rel === 'src/ui.js'))) report(at, `createElement('${tag}')`);
    }
    if (v === 'createElementNS') {
      const { args } = isP(next, '(') ? callArgs(toks, k + 1) : { args: [] };
      const nsOk = literal(args[0]) === SVG_NS || (args[0]?.length === 1 && args[0][0].type === 'id' && args[0][0].value === 'SVG_NS' && svgDeclared);
      const tag = literal(args[1]);
      if (!(rel === 'src/qr.js' && nsOk && tag !== null && SVG_TAGS.has(tag) && args.length === 2)) report(at, 'createElementNS');
    }
    if (v === 'setAttribute' || v === 'setAttributeNS') {
      const { args } = isP(next, '(') ? callArgs(toks, k + 1) : { args: [] };
      const name = literal(args[v === 'setAttribute' ? 0 : 1]);
      if (name === null) report(at, 'setAttribute with a non-literal name');
      else if (BAD_ATTRS.has(name.toLowerCase())) report(at, 'setAttribute(src|href|action|srcset|poster|data)');
    }
  });
}

function checkCss(text, report) {
  text.split('\n').forEach((line, idx) => {
    for (const m of line.matchAll(/url\(\s*(['"]?)([^)'"]*)/gi)) {
      if (!/^data:/i.test(m[2])) report(idx + 1, 'url() other than data:');
    }
    if (/@import\b/i.test(line)) report(idx + 1, '@import');
  });
}

const HTML_TAGS = /<(img|iframe|link|object|embed|audio|video|source|frame|track|form|input)\b/i;
// The one <img> form allowed: its only URL is src, either a data: URI or the build's {{MASCOT}}
// placeholder (build.mjs fills it with a data:image/webp URI). Nothing in it can make a request.
const IMG_ATTR = /\s+([a-z][\w:-]*)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'>]+))?/giy;
function inlineImg(tag) {
  const start = /^<img\b/i.exec(tag);
  let pos = start[0].length, src = null, m;
  for (IMG_ATTR.lastIndex = pos; (m = IMG_ATTR.exec(tag)); pos = IMG_ATTR.lastIndex) {
    const name = m[1].toLowerCase(), value = (m[2] ?? '').replace(/^["']|["']$/g, '');
    if (name === 'src') { if (src !== null) return false; src = value; }
    else if (BAD_ATTRS.has(name) || name === 'ping' || name === 'longdesc' || name === 'lowsrc') return false;
  }
  const rest = tag.slice(pos);
  if (!/^\s*\/?>/.test(rest)) return false;
  return src !== null && (/^data:/i.test(src) || src === '{{MASCOT}}');
}

function checkHtml(text, report) {
  const lineOf = (pos) => text.slice(0, pos).split('\n').length;
  for (const m of text.matchAll(/<[a-z][^>]*\bping\s*=/gi)) report(lineOf(m.index), 'ping attribute');
  for (const m of text.matchAll(/<base\b/gi)) report(lineOf(m.index), '<base> element');
  for (const m of text.matchAll(/<meta\b[^>]*\bhttp-equiv\s*=\s*("[^"]*"|'[^']*'|[^\s>]*)/gi)) {
    if (m[1].replace(/["']/g, '').toLowerCase() !== 'content-security-policy') report(lineOf(m.index), '<meta http-equiv>');
  }
  for (const m of text.matchAll(/<script\b[^>]*\bsrc\s*=/gi)) report(lineOf(m.index), '<script src>');
  for (const m of text.matchAll(new RegExp(HTML_TAGS, 'gi'))) {
    if (m[1].toLowerCase() === 'img' && inlineImg(text.slice(m.index))) continue;
    report(lineOf(m.index), `<${m[1].toLowerCase()}> element`);
  }
  for (const m of text.matchAll(/<style\b[^>]*>([\s\S]*?)<\/style>/gi)) {
    const base = lineOf(m.index) - 1;
    checkCss(m[1], (at, rule) => report(base + at, rule));
  }
  for (const m of text.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi)) {
    const base = lineOf(m.index) - 1;
    checkJs('index.html', m[1], (at, rule) => report(base + at, rule));
  }
}

function walk(dir, ext, acc = []) {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) walk(p, ext, acc);
    else if (name.endsWith(ext)) acc.push(p);
  }
  return acc;
}

export function check(files, root = here) {
  const found = [];
  for (const file of files) {
    const text = readFileSync(file, 'utf8');
    const rel = relative(root, resolve(file)).replaceAll('\\', '/');
    const report = (line, rule) => found.push(`${relative(process.cwd(), resolve(file))}:${line}: ${rule}`);
    if (file.endsWith('.html')) checkHtml(text, report);
    else if (file.endsWith('.css')) checkCss(text, report);
    else checkJs(rel, text, report, root);
  }
  return found;
}

if (process.argv[1] && resolve(process.argv[1]) === import.meta.filename) {
  let args = process.argv.slice(2), root = here;
  if (args[0] === '--root') { root = resolve(args[1]); args = args.slice(2); }
  const files = args.length ? args : [
    ...walk(join(here, 'src'), '.js'), ...walk(join(here, 'vendor'), '.js'),
    join(here, 'index.html'), join(here, 'style.css'), join(here, '../suslik/assets/look.css'),
  ];
  const found = check(files, root);
  if (found.length) { console.error(found.join('\n')); process.exit(1); }
}
