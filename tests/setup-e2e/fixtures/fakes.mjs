// SPDX-License-Identifier: AGPL-3.0-only
// Stand-ins for the new server (contracts 3, 4, 5, 10) and for the Hetzner API (contract 7), as
// plain node:http servers on 127.0.0.1. They implement what the setup page and the harness call,
// and each has "misbehave" knobs so every contract check can be shown to fail. Tests read `state`.
import http from 'node:http';
import {createHash, createPublicKey, randomBytes, verify} from 'node:crypto';
import {MARKER_KEY_NAME} from '../lib/hcloud.mjs';
import {totp} from '../lib/totp.mjs';
import {PAGE_ORIGIN} from '../lib/page.mjs';

export const APP_PACKAGE = 'me.jagajaga.suslik';
const PAIR_ALPHABET = /^[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{8}$/;
const DEVICE_ID = /^[A-Za-z0-9-]{16,64}$/;

export {PAGE_ORIGIN};

// Contract 3 CORS. `fallback` is what a disallowed origin is told (the server says its own page
// origin, the Hetzner stand-in says nothing). misbehave.cors: 'wildcard' sends `*`, 'none' sends no CORS headers.
function applyCors(req, res, {pageOrigin, methods, headers, fallback, mode}) {
  if (mode === 'none') return false;
  const origin = req.headers.origin;
  const allowed = origin !== undefined && (origin === pageOrigin || origin === 'null');
  const acao = mode === 'wildcard' ? '*' : allowed ? origin : fallback ? pageOrigin : null;
  if (acao) res.setHeader('access-control-allow-origin', acao);
  res.setHeader('vary', 'Origin');
  res.setHeader('cache-control', 'no-store');
  if (req.method === 'OPTIONS') {
    res.setHeader('access-control-allow-methods', methods);
    res.setHeader('access-control-allow-headers', headers);
    res.setHeader('access-control-max-age', '600');
  }
  return true;
}

async function readBody(req, limit = 1 << 20) {
  const chunks = [];
  let size = 0;
  for await (const c of req) {
    size += c.length;
    if (size > limit) break;
    chunks.push(c);
  }
  return Buffer.concat(chunks).toString('utf8');
}

function send(res, status, body, headers = {}) {
  const isObj = body !== undefined && body !== null && typeof body === 'object';
  const payload = body === undefined || body === null ? '' : isObj ? JSON.stringify(body) : String(body);
  res.writeHead(status, {...(isObj ? {'content-type': 'application/json'} : {}), 'cache-control': 'no-store', ...headers});
  res.end(payload);
}

function listen(server) {
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => resolve(`http://127.0.0.1:${server.address().port}`));
  });
}

function closer(server) {
  return () => new Promise((resolve) => {
    server.closeAllConnections?.();
    server.close(() => resolve());
  });
}

// The real server's failure for a key the provider refused (scripts/setup_boot.py check_key, at the
// install), naming the key by the answer that carried it.
export function refusedKeyFailure(answers, key) {
  const line = answers.split('\n').find((l) => l.includes(key)) ?? '';
  const name = line.startsWith('OPENAI_API_KEY=') ? 'OpenAI' : 'Anthropic';
  return {step: 'install', message: `${name} did not accept this API key. Copy it again, all of it, or make a new one, and enter it again.`,
    log_tail: `checking the ${name} API key: HTTP 401`, retry: 'answers'};
}

export function defaultResult(url) {
  return {
    server_url: url,
    pair_code: 'K7M2QX9P',
    pair_expires: Math.floor(Date.now() / 1000) + 900,
    owner: {username: 'owner', password: 'owner-password-for-tests', totp_uri: 'otpauth://totp/Suslik:owner?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ&issuer=Suslik'},
    graph: 'on',
  };
}

// misbehave knobs (all default off; tests set them on `state.misbehave` or pass them at start):
//   cors               'wildcard' answers Access-Control-Allow-Origin: *, 'none' answers no CORS headers
//   wrongCodeOk        GET /setup/status answers 200 to a wrong code
//   plainHttpOk        GET /plain/setup/status (the stand-in for http://<host>/...) answers 200
//   goneStaysOpen      status keeps answering 200 after a pairing
//   resultOnce         the result is only given on the first read
//   landingScript      the landing page carries a <script>
//   landingNoIntent    the landing page has no intent link
//   landingSpendsCode  opening the landing page spends the pair code
//   landingShowsCode   the landing page shows the pair code as text
//   acceptUnknownCode  any code pairs
//   reuseDeviceOk      the same device_id may pair twice
//   botDeliveryError   a sent message comes back with a deliveryError
//   botSilent          the bot never answers
//   botStreaming       the bot's answer never finishes
//   botRefused         the bot's answer is the AI provider's usage-limit refusal
//   botErrored         the bot's run fails (stop=error, no tokens): only the server's "⚠️ ..." error bubble
//   botOffTopic        the bot answers, but not with the word it was asked for
//   noInboxItem        the inbox never holds the setup-graph-off item
//   noAssetlinks       /.well-known/assetlinks.json is 404
//   importOnByDefault  Telegram's history import runs and the memory import has fed episodes before any opt-in
//   secretUnsignedOk   an unsigned secret change is taken
//   secretShowsValue   the secrets overview answers a key's value
//   moduleNotIdempotent switching a module to the state it is in starts a new switch
//   moduleSwitchFails  every module switch ends failed
//   connectorStale     approving a connector answers 409 stale
//   connectorNoEpisodes an approved connector's source never gets an episode
//   connectorSourceLate its source answers 404 (the registry has not listed it yet) to the first 3 requests; counted, not
//                      timed: on a busy machine a deadline passes before the first request
//   connectorSourceNever its source answers 404 for ever (the registry never lists it)
//   telegramNoLink     the Telegram sign-in's QR code comes without its tg://login link
// Scripted setup flow (contract 3), set on `state` by a test: `state.setupCode` (may be changed
// after start), `state.failed` ({step, message, log_tail[, retry]}: that step fails, setup is not done),
// `state.action` ({kind: 'answers'} or a sign-in action: setup is not done until a POST clears it).
// Answers with SETUP_KEYS="yes" are followed by the late keys round, as on a real server (scripts/setup_boot.py
// late_keys): {kind: 'keys', late: true} until the page posts the keys, which it does once every row of its services
// step is connected or skipped.
// POSTs record `state.answers` (text), `state.answersPosted` (every answers text, in order), `state.keysPosted`,
// `state.signins` (codes) and `state.retries` (count).
// `refuseKeys`: API keys the provider refuses, as the real server finds at its install
// (scripts/setup_boot.py KeyRefused): answers carrying one fail the install with `retry: "answers"`
// (stack/setup/status.py); the retry then throws those answers away and asks for new ones, and only
// answers without a refused key go on to done.
export async function startFakeServer({setupCode, result, graphEnabled, pageOrigin = PAGE_ORIGIN, misbehave = {}, refuseKeys = []} = {}) {
  const state = {
    setupCode,
    failed: null,
    action: null,
    answers: null,
    answersPosted: [],
    keysPosted: [],
    refuseKeys: [...refuseKeys],
    signins: [],
    retries: 0,
    calls: [],
    misbehave: {...misbehave},
    tokens: new Map(), // token -> device_id
    pairings: [], // {device_id, platform, token}
    codeSpent: false,
    consumed: false,
    chats: [],
    messages: [], // {chatId, ...json}
    nextMessageId: 1,
    statusReads: 0,
    logins: [],
  };
  let url = '';
  // made once (on the first request, when the url is known): a result is the same on every read,
  // pair_expires included, as on a real server
  let made = null;
  const res0 = () => ({...(made ??= defaultResult(url)), ...(result ?? {})});
  const getResult = () => res0();
  const graphOn = () => (graphEnabled !== undefined ? !!graphEnabled : getResult().graph === 'on');
  const mb = () => state.misbehave;
  const botText = () => (mb().botStreaming ? 'po'
    : mb().botRefused ? 'API Error: 400 You have reached your specified API usage limits.'
    : mb().botErrored ? '\u26A0\uFE0F An unknown error occurred'
    : mb().botOffTopic ? 'Hello! How can I help you today?'
    : 'pong');

  const steps = ['boot', 'docker', 'fetch', 'certificate', 'install', 'database', 'assistant', 'suslik']
    .map((id) => ({id, state: 'done', started: 1795000000, finished: 1795000060}));

  const bearer = (req) => (req.headers.authorization ?? '').replace(/^Bearer /, '');
  const authed = (req) => state.tokens.has(bearer(req));

  function status(req, res) {
    const code = req.headers['x-setup-code'];
    state.statusReads += 1;
    if (code !== state.setupCode && !mb().wrongCodeOk) return send(res, 403);
    if (state.consumed && !mb().goneStaysOpen) return send(res, 410);
    if (state.failed || state.action) {
      let hit = false;
      const shown = steps.map((s) => {
        if (state.failed && s.id === state.failed.step) {
          hit = true;
          return {id: s.id, state: 'failed', started: s.started};
        }
        return hit ? {id: s.id, state: 'pending'} : s;
      });
      return send(res, 200, {steps: shown, failed: state.failed, action: state.action, done: false, result: null});
    }
    const withResult = !(mb().resultOnce && state.statusReads > 1);
    return send(res, 200, {steps, failed: null, action: null, done: true, result: withResult ? getResult() : null});
  }

  // POST /setup/answers, /setup/signin, /setup/retry (contract 3): same code, 403, 410 and 8 KB limit as GET.
  function setupPost(req, res, path, body) {
    if (req.headers['x-setup-code'] !== state.setupCode && !mb().wrongCodeOk) return send(res, 403);
    if (state.consumed && !mb().goneStaysOpen) return send(res, 410);
    if (Buffer.byteLength(body) > 8192) return send(res, 413);
    if (path === '/setup/answers') {
      if (state.action?.kind !== 'answers' || state.answers !== null) return send(res, 409);
      state.answers = body;
      state.answersPosted.push(body);
      state.action = null;
      const refused = state.refuseKeys.find((k) => body.includes(k));
      if (refused) state.failed = refusedKeyFailure(body, refused);
      else if (/^SETUP_KEYS="yes"$/m.test(body) && state.keysPosted.length === 0) state.action = {kind: 'keys', late: true};
      return send(res, 204);
    }
    if (path === '/setup/keys') {
      if (state.action?.kind !== 'keys') return send(res, 409);
      state.keysPosted.push(body);
      state.action = null;
      return send(res, 204);
    }
    if (path === '/setup/signin') {
      if (state.action?.kind !== 'sign-in' || !state.action.needs_code) return send(res, 409);
      try {
        state.signins.push(String(JSON.parse(body).code));
      } catch {
        return send(res, 400, {error: 'bad value for code'});
      }
      state.action = null;
      return send(res, 204);
    }
    if (!state.failed) return send(res, 409);
    state.retries += 1;
    if (state.failed.retry === 'answers') {
      // the answers are thrown away and asked for again, from the install
      state.answers = null;
      state.action = {kind: 'answers'};
    }
    state.failed = null;
    return send(res, 204);
  }

  function pair(res, body) {
    let b;
    try {
      b = JSON.parse(body);
    } catch {
      return send(res, 401, {code: 'pair_invalid'});
    }
    const invalid = () => send(res, 401, {code: 'pair_invalid'});
    if (!b || typeof b.code !== 'string' || !DEVICE_ID.test(String(b.device_id ?? '')) || !['android', 'mac'].includes(b.platform)) return invalid();
    const code = b.code.toUpperCase().replace(/[\s-]/g, '');
    const known = code === getResult().pair_code && PAIR_ALPHABET.test(code) && !state.codeSpent;
    if (!known && !mb().acceptUnknownCode) return invalid();
    if (state.pairings.some((p) => p.device_id === b.device_id) && !mb().reuseDeviceOk) return invalid();
    if (state.pairings.length >= 5 && !mb().acceptUnknownCode) return invalid();
    const token = randomBytes(24).toString('hex');
    state.tokens.set(token, b.device_id);
    state.pairings.push({device_id: b.device_id, platform: b.platform, token});
    state.consumed = true;
    return send(res, 200, {token, server_url: url, owner: {name: 'Ada Example'}, bot: {name: 'Suslik'}});
  }

  function landing(res, query) {
    const code = query.get('code') ?? '';
    if (mb().landingSpendsCode) state.codeSpent = true;
    const server = encodeURIComponent(url);
    const apk = encodeURIComponent(`${url}/downloads/suslik.apk`);
    const appLink = `suslik://pair?server=${server}&amp;code=${code}`;
    const intent = `intent://pair?server=${server}&amp;code=${code}#Intent;scheme=suslik;package=${APP_PACKAGE};S.browser_fallback_url=${apk};end`;
    const html = `<!doctype html><html><head><meta charset="utf-8"><title>Suslik</title><style>body{font-family:sans-serif}</style></head><body>
${mb().landingNoIntent ? '' : `<a href="${intent}">Open in Suslik</a>`}
<a href="${appLink}">Open in Suslik for Mac</a>
<a href="${url}/downloads/suslik.apk">Get the Android app</a>
${mb().landingShowsCode ? `<p>${code}</p>` : ''}
${mb().landingScript ? '<script>1</script>' : ''}
</body></html>`;
    return send(res, 200, html, {
      'content-type': 'text/html; charset=utf-8',
      'content-security-policy': "default-src 'none'; style-src 'sha256-fake'",
      'referrer-policy': 'no-referrer',
    });
  }

  function chats(req, res, path, query, body) {
    const msgMatch = path.match(/^\/api\/v1\/chats\/(\d+)\/messages$/);
    if (path === '/api/v1/chats' && req.method === 'GET') return send(res, 200, state.chats);
    if (path === '/api/v1/chats' && req.method === 'POST') {
      const chat = {id: state.chats.length + 1, title: String(JSON.parse(body || '{}').title ?? '')};
      state.chats.push(chat);
      return send(res, 200, chat);
    }
    if (!msgMatch) return send(res, 404, {error: 'not found'});
    const chatId = Number(msgMatch[1]);
    if (!state.chats.some((c) => c.id === chatId)) return send(res, 404, {error: 'no such chat'});
    if (req.method === 'POST') {
      const b = JSON.parse(body || '{}');
      const mine = {id: state.nextMessageId++, chatId, role: 'user', text: b.text, date: Math.floor(Date.now() / 1000), streaming: false, clientId: b.clientId ?? null, attachments: []};
      if (mb().botDeliveryError) Object.assign(mine, {delivery: 'failed', deliveryError: {status: 502, error: 'the bot is unreachable'}});
      else mine.delivery = 'sent';
      state.messages.push({chatId, ...mine});
      if (!mb().botSilent && !mb().botDeliveryError) {
        state.messages.push({id: state.nextMessageId++, chatId, role: 'assistant', text: botText(), date: mine.date, streaming: !!mb().botStreaming, clientId: null, attachments: []});
      }
      return send(res, 200, mine);
    }
    const after = Number(query.get('after') ?? 0);
    const rows = state.messages.filter((m) => m.chatId === chatId && m.id > after).map(({chatId: c, ...m}) => ({chatId: c, ...m}));
    return send(res, 200, {messages: rows, hasMore: false, after});
  }

  // Settings ▸ Connections and Secrets on a set-up server (suslik/docs/API.md), enough for lib/connect.mjs: modules
  // switch after a moment, the Telegram sign-in shows a QR code, signed key changes apply on the next read.
  const NEEDS = {meetings: ['ELEVENLABS_API_KEY', 'ANTHROPIC_API_KEY'], whatsapp: ['WHATSAPP_DECRYPTION_KEY'], google: ['GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET']};
  const MODULE_OF = {google: 'gmail', whatsapp: 'whatsapp', telegram: 'telegram', meetings: 'meetings', tailnet: 'tailnet'};
  const KEY_LABELS = {ANTHROPIC_API_KEY: 'Anthropic API key', OPENAI_API_KEY: 'OpenAI API key', ELEVENLABS_API_KEY: 'ElevenLabs API key', GOOGLE_OAUTH_CLIENT_ID: 'Google OAuth client ID', GOOGLE_OAUTH_CLIENT_SECRET: 'Google OAuth client secret', WHATSAPP_DECRYPTION_KEY: 'WhatsApp backup key', TG_API_ID: 'Telegram api_id', TG_API_HASH: 'Telegram api_hash'};
  const cx = state.connect = {
    modules: new Set(), keys: {OPENAI_API_KEY: 'sk-e2e-dry-openai-00000000000000000000'}, changed: {}, busy: null, failed: {}, login: null,
    devices: [], changes: new Map(), nonces: new Set(), switches: 0,
    proposals: new Map(), connectors: new Map(), // a keyless custom connector: proposal id -> {definition, digest}; id -> {on, memory, episodes}
  };
  const deviceOf = (req) => {
    const t = bearer(req);
    const i = [...state.tokens.keys()].indexOf(t);
    return {id: i + 1, name: `device ${i + 1}`};
  };
  function connections() {
    return ['google', 'whatsapp', 'telegram', 'bot', 'meetings', 'tailnet'].map((id) => {
      const needs = (NEEDS[id] ?? []).filter((k) => !cx.keys[k]);
      const module = MODULE_OF[id] ? {name: MODULE_OF[id], on: cx.modules.has(MODULE_OF[id])} : null;
      const login = cx.login && cx.login.id === id ? {...cx.login} : null;
      let state;
      if (cx.busy?.id === id) state = 'switching';
      else if (id === 'meetings' && module.on) state = 'connected';
      else if (needs.length) state = 'needs_keys';
      else if (cx.failed[id]) state = 'failed';
      else state = module?.on ? 'ready' : 'off';
      let history = null;
      if (id === 'telegram' || id === 'whatsapp') {
        const running = login && !['done', 'failed', 'cancelled'].includes(login.state);
        history = mb().importOnByDefault && id === 'telegram' ? {state: 'importing', message: 'Importing', at: 1}
          : running ? {state: 'connecting', message: 'Connecting', at: 0} : {state: 'off', message: 'Not imported', at: 0};
      }
      return {id, title: id, blurb: '', kind: 'toggle', state, detail: cx.failed[id] ?? '', needs, needsKeys: needs.map((key) => ({key, label: KEY_LABELS[key] ?? 'key'})), module, accounts: [], login, history};
    });
  }
  const moreConnectors = () => [...cx.connectors].map(([id, c]) => ({
    id, title: c.title, source: 'custom', on: c.on, auth: [{kind: 'none', label: 'No sign-in'}], memory: {on: c.memory, episodes: c.episodes, ready: 0},
    lastRun: null, needsSignin: false, summary: summaryOf(c.definition), digest: c.digest, state: c.on ? 'connected' : 'off',
  }));
  const summaryOf = (d) => ({fetches: d.fetch.map((f) => f.id), domains: d.domains, every: 'every 6 hours', stores: [d.memory.kind], needs: [], script: null});
  const overview = () => ({connections: connections(), more: {connectors: moreConnectors(), custom: [], customAvailable: true, proposals: [...cx.proposals].map(([id, p]) => ({id, title: p.definition.title, state: 'new', at: 1}))}, busy: cx.busy ? {id: cx.busy.id, message: 'Switching…', at: 1} : null});
  function switchModule(id, on) {
    cx.switches += 1;
    cx.busy = {id};
    delete cx.failed[id];
    setTimeout(() => {
      cx.busy = null;
      if (mb().moduleSwitchFails) cx.failed[id] = 'The switch failed';
      else if (on) cx.modules.add(MODULE_OF[id]);
      else cx.modules.delete(MODULE_OF[id]);
    }, 30);
  }
  function connect(req, res, path, body) {
    const b = body ? JSON.parse(body) : {};
    if (path === '/api/v1/connect' && req.method === 'GET') return send(res, 200, overview());
    const mod = path.match(/^\/api\/v1\/connect\/([a-z]+)\/module$/);
    if (mod && req.method === 'PUT') {
      const id = mod[1];
      if (!MODULE_OF[id]) return send(res, 404, {error: 'no switch', code: 'unknown'});
      if (cx.busy) return send(res, 409, {error: 'busy', code: 'busy'});
      const needs = (NEEDS[id] ?? []).filter((k) => !cx.keys[k]);
      if (b.on && needs.length) return send(res, 400, {error: 'needs keys', code: 'needs_keys', needs});
      if (cx.modules.has(MODULE_OF[id]) !== b.on || mb().moduleNotIdempotent) switchModule(id, b.on);
      return send(res, 200, connections().find((c) => c.id === id));
    }
    if (path === '/api/v1/connect/proposals' && req.method === 'POST') {
      const d = typeof b.definition === 'string' ? JSON.parse(b.definition) : b.definition;
      if (!d?.id || !Array.isArray(d.domains) || !Array.isArray(d.fetch)) return send(res, 422, {error: 'invalid', code: 'invalid', reasons: ['not a connector definition']});
      const id = randomBytes(8).toString('hex');
      const digest = createHash('sha256').update(JSON.stringify(d)).digest('hex');
      cx.proposals.set(id, {definition: d, digest});
      return send(res, 200, {id, digest, title: d.title});
    }
    const prop = path.match(/^\/api\/v1\/connect\/proposals\/([a-f0-9]+)$/);
    if (prop && req.method === 'GET') {
      const p = cx.proposals.get(prop[1]);
      if (!p) return send(res, 404, {error: 'unknown', code: 'unknown'});
      return send(res, 200, {id: prop[1], digest: p.digest, title: p.definition.title, summary: summaryOf(p.definition), definition: p.definition, transform: null});
    }
    const more = path.match(/^\/api\/v1\/connect\/more\/([a-z0-9-]+)$/);
    if (more && req.method === 'PUT') {
      const c = cx.connectors.get(more[1]);
      if (!c) return send(res, 404, {error: 'unknown', code: 'unknown'});
      if (b.on === true) return send(res, 400, {error: 'signed', code: 'signed_required'});
      if (b.on === false) c.on = false;
      if (typeof b.memory === 'boolean') c.memory = b.memory;
      return send(res, 200, moreConnectors().find((x) => x.id === more[1]));
    }
    if (path === '/api/v1/connect/telegram/login') {
      if (req.method === 'POST') {
        if (!cx.modules.has('telegram')) cx.modules.add('telegram');
        cx.login = {id: 'telegram', state: 'starting', message: 'Asking Telegram for a code…', at: 1};
        setTimeout(() => {
          if (cx.login?.state !== 'starting') return;
          const rows = Array.from({length: 25}, (_, i) => Array.from({length: 25}, (_, j) => ((i * 7 + j * 3) % 2 ? '1' : '0')).join(''));
          cx.login = {id: 'telegram', state: 'qr', message: 'Open the link in Telegram', at: 2, qr: {size: 25, rows}, expires: Math.floor(Date.now() / 1000) + 30,
            ...(mb().telegramNoLink ? {} : {link: `tg://login?token=${randomBytes(24).toString('base64url')}`})};
        }, 30);
        return send(res, 200, cx.login);
      }
      if (!cx.login) return send(res, 404, {error: 'No sign-in ran', code: 'no_login'});
      if (req.method === 'DELETE') cx.login = {id: 'telegram', state: 'cancelled', message: 'Cancelled', at: 3};
      return send(res, 200, cx.login);
    }
    return send(res, 404, {error: 'not found', code: 'unknown'});
  }
  function secretsOverview(req) {
    const keys = Object.keys(KEY_LABELS);
    return {
      generated: 1, panelUrl: null, only: ['keys'], thisDevice: deviceOf(req), devices: cx.devices.map(({id, name}) => ({id, name})),
      secrets: keys.map((key) => ({key, label: KEY_LABELS[key], set: !!cx.keys[key], last4: cx.keys[key]?.length >= 12 ? cx.keys[key].slice(-4) : null,
        changed: cx.changed[key] ?? null, ...(mb().secretShowsValue && cx.keys[key] ? {value: cx.keys[key]} : {})})),
    };
  }
  function secretsChange(req, res, b) {
    let p;
    try {
      p = JSON.parse(b.payload);
    } catch {
      return send(res, 400, {error: 'bad request', code: 'bad_request'});
    }
    const me = deviceOf(req);
    if (p.device !== me.id) return send(res, 403, {error: 'another device', code: 'wrong_device'});
    const signed = () => {
      try {
        return !!b.sig && verify('sha256', Buffer.from(b.payload, 'utf8'), {key: createPublicKey({key: Buffer.from(b.key, 'base64'), format: 'der', type: 'spki'}), dsaEncoding: 'der'}, Buffer.from(b.sig, 'base64'));
      } catch {
        return false;
      }
    };
    if (cx.nonces.has(p.nonce)) return send(res, 409, {error: 'replayed', code: 'replayed'});
    const done = (ok, message, apply) => {
      cx.nonces.add(p.nonce);
      const s = {id: p.id, state: 'done', ok, message, at: 1, ...(apply ? {apply: {state: 'applying', keys: [p.args.key], at: 1, message: 'Saved'}} : {})};
      cx.changes.set(p.id, s);
      return send(res, 200, s);
    };
    if (p.op === 'device.enroll') {
      if (!signed()) return send(res, 401, {error: 'not signed', code: 'step_up_invalid'});
      const now = Math.floor(Date.now() / 30_000);
      const step = [now, now - 1, now + 1].find((s) => totp(getResult().owner.totp_uri, s * 30) === String(p.args.code));
      if (step === undefined || step <= (state.totpLastStep ?? 0)) return done(false, 'Not set up: that code is not the one your authenticator shows now');
      state.totpLastStep = step;
      cx.devices.push({id: cx.devices.length + 1, name: String(p.args.name), key: b.key});
      return done(true, 'This device is set up.');
    }
    const connectorOp = p.op === 'connector.approve' || p.op === 'connector.delete';
    if (p.op !== 'secret.set' && p.op !== 'secret.clear' && !connectorOp) return send(res, 400, {error: 'unknown op', code: 'unknown_op'});
    if (!b.sig && !mb().secretUnsignedOk) return send(res, 401, {error: 'confirm first', code: 'step_up_required'});
    if (b.sig && !cx.devices.some((d) => d.key === b.key)) return send(res, 401, {error: 'not set up', code: 'device_not_enrolled'});
    if (b.sig && !signed()) return send(res, 401, {error: 'bad signature', code: 'step_up_invalid'});
    if (connectorOp) {
      if (b.secret !== undefined || p.args.secretHash !== undefined) return send(res, 400, {error: 'a keyless connector takes no secret', code: 'bad_secret'});
      if (p.op === 'connector.approve') {
        const prop = cx.proposals.get(p.args.id);
        if (mb().connectorStale || !prop || prop.digest !== p.args.digest) return send(res, 409, {error: 'changed since you read it', code: 'stale'});
        cx.proposals.delete(p.args.id);
        cx.connectors.set(prop.definition.id, {definition: prop.definition, digest: prop.digest, title: prop.definition.title, on: true, memory: false, episodes: 0});
      } else {
        if (!cx.connectors.delete(p.args.id)) return done(false, 'No such connector');
      }
      cx.nonces.add(p.nonce);
      const s = {id: p.id, state: 'done', ok: true, message: 'Done.', at: 1};
      cx.changes.set(p.id, s);
      return send(res, 200, s);
    }
    if (!KEY_LABELS[p.args.key]) return done(false, 'No such secret');
    if (p.op === 'secret.set') cx.keys[p.args.key] = String(p.args.value);
    else delete cx.keys[p.args.key];
    cx.changed[p.args.key] = {at: 1, by: `app:${me.name}`};
    return done(true, 'Saved.', true);
  }
  function secrets(req, res, path, body) {
    if (path === '/api/v1/secrets' && req.method === 'GET') return send(res, 200, secretsOverview(req));
    if (path === '/api/v1/secrets/changes' && req.method === 'POST') return secretsChange(req, res, JSON.parse(body || '{}'));
    const m = path.match(/^\/api\/v1\/secrets\/changes\/([a-f0-9]+)$/);
    if (m && req.method === 'GET') {
      const s = cx.changes.get(m[1]);
      if (!s) return send(res, 200, {id: m[1], state: 'waiting'});
      if (s.apply) s.apply = {...s.apply, state: 'applied', message: 'Saved (nothing needed a restart)'};
      return send(res, 200, s);
    }
    return send(res, 404, {error: 'not found'});
  }
  // the memory source of a connector (cx-<id>): feeding it (or the schedule, soon after) puts its episodes in
  function memorySources(req, res, path, body) {
    const m = path.match(/^\/api\/v1\/memory\/sources\/(cx-[a-z0-9-]+)(\/feed-now)?$/);
    const c = m && cx.connectors.get(m[1].slice(3));
    if (c) c.asked = (c.asked ?? 0) + 1;
    if (!c || mb().connectorSourceNever || (mb().connectorSourceLate && c.asked <= 3)) return send(res, 404, {error: 'unknown', code: 'unknown'});
    if (m[2]) {
      if (req.method !== 'POST' || !c.memory) return send(res, 409, {error: 'switched off', code: 'conflict'});
      if (!mb().connectorNoEpisodes) setTimeout(() => { c.episodes = 7; }, 60);
      return send(res, 200, {});
    }
    return send(res, 200, {id: m[1], label: c.title, kind: 'other', status: c.memory ? 'ok' : 'off', episodes: c.episodes, memory: {on: c.memory, canFeedNow: c.memory}});
  }
  const memoryImport = () => (mb().importOnByDefault
    ? {state: 'importing', ai: 'api-key', cap: null, sources: [{id: 'telegram', total: 40, done: 12}], episodes: {total: 40, done: 12, left: 28}, estimate: {seconds: null, usd: null}, spent: null, paused_until: null, paused_reason: null, updated: 1}
    : {state: 'waiting', ai: null, cap: null, sources: [], episodes: {total: 0, done: 0, left: 0}, estimate: {seconds: null, usd: null}, spent: null, paused_until: null, paused_reason: null, updated: null});

  const server = http.createServer(async (req, res) => {
    try {
      const u = new URL(req.url, 'http://x');
      const path = u.pathname;
      state.calls.push({method: req.method, path, query: u.search, headers: {...req.headers}});
      applyCors(req, res, {pageOrigin, methods: 'GET, POST', headers: 'X-Setup-Code, Content-Type', fallback: true, mode: mb().cors});
      if (req.method === 'OPTIONS') return send(res, mb().cors === 'none' ? 404 : 204);
      const body = req.method === 'POST' || req.method === 'PUT' ? await readBody(req) : '';

      if (path === '/setup/status' && req.method === 'GET') return status(req, res);
      if (/^\/setup\/(answers|keys|signin|retry)$/.test(path) && req.method === 'POST') return setupPost(req, res, path, body);
      if (path === '/plain/setup/status' && req.method === 'GET') {
        if (mb().plainHttpOk && req.headers['x-setup-code'] === setupCode) return send(res, 200, {steps, done: true});
        return send(res, 404);
      }
      if (path === '/pair' && req.method === 'GET') return landing(res, u.searchParams);
      if (path === '/.well-known/assetlinks.json' && req.method === 'GET') {
        if (mb().noAssetlinks) return send(res, 404);
        return send(res, 200, [{relation: ['delegate_permission/common.handle_all_urls'], target: {namespace: 'android_app', package_name: APP_PACKAGE, sha256_cert_fingerprints: ['00:11:22:33']}}]);
      }
      if (path === '/api/v1/pair' && req.method === 'POST') return pair(res, body);
      if (path === '/api/v1/auth/login' && req.method === 'POST') {
        let b = {};
        try {
          b = JSON.parse(body);
        } catch {
          // falls through to 401
        }
        const owner = getResult().owner;
        const now = Math.floor(Date.now() / 1000);
        const codes = [-30, 0, 30].map((d) => totp(owner.totp_uri, now + d));
        state.logins.push({username: b.username, deviceName: b.deviceName});
        if (b.username !== owner.username || b.password !== owner.password || !codes.includes(String(b.totp))) return send(res, 401, {error: 'Wrong username, password or code'});
        state.totpLastStep = Math.floor(now / 30) + [-1, 0, 1][codes.indexOf(String(b.totp))];
        const token = randomBytes(24).toString('hex');
        state.tokens.set(token, `login-${b.deviceName ?? ''}`);
        return send(res, 200, {token, owner: {name: 'Ada Example'}, bot: {name: 'Suslik'}});
      }
      if (path.startsWith('/api/v1/')) {
        if (!authed(req)) return send(res, 401, {error: 'not signed in'});
        if (path.startsWith('/api/v1/chats')) return chats(req, res, path, u.searchParams, body);
        if (path === '/api/v1/graphs') return send(res, 200, {enabled: graphOn(), views: []});
        if (path === '/api/v1/graphs/health') {
          if (!graphOn()) return send(res, 503, {error: 'graphs are off'});
          const tg = mb().importOnByDefault ? 12 : 0;
          return send(res, 200, {view: 'health', sources: [{id: 'telegram', episodes: tg}, {id: 'assistant', episodes: 3}], warnings: []});
        }
        if (path.startsWith('/api/v1/memory/sources/')) return memorySources(req, res, path, body);
        if (path === '/api/v1/memory-import' && req.method === 'GET') return send(res, 200, memoryImport());
        if (path.startsWith('/api/v1/connect')) return connect(req, res, path, body);
        if (path.startsWith('/api/v1/secrets')) return secrets(req, res, path, body);
        if (path === '/api/v1/inbox') {
          const items = !graphOn() && !mb().noInboxItem
            ? [{id: 'inbox-1', kind: 'setup', title: 'Your knowledge graph is off', dedupeKey: 'setup-graph-off', body: '', priority: 'normal', read: false}]
            : [];
          return send(res, 200, {items, unread: items.length});
        }
      }
      return send(res, 404, {error: 'not found'});
    } catch (e) {
      return send(res, 500, {error: String(e?.message ?? e)});
    }
  });
  url = await listen(server);
  return {url, close: closer(server), state};
}

// Hetzner: the calls the page and the harness make. Created servers are really tracked, so a
// delete shows up in state.deletes and the server then answers 404.
// Calls may carry the real API's `/v1` prefix (the page's own requests do); it is stripped.
// misbehave.putFails: every PUT (the harness labelling a server) answers 500.
export async function startFakeHetzner({markerKey = true, pageOrigin = PAGE_ORIGIN, misbehave = {}} = {}) {
  const state = {
    misbehave: {...misbehave},
    calls: [],
    created: [], // every server ever created (copy at creation time)
    deletes: [], // {kind, id}
    servers: new Map(),
    collections: {ssh_keys: new Map(), firewalls: new Map(), primary_ips: new Map(), volumes: new Map()},
    nextId: 1000,
  };
  const now = () => new Date().toISOString();
  if (markerKey) state.collections.ssh_keys.set(1, {id: 1, name: MARKER_KEY_NAME, labels: {}, created: now(), fingerprint: 'aa:bb', public_key: 'ssh-ed25519 AAAA'});

  const prices = [{location: 'fsn1', price_hourly: {net: '0.0050', gross: '0.0060'}, price_monthly: {net: '3.00', gross: '3.57'}},
    {location: 'nbg1', price_hourly: {net: '0.0050', gross: '0.0060'}, price_monthly: {net: '3.00', gross: '3.57'}},
    {location: 'hel1', price_hourly: {net: '0.0050', gross: '0.0060'}, price_monthly: {net: '3.00', gross: '3.57'}}];
  const cheap = prices.map((p) => ({...p, price_hourly: {net: '0.0030', gross: '0.0036'}}));
  // A monthly price that goes with the hourly one: the page offers only sizes no other beats on memory, vCPUs and
  // monthly price, so a 256 GB type at the 4 GB type's monthly price would be the only one left, and preselected.
  const monthly = (gross) => prices.map((p) => ({...p, price_monthly: {net: (Number(gross) / 1.19).toFixed(2), gross}}));
  const serverTypes = [{id: 22, name: 'cx22', description: 'CX22', cores: 2, memory: 4, disk: 40, architecture: 'x86', deprecated: false, deprecation: null, prices},
    {id: 23, name: 'cx32', description: 'CX32', cores: 4, memory: 8, disk: 80, architecture: 'x86', deprecated: false, deprecation: null, prices: monthly('6.53')},
    // cheaper, but never the reference type: an ARM type, and one announced as deprecated
    {id: 45, name: 'cax11', description: 'CAX11', cores: 2, memory: 4, disk: 40, architecture: 'arm', deprecated: false, deprecation: null, prices: cheap},
    {id: 46, name: 'cx21-old', description: 'old', cores: 2, memory: 4, disk: 40, architecture: 'x86', deprecated: false,
      deprecation: {announced: '2026-01-01T00:00:00Z', unavailable_after: '2026-12-31T00:00:00Z'}, prices: cheap},
    // cheaper and priced at nbg1, but orderable only at fsn1 (its own `locations`): never the VM at nbg1
    {id: 47, name: 'cx-fsn-only', description: 'fsn1 only', cores: 2, memory: 4, disk: 40, architecture: 'x86', deprecated: false, deprecation: null,
      prices: cheap, locations: [{id: 1, name: 'fsn1', deprecation: null}]},
    // for the tests: too small for the product, and far over any sane cap
    {id: 90, name: 'cx-tiny', description: 'tiny', cores: 1, memory: 1, disk: 20, architecture: 'x86', deprecated: false, deprecation: null, prices},
    {id: 91, name: 'cx-huge', description: 'huge', cores: 64, memory: 256, disk: 800, architecture: 'x86', deprecated: false, deprecation: null,
      prices: monthly('3474.80').map((p) => ({...p, price_hourly: {net: '4.0000', gross: '4.7600'}}))}];

  const locations = [{id: 1, name: 'fsn1', description: 'Falkenstein DC Park 1', country: 'DE', city: 'Falkenstein'},
    {id: 2, name: 'nbg1', description: 'Nuremberg DC Park 1', country: 'DE', city: 'Nuremberg'},
    {id: 3, name: 'hel1', description: 'Helsinki DC Park 1', country: 'FI', city: 'Helsinki'}];
  const err = (res, status, code, message) => send(res, status, {error: {code, message}});
  const page = (items, key, query) => {
    const per = Number(query.get('per_page') ?? 25);
    const p = Number(query.get('page') ?? 1);
    const slice = items.slice((p - 1) * per, p * per);
    const next = p * per < items.length ? p + 1 : null;
    return {[key]: slice, meta: {pagination: {page: p, per_page: per, previous_page: p > 1 ? p - 1 : null, next_page: next, last_page: Math.max(1, Math.ceil(items.length / per)), total_entries: items.length}}};
  };
  const matchLabels = (labels, selector) => selector.split(',').every((term) => {
    const [k, v] = term.split('=');
    return v === undefined ? k in labels : labels[k] === v;
  });
  const publicServer = (s) => structuredClone(s);

  const server = http.createServer(async (req, res) => {
    try {
      const u = new URL(req.url, 'http://x');
      const path = u.pathname.replace(/^\/v1(?=\/)/, '');
      applyCors(req, res, {pageOrigin, methods: 'GET, POST, PUT, DELETE', headers: 'Authorization, Content-Type', fallback: false, mode: state.misbehave.cors});
      if (req.method === 'OPTIONS') return send(res, state.misbehave.cors === 'none' ? 404 : 204);
      const raw = req.method === 'POST' || req.method === 'PUT' ? await readBody(req) : '';
      let body;
      try {
        body = raw ? JSON.parse(raw) : undefined;
      } catch {
        return err(res, 400, 'invalid_input', 'bad JSON');
      }
      state.calls.push({method: req.method, path, query: u.search, auth: req.headers.authorization ?? null, body});
      if (!/^Bearer \S+/.test(req.headers.authorization ?? '')) return err(res, 401, 'unauthorized', 'no token');

      if (path === '/server_types' && req.method === 'GET') return send(res, 200, page(serverTypes, 'server_types', u.searchParams));
      if (path === '/locations' && req.method === 'GET') return send(res, 200, page(locations, 'locations', u.searchParams));
      if (path === '/pricing' && req.method === 'GET') {
        return send(res, 200, {pricing: {currency: 'EUR', vat_rate: '19.00', primary_ips: [{type: 'ipv4', prices: [{location: 'fsn1', price_hourly: {net: '0.0010', gross: '0.0012'}}, {location: 'nbg1', price_hourly: {net: '0.0010', gross: '0.0012'}}, {location: 'hel1', price_hourly: {net: '0.0010', gross: '0.0012'}}]}]}});
      }

      if (path === '/servers' && req.method === 'POST') {
        if (!body?.name || !body.server_type || !body.image) return err(res, 422, 'invalid_input', 'name, server_type and image are required');
        if ([...state.servers.values()].some((s) => s.name === body.name)) return err(res, 409, 'uniqueness_error', 'server name is already used');
        const id = state.nextId++;
        const ip = `203.0.113.${(id % 250) + 1}`;
        const s = {id, name: body.name, status: 'running', created: now(), labels: body.labels ?? {}, image: {name: body.image}, server_type: {name: body.server_type},
          datacenter: {location: {name: body.location ?? 'fsn1'}}, public_net: {ipv4: {ip}, ipv6: {ip: '2001:db8::/64'}}, user_data: body.user_data};
        state.servers.set(id, s);
        state.created.push(publicServer(s));
        const {user_data, ...shown} = s;
        return send(res, 201, {server: shown, action: {id: id + 1, status: 'running'}, root_password: null});
      }
      if (path === '/servers' && req.method === 'GET') {
        let list = [...state.servers.values()].map(({user_data, ...s}) => s);
        if (u.searchParams.has('name')) list = list.filter((s) => s.name === u.searchParams.get('name'));
        if (u.searchParams.has('label_selector')) list = list.filter((s) => matchLabels(s.labels, u.searchParams.get('label_selector')));
        return send(res, 200, page(list, 'servers', u.searchParams));
      }
      if (path === '/ssh_keys' && req.method === 'POST') {
        if (!body?.name || !body.public_key) return err(res, 422, 'invalid_input', 'name and public_key are required');
        const id = state.nextId++;
        const k = {id, name: body.name, labels: body.labels ?? {}, created: now(), fingerprint: 'aa:bb', public_key: body.public_key};
        state.collections.ssh_keys.set(id, k);
        return send(res, 201, {ssh_key: k});
      }
      const one = path.match(/^\/(servers|ssh_keys|firewalls|primary_ips|volumes)\/(\d+)$/);
      if (one) {
        const [, kind, idText] = one;
        const id = Number(idText);
        const coll = kind === 'servers' ? state.servers : state.collections[kind];
        const item = coll.get(id);
        if (!item) return err(res, 404, 'not_found', `${kind} not found`);
        const singular = {servers: 'server', ssh_keys: 'ssh_key', firewalls: 'firewall', primary_ips: 'primary_ip', volumes: 'volume'}[kind];
        if (req.method === 'GET') {
          const {user_data, ...shown} = item;
          return send(res, 200, {[singular]: shown});
        }
        if (req.method === 'PUT') {
          if (state.misbehave.putFails) return err(res, 500, 'server_error', 'labels could not be set');
          if (body?.labels) item.labels = body.labels;
          if (body?.name) item.name = body.name;
          const {user_data, ...shown} = item;
          return send(res, 200, {[singular]: shown});
        }
        if (req.method === 'DELETE') {
          coll.delete(id);
          state.deletes.push({kind, id});
          return send(res, 200, kind === 'servers' ? {action: {id: id + 1, status: 'running', command: 'delete_server'}} : {});
        }
      }
      const coll = path.match(/^\/(ssh_keys|firewalls|primary_ips|volumes)$/);
      if (coll && req.method === 'GET') {
        let list = [...state.collections[coll[1]].values()];
        if (u.searchParams.has('name')) list = list.filter((x) => x.name === u.searchParams.get('name'));
        return send(res, 200, page(list, coll[1], u.searchParams));
      }
      return err(res, 404, 'not_found', `no route ${req.method} ${path}`);
    } catch (e) {
      return err(res, 500, 'server_error', String(e?.message ?? e));
    }
  });
  const url = await listen(server);
  return {url, close: closer(server), state};
}
