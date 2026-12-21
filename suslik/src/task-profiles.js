// SPDX-License-Identifier: AGPL-3.0-only

// Least privilege for the owner's own agent (docs/CIRCLES.md §12b): task profiles.
//
// A task that reads outside content (incoming mail through a hook, an automation reading the web) should not have the
// owner's strictest contours in reach, because that content is how prompt injection gets in. Each OpenClaw session
// gets a profile, worked out here from what the session is, never from what its text says:
//
//   direct      the owner's own chats (a Suslik chat of his, or a message whose sender OpenClaw proved is him): all
//   inbound     sessions a hook starts (`hook:…`): incoming mail and other content from outside
//   automation  scheduled runs (`cron:<job>`), unless he put a job under another profile
//   other       anything else (sub-agents, other people's chats): the narrowest
//
// The ids are protocol identifiers (docs/NO_VOCABULARIES.md); their names and every word the apps show are here.
// A restricted profile may read the contours the owner allowed it (by default every contour he has not locked away,
// `separate_storage`); `direct` reads everything.
//
// Enforcement, not prompts:
// - The suslik-cards plugin's before_tool_call hook claims every memory tool call here (claim). graphiti's own search
//   tools cannot filter by contour, so a restricted profile may not use them at all; graph-tools's calls are
//   recorded as claims.
// - graph-tools takes the claim back for the call it is running (take), by tool and arguments, as the Mac tools'
//   relay does, and gets a short-lived token this gateway signs (Ed25519; the key in core/, never mounted by the
//   assistant; the public half in defs/profile.pub for graph-tools and the keyring). It refuses calls nobody claimed,
//   and cuts every answer to the profile (graph-tools/profiles.py). The keyring opens sealed items only for a
//   profile holding its own owner-signed grant (keyring/krserver.py).
// - Two open claims of one tool with the same arguments from different profiles: the call gets what both may see.
//
// Off (SUSLIK_TASK_PROFILES unset, or circles off) nothing is claimed and nothing changes.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

export class TaskProfilesError extends Error {
  constructor (status, message) { super(message); this.status = status; }
}

export const PROFILES = ['direct', 'inbound', 'automation', 'other'];
const RESTRICTED = PROFILES.filter((p) => p !== 'direct');
const CLAIM_TTL_MS = 60_000;
const TOKEN_TTL_MS = 120_000;
const MAX_CLAIMS = 500;
/** OpenClaw's names for the graph's MCP servers (mcp.servers in openclaw.json): protocol identifiers. */
const GRAPH_TOOLS = 'graph-tools__';
const GRAPHITI = 'graphiti__';
/** graphiti's write, which the memory gate claims on its own (src/memory-gate.js); never filtered here. */
const GRAPHITI_WRITES = new Set(['graphiti__add_memory']);

/** Every word the apps show for task profiles (interface text). */
export const WORDS = {
  title: 'What your assistant may read',
  text: 'While your assistant reads mail, web pages or anything else from outside, it reads only the parts of your memory you allow here. Your own chats with it read everything.',
  direct: 'Your own chats', inbound: 'Reading incoming mail and messages', automation: 'Automations', other: 'Everything else',
  directText: 'Everything in your memory.',
  inboundText: 'When a message from outside starts the task, such as new mail.',
  automationText: 'Scheduled tasks you set up, unless you move one to another line.',
  otherText: 'Anything else, such as helpers your assistant starts.',
  contours: 'Contours it may read', lockedAway: 'Locked away: never, unless you allow it here and on an approving device',
  save: 'Save', refused: 'Not available in this task: it reads outside content, so this part of your memory is closed.',
};

const canonical = (v) => {
  if (Array.isArray(v)) return `[${v.map(canonical).join(',')}]`;
  if (v && typeof v === 'object') return `{${Object.keys(v).sort().map((k) => `${JSON.stringify(k)}:${canonical(v[k])}`).join(',')}}`;
  return JSON.stringify(v ?? null);
};
const b64url = (buf) => Buffer.from(buf).toString('base64url');

const SCHEMA = `
CREATE TABLE IF NOT EXISTS task_profile (id TEXT PRIMARY KEY, contours TEXT NOT NULL, version INTEGER NOT NULL, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS task_automation (automation TEXT PRIMARY KEY, profile TEXT NOT NULL, at INTEGER NOT NULL);
`;

export class TaskProfiles {
  /**
   * @param contours  the Contours store (src/contours.js): its definitions, database and change log
   * @param store     the gateway's store (which chats are the owner's)
   * @param enabled   SUSLIK_TASK_PROFILES=on (and circles on)
   */
  constructor ({ contours, store = null, enabled = false, now = Date.now, log = () => {} }) {
    this.contours = contours;
    this.store = store;
    this.now = now;
    this.log = log;
    this.claims = [];
    this.on = !!(enabled && contours?.enabled);
    if (!this.on) return;
    contours.db.exec(SCHEMA);
    this.key = this.loadKey();
  }

  get enabled () { return this.on; }

  /** The signing key: made once in core/ (the gateway's own, 700); its public half published in defs/. */
  loadKey () {
    const file = path.join(this.contours.dir, 'core', 'profile.key');
    let key;
    if (fs.existsSync(file)) {
      key = crypto.createPrivateKey(fs.readFileSync(file, 'utf8'));
    } else {
      key = crypto.generateKeyPairSync('ed25519').privateKey;
      fs.writeFileSync(`${file}.tmp`, key.export({ type: 'pkcs8', format: 'pem' }), { mode: 0o600 });
      fs.renameSync(`${file}.tmp`, file);
    }
    const raw = crypto.createPublicKey(key).export({ format: 'der', type: 'spki' }).subarray(-32);
    const pub = path.join(this.contours.dir, 'defs', 'profile.pub');
    const b64 = raw.toString('base64');
    if (!fs.existsSync(pub) || fs.readFileSync(pub, 'utf8').trim() !== b64) {
      fs.writeFileSync(`${pub}.tmp`, b64);
      fs.renameSync(`${pub}.tmp`, pub);
    }
    return key;
  }

  // ── which profile a session is ────────────────────────────────────────────────────────────────────────────────
  /** The session's profile, from OpenClaw's session key and the requester OpenClaw proved; never from its text. */
  profileOf ({ sessionKey = '', requester = null } = {}) {
    const key = String(sessionKey || '');
    // agent:<agentId>:<rest>, or a bare <rest>
    const rest = key.startsWith('agent:') ? key.split(':').slice(2).join(':') : key;
    const head = rest.split(':')[0];
    if (head === 'hook') return 'inbound';
    if (head === 'cron') {
      const job = rest.split(':')[1] || '';
      const row = this.contours.db.prepare('SELECT profile FROM task_automation WHERE automation = ?').get(job);
      return row && RESTRICTED.includes(row.profile) ? row.profile : 'automation';
    }
    if (head === 'subagent') return 'other';
    const chat = key && this.store ? this.store.chatByKey(key) : null;
    if (chat) return !chat.deleted && Number(chat.user_id) === 1 ? 'direct' : 'other';
    if (requester?.senderIsOwner === true) return 'direct';
    return 'other';
  }

  /** {full, allowed: [contour ids]} for a profile, against the contours as they are now. */
  scope (id) {
    if (id === 'direct') return { full: true, allowed: [] };
    const live = this.contours.live();
    const row = this.contours.db.prepare('SELECT contours FROM task_profile WHERE id = ?').get(id);
    if (row) {
      const ids = new Set(JSON.parse(row.contours));
      return { full: false, allowed: live.filter((c) => ids.has(c.id)).map((c) => c.id) };
    }
    return { full: false, allowed: live.filter((c) => !c.separate_storage).map((c) => c.id) };
  }

  // ── the hook's claim, and graph-tools's take ──────────────────────────────────────────────────────────────────
  claim ({ sessionKey = '', toolName = '', params = {}, requester = null } = {}) {
    if (!this.on) return { ok: true };
    const name = String(toolName || '');
    const profile = this.profileOf({ sessionKey, requester });
    if (name.startsWith(GRAPHITI)) {
      if (GRAPHITI_WRITES.has(name) || profile === 'direct') return { ok: true, profile };
      this.log(`task profiles: refused ${name.slice(0, 80)} in a ${profile} task`);
      return { ok: false, profile, reason: WORDS.refused };
    }
    if (!name.startsWith(GRAPH_TOOLS)) return { ok: true, profile };
    this.prune();
    if (this.claims.length >= MAX_CLAIMS) this.claims.shift();
    this.claims.push({ tool: name.slice(GRAPH_TOOLS.length), params: params && typeof params === 'object' ? params : {}, profile, sid: crypto.createHash('sha256').update(String(sessionKey)).digest('hex').slice(0, 16), at: this.now(), used: false });
    return { ok: true, profile };
  }

  prune () {
    const cutoff = this.now() - CLAIM_TTL_MS;
    this.claims = this.claims.filter((c) => !c.used && c.at >= cutoff);
  }

  /** graph-tools: the claim for the call it is running. Every argument the hook saw must be in the call as it saw it. */
  take ({ tool = '', args = {} } = {}) {
    if (!this.on) throw new TaskProfilesError(404, 'Task profiles are off');
    this.prune();
    const t = String(tool || '');
    const a = args && typeof args === 'object' ? args : {};
    const match = this.claims.filter((c) => c.tool === t && Object.keys(c.params).every((k) => canonical(c.params[k]) === canonical(a[k])));
    if (!match.length) {
      this.log(`task profiles: no claim for ${t.slice(0, 80)}`);
      throw new TaskProfilesError(403, 'Nobody claimed this call');
    }
    match[0].used = true;
    const ids = [...new Set(match.map((c) => c.profile))];
    let profile, scope;
    if (ids.length === 1) {
      profile = ids[0];
      scope = this.scope(profile);
    } else {
      // two tasks made the same call at once: it gets only what both may see
      const scopes = ids.map((id) => this.scope(id)).filter((s) => !s.full);
      const all = scopes.map((s) => new Set(s.allowed));
      profile = 'other';
      scope = { full: false, allowed: [...all[0]].filter((c) => all.every((s) => s.has(c))) };
    }
    return { profile, token: this.sign({ v: 1, profile, allowed: scope.allowed, full: scope.full, sid: match[0].sid, tool: t, exp: this.now() + TOKEN_TTL_MS }) };
  }

  sign (payload) {
    const body = b64url(JSON.stringify(payload));
    const sig = crypto.sign(null, Buffer.concat([Buffer.from('suslik-profile-v1\n'), Buffer.from(body, 'ascii')]), this.key);
    return `${body}.${b64url(sig)}`;
  }

  // ── the owner's page ──────────────────────────────────────────────────────────────────────────────────────────
  page () {
    if (!this.on) throw new TaskProfilesError(404, 'Not found');
    const live = this.contours.live();
    const jobs = this.contours.db.prepare('SELECT automation, profile FROM task_automation ORDER BY automation').all();
    return {
      title: WORDS.title, text: WORDS.text, words: WORDS,
      profiles: PROFILES.map((id) => {
        const s = this.scope(id);
        const row = this.contours.db.prepare('SELECT version FROM task_profile WHERE id = ?').get(id);
        return {
          id, name: WORDS[id], text: WORDS[`${id}Text`], full: s.full, version: row?.version || 0, editable: !s.full,
          contours: live.map((c) => ({ id: c.id, name: c.name, on: s.full || s.allowed.includes(c.id), locked_away: !!c.separate_storage })),
          automations: jobs.filter((j) => j.profile === id).map((j) => j.automation),
        };
      }),
    };
  }

  setProfile (id, body, by) {
    if (!this.on) throw new TaskProfilesError(404, 'Not found');
    if (!RESTRICTED.includes(id)) throw new TaskProfilesError(400, 'Your own chats always read everything');
    const list = Array.isArray(body?.contours) ? body.contours.map(String) : null;
    if (!list) throw new TaskProfilesError(400, 'contours must be a list');
    const live = new Set(this.contours.live().map((c) => c.id));
    for (const c of list) if (!live.has(c)) throw new TaskProfilesError(400, 'No such contour');
    const row = this.contours.db.prepare('SELECT version FROM task_profile WHERE id = ?').get(id);
    if (Number(body?.version ?? 0) !== (row?.version || 0)) throw new TaskProfilesError(409, 'This changed since you saw it');
    const contours = [...new Set(list)].sort();
    this.contours.change('profile.set', { id, contours, base_version: row?.version || 0 }, by, (seq, at) => {
      this.contours.db.prepare('INSERT OR REPLACE INTO task_profile (id, contours, version, at) VALUES (?, ?, ?, ?)').run(id, JSON.stringify(contours), (row?.version || 0) + 1, at);
    });
    return this.page();
  }

  setJob (job, body, by) {
    if (!this.on) throw new TaskProfilesError(404, 'Not found');
    const j = String(job || '');
    if (!/^[A-Za-z0-9._-]{1,120}$/.test(j)) throw new TaskProfilesError(400, 'No such automation');
    const p = String(body?.profile || '');
    if (!RESTRICTED.includes(p)) throw new TaskProfilesError(400, 'An automation reads as one of the restricted lines');
    this.contours.change('profile.job', { job: j, profile: p }, by, (seq, at) => {
      this.contours.db.prepare('INSERT OR REPLACE INTO task_automation (automation, profile, at) VALUES (?, ?, ?)').run(j, p, at);
    });
    return this.page();
  }
}

/** The owner's routes (docs/API.md "Task profiles"). Off: every route is a 404, like an unknown path. */
export function registerTaskProfiles (api, profiles) {
  const run = (fn) => async (req, reply) => {
    if (!profiles?.enabled) return reply.code(404).send({ error: 'Not found' });
    if (req.device.user_id !== 1) return reply.code(403).send({ error: 'Only the owner can see or change this' });
    try {
      return await fn(req, reply);
    } catch (e) {
      if (e instanceof TaskProfilesError) return reply.code(e.status).send({ error: e.message });
      throw e;
    }
  };
  const by = (req) => `app:${req.device.name || req.device.id}`;
  const small = { bodyLimit: 16 * 1024 };
  api.get('/api/v1/task-profiles', run(() => profiles.page()));
  api.put('/api/v1/task-profiles/:id', small, run((req) => profiles.setProfile(req.params.id, req.body, by(req))));
  api.put('/api/v1/task-profiles/automations/:job', small, run((req) => profiles.setJob(req.params.job, req.body, by(req))));
}
