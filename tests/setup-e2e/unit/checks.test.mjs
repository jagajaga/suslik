// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import {startFakeServer, startFakeHetzner, defaultResult} from '../fixtures/fakes.mjs';
import {Secrets} from '../lib/redact.mjs';
import {createClient, assertTestProject} from '../lib/hcloud.mjs';
import {
  CheckFailed, twinName, statusRejectsWrongCode, statusNotOnHttp, statusGone, resultRereadable, landingPage,
  pairDevices, botAnswers, isErrorBubble, graphState, ownerLogin,
} from '../lib/checks.mjs';

const CODE = 'setup-code-0123456789abcdef';

async function withFake(options, fn) {
  const fake = await startFakeServer({setupCode: CODE, ...options});
  try {
    return await fn(fake);
  } finally {
    await fake.close();
  }
}

const failsWith = (check) => (e) => {
  assert.ok(e instanceof CheckFailed, `expected CheckFailed, got ${e}`);
  assert.equal(e.check, check);
  return true;
};

// --- status ---------------------------------------------------------------------------------

test('statusRejectsWrongCode passes against the fake', () => withFake({}, (f) => statusRejectsWrongCode(f.url)));

test('statusRejectsWrongCode fails when the fake answers 200 to a wrong code', () =>
  withFake({misbehave: {wrongCodeOk: true}}, (f) => assert.rejects(statusRejectsWrongCode(f.url), failsWith('statusRejectsWrongCode'))));

test('statusNotOnHttp passes when plain http never answers 200 (url injected)', () =>
  withFake({}, (f) => statusNotOnHttp('203-0-113-7.sslip.io', CODE, {url: `${f.url}/plain/setup/status`})));

test('statusNotOnHttp fails when plain http answers 200', () =>
  withFake({misbehave: {plainHttpOk: true}}, (f) =>
    assert.rejects(statusNotOnHttp('203-0-113-7.sslip.io', CODE, {url: `${f.url}/plain/setup/status`}), failsWith('statusNotOnHttp'))));

test('statusNotOnHttp builds http://<host>/setup/status by default and accepts an injected fetch', async () => {
  const seen = [];
  const fetch = async (url) => (seen.push(String(url)), new Response('', {status: 403}));
  await statusNotOnHttp('example.invalid', CODE, {fetch});
  assert.deepEqual(seen, ['http://example.invalid/setup/status']);
});

test('statusNotOnHttp passes when plain http is refused, reset or times out', async () => {
  // a port nothing listens on: bind, note the port, close
  const probe = await startFakeServer({setupCode: CODE});
  const closedUrl = `${probe.url}/setup/status`;
  await probe.close();
  await statusNotOnHttp('x', CODE, {url: closedUrl});
  await statusNotOnHttp('x', CODE, {fetch: async () => { throw new TypeError('fetch failed', {cause: {code: 'ECONNRESET'}}); }});
  await statusNotOnHttp('x', CODE, {fetch: async (_u, init) => new Promise((_r, rej) => init.signal.addEventListener('abort', () => rej(init.signal.reason))), requestTimeoutMs: 30});
});

// Any other error says nothing about plain HTTP on the server: the check must not pass on it.
test('statusNotOnHttp fails on a name that does not resolve, a bad URL or an unknown error', async () => {
  const fails = failsWith('statusNotOnHttp');
  await assert.rejects(statusNotOnHttp('x', CODE, {fetch: async () => { throw new TypeError('fetch failed', {cause: {code: 'ENOTFOUND'}}); }}), fails);
  await assert.rejects(statusNotOnHttp('x', CODE, {fetch: async () => { throw new TypeError('fetch failed', {cause: {code: 'EAI_AGAIN'}}); }}), fails);
  await assert.rejects(statusNotOnHttp('x', CODE, {url: 'http://bad host name/setup/status'}), fails);
  await assert.rejects(statusNotOnHttp('x', CODE, {fetch: async () => { throw new TypeError('fetch failed'); }}), fails);
});

test('statusNotOnHttp registers the setup code before the request is made', async () => {
  const secrets = new Secrets();
  let seen;
  await statusNotOnHttp('x', CODE, {secrets, fetch: async () => { seen = secrets.redact(CODE); throw new TypeError('fetch failed', {cause: {code: 'ECONNREFUSED'}}); }});
  assert.equal(seen, '***setup-code***');
});

test('resultRereadable returns the result and passes before a pairing', () =>
  withFake({}, async (f) => {
    const r = await resultRereadable(f.url, CODE);
    assert.equal(r.pair_code, defaultResult('').pair_code);
  }));

test('resultRereadable fails when the second read has no result', () =>
  withFake({misbehave: {resultOnce: true}}, (f) => assert.rejects(resultRereadable(f.url, CODE), failsWith('resultRereadable'))));

test('statusGone passes after a pairing and fails on a 200 after a pairing', async () => {
  await withFake({}, async (f) => {
    const r = await resultRereadable(f.url, CODE);
    await pairDevices(f.url, r.pair_code);
    await statusGone(f.url, CODE);
  });
  await withFake({misbehave: {goneStaysOpen: true}}, async (f) => {
    const r = await resultRereadable(f.url, CODE);
    await pairDevices(f.url, r.pair_code);
    await assert.rejects(statusGone(f.url, CODE), failsWith('statusGone'));
  });
});

test('statusGone fails before any pairing (still 200)', () =>
  withFake({}, (f) => assert.rejects(statusGone(f.url, CODE), failsWith('statusGone'))));

// --- landing page ---------------------------------------------------------------------------

test('landingPage passes and the code still pairs afterwards', () =>
  withFake({}, async (f) => {
    const r = await resultRereadable(f.url, CODE);
    await landingPage(f.url, r.pair_code);
  }));

for (const [knob, what] of [['landingScript', 'a <script>'], ['landingNoIntent', 'a missing intent link'], ['noAssetlinks', 'missing assetlinks.json'], ['landingSpendsCode', 'a spent code'], ['landingShowsCode', 'the code shown as text']]) {
  test(`landingPage fails on ${what}`, () =>
    withFake({misbehave: {[knob]: true}}, async (f) => {
      const r = await resultRereadable(f.url, CODE);
      await assert.rejects(landingPage(f.url, r.pair_code), failsWith('landingPage'));
    }));
}

test('landingPage fails when the page names another server', () =>
  withFake({}, async (f) => {
    const r = await resultRereadable(f.url, CODE);
    await assert.rejects(landingPage(f.url, r.pair_code, {
      fetch: async (url, init) => {
        const res = await fetch(url, init);
        return String(url).includes('/pair?') ? new Response((await res.text()).replaceAll(encodeURIComponent(f.url), 'https%3A%2F%2Felsewhere.example'), {status: res.status, headers: res.headers}) : res;
      },
    }), failsWith('landingPage'));
  }));

// --- pairing --------------------------------------------------------------------------------

test('pairDevices pairs two devices, refuses a repeat and an unknown code, and the tokens work', () =>
  withFake({}, async (f) => {
    const r = await resultRereadable(f.url, CODE);
    const tokens = await pairDevices(f.url, r.pair_code);
    assert.equal(typeof tokens.android, 'string');
    assert.equal(typeof tokens.mac, 'string');
    assert.notEqual(tokens.android, tokens.mac);
    assert.deepEqual(f.state.pairings.map((p) => p.platform), ['android', 'mac']);
  }));

test('pairDevices fails when an unknown code is accepted', () =>
  withFake({misbehave: {acceptUnknownCode: true}}, async (f) => {
    const r = await resultRereadable(f.url, CODE);
    await assert.rejects(pairDevices(f.url, r.pair_code), failsWith('pairDevices'));
  }));

test('pairDevices fails when a repeated device_id is accepted', () =>
  withFake({misbehave: {reuseDeviceOk: true}}, async (f) => {
    const r = await resultRereadable(f.url, CODE);
    await assert.rejects(pairDevices(f.url, r.pair_code), failsWith('pairDevices'));
  }));

test('pairDevices fails on a code the server does not know', () =>
  withFake({}, (f) => assert.rejects(pairDevices(f.url, 'K7M2QX9Q'), failsWith('pairDevices'))));

test('a check detail never holds a registered secret', () =>
  withFake({}, async (f) => {
    const secrets = new Secrets();
    const err = await pairDevices(f.url, 'WRONGCODE', {secrets}).catch((e) => e);
    assert.ok(err instanceof CheckFailed);
    assert.ok(!err.message.includes('WRONGCODE'));
    const direct = new CheckFailed('x', 'leak: hunter2-secret', (() => { const s = new Secrets(); s.add('pw', 'hunter2-secret'); return s; })());
    assert.equal(direct.detail, 'leak: ***pw***');
  }));

// --- bot, graph, login ----------------------------------------------------------------------

async function paired(f) {
  const r = await resultRereadable(f.url, CODE);
  return {result: r, tokens: await pairDevices(f.url, r.pair_code)};
}

test('botAnswers passes when the bot answers', () =>
  withFake({}, async (f) => {
    const {tokens} = await paired(f);
    await botAnswers(f.url, tokens.android, {pollMs: 10});
    const sent = f.state.messages.find((m) => m.role === 'user');
    assert.equal(sent.text, 'Reply with one word: pong');
    assert.match(sent.clientId, /^[0-9a-f-]{36}$/);
  }));

test('botAnswers fails on a deliveryError', () =>
  withFake({misbehave: {botDeliveryError: true}}, async (f) => {
    const {tokens} = await paired(f);
    await assert.rejects(botAnswers(f.url, tokens.android, {pollMs: 10, timeoutMs: 500}), failsWith('botAnswers'));
  }));

test('botAnswers fails on timeout when the bot is silent or never finishes', async () => {
  for (const knob of ['botSilent', 'botStreaming']) {
    await withFake({misbehave: {[knob]: true}}, async (f) => {
      const {tokens} = await paired(f);
      const started = Date.now();
      const err = await botAnswers(f.url, tokens.android, {pollMs: 20, timeoutMs: 200}).then(() => null, (e) => e);
      assert.equal(err?.check, 'botAnswers');
      assert.ok(Date.now() - started < 10_000); // the 200 ms timeout, not the 180 s default (loose: CI is loaded)
      // what the chat held, in shapes only: the sent message's delivery and what came after it, never a text
      assert.match(err.message, /sent message: delivery \w+; after it: /);
      assert.ok(!err.message.includes('pong'));
      if (knob === 'botStreaming') assert.match(err.message, /assistant streaming \d+ chars/);
    });
  }
});

test('botAnswers names an answer that is the AI provider refusing, without quoting it', () =>
  withFake({misbehave: {botRefused: true}}, async (f) => {
    const {tokens} = await paired(f);
    const err = await botAnswers(f.url, tokens.android, {pollMs: 10, timeoutMs: 2000}).then(() => null, (e) => e);
    assert.equal(err?.check, 'botAnswers');
    assert.match(err.message, /reads as the AI provider refusing the call/);
    assert.ok(!err.message.includes('specified API usage'));
  }));

test('botAnswers fails when the only reply is an error bubble (a failed run, stop=error)', () =>
  withFake({misbehave: {botErrored: true}}, async (f) => {
    const {tokens} = await paired(f);
    const started = Date.now();
    const err = await botAnswers(f.url, tokens.android, {pollMs: 10, timeoutMs: 60_000}).then(() => null, (e) => e);
    assert.equal(err?.check, 'botAnswers');
    assert.match(err.message, /error bubble, not an answer/);
    assert.ok(Date.now() - started < 10_000); // at once, not at the timeout
    assert.ok(!err.message.includes('unknown error'));
  }));

test('botAnswers fails when the bot answers without the word it was asked for', () =>
  withFake({misbehave: {botOffTopic: true}}, async (f) => {
    const {tokens} = await paired(f);
    const err = await botAnswers(f.url, tokens.android, {pollMs: 10, timeoutMs: 200}).then(() => null, (e) => e);
    assert.equal(err?.check, 'botAnswers');
    assert.match(err.message, /no answer says "pong"/);
    assert.ok(!err.message.includes('How can I help'));
  }));

test('isErrorBubble knows the server\'s failed-run bubble and nothing else', () => {
  assert.ok(isErrorBubble('\u26A0\uFE0F An unknown error occurred'));
  assert.ok(isErrorBubble('  \u26A0 The bot failed to answer'));
  for (const t of ['pong', 'Pong!', 'the \u26A0 sign', '', null]) assert.ok(!isErrorBubble(t), String(t));
});

test('statusRejectsWrongCode asks the nip.io twin when the sslip.io name has no certificate', async () => {
  const asked = [];
  const fetchFn = async (url) => {
    asked.push(new URL(url).hostname);
    if (url.includes('.sslip.io')) throw Object.assign(new TypeError('fetch failed'), {cause: {code: 'ERR_SSL_TLSV1_ALERT_INTERNAL_ERROR'}});
    return new Response('', {status: 403});
  };
  await statusRejectsWrongCode('https://203-0-113-7.sslip.io', {fetch: fetchFn, retryMs: 1});
  assert.deepEqual(asked, ['203-0-113-7.sslip.io', '203-0-113-7.nip.io']);
  assert.equal(twinName('https://203-0-113-7.nip.io'), 'https://203-0-113-7.sslip.io');
});

test('statusRejectsWrongCode tries a transport error again, never an answer', async () => {
  await withFake({}, async (f) => {
    let n = 0;
    const flaky = (url, init) => (++n <= 2 ? Promise.reject(Object.assign(new TypeError('fetch failed'), {cause: {code: 'ERR_SSL_TLSV1_ALERT_INTERNAL_ERROR'}})) : fetch(url, init));
    await statusRejectsWrongCode(f.url, {fetch: flaky, retryMs: 1});
    assert.equal(n, 3);
    let m = 0;
    const down = () => { m++; return Promise.reject(Object.assign(new TypeError('fetch failed'), {cause: {code: 'ECONNREFUSED'}})); };
    await assert.rejects(statusRejectsWrongCode(f.url, {fetch: down, retryMs: 1, tries: 3}), failsWith('statusRejectsWrongCode'));
    assert.equal(m, 3);
  });
});

test('graphState passes for on, off-no-openai-key and off-small-machine', async () => {
  await withFake({result: {graph: 'on'}}, async (f) => graphState(f.url, (await paired(f)).tokens.mac, 'on'));
  await withFake({result: {graph: 'off-no-openai-key'}}, async (f) => graphState(f.url, (await paired(f)).tokens.mac, 'off-no-openai-key'));
  await withFake({result: {graph: 'off-small-machine'}}, async (f) => graphState(f.url, (await paired(f)).tokens.mac, 'off-small-machine'));
});

test('graphState fails when enabled disagrees with result.graph', async () => {
  await withFake({result: {graph: 'on'}, graphEnabled: false}, async (f) => {
    const {result, tokens} = await paired(f);
    await assert.rejects(graphState(f.url, tokens.mac, result.graph), failsWith('graphState'));
  });
  await withFake({result: {graph: 'off-no-openai-key'}, graphEnabled: true}, async (f) => {
    const {result, tokens} = await paired(f);
    await assert.rejects(graphState(f.url, tokens.mac, result.graph), failsWith('graphState'));
  });
  await withFake({result: {graph: 'off-small-machine'}, graphEnabled: true}, async (f) => {
    const {result, tokens} = await paired(f);
    await assert.rejects(graphState(f.url, tokens.mac, result.graph), failsWith('graphState'));
  });
});

test('graphState fails when the off state has no setup-graph-off inbox item', () =>
  withFake({result: {graph: 'off-no-openai-key'}, misbehave: {noInboxItem: true}}, async (f) => {
    await assert.rejects(graphState(f.url, (await paired(f)).tokens.mac, 'off-no-openai-key'), failsWith('graphState'));
  }));

test('ownerLogin sends a code the fake accepts', () =>
  withFake({}, async (f) => {
    const {owner} = defaultResult(f.url);
    await ownerLogin(f.url, owner);
    assert.deepEqual(f.state.logins, [{username: owner.username, deviceName: 'setup-e2e'}]);
  }));

test('ownerLogin fails for a wrong password and never echoes it', () =>
  withFake({}, async (f) => {
    const {owner} = defaultResult(f.url);
    const secrets = new Secrets();
    const err = await ownerLogin(f.url, {...owner, password: 'not-the-password'}, {secrets}).catch((e) => e);
    assert.ok(err instanceof CheckFailed);
    assert.ok(!err.message.includes('not-the-password'));
  }));

// --- the Hetzner fake ----------------------------------------------------------------------

test('the fake hetzner satisfies the marker check, create, find by name and label, relabel and delete', async () => {
  const h = await startFakeHetzner();
  try {
    const c = createClient({token: 'test-token-value', base: h.url});
    await assertTestProject(c);
    const made = await c.post('/servers', {name: 'suslik-ab12', server_type: 'cx22', image: 'ubuntu-24.04', location: 'fsn1', labels: {suslik: 'setup'}, user_data: '#cloud-config'});
    assert.match(made.server.public_net.ipv4.ip, /^203\.0\.113\./);
    assert.equal(h.state.created.length, 1);
    await assert.rejects(c.post('/servers', {name: 'suslik-ab12', server_type: 'cx22', image: 'ubuntu-24.04'}), (e) => e.status === 409 && e.code === 'uniqueness_error');
    assert.equal((await c.get('/servers?name=suslik-ab12')).servers.length, 1);
    assert.equal((await c.get('/servers?label_selector=suslik%3Dsetup')).servers.length, 1);
    assert.equal((await c.get('/servers?label_selector=suslik%3Dother')).servers.length, 0);
    await c.put(`/servers/${made.server.id}`, {labels: {suslik: 'setup', 'suslik-e2e-run': 'r1'}});
    assert.equal((await c.get(`/servers/${made.server.id}`)).server.labels['suslik-e2e-run'], 'r1');
    assert.ok(Object.keys((await c.get('/server_types')).server_types[0].prices[0]).includes('price_hourly'));
    assert.equal((await c.get('/pricing')).pricing.primary_ips[0].type, 'ipv4');
    for (const kind of ['firewalls', 'primary_ips', 'volumes']) assert.deepEqual(await c.listAll(`/${kind}`, kind), []);
    await c.del(`/servers/${made.server.id}`);
    assert.deepEqual(h.state.deletes, [{kind: 'servers', id: made.server.id}]);
    await assert.rejects(c.get(`/servers/${made.server.id}`), (e) => e.status === 404);
  } finally {
    await h.close();
  }
});

test('the fake hetzner refuses a call without a token and an unmarked project fails the marker check', async () => {
  const h = await startFakeHetzner({markerKey: false});
  try {
    assert.equal((await fetch(`${h.url}/servers`)).status, 401);
    await assert.rejects(assertTestProject(createClient({token: 't', base: h.url})));
  } finally {
    await h.close();
  }
});

// --- CORS (contract 3) -----------------------------------------------------------------------

const PAGE = new URL('https://jagajaga.me/suslik/setup').origin;
const preflight = (url, origin) => fetch(`${url}/setup/status`, {method: 'OPTIONS', headers: {origin, 'access-control-request-method': 'GET', 'access-control-request-headers': 'x-setup-code'}});

test('the fake server answers CORS for the page origin and null, never *', () =>
  withFake({}, async (f) => {
    for (const origin of [PAGE, 'null']) {
      const r = await fetch(`${f.url}/setup/status`, {headers: {origin, 'x-setup-code': CODE}});
      assert.equal(r.headers.get('access-control-allow-origin'), origin);
      assert.equal(r.headers.get('vary'), 'Origin');
      assert.equal(r.headers.get('cache-control'), 'no-store');
      const p = await preflight(f.url, origin);
      assert.equal(p.status, 204);
      assert.equal(p.headers.get('access-control-allow-origin'), origin);
      assert.equal(p.headers.get('access-control-allow-methods'), 'GET, POST');
      assert.equal(p.headers.get('access-control-allow-headers'), 'X-Setup-Code, Content-Type');
    }
  }));

test('the fake server never allows another origin (contract: it is told the page origin) and never sends *', () =>
  withFake({}, async (f) => {
    for (const origin of ['https://evil.example', PAGE.replace('https:', 'http:'), 'https://jagajaga.github.io']) {
      const r = await fetch(`${f.url}/setup/status`, {headers: {origin, 'x-setup-code': CODE}});
      assert.equal(r.headers.get('access-control-allow-origin'), PAGE);
      assert.notEqual(r.headers.get('access-control-allow-origin'), origin);
      assert.equal((await preflight(f.url, origin)).headers.get('access-control-allow-origin'), PAGE);
    }
  }));

test('the fake server honours a custom pageOrigin', async () => {
  const f = await startFakeServer({setupCode: CODE, pageOrigin: 'https://page.example'});
  try {
    const r = await fetch(`${f.url}/setup/status`, {headers: {origin: 'https://page.example', 'x-setup-code': CODE}});
    assert.equal(r.headers.get('access-control-allow-origin'), 'https://page.example');
  } finally {
    await f.close();
  }
});

test('cors misbehave knob: wildcard sends * and none sends nothing', async () => {
  await withFake({misbehave: {cors: 'wildcard'}}, async (f) => {
    assert.equal((await fetch(`${f.url}/setup/status`, {headers: {origin: PAGE}})).headers.get('access-control-allow-origin'), '*');
  });
  await withFake({misbehave: {cors: 'none'}}, async (f) => {
    const r = await fetch(`${f.url}/setup/status`, {headers: {origin: PAGE}});
    assert.equal(r.headers.get('access-control-allow-origin'), null);
    assert.equal((await preflight(f.url, PAGE)).headers.get('access-control-allow-origin'), null);
  });
});

test('the fake hetzner answers CORS for the page origin only, with preflight', async () => {
  const h = await startFakeHetzner();
  try {
    const p = await fetch(`${h.url}/v1/servers`, {method: 'OPTIONS', headers: {origin: PAGE, 'access-control-request-method': 'POST', 'access-control-request-headers': 'authorization,content-type'}});
    assert.equal(p.status, 204);
    assert.equal(p.headers.get('access-control-allow-origin'), PAGE);
    assert.equal(p.headers.get('access-control-allow-methods'), 'GET, POST, PUT, DELETE');
    assert.equal(p.headers.get('access-control-allow-headers'), 'Authorization, Content-Type');
    assert.equal(p.headers.get('vary'), 'Origin');
    const bad = await fetch(`${h.url}/v1/servers`, {method: 'OPTIONS', headers: {origin: 'https://evil.example'}});
    assert.equal(bad.headers.get('access-control-allow-origin'), null);
    const real = await fetch(`${h.url}/v1/servers`, {headers: {origin: PAGE, authorization: 'Bearer abc123'}});
    assert.equal(real.headers.get('access-control-allow-origin'), PAGE);
    h.state.misbehave.cors = 'wildcard';
    assert.equal((await fetch(`${h.url}/v1/servers`, {headers: {origin: 'https://evil.example', authorization: 'Bearer abc123'}})).headers.get('access-control-allow-origin'), '*');
    h.state.misbehave.cors = 'none';
    assert.equal((await fetch(`${h.url}/v1/servers`, {headers: {origin: PAGE, authorization: 'Bearer abc123'}})).headers.get('access-control-allow-origin'), null);
  } finally {
    await h.close();
  }
});
