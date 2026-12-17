#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-only
// Builds the landing page into site/dist/: index.html (the look and the layout inline, no script),
// img/ (the app screenshots it shows, AVIF and WebP at 1x and 2x, with a PNG for a browser without either) and
// js/<hash>/ (its scripts, in a folder named after their contents).
// Serving it is copying the folder over the last one, whose js/<hash>/ stays for pages already open or cached.
//   node site/build.mjs [--out <dir>] [--setup-url <url>]
// --setup-url: where "Start the setup" leads, for a site that serves the setup page somewhere else.
import { createHash } from 'node:crypto';
import { copyFileSync, existsSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { LEGEND, PANEL, details, stack, svg } from './arch.mjs';

const here = dirname(fileURLToPath(import.meta.url));
export const LOOK = join(here, '../suslik/assets/look.css');
/** The setup page, which does the cloud and Linux paths: the same server serves the release's own
 * suslik-setup.html there, the one page origin a release's setup.sh lets follow an install. */
export const SETUP_URL = 'https://jagajaga.me/suslik/setup';

// The screenshots (demo mode only, invented people and data) are the files in site/img, named
// <shot>-<width>.{avif,webp} at 1x and 2x and <shot>-<width>.png at 1x: AVIF first, WebP next, the PNG
// for a browser with neither. The page is light, so are the captures. Sizes come from the PNG.
const IMG = join(here, 'img');

/** The files a shot uses, relative to img/. */
export function shotFiles(name) {
  const files = readdirSync(IMG).filter((f) => new RegExp(`^${name}-\\d+\\.(avif|webp|png)$`).test(f));
  if (files.length === 0) throw new Error(`site/img has no ${name}-*`);
  return files.sort();
}

function pngSize(file) {
  const b = readFileSync(join(IMG, file));
  return { w: b.readUInt32BE(16), h: b.readUInt32BE(20) };
}

function shot(name, alt, eager) {
  const png = shotFiles(name).find((f) => f.endsWith('.png'));
  const { w, h } = pngSize(png);
  const set = (ext) => `img/${name}-${w}.${ext} 1x, img/${name}-${w * 2}.${ext} 2x`;
  return '<picture class="shot">'
    + ['avif', 'webp'].map((ext) => `<source type="image/${ext}" srcset="${set(ext)}">`).join('')
    + `<img src="img/${png}" width="${w}" height="${h}" alt="${alt}" decoding="async"${eager ? ' fetchpriority="high"' : ' loading="lazy"'}>`
    + '</picture>';
}

// The Suslik picture, as the setup and pairing pages show it: head and shoulders above the first card
// (look.css's .mascot), inline so it costs no request. Its rights: REUSE.toml.
/** coaurora, vendored once for the setup page; the landing page serves the same pinned files. */
export const COAURORA = join(here, '../setup/vendor/coaurora/src');

export const MASCOT = join(here, '../suslik/assets/mascot.webp');

// What every path needs before it starts: an AI to think with. The setup page asks it in its step 1
// ("How will Suslik think?") and shows, click by click, where a key comes from.
const NEED_AI = '<li>An AI: a Claude Pro or Max subscription, or a paid API key from Anthropic or OpenAI.</li>';

// Steps 1 and 2 of the setup page, the same on the cloud and Linux paths (setup/src/steps.js WIZARD_STEPS).
const ANSWER_STEPS = `<li><h3>Your AI</h3>
<p>Your Claude subscription, or an API key. The page shows where to get one.</p></li>
<li><h3>About you</h3>
<p>Your name and time zone.</p></li>`;

// The last step of every path, the same everywhere.
const APP_STEP = `<li class="final"><h3>Get the app and scan the code</h3>
<p>Install the app. Scan the code with your phone's camera, or open the link under it. On a Mac, open the link.</p>
<ul class="apps">
<li>${shot('hero-phone', 'Suslik on iPhone: a chat')}<a class="button" href="https://testflight.apple.com/join/ABY4YEQX">iPhone</a><span>Beta, through TestFlight</span></li>
<li>${shot('android', 'Suslik on Android: a chat')}<a class="button" href="https://github.com/jagajaga/suslik-android/releases/latest/download/suslik.apk">Android</a><span>The newest APK</span></li>
<li>${shot('meetings', 'Suslik on the Mac: live meeting notes')}<a class="button" href="https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.dmg">Mac</a><span>macOS 26 or later</span></li>
</ul></li>`;


// Pillar 1's picture: every source the assistant reads (named in site/index.html's {{HUB …}}, separated by
// " · "), on a ring round one memory; positions are worked out here so the page needs no script.
function hub(list) {
  const SOURCES = list.split(' · ');
  const at = SOURCES.map((_, i) => {
    const a = -Math.PI / 2 + (2 * Math.PI * i) / SOURCES.length;
    return [50 + 41 * Math.cos(a), 50 + 40 * Math.sin(a)].map((v) => Math.round(v * 10) / 10);
  });
  const lines = at.map(([x, y]) => `<line x1="50" y1="50" x2="${x}" y2="${y}"/>`).join('');
  const chips = SOURCES.map((name, i) => `<li style="left:${at[i][0]}%;top:${at[i][1]}%">${name}</li>`).join('');
  return `<figure class="hub" aria-label="${SOURCES.join(', ')}: all flowing into one memory">`
    + `<svg class="hub-lines" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">${lines}</svg>`
    + `<ul class="hub-sources" aria-hidden="true">${chips}</ul>`
    + '<div class="hub-core" aria-hidden="true"><strong>Suslik</strong><span>one memory</span></div></figure>';
}

// The page's scripts. The page and they change together (the page's colours, the aurora's palette), but a browser
// caches each file on its own: one old and one new drew a black page. So the folder's name changes with them.
const SCRIPTS = [
  ...['aurora.js', 'motion.js', 'arch.js'].map((f) => [f, join(here, f)]),
  ...readdirSync(COAURORA).map((f) => [`coaurora/${f}`, join(COAURORA, f)]),
].sort(([a], [b]) => (a < b ? -1 : 1));
export const JS = `js/${SCRIPTS.reduce((h, [name, file]) => h.update(`${name}\0`).update(readFileSync(file)), createHash('sha256')).digest('hex').slice(0, 12)}`;

/** The page as a string. */
export function build({ setupUrl = SETUP_URL } = {}) {
  if (!/^https:\/\/[a-z0-9.-]+(:\d+)?\/[^\s"'<>]*$/.test(setupUrl)) throw new Error(`--setup-url must be an https URL: ${setupUrl}`);
  const style = readFileSync(LOOK, 'utf8') + readFileSync(join(here, 'style.css'), 'utf8');
  const page = readFileSync(join(here, 'index.html'), 'utf8')
    .replace('{{STYLE}}', () => style)
    .replaceAll('{{JS}}', () => JS)
    .replace(/\{\{HUB ([^}]+)\}\}/, (_, list) => hub(list))
    .replace('{{ARCH}}', () => svg() + stack() + LEGEND + details() + PANEL)
    .replaceAll('{{NEED_AI}}', () => NEED_AI)
    .replaceAll('{{ANSWER_STEPS}}', () => ANSWER_STEPS)
    .replaceAll('{{APP_STEP}}', () => APP_STEP)
    .replaceAll('{{SETUP_URL}}', () => setupUrl)
    .replace('{{MASCOT}}', () => `data:image/webp;base64,${readFileSync(MASCOT).toString('base64')}`)
    .replace(/\{\{SHOT ([\w-]+) (.+?)( eager)?\}\}/g, (_, name, alt, eager) => shot(name, alt, Boolean(eager)));
  if (/\{\{[A-Z_]+/.test(page)) throw new Error('site/index.html has a placeholder build.mjs does not fill');
  return page;
}

/** Writes index.html and the images it uses into out. */
export function write(out, opts = {}) {
  for (const d of ['img', 'js']) rmSync(join(out, d), { recursive: true, force: true });   // only what this script writes
  mkdirSync(join(out, 'img'), { recursive: true });
  const page = build(opts);
  writeFileSync(join(out, 'index.html'), page);
  for (const [name, file] of SCRIPTS) {
    mkdirSync(dirname(join(out, JS, name)), { recursive: true });
    copyFileSync(file, join(out, JS, name));
  }
  for (const f of usedImages(page)) {
    if (!existsSync(join(IMG, f))) throw new Error(`site/img/${f} is missing`);
    copyFileSync(join(IMG, f), join(out, 'img', f));
  }
}

/** Every file under img/ the page names in a src or srcset. */
export function usedImages(page) {
  const used = new Set();
  for (const [, v] of page.matchAll(/(?:src|srcset)="([^"]*)"/g)) {
    for (const part of v.split(',')) { const f = part.trim().split(' ')[0]; if (f.startsWith('img/')) used.add(f.slice(4)); }
  }
  return [...used].sort();
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const arg = (name) => { const at = process.argv.indexOf(name); return at > 0 ? process.argv[at + 1] : undefined; };
  const out = arg('--out') ?? join(here, 'dist');
  write(out, { setupUrl: arg('--setup-url') });
  console.log(out);
}
