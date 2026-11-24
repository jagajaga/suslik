// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { defaultSize, doCatalog, hetznerCatalog, sizesIn } from '../src/catalog.js';

const load = (name) => JSON.parse(readFileSync(new URL('./fixtures/' + name, import.meta.url), 'utf8'));
const hz = () => hetznerCatalog(load('hetzner-locations.json'), load('hetzner-server-types.json'));
const dg = () => doCatalog(load('do-regions.json'), load('do-sizes.json'));

test('hetzner regions carry id and label', () => {
  assert.deepEqual(hz().regions, [{ id: 'nbg9', label: 'Exampleburg, DE' }, { id: 'hel9', label: 'Samplela, FI' }]);
});

test('hetzner catalog prices are gross monthly for the location', () => {
  const c = hz();
  assert.equal(sizesIn(c.sizes, 'nbg9').find((s) => s.id === 'm4').label, '4 GB · 2 vCPU · €7.49/month');
  assert.equal(sizesIn(c.sizes, 'hel9').find((s) => s.id === 'm4').label, '4 GB · 2 vCPU · €8.21/month');
});

test('sizes under 2 GB and deprecated ones are hidden and 2-4 GB are labelled minimum', () => {
  const ids = hz().sizes.map((s) => s.id);
  assert.ok(!ids.includes('xs1'));
  assert.ok(!ids.includes('old4'));
  const two = hz().sizes.find((s) => s.id === 's2');
  assert.equal(two.label, '2 GB · 1 vCPU · €3.79/month · minimum');
  assert.ok(!hz().sizes.find((s) => s.id === 'm4').label.includes('minimum'));
});

test('default size is the cheapest with at least 4 GB in the region', () => {
  const c = hz();
  assert.equal(defaultSize(c.sizes, 'nbg9'), 'm4');
  assert.equal(defaultSize(c.sizes, 'hel9'), 'hel-only-4');
  assert.equal(defaultSize(c.sizes, 'nowhere'), null);
});

test('default size falls back to the cheapest when nothing has 4 GB', () => {
  const sizes = [{ id: 'a', memGb: 2, priceMonthly: 5, regions: ['r'], priceByRegion: null }];
  assert.equal(defaultSize(sizes, 'r'), 'a');
});

test('do catalog keeps only sizes available in the region, priced in dollars', () => {
  const c = dg();
  assert.deepEqual(c.regions.map((r) => r.id), ['ex1', 'ex2']);
  assert.deepEqual(sizesIn(c.sizes, 'ex1').map((s) => s.id), ['s-2vcpu-2gb', 's-2vcpu-4gb']);
  assert.deepEqual(sizesIn(c.sizes, 'ex2').map((s) => s.id), ['s-2vcpu-4gb', 's-4vcpu-8gb-b']);
  assert.equal(sizesIn(c.sizes, 'ex1')[1].label, '4 GB · 2 vCPU · $24.00/month');
  assert.equal(defaultSize(c.sizes, 'ex1'), 's-2vcpu-4gb');
});

test('catalogs accept the gate\'s raw bytes', () => {
  const bytes = (name) => new TextEncoder().encode(readFileSync(new URL('./fixtures/' + name, import.meta.url), 'utf8'));
  const c = hetznerCatalog(bytes('hetzner-locations.json'), bytes('hetzner-server-types.json'));
  assert.equal(c.regions.length, 2);
});
