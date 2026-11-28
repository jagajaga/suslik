// SPDX-License-Identifier: AGPL-3.0-only

// Chat avatars. Every chat has an emoji on its category colour (chat-look.js); once it has a
// meaningful title (the namer's or the user's) a picture is drawn for it in the background
// by an image model, in one house style so the list reads as a coherent icon set, and redrawn
// only when the title changes. The model draws the subject on a transparent canvas; the
// background is ours (the exact category colour), and the subject is scaled to the same size
// on every avatar, leaving room for the app's circular crop.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import sharp from 'sharp';
import { Budget, SerialQueue, postJson, AiError } from './ai.js';
import { BridgeError } from './bridge.js';
import { CATEGORY_COLORS, isMainChat, meaningfulTitle } from './chat-look.js';
import { oneEmoji } from './naming.js';

/** The one house style for every avatar (subject comes after it). */
export const HOUSE_STYLE = [
  'A single flat vector icon from a premium icon set.',
  'Style: minimal geometric flat illustration, bold simple rounded filled shapes;',
  'no outlines, no gradients, no shadows, no texture, no 3D.',
  'Palette: only warm off-white (#F5F0E6) as the main colour, with small accents in soft gold (#F2C46D) and pale coral (#F08A6C); no dark colours.',
  'Exactly one centered object, large and instantly recognisable at 40 pixels, with few details.',
  'Plain solid pure black (#000000) background, nothing else around the object.',
  'No lettering: no text, letters, words or numbers anywhere; no people or faces.',
].join(' ');

/** `subject`: a concrete visual description (Namer.iconFor); without one, the topic itself. */
export function avatarPrompt (title, category, subject = '') {
  return subject
    ? `${HOUSE_STYLE}\nThe object: ${subject}.`
    : `${HOUSE_STYLE}\nThe object symbolises the topic "${title}" (category: ${category}), without writing it.`;
}

export const AVATAR_SIZE = 512;
/** The subject fits in this box (≈60 % of the side: clear of a circular crop with margin). */
export const SUBJECT_BOX = 310;

/**
 * Cuts the subject out of a flat icon painted on a plain background: the background colour is
 * measured in the corners, pixels near it become transparent, and anti-aliased edge pixels
 * are un-blended from it (so no dark fringe on our coloured background). Returns raw RGBA.
 */
export async function keyOut (png, { near = 18, far = 70 } = {}) {
  const { data, info } = await sharp(png).ensureAlpha().raw().toBuffer({ resolveWithObject: true });
  const { width, height } = info;
  const px = (x, y) => (y * width + x) * 4;
  // Background = median of the four 16×16 corners.
  const samples = [[], [], []];
  for (const [cx, cy] of [[0, 0], [width - 16, 0], [0, height - 16], [width - 16, height - 16]]) {
    for (let y = cy; y < cy + 16; y++) for (let x = cx; x < cx + 16; x++) for (let c = 0; c < 3; c++) samples[c].push(data[px(x, y) + c]);
  }
  const bg = samples.map((v) => v.sort((p, q) => p - q)[v.length >> 1]);
  const out = Buffer.alloc(data.length);
  for (let i = 0; i < data.length; i += 4) {
    const d = Math.max(Math.abs(data[i] - bg[0]), Math.abs(data[i + 1] - bg[1]), Math.abs(data[i + 2] - bg[2]));
    const a = Math.min(1, Math.max(0, (d - near) / (far - near))) * (data[i + 3] / 255);
    if (a <= 0) continue;
    for (let c = 0; c < 3; c++) out[i + c] = Math.min(255, Math.max(0, Math.round(bg[c] + (data[i + c] - bg[c]) / a)));
    out[i + 3] = Math.round(a * 255);
  }
  return { data: out, info: { width, height, channels: 4 } };
}

/** Bounding box of the pixels with alpha >= `min` in raw RGBA (faint stray pixels do not count). */
export function opaqueBox ({ data, info }, min = 128) {
  const { width, height } = info;
  let left = width; let top = height; let right = -1; let bottom = -1;
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      if (data[(y * width + x) * 4 + 3] < min) continue;
      if (x < left) left = x;
      if (x > right) right = x;
      if (y < top) top = y;
      if (y > bottom) bottom = y;
    }
  }
  if (right < 0) return null;
  return { left, top, width: right - left + 1, height: bottom - top + 1 };
}

/** Model PNG -> 512×512 WebP: our background colour, the subject cut out, scaled to the house size, centered. */
export async function composeAvatar (png, color) {
  const raw = await keyOut(png);
  const box = opaqueBox(raw);
  if (!box || box.width * box.height < 0.01 * raw.info.width * raw.info.height) throw new AiError('no subject in the image');
  const subject = await sharp(raw.data, { raw: raw.info }).extract(box)
    .resize(SUBJECT_BOX, SUBJECT_BOX, { fit: 'inside', kernel: 'lanczos3' }).png().toBuffer();
  const meta = await sharp(subject).metadata();
  return sharp({ create: { width: AVATAR_SIZE, height: AVATAR_SIZE, channels: 4, background: color } })
    .composite([{ input: subject, left: Math.round((AVATAR_SIZE - meta.width) / 2), top: Math.round((AVATAR_SIZE - meta.height) / 2) }])
    .webp({ quality: 88 })
    .toBuffer();
}

// USD per million tokens: text input, image output (OpenAI price list).
const IMAGE_PRICES = { 'gpt-image-1': [5, 40], 'gpt-image-1-mini': [2, 8], 'gpt-image-1.5': [5, 32] };
export function imageCost (model, usage) {
  const p = IMAGE_PRICES[model];
  if (!p || !usage) return 0;
  return ((usage.input_tokens ?? 0) * p[0] + (usage.output_tokens ?? 0) * p[1]) / 1e6;
}

/** The owner's official Suslik picture (512×512 JPEG), the main chat's fixed avatar. */
export const MAIN_ASSET = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'assets', 'suslik-main.jpg');
const RETRY_MS = 60 * 60_000;

export class Avatars {
  constructor ({ store, files, bridge = null, namer = null, config, fetch: fetchImpl = globalThis.fetch, log = () => {}, now = () => Date.now(), mainAsset = MAIN_ASSET }) {
    this.store = store;
    this.db = store.db;
    this.files = files;
    this.bridge = bridge;
    this.namer = namer;
    this.ai = config.ai;
    this.dir = config.ai.avatarsDir;
    this.fetch = fetchImpl;
    this.log = log;
    this.now = now;
    this.mainAsset = mainAsset;
    this.budget = new Budget(this.db, 'avatar', this.ai.avatarsPerDay, now);
    this.queue = new SerialQueue((id, args) => this.run(id, args), log);
    this.failed = new Map(); // chatId -> { title, tries, at }
    this.backfillTimer = null;
    fs.mkdirSync(this.dir, { recursive: true });
    this.onChat = (chat) => this.consider(chat.id);
    bridge?.on('chat', this.onChat);
  }

  get enabled () { return !!this.ai.openaiKey; }

  /** Whether this chat needs a (new) picture now. */
  wants (row) {
    if (!row || row.deleted || row.avatar_mode === 'emoji') return false;
    if (isMainChat(row)) return !row.avatar_file_id && fs.existsSync(this.mainAsset);
    const title = meaningfulTitle(row);
    if (!title || title === row.avatar_title) return false;
    const f = this.failed.get(row.id);
    if (f && f.title === title && (f.tries >= 3 || this.now() - f.at < RETRY_MS)) return false;
    return true;
  }

  consider (chatId) {
    if (this.queue.has(chatId)) return;
    const row = this.store.chatById(chatId);
    if (!this.wants(row)) return;
    if (!this.enabled && !isMainChat(row)) return;
    this.queue.push(chatId);
  }

  async run (chatId) {
    let row = this.store.chatById(chatId);
    if (!this.wants(row)) return null;
    if (isMainChat(row)) return this.ensureMain(row);
    const title = meaningfulTitle(row);
    const category = CATEGORY_COLORS[row.category] ? row.category : 'other';
    let image;
    try {
      const subject = await this.namer?.iconFor(title, category, chatId).catch(() => '') || '';
      image = await this.draw(avatarPrompt(title, category, subject), CATEGORY_COLORS[category], chatId);
    } catch (e) {
      const f = this.failed.get(chatId);
      this.failed.set(chatId, { title, tries: f?.title === title ? f.tries + 1 : 1, at: this.now() });
      this.log(`avatar chat ${chatId} failed: ${e.message}`);
      return null;
    }
    this.failed.delete(chatId);
    row = this.store.chatById(chatId);
    // Renamed or switched to emoji while drawing: this picture is stale.
    if (!row || row.avatar_mode === 'emoji') return null;
    return this.install(row, image, title);
  }

  /** One image call -> composed WebP. Counts against the daily budget. */
  async draw (prompt, color, chatId = '-') {
    if (!this.enabled) throw new AiError('no OpenAI key');
    if (!this.budget.take()) throw new AiError(`daily budget of ${this.ai.avatarsPerDay} pictures used up`);
    const model = this.ai.imageModel;
    const quality = this.ai.imageQuality;
    const r = await postJson(this.fetch, 'https://api.openai.com/v1/images/generations', {
      authorization: `Bearer ${this.ai.openaiKey}`,
    }, { model, prompt, n: 1, size: '1024x1024', quality, background: 'opaque', output_format: 'png' }, 180_000);
    const b64 = r.data?.[0]?.b64_json;
    if (!b64) throw new AiError('no image in the response');
    const cost = imageCost(model, r.usage);
    this.budget.addCost(cost);
    this.log(`avatar chat ${chatId} model=${model} quality=${quality} in=${r.usage?.input_tokens ?? '?'} out=${r.usage?.output_tokens ?? '?'} cost≈$${cost.toFixed(4)}`);
    return composeAvatar(Buffer.from(b64, 'base64'), color);
  }

  /** Stores the picture as a file of the chat's owner and points the chat at it. */
  install (row, image, forTitle, { ext = 'webp', mime = 'image/webp' } = {}) {
    const id = 'a' + crypto.randomBytes(12).toString('base64url');
    const rel = `${row.id}-${id}.${ext}`;
    fs.writeFileSync(path.join(this.dir, rel), image, { mode: 0o644 });
    this.db.prepare(`INSERT INTO files (id, user_id, origin, name, mime, size, received, rel_path, width, height, created_at)
                     VALUES (?, ?, 'avatar', ?, ?, ?, ?, ?, ?, ?, ?)`)
      .run(id, row.user_id, `avatar-${row.id}.${ext}`, mime, image.length, image.length, rel, AVATAR_SIZE, AVATAR_SIZE, Math.floor(this.now() / 1000));
    const old = row.avatar_file_id;
    const fresh = this.store.updateChat(row.id, { avatar_file_id: id, avatar_title: forTitle, avatar_version: (row.avatar_version || 0) + 1 });
    this.removeFile(old);
    this.bridge?.emitChat(fresh);
    return fresh;
  }

  removeFile (fileId) {
    if (!fileId) return;
    const f = this.db.prepare("SELECT * FROM files WHERE id = ? AND origin = 'avatar'").get(fileId);
    if (!f) return;
    fs.rmSync(path.join(this.dir, f.rel_path), { force: true });
    this.db.prepare('DELETE FROM files WHERE id = ?').run(fileId);
  }

  /** The main chat's fixed picture: the shipped asset, never drawn or redrawn per topic. */
  ensureMain (row) {
    return this.install(row, fs.readFileSync(this.mainAsset), 'Main', { ext: 'jpg', mime: 'image/jpeg' });
  }

  // --- app requests ---

  view (row) {
    return this.bridge ? this.bridge.chatView(row) : row;
  }

  requireChat (chatId, userId) {
    const chat = this.store.chatById(Number(chatId));
    if (!chat || (userId != null && chat.user_id !== userId)) throw new BridgeError(404, 'Chat not found');
    return chat;
  }

  /** Queues a new picture (optionally re-naming the chat first). */
  async regenerate (chatId, userId, { retitle = false } = {}) {
    let row = this.requireChat(chatId, userId);
    if (isMainChat(row)) throw new BridgeError(409, 'The main chat has a fixed avatar');
    if (!this.enabled) throw new BridgeError(501, 'Avatar pictures are not enabled on this server');
    if (!this.budget.available()) throw new BridgeError(429, 'No more pictures today, try again tomorrow');
    this.failed.delete(row.id);
    row = this.store.updateChat(row.id, { avatar_mode: 'auto', avatar_title: '' });
    if (retitle && this.namer) {
      this.namer.request(row.id).then(() => this.consider(row.id)).catch(() => {});
    } else if (!meaningfulTitle(row) && this.namer) {
      // No title worth drawing yet: name the chat; the picture follows the name.
      this.namer.request(row.id).then(() => this.consider(row.id)).catch(() => {});
    } else {
      this.consider(row.id);
    }
    return this.view(row);
  }

  /** Emoji only: drops the picture; an optional custom emoji replaces the namer's. */
  useEmoji (chatId, userId, emoji) {
    const row = this.requireChat(chatId, userId);
    if (isMainChat(row)) throw new BridgeError(409, 'The main chat has a fixed avatar');
    const fields = { avatar_mode: 'emoji', avatar_file_id: null, avatar_title: '', avatar_version: (row.avatar_version || 0) + 1 };
    if (emoji != null && emoji !== '') {
      const e = oneEmoji(emoji);
      if (!e || e !== String(emoji).trim()) throw new BridgeError(400, 'emoji must be a single emoji');
      fields.custom_emoji = e;
    }
    const old = row.avatar_file_id;
    const fresh = this.store.updateChat(row.id, fields);
    this.removeFile(old);
    this.bridge?.emitChat(fresh);
    return this.view(fresh);
  }

  /** Draws pictures for existing chats in the background, most recent first. */
  startBackfill (everyMs = 30_000) {
    if (this.backfillTimer) return;
    const tick = () => {
      if (this.queue.running || this.queue.pending.size) return;
      const next = this.store.chats().find((c) => this.wants(c) && (this.enabled ? this.budget.available() : isMainChat(c)));
      if (next) this.queue.push(next.id);
    };
    setTimeout(tick, 1000).unref?.();
    this.backfillTimer = setInterval(tick, everyMs);
    this.backfillTimer.unref?.();
  }

  stop () {
    clearInterval(this.backfillTimer);
    this.backfillTimer = null;
    this.bridge?.off('chat', this.onChat);
  }
}
