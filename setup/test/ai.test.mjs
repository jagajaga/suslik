// SPDX-License-Identifier: AGPL-3.0-only
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { AI_CHOICES, AI_GRAPH_OFF_LINE, AI_WARNING, aiModel, aiVisibleChoices, defaultTimeZone, valueOk } from '../src/ai.js';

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
  const w = "Subscription sign-in is not an officially supported way for other apps to use these plans, may stop working without notice and counts against the plan's limits. API keys are the dependable choice.";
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

test('claude subscription offers an optional OpenAI key and says the graph stays off without one', () => {
  assert.equal(AI_GRAPH_OFF_LINE, 'Memory graph stays off without an Anthropic or OpenAI API key.');
  const m = aiModel('claude-subscription', {});
  assert.equal(m.asksOpenaiOptional, true);
  assert.deepEqual(m.needs, []);
  assert.equal(m.graphOffLine, AI_GRAPH_OFF_LINE);
  assert.equal(aiModel('claude-subscription', { ...good, openaiKey: KEY_O }).graphOffLine, null);
  assert.equal(aiModel('claude-subscription', { ...good, openaiKey: KEY_O }).ready, true);
  assert.equal(aiModel('claude-subscription', { ...good, openaiKey: 'nope' }).ready, false);
  for (const c of ['anthropic-key', 'openai-key']) {
    assert.equal(aiModel(c, {}).asksOpenaiOptional, false);
    assert.equal(aiModel(c, {}).graphOffLine, null);
  }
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
