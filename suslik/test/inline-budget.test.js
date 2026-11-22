// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import { Bridge } from '../src/bridge.js';

const MB = 2 ** 20;
const row = (name, mime, size) => ({ name, mime, size });

function prompt (rows, policy) {
  const ctx = {
    config: { inlineMaxBytes: 15 * MB },
    oc: policy ? { hello: { policy } } : {},
    files: { readBase64: (r) => 'x'.repeat(Math.ceil(r.size / 3) * 4), agentPath: (r) => `/uploads/${r.name}` },
  };
  return Bridge.prototype.promptWithFiles.call(ctx, 'look', rows);
}

const frameBytes = (r) => JSON.stringify(r).length;

test('a few small files all go inline, in the order given', () => {
  const r = prompt([row('a.jpg', 'image/jpeg', 2 * MB), row('r.pdf', 'application/pdf', MB), row('b.png', 'image/png', 3 * MB)]);
  assert.deepEqual(r.attachments.map((a) => a.fileName), ['a.jpg', 'r.pdf', 'b.png']);
  assert.equal(r.message, 'look');
});

test('files that each fit but not together never exceed the frame, and none is lost', () => {
  const rows = [];
  for (let i = 0; i < 4; i++) rows.push(row(`p${i}.pdf`, 'application/pdf', 14 * MB));
  const r = prompt(rows);
  assert.ok(frameBytes(r) < 25 * MB, `frame ${frameBytes(r)}`);
  assert.equal(r.attachments.length, 1);
  for (const name of ['p1.pdf', 'p2.pdf', 'p3.pdf']) assert.ok(r.message.includes(`/uploads/${name}`));
});

test('twenty images: the frame holds, images the model cannot get inline are named', () => {
  const rows = [];
  for (let i = 0; i < 20; i++) rows.push(row(`s${i}.png`, 'image/png', 5 * MB));
  const r = prompt(rows);
  assert.ok(frameBytes(r) < 25 * MB);
  assert.equal(r.attachments.length + (r.message.match(/\[file attached:/g) || []).length, 20);
  assert.equal(r.attachments.length, 3);
});

test('images come before files when the frame is short', () => {
  const r = prompt([row('big.pdf', 'application/pdf', 15 * MB), row('a.jpg', 'image/jpeg', 6 * MB), row('b.jpg', 'image/jpeg', 6 * MB)]);
  assert.deepEqual(r.attachments.map((a) => a.fileName), ['a.jpg', 'b.jpg']);
  assert.ok(r.message.includes('/uploads/big.pdf'));
});

test('the limit OpenClaw advertises is the one used', () => {
  const r = prompt([row('a.pdf', 'application/pdf', 5 * MB), row('b.pdf', 'application/pdf', 5 * MB)], { maxPayload: 8 * MB });
  assert.equal(r.attachments.length, 1);
  assert.ok(r.message.includes('/uploads/b.pdf'));
});
