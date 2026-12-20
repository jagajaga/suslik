// SPDX-License-Identifier: AGPL-3.0-only

// The personal agents contract, agents/v1: the golden fixtures every app's tests also read pass the schema and the
// reference checks, and each check can fail (a broken copy of a fixture is refused, saying why).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { openDb, Store } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { buildServer } from '../src/server.js';
import { CONTRACT, CONTRACT_DIR, agentsSchema, knownLayouts, checkBundle, validateAs } from '../src/agents-contract.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const FIXTURES = path.join(CONTRACT_DIR, 'fixtures');
const fixture = (name) => JSON.parse(fs.readFileSync(path.join(FIXTURES, name), 'utf8'));
const names = () => fs.readdirSync(FIXTURES).filter((n) => n.endsWith('.json')).sort();

test('every golden fixture passes the schema and the reference checks', () => {
  assert.ok(names().length >= 3);
  for (const n of names()) assert.deepEqual(checkBundle(fixture(n)), [], n);
});

test('the native layouts are the six of the plan', () => {
  assert.deepEqual(knownLayouts().sort(), ['cards', 'checklist', 'map', 'report', 'table', 'tracker']);
});

test('the fixtures cover every known layout but report, an unknown one, every field type and every action kind', () => {
  const all = names().map(fixture);
  const layouts = new Set(all.flatMap((b) => b.agent.layouts.map((l) => l.type)));
  for (const t of knownLayouts().filter((t) => t !== 'report')) assert.ok(layouts.has(t), t);
  assert.ok([...layouts].some((t) => !knownLayouts().includes(t)), 'an unknown layout type, drawn as the plain list');
  const types = new Set(all.flatMap((b) => b.items.flatMap((i) => Object.values(i.fields).map((v) => v.type))));
  for (const t of agentsSchema().$defs.FieldType.enum) assert.ok(types.has(t), t);
  const kinds = new Set(all.flatMap((b) => [...b.agent.actions, ...b.items.flatMap((i) => i.actions)].map((a) => a.kind)));
  assert.deepEqual([...kinds].sort(), ['act', 'look', 'teach']);
});

test('nothing in the contract names a domain: fixtures use example hosts only', () => {
  for (const n of names()) {
    const urls = JSON.stringify(fixture(n)).match(/https?:\/\/[^"]+/g) || [];
    for (const u of urls) assert.match(new URL(u).hostname, /(^|\.)example\.com$/, `${n}: ${u}`);
  }
  const schema = JSON.stringify(agentsSchema()).toLowerCase();
  for (const word of ['apartment', 'flat', 'flight', 'fare', 'rent', 'listing']) assert.ok(!new RegExp(`\\b${word}`).test(schema), word);
});

/** A copy of the cards fixture changed by `edit`, and the errors it gets. */
function broken (edit) {
  const b = structuredClone(fixture('cards-listings.json'));
  edit(b);
  return checkBundle(b);
}

test('the schema refuses what it must', () => {
  const cases = [
    [(b) => { b.schema = 'agents/v2'; }, /Bundle.schema: must be "agents\/v1"/],
    [(b) => { b.agent.state = 'sleeping'; }, /agent.state: must be one of/],
    [(b) => { delete b.agent.goal; }, /missing goal/],
    [(b) => { b.agent.colour = 'red'; }, /agent.colour: unknown field/],
    [(b) => { b.agent.schedule.everyMinutes = 1; }, /everyMinutes: below 15/],
    [(b) => { b.agent.schedule.activeHours.from = '25:00'; }, /from: does not match/],
    [(b) => { b.items[0].fields.price = { type: 'money', amount: 1 }; }, /price: missing currency/],
    [(b) => { b.items[0].fields.price = { type: 'gold', value: 1 }; }, /price: matches none of oneOf/],
    [(b) => { b.items[0].fields.Price = { type: 'text', value: 'x' }; }, /Price \(name\): does not match/],
    [(b) => { b.agent.layouts[0] = { id: 'x', type: 'table' }; }, /missing columns/],
    [(b) => { b.agent.layouts[0] = { id: 'x', type: 'tracker', titleField: 'title' }; }, /missing series/],
    [(b) => { b.agent.actions[0].kind = 'run'; }, /kind: must be one of/],
    [(b) => { b.runs[0].steps[0].kind = 'debug'; }, /kind: must be one of/],
    [(b) => { b.agent.permissions = ['look', 'look']; }, /not unique/],
  ];
  for (const [edit, re] of cases) {
    const errors = broken(edit);
    assert.ok(errors.some((e) => re.test(e)), `${re}: ${JSON.stringify(errors)}`);
  }
});

test('the reference checks refuse what the schema cannot see', () => {
  const cases = [
    [(b) => { b.items[0].fields.photos.urls[0] = 'https://localhost/photo'; }, /public HTTPS image/],
    [(b) => { b.agent.actions.push(b.agent.actions[0]); }, /action id appears twice/],
    [(b) => { b.agent.layouts[0].titleField = 'name'; }, /name is not one of the agent's fields/],
    [(b) => { b.agent.layouts[1].geoField = 'title'; }, /geoField title is text, not geo/],
    [(b) => { b.items[0].fields.extra = { type: 'text', value: 'x' }; }, /field extra is not one of/],
    [(b) => { b.items[0].fields.rooms = { type: 'text', value: '2' }; }, /field rooms is text, the agent says number/],
    [(b) => { b.items[0].status = 'archived'; }, /status archived is not in the pipeline/],
    [(b) => { b.items[1].key = b.items[0].key; }, /appears twice \(one key is one item\)/],
    [(b) => { b.agent.permissions = ['look', 'teach']; }, /contact: act is not in the agent's permissions/],
    [(b) => { delete b.agent.actions[3].payload.intent; }, /an act action says what to prepare/],
    [(b) => { b.agent.actions[0].payload.open = 'title'; }, /open title is not a link field/],
    [(b) => { b.agent.state = 'paused'; }, /paused needs a pauseReason/],
    [(b) => { b.agent.pauseReason = 'user'; }, /running has a pauseReason/],
    [(b) => { b.runs[0].steps[1].ruleId = 'rule_9'; }, /names rule rule_9/],
  ];
  for (const [edit, re] of cases) {
    const errors = broken(edit);
    assert.ok(errors.some((e) => re.test(e)), `${re}: ${JSON.stringify(errors)}`);
  }
});

test('single definitions validate on their own (the server checks a reported item or action this way)', () => {
  const item = fixture('tracker-table-fares.json').items[0];
  assert.deepEqual(validateAs(item, 'ResultItem'), []);
  assert.ok(validateAs({ ...item, points: { price: [{ ts: 1, value: 'cheap' }] } }, 'ResultItem').length);
  assert.throws(() => validateAs({}, 'Nope'), /no definition/);
});

test('GET /api/v1/agents/schema answers the contract, signed in only', async (t) => {
  const config = loadConfig({ SUSLIK_PACE_MS: '0', SUSLIK_SECRET_KEY: crypto.randomBytes(32).toString('hex') });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const app = buildServer({ config, auth, bridge: new Bridge({ store, oc: new FakeOpenClaw(), config }), store });
  t.after(() => app.close());
  const { token } = auth.issueToken('Phone');
  const res = await app.inject({ method: 'GET', url: '/api/v1/agents/schema', headers: { authorization: `Bearer ${token}` } });
  assert.equal(res.statusCode, 200);
  assert.equal(res.json().$defs.Bundle.properties.schema.const, CONTRACT);
  const anon = await app.inject({ method: 'GET', url: '/api/v1/agents/schema' });
  assert.equal(anon.statusCode, 401);
});
