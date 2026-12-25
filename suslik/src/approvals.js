// SPDX-License-Identifier: AGPL-3.0-only

// What the assistant asks the owner to allow on his server (selfadmin/): one Inbox item with a push that has Approve and
// Deny on it; opened, the same two buttons on a card in the item's chat. One tap decides, the result comes back there.
//
// Who may tap: a signed-in device of the owner (/api/v1), never the assistant. Its way in is the bot listener and the
// Telegram copy of a card, and neither reaches decide(). It cannot make an item that looks like one of these to this
// module either: the `approval:` dedupe keys are refused there. The host does the rest: it takes a tap only for the
// verbs in its own list (selfadmin/appops.py TAP) and only for the exact request that was shown (the digest); money
// and the approval rules still need the phone's signature, so their item opens Settings ▸ Secrets instead.
import crypto from 'node:crypto';

export const KEY = 'approval:';
export const TAP = new Set(['code.apply', 'job.run', 'restart', 'module.set', 'skill.set', 'setting.set', 'undo', 'update.apply', 'module.update',
  'module.restart', 'module.recreate', 'module.switch', 'module.rollback']);
const YES = { id: 'approve', label: 'Approve' };
const NO = { id: 'deny', label: 'Deny' };
const POLL_MS = 1000;
const DONE_WAIT_MS = 20 * 60_000;       // a change can rebuild an image

const upper = (s) => s.slice(0, 1).toUpperCase() + s.slice(1);

/** "feat(garmin): store naps" → "Install: Store naps"; anything else: what the host says it does. */
export function askTitle (p) {
  const title = p.verb === 'code.apply' && String(p.summary?.title || '').replace(/^[a-z]+(\([^)]*\))?!?:\s*/, '');
  return (title ? `Install: ${upper(title)}` : upper(String(p.sentence || p.verb))).slice(0, 120);
}

export class Approvals {
  constructor ({ secrets, inbox, cards, store, bridge, notify, log = () => {}, sleep = (ms) => new Promise((r) => setTimeout(r, ms)) }) {
    Object.assign(this, { secrets, inbox, cards, store, bridge, notify, log, sleep });
    this.waiting = new Map();           // request id → { item, digest, title, tap }
    this.decided = new Set();           // tapped, and the host may still list it as waiting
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
          : { target: 'suslik://settings/secrets' }),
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
    return null;
  }

  /** His tap, once: to the host, then the outcome into the item's chat and his Inbox. */
  async decide (ask, option, device, chatId) {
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
