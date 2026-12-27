// SPDX-License-Identifier: AGPL-3.0-only

// In-process stand-in for OpenClawClient: records requests, answers like the real gateway
// (shapes captured from OpenClaw 2026.10.6), and lets tests push events.
import { EventEmitter } from 'node:events';

export class FakeOpenClaw extends EventEmitter {
  constructor () {
    super();
    this.ready = false;
    this.status = 'connecting';
    this.calls = [];
    this.sessions = [];
    this.histories = new Map();
    this.nextSession = 1;
    this.failSend = null;
    /** Refuse requests while not ready (the real client does). */
    this.strict = true;
  }

  connect () {
    this.ready = true;
    this.status = 'ready';
    this.emit('ready', {});
  }

  /** OpenClaw going away (stopped, restarting): like OpenClawClient's socket drop. */
  disconnect () {
    const was = this.ready;
    this.ready = false;
    this.status = 'connecting';
    if (was) this.emit('down');
  }

  push (event, payload) {
    this.emit('event', event, payload);
  }

  async request (method, params = {}) {
    // Like OpenClawClient.request: nothing goes out while the socket is down.
    if (!this.ready && this.strict) throw Object.assign(new Error('OpenClaw is not connected'), { code: 'UNAVAILABLE' });
    this.calls.push({ method, params });
    switch (method) {
      case 'openclaw.approval.list':
      case 'exec.approval.list':
      case 'plugin.approval.list':
        return [];
      case 'approval.resolve':
        return { applied: true };
      case 'sessions.subscribe':
        return { subscribed: true };
      case 'sessions.messages.subscribe':
        return { subscribed: true, key: params.key };
      case 'sessions.list':
        // activeOnly: the running ones (sub-agents included); excludeSubagents leaves them out.
        if (params.activeOnly) return { sessions: (this.active || []), count: (this.active || []).length, hasMore: false };
        return { sessions: this.sessions, count: this.sessions.length, hasMore: false };
      case 'chat.history': {
        // Newest `limit` rows, `offset` rows back from the newest (OpenClaw 2026.11: nextOffset pages further back).
        const all = this.histories.get(params.sessionKey) || [];
        const end = all.length - (Number(params.offset) || 0);
        const messages = end > 0 ? all.slice(Math.max(0, end - params.limit), end) : [];
        return { sessionKey: params.sessionKey, sessionId: 'sid-' + params.sessionKey, messages, hasMore: end - messages.length > 0, nextOffset: (Number(params.offset) || 0) + messages.length };
      }
      case 'sessions.create': {
        if (this.failCreateKey && params.key) throw Object.assign(new Error(this.failCreateKey), { code: this.failCreateCode || 'INVALID_REQUEST' });
        // A requested key is adopted as is (the real gateway does the same); otherwise a dashboard key.
        const key = params.key || `agent:main:dashboard:fake-${this.nextSession++}`;
        // fork: the child starts with the parent's transcript (copied rows get new ids here).
        if (params.fork && params.parentSessionKey) {
          this.histories.set(key, (this.histories.get(params.parentSessionKey) || []).map((r, i) => ({ ...r, __openclaw: { ...r.__openclaw, id: `fork-${i}-${r.__openclaw?.id}` } })));
        }
        return { ok: true, key, sessionId: 'sid-' + key, runStarted: false };
      }
      case 'chat.send':
        if (this.failSend) throw Object.assign(new Error(this.failSend), { code: this.failSendCode || 'UNAVAILABLE' });
        if (this.onSend) await this.onSend(params);
        // OpenClaw runs a key once: the same idempotencyKey again is a duplicate, not a new turn.
        this.sentKeys ??= new Map();
        if (this.sentKeys.has(params.idempotencyKey)) return { runId: params.idempotencyKey, status: 'ok' };
        this.sentKeys.set(params.idempotencyKey, params.message);
        return { runId: params.idempotencyKey, status: 'started', messageSeq: 1 };
      case 'sessions.patch':
        return { ok: true, key: params.key };
      case 'sessions.delete':
        return { ok: true, key: params.key, deleted: true };
      case 'sessions.abort':
        return { ok: true, abortedRunId: null, status: 'aborted' };
      case 'sessions.describe': {
        const row = (this.described || {})[params.key];
        if (!row) throw Object.assign(new Error(`Session not found: ${params.key}`), { code: 'INVALID_REQUEST' });
        return { session: { key: params.key, ...row } };
      }
      // Automations (cron jobs): `cronJobs` as cron.list pages them; cron.update applies the patch (tidy.test.js).
      case 'cron.list': {
        const all = (this.cronJobs || []).filter((j) => params.includeDisabled !== false || j.enabled !== false);
        const off = Number(params.offset) || 0;
        const jobs = all.slice(off, off + (params.limit || 50));
        return { jobs, total: all.length, hasMore: off + jobs.length < all.length };
      }
      case 'cron.update': {
        if (this.failCronUpdate) throw Object.assign(new Error(this.failCronUpdate), { code: 'INVALID_REQUEST' });
        const j = (this.cronJobs || []).find((x) => x.id === params.id);
        if (!j) throw Object.assign(new Error('unknown cron job id: ' + params.id), { code: 'INVALID_REQUEST' });
        Object.assign(j, params.patch);
        return { ok: true, job: j };
      }
      default:
        throw Object.assign(new Error('unknown method ' + method), { code: 'INVALID_REQUEST' });
    }
  }
}

export function telegramThread (thread, { derivedTitle = 'Alice Example (@alice) id:1', updatedAt = Date.now() } = {}) {
  return {
    key: `agent:main:main:thread:1:${thread}`, kind: 'direct', classification: 'thread', channel: 'telegram',
    displayName: 'Alice Example (@alice) id:1', derivedTitle, updatedAt, sessionId: 'sid-' + thread,
  };
}

export function row (role, text, { id, runId, idempotencyKey, ts = Date.now(), blocks = false } = {}) {
  return {
    role,
    content: blocks ? [{ type: 'thinking', thinking: 'hmm' }, { type: 'text', text }] : text,
    timestamp: ts,
    ...(idempotencyKey ? { idempotencyKey } : {}),
    __openclaw: { id, ...(runId ? { runId } : {}) },
  };
}
