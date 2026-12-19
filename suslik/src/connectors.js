// SPDX-License-Identifier: AGPL-3.0-only

// Connectors the framework runs (connectors/, scripts/connectors_registry.py): propose, look at, reject, sign in, turn
// off, and the assistant's own way in. This server checks who asks and what a definition says (connector-def.js, the
// engine's own rules, so a fast refusal lists the reasons), then carries the request to the stack's connector, which
// alone writes files and starts containers. Contract: docs/API.md "Connectors".
//
// Who may do what:
//   - the owner's signed-in devices: look, propose their own, reject, sign in, turn off, switch memory, paste a token;
//   - approve, turn on and delete are signed changes (secrets.js OPS: connector.approve, connector.on, connector.delete),
//     never a route here, so no session alone can make a connector run;
//   - the assistant (bot-only listener): propose, read a proposal's state, list ids and titles. It has no route to
//     approve, turn on or delete, and never sees a secret or what a connector fetched.
// A pasted token goes through once to the connector's vault: not logged, kept or answered back.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { ConnectError, MORE_ID, PROPOSAL_ID, shapeAddonSheet, shapeConnector, shapeSummary, text } from './connect.js';
import { ADDON_SAMPLE_RE, InvalidDefinition, loadDefinition } from './connector-def.js';
import { messagePage } from './pair-page.js';
import { Limiter } from './secrets.js';

const DEFINITION_MAX = 64 * 1024;       // the connector service's own limits (connectors_registry.py)
const TRANSFORM_MAX = 16 * 1024;
const FILES_MAX = 320 * 1024;           // an add-on's files together: addon.py and its tests (32 KB each), its samples (256 KB)
// addon.py, its tests, and a sample of each input the schema has (the connector service's own list, scripts/addons.py)
const isFileName = (k) => k === 'addon.py' || k === 'addon_test.py' || (k.startsWith('samples/') && ADDON_SAMPLE_RE.test(k.slice(8)));
export const PROPOSAL_BODY = 512 * 1024;
const TOKEN_MAX = 4096;
const SLOW_MS = 120_000;                // the connector checks a new definition from both sides
const KEEP_RECORDS = 100;
const PUBLIC_LIMIT = [30, 60_000];      // the public callback: per address, per minute
const ASSISTANT_LIMIT = [10, 3_600_000]; // the assistant's proposals: per hour (the owner has 5 open at most anyway)

/** The connector service's refusal for a definition this server will not even send: 422 with the reasons. */
function invalid (reasons) {
  const list = reasons.slice(0, 12).map((r) => text(r, 300));
  return new ConnectError(422, 'invalid', `The definition is not accepted: ${list.slice(0, 3).join(' ')}`, { reasons: list });
}

/**
 * Body of a proposal -> { text, transform, defn }. `definition` is the connector.json text, or the object (it is then
 * written out here); `transform` is the script's text or absent.
 */
export function checkProposal (body) {
  const b = body && typeof body === 'object' && !Array.isArray(body) ? body : {};
  let textDef = b.definition;
  if (textDef && typeof textDef === 'object' && !Array.isArray(textDef)) textDef = JSON.stringify(textDef);
  if (typeof textDef !== 'string' || !textDef.trim()) throw new ConnectError(400, 'bad_request', 'The connector\'s definition is missing');
  if (Buffer.byteLength(textDef) > DEFINITION_MAX) throw new ConnectError(413, 'too_large', `The definition is over ${DEFINITION_MAX / 1024} KB.`);
  const transform = b.transform === undefined || b.transform === null || b.transform === '' ? null : b.transform;
  if (transform !== null && typeof transform !== 'string') throw new ConnectError(400, 'bad_request', 'transform is the script\'s text');
  if (transform !== null && Buffer.byteLength(transform) > TRANSFORM_MAX) throw new ConnectError(413, 'too_large', `The script is over ${TRANSFORM_MAX / 1024} KB.`);
  // an add-on's own files (docs/modules/connectors.md "Add-ons"): names and sizes here, everything else by the connector
  let files = null;
  if (b.files !== undefined && b.files !== null) {
    if (typeof b.files !== 'object' || Array.isArray(b.files)) throw new ConnectError(400, 'bad_request', 'files is an object of file names and their text');
    let size = 0;
    for (const [k, v] of Object.entries(b.files)) {
      if (!isFileName(k) || typeof v !== 'string') throw new ConnectError(400, 'bad_request', `${text(k, 60)} is not a file an add-on has`);
      size += Buffer.byteLength(v);
    }
    if (size > FILES_MAX) throw new ConnectError(413, 'too_large', `The add-on's files are over ${FILES_MAX / 1024} KB together.`);
    if (Object.keys(b.files).length) files = b.files;
  }
  let defn;
  try {
    defn = loadDefinition(textDef, { custom: true });
  } catch (e) {
    if (!(e instanceof InvalidDefinition)) throw e;
    throw invalid(e.reasons);
  }
  const reasons = [];
  if (defn.transform && !transform) reasons.push('transform is true, but no script came with the definition.');
  if (transform && !defn.transform) reasons.push('A script came with the definition, which does not say transform: true.');
  if (files && !defn.addon) reasons.push('Only an add-on comes with files.');
  if (reasons.length) throw invalid(reasons);
  return { text: textDef, transform, defn, files };
}

const CLOSE = 'You can close this page and go back to Suslik.';

export class Connectors {
  constructor ({ client, callback = '', dataDir = '', now = () => Date.now(), log = () => {}, notify = null }) {
    this.client = client;
    this.callback = callback;                   // oauthCallback(): where a provider sends the browser back to; '' = none
    this.file = dataDir ? path.join(dataDir, 'connector-proposals.json') : '';
    this.now = now;
    this.log = log;
    this.notify = notify;
    this.limiter = new Limiter(now);
    this.memory = [];                           // what was proposed or rejected, when there is no file
  }

  get enabled () { return !!this.client?.enabled; }

  // -- what this server remembers of proposals: the connector and the digest, so that "approved" can be told from
  //    "expired" once the connector service has forgotten the proposal. Ids and digests only.
  records () {
    if (!this.file) return this.memory;
    try { return JSON.parse(fs.readFileSync(this.file, 'utf8')); } catch { return []; }
  }

  save (list) {
    const keep = list.slice(-KEEP_RECORDS);
    if (!this.file) { this.memory = keep; return; }
    try {
      fs.writeFileSync(`${this.file}.tmp`, JSON.stringify(keep), { mode: 0o600 });
      fs.renameSync(`${this.file}.tmp`, this.file);
    } catch (e) {
      this.log(`connectors: could not keep proposal records: ${e.code || e.message}`);
    }
  }

  remember (rec) {
    this.save([...this.records().filter((r) => r.id !== rec.id), rec]);
  }

  static pid (id) {
    if (!PROPOSAL_ID.test(String(id))) throw new ConnectError(404, 'unknown', 'This proposal was approved, rejected or has expired.');
    return String(id);
  }

  static cid (id) {
    if (!MORE_ID.test(String(id))) throw new ConnectError(404, 'unknown', 'No such connector');
    return String(id);
  }

  /** Validate and keep a proposal; { id, digest }. `by`: "assistant" or "owner". */
  async propose (body, by) {
    const { text: definition, transform, defn, files } = checkProposal(body);
    if (by === 'assistant') {
      const [n, w] = ASSISTANT_LIMIT;
      const wait = this.limiter.take('propose:assistant', n, w);
      if (wait) throw new ConnectError(429, 'rate_limited', 'Too many proposals this hour; ask the owner before sending more', { retryAfterSec: Math.ceil(wait / 1000) });
    }
    const r = await this.client.call('POST', '/v1/connectors/proposals', { definition, transform, by, ...(files ? { files } : {}) }, { timeoutMs: SLOW_MS });
    if (!PROPOSAL_ID.test(String(r.id)) || !/^[a-f0-9]{64}$/.test(String(r.digest))) throw new ConnectError(502, 'connector_error', 'The connector gave no usable answer');
    this.remember({ id: r.id, connector: defn.id, digest: r.digest, at: Math.floor(this.now() / 1000), by });
    this.log(`connectors: proposal ${r.id} from ${by}`);
    return { id: String(r.id), digest: String(r.digest), title: text(defn.title, 80), connector: defn.id, addon: !!defn.addon };
  }

  /** The approval sheet's detail: the summary is the connector service's, built from the definition. */
  async proposal (id) {
    const r = await this.client.call('GET', `/v1/connectors/proposals/${Connectors.pid(id)}`);
    return {
      id: String(r.id), digest: String(r.digest), title: text(r.title, 80), summary: shapeSummary(r.summary),
      definition: r.definition ?? null, transform: typeof r.transform === 'string' ? r.transform : null,
      ...(r.addon ? { addon: shapeAddonSheet(r.addon) } : {}),
    };
  }

  /** The add-ons' messages waiting on the connector service, handed over once: each becomes an Inbox item of its own. */
  async addonMessages () {
    const r = await this.client.call('POST', '/v1/connectors/addon-messages', {});
    return (Array.isArray(r.messages) ? r.messages : []).filter((m) => m && MORE_ID.test(String(m.id)) && typeof m.body === 'string')
      .map((m) => ({ id: String(m.id), title: text(m.title, 60), body: text(m.body, 4000), at: Number(m.at) || 0, notice: m.notice === true }));
  }

  /**
   * Every minute: each add-on message as an Inbox item "From your add-on <title>" (never into a chat the assistant reads).
   * A notice is Suslik's own word about the add-on (it paused it, and why): "Your add-on <title>", a little louder.
   */
  async deliverAddonMessages () {
    if (!this.enabled || !this.notify) return 0;
    const got = await this.addonMessages();
    for (const m of got) {
      await this.notify(1, {
        title: m.notice ? `Your add-on ${m.title}` : `From your add-on ${m.title}`, body: m.body, kind: 'addon', priority: m.notice ? 'high' : 'normal',
        target: 'suslik://settings/connections', dedupeKey: `addon-message:${m.id}:${m.at}:${crypto.createHash('sha256').update(m.body).digest('hex').slice(0, 12)}`,
      }).catch((e) => this.log(`connectors: an add-on message could not be shown: ${e.message}`));
    }
    return got.length;
  }

  /**
   * Pause one of his add-ons (the assistant's "stop it", when he says so in chat). Off only takes power away, so it
   * needs no signature; turning it on again is his signed tap in Settings ▸ Connections ▸ Your add-ons. Only his own
   * add-ons (my-…), never a catalog connector.
   */
  async pause (id) {
    const cid = Connectors.cid(id);
    if (!cid.startsWith('my-')) throw new ConnectError(400, 'bad_request', 'Only his own add-ons are paused here; he pauses a connector in the app.');
    const row = await this.client.call('PUT', `/v1/connectors/${cid}`, { on: false });
    this.log(`connectors: ${cid} paused by the assistant`);
    return { ok: true, id: cid, on: row?.on === true };
  }

  async reject (id) {
    const pid = Connectors.pid(id);
    await this.client.call('DELETE', `/v1/connectors/proposals/${pid}`);
    const rec = this.records().find((r) => r.id === pid);
    this.remember({ ...(rec || { id: pid }), rejected: true });
    this.log(`connectors: proposal ${pid} rejected`);
    return { ok: true };
  }

  /** waiting | approved | rejected | expired (the connector service forgets a proposal once it is decided or old). */
  async proposalState (id) {
    const pid = Connectors.pid(id);
    try {
      const r = await this.client.call('GET', `/v1/connectors/proposals/${pid}`);
      const proof = r?.addon?.proof;
      if (proof && typeof proof === 'object') {
        // the assistant's own tests and trial: whether they passed and, if not, the first failure, so it can fix it
        const t = proof.tests || {};
        const d = proof.dryRun || {};
        const state = proof.state === 'passed' ? 'waiting' : proof.state === 'failed' ? 'failed' : 'checking';
        return { id: pid, state, ...(state === 'failed' ? { why: text(t.failure || d.why || 'The trial on the samples failed.', 400) } : {}),
          tests: { passed: Number(t.passed) || 0, failed: Number(t.failed) || 0 } };
      }
      return { id: pid, state: 'waiting' };
    } catch (e) {
      if (!(e instanceof ConnectError) || e.status !== 404) throw e;
    }
    const rec = this.records().find((r) => r.id === pid);
    if (rec?.rejected) return { id: pid, state: 'rejected' };
    if (rec) {
      const installed = (await this.entries()).find((c) => c.id === rec.connector);
      if (installed?.digest === rec.digest) return { id: pid, state: 'approved' };
    }
    return { id: pid, state: 'expired' };
  }

  async entries () {
    const st = await this.client.call('GET', '/v1/state');
    return (Array.isArray(st.more?.connectors) ? st.more.connectors : []).map(shapeConnector).filter(Boolean);
  }

  /** What the assistant may know: ids, titles, on or off, the last run. Never a secret, a summary or what was fetched. */
  async brief () {
    return (await this.entries()).filter((c) => c.on !== undefined)
      .map((c) => ({ id: c.id, title: c.title, on: c.on === true, lastRun: c.lastRun ?? null }));
  }

  async one (id) {
    const c = (await this.entries()).find((x) => x.id === id);
    if (!c) throw new ConnectError(404, 'unknown', 'No such connector');
    return c;
  }

  /** The address to open in the browser; the provider sends the browser back to this server's callback. */
  async oauth (id, device) {
    const cid = Connectors.cid(id);
    if (!this.callback) throw new ConnectError(400, 'no_callback', 'This server has no public https address a sign-in could come back to');
    const r = await this.client.call('POST', `/v1/connectors/${cid}/oauth`, { device: String(device), redirect: this.callback });
    if (!/^https:\/\/[^\s]+$/.test(String(r.url))) throw new ConnectError(502, 'connector_error', 'The connector gave no usable answer');
    return { url: String(r.url).slice(0, 8192) };
  }

  /** Unsigned: only what takes power away (off) or switches what is remembered (memory). On is a signed change. */
  async set (id, body) {
    const cid = Connectors.cid(id);
    const b = body && typeof body === 'object' && !Array.isArray(body) ? body : {};
    if (b.on === true) throw new ConnectError(400, 'signed_required', 'Turning a connector on is a signed change: confirm it on this device (connector.on)');
    if (b.on === false && b.memory === undefined) {
      await this.client.call('PUT', `/v1/connectors/${cid}`, { on: false });
    } else if (typeof b.memory === 'boolean' && b.on === undefined) {
      await this.client.call('PUT', `/v1/connectors/${cid}`, { memory: b.memory, by: 'app' });
    } else {
      throw new ConnectError(400, 'bad_request', 'Say what to change: turn it off, or memory on or off');
    }
    this.log(`connectors: ${cid} ${b.on === false ? 'off' : `memory ${b.memory ? 'on' : 'off'}`}`);
    return this.one(cid);
  }

  /** A pasted token (Oura's personal token): checked against the definition's own pattern, then sealed by the connector. */
  async token (id, body) {
    const cid = Connectors.cid(id);
    const t = body?.token;
    if (typeof t !== 'string' || !t || t.length > TOKEN_MAX) throw new ConnectError(400, 'bad_request', 'token is the text to paste');
    const entry = await this.one(cid);
    const field = entry.auth?.find((a) => a.kind === 'token')?.field;
    if (!field) throw new ConnectError(400, 'bad_request', `${entry.title} does not take a token`);
    if (/[\r\n\s]/.test(t)) throw new ConnectError(400, 'bad_value', `${field.label}: one line, no spaces`);
    let ok = true;
    if (field.pattern) {
      try { ok = new RegExp(field.pattern).test(t); } catch { ok = true; }     // the definition's pattern was checked at proposal
    }
    if (!ok) throw new ConnectError(400, 'bad_value', `${field.label}: ${field.hint || 'that is not in the form it has'}`);
    await this.client.call('POST', `/v1/connectors/${cid}/token`, { token: t });
    this.log(`connectors: ${cid} token sealed`);
    return this.one(cid);
  }

  /** The provider's answer, in the browser that signed in (no session: the sign-in's `state` is the proof). */
  async answer (q) {
    const query = q && typeof q === 'object' ? q : {};
    const state = typeof query.state === 'string' ? query.state : '';
    if (!/^[A-Za-z0-9_-]{16,128}$/.test(state)) return 'bad';
    if (typeof query.code !== 'string' || !query.code || query.code.length > 2048) return typeof query.error === 'string' ? 'error' : 'bad';
    try {
      const r = await this.client.call('POST', '/v1/connectors/oauth/finish', { state, code: query.code }, { timeoutMs: SLOW_MS });
      const id = String(r.id || '');
      if (this.notify && MORE_ID.test(id)) {
        await this.notify(1, { title: `${id} connected`, body: `${id} is signed in and starts its first run (Settings ▸ Connections).`, kind: 'security', priority: 'normal', dedupeKey: `connectors:oauth:${id}:${Math.floor(this.now() / 60_000)}` })
          .catch(() => {});
      }
      return 'ok';
    } catch (e) {
      if (!(e instanceof ConnectError)) throw e;
      return e.code === 'oauth' ? 'old' : 'error';
    }
  }
}

/** /api/v1/connect/… of the connector framework, for the owner's signed-in devices. */
export function registerConnectors (api, connectors) {
  const run = (fn) => async (req, reply) => {
    reply.header('cache-control', 'no-store');
    try {
      if (!connectors?.enabled) throw new ConnectError(501, 'not_enabled', 'Connections are not set up on this server');
      if (req.device.user_id !== 1) throw new ConnectError(403, 'owner_only', 'Only the owner can connect accounts');
      return await fn(req, reply);
    } catch (e) {
      if (!(e instanceof ConnectError)) throw e;
      return reply.code(e.status).send({ error: e.message, code: e.code, ...e.extra });
    }
  };
  api.post('/api/v1/connect/more/:id/oauth', run((req) => connectors.oauth(req.params.id, req.device.id)));
  api.put('/api/v1/connect/more/:id', { bodyLimit: 4 * 1024 }, run((req) => connectors.set(req.params.id, req.body)));
  api.post('/api/v1/connect/more/:id/token', { bodyLimit: 16 * 1024 }, run((req) => connectors.token(req.params.id, req.body)));
  api.get('/api/v1/connect/proposals/:id', run((req) => connectors.proposal(req.params.id)));
  api.post('/api/v1/connect/proposals', { bodyLimit: PROPOSAL_BODY }, run(async (req) => {
    const { id, digest, title } = await connectors.propose(req.body, 'owner');
    return { id, digest, title };
  }));
  api.delete('/api/v1/connect/proposals/:id', run((req) => connectors.reject(req.params.id)));
}

/** A provider's answer to a connector's sign-in: public, a tiny page, never a stack trace. */
export function registerConnectorCallback (app, connectors) {
  app.get('/api/v1/connect/oauth/callback', async (req, reply) => {
    let outcome = 'error';
    if (connectors?.enabled) {
      const [n, w] = PUBLIC_LIMIT;
      if (connectors.limiter.take(`oauth:${req.ip}`, n, w)) {
        reply.header('retry-after', '60');
        outcome = 'limited';
      } else {
        try { outcome = await connectors.answer(req.query); } catch { outcome = 'error'; }
      }
    }
    const ok = outcome === 'ok';
    const code = ok ? 200 : outcome === 'limited' ? 429 : 400;
    const heading = ok ? 'Connected' : 'Nothing was connected';
    const body = ok ? CLOSE : `${CLOSE} Start the sign-in again there; it says what to fix.`;
    const { html, styleHash } = messagePage({ title: heading, heading, text: body, button: { label: 'Back to Suslik', href: 'suslik://settings/connections' } });
    return reply
      .code(code)
      .header('Content-Security-Policy', `default-src 'none'; style-src 'sha256-${styleHash}'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'`)
      .header('Referrer-Policy', 'no-referrer')
      .header('Cache-Control', 'no-store')
      .header('X-Content-Type-Options', 'nosniff')
      .type('text/html; charset=utf-8')
      .send(html);
  });
}

/**
 * The assistant's three routes on the bot-only listener (same bearer as /internal/notify). There is no approve, turn-on
 * or delete here, and nothing it can read holds a secret. `post` makes the Inbox item (server.js botNotify).
 */
export function registerBotConnectors (app, connectors, post) {
  const gate = async (fn) => {
    if (!connectors?.enabled) throw new ConnectError(501, 'not_enabled', 'Connectors are not set up on this server');
    return fn();
  };
  app.post('/internal/connectors/proposals', { bodyLimit: PROPOSAL_BODY }, (req) => gate(async () => {
    const { id, title, addon } = await connectors.propose(req.body, 'assistant');
    const note = typeof req.body?.note === 'string' ? text(req.body.note, 300) : '';
    // the Inbox text is this server's own words plus the title; the assistant's note is shown as a note, never as the summary
    const what = addon
      ? 'The assistant made an add-on for you. Open it to see exactly what it reads, what it writes where, when it runs, what it can reach, and how its trial went.'
      : 'The assistant proposed a connector. Open it to see exactly what it would fetch, from where, and what it would need from you.';
    try {
      await post({
        title: `Approve the ${title} ${addon ? 'add-on' : 'connector'}?`, kind: 'security', priority: 'normal',
        body: `${what}${note ? `\n\nThe assistant says: ${note}` : ''}`,
        target: `suslik://connector-proposal/${id}`, dedupeKey: `connector-proposal:${id}`,
      });
    } catch (e) {
      // no Inbox item means the owner would never see it: take the proposal back rather than leave it waiting unseen
      await connectors.reject(id).catch(() => {});
      throw e;
    }
    return { id, state: addon ? 'checking' : 'waiting' };
  }));
  app.get('/internal/connectors/proposals/:id', (req) => gate(() => connectors.proposalState(req.params.id)));
  app.post('/internal/connectors/google-mcp', { bodyLimit: 4096 }, (req) => gate(async () => {
    if (connectors.limiter.take('google-mcp', 6, 60000)) throw new ConnectError(429, 'limited', 'Try again in one minute');
    const { server } = await connectors.client.call('POST', '/v1/connectors/google-mcp', req.body, { timeoutMs: SLOW_MS });
    return { server };
  }));
  app.get('/internal/connectors', (req) => gate(() => connectors.brief()));
  // "stop forwarding …": the assistant pauses one of his add-ons at his word (never turns one on: that is his signed tap)
  app.post('/internal/connectors/:id/pause', (req) => gate(() => connectors.pause(req.params.id)));
}

// OpenClaw always resolves this path against gateway.publicOrigin, even on a subpath install.
// It owns the state, PKCE verifier and requester binding. Only pass the callback parameters.
export function registerMcpCallback (app, gateway, request = fetch) {
  if (!gateway) return;
  const limiter = new Limiter(Date.now);
  app.get('/oauth/mcp/callback', async (req, reply) => {
    reply.header('Cache-Control', 'no-store').header('Referrer-Policy', 'no-referrer')
      .header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'")
      .type('text/plain; charset=utf-8');
    if (limiter.take('mcp:' + req.ip, ...PUBLIC_LIMIT)) return reply.code(429).send('Try again in one minute.');
    const { state, code, error } = req.query;
    if (req.method === 'GET' && !error && typeof state === 'string' && state && typeof code === 'string' && code &&
        Buffer.byteLength(req.url) <= 8192) {
      try {
        const url = new URL('/oauth/mcp/callback', gateway);
        if (!['ws:', 'wss:'].includes(url.protocol)) throw new Error('Invalid gateway');
        url.protocol = url.protocol === 'ws:' ? 'http:' : 'https:';
        url.search = new URLSearchParams({ state, code });
        const res = await request(url, { redirect: 'error', signal: AbortSignal.timeout(20000) });
        await res.body?.cancel();
        if (res.status === 200) return 'Account connected. Return to the chat.';
      } catch { /* No upstream error text or callback URL in logs or in the browser. */ }
    }
    return reply.code(400).send('Sign-in incomplete. Ask for a new link in the chat.');
  });
}
