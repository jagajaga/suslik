// SPDX-License-Identifier: AGPL-3.0-only

// Which turns of the bot may draw in the answer (docs/API.md "Drawings in an answer"). The suslik-cards plugin asks
// before each turn and then tells the bot how (openclaw/skills/rich-answers).
//
// Only a turn a Suslik app shows. A chat copied to Telegram shares its session with a Telegram topic: what he writes
// there OpenClaw answers there itself, and a drawing would arrive as code. So in such a session only a run an app
// started may draw; the gateway makes that answer's Telegram copy, with the drawing's title in its place.
import { startedInApp } from './telegram-mirror.js';

/** OpenClaw's session keys name who else reads the answers: a group, a channel, a topic, a Telegram chat. */
const SHARED_KEY = /:(?:group|channel):/i;
const TELEGRAM_KEY = /:(?:thread|telegram):/i;

export class Drawings {
  /** `enabled`: off until the apps can draw (SUSLIK_DRAWINGS). */
  constructor ({ store, bridge, enabled = false }) {
    this.store = store;
    this.bridge = bridge;
    this.enabled = enabled;
  }

  /** → { ok }: whether the answer of this run in this session is drawn. */
  ask ({ sessionKey = '', runId = '' } = {}) {
    return { ok: this.enabled && this.drawn(String(sessionKey || ''), String(runId || '')) };
  }

  drawn (key, runId) {
    if (!key || SHARED_KEY.test(key)) return false;
    const chat = this.store.chatByKey(key) || this.store.db.prepare('SELECT * FROM chats WHERE lower(session_key) = lower(?)').get(key);
    if (!chat || chat.deleted) return false;
    if (chat.origin === 'app' && !TELEGRAM_KEY.test(key)) return true;
    return this.bridge?.mirror ? this.bridge.mirror.isAppRun(chat.id, runId) : startedInApp(this.store.db, chat.id, runId);
  }
}
