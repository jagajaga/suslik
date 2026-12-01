// SPDX-License-Identifier: AGPL-3.0-only
// The cards the skills tell the assistant to show for a missing access pass the card validator as they are written.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { normalizeCard } from '../src/cards.js';

const skill = (name) => readFileSync(new URL(`../../openclaw/skills/${name}/SKILL.md`, import.meta.url), 'utf8');

test('the missing Drive access card is valid and opens the app page', () => {
  const block = skill('google-actions').match(/```json\n([\s\S]*?)```/);
  assert.ok(block, 'the card is in the skill');
  const card = normalizeCard(JSON.parse(block[1]));
  assert.deepEqual(card.options.filter((o) => o.url).map((o) => o.url), ['suslik://settings/ext-google-drive']);
  assert.ok(card.options.some((o) => !o.url));
});

test('the gmail skill\'s relink card is valid', () => {
  const text = skill('gmail').replace(/\s+/g, ' ');
  const raw = text.match(/`(\{"kind": "buttons".*?\})`/);
  assert.ok(raw, 'the card is in the skill');
  const card = normalizeCard(JSON.parse(raw[1]));
  assert.deepEqual(card.options.filter((o) => o.url).map((o) => o.url), ['suslik://settings/google-setup']);
});
