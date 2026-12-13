// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { AI_CHOICES, AI_OPENAI_OPTIONAL_LABEL, AI_OPENAI_OPTIONAL_NOTE, AI_OPENAI_OPTIONAL_SUMMARY, AI_WARNING, aiKeyCheckNote, aiKeyCheckText, aiKeyChecker, aiModel, keyCheckState, aiVisibleChoices, defaultTimeZone, importModel, valueOk } from '../src/ai.js';

const KEY_A = 'sk-ant-' + 'a'.repeat(30), KEY_O = 'sk-' + 'b'.repeat(30);
const good = { name: 'Zoe', tz: 'Europe/Berlin' };

test('anthropic key is the default choice, listed first, subscriptions hidden until opened', () => {
  assert.deepEqual(AI_CHOICES.map((c) => c.label), ['Anthropic API key', 'OpenAI API key', 'Sign in with Claude (Pro/Max)', 'Sign in with ChatGPT (Plus/Pro)']);
  assert.equal(AI_CHOICES.find((c) => c.id === 'chatgpt-subscription').offered, false);
  assert.equal(AI_CHOICES[0].id, 'anthropic-key');
  assert.deepEqual(aiVisibleChoices(false).map((c) => c.id), ['anthropic-key', 'openai-key']);
  assert.deepEqual(aiVisibleChoices(true).map((c) => c.id), ['anthropic-key', 'openai-key', 'claude-subscription']);
  assert.equal(aiModel('anthropic-key').warning, null);
});

test('subscription choices show the exact warning', () => {
  const w = "Subscription sign-in is not an officially supported way for other apps to use these plans, may stop working without notice and counts against the plan's limits.";
  assert.equal(AI_WARNING, w);
  assert.equal(aiModel('claude-subscription', {}).warning, w);
  assert.equal(aiModel('chatgpt-subscription', {}).warning, w);
  assert.equal(aiModel('openai-key', {}).warning, null);
});

test('no choice is told it needs an OpenAI key for the graph; the retired sentences are gone', () => {
  for (const c of ['anthropic-key', 'openai-key', 'claude-subscription', 'chatgpt-subscription']) {
    assert.equal(aiModel(c, {}).askOpenaiForGraph, false);
    assert.equal('graphSentence' in aiModel(c, {}), false);
  }
});

// Memory runs on the subscription (chat saves and the import): the OpenAI key is optional, and says it is not needed.
test('claude subscription offers an optional OpenAI key and says it is not needed for memory', () => {
  assert.equal(AI_OPENAI_OPTIONAL_LABEL, 'OpenAI API key (optional)');
  assert.equal(AI_OPENAI_OPTIONAL_SUMMARY, 'Saves chat memory without using your Claude limit');
  assert.match(AI_OPENAI_OPTIONAL_NOTE, /^Not needed: your subscription also remembers what you tell Suslik in chat\./);
  // chat memory runs on the subscription (graphiti_memgraph/subscription.py): the key is never said to be needed for it
  assert.match(AI_OPENAI_OPTIONAL_NOTE, /^Not needed: your subscription also remembers what you tell Suslik in chat\./);
  assert.match(AI_OPENAI_OPTIONAL_NOTE, /takes nothing from your weekly limit/);
  assert.equal(AI_OPENAI_OPTIONAL_SUMMARY, 'Saves chat memory without using your Claude limit');
  assert.doesNotMatch(AI_OPENAI_OPTIONAL_SUMMARY + AI_OPENAI_OPTIONAL_NOTE, /needs?\b|required|without it/i);
  assert.doesNotMatch(AI_OPENAI_OPTIONAL_LABEL + AI_OPENAI_OPTIONAL_NOTE, /embed/i);    // embeddings are local
  const m = aiModel('claude-subscription', {});
  assert.equal(m.asksOpenaiOptional, true);
  assert.deepEqual(m.needs, []);
  assert.equal('graphOffLine' in m, false);                     // the import runs on the subscription: the graph is on
  assert.equal(aiModel('claude-subscription', { ...good, openaiKey: KEY_O }).ready, true);
  assert.equal(aiModel('claude-subscription', { ...good, openaiKey: 'nope' }).ready, false);
  for (const c of ['anthropic-key', 'openai-key']) assert.equal(aiModel(c, {}).asksOpenaiOptional, false);
});

test('the memory import says what it reads, with what, and its cap: dollars for a key, a share for a subscription', () => {
  const a = importModel('anthropic-key', {});
  assert.equal(a.cap, '5/day');
  assert.match(a.intro, /reads their whole history into your memory with Claude\. That costs tokens, so it stops at the cap/);
  assert.match(a.note, /about 100 conversation-days a day/);
  assert.equal(importModel('openai-key', { importUsd: '40', importPeriod: 'month' }).cap, '40/month');
  assert.match(importModel('openai-key', { importUsd: '40', importPeriod: 'month' }).note, /about 130 conversation-days a day/);
  assert.match(importModel('anthropic-key', { monthlyLimit: '50' }).note, /never takes more than 80% of your \$50 monthly limit/);
  const s = importModel('claude-subscription', {});
  assert.equal(s.cap, '20%');
  assert.match(s.intro, /with your Claude subscription\. That uses your plan's weekly limit/);
  assert.equal(importModel('claude-subscription', { importShare: '35' }).cap, '35%');
  assert.equal(importModel('claude-subscription', { importShare: '99' }).cap, '20%');   // only the offered shares
  assert.equal(importModel('chatgpt-subscription', {}), null);
  for (const bad of ['0', '05', '1.5', '1234567', 'five']) {
    assert.equal(importModel('anthropic-key', { importUsd: bad }).cap, null, bad);
    assert.ok(aiModel('anthropic-key', { importUsd: bad }).errors.importUsd, bad);
  }
  assert.equal(importModel('anthropic-key', { importUsd: '' }).cap, '5/day');           // empty: the default
});

test('openai-key does not ask a second key', () => {
  const m = aiModel('openai-key', {});
  assert.equal(m.askOpenaiForGraph, false);
  assert.deepEqual(m.needs, ['openaiKey']);
  assert.deepEqual(aiModel('anthropic-key', {}).needs, ['anthropicKey']);
});

test('newline, quote and the other forbidden characters in the name are refused', () => {
  const copy = 'This can\'t contain " $ \\ ` or a line break.';
  assert.ok(aiModel('anthropic-key', { name: 'A\nMODULES=x' }).errors.name);
  assert.equal(aiModel('anthropic-key', { name: 'Zoë "Z"' }).errors.name, copy);
  for (const bad of ['a"b', 'a$b', 'a\\b', 'a`b', 'a\rb', 'a\0b', 'a\x7fb', 'a\x85b', 'a b', 'a b', 'a\tb']) {
    assert.ok(aiModel('anthropic-key', { name: bad }).errors.name, JSON.stringify(bad));
    assert.equal(valueOk(bad), false);
  }
  assert.equal(aiModel('anthropic-key', { name: 'Zoë Müller-Ng' }).errors.name, undefined);
});

test('the name also refuses comma and equals sign, and is required', () => {
  assert.ok(aiModel('anthropic-key', { name: 'A,B' }).errors.name);
  assert.ok(aiModel('anthropic-key', { name: 'A=B' }).errors.name);
  assert.equal(valueOk('A,B=C'), true);
  assert.deepEqual(aiModel('openai-key', { tz: 'UTC', openaiKey: KEY_O }).missing, ['name']);
  assert.deepEqual(aiModel('openai-key', { name: ' ', tz: 'UTC', openaiKey: KEY_O }).missing, ['name']);
  assert.equal(aiModel('openai-key', { name: 'Z', tz: 'UTC', openaiKey: KEY_O }).ready, true);
});

test('time zone, key formats and the limit are checked', () => {
  assert.ok(aiModel('anthropic-key', { tz: 'Europe Berlin' }).errors.tz);
  assert.ok(aiModel('anthropic-key', { tz: 'a'.repeat(65) }).errors.tz);
  assert.equal(aiModel('anthropic-key', { tz: 'America/Port-au-Prince' }).errors.tz, undefined);
  assert.ok(aiModel('anthropic-key', { anthropicKey: 'sk-ant-short' }).errors.anthropicKey);
  assert.ok(aiModel('anthropic-key', { anthropicKey: KEY_O }).errors.anthropicKey);
  assert.ok(aiModel('anthropic-key', { openaiKey: 'nope' }).errors.openaiKey);
  assert.equal(aiModel('anthropic-key', { anthropicKey: KEY_A, openaiKey: KEY_O }).errors.anthropicKey, undefined);
  for (const bad of ['0', '05', '-3', '1.5', '12345678', 'ten']) assert.ok(aiModel('anthropic-key', { monthlyLimit: bad }).errors.monthlyLimit, bad);
  for (const ok of ['', '1', '50', '1234567']) assert.equal(aiModel('anthropic-key', { monthlyLimit: ok }).errors.monthlyLimit, undefined, ok);
  assert.equal(aiModel('claude-subscription', { monthlyLimit: 'x' }).errors.monthlyLimit, undefined);
});

test('the limit field comes with its links and note for key choices only', () => {
  assert.equal(aiModel('anthropic-key').limitLink, 'https://console.anthropic.com/settings/limits');
  assert.equal(aiModel('openai-key').limitLink, 'https://platform.openai.com/settings/organization/limits');
  assert.equal(aiModel('anthropic-key').limitNote, "Set the same limit in the provider's console; Suslik warns you before it is reached.");
  assert.equal(aiModel('claude-subscription').asksLimit, false);
  assert.equal(aiModel('claude-subscription').limitNote, null);
});

test('ready needs the name, the zone and the required key', () => {
  assert.equal(aiModel('anthropic-key', good).ready, false);
  assert.equal(aiModel('anthropic-key', { ...good, anthropicKey: KEY_A }).ready, true);
  assert.equal(aiModel('claude-subscription', good).ready, true);
});

test('the default time zone is a valid zone name or empty', () => {
  assert.match(defaultTimeZone(), /^(?:[A-Za-z0-9_+/-]{1,64})?$/);
});

test('an unknown choice throws', () => assert.throws(() => aiModel('gemini', {})));

// The page's gate talks only to the server provider and the new server, so it cannot ask Anthropic or OpenAI
// whether a key works: the step says so, and that the same server asks again for a refused key.
test('a key choice says who checks the key, and that a refused one is asked for again', () => {
  assert.equal(aiKeyChecker('anthropic-key'), 'Anthropic');
  assert.equal(aiKeyChecker('openai-key'), 'OpenAI');
  assert.equal(aiKeyChecker('claude-subscription'), null);
  assert.match(aiKeyCheckNote('Anthropic'), /^This page checks the key with Anthropic as you paste it, straight from your browser to Anthropic\. /);
  assert.match(aiKeyCheckNote('Anthropic'), /the same server tries again/);
  // the provider's answer, said plainly; Fireflies refuses a key with 500
  assert.equal(keyCheckState('anthropicKey', 200), 'ok');
  assert.equal(keyCheckState('anthropicKey', 401), 'bad');
  assert.equal(keyCheckState('openaiKey', 0), 'unknown');
  assert.equal(keyCheckState('openaiKey', 500), 'unknown');
  assert.equal(keyCheckState('FIREFLIES_API_KEY', 500), 'bad');
  assert.equal(aiKeyCheckText('OpenAI', 'bad'), 'OpenAI does not accept this key. Copy it again, or make a new one.');
});
