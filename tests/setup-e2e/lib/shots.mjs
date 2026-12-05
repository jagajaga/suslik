// SPDX-License-Identifier: AGPL-3.0-only
// Screenshots of a run, every secret blacked out, so a person can see the real flow: the start, each
// form, the progress as it ticks, the done and failure screens and the server's pairing page.
//
// What is blacked out (Playwright's `mask`, in black):
//   - every element that carries a secret by its nature (SECRET_TESTIDS, password fields), whatever
//     it shows at the moment;
//   - every element whose text (or a field's value) holds a value the run registered with Secrets,
//     in any form, or the server's IP address or host name (`hide`): the deepest such element,
//     widened to an ancestor while its text overflows a box that does not clip it.
// Before a shot is written the page is read again: if any registered value or hidden name is still
// in text that no mask covers (the page re-rendered in between, say), nothing is written and `take`
// throws ShotLeak; the run fails that scenario. Nothing but the PNG is ever written: no trace, no
// video, no DOM dump.
import {mkdir, writeFile} from 'node:fs/promises';
import path from 'node:path';
import {drawBackground} from './page.mjs';

// contract 8 and the done screen (setup/src/done.js): the elements that hold a secret, a key or the
// server's address. tests/setup-e2e/unit/shots.test.mjs pins this list.
export const SECRET_TESTIDS = Object.freeze([
  'cloud-token', 'ai-anthropic-key', 'ai-openai-key', 'prerelease-fetch-token', 'owner-name',
  'linux-command', 'linux-server', 'server-address', 'signin-user-code', 'signin-paste',
  'done-server-url', 'done-qr', 'done-owner-username', 'done-owner-password', 'done-totp-qr', 'done-totp-text',
]);
// Every "More features" key field (setup/src/keys.js keyTestId), present and future, by its prefix.
export const SECRET_TESTID_PREFIXES = Object.freeze(['more-key-']);
export const MARK = 'data-e2e-mask';
export const KNOWN_SELECTOR = [...SECRET_TESTIDS.map((id) => `[data-testid="${id}"]`),
  ...SECRET_TESTID_PREFIXES.map((p) => `[data-testid^="${p}"]`), 'input[type="password"]'].join(', ');
export const MASK_SELECTOR = `${KNOWN_SELECTOR}, [${MARK}]`;

export class ShotLeak extends Error {
  constructor(label) {
    super(`the "${label}" screenshot would show a secret or the server's address: not written`);
    this.name = 'ShotLeak';
    this.check = 'screenshot-mask';
  }
}

// In the page. Every element under <body> in document order, with its parent's index, its text
// (a field's value) and its parts: its own text nodes as strings and its child elements as indices.
// <script>, <style> and <template> are never painted: their text does not count.
export function snapshotInPage(selector) {
  const all = Array.from(document.querySelectorAll('body *'));
  const index = new Map(all.map((e, i) => [e, i]));
  const unpainted = (e) => e.closest('script, style, template, noscript') !== null;
  return all.map((e) => {
    const field = e instanceof HTMLInputElement || e instanceof HTMLTextAreaElement;
    const silent = unpainted(e);
    const parts = [];
    if (field) parts.push(String(e.value ?? ''));
    else if (!silent) {
      for (const c of e.childNodes) {
        if (c.nodeType === 3) parts.push(c.nodeValue ?? '');
        else if (c.nodeType === 1 && index.has(c)) parts.push(index.get(c));
      }
    }
    return {
      tag: e.tagName,
      parent: index.has(e.parentElement) ? index.get(e.parentElement) : -1,
      text: silent ? '' : field ? String(e.value ?? '') : (e.textContent ?? ''),
      parts,
      covered: e.matches(selector),
    };
  });
}

// In the page: mark the planned elements and every known one, each widened to the nearest
// ancestor whose box holds its text; false if the page is not the one that was read.
export function markInPage({indices, count, tags, known, mark}) {
  const all = Array.from(document.querySelectorAll('body *'));
  if (all.length !== count || all.map((e) => e.tagName).join(',') !== tags) return false;
  const field = (e) => e instanceof HTMLInputElement || e instanceof HTMLTextAreaElement;
  const spills = (e) => {
    if (field(e) || e.clientWidth === 0) return false; // fields clip; an inline box is its text
    const s = getComputedStyle(e);
    return (e.scrollWidth > e.clientWidth + 1 && s.overflowX === 'visible') || (e.scrollHeight > e.clientHeight + 1 && s.overflowY === 'visible');
  };
  const targets = [...indices.map((i) => all[i]), ...all.filter((e) => e.matches(known))];
  for (let e of targets) {
    while (spills(e) && e.parentElement && e.parentElement !== document.body) e = e.parentElement;
    e.setAttribute(mark, '');
  }
  return true;
}

// Node side, pure. `hidden(text)` says whether a text holds something that must not show. An
// element is marked when its text, with every marked descendant cut out, still holds it: the deepest element that shows the value, also when it is split over
// several children. A leak is a marked element that no mask covers (it, or an ancestor).
export function plan(snap, hidden) {
  const n = snap.length;
  const coveredDeep = new Array(n).fill(false);
  for (let i = 0; i < n; i++) coveredDeep[i] = snap[i].covered || (snap[i].parent >= 0 && coveredDeep[snap[i].parent]);
  const hit = snap.map((e) => e.text !== '' && hidden(e.text));
  const marked = new Array(n).fill(false);
  const reduced = snap.map((e) => e.text);
  // children come after their parents in document order: walk backwards so they are decided first.
  // An element's reduced text is its text with every marked descendant cut out.
  for (let i = n - 1; i >= 0; i--) {
    if (!hit[i]) continue;
    reduced[i] = snap[i].parts.map((p) => (typeof p === 'number' ? (marked[p] ? '\u0000' : reduced[p]) : p)).join('');
    marked[i] = hidden(reduced[i]);
  }
  const mark = [];
  const leaks = [];
  for (let i = 0; i < n; i++) {
    if (!marked[i]) continue;
    mark.push(i);
    if (!coveredDeep[i]) leaks.push(i);
  }
  // what the screenshot shows as text: every string part of an element no mask covers
  const shown = snap.filter((e, i) => !coveredDeep[i]).flatMap((e) => e.parts.filter((p) => typeof p === 'string')).join('\n');
  return {mark, leaks, shown};
}

// The whole page in one picture, as a person scrolling it sees it: the viewport made as tall as the page
// for the capture, so the setup page's live background (a fixed canvas, laid out for the viewport) covers
// all of it. A full-page capture of the short viewport paints that canvas once, for the first screen, and
// the still background under it below. Up to 8000 px; the viewport is given back after.
const TALLEST = 8000;
async function wholePage(page, capture) {
  const size = page.viewportSize();
  const tall = size ? await page.evaluate(() => document.documentElement.scrollHeight) : 0;
  const grow = size !== null && tall > size.height && tall <= TALLEST;
  if (grow) {
    await page.setViewportSize({width: size.width, height: tall});
    await page.evaluate(() => window.scrollTo(0, 0));
  }
  await drawBackground(page);   // a frame of the held background, at this size (lib/page.mjs)
  try {
    return await capture();
  } finally {
    if (grow) await page.setViewportSize(size);
  }
}

// `dir` null: `take` does nothing. `record` keeps, in memory only, what each written shot shows as
// text and which known elements it covered, for the tests.
export function createShots({dir, secrets, log = () => {}}) {
  const extra = new Set();
  const counters = new Map();
  const record = [];
  const hidden = (text) => secrets.appearsIn(text) || [...extra].some((v) => text.includes(v));
  const hide = (value) => {
    if (typeof value === 'string' && value.length >= 4) extra.add(value);
  };

  async function attempt(page, label) {
    const snap = await page.evaluate(snapshotInPage, KNOWN_SELECTOR);
    const {mark} = plan(snap, hidden);
    const ok = await page.evaluate(markInPage, {indices: mark, count: snap.length, tags: snap.map((e) => e.tag).join(','), known: KNOWN_SELECTOR, mark: MARK});
    if (!ok) return null;
    // Chromium may refuse the first capture of a page while another page of the run is drawing
    // ("Unable to capture screenshot"): bring this one to the front and try again.
    let png;
    for (let tries = 1; ; tries++) {
      try {
        await page.bringToFront();
        png = await wholePage(page, () => page.screenshot({fullPage: true, mask: [page.locator(MASK_SELECTOR)], maskColor: '#000000', animations: 'disabled', caret: 'hide'}));
        break;
      } catch (e) {
        if (tries >= 5 || !/Unable to capture screenshot/.test(String(e?.message))) throw e;
        await new Promise((r) => setTimeout(r, 1000));
      }
    }
    const after = plan(await page.evaluate(snapshotInPage, MASK_SELECTOR), hidden);
    if (after.leaks.length) return null;
    const known = await page.locator(KNOWN_SELECTOR).evaluateAll((els) => els.map((e) => e.getAttribute('data-testid') ?? e.tagName.toLowerCase()));
    return {png, shown: after.shown, known, label};
  }

  async function take(page, scenario, label) {
    if (!dir) return null;
    for (let i = 0; i < 3; i++) {
      const shot = await attempt(page, label);
      if (!shot) continue;
      const n = (counters.get(scenario) ?? 0) + 1;
      counters.set(scenario, n);
      const file = path.join(dir, scenario, `${String(n).padStart(2, '0')}-${label}.png`);
      await mkdir(path.dirname(file), {recursive: true});
      await writeFile(file, shot.png);
      record.push({scenario, label, file, shown: shot.shown, known: shot.known});
      return file;
    }
    log(`screenshot ${scenario}/${label}: refused, a secret would show`);
    throw new ShotLeak(label);
  }

  return {take, hide, hidden, record, dir};
}
