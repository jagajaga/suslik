// SPDX-License-Identifier: AGPL-3.0-only
// connectorCustom against the fake server: a keyless custom connector is proposed, approved, imported and switched off
// and deleted; a stale approval and an import that never comes fail with a plain sentence naming the step.
import test from 'node:test';
import assert from 'node:assert/strict';
import {startFakeServer} from '../fixtures/fakes.mjs';
import {Secrets} from '../lib/redact.mjs';
import {CheckFailed, ownerLogin, pairDevices} from '../lib/checks.mjs';
import {connectorCustom, ownerDevice} from '../lib/connect.mjs';

const CODE = 'setup-code-0123456789abcdef';
const FAST = {pollMs: 5, applyTimeoutMs: 2000, switchTimeoutMs: 2000, loginTimeoutMs: 2000, importTimeoutMs: 2000, importPollMs: 10};

async function withDevice(misbehave, extra, fn) {
  const fake = await startFakeServer({setupCode: CODE, misbehave});
  try {
    const {result} = await (await fetch(`${fake.url}/setup/status`, {headers: {'x-setup-code': CODE}})).json();
    const tokens = await pairDevices(fake.url, result.pair_code);
    await ownerLogin(fake.url, result.owner);
    const secrets = new Secrets();
    const lines = [];
    return await fn({fake, dev: ownerDevice(fake.url, tokens.android, result.owner), opts: {...FAST, ...extra, secrets, log: (l) => lines.push(l)}, lines});
  } finally {
    await fake.close();
  }
}

const failsAt = (step, detail) => (e) => {
  assert.ok(e instanceof CheckFailed, `expected CheckFailed, got ${e?.stack ?? e}`);
  assert.equal(e.check, 'connectorCustom');
  assert.match(e.detail, new RegExp(`^step "${step}": `));
  if (detail) assert.match(e.detail, detail);
  return true;
};

test('connectorCustom adds, approves, imports, switches off and deletes a keyless connector', () =>
  withDevice({}, {}, async ({fake, dev, opts, lines}) => {
    await connectorCustom(dev, opts);
    const cx = fake.state.connect;
    assert.equal(cx.connectors.size, 0, 'the connector is deleted again');
    assert.equal(cx.proposals.size, 0);
    assert.ok(lines.some((l) => /episode/.test(l)), 'the wait logs its progress');
    const approve = fake.state.calls.filter((c) => c.path === '/api/v1/secrets/changes' && c.method === 'POST');
    assert.ok(approve.length >= 3, 'enroll, approve, delete');
  }));

test('connectorCustom fails at the approval when the proposal changed since it was read', () =>
  withDevice({connectorStale: true}, {}, async ({fake, dev, opts}) => {
    await assert.rejects(connectorCustom(dev, opts), failsAt('approve', /409 \(stale\)/));
    assert.equal(fake.state.connect.connectors.size, 0);
  }));

test('connectorCustom fails when no episode comes in time, and still deletes the connector', () =>
  withDevice({connectorNoEpisodes: true}, {importTimeoutMs: 150}, async ({fake, dev, opts}) => {
    await assert.rejects(connectorCustom(dev, opts), failsAt('wait for episodes', /not after/));
    assert.equal(fake.state.connect.connectors.size, 0, 'the test connector does not stay');
  }));

test('connectorCustom waits out a source that is unknown for a while, and sends feed-now again until it is accepted', () =>
  withDevice({connectorSourceLate: true}, {sourceTimeoutMs: 2000}, async ({fake, dev, opts}) => {
    await connectorCustom(dev, opts);
    const feeds = fake.state.calls.filter((c) => c.method === 'POST' && c.path.endsWith('/feed-now'));
    assert.ok(feeds.length >= 2, 'feed-now was sent again after the 404');
    assert.equal(fake.state.connect.connectors.size, 0);
  }));

// The source never appears: a late one (listed 150 ms on) raced the 40 ms wait, and on a busy box the poll after
// 40 ms came past 150 ms and found it there (CI, 14 Dec: "Missing expected rejection").
test('connectorCustom gives up on a source that never appears, naming it', () =>
  withDevice({connectorSourceNever: true}, {sourceTimeoutMs: 40}, async ({fake, dev, opts}) => {
    await assert.rejects(connectorCustom(dev, opts), failsAt('wait for episodes', /still unknown after/));
    assert.equal(fake.state.connect.connectors.size, 0);
  }));
