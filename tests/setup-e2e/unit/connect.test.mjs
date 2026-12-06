// SPDX-License-Identifier: AGPL-3.0-only
// lib/connect.mjs against the fake server: each check passes on a well-behaved server and fails on the misbehaviour
// it is there to catch.
import test from 'node:test';
import assert from 'node:assert/strict';
import {startFakeServer} from '../fixtures/fakes.mjs';
import {Secrets} from '../lib/redact.mjs';
import {CheckFailed, ownerLogin, pairDevices} from '../lib/checks.mjs';
import {SECRET_KEY, importsOff, moduleToggle, ownerDevice, secretRoundTrip, telegramLogin} from '../lib/connect.mjs';

const CODE = 'setup-code-0123456789abcdef';
const FAST = {pollMs: 5, applyTimeoutMs: 2000, switchTimeoutMs: 2000, loginTimeoutMs: 2000};

// A finished fake server, paired and signed in to as the run does, and the paired owner device.
async function withDevice(misbehave, fn) {
  const fake = await startFakeServer({setupCode: CODE, misbehave});
  try {
    const status = await (await fetch(`${fake.url}/setup/status`, {headers: {'x-setup-code': CODE}})).json();
    const {result} = status;
    const tokens = await pairDevices(fake.url, result.pair_code);
    await ownerLogin(fake.url, result.owner);
    const secrets = new Secrets();
    return await fn({fake, dev: ownerDevice(fake.url, tokens.android, result.owner), opts: {...FAST, secrets}, secrets});
  } finally {
    await fake.close();
  }
}

const failsWith = (check, detail) => (e) => {
  assert.ok(e instanceof CheckFailed, `expected CheckFailed, got ${e?.stack ?? e}`);
  assert.equal(e.check, check);
  if (detail) assert.match(e.detail, detail);
  return true;
};

test('every connect check passes against a well-behaved server, in the run\'s order', () =>
  withDevice({}, async ({fake, dev, opts}) => {
    await importsOff(dev, opts);
    await secretRoundTrip(dev, opts);
    await moduleToggle(dev, opts);
    await telegramLogin(dev, opts);
    await importsOff(dev, opts);
    const cx = fake.state.connect;
    assert.equal(cx.switches, 3, 'meetings on and off, telegram back off (its sign-in switched it on): no switch for "again"');
    assert.deepEqual([...cx.modules], [], 'every module the checks switched is off again');
    assert.equal(cx.keys[SECRET_KEY], undefined);
    assert.equal(cx.keys.ANTHROPIC_API_KEY, undefined, 'the stand-in keys are cleared');
    assert.equal(cx.keys.ELEVENLABS_API_KEY, undefined);
    assert.equal(cx.login.state, 'cancelled');
    assert.equal(cx.devices.length, 1, 'the device key is set up once for both checks');
  }));

test('importsOff fails when a history import runs before he opts in', () =>
  withDevice({importOnByDefault: true}, ({dev, opts}) => assert.rejects(importsOff(dev, opts), failsWith('importsOff', /telegram history is "importing"/))));

test('importsOff fails when the memory import has fed history before the opt-in, even if the connections look off', () =>
  withDevice({importOnByDefault: true}, ({dev, opts}) => {
    const connectionsLookOff = async (url, init) => {
      const res = await fetch(url, init);
      if (!String(url).endsWith('/api/v1/connect')) return res;
      const body = await res.json();
      for (const c of body.connections) if (c.history) c.history = {state: 'off', message: '', at: 0};
      return new Response(JSON.stringify(body), {status: 200});
    };
    return assert.rejects(importsOff(dev, {...opts, fetch: connectionsLookOff}), failsWith('importsOff', /memory import is importing/));
  }));

test('secretRoundTrip fails when an unsigned change is taken', () =>
  withDevice({secretUnsignedOk: true}, ({dev, opts}) => assert.rejects(secretRoundTrip(dev, opts), failsWith('secretRoundTrip', /unsigned secret.set answered HTTP 200/))));

test('secretRoundTrip fails when the overview answers the value, and never prints it', () =>
  withDevice({secretShowsValue: true}, async ({dev, opts, fake}) => {
    let seen = null;
    await assert.rejects(secretRoundTrip(dev, opts), (e) => ((seen = e), failsWith('secretRoundTrip', /answers the value/)(e)));
    const value = fake.state.connect.keys[SECRET_KEY];
    assert.ok(value, 'the check stopped after setting the key');
    assert.ok(!seen.message.includes(value), 'the value is not in the failure');
  }));

test('moduleToggle fails when switching to the state a module is in starts a new switch', () =>
  withDevice({moduleNotIdempotent: true}, async ({dev, opts, fake}) => {
    await assert.rejects(moduleToggle(dev, opts), failsWith('moduleToggle', /again/));
    assert.equal(fake.state.connect.keys.ANTHROPIC_API_KEY, undefined, 'the stand-in keys are cleared on a failure too');
  }));

test('moduleToggle fails when the switch fails', () =>
  withDevice({moduleSwitchFails: true}, ({dev, opts}) => assert.rejects(moduleToggle(dev, opts), failsWith('moduleToggle', /switching meeting notes on failed/))));

test('moduleToggle fails when meeting notes switch on without their keys', () =>
  withDevice({}, async ({dev, opts, fake}) => {
    fake.state.connect.keys.ANTHROPIC_API_KEY = 'x'.repeat(20);
    fake.state.connect.keys.ELEVENLABS_API_KEY = 'y'.repeat(20);
    // the connection says nothing is missing, so no refusal is expected; a server that refuses anyway fails the switch
    await moduleToggle(dev, opts);
    delete fake.state.connect.keys.ANTHROPIC_API_KEY;
    const lying = async (url, init) => {
      const res = await fetch(url, init);
      if (!String(url).endsWith('/api/v1/connect') || init?.method !== 'GET') return res;
      const body = await res.json();
      for (const c of body.connections) if (c.id === 'meetings') c.needs = [];
      return new Response(JSON.stringify(body), {status: 200});
    };
    await assert.rejects(moduleToggle(dev, {...opts, fetch: lying}), failsWith('moduleToggle', /answered HTTP 400 \(needs_keys\)/));
  }));

// A server that cannot switch meeting notes on (a release without the meetings image): no row, and the switch refused.
function withoutMeetings(refusal = {status: 409, body: {error: "Meeting notes can't be switched on from the app on this server", code: 'unavailable'}}) {
  return async (url, init) => {
    if (String(url).endsWith('/api/v1/connect/meetings/module') && init?.method === 'PUT') {
      return new Response(JSON.stringify(refusal.body), {status: refusal.status});
    }
    const res = await fetch(url, init);
    if (!String(url).endsWith('/api/v1/connect') || init?.method !== 'GET') return res;
    const body = await res.json();
    body.connections = body.connections.filter((c) => c.id !== 'meetings');
    return new Response(JSON.stringify(body), {status: 200});
  };
}

test('moduleToggle passes a server that leaves meeting notes out and refuses them, unless they must be offered', () =>
  withDevice({}, async ({dev, opts, fake}) => {
    const said = [];
    await moduleToggle(dev, {...opts, fetch: withoutMeetings(), log: (l) => said.push(l)});
    assert.equal(fake.state.connect.switches, 0, 'nothing was switched');
    assert.match(said.join('\n'), /not offered on this server: Meeting notes can't be switched on/);
    await assert.rejects(moduleToggle(dev, {...opts, fetch: withoutMeetings(), meetingsOffered: true}),
      failsWith('moduleToggle', /has no meetings module/));
    await assert.rejects(moduleToggle(dev, {...opts, fetch: withoutMeetings({status: 200, body: {id: 'meetings', state: 'switching'}})}),
      failsWith('moduleToggle', /not listed, but switching them on answered HTTP 200, expected 409/));
    await moduleToggle(dev, {...opts, meetingsOffered: true});           // listed: the whole round as before
  }));

test('telegramLogin fails when the QR code comes without its tg://login link', () =>
  withDevice({telegramNoLink: true}, async ({dev, opts, fake}) => {
    await assert.rejects(telegramLogin(dev, opts), failsWith('telegramLogin'));
    assert.equal(fake.state.connect.login.state, 'cancelled', 'a failed check still cancels the sign-in');
    assert.ok(!fake.state.connect.modules.has('telegram'), 'a failed check still switches the module it switched on off');
    await importsOff(dev, opts);                       // so the check after it does not fail because of it
  }));

test('telegramLogin registers the login token as a secret', () =>
  withDevice({}, async ({dev, opts, secrets, fake}) => {
    let link = null;
    const spy = async (url, init) => {
      const res = await fetch(url, init);
      if (!String(url).endsWith('/telegram/login') || init?.method !== 'GET') return res;
      const body = await res.json();
      link ??= body.link ?? null;
      return new Response(JSON.stringify(body), {status: 200});
    };
    await telegramLogin(dev, {...opts, fetch: spy});
    assert.ok(link, 'a link was shown');
    assert.ok(secrets.appearsIn(link), 'the link is masked in logs');
    assert.equal(fake.state.connect.modules.has('telegram'), false);
  }));
