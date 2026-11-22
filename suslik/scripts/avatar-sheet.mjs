// SPDX-License-Identifier: AGPL-3.0-only

// Quality check for the avatar house style: draws avatars for realistic chat titles with the
// real generation code (costs money: one image call each), then renders a contact sheet of
// them circle-cropped at list size (52 px) and 2x (104 px) on the app's dark background.
//   SUSLIK_OPENAI_KEY_FILE=/keys/openai.key node scripts/avatar-sheet.mjs <outDir> [--reuse] [--only=3]
//   --reuse: no API calls, re-render the sheet from <outDir>/avatars/*.webp
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import sharp from 'sharp';
import { loadConfig } from '../src/config.js';
import { openDb, Store } from '../src/db.js';
import { Avatars, avatarPrompt, HOUSE_STYLE, MAIN_ASSET } from '../src/avatars.js';
import { CATEGORY_COLORS } from '../src/chat-look.js';
import { Namer } from '../src/naming.js';

const TOPICS = [
  ['Работа с почтой', 'mail'], ['Chat A', 'fundraising'], ['Fireflies integration setup', 'code'],
  ['Madrid trip', 'travel'], ['Harbor Foundation meeting', 'meetings'], ['Advisor agreement review', 'legal'],
  ['Code review for parser', 'code'], ['Tax return 2026', 'finance'], ['Dentist appointment', 'health'],
  ['Lumen calendar', 'meetings'], ['Monthly update draft', 'writing'], ['Apartment rent', 'home'],
  ['Learning Spanish', 'learning'], ['Research on LLM agents', 'research'], ['Birthday gift ideas', 'shopping'],
  ['Gym plan', 'health'], ['Legal NDA', 'legal'], ['Weekly CEO sync', 'meetings'], ['Music production', 'personal'],
  ['Photo backup', 'other'],
];

const outDir = process.argv[2] || 'avatars-out';
const reuse = process.argv.includes('--reuse');
const only = process.argv.includes('--main-only') ? 0 : (Number((process.argv.find((a) => a.startsWith('--only=')) || '').slice(7)) || TOPICS.length);
const withMain = process.argv.includes('--main') || process.argv.includes('--main-only');
const imgDir = path.join(outDir, 'avatars');
fs.mkdirSync(imgDir, { recursive: true });
const slug = (s) => s.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, '-').replace(/^-|-$/g, '');

const topics = TOPICS.slice(0, only).map(([title, cat], i) => ({ title, cat, file: path.join(imgDir, `${String(i + 1).padStart(2, '0')}-${slug(title)}.webp`) }));
// The main chat's picture is the shipped asset, never generated.
if (withMain) topics.unshift({ title: 'Main', cat: null, file: MAIN_ASSET, main: true });

if (!reuse) {
  const config = loadConfig({ ...process.env, SUSLIK_AVATARS_DIR: fs.mkdtempSync(path.join(os.tmpdir(), 'av-')), SUSLIK_AVATARS_PER_DAY: '100' });
  const store = new Store(openDb(':memory:'));
  const namer = new Namer({ store, config, log: (m) => console.log(m) });
  const avatars = new Avatars({ store, files: null, namer, config, log: (m) => console.log(m) });
  console.log('style:', HOUSE_STYLE);
  let next = withMain ? 1 : 0;
  await Promise.all([0, 1, 2, 3].map(async () => {
    while (next < topics.length) {
      const t = topics[next++];
      try {
        const subject = await namer.iconFor(t.title, t.cat, t.title).catch((e) => { console.log('icon failed', e.message); return ''; });
        if (subject) console.log('subject', t.title, '->', subject);
        const img = await avatars.draw(avatarPrompt(t.title, t.cat, subject), CATEGORY_COLORS[t.cat], t.title);
        fs.writeFileSync(t.file, img);
        console.log('ok', t.title, img.length, 'bytes');
      } catch (e) {
        console.log('FAILED', t.title, e.message);
      }
    }
  }));
}

// --- contact sheet ---
const BG = '#0E1621'; // Telegram-like dark list background
const COLS = 5;
const CELL_W = 220;
const CELL_H = 190;
const esc = (s) => s.replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' })[c]);
const circle = async (file, d) => {
  const mask = Buffer.from(`<svg width="${d}" height="${d}"><circle cx="${d / 2}" cy="${d / 2}" r="${d / 2}" fill="#fff"/></svg>`);
  return sharp(file).resize(d, d, { kernel: 'lanczos3' }).composite([{ input: mask, blend: 'dest-in' }]).png().toBuffer();
};
const present = topics.filter((t) => fs.existsSync(t.file));
const rows = Math.ceil(present.length / COLS);
const W = COLS * CELL_W;
const H = rows * CELL_H + 20;
const layers = [];
let labels = '';
for (const [i, t] of present.entries()) {
  const x = (i % COLS) * CELL_W;
  const y = Math.floor(i / COLS) * CELL_H + 20;
  layers.push({ input: await circle(t.file, 104), left: x + 24, top: y });
  layers.push({ input: await circle(t.file, 52), left: x + 144, top: y + 26 });
  labels += `<text x="${x + CELL_W / 2}" y="${y + 136}" font-family="DejaVu Sans" font-size="15" fill="#E8EDF2" text-anchor="middle">${esc(t.title)}</text>`;
  labels += `<text x="${x + CELL_W / 2}" y="${y + 156}" font-family="DejaVu Sans" font-size="12" fill="#7D8B99" text-anchor="middle">${t.cat || 'main'}</text>`;
}
const sheet = path.join(outDir, 'avatars-contact-sheet.png');
await sharp({ create: { width: W, height: H, channels: 4, background: BG } })
  .composite([...layers, { input: Buffer.from(`<svg width="${W}" height="${H}">${labels}</svg>`), left: 0, top: 0 }])
  .png().toFile(sheet);
console.log('sheet', sheet, `${present.length} avatars`);
