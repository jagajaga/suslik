// SPDX-License-Identifier: AGPL-3.0-only
// The setup page never tells anyone to type a command. The person who made a server from the browser
// may never have seen a terminal: accounts are connected and keys added later in the Suslik app
// (Settings ▸ Connections, Settings ▸ Secrets). Checked by the text's structure, not with a list of
// words: a command is a path to run (./x, ../x, ~/x, /usr/x, scripts/x y), options after a word
// (-d, --force), shell operators (|, &&, >, 2>&1), expansions ($(...), $HOME), an environment
// assignment before a word (KEY=value cmd) or a `code span`.
//
// Scanned: every string in setup/src (and the page's HTML), the done screen and the "More features"
// step as the page builds them, the setup driver's messages the progress shows, and the one-time
// Inbox notices of suslik/src/setup-notices.js. Exempt: linux.js, hooks.js and prerelease.js, the one
// install command of the "your own Linux machine" path (and its pre-release form), which its user
// chose to run.
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { test } from 'node:test';
import { KEY_GROUPS, KEYS_ADD_LATER, featuresOff } from '../src/keys.js';
import { DONE_HISTORY_TEXT, doneAddLater, doneModel, doneServicesLeft } from '../src/done.js';
import { setupNotices, FEATURE_NAMES, CONNECT_IN_APP } from '../../suslik/src/setup-notices.js';
import { SERVICES, SERVICE_GROUPS } from '../src/services.js';
import { SERVICES_STEP_INTRO } from '../src/services-step.js';

const here = import.meta.dirname;
const repo = join(here, '../..');
const EXEMPT = new Set(['linux.js', 'hooks.js', 'prerelease.js']);

/** The part of `text` that is a shell command, or ''. */
export function shellCommand(text) {
  const t = String(text);
  const span = /`[^`\n]+`/.exec(t);
  if (span) return span[0];
  const words = t.split(/\s+/).filter(Boolean);
  for (let i = 0; i < words.length; i++) {
    const raw = words[i];
    const w = raw.replace(/^[("'“‘[]+/, '').replace(/[)"'”’\].,;:!?]+$/, '');
    const prev = i > 0 ? words[i - 1].replace(/^[("'“‘[]+/, '') : '';
    const next = words[i + 1] || '';
    if (/^(\.\.?|~)\/\S/.test(w)) return w;                                   // ./install, ../x, ~/bin
    if (/^\/[a-z0-9_.-]+\/[a-z0-9_./-]+$/.test(w) && words.length > 1) return w; // /usr/bin/x (alone: an address the page calls)
    if (/^(\||\|\||&&|>|>>|2>&1|;)$/.test(raw)) return raw;                     // operators between words
    if (/\$\(|\$\{?[A-Z_][A-Z0-9_]+\}?/.test(w)) return w;                     // $(cmd), $HOME, ${X}
    if (i > 0 && /^--?[a-z][a-z0-9-]*(=\S*)?$/i.test(w) && /^[a-z0-9_./-]+$/i.test(prev)) return `${prev} ${w}`; // cmd -d, cmd --flag
    if (/^[A-Z][A-Z0-9_]*=\S+$/.test(w) && (/[/.]/.test(next) || /^--?[a-z]/.test(words[i + 2] || ''))) return `${w} ${next}`; // KEY=v ./cmd, KEY=v cmd --x
    if (/^[a-z0-9_-]{3,}(\/[a-z0-9_.-]{3,})+$/.test(w) && /^[a-z][a-z-]*$/.test(next)) return `${w} ${next}`; // scripts/selfadmin devices
  }
  return '';
}

/** The string and template literals of a JavaScript source, `${…}` as X; comments skipped. */
export function literals(src) {
  src = src.replace(/^\s*(import|export)\b[^;]*?\bfrom\s*(['"])[^'"\n]*\2;?/gm, '').replace(/\bimport\(\s*(['"])[^'"\n]*\1\s*\)/g, 'X');
  const out = [];
  let i = 0;
  while (i < src.length) {
    const c = src[i];
    if (c === '/' && src[i + 1] === '/') { i = src.indexOf('\n', i); if (i < 0) break; continue; }
    if (c === '/' && src[i + 1] === '*') { i = src.indexOf('*/', i) + 2; continue; }
    if (c === '"' || c === "'" || c === '`') {
      let s = '';
      let j = i + 1;
      while (j < src.length && src[j] !== c) {
        if (src[j] === '\\') { s += src[j + 1]; j += 2; continue; }
        if (c === '`' && src[j] === '$' && src[j + 1] === '{') {
          let depth = 1;
          j += 2;
          while (j < src.length && depth) { if (src[j] === '{') depth++; else if (src[j] === '}') depth--; j++; }
          s += 'X';
          continue;
        }
        s += src[j];
        j++;
      }
      out.push(s);
      i = j + 1;
      continue;
    }
    i++;
  }
  return out;
}

function deepStrings(v, out = []) {
  if (typeof v === 'string') out.push(v);
  else if (Array.isArray(v)) v.forEach((x) => deepStrings(x, out));
  else if (v && typeof v === 'object') Object.values(v).forEach((x) => deepStrings(x, out));
  return out;
}

test('the detector finds commands by their shape and lets prose through', () => {
  for (const cmd of ['./install module add gmail', 'then run `./install` on the server', 'Add it with ./install secret X.',
    'scripts/selfadmin devices forget 1a2b', 'docker compose up -d', 'curl -fsSL https://x/setup.sh | sudo sh',
    'OPENAI_API_KEY=sk-1 ./run.sh', 'DEBUG=1 node --inspect x', 'cat $(ls)', 'echo $HOME', 'tail -f /var/log/x', 'log: journalctl --unit x',
    'run ~/bin/tool now', 'make && make install', 'x 2>&1', '/usr/local/bin/suslik start']) {
    assert.ok(shellCommand(cmd), cmd);
  }
  for (const prose of ['Add or change a key later in the Suslik app: Settings ▸ Secrets.', 'Get one at SerpApi (100 free searches a month)',
    'https://console.cloud.google.com/apis/credentials', 'WhatsApp ▸ Settings ▸ Chats ▸ Chat backup ▸ End-to-end encrypted backup.',
    'A key has only letters, digits and _ . : / + = -', 'Voice notes transcribed with who said what, and replies read aloud.',
    'Make a bot with @BotFather, then paste its token.', 'Cheapest-day calendars from Aviasales\' price cache.',
    'That is not a 64-character key (0-9, a-f).', 'Code valid for 14:59', 'read and/or write', 'Re-login with Google', '—  a dash, then words', 'SUSLIK_TLS=external needs SUSLIK_PUBLIC_NAME']) {
    assert.equal(shellCommand(prose), '', prose);
  }
});

test('no string in the setup page is a shell command (but the Linux path\'s install command)', () => {
  const dir = join(repo, 'setup/src');
  const found = [];
  for (const f of readdirSync(dir).filter((n) => n.endsWith('.js') && !EXEMPT.has(n) && !n.startsWith('zz-probe-'))) {
    let src;
    try {
      src = readFileSync(join(dir, f), 'utf8');
    } catch (e) {
      if (e.code === 'ENOENT') continue;   // another test's probe file, gone again (check-network's zz-probe-*)
      throw e;
    }
    for (const s of literals(src)) {
      const hit = shellCommand(s);
      if (hit) found.push(`${f}: ${JSON.stringify(s.slice(0, 120))} (${hit})`);
    }
  }
  const html = readFileSync(join(repo, 'setup/index.html'), 'utf8').replace(/<script[\s\S]*?<\/script>|<style[\s\S]*?<\/style>|<[^>]+>/g, '\n');
  for (const line of html.split('\n')) if (shellCommand(line)) found.push(`index.html: ${line.trim()}`);
  assert.deepEqual(found, []);
});

test('the "More features" step and the done screen, as built, point to the app', () => {
  const texts = [...deepStrings(KEY_GROUPS), KEYS_ADD_LATER];
  const names = KEY_GROUPS.flatMap((g) => g.keys.map((k) => k.name));
  const result = { server_url: 'https://x.sslip.io', pair_code: 'ABCDEFGH', pair_expires: 2e9, graph: 'off-no-openai-key',
    owner: { username: 'o', password: 'p', totp_uri: 'otpauth://totp/x?secret=AB' }, features_off: names };
  const m = doneModel(result, 0, 'hetzner');
  texts.push(...deepStrings(featuresOff(names)), doneAddLater(m.featuresOff), doneAddLater([]), m.graphOffText);
  for (const t of texts) assert.equal(shellCommand(t), '', t);
  for (const g of KEY_GROUPS.filter((x) => x.later.length)) assert.ok(g.later.some((l) => /Suslik app/.test(l)), `${g.id} says where in the app`);
  texts.push(DONE_HISTORY_TEXT);
});

test('"Connect your services", as built, points to the app, never to a terminal', () => {
  const left = doneServicesLeft(SERVICES.map((s) => s.id), true).items.map((i) => i.text);
  for (const t of [...deepStrings(SERVICE_GROUPS), SERVICES_STEP_INTRO, ...left]) assert.equal(shellCommand(t), '', t);
});

test('the one-time Inbox notices point to the app', () => {
  const all = Object.keys(FEATURE_NAMES);
  for (const setup of [{ graphState: 'off-no-openai-key', featuresOff: all, connectInApp: Object.keys(CONNECT_IN_APP) }, { graphState: 'off-small-machine' }]) {
    for (const n of setupNotices(setup)) {
      assert.equal(shellCommand(n.title), '', n.title);
      assert.equal(shellCommand(n.body), '', n.body);
    }
  }
});

test('the setup driver\'s messages the progress shows have no command either', () => {
  for (const f of ['scripts/setup_boot.py', 'stack/setup/status.py']) {
    const src = readFileSync(join(repo, f), 'utf8');
    for (const m of src.matchAll(/(?:BootError|SetupError|fail)\(\s*((?:f?"(?:[^"\\]|\\.)*"\s*)+)/g)) {
      const text = [...m[1].matchAll(/f?"((?:[^"\\]|\\.)*)"/g)].map((x) => x[1].replace(/\{[^}]*\}/g, 'X')).join('');
      assert.equal(shellCommand(text), '', `${f}: ${text}`);
    }
  }
});
