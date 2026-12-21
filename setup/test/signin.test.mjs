// SPDX-License-Identifier: AGPL-3.0-only
// The Claude sign-in made on the page before Create (signin.js): the same authorize URL the server makes, a verifier
// that only ever leaves with the pasted code, and a pasted code checked against this sign-in.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { CLAUDE_SIGNIN, resumeSignin, cleanSignin, newSignin, signinPayload, signinProblem } from '../src/signin.js';
import { safeLink } from '../src/links.js';

const fill = (a) => { for (let i = 0; i < a.length; i++) a[i] = i * 7 % 256; return a; };
const sha256 = async (b) => new Uint8Array(createHash('sha256').update(b).digest());

test('the constants are the server\'s (scripts/subscription_signin.py CLAUDE)', () => {
  const py = readFileSync(new URL('../../scripts/subscription_signin.py', import.meta.url), 'utf8');
  for (const [k, v] of Object.entries(CLAUDE_SIGNIN)) assert.ok(py.includes(`"${k}": "${v}"`), k);
});

test('a sign-in is PKCE S256 with the server\'s parameters, and its link is one the page may open', async () => {
  const s = await newSignin(fill, sha256);
  assert.match(s.verifier, /^[A-Za-z0-9_-]{64}$/);
  assert.match(s.state, /^[A-Za-z0-9_-]{32}$/);
  const u = new URL(s.url);
  assert.equal(u.origin + u.pathname, CLAUDE_SIGNIN.authorize);
  const challenge = createHash('sha256').update(s.verifier).digest('base64url');
  assert.deepEqual(Object.fromEntries(u.searchParams), {
    code: 'true', client_id: CLAUDE_SIGNIN.client_id, response_type: 'code', redirect_uri: CLAUDE_SIGNIN.redirect,
    scope: 'user:inference', code_challenge: challenge, code_challenge_method: 'S256', state: s.state,
  });
  assert.equal(safeLink(s.url), s.url);
});

test('a pasted code is checked against this sign-in, and goes out with its verifier', async () => {
  const s = await newSignin(fill, sha256);
  assert.match(signinProblem('', s), /Paste/);
  assert.match(signinProblem('abc', s), /whole code/);
  assert.match(signinProblem('abcdefgh123#' + 'x'.repeat(32), s), /another sign-in/);
  const pasted = ' Abc_defgh-123.456#' + s.state + '\n';
  assert.equal(signinProblem(pasted, s), null);
  // the server splits on the last # (scripts/subscription_signin.py): code#state, then the verifier
  assert.equal(signinPayload(pasted, s), 'Abc_defgh-123.456#' + s.state + '#' + s.verifier);
  assert.throws(() => signinPayload('nope', s));
  // the gate's sign-in code bytes (Gate/Wire.lean signinByte), at most 512
  assert.match(signinPayload(pasted, s), /^[A-Za-z0-9_#.-]{1,512}$/);
});

test('a kept sign-in is read back only when it is ours', async () => {
  const s = await newSignin(fill, sha256);
  assert.deepEqual(cleanSignin({ ...s, code: 'Abcdefgh#' + s.state }), { ...s, code: 'Abcdefgh#' + s.state });
  assert.equal(cleanSignin({ ...s, url: 'https://evil.example/?' }), null);
  assert.equal(cleanSignin({ ...s, verifier: 'short' }), null);
  assert.equal(cleanSignin(null), null);
  assert.equal(cleanSignin({ ...s, code: 'wrong#code' }).code, '');
});

test('only the same resumed server gets an unused legacy code, once and while fresh', async () => {
  const s = await newSignin(fill, sha256);
  const old = { ...s, code: 'Example1#' + s.state, pastedAt: 1000 };
  let saved = old;
  const vault = { signin: () => saved, setSignin: (value) => { saved = value; } };
  assert.equal(resumeSignin(vault, false, 1100), null);
  saved = old;
  assert.equal(resumeSignin(vault, true, 600000), null);
  saved = old;
  assert.equal(resumeSignin(vault, true, 1100), signinPayload(old.code, s));
  assert.equal(resumeSignin(vault, true, 1101), null);
});
