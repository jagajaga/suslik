// SPDX-License-Identifier: AGPL-3.0-only
// Contract checks run from outside against a new server: status (contract 3), pairing (4), landing
// page (5), graph state (10), the bot, and the owner sign-in. Each throws CheckFailed with a detail
// that has been through the run's Secrets and never holds a token, code or response body.
//
// Every check takes an optional last argument {secrets, fetch}; the default is no redaction and the
// global fetch. statusNotOnHttp also takes {url}, so a test can point it at a fake (the real check
// builds http://<host>/setup/status; the HTTPS-only rule is about that host). Unlike the other
// checks, a refused, reset or timed-out connection is a pass there; a 200 fails, and so does any
// other error (a name that does not resolve, a bad URL), which would make the check vacuous.
import {randomUUID} from 'node:crypto';
import {deepStrictEqual} from 'node:assert';
import {NO_SECRETS} from './redact.mjs';
import {totp} from './totp.mjs';

export const APP_PACKAGE = 'me.jagajaga.suslik';

export class CheckFailed extends Error {
  constructor(check, detail, secrets = NO_SECRETS) {
    const safe = secrets.redact(detail);
    super(`${check}: ${safe}`);
    this.name = 'CheckFailed';
    this.check = check;
    this.detail = safe;
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export function context(check, opts = {}) {
  const secrets = opts.secrets ?? NO_SECRETS;
  const doFetch = opts.fetch ?? globalThis.fetch;
  const fail = (detail) => {
    throw new CheckFailed(check, detail, secrets);
  };
  // A transport error is a failed check too, never a stack trace with a URL in it.
  async function call(url, init = {}, {timeoutMs} = {}) {
    try {
      return await doFetch(url, {redirect: 'manual', signal: AbortSignal.timeout(timeoutMs ?? opts.requestTimeoutMs ?? 30_000), ...init});
    } catch (e) {
      return fail(`request failed: ${e?.cause?.code ?? e?.name ?? 'error'}`);
    }
  }
  const json = (body, headers = {}) => ({headers: {'content-type': 'application/json', ...headers}, body: JSON.stringify(body)});
  const auth = (token) => ({authorization: `Bearer ${token}`});
  async function readJson(res) {
    try {
      return await res.json();
    } catch {
      return fail(`HTTP ${res.status} with a body that is not JSON`);
    }
  }
  return {secrets, call, fail, json, auth, readJson};
}

// The server answers under two names, <prefix>-<ip>.sslip.io and <prefix>-<ip>.nip.io; the page polls both in turn,
// and setup serves whichever has a certificate (Let's Encrypt may refuse one: run 45556350888).
export const twinName = (base) => base.replace(/\.(sslip|nip)\.io\b/, (m, s) => (s === 'sslip' ? '.nip.io' : '.sslip.io'));

// While setup runs the server's edge changes hands (the boot proxy, then the stack's), so a
// transport error is tried again, under both names, a few times; an answer is never retried.
export async function statusRejectsWrongCode(base, opts = {}) {
  const {call, fail} = context('statusRejectsWrongCode', opts);
  const {tries = 5, retryMs = 5000} = opts;
  const names = [...new Set([base, twinName(base)])];
  let res;
  for (let i = 1; !res; i++) {
    for (const name of names) {
      try {
        res = await call(`${name}/setup/status`, {headers: {'x-setup-code': 'A'.repeat(32)}});
        break;
      } catch (e) {
        if (!(e instanceof CheckFailed) || !/^request failed/.test(e.detail) || (i >= tries && name === names.at(-1))) throw e;
      }
    }
    if (!res) await sleep(retryMs);
  }
  const body = await res.text();
  if (res.status !== 403) fail(`a wrong setup code got HTTP ${res.status}, expected 403`);
  if (body !== '') fail('the 403 for a wrong setup code has a body, expected none');
}

const CLOSED_PORT = new Set(['ECONNREFUSED', 'ECONNRESET', 'ETIMEDOUT', 'UND_ERR_CONNECT_TIMEOUT', 'UND_ERR_SOCKET']);

export async function statusNotOnHttp(host, code, opts = {}) {
  const {fail, secrets} = context('statusNotOnHttp', opts);
  secrets.add('setup-code', code);
  let res;
  try {
    res = await (opts.fetch ?? globalThis.fetch)(opts.url ?? `http://${host}/setup/status`, {
      headers: {'x-setup-code': code}, redirect: 'manual', signal: AbortSignal.timeout(opts.requestTimeoutMs ?? 15_000),
    });
  } catch (e) {
    // refused, reset or timed out: nothing is served over plain HTTP, which is the goal
    if (e?.name === 'TimeoutError' || e?.name === 'AbortError' || CLOSED_PORT.has(e?.cause?.code)) return;
    fail(`plain http could not be tried: ${e?.cause?.code ?? e?.name ?? 'error'}`);
  }
  if (res.status === 200) fail('the status endpoint answered 200 over plain HTTP');
}

export async function statusGone(base, code, opts) {
  const {call, fail, secrets} = context('statusGone', opts);
  secrets.add('setup-code', code);
  const res = await call(`${base}/setup/status`, {headers: {'x-setup-code': code}});
  const body = await res.text();
  if (res.status !== 410) fail(`after a pairing the status answered HTTP ${res.status}, expected 410`);
  if (body !== '') fail('the 410 has a body, expected none');
}

export async function resultRereadable(base, code, opts) {
  const {call, fail, readJson, secrets} = context('resultRereadable', opts);
  secrets.add('setup-code', code);
  const reads = [];
  for (let i = 1; i <= 2; i++) {
    const res = await call(`${base}/setup/status`, {headers: {'x-setup-code': code}});
    if (res.status !== 200) fail(`read ${i} of the status answered HTTP ${res.status}, expected 200`);
    const body = await readJson(res);
    if (body.done !== true) fail(`read ${i} of the status says done is not true`);
    if (!body.result || typeof body.result !== 'object') fail(`read ${i} of the status has no result`);
    reads.push(body.result);
  }
  try {
    deepStrictEqual(reads[0], reads[1]);
  } catch {
    fail('the two reads of the status carry different results');
  }
  return reads[0];
}

const attr = (html, re) => [...html.matchAll(re)].map((m) => m[1].replaceAll('&amp;', '&'));

export async function landingPage(serverUrl, pairCode, opts) {
  const {call, fail, json, readJson, secrets} = context('landingPage', opts);
  secrets.add('pair-code', pairCode);
  const res = await call(`${serverUrl}/pair?code=${encodeURIComponent(pairCode)}`);
  if (res.status !== 200) fail(`the landing page answered HTTP ${res.status}, expected 200`);
  const type = res.headers.get('content-type') ?? '';
  if (!type.toLowerCase().startsWith('text/html')) fail(`the landing page is ${type || 'untyped'}, expected text/html`);
  const csp = res.headers.get('content-security-policy') ?? '';
  if (!csp.startsWith("default-src 'none'")) fail("the landing page's Content-Security-Policy does not start with default-src 'none'");
  const html = await res.text();
  if (/<script/i.test(html)) fail('the landing page contains a <script');
  const hrefs = attr(html, /href\s*=\s*"([^"]*)"/gi);
  const server = encodeURIComponent(serverUrl);
  const intentPrefix = `intent://pair?server=${server}&code=${pairCode}#Intent;`;
  const intent = hrefs.find((h) => h.startsWith(intentPrefix));
  if (!intent) fail('the landing page has no intent://pair link for this server and code');
  if (!intent.includes(`;package=${APP_PACKAGE};`)) fail(`the intent link does not name package ${APP_PACKAGE}`);
  if (!hrefs.includes(`suslik://pair?server=${server}&code=${pairCode}`)) fail('the landing page has no suslik://pair app link for this server and code');
  // Neither app has a field to type the code into, so only the links may carry it.
  const text = html.replace(/<style[\s\S]*?<\/style>/gi, '').replace(/<[^>]*>/g, ' ').toUpperCase().replace(/[\s-]/g, '');
  if (text.includes(pairCode.toUpperCase())) fail('the landing page shows the pair code as text');

  const links = await call(`${serverUrl}/.well-known/assetlinks.json`);
  if (links.status !== 200) fail(`assetlinks.json answered HTTP ${links.status}, expected 200`);
  if (!(links.headers.get('content-type') ?? '').toLowerCase().startsWith('application/json')) fail('assetlinks.json is not application/json');
  const parsed = await readJson(links);
  if (!Array.isArray(parsed) || !parsed.some((e) => e?.target?.package_name === APP_PACKAGE)) fail(`assetlinks.json has no entry for ${APP_PACKAGE}`);

  // Opening the page must not have spent the code (a link preview would).
  const paired = await call(`${serverUrl}/api/v1/pair`, {method: 'POST', ...json({code: pairCode, device_name: 'setup-e2e landing', platform: 'android', device_id: `e2e-landing-${randomUUID()}`})});
  if (paired.status !== 200) fail(`the code did not pair after the landing page was opened (HTTP ${paired.status})`);
}

export async function pairDevices(serverUrl, pairCode, opts) {
  const {call, fail, json, auth, readJson, secrets} = context('pairDevices', opts);
  secrets.add('pair-code', pairCode);
  const ids = {android: `e2e-android-${randomUUID()}`, mac: `e2e-mac-${randomUUID()}`};
  const pairUrl = `${serverUrl}/api/v1/pair`;
  const tokens = {};
  for (const platform of ['android', 'mac']) {
    const res = await call(pairUrl, {method: 'POST', ...json({code: pairCode, device_name: `setup-e2e ${platform}`, platform, device_id: ids[platform]})});
    if (res.status !== 200) fail(`pairing ${platform} answered HTTP ${res.status}, expected 200`);
    const body = await readJson(res);
    if (typeof body.token !== 'string' || !body.token) fail(`pairing ${platform} returned no token`);
    secrets.add(`device-token-${platform}`, body.token);
    if (!body.owner?.name) fail(`pairing ${platform} returned no owner.name`);
    if (!body.bot?.name) fail(`pairing ${platform} returned no bot.name`);
    tokens[platform] = body.token;
  }
  if (tokens.android === tokens.mac) fail('two devices got the same token');

  const again = await call(pairUrl, {method: 'POST', ...json({code: pairCode, device_name: 'setup-e2e android', platform: 'android', device_id: ids.android})});
  if (again.status !== 401) fail(`pairing the same device_id again answered HTTP ${again.status}, expected 401`);

  const unknown = await call(pairUrl, {method: 'POST', ...json({code: 'ZZZZZZZZ', device_name: 'setup-e2e', platform: 'android', device_id: `e2e-unknown-${randomUUID()}`})});
  if (unknown.status !== 401) fail(`an unknown code answered HTTP ${unknown.status}, expected 401`);
  const unknownBody = await unknown.json().catch(() => null);
  if (unknownBody?.code !== 'pair_invalid') fail('an unknown code did not answer {"code":"pair_invalid"}');

  for (const platform of ['android', 'mac']) {
    const res = await call(`${serverUrl}/api/v1/chats`, {headers: auth(tokens[platform])});
    if (res.status !== 200) fail(`GET /api/v1/chats with the ${platform} token answered HTTP ${res.status}, expected 200`);
  }
  return tokens;
}

// What the chat holds when the bot did not answer, in shapes only (roles, states, lengths), never
// a text: the sent message's delivery, then each later message.
async function chatState(call, serverUrl, chatId, sentId, headers) {
  try {
    const res = await call(`${serverUrl}/api/v1/chats/${chatId}/messages?after=${sentId === null ? 0 : encodeURIComponent(Number(sentId) - 1)}`, {headers});
    const {messages = []} = await res.json();
    const sent = sentId === null ? messages.find((m) => m.role === 'user') : messages.find((m) => m.id === sentId);
    // An assistant reply that reads as the provider refusing (a usage or rate limit, credit, quota):
    // named as such, never quoted.
    const refusal = (t) => (/usage limit|rate limit|rate_limit|credit|quota|billing|429|overloaded/i.test(t) ? ' (reads as the AI provider refusing)' : '');
    const later = messages.filter((m) => m !== sent).map((m) => `${m.role}${m.streaming ? ' streaming' : ''} ${String(m.text ?? '').length} chars${m.role === 'assistant' ? refusal(String(m.text ?? '')) : ''}${m.deliveryError ? ` deliveryError ${m.deliveryError.status}` : ''}`);
    return `sent message: ${sent ? `delivery ${sent.delivery ?? '?'}${sent.deliveryError ? ` error ${sent.deliveryError.status}` : ''}` : 'not found'}; after it: ${later.length ? later.join(', ') : 'nothing'}`;
  } catch (e) {
    return `chat state unreadable: ${e?.name ?? 'error'}`;
  }
}

// The word botAnswers asks the bot to reply with; an answer must contain it.
export const ANSWER_TOKEN = 'pong';
const saysToken = (text) => new RegExp(`\\b${ANSWER_TOKEN}\\b`, 'i').test(String(text ?? ''));
// The bubble the server (suslik/src/bridge.js) shows when the bot's run fails: "⚠️ <why>".
export const isErrorBubble = (text) => /^\s*\u26A0/u.test(String(text ?? ''));

export async function botAnswers(serverUrl, token, opts = {}) {
  // The first answer of a new server is slow (2.5 min on the Linux VM in run 45551631078; over 5
  // min on the cloud server of run 45561112116): 8 minutes, and a poll that gets no answer in time
  // is only a slow poll. Resolves to how long the answer took.
  const {timeoutMs = 480_000, pollMs = 3000} = opts;
  const askedAt = Date.now();
  const {call, fail, json, auth, readJson, secrets} = context('botAnswers', opts);
  secrets.add('device-token', token);
  const chatRes = await call(`${serverUrl}/api/v1/chats`, {method: 'POST', ...json({title: 'e2e'}, auth(token))}, {timeoutMs: 60_000});
  if (chatRes.status !== 200) fail(`creating a chat answered HTTP ${chatRes.status}, expected 200`);
  const chat = await readJson(chatRes);
  if (chat.id === undefined) fail('creating a chat returned no id');

  // The send waits for the hand-over to the assistant (bridge.js deliverOutbox): give it 2 minutes
  // (runs 45540036931 and 45547214832 timed out at 30 s), and say so plainly when that is not enough.
  let sent;
  try {
    sent = await call(`${serverUrl}/api/v1/chats/${chat.id}/messages`, {
      method: 'POST', ...json({clientId: randomUUID(), text: `Reply with one word: ${ANSWER_TOKEN}`}, auth(token)),
    }, {timeoutMs: opts.sendTimeoutMs ?? 120_000});
  } catch (e) {
    if (e instanceof CheckFailed && /TimeoutError/.test(e.detail)) fail(`sending the first message got no answer within ${(opts.sendTimeoutMs ?? 120_000) / 1000} s (${await chatState(call, serverUrl, chat.id, null, auth(token))})`);
    throw e;
  }
  if (sent.status !== 200) fail(`sending a message answered HTTP ${sent.status}, expected 200`);
  const mine = await readJson(sent);
  if (mine.deliveryError) fail('the bot could not be reached (the sent message has a deliveryError)');

  const deadline = Date.now() + timeoutMs;
  for (;;) {
    let res = null;
    try {
      res = await call(`${serverUrl}/api/v1/chats/${chat.id}/messages?after=${encodeURIComponent(mine.id)}`, {headers: auth(token)}, {timeoutMs: 60_000});
    } catch (e) {
      if (!(e instanceof CheckFailed && /TimeoutError/.test(e.detail))) throw e;
    }
    if (res && res.status !== 200) fail(`reading messages answered HTTP ${res.status}, expected 200`);
    // a body cut off by the poll's own timeout is a slow poll too (run 45561112116)
    let body = {};
    if (res) {
      try {
        body = await res.json();
      } catch (e) {
        if (!['AbortError', 'TimeoutError'].includes(e?.name)) fail('reading messages answered HTTP 200 with a body that is not JSON');
      }
    }
    const {messages = []} = body;
    if (messages.some((m) => m.deliveryError)) fail('a message in the chat has a deliveryError');
    const finished = messages.filter((m) => m.role === 'assistant' && m.streaming === false && typeof m.text === 'string' && m.text.trim() !== '');
    if (finished.some((m) => /usage limit|rate limit|rate_limit|credit balance|quota|billing/i.test(m.text) && !saysToken(m.text))) {
      fail('the bot answered, but its answer reads as the AI provider refusing the call (a usage or rate limit): everything up to the AI call works');
    }
    // A failed run (stop=error, often with no tokens at all) still leaves a finished assistant bubble: the server's
    // "⚠️ <why>". That is the run failing, not an answer (the Linux scenario once counted one as "all checks passed").
    if (finished.some((m) => isErrorBubble(m.text))) {
      fail(`the bot's run failed: its only reply is an error bubble, not an answer (${await chatState(call, serverUrl, chat.id, mine.id, auth(token))})`);
    }
    // A real answer says the word it was asked for, as the Mac e2e requires "OK".
    if (finished.some((m) => saysToken(m.text))) return Date.now() - askedAt;
    if (Date.now() + pollMs > deadline) {
      fail(finished.length
        ? `the bot answered, but no answer says "${ANSWER_TOKEN}" within ${timeoutMs} ms (${await chatState(call, serverUrl, chat.id, mine.id, auth(token))})`
        : `no finished answer from the bot within ${timeoutMs} ms (${await chatState(call, serverUrl, chat.id, mine.id, auth(token))})`);
    }
    await sleep(pollMs);
  }
}

export async function graphState(serverUrl, token, expected, opts) {
  const {call, fail, auth, readJson, secrets} = context('graphState', opts);
  if (!['on', 'off-no-openai-key', 'off-small-machine'].includes(expected)) fail(`unknown expected graph state: ${expected}`);
  secrets.add('device-token', token);
  const headers = auth(token);
  const res = await call(`${serverUrl}/api/v1/graphs`, {headers});
  if (res.status !== 200) fail(`GET /api/v1/graphs answered HTTP ${res.status}, expected 200`);
  const {enabled} = await readJson(res);
  const want = expected === 'on';
  if (enabled !== want) fail(`graphs enabled is ${JSON.stringify(enabled)}, expected ${want} for "${expected}"`);
  if (want) {
    const health = await call(`${serverUrl}/api/v1/graphs/health`, {headers});
    if (health.status !== 200) fail(`GET /api/v1/graphs/health answered HTTP ${health.status}, expected 200`);
    return;
  }
  const inbox = await call(`${serverUrl}/api/v1/inbox`, {headers});
  if (inbox.status !== 200) fail(`GET /api/v1/inbox answered HTTP ${inbox.status}, expected 200`);
  const body = await readJson(inbox);
  const items = Array.isArray(body) ? body : body.items ?? [];
  // The inbox JSON does not name the dedupe key everywhere, so the item is also known by its kind and title.
  const found = items.some((i) => i?.dedupeKey === 'setup-graph-off' || i?.dedupe === 'setup-graph-off'
    || (i?.kind === 'setup' && /knowledge graph is off/i.test(i?.title ?? '')));
  if (!found) fail('the inbox has no setup-graph-off item');
}

export async function ownerLogin(serverUrl, owner, opts) {
  const {call, fail, json, readJson, secrets} = context('ownerLogin', opts);
  secrets.add('owner-password', owner.password);
  secrets.add('owner-totp-uri', owner.totp_uri);
  const code = totp(owner.totp_uri, Math.floor(Date.now() / 1000));
  secrets.add('owner-totp-code', code);
  const res = await call(`${serverUrl}/api/v1/auth/login`, {method: 'POST', ...json({username: owner.username, password: owner.password, totp: code, deviceName: 'setup-e2e'})});
  if (res.status !== 200) fail(`the owner sign-in answered HTTP ${res.status}, expected 200`);
  const body = await readJson(res);
  if (typeof body.token !== 'string' || !body.token) fail('the owner sign-in returned no token');
  secrets.add('owner-device-token', body.token);
}
