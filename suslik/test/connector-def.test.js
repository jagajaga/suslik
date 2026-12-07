// SPDX-License-Identifier: AGPL-3.0-only
// The gateway's connector definition validator is the twin of the engine's
// (connectors/engine/definition.py): the same fixtures, the same reasons, the same digests.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { join } from 'node:path';
import { loadDefinition, definitionDigest, hostAllowed, namespaceFor, groupReason, SCHEMA_PATH } from '../src/connector-def.js';

const HERE = fileURLToPath(new URL('.', import.meta.url));
const REPO = join(HERE, '..', '..');
const FIX = join(REPO, 'tests', 'fixtures', 'connectors');
const read = (...p) => readFileSync(join(...p), 'utf8');
const names = (dir) => readdirSync(join(FIX, dir)).filter((n) => n.endsWith('.json')).sort();
const weather = () => JSON.parse(read(FIX, 'valid', 'my-weather.json'));
const oura = () => JSON.parse(read(FIX, 'valid', 'oura.json'));
function reasons (d, custom = true) {
  try { loadDefinition(JSON.stringify(d), { custom }); } catch (e) { return e.reasons; }
  assert.fail('loaded');
}

for (const name of names('valid')) {
  test(`valid fixture loads: ${name}`, () => {
    loadDefinition(read(FIX, 'valid', name), { custom: name.startsWith('my-') });
  });
}

const wantReasons = JSON.parse(read(FIX, 'reasons.json'));
for (const name of names('invalid')) {
  test(`invalid fixture refused with the engine's reasons: ${name}`, () => {
    assert.throws(() => loadDefinition(read(FIX, 'invalid', name), { custom: true }), (e) => {
      assert.deepEqual(e.reasons, wantReasons[name]);
      return true;
    });
  });
}

test('digests are byte-identical to the engine\'s', () => {
  const want = JSON.parse(read(FIX, 'digests.json'));
  for (const [name, cases] of Object.entries(want)) {
    const text = read(FIX, 'valid', name);
    for (const c of cases) assert.equal(definitionDigest(text, c.transform, c.files ?? null), c.digest, name);
  }
});

test('digest ignores layout and key order, and reads 7.0 as 7 like the engine', () => {
  const d = weather();
  const sorted = JSON.stringify(Object.fromEntries(Object.entries(d).sort()));
  assert.equal(definitionDigest(JSON.stringify(d, null, 4), null), definitionDigest(sorted, null));
  assert.equal(definitionDigest('{"a":7.0,"b":"é"}', ''), definitionDigest('{"b":"é","a":7}', null));
});

test('the image\'s copy of the schema is the engine\'s schema', () => {
  assert.equal(read(SCHEMA_PATH), read(REPO, 'connectors', 'schema.json'));
  const dockerfile = read(HERE, '..', 'Dockerfile');
  assert.match(dockerfile, /^COPY connectors \.\/connectors$/m);
});

test('a URL outside the domains is refused by name', () => {
  const d = weather();
  d.fetch[0].url = 'https://evil.example.net/x';
  assert.ok(reasons(d).some((r) => r.includes('evil.example.net')));
});

for (const [host, ok] of [['api.ouraring.com', true], ['x.api.ouraring.com', false], ['a.example.com', true],
  ['a.b.example.com', false], ['example.com', false], ['API.OURARING.COM', true]]) {
  test(`hostAllowed ${host}`, () => assert.equal(hostAllowed(host, ['api.ouraring.com', '*.example.com']), ok));
}

test('custom ids need the prefix, catalog ids never have it', () => {
  const d = weather();
  assert.ok(reasons(d, false).some((r) => r.includes('my-')));
  d.id = 'weather';
  assert.ok(reasons(d).some((r) => r.includes('my-')));
});

test('unknown filters, template word lists and IP hosts are refused', () => {
  let d = weather();
  d.episodes[0].body = 'High {temperature_2m_max|shout}.';
  assert.ok(reasons(d).some((r) => r.includes('shout')));
  d = weather();
  d.episodes[0].body = 'Sky: sunny, cloudy, rainy, windy. High {temperature_2m_max}.';
  assert.ok(reasons(d).some((r) => r.includes('episodes[0].body')));
  for (const url of ['https://1.2.3.4/x', 'https://0x7f.1/x', 'https://[::1]/x']) {
    d = weather();
    d.fetch[0].url = url;
    assert.ok(reasons(d).some((r) => r.includes('IP address')), url);
  }
});

test('catalog and custom fields stay on their side', () => {
  for (const change of [{ kind: 'mcp' }, { adapter: 'adapter' }, { keys: ['SOME_API_KEY'] },
    { brief: { from: ['daily'], line: '{daily.time}' } }]) {
    assert.ok(reasons({ ...weather(), ...change }).length, JSON.stringify(change));
  }
  const d = oura();
  d.transform = true;
  assert.ok(reasons(d, false).some((r) => r.includes('transform')));
  loadDefinition(JSON.stringify({ ...weather(), transform: true }), { custom: true });
  const keys = { id: 'flights', version: 1, title: 'Flight prices', kind: 'keys', blurb: 'Prices.', keys: ['SERPAPI_KEY'] };
  loadDefinition(JSON.stringify(keys), { custom: false });
});

test('auth shapes follow their kind, numbers are whole, every is bounded', () => {
  let d = oura();
  delete d.auth[1].header;
  assert.ok(reasons(d, false).some((r) => r.includes('auth[1].header')));
  d = oura();
  d.auth[0].kind = 'carrier-pigeon';
  assert.ok(reasons(d, false).some((r) => r.includes('auth[0]')));
  d = weather();
  d.fetch[0].backfillDays = 7.5;
  assert.ok(reasons(d).some((r) => r.includes('fetch[0].backfillDays')));
  for (const [every, ok] of [['30m', true], ['29m', false], ['7d', true], ['169h', false]]) {
    d = weather();
    d.fetch[0].every = every;
    if (ok) loadDefinition(JSON.stringify(d), { custom: true });
    else assert.ok(reasons(d).some((r) => r.includes('fetch[0].every')), every);
  }
});

test('invalid JSON is a reason, not a crash', () => {
  assert.throws(() => loadDefinition('{', { custom: true }), (e) => e.reasons.length === 1);
});

test('a memory group other than the connector\'s own namespace is refused with the engine\'s words', () => {
  const d = weather();
  assert.equal(namespaceFor(d.id), d.memory.group);
  d.memory.group = 'cx_oura';
  assert.deepEqual(reasons(d), [groupReason('my-weather')]);
});

test('the gateway twin refuses a wildcard over a single label; the registry refuses the rest', () => {
  const d = weather();
  d.domains = ['*.com'];
  assert.ok(reasons(d).length > 0);
});
