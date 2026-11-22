#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-only

// End-to-end check against a deployed gateway with a TEST account:
//   SUSLIK_URL=https://suslik.example.com/secure/suslik-app SUSLIK_TEST_USERNAME=.. SUSLIK_TEST_PASSWORD=.. SUSLIK_TEST_TOTP=<base32> node scripts/smoke.mjs
// Signs in, creates a chat, sends "ping", waits for the bot's streamed reply over the
// WebSocket, prints a transcript (never credentials), then deletes the chat.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import WebSocket from 'ws';
import { base32Decode, totpAt } from '../src/auth.js';

const base = (process.env.SUSLIK_URL || 'https://suslik.example.com/secure/suslik-app').replace(/\/$/, '');
const password = process.env.SUSLIK_TEST_PASSWORD;
const secret = base32Decode(process.env.SUSLIK_TEST_TOTP || '');
const text = process.argv[2] || 'ping';
if (!password) { console.error('SUSLIK_TEST_PASSWORD is not set'); process.exit(2); }

async function api (method, path, token, body) {
  const r = await fetch(base + path, {
    method, headers: { ...(body ? { 'content-type': 'application/json' } : {}), ...(token ? { authorization: `Bearer ${token}` } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(`${method} ${path}: ${r.status} ${j.error || ''}`);
  return j;
}

const login = await api('POST', '/api/v1/auth/login', null, { username: process.env.SUSLIK_TEST_USERNAME || '', password, totp: totpAt(secret, Math.floor(Date.now() / 30_000)), deviceName: 'smoke' });
const token = login.token;
console.log('signed in; bot:', login.bot.name);
const chat = await api('POST', '/api/v1/chats', token, { title: 'smoke test' });
console.log('chat', chat.id, chat.sessionKey);
const ws = new WebSocket(base.replace(/^http/, 'ws') + '/api/v1/events', { headers: { authorization: `Bearer ${token}` } });
const seen = { deltas: 0, typing: false, final: null };
const done = new Promise((resolve, reject) => {
  const timer = setTimeout(() => reject(new Error('no bot reply within 120 s')), 120_000);
  ws.on('message', (d) => {
    const e = JSON.parse(d);
    if (e.type === 'typing' && e.chatId === chat.id && e.active) seen.typing = true;
    if (e.type === 'message' && e.message.chatId === chat.id && e.message.role === 'assistant') {
      if (e.message.streaming) seen.deltas++;
      else { seen.final = e.message; clearTimeout(timer); resolve(); }
    }
  });
  ws.on('error', reject);
});
await new Promise((r, j) => { ws.once('open', r); ws.once('error', j); });
// Optional attachments: SUSLIK_FILES=a.png,b.pdf (uploaded in 1 MB chunks, like the app).
const fileIds = [];
for (const f of (process.env.SUSLIK_FILES || '').split(',').filter(Boolean)) {
  const bytes = fs.readFileSync(f);
  const up = await api('POST', '/api/v1/uploads', token, { name: path.basename(f), size: bytes.length });
  for (let off = 0; off < bytes.length; off += 1 << 20) {
    const r = await fetch(`${base}/api/v1/uploads/${up.fileId}`, { method: 'PATCH', headers: { authorization: `Bearer ${token}`, 'upload-offset': String(off), 'content-type': 'application/offset+octet-stream' }, body: bytes.subarray(off, off + (1 << 20)) });
    if (!r.ok) throw new Error(`upload ${f}: ${r.status} ${await r.text()}`);
  }
  console.log(`uploaded ${path.basename(f)} (${bytes.length} bytes) as ${up.mimeType}`);
  fileIds.push(up.fileId);
}
await api('POST', `/api/v1/chats/${chat.id}/messages`, token, { clientId: crypto.randomUUID(), text, attachments: fileIds });
console.log('> ' + text);
let failed = null;
try { await done; } catch (e) { failed = e; }
ws.close();
if (seen.final) console.log(`< ${seen.final.text.slice(0, 300)}\n(streamed updates: ${seen.deltas}, typing shown: ${seen.typing})`);
const history = await api('GET', `/api/v1/chats/${chat.id}/messages?limit=10`, token);
console.log('history:', history.messages.map((m) => `${m.role}: ${m.text.slice(0, 60)}${m.attachments.length ? ` [${m.attachments.map((a) => a.name).join(', ')}]` : ''}`).join(' | '));
if (process.env.SUSLIK_EXPECT && !(seen.final?.text || '').includes(process.env.SUSLIK_EXPECT)) failed = new Error(`reply does not mention ${process.env.SUSLIK_EXPECT}`);
if (!process.env.SUSLIK_KEEP_CHAT) await api('DELETE', `/api/v1/chats/${chat.id}`, token);
await api('POST', '/api/v1/auth/logout', token, {});
if (failed) { console.error(failed.message); process.exit(1); }
