// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { openDb, Store } from '../src/db.js';
import { Auth, totpAt, base32Decode } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { loadConfig } from './test-config.js';
import { Graphs } from '../src/graphs.js';
import { CircleNames, cleanName, parseNames, describeCircle, jaccard } from '../src/circle-names.js';
import { FakeOpenClaw } from './fake-openclaw.js';

// graph-tools heads a circle with its place's title
// ("class2009@lakeside.example"); the model names it like a person would, his own name for it wins and sticks, and a
// circle is named again only when its people change materially.

const people = (n, p = 'p_') => Array.from({ length: n }, (_, i) => `${p}${String(i).padStart(10, '0')}`);
const SCHOOL = { id: 0, key: 'tgchat_100000201', label: 'Lakeside School · class of 2009', title: 'class2009@lakeside.example', kind: 'group', size: 10,
  members: people(10, 'p_a'), evidence: [{ kind: 'group', title: 'class2009@lakeside.example', members: 22, first: '2019-05-18', date: '2026-09-23' }],
  merged: [{ title: 'Board games 2015 2016', kind: 'group', reason: 'overlap', members: 5 }],
  meetings: [{ id: 'r1', title: 'Reunion planning', date: '2026-10-01' }] };
const WORK = { id: 1, key: 'org:northwind.example', label: 'Northwind', title: 'Northwind', kind: 'org', size: 10, members: people(10, 'p_b'),
  evidence: [{ kind: 'org', id: 'northwind.example', title: 'Northwind' }] };
const body = (groups = [SCHOOL, WORK]) => ({
  view: 'network', groups, nodes: [...SCHOOL.members, ...WORK.members].map((id, i) => ({ id, name: `Person ${i}` })), edges: [],
});

/** The chat namer as circle names use it: records what it was asked, answers from `answers` (a list per call). */
function fakeNamer (answers) {
  const calls = [];
  return {
    calls,
    enabled: true,
    async name (text, id, opts) {
      calls.push({ text, id, opts });
      const a = answers.shift();
      if (a instanceof Error) throw a;
      return opts.parse(JSON.stringify({ names: a }));
    },
  };
}

const names = (out) => Object.fromEntries(out.groups.map((g) => [g.key, [g.label, g.nameSource]]));

test('circles get human names from what they are made of; the place heading stays beside it', async () => {
  const namer = fakeNamer([[{ i: 0, name: 'Lakeside School, class of 2009' }, { i: 1, name: 'Northwind' }]]);
  const c = new CircleNames({ db: openDb(':memory:'), namer });
  const out = await c.decorate(body());
  assert.deepEqual(names(out), { tgchat_100000201: ['Lakeside School, class of 2009', 'generated'], 'org:northwind.example': ['Northwind', 'generated'] });
  assert.equal(out.groups[0].placeLabel, 'Lakeside School · class of 2009');
  assert.equal(out.groups[0].title, 'class2009@lakeside.example');
  const asked = namer.calls[0].text;
  assert.match(asked, /group chat «class2009@lakeside\.example» \(22 members\), 2019–2026/);
  assert.match(asked, /email domain northwind\.example/);
  assert.match(asked, /recent meetings of its people: «Reunion planning»/);
  assert.match(asked, /Person 0, Person 1/);
  assert.doesNotMatch(asked, /p_a0/);                                 // no ids
  // cached: the next answer asks nobody
  await c.decorate(body());
  assert.equal(namer.calls.length, 1);
});

test('a circle is named again only when its people change materially', async () => {
  const namer = fakeNamer([[{ i: 0, name: 'School friends' }, { i: 1, name: 'Northwind' }], [{ i: 0, name: 'Lakeside alumni' }]]);
  const c = new CircleNames({ db: openDb(':memory:'), namer });
  await c.decorate(body());
  const few = { ...SCHOOL, members: [...SCHOOL.members.slice(0, 9), 'p_new0000001'] };         // 9 of 11: the same circle
  assert.equal(names(await c.decorate(body([few, WORK]))).tgchat_100000201[0], 'School friends');
  assert.equal(namer.calls.length, 1);
  const many = { ...SCHOOL, members: [...SCHOOL.members.slice(0, 5), ...people(5, 'p_c')] };    // half new
  const out = await c.decorate(body([many, WORK]));
  assert.equal(names(out).tgchat_100000201[0], 'Lakeside alumni');
  assert.equal(namer.calls.length, 2);
  assert.match(namer.calls[1].text, /Names already taken: «Northwind»/);           // only the changed one is asked
  assert.doesNotMatch(namer.calls[1].text, /Circle 1:/);
});

test('his own name wins, sticks through membership changes and a new anchor, and can be given back', async () => {
  const namer = fakeNamer([[{ i: 0, name: 'School friends' }, { i: 1, name: 'Northwind' }], [{ i: 0, name: 'Old classmates' }]]);
  const c = new CircleNames({ db: openDb(':memory:'), namer });
  await c.decorate(body());
  assert.deepEqual(c.rename('tgchat_100000201', '5Б'), { key: 'tgchat_100000201', label: '5Б', nameSource: 'owner', generatedName: 'School friends', placeLabel: 'Lakeside School · class of 2009' });
  assert.deepEqual(names(await c.decorate(body())).tgchat_100000201, ['5Б', 'owner']);
  const moved = { ...SCHOOL, key: 'tgchat_100000202', members: [...SCHOOL.members.slice(0, 8), ...people(2, 'p_d')] };  // 8 of 12
  const out = await c.decorate(body([moved, WORK]));
  assert.deepEqual(names(out).tgchat_100000202, ['5Б', 'owner']);
  assert.equal(c.rename('tgchat_100000202', null).nameSource, 'generated');
  assert.equal(c.rename('nobody-ever', 'x'), null);
});

test('a new circle like one he renamed, while that one is still shown, does not take his name', async () => {
  const namer = fakeNamer([[{ i: 0, name: 'School friends' }, { i: 1, name: 'Northwind' }], [{ i: 0, name: 'Reunion' }]]);
  const c = new CircleNames({ db: openDb(':memory:'), namer });
  await c.decorate(body());
  c.rename('tgchat_100000201', '5Б');
  const twin = { ...SCHOOL, id: 2, key: 'tgchat_999', members: SCHOOL.members.slice(0, 8) };
  const out = names(await c.decorate(body([SCHOOL, WORK, twin])));
  assert.deepEqual(out.tgchat_100000201, ['5Б', 'owner']);
  assert.deepEqual(out.tgchat_999, ['Reunion', 'generated']);
});

test('when the model fails the place heading shows, and it is asked again later', async () => {
  const namer = fakeNamer([new Error('HTTP 529'), [{ i: 0, name: 'Northwind' }]]);
  const c = new CircleNames({ db: openDb(':memory:'), namer });
  const out = await c.decorate(body([WORK]));
  assert.deepEqual(names(out), { 'org:northwind.example': ['Northwind', 'place'] });
  assert.equal(c.row('org:northwind.example').tries, 1);
  await c.decorate(body([WORK]));
  assert.equal(names(await c.decorate(body([WORK])))['org:northwind.example'][1], 'generated');
});

test('a slow model does not hold the answer longer than waitMs', async (t) => {
  // On a mocked clock: the answer comes when waitMs has passed, not a moment before, and the model (which never
  // answers until released) is not waited for. Measured by the wall clock, a loaded CI box overran the bound.
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const turn = () => new Promise((r) => setImmediate(r));
  let release;
  const namer = { enabled: true, name: () => new Promise((resolve) => { release = resolve; }) };
  const c = new CircleNames({ db: openDb(':memory:'), namer, waitMs: 30 });
  let out = null;
  c.decorate(body([WORK])).then((o) => { out = o; });
  await turn();
  t.mock.timers.tick(29);
  await turn();
  assert.equal(out, null, 'it waits for the model up to waitMs');
  t.mock.timers.tick(1);
  await turn();
  assert.ok(out, 'at waitMs it answers without the model');
  assert.equal(out.groups[0].nameSource, 'place');
  release(new Map([[0, 'Northwind']]));
});

test('a one-off chat is marked as one occasion for the model', () => {
  const g = { kind: 'group', members: [], evidence: [{ kind: 'group', title: 'ДР Ники 09.09' }, { kind: 'group', title: 'Дом 1' }],
    merged: [{ title: 'ДР Ники 09.09', reason: 'event' }] };
  const t = describeCircle(g, new Map(), 0);
  assert.match(t, /«ДР Ники 09.09» \(one occasion\)/);
  assert.doesNotMatch(t, /«Дом 1» \(one occasion\)/);
});

test('names that are no names are refused', () => {
  assert.equal(cleanName(' «Wine tasting friends» 🍷 '), 'Wine tasting friends');
  for (const bad of ['class2009@lakeside.example', 'example.io group', '#friends', '', 'x'.repeat(41), 'one two three four five six seven']) {
    assert.equal(cleanName(bad), null, bad);
  }
  assert.deepEqual([...parseNames('{"names":[{"i":0,"name":"Northwind"},{"i":1,"name":"a@b.io"},{"i":0,"name":"dup"}]}')], [[0, 'Northwind']]);
  assert.throws(() => parseNames('no'));
  assert.equal(jaccard(['a', 'b'], ['b', 'c']), 1 / 3);
  assert.match(describeCircle({ kind: 'meetings', evidence: [{ kind: 'attended', title: 'Weekly sync', count: 5 }], members: [] }, new Map(), 3), /^Circle 3:\n- made of: a series of recorded meetings\n- its places: a series of 5 meetings like «Weekly sync»$/);
});

test('the owner renames a circle over HTTP; nobody else can', async () => {
  const SECRET = Buffer.from('12345678901234567890');
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  auth.setPassword('owner password 123');
  auth.setTotpSecret(SECRET);
  const fetchImpl = async () => new Response(JSON.stringify(body()), { status: 200 });
  const circles = new CircleNames({ db, namer: fakeNamer([[{ i: 0, name: 'School friends' }, { i: 1, name: 'Northwind' }]]) });
  const graphs = new Graphs({ url: 'http://g', fetchImpl, circles });
  const app = buildServer({ config, auth, bridge: new Bridge({ store, oc: new FakeOpenClaw(), config }), store, graphs });
  const r = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { password: 'owner password 123', totp: totpAt(SECRET, Math.floor(Date.now() / 30_000)), deviceName: 'Mac' } });
  const owner = { authorization: `Bearer ${r.json().token}` };
  const net = (await app.inject({ url: '/api/v1/graphs/network?limit=250', headers: owner })).json();
  assert.deepEqual(names(net).tgchat_100000201, ['School friends', 'generated']);
  const put = (key, payload, headers = owner) => app.inject({ method: 'PUT', url: `/api/v1/graphs/circles/${encodeURIComponent(key)}/name`, payload, headers });
  const ok = await put('tgchat_100000201', { name: '  Школа   Озёрная ' });
  assert.equal(ok.statusCode, 200, ok.body);
  assert.equal(ok.json().label, 'Школа Озёрная');
  assert.deepEqual(names((await app.inject({ url: '/api/v1/graphs/network?limit=250', headers: owner })).json()).tgchat_100000201, ['Школа Озёрная', 'owner']);
  assert.equal((await put('tgchat_100000201', { name: 'x'.repeat(41) })).statusCode, 400);
  assert.equal((await put('tgchat_100000201', { name: 5 })).statusCode, 400);
  assert.equal((await put('no such', { name: 'x' })).statusCode, 400);
  assert.equal((await put('tgchat_1', { name: 'x' })).statusCode, 404);
  assert.equal((await put('tgchat_100000201', { name: 'x' }, {})).statusCode, 401);
  const t = auth.createTestUser('tester');
  const tr = await app.inject({ method: 'POST', url: '/api/v1/auth/login', payload: { username: 'tester', password: t.password, totp: totpAt(base32Decode(t.totpSecret), Math.floor(Date.now() / 30_000)), deviceName: 'X' } });
  assert.equal((await put('tgchat_100000201', { name: 'x' }, { authorization: `Bearer ${tr.json().token}` })).statusCode, 403);
  assert.equal((await put('tgchat_100000201', { name: null })).json().nameSource, 'generated');
  const index = (await app.inject({ url: '/api/v1/graphs', headers: owner })).json();
  assert.equal(index.maxNetworkNodes, 250);
  assert.equal(index.circleRename, true);
});
