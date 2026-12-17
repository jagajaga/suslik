// SPDX-License-Identifier: AGPL-3.0-only
// The gateway's twin of tests/test_extension_definition.py: the same extension fixtures, the same
// reasons (tests/fixtures/extensions/reasons.json), the same facets read from the same schema.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadDefinition, facetsOf, FACETS, PLACES, SCHEMA_PATH } from '../src/connector-def.js';

const REPO = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const FIX = path.join(REPO, 'tests', 'fixtures', 'extensions');
const RANGES = path.join(FIX, 'ranges');
const REASONS = JSON.parse(fs.readFileSync(path.join(FIX, 'reasons.json'), 'utf8'));
const read = (...p) => fs.readFileSync(path.join(...p), 'utf8');
const names = (dir) => fs.readdirSync(path.join(FIX, dir)).filter((n) => n.endsWith('.json')).sort();
const place = (n) => n.split('--')[0];
const load = (dir, n) => loadDefinition(read(FIX, dir, n), { custom: place(n) === 'custom', place: place(n), baseDir: RANGES });

for (const n of names('valid')) {
  test(`valid ${n}`, () => { load('valid', n); });
}

for (const n of names('invalid')) {
  test(`invalid ${n}`, () => {
    assert.throws(() => load('invalid', n), (e) => { assert.deepEqual(e.reasons, REASONS[n]); return true; });
  });
}

test('every invalid fixture has its reasons', () => {
  assert.deepEqual(Object.keys(REASONS).sort(), names('invalid'));
});

test('facets in schema order', () => {
  const d = JSON.parse(read(FIX, 'valid', 'catalog--telegram-shaped.json'));
  assert.deepEqual(facetsOf(d), ['runs', 'memory', 'backup']);
  assert.ok(FACETS.includes('destination'));
});

test('facets and places come from the schema', () => {
  const schema = JSON.parse(read(SCHEMA_PATH));
  assert.deepEqual([...FACETS], schema.$defs.facet.enum);
  assert.deepEqual([...PLACES], schema.$defs.place.enum);
});

test('older kinds stand for their facets', () => {
  const catalog = (id) => JSON.parse(read(REPO, 'connectors', 'catalog', id, 'connector.json'));
  assert.deepEqual(facetsOf(catalog('slack')), ['tools']);
  assert.deepEqual(facetsOf(catalog('flights')), ['skill']);
  assert.deepEqual(facetsOf(catalog('oura')), ['fetch', 'memory']);
  assert.deepEqual(facetsOf(catalog('garmin')), ['adapter', 'memory']);
  assert.deepEqual(facetsOf(JSON.parse(read(FIX, 'valid', 'destination--disk.json'))), ['destination']);
});

test('the existing catalog still loads, with and without a place', () => {
  const dir = path.join(REPO, 'connectors', 'catalog');
  const ids = fs.readdirSync(dir).filter((id) => fs.existsSync(path.join(dir, id, 'connector.json')));
  assert.ok(ids.length);
  for (const id of ids) {
    const text = read(dir, id, 'connector.json');
    loadDefinition(text, { custom: false, place: 'catalog' });
    loadDefinition(text, { custom: false });
  }
});

test('custom means place custom; an unknown place is a programming error', () => {
  const text = read(FIX, 'valid', 'custom--tools.json');
  loadDefinition(text, { custom: true });
  loadDefinition(text, { custom: false, place: 'custom' });
  assert.throws(() => loadDefinition(text, { custom: false }), (e) => Array.isArray(e.reasons));
  assert.throws(() => loadDefinition(text, { custom: false, place: 'elsewhere' }), (e) => !e.reasons);
});

test('a range set is checked only when the directory is known', () => {
  const text = read(FIX, 'invalid', 'catalog--range-missing.json');
  loadDefinition(text, { custom: false, place: 'catalog' });
  assert.throws(() => loadDefinition(text, { custom: false, place: 'catalog', baseDir: RANGES }));
});

test('the custom schedule bound is thirty minutes', () => {
  const d = JSON.parse(read(FIX, 'invalid', 'custom--runs.json'));
  d.runs[0].schedule = { every: '15m' };
  assert.throws(() => loadDefinition(JSON.stringify(d), { custom: true }),
    (e) => e.reasons.includes('runs[0].schedule.every is 15m; it must be at least 30m.'));
  d.runs[0].schedule = { every: '30m' };
  assert.throws(() => loadDefinition(JSON.stringify(d), { custom: true }),
    (e) => { assert.deepEqual(e.reasons, ["runs is for the catalog's connectors only."]); return true; });
});

test('an engine connector may sign in with keys', () => {
  const d = JSON.parse(read(REPO, 'tests', 'fixtures', 'connectors', 'valid', 'oura.json'));
  d.auth = [{ kind: 'keys' }];
  d.keys = ['SOME_API_KEY'];
  loadDefinition(JSON.stringify(d), { custom: false });
});

test('the platform parts and the registry fixture tree load in their places here too', () => {
  const where = { catalog: 'catalog', platform: 'platform', destinations: 'destination' };
  const roots = [[path.join(REPO, 'connectors', 'platform'), 'platform']];
  for (const [dir, p] of Object.entries(where)) roots.push([path.join(FIX, 'tree', dir), p]);
  let n = 0;
  for (const [dir, p] of roots) {
    for (const id of fs.readdirSync(dir).sort()) {
      const d = loadDefinition(read(dir, id, 'connector.json'), { custom: false, place: p, baseDir: path.join(dir, id) });
      assert.equal(d.id, id);
      n += 1;
    }
  }
  const custom = path.join(FIX, 'tree', 'custom', 'my-steps', 'definition.json');
  loadDefinition(fs.readFileSync(custom, 'utf8'), { custom: true });
  assert.equal(n, 11 + 4 + 1 + 1);
});
