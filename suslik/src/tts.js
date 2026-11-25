// SPDX-License-Identifier: AGPL-3.0-only

// Read aloud with ElevenLabs (POST /api/v1/tts): a bot answer's visible text as speech, streamed to the app while
// ElevenLabs makes it, cached on disk per text and voice so a repeat play costs nothing. The key stays on the server.
// Owner only (and test accounts the admin grants for a live check). Limits: characters per request and per day,
// every request logged with its character count (never the text).
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { PassThrough, Readable } from 'node:stream';
import { parseRange } from './files.js';

export const OWNER_ID = 1;

/**
 * Voices offered in the app: ElevenLabs' default voices, which speak every language of the multilingual models in the
 * same voice, so a Russian answer with English terms stays one speaker. The first is the default.
 */
export const TTS_VOICES = [
  { id: 'EXAVITQu4vr4xnSDxMaL', name: 'Sarah', gender: 'female', description: 'Warm, calm, clear', descriptionRu: 'Тёплый, спокойный, чёткий' },
  { id: 'Xb7hH8MSUJpSbSDYk0k2', name: 'Alice', gender: 'female', description: 'Confident, British', descriptionRu: 'Уверенный, британский' },
  { id: 'pFZP5JQG7iQjIQuC4Bku', name: 'Lily', gender: 'female', description: 'Soft, velvety', descriptionRu: 'Мягкий, бархатный' },
  { id: 'nPczCjzI2devNBz1zQrb', name: 'Brian', gender: 'male', description: 'Deep, steady', descriptionRu: 'Низкий, ровный' },
  { id: 'onwK4e9ZLuTAKqWW03F9', name: 'Daniel', gender: 'male', description: 'Measured, newsreader', descriptionRu: 'Размеренный, дикторский' },
];

/** The voice preview: both languages, so the picker shows how a mixed answer sounds. */
export const PREVIEW_TEXT = 'Привет! Так я буду читать ответы вслух. And this is how I sound in English.';

export class TtsError extends Error {
  constructor (status, message, code) { super(message); this.status = status; this.code = code; }
}

const CYRILLIC = /[Ѐ-ӿ]/g;
const LATIN = /[A-Za-z]/g;

/** 'ru' when most letters are Cyrillic, else 'en'. */
export function textLanguage (text) {
  const c = (String(text).match(CYRILLIC) || []).length;
  const l = (String(text).match(LATIN) || []).length;
  return c > 0 && c >= l * 0.5 ? 'ru' : 'en';
}

const host = (url) => {
  try { return new URL(url).hostname.replace(/^www\./, ''); } catch { return ''; }
};

const ENDS_SENTENCE = /[.!?…:;,)»"'”]$/;
const sentence = (line) => (line && !ENDS_SENTENCE.test(line) ? line + '.' : line);

/** Inline markdown → plain words: links and chips by their titles, emphasis, inline code and bare URLs. */
function inline (s) {
  return s
    .replace(/<\/?[a-zA-Z][^>]*>/g, ' ')                                  // html tags
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')                              // images: alt text
    .replace(/\[([^\]]+)\]\((?:[^()]|\([^)]*\))*\)/g, '$1')                // links and source chips: their titles
    .replace(/\[\^[^\]]+\]/g, '')                                          // footnote marks
    .replace(/<((?:https?|suslik):\/\/[^>\s]+)>/g, (_, u) => host(u))      // autolinks
    .replace(/\bsuslik:\/\/\S+/g, '')                                      // bare app links: nothing to say
    .replace(/\bhttps?:\/\/[^\s)>\]]+/g, (u) => host(u))                   // bare URLs: their site
    .replace(/`{1,2}([^`]+?)`{1,2}/g, '$1')                                // inline code (code chips): the words
    .replace(/(\*\*|__)(?=\S)([\s\S]*?\S)\1/g, '$2')                       // bold
    .replace(/(^|[^\w*])\*(?=\S)([^*\n]*?\S)\*(?!\w)/g, '$1$2')            // *italic*
    .replace(/(^|[^\w])_(?=\S)([^_\n]*?\S)_(?![\w])/g, '$1$2')             // _italic_ (not snake_case)
    .replace(/~~(.+?)~~/g, '$1')
    .replace(/\|\|(.+?)\|\|/g, '$1')                                       // spoilers
    .replace(/\\([\\`*_{}[\]()#+\-.!|>~])/g, '$1')                         // escapes
    .replace(/[ \t]+/g, ' ')
    .trim();
}

/**
 * What a listener should hear of a bot answer in markdown: the visible words. Code blocks are not read (a short
 * "code skipped" in the answer's language instead), tables row by row, headings and list items as sentences,
 * links and chips by their titles, bare URLs by their site, no markup.
 */
export function speechText (markdown) {
  const src = String(markdown || '').replace(/\r\n?/g, '\n');
  const lang = textLanguage(src.replace(/```[\s\S]*?(```|$)/g, ''));
  const codeNote = lang === 'ru' ? 'Блок кода пропущен.' : 'Code block skipped.';
  const out = [];
  let para = [];
  const flush = () => {
    if (para.length) out.push(para.join(' '));
    para = [];
  };
  const lines = src.split('\n');
  for (let i = 0; i < lines.length; i++) {
    const raw = lines[i];
    const fence = /^\s*(```|~~~)/.exec(raw);
    if (fence) {
      // Skip to the closing fence (or the end of an unfinished one).
      let j = i + 1;
      while (j < lines.length && !lines[j].trimStart().startsWith(fence[1])) j++;
      flush();
      if (out[out.length - 1] !== codeNote) out.push(codeNote);
      i = j;
      continue;
    }
    let line = raw.trim();
    if (!line) { flush(); continue; }
    if (/^MEDIA:/i.test(line)) continue;                                    // a reply's file, shown as an attachment
    if (/^([-*_])(\s*\1){2,}$/.test(line)) { flush(); continue; }           // horizontal rule
    if (/^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?$/.test(line)) continue; // table separator row
    if (line.startsWith('|')) {                                             // table row: cells as a list
      const cells = line.replace(/^\||\|$/g, '').split('|').map((c) => inline(c)).filter(Boolean);
      flush();
      if (cells.length) out.push(sentence(cells.join(', ')));
      continue;
    }
    line = line.replace(/^(>\s*)+/, '').replace(/^\[!\w+\][-+]?\s*/, '');    // quotes and callouts
    if (!line) continue;
    const heading = /^#{1,6}\s+(.*?)\s*#*$/.exec(line);
    if (heading) { flush(); const h = inline(heading[1]); if (h) out.push(sentence(h)); continue; }
    const item = /^(?:[-*+•]|\d{1,3}[.)])\s+(?:\[[ xX]\]\s+)?(.*)$/.exec(line);
    if (item) { flush(); const t = inline(item[1]); if (t) out.push(sentence(t)); continue; }
    const t = inline(line);
    if (t) para.push(t);
  }
  flush();
  return out.filter(Boolean).join('\n\n').replace(/[ \t]+/g, ' ').trim();
}

/** At most [max] characters, cut at the last sentence (else word) end before it. */
export function clip (text, max) {
  if (text.length <= max) return { text, truncated: false };
  const head = text.slice(0, max);
  const cut = Math.max(head.lastIndexOf('. '), head.lastIndexOf('! '), head.lastIndexOf('? '), head.lastIndexOf('\n'));
  const end = cut > max * 0.3 ? cut + 1 : (head.lastIndexOf(' ') > max * 0.5 ? head.lastIndexOf(' ') : max);
  return { text: head.slice(0, end).trim(), truncated: true };
}

const today = (now = Date.now()) => new Date(now).toISOString().slice(0, 10);

export class Tts {
  /**
   * @param fetch injectable for tests; ElevenLabs is called as POST {apiBase}/v1/text-to-speech/{voice}/stream
   */
  constructor ({ db, store, config, fetch = globalThis.fetch, log = () => {}, now = () => Date.now() }) {
    this.db = db;
    this.store = store;
    this.cfg = config.tts;
    this.fetch = fetch;
    this.log = log;
    this.now = now;
    this.inflight = new Map();
    fs.mkdirSync(this.cfg.cacheDir, { recursive: true });
    db.exec(`
      CREATE TABLE IF NOT EXISTS tts_usage (
        day TEXT NOT NULL, user_id INTEGER NOT NULL,
        chars INTEGER NOT NULL DEFAULT 0, requests INTEGER NOT NULL DEFAULT 0, hits INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (day, user_id));
      -- Test accounts the admin let use read aloud (a live check); goes with the account.
      CREATE TABLE IF NOT EXISTS tts_grants (user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE);`);
  }

  get enabled () { return !!this.cfg.apiKey; }

  allowed (userId) {
    return userId === OWNER_ID || !!this.db.prepare('SELECT 1 FROM tts_grants WHERE user_id = ?').get(userId);
  }

  grant (userId, on = true) {
    if (on) this.db.prepare('INSERT OR IGNORE INTO tts_grants (user_id) VALUES (?)').run(userId);
    else this.db.prepare('DELETE FROM tts_grants WHERE user_id = ?').run(userId);
  }

  usedToday () {
    return this.db.prepare('SELECT COALESCE(SUM(chars), 0) AS c FROM tts_usage WHERE day = ?').get(today(this.now())).c;
  }

  usage (days = 7) {
    return this.db.prepare('SELECT day, SUM(chars) AS chars, SUM(requests) AS requests, SUM(hits) AS hits FROM tts_usage GROUP BY day ORDER BY day DESC LIMIT ?').all(days);
  }

  count (userId, { chars = 0, hit = false }) {
    this.db.prepare(`INSERT INTO tts_usage (day, user_id, chars, requests, hits) VALUES (?, ?, ?, 1, ?)
                     ON CONFLICT (day, user_id) DO UPDATE SET chars = chars + excluded.chars, requests = requests + 1, hits = hits + excluded.hits`)
      .run(today(this.now()), userId, chars, hit ? 1 : 0);
  }

  check (userId) {
    if (!this.allowed(userId)) throw new TtsError(403, 'Read aloud with ElevenLabs is only available to the owner', 'tts_forbidden');
    if (!this.enabled) throw new TtsError(503, 'ElevenLabs is not set up on this server', 'tts_off');
  }

  voice (id) {
    if (id == null || id === '') return TTS_VOICES[0];
    const v = TTS_VOICES.find((x) => x.id === id);
    if (!v) throw new TtsError(400, 'Unknown voice', 'tts_voice');
    return v;
  }

  info (userId) {
    if (!this.allowed(userId)) throw new TtsError(403, 'Read aloud with ElevenLabs is only available to the owner', 'tts_forbidden');
    return {
      available: this.enabled, model: this.cfg.model, format: this.cfg.format, defaultVoice: TTS_VOICES[0].id,
      voices: TTS_VOICES, limits: { perRequest: this.cfg.maxChars, perDay: this.cfg.dayChars }, usedToday: this.usedToday(),
    };
  }

  /** The answer [messageId] ends: its bot messages back to the owner's last one, as one text to read. */
  answerText (chatId, messageId, userId) {
    const chat = this.store.chatById(Number(chatId));
    if (!chat || chat.user_id !== userId) throw new TtsError(404, 'Chat not found', 'tts_not_found');
    const last = this.store.message(chat.id, Number(messageId));
    if (!last || last.hidden || last.role !== 'assistant') throw new TtsError(404, 'No such bot message', 'tts_not_found');
    if (last.streaming) throw new TtsError(409, 'The answer is still being written', 'tts_streaming');
    const rows = this.db.prepare('SELECT id, role, text, hidden FROM messages WHERE chat_id = ? AND id <= ? ORDER BY id DESC LIMIT 50').all(chat.id, last.id);
    const parts = [];
    for (const r of rows) {
      if (r.hidden) continue;
      if (r.role !== 'assistant') break;
      parts.unshift(r.text);
    }
    return parts.join('\n\n');
  }

  cacheKey (voiceId, text) {
    return crypto.createHash('sha256').update([this.cfg.model, voiceId, this.cfg.format, text].join('\u0000')).digest('hex').slice(0, 40);
  }

  cachePath (key) { return path.join(this.cfg.cacheDir, `${key}.${this.ext()}`); }
  ext () { return this.cfg.format.startsWith('opus') ? 'ogg' : 'mp3'; }
  mime () { return this.cfg.format.startsWith('opus') ? 'audio/ogg' : 'audio/mpeg'; }

  /**
   * Speech for a message or a voice preview. Resolves to {stream, size?, range?, headers} once audio can flow
   * (a cache hit, or ElevenLabs answered 200); errors before that are TtsErrors with a clear message.
   */
  async speak ({ userId, chatId, messageId, voiceId, preview = false, rangeHeader = null, what = '' }) {
    this.check(userId);
    const voice = this.voice(voiceId);
    const spoken = preview ? PREVIEW_TEXT : speechText(this.answerText(chatId, messageId, userId));
    if (!spoken) throw new TtsError(422, 'Nothing to read in this message', 'tts_empty');
    const { text, truncated } = clip(spoken, this.cfg.maxChars);
    const key = this.cacheKey(voice.id, text);
    const file = this.cachePath(key);
    const headers = {
      'content-type': this.mime(), 'cache-control': 'private, no-store',
      'x-tts-voice': voice.id, 'x-tts-chars': String(text.length), 'x-tts-truncated': truncated ? '1' : '0',
    };
    // The same text being made right now (a double tap, two devices): wait for it, then play the file.
    if (this.inflight.has(key)) await this.inflight.get(key).catch(() => {});
    const hit = this.fromCache(file, rangeHeader);
    if (hit) {
      this.count(userId, { hit: true });
      this.log(`tts: ${what} user=${userId} chars=${text.length} voice=${voice.name} cache=hit bytes=${hit.size}`);
      return { ...hit, headers: { ...headers, 'x-tts-cache': 'hit', ...hit.headers } };
    }
    const used = this.usedToday();
    if (used + text.length > this.cfg.dayChars) {
      this.log(`tts: ${what} user=${userId} chars=${text.length} refused: day limit (${used}/${this.cfg.dayChars})`);
      throw new TtsError(429, `Today's read-aloud limit is used up (${used} of ${this.cfg.dayChars} characters); it resets at midnight UTC`, 'tts_day_limit');
    }
    const started = this.now();
    const res = await this.upstream(voice.id, text);
    const ttfb = this.now() - started;
    // Characters are spent once ElevenLabs answers: count them now, whatever the app does next.
    this.count(userId, { chars: text.length });
    this.log(`tts: ${what} user=${userId} chars=${text.length} voice=${voice.name} model=${this.cfg.model} cache=miss upstream_ms=${ttfb} day=${used + text.length}/${this.cfg.dayChars}${truncated ? ' truncated' : ''}`);
    return { stream: this.tee(res, key, file, started), headers: { ...headers, 'x-tts-cache': 'miss' } };
  }

  fromCache (file, rangeHeader) {
    let st;
    try { st = fs.statSync(file); } catch { return null; }
    if (!st.size) return null;
    const t = new Date();
    try { fs.utimesSync(file, t, t); } catch { /* LRU order only */ }
    const r = rangeHeader ? parseRange(rangeHeader, st.size) : null;
    if (r && r !== 'unsatisfiable') {
      return { stream: fs.createReadStream(file, { start: r.start, end: r.end }), size: r.end - r.start + 1, status: 206,
        headers: { 'content-range': `bytes ${r.start}-${r.end}/${st.size}`, 'content-length': String(r.end - r.start + 1), 'accept-ranges': 'bytes' } };
    }
    return { stream: fs.createReadStream(file), size: st.size, status: 200, headers: { 'content-length': String(st.size), 'accept-ranges': 'bytes' } };
  }

  async upstream (voiceId, text, model = this.cfg.model) {
    const url = `${this.cfg.apiBase}/v1/text-to-speech/${encodeURIComponent(voiceId)}/stream?output_format=${encodeURIComponent(this.cfg.format)}`;
    let res;
    try {
      res = await this.fetch(url, {
        method: 'POST',
        headers: { 'xi-api-key': this.cfg.apiKey, 'content-type': 'application/json', accept: this.mime() },
        body: JSON.stringify({ text, model_id: model }),
        signal: AbortSignal.timeout(this.cfg.timeoutMs),
      });
    } catch (e) {
      this.log(`tts: ElevenLabs unreachable: ${e.name}`);
      throw new TtsError(502, 'ElevenLabs did not answer', 'tts_upstream');
    }
    if (res.ok && res.body) return res;
    let detail = {};
    try { detail = (await res.json())?.detail || {}; } catch { /* not json */ }
    const status = String(detail.status || detail.code || '');
    this.log(`tts: ElevenLabs ${res.status} ${status || '-'} model=${model}`);
    // A model this account or region can't use: once more with the fallback model.
    if ((res.status === 400 || res.status === 422) && /model/i.test(`${status} ${detail.message || ''}`) && this.cfg.fallbackModel && model !== this.cfg.fallbackModel) {
      return this.upstream(voiceId, text, this.cfg.fallbackModel);
    }
    // ElevenLabs' own error code for a used-up quota (it comes with 401), or Payment Required.
    if (status === 'quota_exceeded' || res.status === 402) throw new TtsError(402, 'The ElevenLabs quota is used up', 'tts_quota');
    if (res.status === 401 || res.status === 403) throw new TtsError(502, 'ElevenLabs refused the API key', 'tts_key');
    if (res.status === 429) throw new TtsError(429, 'ElevenLabs is busy, try again in a moment', 'tts_busy');
    throw new TtsError(502, `ElevenLabs failed (${res.status})`, 'tts_upstream');
  }

  /**
   * ElevenLabs' audio to the app as it arrives and into the cache. If the app goes away the download still finishes
   * (the characters are paid for), so the next play is a cache hit; a cut upstream leaves no cache file.
   */
  tee (res, key, file, started) {
    const out = new PassThrough();
    const tmp = `${file}.${process.pid}.${crypto.randomBytes(4).toString('hex')}.part`;
    const disk = fs.createWriteStream(tmp);
    let clientGone = false;
    let bytes = 0;
    let first = 0;
    out.on('close', () => { clientGone = true; });
    out.on('error', () => { clientGone = true; });
    const done = new Promise((resolve, reject) => {
      const src = Readable.fromWeb(res.body);
      src.on('data', (chunk) => {
        if (!first) first = this.now() - started;
        bytes += chunk.length;
        disk.write(chunk);
        if (!clientGone && !out.destroyed) out.write(chunk);
      });
      src.on('end', () => {
        disk.end(() => {
          try {
            fs.renameSync(tmp, file);
            this.trimCache();
          } catch (e) { this.log(`tts: cache write failed: ${e.code || e.message}`); }
          this.log(`tts: streamed bytes=${bytes} first_byte_ms=${first} total_ms=${this.now() - started}${clientGone ? ' (app left, cached anyway)' : ''}`);
          if (!out.destroyed) out.end();
          resolve();
        });
      });
      src.on('error', (e) => {
        disk.destroy();
        fs.rm(tmp, { force: true }, () => {});
        this.log(`tts: upstream cut after ${bytes} bytes: ${e.name}`);
        if (!out.destroyed) out.destroy(e);
        reject(e);
      });
    });
    this.inflight.set(key, done);
    done.catch(() => {}).finally(() => this.inflight.delete(key));
    return out;
  }

  /** Oldest-played files go first once the cache is over its cap. */
  trimCache () {
    const cap = this.cfg.cacheBytes;
    const files = fs.readdirSync(this.cfg.cacheDir).filter((f) => !f.endsWith('.part')).map((f) => {
      const p = path.join(this.cfg.cacheDir, f);
      const st = fs.statSync(p);
      return { p, size: st.size, at: st.mtimeMs };
    });
    let total = files.reduce((s, f) => s + f.size, 0);
    if (total <= cap) return 0;
    let removed = 0;
    for (const f of files.sort((a, b) => a.at - b.at)) {
      if (total <= cap) break;
      fs.rmSync(f.p, { force: true });
      total -= f.size;
      removed++;
    }
    return removed;
  }
}

/** POST /api/v1/tts {chatId, messageId, voice?} and the voice list / preview, on the authenticated API. */
export function registerTts (api, tts) {
  const send = async (req, reply, args) => {
    try {
      const r = await tts.speak({ ...args, userId: req.device.user_id, rangeHeader: req.headers.range || null });
      reply.code(r.status || 200).headers(r.headers);
      return reply.send(r.stream);
    } catch (e) {
      if (e instanceof TtsError) return reply.code(e.status).send({ error: e.message, code: e.code });
      throw e;
    }
  };
  api.get('/api/v1/tts/voices', async (req, reply) => {
    try { return tts.info(req.device.user_id); } catch (e) {
      if (e instanceof TtsError) return reply.code(e.status).send({ error: e.message, code: e.code });
      throw e;
    }
  });
  api.post('/api/v1/tts', async (req, reply) => {
    const b = req.body || {};
    if (!Number.isInteger(Number(b.chatId)) || !Number.isInteger(Number(b.messageId))) return reply.code(400).send({ error: 'chatId and messageId are required', code: 'tts_bad_request' });
    return send(req, reply, { chatId: Number(b.chatId), messageId: Number(b.messageId), voiceId: b.voice, what: `chat=${Number(b.chatId)} msg=${Number(b.messageId)}` });
  });
  api.post('/api/v1/tts/preview', async (req, reply) => send(req, reply, { preview: true, voiceId: (req.body || {}).voice, what: 'preview' }));
}
