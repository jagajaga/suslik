// SPDX-License-Identifier: AGPL-3.0-only
// The feature registry maps every gateway route to a feature (scripts/features.py lint --server, which reads the routes
// from the source). This checks that reader against the running server: every route the public server really
// registers must be one the reader found, so a route registered some way the reader cannot see fails here.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { openDb, Store } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SERVER = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

/** [METHOD, path] of fastify's printRoutes tree ("├── /chats (GET, HEAD, POST)", indented 4 per level). */
export function parseRouteTree (text) {
  const out = [];
  const stack = [];
  for (const line of text.split('\n')) {
    const m = line.match(/^(.*?)(?:└──|├──) (.*?)(?: \(([A-Z, ]+)\))?$/);
    if (!m) continue;
    const depth = Math.round(m[1].length / 4);
    stack.length = depth;
    stack[depth] = m[2];
    const full = stack.join('').replace(/\/{2,}/g, '/');
    for (const method of (m[3] || '').split(',').map((s) => s.trim()).filter(Boolean)) out.push([method, full]);
  }
  return out;
}

test('the route tree parser reads nested routes', () => {
  const tree = '└── / (GET, HEAD)\n    ├── api/v1/chats (GET, POST)\n    │   └── /:id (PATCH)\n    └── healthz (GET)\n';
  assert.deepEqual(parseRouteTree(tree), [['GET', '/'], ['HEAD', '/'], ['GET', '/api/v1/chats'], ['POST', '/api/v1/chats'],
    ['PATCH', '/api/v1/chats/:id'], ['GET', '/healthz']]);
});

test('every route the public server registers is one the feature registry reads', async () => {
  const appDir = fs.mkdtempSync(path.join(os.tmpdir(), 'suslik-routes-'));
  const config = loadConfig({ SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex'), SUSLIK_APP_DIR: appDir,
    SUSLIK_MEETINGS_URL: 'http://127.0.0.1:9', SUSLIK_MEETINGS_TOKEN: 'x' });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const app = buildServer({ config, auth, bridge, store, tts: {} });
  await app.ready();
  const live = parseRouteTree(app.printRoutes({ commonPrefix: false }))
    // fastify answers HEAD for every GET by itself; the meetings proxy's wildcard stands for the meetings service's
    // own routes, which the reader lists one by one
    // (printed as a `*` node under the radix tree's shared /api/v1/me prefix)
    .filter(([m, p]) => m !== 'HEAD' && m !== 'OPTIONS' && !p.endsWith('*'));
  await app.close();
  assert.ok(live.length > 150, `only ${live.length} routes: the parser no longer reads fastify's tree`);
  const read = execFileSync('python3', ['scripts/features.py', 'routes', '--server', '.'], { cwd: SERVER, encoding: 'utf8' })
    .split('\n').filter(Boolean).map((l) => l.split(/\s+/).slice(0, 2));
  // a `:name` the reader made of a template literal (`${what}`) stands for the values the loop fills in
  const same = (a, b) => a.split('/').length === b.split('/').length && a.split('/').every((s, i) => s.startsWith(':') || s === b.split('/')[i]);
  const unseen = live.filter(([m, p]) => !read.some(([rm, rp]) => rm === m && same(rp, p))).map(([m, p]) => `${m} ${p}`);
  assert.deepEqual(unseen, [], 'routes scripts/features.py cannot read: register them with a literal path');
});
