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
  assert.equal(c.sizes.find((s) => s.id === 'm4').priceByRegion.hel9, 8.21);
  // in hel9 the same 4 GB · 2 vCPU costs less as hel-only-4, so m4 is not offered there
  assert.deepEqual(sizesIn(c.sizes, 'hel9').map((s) => s.id), ['s2', 'hel-only-4', 'l8']);
});

test('sizes under 2 GB and deprecated ones are hidden and 2-4 GB are labelled minimum', () => {
  const ids = hz().sizes.map((s) => s.id);
  assert.ok(!ids.includes('xs1'));
  assert.ok(!ids.includes('old4'));
  const two = hz().sizes.find((s) => s.id === 's2');
  assert.equal(two.label, '2 GB · 1 vCPU · €3.79/month · minimum');
  assert.ok(!hz().sizes.find((s) => s.id === 'm4').label.includes('minimum'));
});

test('default is 16 GB, then the nearest smaller size in that region', () => {
  const c = hz();
  assert.equal(defaultSize(c.sizes, 'nbg9'), 'xl16');
  assert.equal(defaultSize(c.sizes, 'hel9'), 'l8');
  assert.equal(defaultSize(c.sizes, 'nowhere'), null);
});

test('only orderable plans compete at each region’s monthly price', () => {
  const plan = (name, cores, a, b) => ({
    name, cores, memory: 16,
    prices: [{ location: 'nbg9', price_monthly: { gross: a } }, { location: 'hel9', price_monthly: { gross: b } }],
  });
  const { sizes } = hetznerCatalog(load('hetzner-locations.json'), { server_types: [
    plan('one', 8, 24, 21), plan('two', 4, 20, 25),
    { ...plan('unavailable', 8, 1, 1), locations: [{ name: 'nbg9', available: false }] },
    { ...plan('retired', 8, 1, 1), deprecation: { announced: 'yesterday' } },
  ] });
  assert.equal(defaultSize(sizes, 'nbg9'), 'two');
  assert.equal(defaultSize(sizes, 'hel9'), 'one');
  assert.equal(defaultSize(sizes.map((s) => ({ ...s, memGb: 32 })), 'nbg9'), 'two');
});

test('default size falls back to the cheapest when nothing has 4 GB', () => {
  const sizes = [{ id: 'a', memGb: 2, priceMonthly: 5, regions: ['r'], priceByRegion: null }];
  assert.equal(defaultSize(sizes, 'r'), 'a');
});

test('do catalog keeps only sizes available in the region, priced in dollars', () => {
  const c = dg();
  assert.deepEqual(c.regions.map((r) => r.id), ['ex1', 'ex2']);
  assert.deepEqual(sizesIn(c.sizes, 'ex1').map((s) => s.id), ['s-2vcpu-2gb', 's-2vcpu-4gb', 's-8vcpu-16gb']);
  assert.deepEqual(sizesIn(c.sizes, 'ex2').map((s) => s.id), ['s-2vcpu-4gb', 's-4vcpu-8gb-b']);
  assert.equal(sizesIn(c.sizes, 'ex1')[1].label, '4 GB · 2 vCPU · $24.00/month');
  assert.equal(defaultSize(c.sizes, 'ex1'), 's-8vcpu-16gb');
});

test('catalogs accept the gate\'s raw bytes', () => {
  const bytes = (name) => new TextEncoder().encode(readFileSync(new URL('./fixtures/' + name, import.meta.url), 'utf8'));
  const c = hetznerCatalog(bytes('hetzner-locations.json'), bytes('hetzner-server-types.json'));
  assert.equal(c.regions.length, 2);
});

// The live Hetzner list of 2026-12 had 20 sizes, three of them "4 GB · 2 vCPU" at €5.49, €5.99 and €19.49, and a
// 2 GB "minimum" at €11.49, dearer than the 4 GB plan: only sizes nothing beats are offered.
test('a size another beats on memory, vCPUs and price is not offered', () => {
  const at = (id, memGb, vcpus, price) => ({ id, memGb, vcpus, priceMonthly: price, priceByRegion: null, label: id, regions: ['r'] });
  const sizes = [at('cx23', 4, 2, 5.49), at('cax11', 4, 2, 5.99), at('cx33', 8, 4, 8.49), at('cpx12', 2, 1, 11.49),
    at('cpx22', 4, 2, 19.49), at('ccx13', 8, 2, 42.99), at('ccx43', 64, 16, 275.99), at('twin', 4, 2, 5.49)];
  assert.deepEqual(sizesIn(sizes, 'r').map((s) => s.id), ['cx23', 'cx33', 'ccx43']);
  assert.equal(defaultSize(sizes, 'r'), 'cx33');
  // a 2 GB size cheaper than every 4 GB one stays: it is the minimum, for less
  assert.deepEqual(sizesIn([at('s2', 2, 1, 3.79), at('m4', 4, 2, 5.49)], 'r').map((s) => s.id), ['s2', 'm4']);
});

// The region to preselect follows the browser's time zone (catalog.js regionForTimeZone).
import { regionForTimeZone } from '../src/catalog.js';
test('the preselected region is the nearest one the provider offers, by time zone', () => {
  const hz = ['fsn1', 'nbg1', 'hel1', 'ash', 'hil', 'sin'].map((id) => ({ id }));
  const dox = ['nyc3', 'sfo3', 'ams3', 'sgp1', 'lon1', 'fra1', 'tor1', 'blr1', 'syd1'].map((id) => ({ id }));
  const cases = [
    ['Europe/Berlin', 'fsn1', 'fra1'], ['Europe/London', 'fsn1', 'lon1'], ['Europe/Helsinki', 'hel1', 'fra1'],
    ['America/New_York', 'ash', 'nyc3'], ['America/Los_Angeles', 'hil', 'sfo3'], ['America/Toronto', 'ash', 'tor1'],
    ['Asia/Singapore', 'sin', 'sgp1'], ['Asia/Kolkata', 'sin', 'blr1'], ['Australia/Sydney', 'sin', 'syd1'],
    ['Africa/Lagos', 'fsn1', 'fra1'], ['Etc/UTC', 'fsn1', 'nyc3'], ['', 'fsn1', 'nyc3'],
  ];
  for (const [tz, h, d] of cases) {
    assert.equal(regionForTimeZone(hz, tz), h, tz + ' at Hetzner');
    assert.equal(regionForTimeZone(dox, tz), d, tz + ' at DigitalOcean');
  }
  assert.equal(regionForTimeZone([], 'Europe/Berlin'), '');
});
