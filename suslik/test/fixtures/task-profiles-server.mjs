// SPDX-License-Identifier: AGPL-3.0-only
// The gateway's task profiles (src/task-profiles.js) on a loopback port, for tests/test_task_profiles_injection.py:
// the real Contours store and TaskProfiles, behind the two bot-listener routes the plugin's hook and graph-tools use.
// Node builtins only, so it runs in the Python test job too.
//   node task-profiles-server.mjs <circles dir> <contours.json> <bearer>
// contours.json: [{name, separate_storage}]. Prints one line {port, ids: {name: id}} on stdout, then serves.
import fs from 'node:fs';
import http from 'node:http';
import { Contours } from '../../src/contours.js';
import { TaskProfiles, TaskProfilesError } from '../../src/task-profiles.js';

const [dir, spec, bearer] = process.argv.slice(2);
const contours = new Contours({ dir, keyring: true });
await contours.create({ contours: JSON.parse(fs.readFileSync(spec, 'utf8')) }, 'test');
// one source, its floor confirmed (empty: the labels alone decide), as the owner does in Memory ▸ Contours
fs.mkdirSync(`${dir}/labels`, { recursive: true });
fs.writeFileSync(`${dir}/labels/status.json`, JSON.stringify({ sources: { tg_: { label: 'Chats' } } }));
contours.setFloors({ floors: [{ source: 'tg_', contours: [] }] }, 'test');
// the owner's own Suslik chat, and someone else's
const chats = { 'agent:main:suslik:owner-chat': { id: 1, user_id: 1 }, 'agent:main:suslik:guest-chat': { id: 2, user_id: 7 } };
const profiles = new TaskProfiles({ contours, store: { chatByKey: (k) => chats[k] || null }, enabled: true });

const server = http.createServer((req, res) => {
  let body = '';
  req.on('data', (c) => { body += c; });
  req.on('end', () => {
    const send = (status, obj) => { res.writeHead(status, { 'content-type': 'application/json' }); res.end(JSON.stringify(obj)); };
    try {
      const b = JSON.parse(body || '{}');
      if (req.url === '/internal/profiles/claim') return send(200, profiles.claim(b));
      if (req.url === '/internal/profiles/take') {
        if (req.headers.authorization !== `Bearer ${bearer}`) return send(401, { error: 'bad token' });
        return send(200, profiles.take(b));
      }
      return send(404, { error: 'not found' });
    } catch (e) {
      return send(e instanceof TaskProfilesError ? e.status : 500, { error: e.message });
    }
  });
});
server.listen(0, '127.0.0.1', () => {
  process.stdout.write(JSON.stringify({ port: server.address().port, ids: Object.fromEntries(contours.live().map((c) => [c.name, c.id])) }) + '\n');
});
