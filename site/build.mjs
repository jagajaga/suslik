#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-only
// Builds the landing page, site/dist/index.html: one self-contained file (the look, the page's layout and
// the mascot inline; no script, nothing fetched), so serving it is copying one file.
//   node site/build.mjs [--out <dir>]
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
export const LOOK = join(here, '../suslik/assets/look.css');
export const MASCOT = join(here, '../suslik/assets/mascot.webp');

/** The page as a string. */
export function build() {
  const style = readFileSync(LOOK, 'utf8') + readFileSync(join(here, 'style.css'), 'utf8');
  const mascot = `data:image/webp;base64,${readFileSync(MASCOT).toString('base64')}`;
  const page = readFileSync(join(here, 'index.html'), 'utf8')
    .replace('{{STYLE}}', () => style).replace('{{MASCOT}}', () => mascot);
  if (/\{\{[A-Z_]+\}\}/.test(page)) throw new Error('site/index.html has a placeholder build.mjs does not fill');
  return page;
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const at = process.argv.indexOf('--out');
  const out = at > 0 ? process.argv[at + 1] : join(here, 'dist');
  mkdirSync(out, { recursive: true });
  writeFileSync(join(out, 'index.html'), build());
  console.log(join(out, 'index.html'));
}
