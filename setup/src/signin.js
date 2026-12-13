// SPDX-License-Identifier: AGPL-3.0-only
// Signing in with a Claude subscription before Create (cloud) or before the command (Linux), so setup never stops
// halfway to wait for it. The page makes the PKCE pair itself, the person signs in at Claude in a new tab and pastes
// back the code Claude shows; the page keeps that code with its verifier (`<code>#<state>#<verifier>`) and sends it
// to the new server the moment the server first answers (the gate's sendSigninCode: only ever to the server). The
// server trades it for the token at once (scripts/subscription_signin.py, `signin_early` in its status).
//
// An authorization code lives only minutes. When the server could not redeem it (`signin_early: "failed"`), the
// server asks again the usual way (status action `sign-in`) as soon as it answers, and the page says so with a
// browser notification, so nobody finds setup waiting after walking away.

// A copy of scripts/subscription_signin.py CLAUDE (test/signin.test.mjs keeps them equal).
export const CLAUDE_SIGNIN = {
  client_id: '9d1c250a-e61b-44d9-88ed-5944d1962f5e',
  authorize: 'https://claude.com/cai/oauth/authorize',
  redirect: 'https://platform.claude.com/oauth/code/callback',
  scope: 'user:inference',
};

const B64URL_RE = new RegExp('^[A-Za-z0-9_-]+$');
const SIGNIN_PASTED_RE = new RegExp('^([A-Za-z0-9_.-]{8,400})#([A-Za-z0-9_-]{16,64})$');

export function b64urlOf(bytes) {
  let bin = '';
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin).replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '');
}

// A fresh sign-in: { verifier, state, url }. `fill` fills a Uint8Array with random bytes, `sha256` hashes bytes
// (both injected for tests; the page uses crypto.getRandomValues and crypto.subtle).
export async function newSignin(fill, sha256) {
  const rnd = fill ?? ((a) => crypto.getRandomValues(a));
  const hash = sha256 ?? (async (b) => new Uint8Array(await crypto.subtle.digest('SHA-256', b)));
  const verifier = b64urlOf(rnd(new Uint8Array(48)));
  const state = b64urlOf(rnd(new Uint8Array(24)));
  const challenge = b64urlOf(await hash(new TextEncoder().encode(verifier)));
  const q = new URLSearchParams({
    code: 'true',
    client_id: CLAUDE_SIGNIN.client_id,
    response_type: 'code',
    redirect_uri: CLAUDE_SIGNIN.redirect,
    scope: CLAUDE_SIGNIN.scope,
    code_challenge: challenge,
    code_challenge_method: 'S256',
    state,
  });
  return { verifier, state, url: CLAUDE_SIGNIN.authorize + '?' + q.toString() };
}

// What the person pasted, checked against this sign-in: null when it is right, else what to say.
export function signinProblem(pasted, signin) {
  const t = typeof pasted === 'string' ? pasted.trim() : '';
  if (t === '') return 'Paste the code Claude shows.';
  const m = SIGNIN_PASTED_RE.exec(t);
  if (!m) return 'That is not the whole code: copy all of it, with the # in the middle.';
  if (!signin || m[2] !== signin.state) return 'That code is from another sign-in. Open the sign-in page again from here.';
  return null;
}

// The sign-in code the gate sends to the server: what Claude showed, then this sign-in's verifier.
export function signinPayload(pasted, signin) {
  if (signinProblem(pasted, signin) !== null) throw new Error('not a code for this sign-in');
  if (!B64URL_RE.test(signin.verifier)) throw new Error('bad verifier');
  return pasted.trim() + '#' + signin.verifier;
}

// A sign-in kept for the tab (sessionStorage, so a reload before Create keeps it; never sent anywhere but the server).
export function cleanSignin(raw) {
  if (raw === null || typeof raw !== 'object') return null;
  const ok = (v, min, max) => typeof v === 'string' && v.length >= min && v.length <= max && B64URL_RE.test(v);
  if (!ok(raw.verifier, 43, 128) || !ok(raw.state, 16, 64)) return null;
  if (typeof raw.url !== 'string' || !raw.url.startsWith(CLAUDE_SIGNIN.authorize + '?')) return null;
  const code = typeof raw.code === 'string' && signinProblem(raw.code, raw) === null ? raw.code.trim() : '';
  return { verifier: raw.verifier, state: raw.state, url: raw.url, code };
}

// Ask the browser for leave to notify, from a click (browsers only ask from one). Never throws.
export function askToNotify() {
  try {
    if (typeof Notification === 'function' && Notification.permission === 'default') Notification.requestPermission();
  } catch (e) { /* no notifications: the page still shows it */ }
}

// A notification when the page needs the person while the tab may be in the background. Text only, no icon (nothing
// to load). Returns true when one was shown.
export function notify(title, body) {
  try {
    if (typeof Notification !== 'function' || Notification.permission !== 'granted') return false;
    if (typeof document !== 'undefined' && document.visibilityState === 'visible' && document.hasFocus()) return false;
    const n = new Notification(title, { body, tag: 'suslik-setup' });
    n.onclick = () => { try { globalThis.focus(); n.close(); } catch (e) { /* nothing to focus */ } };
    return true;
  } catch (e) {
    return false;
  }
}
