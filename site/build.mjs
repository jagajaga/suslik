#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-only
// Builds the landing page into site/dist/: index.html (the look and the layout inline, no script) and
// img/ (the app screenshots it shows, WebP at 1x and 2x with a PNG for a browser without WebP).
// Serving it is copying the folder.
//   node site/build.mjs [--out <dir>]
import { copyFileSync, existsSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
export const LOOK = join(here, '../suslik/assets/look.css');
/** The setup page, which does the cloud and Linux paths (published there on release day). */
export const SETUP_URL = 'https://jagajaga.github.io/suslik/';

// The screenshots (demo mode only, invented people and data) are the files in site/img, named
// <shot>[-light|-dark]-<width>.webp at 1x and 2x and <shot>[-light|-dark]-<width>.png at 1x: a light and a
// dark capture where the app has both, picked by the reader's colour scheme. Sizes come from the PNG.
const IMG = join(here, 'img');

/** The files a shot uses, relative to img/. */
export function shotFiles(name) {
  const files = readdirSync(IMG).filter((f) => new RegExp(`^${name}(-light|-dark)?-\\d+\\.(webp|png)$`).test(f));
  if (files.length === 0) throw new Error(`site/img has no ${name}-*`);
  return files.sort();
}

function pngSize(file) {
  const b = readFileSync(join(IMG, file));
  return { w: b.readUInt32BE(16), h: b.readUInt32BE(20) };
}

function shot(name, alt, eager) {
  const files = shotFiles(name);
  const schemes = files.some((f) => f.startsWith(`${name}-light-`));
  const dark = schemes ? `${name}-dark` : name;
  const png = files.find((f) => f.startsWith(`${dark}-`) && f.endsWith('.png'));
  const { w, h } = pngSize(png);
  const set = (v) => `img/${v}-${w}.webp 1x, img/${v}-${w * 2}.webp 2x`;
  return '<picture class="shot">'
    + (schemes ? `<source media="(prefers-color-scheme: light)" type="image/webp" srcset="${set(`${name}-light`)}">` : '')
    + `<source type="image/webp" srcset="${set(dark)}">`
    + `<img src="img/${png}" width="${w}" height="${h}" alt="${alt}" decoding="async"${eager ? '' : ' loading="lazy"'}>`
    + '</picture>';
}

// The Suslik picture, as the setup and pairing pages show it: head and shoulders above the first card
// (look.css's .mascot), inline so it costs no request. Its rights: REUSE.toml.
export const MASCOT = join(here, '../suslik/assets/mascot.webp');

// Step 1 of every path: the key, just before it is needed.
const KEY_STEP = `<li><h3>Get a paid API key, or use your Claude subscription</h3>
<p>A paid API key from Anthropic or OpenAI, or a Claude Pro/Max subscription. With a key, set a monthly spending limit there too.</p>
<p class="links"><a href="https://console.anthropic.com/settings/keys">Anthropic key</a> <a href="https://platform.openai.com/api-keys">OpenAI key</a></p>
<p class="note">Or sign in with your Claude subscription during setup.</p></li>`;

// The last step of every path, the same everywhere.
const APP_STEP = `<li class="final"><h3>Get the app and scan the code</h3>
<p>At the end you see a QR code. Install the app on your phone and scan the code with its camera, or open the link shown under it.</p>
<ul class="apps">
<li>${shot('iphone', 'Suslik on iPhone: a chat')}<a class="button" href="https://testflight.apple.com/join/ABY4YEQX">iPhone</a><span>Beta, through TestFlight</span></li>
<li>${shot('chat', 'Suslik on Android: a chat')}<a class="button" href="https://github.com/jagajaga/suslik-android/releases/latest/download/suslik.apk">Android</a><span>The newest APK</span></li>
<li>${shot('mac', 'Suslik on the Mac: live meeting notes')}<a class="button" href="https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.zip">Mac</a><span>macOS 26 or newer</span></li>
</ul></li>`;

/** The page as a string. */
export function build() {
  const style = readFileSync(LOOK, 'utf8') + readFileSync(join(here, 'style.css'), 'utf8');
  const page = readFileSync(join(here, 'index.html'), 'utf8')
    .replace('{{STYLE}}', () => style)
    .replaceAll('{{KEY_STEP}}', () => KEY_STEP)
    .replaceAll('{{APP_STEP}}', () => APP_STEP)
    .replaceAll('{{SETUP_URL}}', () => SETUP_URL)
    .replace('{{MASCOT}}', () => `data:image/webp;base64,${readFileSync(MASCOT).toString('base64')}`)
    .replace(/\{\{SHOT (\w+) (.+?)( eager)?\}\}/g, (_, name, alt, eager) => shot(name, alt, Boolean(eager)));
  if (/\{\{[A-Z_]+/.test(page)) throw new Error('site/index.html has a placeholder build.mjs does not fill');
  return page;
}

/** Writes index.html and the images it uses into out. */
export function write(out) {
  rmSync(join(out, 'img'), { recursive: true, force: true });   // only what this script writes
  mkdirSync(join(out, 'img'), { recursive: true });
  const page = build();
  writeFileSync(join(out, 'index.html'), page);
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
  const at = process.argv.indexOf('--out');
  const out = at > 0 ? process.argv[at + 1] : join(here, 'dist');
  write(out);
  console.log(out);
}
