#!/usr/bin/env node
// SPDX-License-Identifier: AGPL-3.0-only

// A stand-in gateway for the live restart drill (the design notes § Surviving restarts): the real live module
// (src/live.js: frames, storage, acks, resume, end) on a SQLite file, behind a plain WebSocket route with the owner's
// device assumed, no bot and a meetings service that writes each saved call to a file. Kill it and start it again on
// the same --db mid-call to see what a deploy does to a call.
//
//   node scripts/live-drill-gateway.mjs --port 8790 --db /tmp/drill/live.sqlite --out /tmp/drill/meetings.jsonl
//
// Prints one line per frame it gets ("seg 12", "resume", "end") and per saved meeting. Local testing only: no
// sign-in, so it listens on 127.0.0.1 only.
import fs from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import Fastify from 'fastify';
import websocket from '@fastify/websocket';
import { LiveSessions, registerLive } from '../src/live.js';

const arg = (name, def) => {
  const i = process.argv.indexOf(`--${name}`);
  return i > 0 ? process.argv[i + 1] : def;
};
const port = Number(arg('port', '8790'));
const out = arg('out', '/tmp/live-drill-meetings.jsonl');
const db = new DatabaseSync(arg('db', '/tmp/live-drill.sqlite'));
db.exec('PRAGMA journal_mode = WAL');
const log = (m) => console.log(`${new Date().toISOString()} ${m}`);

let n = 0;
const meetingsApi = async (method, p, body) => {
  if (p.startsWith('/v1/calendar')) return { event: null };
  if (method === 'POST' && p === '/v1/transcripts') {
    fs.appendFileSync(out, `${JSON.stringify(body)}\n`);
    log(`meeting saved: ${body.external_id}, ${body.segments.length} segments`);
    return { id: `drill-${++n}`, status: 'queued' };
  }
  throw Object.assign(new Error(`meetings 404 ${p}`), { status: 404 });
};

const live = new LiveSessions({ db, oc: null, ownerName: 'Drill', meetingsApi, log });
const app = Fastify();
await app.register(websocket, { options: { maxPayload: 64 * 1024 } });
app.addHook('onRequest', async (req) => { req.device = { id: 1, user_id: 1 }; });
await app.register(async (api) => registerLive(api, { live, heartbeatMs: Number(arg('heartbeat', '30000')), log }));
app.server.on('upgrade', (req) => log(`socket ${req.url}`));
// Every frame the gateway acts on, one short line each (the drill reads this to see what arrived when).
const original = live.segment.bind(live);
live.segment = (userId, f, from) => { log(`seg ${f.seq}`); return original(userId, f, from); };
for (const name of ['resume', 'start', 'end']) {
  const fn = live[name].bind(live);
  live[name] = (...a) => { log(`${name} ${a[1]?.session || ''}`); return fn(...a); };
}
await app.listen({ port, host: '127.0.0.1' });
log(`live drill gateway on ${port}, pid ${process.pid}`);
for (const sig of ['SIGTERM', 'SIGINT']) {
  process.on(sig, async () => {
    log(`${sig}: closing`);
    await app.close();
    db.close();
    process.exit(0);
  });
}
