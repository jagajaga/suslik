// SPDX-License-Identifier: AGPL-3.0-only
import test from 'node:test';
import assert from 'node:assert/strict';
import {Secrets} from '../lib/redact.mjs';

function captureStdout(fn) {
  const orig = process.stdout.write;
  let out = '';
  process.stdout.write = (chunk) => ((out += chunk), true);
  try {
    fn();
  } finally {
    process.stdout.write = orig;
  }
  return out;
}

test('redact masks every registered secret and its url-encoded form', () => {
  const s = new Secrets();
  s.add('pw', 'p@ss word/9');
  assert.equal(s.redact('x p@ss word/9 y p%40ss%20word%2F9'), 'x ***pw*** y ***pw***');
});

test('redact masks the base64 form', () => {
  const s = new Secrets();
  s.add('tok', 'hunter2-secret');
  const b64 = Buffer.from('hunter2-secret').toString('base64');
  assert.equal(s.redact(`Basic ${b64}`), 'Basic ***tok***');
});

test('redact replaces the longest value first', () => {
  const s = new Secrets();
  s.add('short', 'abcdef');
  s.add('long', 'abcdefghij');
  assert.equal(s.redact('abcdefghij and abcdef'), '***long*** and ***short***');
});

test('values shorter than 6 characters are ignored', () => {
  const s = new Secrets();
  s.add('pin', '12345');
  assert.equal(s.redact('code 12345'), 'code 12345');
});

test('add prints ::add-mask:: lines under GitHub Actions', () => {
  const prev = process.env.GITHUB_ACTIONS;
  process.env.GITHUB_ACTIONS = 'true';
  try {
    const out = captureStdout(() => new Secrets().add('pw', 'p@ss word/9'));
    const lines = out.trim().split('\n');
    assert.ok(lines.includes('::add-mask::p@ss word/9'));
    assert.ok(lines.includes('::add-mask::p%40ss%20word%2F9'));
    assert.ok(lines.includes(`::add-mask::${Buffer.from('p@ss word/9').toString('base64')}`));
  } finally {
    if (prev === undefined) delete process.env.GITHUB_ACTIONS;
    else process.env.GITHUB_ACTIONS = prev;
  }
});

test('add prints nothing outside GitHub Actions, nor for short values', () => {
  const prev = process.env.GITHUB_ACTIONS;
  delete process.env.GITHUB_ACTIONS;
  try {
    assert.equal(captureStdout(() => new Secrets().add('pw', 'long-enough-value')), '');
    process.env.GITHUB_ACTIONS = 'true';
    assert.equal(captureStdout(() => new Secrets().add('pin', '123')), '');
  } finally {
    if (prev === undefined) delete process.env.GITHUB_ACTIONS;
    else process.env.GITHUB_ACTIONS = prev;
  }
});
