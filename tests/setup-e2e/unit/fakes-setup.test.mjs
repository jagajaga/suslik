// SPDX-License-Identifier: AGPL-3.0-only
// The server fake's contract 3 flow states: failed, action (answers, both sign-ins), and the
// three POST endpoints with their 403, 409, 410 and 413 answers.
import test from 'node:test';
import assert from 'node:assert/strict';
import {startFakeServer} from '../fixtures/fakes.mjs';

const CODE = 'A'.repeat(52);

async function withFake(fn) {
  const fake = await startFakeServer({setupCode: CODE});
  const call = (method, path, {body, code = CODE, type = 'text/plain'} = {}) =>
    fetch(fake.url + path, {method, headers: {...(code ? {'x-setup-code': code} : {}), 'content-type': type}, body});
  try {
    return await fn(fake, call);
  } finally {
    await fake.close();
  }
}

test('a failed step shows as failed, later steps pending, and setup is not done', () => withFake(async (fake, call) => {
  fake.state.failed = {step: 'install', message: 'boom', log_tail: 'line 1\nline 2'};
  const j = await (await call('GET', '/setup/status')).json();
  assert.equal(j.done, false);
  assert.equal(j.result, null);
  assert.deepEqual(j.failed, fake.state.failed);
  const by = Object.fromEntries(j.steps.map((s) => [s.id, s.state]));
  assert.equal(by.certificate, 'done');
  assert.equal(by.install, 'failed');
  assert.equal(by.database, 'pending');
  assert.equal(by.suslik, 'pending');
}));

test('the answers action is reported and POST /setup/answers clears it once', () => withFake(async (fake, call) => {
  fake.state.action = {kind: 'answers'};
  const j = await (await call('GET', '/setup/status')).json();
  assert.deepEqual(j.action, {kind: 'answers'});
  assert.equal(j.done, false);
  assert.equal((await call('POST', '/setup/answers', {body: 'OWNER_NAME=Ada Example\n'})).status, 204);
  assert.equal(fake.state.answers, 'OWNER_NAME=Ada Example\n');
  assert.equal((await call('POST', '/setup/answers', {body: 'OWNER_NAME=x\n'})).status, 409);
  assert.equal((await (await call('GET', '/setup/status')).json()).done, true);
}));

test('answers with SETUP_KEYS="yes" are followed by the late keys round, which POST /setup/keys ends', () => withFake(async (fake, call) => {
  fake.state.action = {kind: 'answers'};
  assert.equal((await call('POST', '/setup/keys', {body: 'ELEVENLABS_API_KEY=x\n'})).status, 409);
  assert.equal((await call('POST', '/setup/answers', {body: 'OWNER_NAME=Ada Example\nSETUP_KEYS="yes"\n'})).status, 204);
  const j = await (await call('GET', '/setup/status')).json();
  assert.deepEqual(j.action, {kind: 'keys', late: true});
  assert.equal(j.done, false);
  assert.equal((await call('POST', '/setup/keys', {body: ''})).status, 204);
  assert.deepEqual(fake.state.keysPosted, ['']);
  assert.equal((await call('POST', '/setup/keys', {body: ''})).status, 409);
  assert.equal((await (await call('GET', '/setup/status')).json()).done, true);
}));

test('answers are refused (409) when no answers action is open', () => withFake(async (_fake, call) => {
  assert.equal((await call('POST', '/setup/answers', {body: 'OWNER_NAME=x\n'})).status, 409);
}));

for (const action of [
  {kind: 'sign-in', provider: 'claude-subscription', url: 'https://example.org/login', user_code: null, needs_code: true, expires: 1795001800},
  {kind: 'sign-in', provider: 'chatgpt-subscription', url: 'https://example.org/device', user_code: 'WXYZ-1234', needs_code: false, expires: 1795001800},
]) {
  test(`sign-in action (${action.provider}) is reported; paste-back only when needs_code`, () => withFake(async (fake, call) => {
    fake.state.action = action;
    const j = await (await call('GET', '/setup/status')).json();
    assert.deepEqual(j.action, action);
    const sent = await call('POST', '/setup/signin', {body: JSON.stringify({code: 'pasted-text'}), type: 'application/json'});
    if (action.needs_code) {
      assert.equal(sent.status, 204);
      assert.deepEqual(fake.state.signins, ['pasted-text']);
      assert.equal(fake.state.action, null);
    } else {
      assert.equal(sent.status, 409);
      assert.deepEqual(fake.state.signins, []);
    }
  }));
}

test('POST /setup/retry runs the failed step again, 409 when nothing failed', () => withFake(async (fake, call) => {
  assert.equal((await call('POST', '/setup/retry')).status, 409);
  fake.state.failed = {step: 'database', message: 'x', log_tail: ''};
  assert.equal((await call('POST', '/setup/retry')).status, 204);
  assert.equal(fake.state.retries, 1);
  assert.equal(fake.state.failed, null);
  assert.equal((await (await call('GET', '/setup/status')).json()).done, true);
}));

test('every POST needs the code (403), refuses oversize bodies (413) and is gone after consumption (410)', () => withFake(async (fake, call) => {
  fake.state.action = {kind: 'answers'};
  for (const path of ['/setup/answers', '/setup/signin', '/setup/retry']) {
    assert.equal((await call('POST', path, {code: null})).status, 403);
    assert.equal((await call('POST', path, {code: 'B'.repeat(52)})).status, 403);
  }
  assert.equal((await call('POST', '/setup/answers', {body: 'K=' + 'x'.repeat(9000)})).status, 413);
  assert.equal(fake.state.answers, null);
  fake.state.consumed = true;
  for (const path of ['/setup/answers', '/setup/signin', '/setup/retry']) assert.equal((await call('POST', path)).status, 410);
}));

test('the code can change after start (state.setupCode)', () => withFake(async (fake, call) => {
  assert.equal((await call('GET', '/setup/status', {code: 'C'.repeat(52)})).status, 403);
  fake.state.setupCode = 'C'.repeat(52);
  assert.equal((await call('GET', '/setup/status', {code: 'C'.repeat(52)})).status, 200);
}));

// A key the provider refuses (scripts/setup_boot.py KeyRefused): answers carrying it fail the install
// with retry "answers" (stack/setup/status.py); the retry asks for new answers; the same key is refused
// again, and only answers with another key go on to done.
test('a refused key fails the install with retry "answers"; only another key goes on to done', async () => {
  const REFUSED = 'sk-ant-test-refused-000000000000000000';
  const fake = await startFakeServer({setupCode: CODE, refuseKeys: [REFUSED]});
  const call = (method, path, body) => fetch(fake.url + path, {method, headers: {'x-setup-code': CODE, 'content-type': 'text/plain'}, body});
  const status = async () => (await call('GET', '/setup/status')).json();
  try {
    fake.state.action = {kind: 'answers'};
    for (const round of [1, 2]) {
      assert.equal((await call('POST', '/setup/answers', `OWNER_NAME=Ada Example\nANTHROPIC_API_KEY=${REFUSED}\n`)).status, 204);
      const j = await status();
      assert.equal(j.done, false, `round ${round}`);
      assert.deepEqual(j.failed, {step: 'install', message: 'Anthropic did not accept this API key. Copy it again, all of it, or make a new one, and enter it again.',
        log_tail: 'checking the Anthropic API key: HTTP 401', retry: 'answers'});
      assert.equal(j.action, null);
      // the answers it holds are thrown away by the retry, which asks for new ones
      assert.equal((await call('POST', '/setup/answers', 'OWNER_NAME=x\n')).status, 409);
      assert.equal((await call('POST', '/setup/retry')).status, 204);
      assert.equal(fake.state.retries, round);
      const asked = await status();
      assert.equal(asked.failed, null);
      assert.deepEqual(asked.action, {kind: 'answers'});
    }
    assert.equal((await call('POST', '/setup/answers', 'OWNER_NAME=Ada Example\nOPENAI_API_KEY=sk-e2e-test-accepted-0000000000\n')).status, 204);
    const done = await status();
    assert.equal(done.done, true);
    assert.equal(fake.state.answersPosted.length, 3);
  } finally {
    await fake.close();
  }
});

test('a refused OpenAI key is named as such', async () => {
  const {refusedKeyFailure} = await import('../fixtures/fakes.mjs');
  assert.match(refusedKeyFailure('AI_PROVIDER=openai-key\nOPENAI_API_KEY=sk-x\n', 'sk-x').message, /^OpenAI did not accept this API key\./);
});
