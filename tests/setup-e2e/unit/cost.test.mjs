// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import {worstCaseEur, enforceCap, CostCapExceeded} from '../lib/cost.mjs';

const st = {prices: [{location: 'nbg1', price_hourly: {gross: '0.0060'}}]};

test('worst case: 3 servers, 2 h, cx23 at nbg1', () => {
  assert.equal(worstCaseEur({serverType: st, location: 'nbg1', ipv4HourlyEur: 0.0008, servers: 3, hours: 2}).toFixed(4), '0.0408');
});

test('worst case rounds hours up', () => {
  const a = worstCaseEur({serverType: st, location: 'nbg1', ipv4HourlyEur: 0.0008, servers: 1, hours: 1.1});
  const b = worstCaseEur({serverType: st, location: 'nbg1', ipv4HourlyEur: 0.0008, servers: 1, hours: 2});
  assert.equal(a, b);
});

test('a location without a price throws', () => {
  assert.throws(() => worstCaseEur({serverType: st, location: 'hel1', ipv4HourlyEur: 0, servers: 1, hours: 1}), /hel1/);
});

test('enforceCap throws above the cap and not at it', () => {
  enforceCap(1, 1);
  enforceCap(0.5, 1);
  assert.throws(() => enforceCap(1.0001, 1), CostCapExceeded);
});

test('enforceCap fails closed on NaN, Infinity and a missing cap', () => {
  assert.throws(() => enforceCap(NaN, 1), CostCapExceeded);
  assert.throws(() => enforceCap(Infinity, 1), CostCapExceeded);
  assert.throws(() => enforceCap(1, NaN), CostCapExceeded);
  assert.throws(() => enforceCap(1, undefined), CostCapExceeded);
});

test('worstCaseEur rejects invalid inputs instead of returning NaN', () => {
  const ok = {serverType: st, location: 'nbg1', ipv4HourlyEur: 0.0008, servers: 1, hours: 1};
  assert.throws(() => worstCaseEur({...ok, ipv4HourlyEur: undefined}), /ipv4HourlyEur/);
  assert.throws(() => worstCaseEur({...ok, ipv4HourlyEur: -1}), /ipv4HourlyEur/);
  assert.throws(() => worstCaseEur({...ok, hours: undefined}), /hours/);
  assert.throws(() => worstCaseEur({...ok, hours: NaN}), /hours/);
  assert.throws(() => worstCaseEur({...ok, servers: 0}), /servers/);
  assert.throws(() => worstCaseEur({...ok, servers: 1.5}), /servers/);
  const bad = {prices: [{location: 'nbg1', price_hourly: {gross: 'abc'}}]};
  assert.throws(() => worstCaseEur({...ok, serverType: bad}), /price/);
  assert.throws(() => worstCaseEur({...ok, serverType: {prices: [{location: 'nbg1'}]}}), /price/);
});
