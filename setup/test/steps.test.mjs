// SPDX-License-Identifier: AGPL-3.0-only
// The wizard's rules: when a step may go on, and what a reload may remember (never a key or a token).
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFileSync } from 'node:fs';
import { AI_CHOICE_ORDER, AI_DEFAULT_CHOICE, aiModel, stepHint, stepReady } from '../src/ai.js';
import { WIZARD_STEPS, cleanMemory, wizardMemory } from '../src/steps.js';

const KEY_A = 'sk-ant-' + 'a'.repeat(30);

test('one question first: the subscription, preselected; then the two keys', () => {
  assert.equal(AI_DEFAULT_CHOICE, 'claude-subscription');
  assert.deepEqual(AI_CHOICE_ORDER, ['claude-subscription', 'anthropic-key', 'openai-key']);
  assert.deepEqual(WIZARD_STEPS.cloud, ['Your AI', 'About you', 'Your server', 'Install', 'Your apps']);
  // Linux: backups on a step of their own, then the command
  assert.deepEqual(WIZARD_STEPS.linux, ['Your AI', 'About you', 'Backups', 'Command', 'Install', 'Your apps']);
  // the hero's promise counts them
  const hero = readFileSync(new URL('../src/hero.js', import.meta.url), 'utf8');
  assert.ok(hero.includes('Five short steps in the cloud, six on your own Linux machine'));
  assert.equal(WIZARD_STEPS.cloud.length, 5);
  assert.equal(WIZARD_STEPS.linux.length, 6);
});

test('step 1 waits for a key that looks right; step 2 for a name and a time zone', () => {
  assert.equal(stepReady(aiModel('claude-subscription', {}), 'think'), true);
  assert.equal(stepReady(aiModel('anthropic-key', {}), 'think'), false);
  assert.equal(stepHint(aiModel('anthropic-key', {}), 'think'), 'Paste your Anthropic key to go on.');
  assert.equal(stepHint(aiModel('anthropic-key', { anthropicKey: 'sk-x' }), 'think'), 'Fix the line marked above to go on.');
  assert.equal(stepReady(aiModel('anthropic-key', { anthropicKey: KEY_A }), 'think'), true);
  assert.equal(stepReady(aiModel('anthropic-key', { anthropicKey: KEY_A, monthlyLimit: 'lots' }), 'think'), false);
  // a missing name holds step 2, not step 1
  assert.equal(stepReady(aiModel('anthropic-key', { anthropicKey: KEY_A }), 'you'), false);
  assert.equal(stepHint(aiModel('claude-subscription', { tz: 'Europe/Berlin' }), 'you'), 'Type your name to go on.');
  assert.equal(stepReady(aiModel('claude-subscription', { name: 'Zoe', tz: 'Europe/Berlin' }), 'you'), true);
  assert.equal(stepHint(aiModel('claude-subscription', { name: 'Zoe', tz: 'Europe/Berlin' }), 'you'), null);
});

test('a reload remembers the path, the step, the choice, the name and the time zone, nothing else', () => {
  const items = new Map();
  const store = { getItem: (k) => items.get(k) ?? null, setItem: (k, v) => items.set(k, v), removeItem: (k) => items.delete(k) };
  const mem = wizardMemory(store);
  mem.save({ path: 'cloud', step: 2, choice: 'anthropic-key', name: 'Zoe', tz: 'Europe/Berlin', anthropicKey: KEY_A, cloudToken: 'hz-token', setupCode: 'C'.repeat(52) });
  const raw = [...items.values()].join('');
  for (const secret of [KEY_A, 'hz-token', 'CCCC']) assert.ok(!raw.includes(secret), secret);
  assert.deepEqual(mem.load(), { path: 'cloud', step: 2, choice: 'anthropic-key', name: 'Zoe', tz: 'Europe/Berlin' });
  mem.clear();
  assert.equal(mem.load(), null);
});

test('a remembered record that is not one of ours is dropped or tamed', () => {
  assert.equal(cleanMemory(null), null);
  assert.equal(cleanMemory({ path: 'mac' }), null);
  assert.deepEqual(cleanMemory({ path: 'linux', step: 9, choice: 'chatgpt-subscription', name: 'a"$b', tz: 42 }),
    { path: 'linux', step: 1, choice: null, name: '', tz: '' });
  const broken = wizardMemory({ getItem: () => '{not json', setItem() { throw new Error('full'); }, removeItem() {} });
  assert.equal(broken.load(), null);
  broken.save({ path: 'cloud', step: 1 }); // storage refusing is not an error
});
