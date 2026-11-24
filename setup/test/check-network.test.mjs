// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { after, test } from 'node:test';

const script = join(import.meta.dirname, '../check-network.mjs');
const dir = mkdtempSync(join(tmpdir(), 'check-network-'));
after(() => rmSync(dir, { recursive: true, force: true }));

function lint(relPath, content) {
  const file = join(dir, relPath);
  mkdirSync(dirname(file), { recursive: true });
  writeFileSync(file, content);
  return spawnSync('node', [script, '--root', dir, file], { encoding: 'utf8' });
}
const violates = (relPath, content, rule, line = 1) => {
  const r = lint(relPath, content);
  assert.equal(r.status, 1, `expected a violation for: ${content}\n${r.stderr}`);
  assert.ok(r.stderr.includes(`${relPath.split('/').pop()}:${line}: ${rule}`), `rule ${rule} not named in:\n${r.stderr}`);
};
const clean = (relPath, content) => {
  const r = lint(relPath, content);
  assert.equal(r.status, 0, `expected clean for: ${content}\n${r.stderr}`);
};

const JS_RULES = [
  ['fetch', "fetch('https://x');", 'fetch'],
  ['XMLHttpRequest', 'new XMLHttpRequest();', 'XMLHttpRequest'],
  ['WebSocket', "new WebSocket('wss://x');", 'WebSocket'],
  ['EventSource', "new EventSource('/e');", 'EventSource'],
  ['sendBeacon', "navigator.sendBeacon('/b', d);", 'sendBeacon'],
  ['dynamic import', "import('./x.js');", 'import()'],
  ['Worker', "new Worker('w.js');", 'Worker'],
  ['SharedWorker', "new SharedWorker('w.js');", 'SharedWorker'],
  ['serviceWorker', "navigator.serviceWorker.register('s.js');", 'serviceWorker'],
  ['RTCPeerConnection', 'new RTCPeerConnection();', 'RTCPeerConnection'],
  ['window.open', "window.open('https://x');", 'open'],
  ['location.href assignment', 'location.href = u;', 'location'],
  ['location assignment', 'location = u;', 'location'],
  ['location.assign', 'location.assign(u);', 'location'],
  ['location.replace', 'window.location.replace(u);', 'location'],
  ['submit', 'form.submit();', '.submit()'],
  ['innerHTML', 'el.innerHTML = s;', 'innerHTML/outerHTML/insertAdjacentHTML'],
  ['outerHTML', 'el.outerHTML = s;', 'innerHTML/outerHTML/insertAdjacentHTML'],
  ['insertAdjacentHTML', "el.insertAdjacentHTML('beforeend', s);", 'innerHTML/outerHTML/insertAdjacentHTML'],
  ['document.write', 'document.write(s);', 'document.write'],
  ['createElement img', "document.createElement('img');", "createElement('img')"],
  ['createElement script', 'document.createElement("script");', "createElement('script')"],
  ['createElement a outside links.js', "document.createElement('a');", "createElement('a')"],
  ['createElement input outside ui.js', "document.createElement('input');", "createElement('input')"],
  ['createElement variable', 'document.createElement(tag);', 'createElement with a non-literal tag'],
  ['.src =', 'img.src = u;', '.src ='],
  ['.href = outside links.js', 'a.href = u;', '.href ='],
  ['setAttribute src', "el.setAttribute('src', u);", 'setAttribute(src|href|action|srcset|poster|data)'],
  ['setAttribute data', 'el.setAttribute("data", u);', 'setAttribute(src|href|action|srcset|poster|data)'],
  ['srcset', 'const s = el.srcset;', 'srcset'],
  ['createElementNS html', "document.createElementNS('http://www.w3.org/1999/xhtml', 'img');", 'createElementNS'],
];
for (const [name, line, rule] of JS_RULES) {
  test(`rejects ${name}`, () => violates('src/cloud.js', line, rule));
}

const NAV_RULES = [
  ['bare open()', 'open(u);', 'open'],
  ['aliased window open', 'const w = window; w.open(u);', 'open'],
  ['computed location', "location['href'] = u;", 'location'],
  ['location +=', "location.href += '#x';", 'location'],
  ['location.origin assignment', "location.origin = u;", 'location'],
  ['Reflect.set on location', "Reflect.set(location, 'href', u);", 'Reflect'],
  ['hostname assignment', 'a.hostname = h;', 'url component assignment'],
  ['search assignment', 'a.search = q;', 'url component assignment'],
  ['host assignment', 'a.host = h;', 'url component assignment'],
  ['pathname assignment', 'a.pathname = p;', 'url component assignment'],
  ['protocol assignment', 'a.protocol = p;', 'url component assignment'],
  ['port assignment', 'a.port = p;', 'url component assignment'],
  ['hash assignment', 'a.hash = p;', 'url component assignment'],
  ['click outside links.js', 'a.click();', '.click()'],
  ['computed window access', "window['fetch'](u);", 'computed member access'],
  ['computed document access', "document['write'](s);", 'computed member access'],
  ['computed globalThis access', "globalThis['fet' + 'ch'](u);", 'computed member access'],
  ['webkitRTCPeerConnection', 'new webkitRTCPeerConnection();', 'RTCPeerConnection'],
  ['setAttribute with variable name', 'el.setAttribute(name, v);', 'setAttribute with a non-literal name'],
  ['createElement meta', "document.createElement('meta');", "createElement('meta')"],
  ['createElement base', "document.createElement('base');", "createElement('base')"],
  ['createElement style', "document.createElement('style');", "createElement('style')"],
];
for (const [name, line, rule] of NAV_RULES) {
  test(`rejects ${name}`, () => violates('src/cloud.js', line, rule));
}
test('location.origin may be read, nothing else of location', () => {
  clean('src/cloud.js', 'const o = location.origin;');
  violates('src/cloud.js', 'const o = location.hash;', 'location');
});
test('the allowlisted tags are accepted', () => {
  clean('src/ui.js', "document.createElement('div'); document.createElement('button'); document.createElement('canvas'); el.setAttribute('class', 'x');");
});
test('exceptions match the exact path relative to the root, not a suffix', () => {
  violates('src/evil/src/gate-host.js', 'fetch(u);', 'fetch');
  violates('src/notlinks.js', "document.createElement('a');", "createElement('a')");
  violates('vendor/src/ui.js', "document.createElement('input');", 'vendored file does not match VERSION');
  clean('src/links.js', 'a.click();');
});
test('html: meta http-equiv other than the CSP, and <base>, are rejected', () => {
  violates('index.html', '<meta http-equiv="refresh" content="0;url=https://x">', '<meta http-equiv>');
  violates('index.html', '<base href="https://x/">', '<base> element');
  clean('index.html', '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'">');
});

const TOKEN_RULES = [
  ['parenthesised global, concatenated index', "(globalThis)['fet'+'ch'](u);", 'computed member access'],
  ['optional computed access', "globalThis?.['fet'+'ch'](u);", 'optional computed access'],
  ['alias then concatenated index', "const n = navigator; n['send'+'Beacon'](u, d);", 'computed member access'],
  ['alias then atob index', "const g = globalThis; g[atob('ZmV0Y2g=')](u);", 'computed member access'],
  ['computed location', "d['loc'+'ation'] = u;", 'computed member access'],
  ['template index', 'o[`x`];', 'computed member access'],
  ['banned string index', "o['fetch'];", 'computed member access'],
  ['href string index', "o['href'] = u;", 'computed member access'],
  ['Object.assign onto an anchor', "Object.assign(a, {href: u});", 'assign'],
  ['dispatchEvent', "a.dispatchEvent(new MouseEvent('click'));", 'dispatchEvent'],
  ['prototype click', 'HTMLElement.prototype.click.call(a);', 'prototype'],
  ['atob', "atob('ZmV0Y2g=');", 'atob'],
  ['defineProperty', "Object.defineProperty(o, 'x', {});", 'defineProperty'],
  ['aliased open', 'const o = open; o(u);', 'open'],
  ['escape in identifier fetch', 'window.\\u0066etch(u);', 'unicode escape in identifier'],
  ['escape in identifier open', '\\u006fpen(u);', 'unicode escape in identifier'],
  ['escape in identifier location', 'document.\\u006cocation.href = u;', 'unicode escape in identifier'],
  ['braced escape in identifier', 'navigator.send\\u{42}eacon(u, d);', 'unicode escape in identifier'],
  ['WebTransport', 'new WebTransport(u);', 'WebTransport'],
  ['fetchLater', 'fetchLater(u);', 'fetch'],
  ['fetch family', 'window.fetchSomething(u);', 'fetch'],
  ['ping property', 'a.ping = u;', 'ping'],
  ['setAttribute ping', "a.setAttribute('ping', u);", 'setAttribute(src|href|action|srcset|poster|data)'],
  ['call in template expression', 'const s = `${fetch(u)}`;', 'fetch'],
  ['call after a regex containing a quote', "const q = /'/; const u = 'https://e.sslip.io'; window.fetch(u);", 'regex literal: use new RegExp'],
];
for (const [name, line, rule] of TOKEN_RULES) {
  test(`token rule: rejects ${name}`, () => violates('src/cloud.js', line, rule));
}
test('plain indexing and destructuring are not flagged', () => {
  clean('src/cloud.js', "arr[i]; arr[0]; o['name']; const [x, y] = z; img.data[k++] = 1; const r = [1, 2];");
});
import { createHash } from 'node:crypto';
function vendorLint(content, { pin = true, name = 'coaurora' } = {}) {
  const rel = `vendor/${name}/src/index.js`;
  const hash = createHash('sha256').update(content).digest('hex');
  mkdirSync(join(dir, `vendor/${name}`), { recursive: true });
  writeFileSync(join(dir, `vendor/${name}/VERSION`), `0.0.0 x\n${pin ? hash : '0'.repeat(64)}  src/index.js\n`);
  return lint(rel, content);
}
test('vendor/: pinned files get the regex heuristic and may use Object.assign, not prototype', () => {
  assert.equal(vendorLint("Object.assign(a.style, {x: 1}); const r = /x'/.test(s); const [a, b] = c;").status, 0);
  assert.equal(vendorLint('F.prototype.m = 1;').status, 1);
});
test('vendor/: a file that does not match VERSION, or has no VERSION, is a violation', () => {
  const r = vendorLint('const a = 1;', { pin: false });
  assert.equal(r.status, 1);
  assert.ok(r.stderr.includes('vendored file does not match VERSION'), r.stderr);
  const other = vendorLint('const a = 1;', { name: 'other' });
  assert.equal(other.status, 1);
  assert.ok(other.stderr.includes('vendored file does not match VERSION'), other.stderr);
});
test('the vendored coaurora passes with no exemption beyond vendor/', () => {
  const r = spawnSync('node', [script, ...['cpu', 'curtains', 'gl', 'index', 'shaders', 'store'].map((f) => join(import.meta.dirname, `../vendor/coaurora/src/${f}.js`))], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
});
test('html: ping attribute is rejected', () => {
  violates('index.html', '<a href="https://x" ping="https://y">x</a>', 'ping attribute');
});

const R19_RULES = [
  ['regex after ${ in a template', "x = `${/'/}`; fetch(u); //'", 'regex literal: use new RegExp'],
  ['regex after if (...)', "if (x) /'/.test(s); fetch(u); '';", 'regex literal: use new RegExp'],
  ['regex class after if (...)', 'if (x) /[/*]/; fetch(u); //*/', 'regex literal: use new RegExp'],
  ['regex after a block', "if (1) {} /'/; fetch(u); '';", 'regex literal: use new RegExp'],
  ['regex after extends', "class A extends /'/.constructor {}; fetch(u); //'", 'regex literal: use new RegExp'],
  ['regex class after extends', 'class B extends /[/*]/.constructor {} fetch(u); //*/', 'regex literal: use new RegExp'],
  ['regex after break', "for (;;) { break\n/'/.test(s); } fetch(u); //'", 'regex literal: use new RegExp', 2],
  ['regex after continue', "for (;;) { continue\n/'/.test(s); } fetch(u); //'", 'regex literal: use new RegExp', 2],
  ['regex after debugger', "debugger\n/'/.test(s); fetch(u); //'", 'regex literal: use new RegExp', 2],
  ['regex after break label', "l: for (;;) { break l\n/'/.test(s); } fetch(u); //'", 'regex literal: use new RegExp', 2],
  ['regex after continue label', "l: for (;;) { continue l\n/'/.test(s); } fetch(u); //'", 'regex literal: use new RegExp', 2],
  ['keyword-named variable then division', 'let of = 4; of / 2; fetch(u) / 3', 'regex literal: use new RegExp'],
  ['a plain regex literal', 'const r = /a+/g;', 'regex literal: use new RegExp'],
  ['CR ends a comment', '// c\rfetch(u)', 'line terminator other than \\n'],
  ['U+2028 ends a comment', '// c fetch(u)', 'line terminator other than \\n'],
  ['U+2029 ends a comment', '// c fetch(u)', 'line terminator other than \\n'],
  ['computed key in destructuring', "const {['fet'+'ch']: f} = globalThis; f(u);", 'computed member access'],
  ['spread object then index', "y = {...window}['fet'+'ch'].call(window, u);", 'computed member access'],
  ['computed key in an object literal', "const o = {['a' + b]: 1};", 'computed member access'],
  ['Object string index assign', "Object['assign'](a, {href: u});", 'computed member access'],
  ['aliased assign', 'const O = Object; O.assign(a, {href: u});', 'assign'],
  ['navigation api', 'navigation.navigate(u);', 'navigation'],
  ['navigate', 'n.navigate(u);', 'navigate'],
  ['attributes', 'a.attributes.href.value = u;', 'attributes'],
  ['getAttributeNode', "a.getAttributeNode('href');", 'getAttributeNode'],
  ['setAttributeNode', 'a.setAttributeNode(n);', 'setAttributeNode'],
  ['setAttributeNodeNS', 'a.setAttributeNodeNS(n);', 'setAttributeNodeNS'],
  ['createAttribute', "document.createAttribute('href');", 'createAttribute'],
  ['createAttributeNS', "document.createAttributeNS(ns, 'href');", 'createAttributeNS'],
];
for (const [name, line, rule, at] of R19_RULES) {
  test(`R19: rejects ${name}`, () => violates('src/cloud.js', line, rule, at));
}
test('R19: division after a keyword-named property is division', () => {
  clean('src/cloud.js', 'y = x.of / 2; z = x?.default / 2; w = x.new / 2;');
  violates('src/cloud.js', 'y = x.of / 2; fetch(u) / 3', 'fetch');
  const r = lint('src/cloud.js', 'y = x.of / 2\nfetch(u)');
  assert.ok(r.stderr.includes('cloud.js:2: fetch'), r.stderr);
});
test('R19: division after an identifier, number, string, template or ] is fine', () => {
  clean('src/cloud.js', 'const a = b / 2; const c = 4 / d; const e = f[0] / 2; const g = `x` / 2; const h = a /= 2;');
});
test('R19: array literals of simple items and nested arrays are fine', () => {
  clean('src/cloud.js', "const r = [1, 2]; const m = [[1, 2], [3]]; const e = []; const s = ['a', b, 3];");
});

// R21: the `[` rule applies in member / computed-key position only; array literals are free.
const R21_ARRAYS = [
  'const r = [a + 1, b];',
  'const o = [{id: 1}];',
  'function f() { return [x * 2]; }',
  'f([a, b + c]);',
  "const rows = [{id: 'boot', label: 'Booting'}];",
  'const m = [[a + 1], [b * 2]];',
  'const v = c ? [a + 1] : [b - 1];',
  'const g = () => [a + 1];',
  'const o = {k: [a + 1], j: [{x: y + 1}]};',
  'x = a, [b + 1];',
  'const s = `${[a + 1]}`;',
  "for (const [k, v] of [[a + 1, b]]) k;",
  'const t = typeof [a + 1];',
  'let [p, q] = [a + 1, b];',
  'for (const x of [a + 1]) x;',
  'for (const {a} of [{a: b + 1}]) a;',
  'if (c) { [a + 1].forEach(f); }',
  'if (c) { f(); } else { [a + 1].forEach(f); }',
  'function h() { [a, b] = [b, a + 1]; }',
  'const h = () => { [a + 1].forEach(f); };',
  'try { [a + 1].forEach(f); } finally { [b + 1].forEach(f); }',
  'do { [a + 1].forEach(f); } while (c);',
  'class C { m() { [a + 1].forEach(f); } }',
];
for (const line of R21_ARRAYS) {
  test(`R21: array literal is free: ${line}`, () => clean('src/cloud.js', line));
}
const R21_RULES = [
  ['nested object-in-array computed key', "const o = [{['a'+'b']: 1}];", 'computed member access'],
  ['computed key after a comma in an object', "const {a, ['fet'+'ch']: f} = globalThis;", 'computed member access'],
  ['computed key in a nested pattern', "const {a: {['fet'+'ch']: f}} = {a: globalThis};", 'computed member access'],
  ['computed key in parameters', "function h({['fet'+'ch']: f}) { f(u); }", 'computed member access'],
  ['block then index', "x = {}['fet'+'ch'];", 'computed member access'],
  ['call result then index', "g()['fet'+'ch'](u);", 'computed member access'],
  ['index then index', "g[0]['fet'+'ch'](u);", 'computed member access'],
  ['this index', "this['fet'+'ch'](u);", 'computed member access'],
  ['template then index', "`x`[a + 1];", 'computed member access'],
  ['nested array as an index', "globalThis[['fet'+'ch']](u);", 'computed member access'],
  ['nested plain array as an index', "globalThis[['fetch']](u);", 'computed member access'],
  ['optional index with a simple key', 'globalThis?.[k](u);', 'optional computed access'],
  ['keyword-named property of', "const o = {of: globalThis}; o.of['fet'+'ch'](u);", 'computed member access'],
  ['keyword-named property default', "o.default['fet'+'ch'](u);", 'computed member access'],
  ['keyword-named property new', "o.new['fet'+'ch'](u);", 'computed member access'],
  ['optional keyword-named property', "o?.of['fet'+'ch'](u);", 'computed member access'],
  ['of as a binding', "let of = globalThis; of['fet'+'ch'](u);", 'computed member access'],
  ['of as a binding in parentheses', "(of['fet'+'ch'])(u);", 'computed member access'],
  ['of as a binding after a newline in for', "for (const x\nof['fet'+'ch'];;) x;", 'computed member access', 2],
  ['of as a binding after typeof', "(typeof of['fet'+'ch']);", 'computed member access'],
  ['for-of over of as a binding', "for (const x of of['fet'+'ch']) x;", 'computed member access'],
  ['computed key in a block-scoped object', "if (c) { const o = {a, ['fet'+'ch']: 1}; }", 'computed member access'],
  ['computed key in an object after a block', "if (c) {} ({['fet'+'ch']: f} = globalThis);", 'computed member access'],
  ['computed key in an object in an arrow body', "const h = () => ({['fet'+'ch']: 1});", 'computed member access'],
  ['computed key in an object after case', "switch (c) { case 1: ({['fet'+'ch']: f} = globalThis); }", 'computed member access'],
  ['computed key in a class body', "class C { ['fet'+'ch']() {} }", 'computed member access'],
  ['computed key in an object pattern in a block', "{ const {a, ['fet'+'ch']: f} = globalThis; }", 'computed member access'],
  ['computed key after a template in an object', "const {a = `${b}`, ['fet'+'ch']: f} = globalThis;", 'computed member access'],
  ['computed key after a template expression object', "const s = `${({['fet'+'ch']: 1})}`;", 'computed member access'],
];
for (const [name, line, rule, at] of R21_RULES) {
  test(`R21: rejects ${name}`, () => violates('src/cloud.js', line, rule, at));
}

test('rejects a violation after a URL in a string on the same line', () => {
  violates('src/cloud.js', "const u = 'https://x'; fetch(u);", 'fetch');
});
test('tokens inside comments and strings are free', () => {
  clean('src/cloud.js', "// fetch(u) and open(u)\n/* new WebSocket() */\nconst a = 'fetch', b = `open ${a}`;");
});
test('rules work across line breaks', () => {
  violates('src/cloud.js', 'open\n(u)', 'open');
});
test('regex literals cannot hide a call from the lint', () => {
  violates('src/cloud.js', "const q = /'/; const u = 'https://e.sslip.io'; window.fetch(u);", 'regex literal: use new RegExp');
  violates('src/cloud.js', "s.replace(/\\/*/g, ''); fetch(u); // */", 'regex literal: use new RegExp');
});
test('reports the right line number', () => {
  const r = lint('src/cloud.js', 'const a = 1;\n\nfetch(u);\n');
  assert.ok(r.stderr.includes('cloud.js:3: fetch'), r.stderr);
});

test('fetch is allowed only in gate-host.js', () => {
  clean('src/gate-host.js', 'fetch(u);');
  violates('src/gate-host2.js', 'fetch(u);', 'fetch');
});
test('prototype and defineProperty are allowed only in gate-host.js, other names stay banned there', () => {
  clean('src/gate-host.js', "Object.defineProperty(Response.prototype, 'x', d);");
  violates('src/cloud.js', 'Response.prototype.x = 1;', 'prototype');
  violates('src/cloud.js', 'Object.defineProperty(w, k, d);', 'defineProperty');
  violates('src/gate-host.js', 'new XMLHttpRequest();', 'XMLHttpRequest');
  violates('src/gate-host.js', 'window.open(u);', 'open');
});
test('anchors and .href are allowed only in links.js', () => {
  clean('src/links.js', "const a = document.createElement('a'); a.href = u;");
  violates('src/ui.js', "document.createElement('a');", "createElement('a')");
  violates('src/ui.js', 'a.href = u;', '.href =');
});
test("createElement('input') is allowed only in ui.js", () => {
  clean('src/ui.js', "document.createElement('input');");
  violates('src/qr.js', "document.createElement('input');", "createElement('input')");
});
test('createElementNS: only the SVG namespace and svg|rect|path|g, only in qr.js', () => {
  clean('src/qr.js', `const el = document.createElementNS('http://www.w3.org/2000/svg', 'rect');`);
  clean('src/qr.js', `const SVG_NS = 'http://www.w3.org/2000/svg';\nconst el = document.createElementNS(SVG_NS, 'path');`);
  violates('src/qr.js', `document.createElementNS('http://www.w3.org/2000/svg', 'image');`, 'createElementNS');
  violates('src/qr.js', `document.createElementNS('http://www.w3.org/2000/svg', tag);`, 'createElementNS');
  violates('src/qr.js', `document.createElementNS(ns, 'rect');`, 'createElementNS');
  violates('src/ui.js', `document.createElementNS('http://www.w3.org/2000/svg', 'rect');`, 'createElementNS');
});

test('rejects url() other than data: and @import in CSS', () => {
  violates('style.css', 'a { background: url(https://x/y.png); }', 'url() other than data:');
  violates('style.css', "@import 'other.css';", '@import');
  clean('style.css', 'a { background: url("data:image/png;base64,AAAA"); }');
});
test('rejects loading elements in HTML', () => {
  violates('index.html', '<img src="x.png">', '<img> element');
  violates('index.html', '<link rel="stylesheet" href="x.css">', '<link> element');
  violates('index.html', '<script src="x.js"></script>', '<script src>');
  violates('index.html', '<style>@import "x.css";</style>', '@import');
  violates('index.html', '<script type="module">fetch(u);</script>', 'fetch');
  clean('index.html', '<a href="https://example.com/help">help</a>');
});
test('an <img> only with a data: src or the build placeholder, and no other URL', () => {
  clean('index.html', '<img class="mascot" src="{{MASCOT}}" alt="" aria-hidden="true" width="437" height="559" data-testid="mascot">');
  clean('index.html', '<img src="data:image/webp;base64,AAAA" alt="">');
  violates('index.html', '<img src="https://example.com/x.webp" alt="">', '<img> element');
  violates('index.html', '<img src="//example.com/x.webp">', '<img> element');
  violates('index.html', '<img src="{{OTHER}}">', '<img> element');
  violates('index.html', '<img alt="">', '<img> element');
  violates('index.html', '<img src="{{MASCOT}}" srcset="x.png 2x">', '<img> element');
  violates('index.html', '<img src="{{MASCOT}}" src="x.png">', '<img> element');
  violates('index.html', '<img src="data:," lowsrc="x.png">', '<img> element');
  violates('index.html', '<img src=data:,x onerror=y src=x.png>', '<img> element');
  violates('index.html', '<img src="{{MASCOT}}" "x.png">', '<img> element');
});

test('the real page passes', () => {
  const r = spawnSync('node', [script], { encoding: 'utf8' });
  assert.equal(r.status, 0, r.stderr);
});
