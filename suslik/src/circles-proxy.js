// SPDX-License-Identifier: AGPL-3.0-only

// Circles (phases 2 to 4): the owner's routes for asks, approval, circles, askers and connected Susliks, passed to desk-core
// (frontdesk/core_routes.py) literally: /api/v1/<route> → <SUSLIK_DESK_URL>/v1/<route>, request and response bodies
// unchanged (docs/API.md "Circles: asks, approval, circles, askers"; the circles design, jagajaga/suslik#94, §8.1,
// §14.1), but for one field: GET /api/v1/asks's `first_asks[].suggested`, which only this gateway can fill (it reaches
// graph-tools; desk-core never does), and only as a suggestion the owner signs or not (suggestCircles). Owner only, behind the device token (requireDevice on the `api` scope): the assistant holds the bot-listener
// secret, not a device token, so it cannot reach any of these. The gateway holds no release store and can approve
// nothing: every write that matters is an owner signature desk-core and the senders check themselves.
//
// The genesis (§8.2) goes to suslik-connect's `circles` login (/v1/logins/circles), never to desk-core: desk-core
// cannot write anchor/. An installation without suslik-connect (an experimental one) has circles-setup for it, which
// runs only while a set-up is open in the terminal, and circles-enrol at the same address for the app path
// (frontdesk/circles_setup.py).
//
// The gateway also long-polls desk-core's /v1/events: a new digest, an urgent ask, a device to confirm or a
// security item becomes an inbox item of kind `asks` (no question text; its own limit; target
// suslik://asks), pushed as `asks`.

import fs from 'node:fs';

/** Every route: [method, gateway path, desk-core path, body limit]. Literal, so scripts/features.py reads them. */
export const CIRCLES_ROUTES = [
  ['get', '/api/v1/circles/state'],
  ['get', '/api/v1/approvers'],
  ['post', '/api/v1/approvers', 128 * 1024],                      // the audit keys, wrapped for the devices
  ['delete', '/api/v1/approvers/:key', 128 * 1024],
  ['get', '/api/v1/approvers/audit-keys'],
  ['get', '/api/v1/approvers/recovery'],
  ['post', '/api/v1/approvers/recovery/rotate', 256 * 1024],
  ['post', '/api/v1/approvers/recovery/cancel', 128 * 1024],
  ['get', '/api/v1/approvers/pending'],
  ['post', '/api/v1/approvers/pending'],
  ['get', '/api/v1/approvers/pending/pins'],
  ['post', '/api/v1/approvers/pending/pins'],
  ['get', '/api/v1/circles/components/pending'],
  ['get', '/api/v1/asks'],
  ['get', '/api/v1/asks/digest'],
  ['post', '/api/v1/asks/decisions', 512 * 1024],
  ['post', '/api/v1/asks/dismiss'],
  ['post', '/api/v1/asks/:id/undo'],
  ['post', '/api/v1/asks/:id/release-hold'],
  ['post', '/api/v1/asks/:id/check'],
  ['get', '/api/v1/asks/:id/check'],
  ['post', '/api/v1/circles/people/:id/preview'],
  ['get', '/api/v1/trust-circles'],                               // with `parts_count` (withPartsCount, below)
  // a Save signs the circle's policy.set3 with its lists of facts (content rows of up to 256 KiB each)
  ['post', '/api/v1/trust-circles', 1024 * 1024],
  ['patch', '/api/v1/trust-circles/:id', 1024 * 1024],
  ['delete', '/api/v1/trust-circles/:id'],
  ['put', '/api/v1/trust-circles/:id/members'],
  ['put', '/api/v1/trust-circles/:id/policy', 1024 * 1024],
  ['get', '/api/v1/trust-circles/:id/auto'],
  ['put', '/api/v1/trust-circles/:id/auto'],
  // proposed circles, one per job, hobby and family group (GET: with the people each part's facts name, below)
  ['get', '/api/v1/trust-circles/proposals'],
  ['post', '/api/v1/trust-circles/proposals/:id/accept'],
  ['post', '/api/v1/trust-circles/proposals/:id/rename'],
  ['post', '/api/v1/trust-circles/proposals/:id/delete'],
  ['post', '/api/v1/circles/people'],
  ['post', '/api/v1/circles/people/:id/place'],
  ['get', '/api/v1/askers'],
  ['post', '/api/v1/askers/invites'],
  ['post', '/api/v1/askers/:id/nonce'],
  ['post', '/api/v1/askers/:id/confirm'],
  ['delete', '/api/v1/askers/:id'],
  ['post', '/api/v1/askers/reinvite-all', 256 * 1024],
  ['get', '/api/v1/circles/people/:id/asks'],
  ['get', '/api/v1/circles-settings'],
  ['post', '/api/v1/circles/changes', 256 * 1024],
  ['get', '/api/v1/logs'],
  // Phase 4, Suslik to Suslik: desk-core's peers module (frontdesk/peers.py), which talks to federation
  ['post', '/api/v1/peers/invites'],
  ['post', '/api/v1/peers/accept'],
  ['get', '/api/v1/peers'],
  ['get', '/api/v1/peers/cards'],
  ['post', '/api/v1/peers/cards/:id/dismiss'],
  ['post', '/api/v1/peers/rejoin'],
  ['post', '/api/v1/peers/rejoin/accept'],
  ['post', '/api/v1/peers/revocation'],
  ['get', '/api/v1/peers/:fp/safety'],
  ['post', '/api/v1/peers/:fp/verify'],
  ['post', '/api/v1/peers/:fp/bind'],
  ['post', '/api/v1/peers/:fp/asks'],
  ['delete', '/api/v1/peers/:fp'],
  ['get', '/api/v1/asks/outgoing'],
];

const PASS_HEADERS = ['x-approver-key'];
/** What an app gets while desk-core does not answer this gateway: never an empty list, which would read as no asks. */
const DESK_DOWN = { error: 'The front desk is not reachable', code: 'desk_down' };
const SEGMENT = /^[A-Za-z0-9_.:-]{1,80}$/;

export class CirclesDesk {
  /** url: desk-core's listener on `desk` (empty: circles is off, every route answers 404). */
  constructor ({ url = '', bearerFile = '', connect = null, setup = null, fetchImpl = globalThis.fetch, log = () => {} } = {}) {
    this.url = url.replace(/\/+$/, '');
    this.bearerFile = bearerFile;
    this.connect = connect;
    this.setup = setup;
    this.fetch = fetchImpl;
    this.log = log;
  }

  get enabled () { return Boolean(this.url); }

  bearer () {
    return fs.readFileSync(this.bearerFile, 'utf8').trim();
  }

  /** One call to desk-core: status and JSON body passed through. */
  async call (method, path, { body = null, headers = {}, query = '', timeoutMs = 30_000 } = {}) {
    const h = { authorization: `Bearer ${this.bearer()}`, ...headers };
    if (body != null) h['content-type'] = 'application/json';
    const r = await this.fetch(`${this.url}${path}${query}`, {
      method: method.toUpperCase(), headers: h, body: body == null ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(timeoutMs),
    });
    let out = {};
    try { out = await r.json(); } catch { out = {}; }
    return { status: r.status, body: out };
  }
}

/** The desk-core path for a gateway path, with its :params filled in from the request. */
export function deskPath (route, params) {
  return route.replace(/^\/api\/v1\//, '/v1/').replace(/:([a-z]+)/g, (_, k) => {
    const v = String(params[k] ?? '');
    if (!SEGMENT.test(v)) throw Object.assign(new Error('bad path'), { statusCode: 400 });
    return encodeURIComponent(v);
  });
}

function queryOf (req) {
  const i = req.url.indexOf('?');
  return i >= 0 ? req.url.slice(i) : '';
}

/**
 * "Put Nina in Friends and family?" (GET /api/v1/asks `first_asks`): each first-time asker's `suggested` circle, from
 * how often the owner writes to them (graph-tools /circles/contact, through `contact`; desk-core never reads his
 * messages). Only a circle desk-core names in `registry_circles` (one of his circles named as the ready-made one), and
 * only with its reason's words: any doubt leaves `suggested` null, and the app offers "Choose a circle" alone.
 */
export async function suggestCircles (body, contact, log = () => {}) {
  const rows = Array.isArray(body?.first_asks) ? body.first_asks : [];
  const ids = [...new Set(rows.map((x) => x?.registry_id).filter((x) => typeof x === 'string' && x))];
  if (!ids.length || typeof contact !== 'function') return body;
  let people = null;
  try { people = await contact(ids); } catch (e) { log(`circles: the contact read failed: ${e.name}`); }
  if (!people || typeof people !== 'object') return body;
  const circles = body.registry_circles && typeof body.registry_circles === 'object' ? body.registry_circles : {};
  const words = body.words && typeof body.words === 'object' ? body.words : {};
  for (const x of rows) {
    if (!x || typeof x.registry_id !== 'string' || x.suggested != null || !Object.hasOwn(people, x.registry_id)) continue;
    const s = people[x.registry_id];
    if (!s || typeof s.circle !== 'string' || typeof s.reason !== 'string' || !Object.hasOwn(circles, s.circle)) continue;
    const line = Object.hasOwn(words, `first.reason.${s.reason}`) ? words[`first.reason.${s.reason}`] : null;
    if (typeof circles[s.circle] !== 'string' || typeof line !== 'string') continue;
    x.suggested = { circle: circles[s.circle], kind: s.circle, reason: s.reason, line };
  }
  return body;
}

const PROPOSALS = '/api/v1/trust-circles/proposals';
const TRUST_CIRCLES = '/api/v1/trust-circles';

/** GET /api/v1/trust-circles with `parts_count`: {part: how many facts a circle that ticks it has}, from graph-tools
 *  (/circles/part-counts, counted as desk-export releases them); {} while graph-tools cannot be read. */
export async function withPartsCount (body, contours, log = () => {}) {
  let counts = {};
  if (contours?.url) {
    try {
      const got = await contours.tools('GET', '/circles/part-counts');
      if (got?.parts_count && typeof got.parts_count === 'object') counts = got.parts_count;
    } catch (e) {
      log(`circles: the parts' counts could not be read: ${e.name}`);
    }
  }
  return { ...body, parts_count: counts };
}

/** GET /api/v1/circles/parts/:ct/facts?cursor=&limit=: the facts of one part, newest first, a page at a time, each
 *  with its ref and whether it is private (graph-tools /circles/part-facts; docs/API.md "Trust circles"). */
export async function partFacts (contours, ct, query = {}) {
  if (!contours?.url) return { status: 404, body: { error: 'Not found' } };
  if (!SEGMENT.test(String(ct || ''))) return { status: 400, body: { error: 'Bad path' } };
  const q = new URLSearchParams();
  if (typeof query.cursor === 'string' && query.cursor) q.set('cursor', query.cursor.slice(0, 200));
  if (query.limit != null) {
    const n = Number(query.limit);
    if (!Number.isInteger(n) || n < 1 || n > 200) return { status: 400, body: { error: 'limit is 1 to 200' } };
    q.set('limit', String(n));
  }
  const qs = q.toString();
  try {
    return { status: 200, body: await contours.tools('GET', `/circles/part-facts/${encodeURIComponent(ct)}${qs ? `?${qs}` : ''}`) };
  } catch (e) {
    return { status: e.status || 503, body: { error: e.status === 400 ? 'Bad cursor' : e.message || 'Memory cannot be reached just now' } };
  }
}

/** desk-core's proposed circles, each with `people`: who the facts sorted into its part name, where the server can see
 *  who they are. graph-tools gives the registry people linked on those facts (/circles/part-people, never a name
 *  guessed); each one desk-core already has as a person with that registry id is suggested, most facts first, with the
 *  reason `proposal.people.why`. Nobody else: a registry person desk-core has no person for is left out. Without
 *  graph-tools (or the people list), `people` is empty and `people_known` false. */
export async function withPeople (body, desk, contours) {
  const list = Array.isArray(body?.proposals) ? body.proposals : null;
  if (!list) return body;
  let byPart = null;
  if (contours?.url && list.length) {
    try {
      const got = await contours.tools('POST', '/circles/part-people', { parts: list.map((p) => p.part) });
      const r = await desk.call('GET', '/v1/askers');
      if (r.status !== 200) throw new Error(`desk-core ${r.status}`);
      const pe = new Map();
      for (const p of r.body.people || []) if (typeof p.registry_id === 'string' && p.registry_id) pe.set(p.registry_id, p.id);
      byPart = {};
      for (const [part, people] of Object.entries(got.people || {})) {
        byPart[part] = (Array.isArray(people) ? people : []).filter((x) => pe.has(x.person_id))
          .map((x) => ({ id: pe.get(x.person_id), facts: Number(x.facts) || 0, why: { key: 'proposal.people.why', part } }));
      }
    } catch (e) {
      desk.log(`circles: proposals: the people could not be read: ${e.name}`);
      byPart = null;
    }
  }
  return { ...body, people_known: byPart != null, proposals: list.map((p) => ({ ...p, people: byPart?.[p.part] || [] })) };
}

/** The owner's circles routes on the signed-in `api` scope. `contact`: graph-tools' read of how often he writes to
 *  people (src/contours.js), for the suggested circle of a first-time asker; none, no suggestion. `contours`: the
 *  contours routes' graph-tools client, for the people of the proposed circles (withPeople), a part's facts and the
 *  parts' counts; none, none of these. */
export function registerCircles (api, desk, { contact = null, contours = null } = {}) {
  const handler = (method, route) => async (req, reply) => {
    if (!desk?.enabled) return reply.code(404).send({ error: 'Not found' });
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Circles are only available to the owner' });
    let path;
    try { path = deskPath(route, req.params || {}); } catch { return reply.code(400).send({ error: 'Bad path' }); }
    const headers = {};
    for (const h of PASS_HEADERS) if (typeof req.headers[h] === 'string') headers[h] = req.headers[h];
    let r;
    try {
      r = await desk.call(method, path, { body: method === 'get' ? null : (req.body ?? {}), headers, query: queryOf(req) });
    } catch (e) {
      desk.log(`circles: ${method.toUpperCase()} ${route}: ${e.name}`);
      return reply.code(503).send(DESK_DOWN);
    }
    // desk-core's only 401 is for this gateway's own bearer: to an app a 401 would mean its own sign-in has ended
    if (r.status === 401) {
      desk.log(`circles: ${method.toUpperCase()} ${route}: desk-core refused the gateway's bearer`);
      return reply.code(503).send(DESK_DOWN);
    }
    if (method === 'get' && route === '/api/v1/asks' && r.status === 200) await suggestCircles(r.body, contact, desk.log);
    if (route === PROPOSALS && r.status === 200) return reply.send(await withPeople(r.body, desk, contours));
    if (method === 'get' && route === TRUST_CIRCLES && r.status === 200) return reply.send(await withPartsCount(r.body, contours, desk.log));
    return reply.code(r.status).send(r.body);
  };
  for (const [method, route, limit] of CIRCLES_ROUTES) {
    api[method](route, { bodyLimit: limit || 64 * 1024 }, handler(method, route));
  }
  // the facts of one part, for the circle's checkboxes: graph-tools, never desk-core (it holds no memory text)
  api.get('/api/v1/circles/parts/:ct/facts', async (req, reply) => {
    if (!desk?.enabled) return reply.code(404).send({ error: 'Not found' });
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Circles are only available to the owner' });
    const r = await partFacts(contours, req.params?.ct, req.query || {});
    return reply.code(r.status).send(r.body);
  });

  // The genesis (§8.2): suslik-connect's `circles` login writes anchor/ (once only); desk-core never does.
  const genesis = (method) => async (req, reply) => {
    if (!desk?.enabled) return reply.code(404).send({ error: 'Not found' });
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Circles are only available to the owner' });
    if (desk.setup) return setupGenesis(desk, method, req, reply);
    if (!desk.connect) return reply.code(501).send({ error: 'This server cannot enrol from the apps', code: 'no_connect' });
    try {
      const out = await desk.connect.client.call(method, '/v1/logins/circles', method === 'POST' ? (req.body || {}) : undefined);
      return reply.send(out);
    } catch (e) {
      return reply.code(e.status || 503).send({ error: e.message || 'suslik-connect is not reachable', code: e.code || 'connect_down', ...e.extra });
    }
  };
  api.get('/api/v1/circles/genesis', genesis('GET'));
  api.post('/api/v1/circles/genesis', { bodyLimit: 128 * 1024 }, genesis('POST'));
}

/** The genesis through circles-setup's address. Something answers there only while a set-up is open: circles-setup for
 *  the terminal's login, or, with CIRCLES_ENROL=app, circles-enrol until circles is set up, which writes anchor/ itself. Whether circles is set up,
 *  and with which genesis, is desk-core's to say; with nobody there the answer is "run the login on the server". */
async function setupGenesis (desk, method, req, reply) {
  let open = null;
  let refused = null;
  try {
    // not running, its address answers nothing at all: the app asks every 2 s and hears soon how it stands
    open = await desk.setup.call(method, '/v1/logins/circles', method === 'POST' ? (req.body || {}) : undefined,
      { timeoutMs: method === 'POST' ? 10_000 : 1500 });
  } catch (e) {
    if (e.code !== 'connector_unreachable') refused = e;
  }
  if (refused) return reply.code(refused.status || 502).send({ error: refused.message, code: refused.code, ...refused.extra });
  if (open && !['none', 'done'].includes(open.state)) return reply.send(open);
  let st;
  try { st = await desk.call('GET', '/v1/circles/state'); } catch { st = null; }
  if (st?.status !== 200) return reply.code(503).send(DESK_DOWN);
  const done = st.body.genesis === 'done';
  if (open?.state === 'done') {
    // anchor/ has just been written (by the login, or by the app path's POST): until desk-core has looked, `confirmed`;
    // then the number of the genesis desk-core reads, which the app compares with its own
    return reply.send(done ? { ...open, fingerprint: st.body.fingerprint ?? null, short_fingerprint: st.body.short_fingerprint ?? null }
      : { ...open, state: 'confirmed' });
  }
  const words = st.body.words || {};
  if (method === 'POST') {
    // set up: with its number, as suslik-connect's refusal has it, for the app to compare with its own
    return reply.code(409).send(done ? { error: words['text.genesis.done'] || 'Circles is set up', code: 'anchored',
      fingerprint: st.body.fingerprint ?? null, short_fingerprint: st.body.short_fingerprint ?? null }
      : { error: words['text.genesis.none'] || 'Run the login on the server', code: 'no_session' });
  }
  const state = done ? 'done' : 'none';
  return reply.send({ state, form: st.body.genesis_form, path: 'terminal', session: null, components: null, components_mac: null, tofu_secret: null,
    fingerprint: st.body.fingerprint ?? null, short_fingerprint: st.body.short_fingerprint ?? null, expires_at: null,
    title: st.body.title, text: words[`text.genesis.${state}`] || '', words });
}

/** The inbox item for one desk-core event: fixed words, no question text, kind `asks`, target suslik://asks (§8.1). */
const EVENT_TITLES = {
  digest: 'Your asks digest is ready',
  urgent: 'An urgent ask is waiting',
  device: 'A new device to confirm',
  check: 'The check of your answer is done',
  changed: 'An answer you approved needs another look',
  security: 'Asks were held: something looks like probing',
};

export function deskEventItem (ev) {
  const kind = Object.hasOwn(EVENT_TITLES, ev?.kind) ? ev.kind : 'digest';
  return { title: EVENT_TITLES[kind], kind: 'asks', target: 'suslik://asks', priority: kind === 'security' ? 'high' : 'normal',
    dedupeKey: `asks:${String(ev?.dedupe || ev?.id).slice(0, 180)}` };
}

/** Long-poll desk-core's events and turn each into an inbox item of kind `asks` (§8.1). Returns a stop function. */
export function pollDeskEvents (desk, { notify, store = null, log = () => {}, waitS = 25 } = {}) {
  let stopped = false;
  let cursor = Number(store?.get?.() || 0);
  const loop = async () => {
    while (!stopped) {
      try {
        const r = await desk.call('GET', '/v1/events', { query: `?after=${cursor}&wait=${waitS}`, timeoutMs: (waitS + 10) * 1000 });
        if (r.status !== 200) throw new Error(`desk-core ${r.status}`);
        const evs = r.body.events || [];
        // desk-core holds the poll open until something happens; an early empty answer waits a little here
        if (!evs.length) await new Promise((res) => setTimeout(res, 1000));
        for (const ev of evs) {
          try { await notify(ev); } catch (e) { log(`circles: an event did not reach the inbox: ${e.name}`); }
          cursor = Math.max(cursor, Number(ev.id) || 0);
          store?.set?.(cursor);
        }
      } catch (e) {
        if (stopped) return;
        log(`circles: the event poll failed: ${e.name}`);
        await new Promise((res) => setTimeout(res, 5000));
      }
    }
  };
  loop();
  return () => { stopped = true; };
}
