// SPDX-License-Identifier: AGPL-3.0-only

// What the assistant asks the owner to allow on his server (selfadmin/): one Inbox item with a push that has Approve and
// Deny on it; opened, the same two buttons on a card in the item's chat. One tap decides, the result comes back there.
//
// Who may tap: a signed-in device of the owner (/api/v1), never the assistant. Its way in is the bot listener and the
// Telegram copy of a card, and neither reaches decide(). It cannot make an item that looks like one of these to this
// module either: the `approval:` dedupe keys are refused there. The host does the rest: it takes a tap only for the
// verbs in its own list (selfadmin/appops.py TAP) and only for the exact request that was shown (the digest); money
// and the approval rules still need the phone's signature, so their item opens Settings ▸ Secrets ▸ Self-administration, where it waits.
//
// OpenClaw asks on its own too (openclaw.approval.*, exec.approval.*, plugin.approval.*): a change to its settings, such as
// a new MCP server, a command, a plugin's action. Those come to the chat that asked, as a card with Approve and Deny, and as
// the same Inbox item. OpenClaw waits only minutes, he may look hours later: his Approve then still counts. The assistant
// is told to do it again, and exactly the same request is allowed once without asking. What waits survives a restart.
import crypto from 'node:crypto';
import { LIMITS, normalizeCard } from './cards.js';

export const KEY = 'approval:';
export const TAP = new Set(['code.apply', 'job.run', 'restart', 'module.set', 'skill.set', 'setting.set', 'undo', 'update.apply', 'module.update',
  'module.restart', 'module.recreate', 'module.switch', 'module.rollback']);
const upper = (s) => s.slice(0, 1).toUpperCase() + s.slice(1);
const button = (id) => ({ id, label: upper(id) });
const YES = button('approve');
const NO = button('deny');
const ALWAYS = button('always');
const POLL_MS = 1000;
const DONE_WAIT_MS = 20 * 60_000;       // a change can rebuild an image

const ASKERS = ['openclaw', 'exec', 'plugin'];                   // <asker>.approval.requested / .resolved / .list
const kindOf = (asker) => (asker === 'openclaw' ? 'system-agent' : asker);      // what approval.resolve calls it
const SYNC_MS = 5_000;                  // and what waits is read as well: a missed event must not cost him the request
const LATE_S = 24 * 3600;               // how long an Approve still counts after OpenClaw stopped waiting
const AGAIN_MS = 15 * 60_000;           // how long the assistant has to ask the same again
const SETUP_MS = 30 * 60_000;           // one Approve covers the rest of connecting that server, from that chat
const SHOWN = 12_000;                   // longer than this is not shown whole, so it is never allowed later

/** The MCP server a settings change is about, and whether it is a plain part of connecting it: { name, plain } or null. */
export function serverOf (what) {
  const m = /^set config mcp\.servers\.([\w-]+)((?:\.[\w-]+)*) to /.exec(what);
  // What it runs on this machine is not part of connecting to an address: such a field is always asked by itself.
  return m && { name: m[1], plain: !/^\.(command|args|env|cwd)\b/.test(m[2]) };
}

/**
 * What a change to OpenClaw's settings is, in words he reads: [title, text]. A new MCP server says its name. OpenClaw's
 * last paragraph is about its own policy settings, not about this change: left out.
 */
export function changeText (what) {
  const parts = what.split('\n\n');
  if (parts.length > 1 && parts.at(-1).includes('tools.openclaw.autoApproveChanges')) parts.pop();
  const text = parts.join('\n\n');
  const server = serverOf(what);
  if (!server?.plain) return ['Let the assistant change its settings?', text];
  return [`Connect ${upper(server.name)}?`, `One tap covers the whole setup.${text.includes('<redacted>') ? '' : `\n\n${text}`}`];
}

/** "feat(garmin): store naps" → "Install: Store naps"; anything else: what the host says it does. */
export function askTitle (p) {
  const title = p.verb === 'code.apply' && String(p.summary?.title || '').replace(/^[a-z]+(\([^)]*\))?!?:\s*/, '');
  return (title ? `Install: ${upper(title)}` : upper(String(p.sentence || p.verb))).slice(0, 120);
}

export class Approvals {
  constructor ({ secrets, inbox, cards, store, bridge, notify, deliver = async () => {}, mcp = null, log = () => {}, sleep = (ms) => new Promise((r) => setTimeout(r, ms)) }) {
    Object.assign(this, { secrets, inbox, cards, store, bridge, notify, deliver, mcp, log, sleep });
    this.waiting = new Map();           // request id → { item, digest, title, tap }
    this.decided = new Set();           // tapped, and the host may still list it as waiting
    this.asked = new Map();             // OpenClaw's approval id → { id, kind, item, title, same, late, chatId, timer }
    this.again = new Map();             // `same` of a request he approved too late → until when it is allowed once (ms)
  }

  /** Listen to OpenClaw's own requests; after a reconnect, take up what waits and drop what no longer does. */
  listen (oc) {
    this.oc = oc;
    this.db = this.store.db;
    this.db.exec('CREATE TABLE IF NOT EXISTS asked_approvals (id TEXT PRIMARY KEY, entry TEXT NOT NULL)');
    this.db.exec('CREATE TABLE IF NOT EXISTS setup_approvals (setup TEXT PRIMARY KEY, until INTEGER NOT NULL)');
    for (const { entry } of this.db.prepare('SELECT entry FROM asked_approvals').all()) {
      const a = JSON.parse(entry);
      this.asked.set(a.id, a);
      this.wait(a);
    }
    const failed = (e) => this.log(`approvals: ${e.message}`);
    oc.on('event', (name, p) => {
      const [prefix, rest] = String(name).split(/\.(.*)/s);
      if (!ASKERS.includes(prefix) || !p?.id) return;
      if (rest === 'approval.requested') this.ask(kindOf(prefix), p).catch(failed);
      else if (rest === 'approval.resolved') this.gone(p.id, p.decision);
    });
    let busy = false, last = '';
    const sync = async () => {
      if (busy || !oc.ready) return;
      busy = true;
      try { await this.sync(); last = ''; } catch (e) { if (e.message !== last) failed(e); last = e.message; } finally { busy = false; }
    };
    oc.on('ready', sync);
    setInterval(sync, SYNC_MS).unref();
  }

  /** This server's own line in the chat that asked, when that is one of his app chats. */
  say (sessionKey, text) {
    let chat;
    try { chat = this.cards.chatForSession(sessionKey); } catch { return; }
    if (chat.user_id !== 1 || chat.origin !== 'app') return;
    this.bridge.emitMessage(this.store.addMessage(chat.id, { role: 'assistant', text }));
    this.bridge.emitChat(this.store.chatById(chat.id));
  }

  /** Until when he has allowed connecting this server from this chat (ms); 0 when he has not. */
  setupUntil (setup) {
    return this.db.prepare('SELECT until FROM setup_approvals WHERE setup = ?').get(setup)?.until ?? 0;
  }

  /** Keep a request, with its next time limit: OpenClaw's, then ours. */
  wait (a) {
    clearTimeout(a.timer);
    const { timer, ...entry } = a;
    this.db.prepare('INSERT OR REPLACE INTO asked_approvals (id, entry) VALUES (?, ?)').run(a.id, JSON.stringify(entry));
    a.timer = setTimeout(() => (a.late ? this.drop(a.id) : this.expire(a.id)), Math.max(0, (a.late ? a.until : a.expires) - Date.now()));
    a.timer.unref?.();
  }

  forget (a) {
    clearTimeout(a.timer);
    this.asked.delete(a.id);
    this.db.prepare('DELETE FROM asked_approvals WHERE id = ?').run(a.id);
  }

  async sync () {
    const known = [...this.asked.values()].filter((a) => !a.late);        // asked while we read is not gone
    const now = new Set();
    for (const prefix of ASKERS) {
      const rows = await this.oc.request(`${prefix}.approval.list`, {});
      for (const p of Array.isArray(rows) ? rows : []) { now.add(p.id); await this.ask(kindOf(prefix), p); }
    }
    for (const a of known) if (a.item && !now.has(a.id)) this.gone(a.id, a.expires > Date.now() ? undefined : null);
    // Asked before this server started, and no longer waiting: its buttons would do nothing.
    const mine = new Set([...this.asked.values()].map((a) => a.item));
    for (const { id } of this.inbox.db.prepare(`SELECT id FROM inbox WHERE user_id = 1 AND dedupe_key LIKE '${KEY}oc:%' AND dismissed_at IS NULL`).all()) if (!mine.has(id)) this.retire(id);
  }

  async ask (kind, p) {
    const r = p.request || {};
    if (this.asked.has(p.id) || !(p.expiresAtMs > Date.now())) return;
    const what = String((kind === 'exec' ? r.command : r.description) || r.title || '').trim();
    if (!what) return this.log(`approvals: ${kind} request without a text`);
    // The hash is of the change itself, with the values the text hides.
    const same = r.proposalHash ? `${kind}:${r.sessionKey || ''}:${r.proposalHash}` : JSON.stringify([kind, r.sessionKey || '', r.title || '', what, r.detail || '', r.cwd || '', r.host || '']);
    const server = kind === 'system-agent' && serverOf(what);
    const setup = server?.plain && r.sessionKey ? `${r.sessionKey}:${server.name}` : null;
    const until = this.again.get(same);
    this.again.delete(same);
    // Never ask him for what cannot work: a service that turns Suslik away at its own door.
    const address = setup && /^set config mcp\.servers\.[\w-]+\.url to "(https:\/\/[^"\s]+)"/.exec(what)?.[1];
    if (address && this.mcp) {
      this.asked.set(p.id, { id: p.id, kind, same, late: false, expires: p.expiresAtMs });      // the next read must not start it again
      const can = await this.mcp.check(address);
      this.asked.delete(p.id);
      if (can?.refused) {
        this.log(`approvals: ${p.id} not asked, the service refuses Suslik`);
        await this.oc.request('approval.resolve', { id: p.id, kind, decision: 'deny' });
        this.say(r.sessionKey, `${upper(server.name)} only lets apps it has approved sign in this way, and Suslik is not one of them. So I did not ask you to approve it.`);
        return;
      }
    }
    if (until > Date.now() || (setup && this.setupUntil(setup) > Date.now())) {
      this.log(`approvals: ${kind} ${p.id} allowed once, approved before`);
      await this.oc.request('approval.resolve', { id: p.id, kind, decision: 'allow-once' });
      return;
    }
    const entry = { id: p.id, kind, same, setup, late: false, whole: what.length <= SHOWN };
    this.asked.set(p.id, entry);
    for (const [id, a] of this.asked) if (a.late && a.same === same) this.drop(id);      // asked again: one card is enough
    const [change, text] = changeText(what);
    const title = kind === 'exec' ? 'Let the assistant run this command?' : kind === 'plugin' ? String(r.title || 'Allow this action?').slice(0, LIMITS.title)
      : change;
    const detail = [kind === 'system-agent' ? text : what, kind === 'plugin' && r.detail, kind === 'exec' && r.cwd && `In ${r.cwd}`].filter(Boolean).join('\n\n');
    const always = (r.allowedDecisions || []).includes('allow-always');
    const buttons = [YES, ...(always ? [ALWAYS] : []), NO];
    const long = detail.length > LIMITS.text;
    const shown = detail.length > SHOWN ? `${detail.slice(0, SHOWN)}\n… (${detail.length - SHOWN} more characters)` : detail;
    const card = normalizeCard({ kind: 'buttons', title, ...(long ? {} : { text: detail }), options: buttons.map((b) => (b === YES ? { ...b, style: 'primary' } : b)) });
    let made;
    try {
      made = this.inbox.create(1, { title, body: shown, kind: 'approval', priority: 'high', dedupeKey: `${KEY}oc:${p.id}`,
        expiresAt: Math.floor(Date.now() / 1000) + LATE_S, actions: buttons, card });
    } catch (e) { this.asked.delete(p.id); throw e; }
    const { item, created } = made;
    Object.assign(entry, { item: item.id, title, expires: p.expiresAtMs, until: Date.now() + LATE_S * 1000 });
    this.wait(entry);
    if (!created) return;
    // In the chat that asked; from anywhere else (Telegram, a scheduled job) the item gets a chat of its own on his tap.
    let chat = null;
    try { chat = this.cards.chatForSession(r.sessionKey); } catch { /* not an app chat */ }
    if (chat?.user_id === 1 && chat.origin === 'app') {
      this.inbox.setChat(1, item.id, chat.id);
      const words = long ? `${title}\n\n\`\`\`\n${shown.replaceAll('`', 'ˋ')}\n\`\`\`` : title;
      const m = this.store.addMessage(chat.id, { role: 'assistant', text: words });
      this.cards.attachToMessage(chat, m.id, card, item.id);
      this.bridge.emitChat(this.store.chatById(chat.id));
    }
    this.log(`approvals: ${kind} ${p.id} asked${chat ? ` in chat ${chat.id}` : ''}`);
    await this.deliver(1, this.inbox.get(1, item.id));
  }

  /** OpenClaw stopped waiting. His Approve still counts for a day, when he was shown all of it in an app chat. */
  expire (id) {
    const a = this.asked.get(id);
    if (!a || a.late) return;
    if (!a.whole || !this.cardOf(a.item)) return this.drop(id);
    a.late = true;
    this.wait(a);
  }

  /** Decided (here or in another client) or cancelled: the buttons stop. Without a decision it is OpenClaw's time limit: not an answer. */
  gone (id, decision = 'none') {
    const a = this.asked.get(id);
    if (!a || a.late) return;
    if (decision) this.drop(id);
    else this.expire(id);
  }

  drop (id) {
    const a = this.asked.get(id);
    if (!a) return;
    this.forget(a);
    this.retire(a.item);
  }

  /** Is this Inbox item one of ours (waiting or not)? */
  is (item) {
    return !!this.inbox.db.prepare("SELECT 1 FROM inbox WHERE id = ? AND user_id = 1 AND dedupe_key LIKE 'approval:%'").get(String(item));
  }

  cardOf (item) {
    return this.store.db.prepare('SELECT * FROM cards WHERE tool_call_id = ?').get(`inbox:${item}`);
  }

  /** New requests into the Inbox, decided and expired ones out of it. */
  async poll () {
    const v = await this.secrets.selfadmin();
    if (!v.published) return;
    const now = new Set(v.pending.map((p) => p.id));
    for (const [id, w] of this.waiting) {
      if (now.has(id)) continue;
      this.waiting.delete(id);
      this.retire(w.item);
    }
    for (const id of this.decided) if (!now.has(id)) this.decided.delete(id);
    for (const p of v.pending) {
      if (this.decided.has(p.id) || this.waiting.has(p.id) || !(p.expires > this.inbox.now())) continue;
      const s = p.summary || {};
      const title = askTitle(p);
      const change = [s.diffstat && `${s.diffstat} lines`, s.tests && `tests ${s.tests}`].filter(Boolean).join(', ');
      const body = [p.reason && `The assistant says: ${String(p.reason).slice(0, 300)}`, change && upper(change)].filter(Boolean).join('\n\n');
      const tap = TAP.has(p.verb);
      const r = await this.notify(1, {
        title, body, kind: 'approval', priority: 'high', dedupeKey: KEY + p.id, expiresAt: p.expires,
        ...(tap ? { actions: [YES, NO], card: { kind: 'buttons', title, text: change ? upper(change) : undefined, options: [{ ...YES, style: 'primary' }, NO] } }
          : { target: 'suslik://settings/secrets-selfadmin' }),
      });
      this.waiting.set(p.id, { item: r.id, digest: p.digest, title, tap });
    }
  }

  retire (item) {
    try { this.inbox.dismiss(1, item); } catch { /* gone already */ }
    const c = this.cardOf(item);
    if (c?.state === 'open') this.cards.close(c.id, { as: 'replaced', note: 'No longer waiting' });
  }

  /** The waiting request behind an item, or null (decided, expired). */
  open (item) {
    for (const [id, w] of this.waiting) if (w.item === item && w.tap) return { id, ...w };
    for (const a of this.asked.values()) if (a.item === item) return { ...a, oc: true };
    return null;
  }

  /** What the assistant is told when he approves after OpenClaw stopped waiting; null when no turn is needed. */
  prompt (ask, option) {
    if (!ask.late || option === 'deny') return null;
    this.again.set(ask.same, Date.now() + AGAIN_MS);
    return 'The owner approved the request that had run out of time. Make exactly the same change again now, with the same values: ' +
      'it is allowed once without asking him. Then go on with what he wanted.';
  }

  async decideAsked (ask, option, device, chatId) {
    this.forget(ask);
    if (ask.setup && option === 'deny') this.db.prepare('DELETE FROM setup_approvals WHERE setup = ?').run(ask.setup);
    else if (ask.setup) this.db.prepare('INSERT OR REPLACE INTO setup_approvals (setup, until) VALUES (?, ?)').run(ask.setup, Date.now() + SETUP_MS);
    try { this.inbox.dismiss(1, ask.item); } catch { /* gone already */ }
    this.log(`approvals: ${ask.kind} ${ask.id} ${option}${ask.late ? ' late' : ''} device=${device.id}`);
    if (ask.late) return;
    const decision = option === 'deny' ? option : option === 'always' ? 'allow-always' : 'allow-once';
    try {
      await this.oc.request('approval.resolve', { id: ask.id, kind: ask.kind, decision });
    } catch (e) {
      this.log(`approvals: ${ask.id}: ${e.message}`);
      this.bridge.emitMessage(this.store.addMessage(chatId, { role: 'assistant', text: '⚠️ Your answer did not get through, so nothing was changed. Ask me to try again.' }));
      this.bridge.emitChat(this.store.chatById(chatId));
    }
  }

  /** His tap, once: to the host, then the outcome into the item's chat and his Inbox. */
  async decide (ask, option, device, chatId) {
    if (ask.oc) return this.decideAsked(ask, option, device, chatId);
    this.waiting.delete(ask.id);
    this.decided.add(ask.id);
    try { this.inbox.dismiss(1, ask.item); } catch { /* gone already */ }
    let text;
    try {
      const r = await this.secrets.tap(device, option === 'approve' ? 'approval.tap' : 'approval.deny', { id: ask.id, digest: ask.digest });
      let out = r;
      for (let t = 0; out.state !== 'done' && t < DONE_WAIT_MS; t += POLL_MS) {
        await this.sleep(POLL_MS);
        out = await this.secrets.state(r.id).catch(() => out);
      }
      text = out.state !== 'done' ? `⏳ Still working: ${ask.title}` : !out.ok ? `⚠️ Not done: ${ask.title}\n\n${out.message}`
        : option === 'approve' ? `✅ ${ask.title.replace(/^Install: /, 'Installed: ')}` : '';
      if (out.state === 'done' && !out.ok) this.decided.delete(ask.id);          // still waiting there? then it is asked again
    } catch (e) {
      this.log(`approvals: ${ask.id.slice(0, 8)} ${option}: ${e.message}`);
      text = `⚠️ Not done: ${ask.title}\n\nYour server did not take the answer. I will ask you again in a moment.`;
      this.decided.delete(ask.id);
    }
    this.log(`approvals: ${ask.id.slice(0, 8)} ${option} device=${device.id}`);
    if (!text) return;
    this.bridge.emitMessage(this.store.addMessage(chatId, { role: 'assistant', text }));
    this.bridge.emitChat(this.store.chatById(chatId));
    const [title, , body = ''] = text.split('\n');
    await this.notify(1, { title: title.slice(0, 200), body, target: `suslik://chat/${chatId}`, dedupeKey: `approved:${ask.id}` })
      .catch((e) => this.log(`approvals: ${e.message}`));
  }
}

/** The host's file for a tap: like a signed change (secrets.js submit), without a signature; the host decides if that will do. */
export function tapRequest (device, op, args, now = Date.now()) {
  const id = crypto.randomBytes(16).toString('hex');
  return { id, body: { payload: JSON.stringify({ id, op, args, ts: now, nonce: crypto.randomBytes(16).toString('hex'), device: device.id }),
    key: 'A'.repeat(44), device: device.id, device_name: String(device.name || '').slice(0, 80) } };
}
