// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { answerEvents } from '../src/answers.js';
import '../src/prerelease.js';

const KEY_A = 'sk-ant-' + 'a'.repeat(30), KEY_O = 'sk-' + 'b'.repeat(30);
const base = { name: 'Zoe', tz: 'Europe/Berlin', anthropicKey: KEY_A, openaiKey: '', monthlyLimit: '' };
const find = (evs, key) => evs.find((e) => e.key === key);

test('AI_PROVIDER values are the four contract values', () => {
  const seen = [];
  for (const choice of ['anthropic-key', 'openai-key', 'claude-subscription', 'chatgpt-subscription']) {
    const evs = answerEvents({ ...base, choice, openaiKey: KEY_O });
    seen.push(find(evs, 'aiProvider').value);
  }
  assert.deepEqual(seen, ['anthropic-key', 'openai-key', 'claude-subscription', 'chatgpt-subscription']);
});

test('events use kind, setAnswer for answers and setSecret for keys', () => {
  const evs = answerEvents({ ...base, choice: 'anthropic-key', openaiKey: KEY_O, monthlyLimit: '50' });
  assert.deepEqual(evs, [
    { kind: 'setAnswer', key: 'ownerName', value: 'Zoe' },
    { kind: 'setAnswer', key: 'ownerTz', value: 'Europe/Berlin' },
    { kind: 'setAnswer', key: 'aiProvider', value: 'anthropic-key' },
    { kind: 'setSecret', key: 'anthropicKey', value: KEY_A },
    { kind: 'setAnswer', key: 'monthlyLimit', value: '50' },
    { kind: 'setAnswer', key: 'importCap', value: '5/day' },
  ]);
});

test('the import cap goes as the page showed it: dollars for a key, a share for a subscription, none for ChatGPT', () => {
  const cap = (form) => find(answerEvents({ ...base, ...form }), 'importCap')?.value;
  assert.equal(cap({ choice: 'anthropic-key', importUsd: '12', importPeriod: 'month' }), '12/month');
  assert.equal(cap({ choice: 'claude-subscription', importShare: '35' }), '35%');
  assert.throws(() => answerEvents({ ...base, choice: 'anthropic-key', importUsd: '1.5' }), /importUsd/);
});

test('only what the provider needs is sent', () => {
  const sub = answerEvents({ ...base, choice: 'claude-subscription', monthlyLimit: '50' });
  assert.equal(find(sub, 'anthropicKey'), undefined);
  assert.equal(find(sub, 'monthlyLimit'), undefined);
  assert.equal(find(sub, 'openaiKey'), undefined);
  assert.equal(find(answerEvents({ ...base, choice: 'claude-subscription', openaiKey: KEY_O }), 'openaiKey').value, KEY_O);
  assert.equal(find(answerEvents({ ...base, choice: 'anthropic-key', openaiKey: KEY_O }), 'openaiKey'), undefined);
  const oa = answerEvents({ ...base, choice: 'openai-key', anthropicKey: KEY_A, openaiKey: KEY_O });
  assert.equal(find(oa, 'anthropicKey'), undefined);
  assert.equal(find(oa, 'openaiKey').value, KEY_O);
  assert.equal(find(answerEvents({ ...base, choice: 'anthropic-key' }), 'openaiKey'), undefined);
});

test('the page origin goes only to cloud-init and is left out when it is null', () => {
  assert.equal(find(answerEvents({ ...base, choice: 'anthropic-key' }), 'setupPageOrigin'), undefined);
  const cloud = answerEvents({ ...base, choice: 'anthropic-key', cloud: true, origin: 'https://example.org' });
  assert.deepEqual(find(cloud, 'setupPageOrigin'), { kind: 'setAnswer', key: 'setupPageOrigin', value: 'https://example.org' });
  assert.equal(find(answerEvents({ ...base, choice: 'anthropic-key', cloud: true, origin: 'null' }), 'setupPageOrigin'), undefined);
  assert.equal(find(answerEvents({ ...base, choice: 'anthropic-key', cloud: true }), 'setupPageOrigin'), undefined, 'no location outside a browser');
  for (const origin of ['http://127.0.0.1:8000', 'http://a.example']) assert.equal(find(answerEvents({ ...base, choice: 'anthropic-key', cloud: true, origin }), 'setupPageOrigin'), undefined, origin);
});

test('a pre-release cloud build also sends the download token, and needs it', () => {
  const evs = answerEvents({ ...base, choice: 'anthropic-key', cloud: true, origin: 'null', prerelease: true, downloadToken: 'tok' });
  assert.deepEqual(find(evs, 'fetchToken'), { kind: 'setSecret', key: 'fetchToken', value: 'tok' });
  assert.throws(() => answerEvents({ ...base, choice: 'anthropic-key', cloud: true, prerelease: true }));
  assert.equal(find(answerEvents({ ...base, choice: 'anthropic-key', cloud: true, origin: 'null', downloadToken: 'tok' }), 'fetchToken'), undefined);
});

test('a form that is not ready makes no events', () => {
  assert.throws(() => answerEvents({ ...base, choice: 'anthropic-key', name: 'A\nMODULES=x' }));
  assert.throws(() => answerEvents({ ...base, choice: 'anthropic-key', name: '' }));
  assert.throws(() => answerEvents({ ...base, choice: 'anthropic-key', anthropicKey: '' }));
});

test('every value is checked before it is sent: origin, token, limit', () => {
  const cloud = { ...base, choice: 'anthropic-key', cloud: true };
  for (const origin of ['https://a.example/x', 'httpx://a.example', 'https://a"b.example', 'https://A.example', 'https://a.example\n']) assert.throws(() => answerEvents({ ...cloud, origin }), origin);
  for (const t of ['a"b', 'a$b', 'a\\b', 'a`b', 'a\nb', 'a\u2028b', '']) assert.throws(() => answerEvents({ ...cloud, origin: 'null', prerelease: true, downloadToken: t }), JSON.stringify(t));
});
