// SPDX-License-Identifier: AGPL-3.0-only

// Background work: sub-agents the bot starts for a chat ("it's running, I'll send the file").
//
// The bot hands long work to sub-agents (sessions_spawn): sessions `agent:<id>:subagent:<uuid>` whose `spawnedBy`
// is the chat's session, or another such sub-agent (nested work belongs to the same chat). OpenClaw publishes their
// roster rows as `sessions.changed` (label, model, thinking level, status, tokens, last error) and their live work as
// `session.tool` / `agent` / `chat` events once subscribed. This module turns that into one small snapshot per
// sub-agent for the chat's devices: title, model, status, the current step, steps, elapsed time, result summary and
// the files it wrote. Never a transcript: no tool output, no command text, no reasoning beyond one short sentence
// (labels are sanitized by activity.js), nothing for another account's chats.
//
// Snapshots are stored (background_work) so a reopened app, a restarted gateway and the chat's history still show
// the work; a running one is checked against OpenClaw again whenever the gateway (re)connects.
import crypto from 'node:crypto';
import { hiddenPath, sanitizeLabel, thinkingSummary, toolStep } from './activity.js';
import { answerAsText } from './answer-text.js';

const MAX_STEPS = 30;
const MAX_FILES = 5;
const MAX_HELPERS = 8;
/** Live step changes go out at most this often per item (status changes go at once). */
const EMIT_EVERY_MS = 1000;
/**
 * A sub-agent that yielded (sessions_yield: waits for its own helpers) reads "done" in the roster until its next
 * turn starts. It is still working: it stays running while its helpers run, and this long after they finished.
 */
const YIELD_GRACE_MS = 2 * 60_000;
/** What the roster says → what the app shows. */
const STATUS = { running: 'running', done: 'done', failed: 'failed', timeout: 'failed', error: 'failed', killed: 'cancelled', cancelled: 'cancelled', aborted: 'cancelled' };
/** Files worth naming as what the work produced (a written note, a deck, a table…), never code or config. */
const DOC_EXT = /\.(md|markdown|txt|pdf|docx?|pptx?|key|xlsx?|csv|html?|rtf|odt|pages|numbers|png|jpe?g|svg)$/i;

/** Stable public id of a sub-agent session (its key never leaves the gateway). */
export function workId (sessionKey) {
  return 'bg_' + crypto.createHash('sha256').update(String(sessionKey)).digest('hex').slice(0, 16);
}

/** "claude-fable-5-2" → "Fable 5.2", "anthropic/claude-opus-5-5" → "Opus 5.5"; other ids as they are. */
export function modelLabel (model) {
  const id = String(model || '').split('/').pop().trim();
  if (!id) return '';
  const m = id.match(/^claude-([a-z]+)-(\d+(?:-\d+)*)(?:-\d{8})?$/i);
  if (m) return `${m[1][0].toUpperCase()}${m[1].slice(1)} ${m[2].replace(/-/g, '.')}`;
  return id;
}

/** The task title: the label the bot gave the spawn, else the first line of its task, else a plain name. */
export function workTitle ({ label, task } = {}) {
  const fromLabel = sanitizeLabel(label, 60);
  if (fromLabel) return fromLabel;
  const line = String(task || '').split('\n').map((s) => s.replace(/^[#>*\-\s]+/, '').trim()).find(Boolean) || '';
  return sanitizeLabel(line, 60) || 'Background task';
}

/** A short, safe summary of what the work reported back: its first sentences, ≤ 200 characters. */
export function resultSummary (text) {
  const plain = answerAsText(text)
    .replace(/```[\s\S]*?(```|$)/g, ' ')
    .replace(/^\s*MEDIA:\s*\S+\s*$/gm, ' ')
    .replace(/^\s{0,3}(#{1,6}|[-*+]|\d+\.)\s+/gm, '')
    .replace(/\*\*([^*]+)\*\*|__([^_]+)__/g, '$1$2')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    // A file name in code marks is the word itself ("wrote `deck.md`"); code and paths still go.
    .replace(/`([\w][\w .,-]{0,60})`/g, '$1')
    .replace(/\s+/g, ' ')
    .trim();
  if (!plain) return '';
  // Brackets left empty or gaping by a removed path: "( and four backups)" → "(and four backups)".
  return sanitizeLabel(plain, 200).replace(/\(\s*\)/g, '').replace(/\(\s+/g, '(').replace(/\s+\)/g, ')').replace(/\s{2,}/g, ' ').trim();
}

/** A produced file's own name ("…/out/Project A material.md" → "Project A material.md"), '' for anything else. */
export function producedFileName (path) {
  const p = String(path || '');
  if (!p || hiddenPath(p)) return '';
  const base = p.split(/[\\/]/).filter(Boolean).pop() || '';
  if (!DOC_EXT.test(base) || base.startsWith('.')) return '';
  const ext = base.match(DOC_EXT)[0];
  const stem = sanitizeLabel(base.slice(0, -ext.length).replace(/_+/g, ' '), 60, { capitalize: false });
  return stem ? stem + ext.toLowerCase() : '';
}

export class BackgroundTracker {
  /**
   * @param store      Store (db.js): chats and the background_work table
   * @param request    (method, params) → Promise: OpenClaw requests
   * @param emit       (snapshot, userId) → void: one item changed
   * @param chatChanged (chatId) → void: a chat's running count changed
   * @param textOf     (message) → visible text of a `chat` event's message (bridge.extractText)
   * @param filesOf    (message, userId) → [{fileId, name}] files attached to a final message
   */
  constructor ({ store, request, emit = () => {}, chatChanged = () => {}, textOf = () => '', filesOf = () => [], now = () => Date.now(), log = () => {}, emitEveryMs = EMIT_EVERY_MS, yieldGraceMs = YIELD_GRACE_MS }) {
    this.store = store;
    this.db = store.db;
    this.request = request;
    this.emitSnapshot = emit;
    this.chatChanged = chatChanged;
    this.textOf = textOf;
    this.filesOf = filesOf;
    this.now = now;
    this.log = log;
    this.emitEveryMs = emitEveryMs;
    this.yieldGraceMs = yieldGraceMs;
    /** session key → item (every item loaded or seen since start) */
    this.items = new Map();
    this.byId = new Map();
    /** child session key → {label, task} from the parent's sessions_spawn call, until the child's row arrives */
    this.spawnMeta = new Map();
    /** `${sessionKey}|${toolCallId}` → {label, task} of a sessions_spawn call still running */
    this.spawnCalls = new Map();
    this.timers = new Map();
    this.load();
  }

  // --- state ---

  load () {
    for (const r of this.db.prepare("SELECT * FROM background_work WHERE status = 'running' OR ended_at >= ?").all(this.now() - 7 * 86_400_000)) {
      let d = {};
      try { d = JSON.parse(r.data); } catch { /* rebuilt below */ }
      const item = this.blank({ key: r.session_key, chatId: r.chat_id, userId: r.user_id, parentKey: r.parent_key || null, startedAt: r.started_at });
      Object.assign(item, {
        title: d.title || item.title, titleFromLabel: !!d.titleFromLabel, model: d.model || '', thinking: d.thinking || '',
        status: r.status, endedAt: r.ended_at ?? null, runId: d.runId || null, tokens: d.tokens || null,
        result: d.result || null, error: d.error || null, files: d.result?.files || [],
        steps: (d.ownSteps || []).map((s) => ({ ...s })), stepCount: d.ownStepCount || 0,
      });
      this.items.set(item.key, item);
      this.byId.set(item.id, item);
    }
  }

  blank ({ key, chatId, userId, parentKey, startedAt }) {
    return {
      key, id: workId(key), chatId, userId, parentKey: parentKey || null,
      title: 'Background task', titleFromLabel: false, model: '', thinking: '', status: 'running',
      startedAt: startedAt ?? this.now(), endedAt: null, runId: null, tokens: null, result: null, error: null, files: [],
      steps: [], stepCount: 0, byTool: new Map(), thinkingStep: null, yielded: false, lastText: '', lastFiles: [],
      lastEmit: 0, rowStatus: 'running', rowEndedAt: null, subscribed: false,
    };
  }

  isTracked (key) {
    return this.items.has(key);
  }

  children (item) {
    return [...this.items.values()].filter((i) => i.parentKey === item.key);
  }

  descendants (item, out = []) {
    for (const c of this.children(item)) {
      out.push(c);
      this.descendants(c, out);
    }
    return out;
  }

  ancestors (item) {
    const out = [];
    let p = item.parentKey && this.items.get(item.parentKey);
    while (p && out.length < 16) {
      out.push(p);
      p = p.parentKey && this.items.get(p.parentKey);
    }
    return out;
  }

  /** Running: itself, or any helper of its still at work. */
  effectiveStatus (item) {
    if (item.status === 'running') return 'running';
    return this.descendants(item).some((d) => d.status === 'running') ? 'running' : item.status;
  }

  /** The chat a sub-agent spawned by `spawnedBy` works for: {chatId, userId, parentKey} or null. */
  owner (spawnedBy) {
    if (!spawnedBy) return null;
    const parent = this.items.get(spawnedBy);
    if (parent) return { chatId: parent.chatId, userId: parent.userId, parentKey: parent.key };
    const chat = this.store.chatByKey(spawnedBy);
    if (!chat || chat.deleted) return null;
    return { chatId: chat.id, userId: chat.user_id, parentKey: null };
  }

  // --- roster rows (sessions.changed, sessions.list, sessions.describe) ---

  /** A session row; returns the item when it is (now) tracked. */
  sessionRow (row) {
    const key = row?.key;
    if (!key) return null;
    let item = this.items.get(key);
    let fresh = false;
    if (!item) {
      const own = this.owner(row.spawnedBy);
      if (!own) return null;
      // Only work that is going (or just ended) is news: an old finished helper seen in a list stays out.
      const active = row.status === 'running' || !!row.hasActiveRun || (Array.isArray(row.activeRunIds) && row.activeRunIds.length > 0);
      if (!active && STATUS[row.status] && !((Number(row.endedAt) || 0) >= this.now() - 10 * 60_000)) return null;
      item = this.blank({ key, ...own, startedAt: Number(row.createdAt) || Number(row.startedAt) || this.now() });
      const meta = this.spawnMeta.get(key) || {};
      this.spawnMeta.delete(key);
      item.title = workTitle({ label: row.label || meta.label, task: meta.task });
      item.titleFromLabel = !!(row.label || meta.label);
      this.items.set(key, item);
      this.byId.set(item.id, item);
      this.subscribe(item);
      this.log(`background: ${item.id} for chat ${item.chatId}${item.parentKey ? ' (nested)' : ''}`);
      fresh = true;
    }
    if (row.label && !item.titleFromLabel) {
      item.title = workTitle({ label: row.label });
      item.titleFromLabel = true;
    }
    if (row.model) item.model = String(row.model);
    if (row.thinkingLevel) item.thinking = String(row.thinkingLevel);
    const tokens = {};
    for (const [k, f] of [['total', 'totalTokens'], ['output', 'outputTokens']]) if (Number.isFinite(row[f])) tokens[k] = row[f];
    if (Object.keys(tokens).length) item.tokens = { ...item.tokens, ...tokens };
    if (typeof row.lastRunError === 'string' && row.lastRunError) item.error = this.failedWith(item, row.lastRunError);
    const running = row.status === 'running' || !!row.hasActiveRun || (Array.isArray(row.activeRunIds) && row.activeRunIds.length > 0);
    const status = running ? 'running' : STATUS[row.status];
    if (status) this.rowStatus(item, status, Number(row.endedAt) || null);
    if (fresh) this.statusChanged(item);
    else this.changed(item, { now: true });
    return item;
  }

  /** The raw error goes to the log; the app shows a plain reason (a model's or a library's words are not his). */
  failedWith (item, raw) {
    this.log(`background: ${item.id} failed: ${shortError(raw)}`);
    return FAILED_REASON;
  }

  rowStatus (item, status, endedAt) {
    item.rowStatus = status;
    item.rowEndedAt = endedAt;
    if (status === 'running') {
      this.clearGrace(item);
      if (item.status !== 'running') {
        item.status = 'running';
        item.endedAt = null;
        item.result = null;
        this.statusChanged(item);
      }
      return;
    }
    // A sub-agent waiting for its own helpers is still at work.
    if (item.yielded && status === 'done') {
      this.armGrace(item);
      return;
    }
    this.finish(item, status, endedAt);
  }

  armGrace (item) {
    if (this.timers.has(item.key)) return;
    const check = () => {
      this.timers.delete(item.key);
      if (item.status !== 'running' || item.rowStatus === 'running') return;
      if (this.descendants(item).some((d) => d.status === 'running')) {
        this.timers.set(item.key, setTimeout(check, this.yieldGraceMs));
        this.timers.get(item.key).unref?.();
        return;
      }
      item.yielded = false;
      this.finish(item, item.rowStatus, item.rowEndedAt);
    };
    const t = setTimeout(check, this.yieldGraceMs);
    t.unref?.();
    this.timers.set(item.key, t);
  }

  clearGrace (item) {
    clearTimeout(this.timers.get(item.key));
    this.timers.delete(item.key);
  }

  finish (item, status, endedAt) {
    this.clearGrace(item);
    if (item.status === status && item.endedAt) return;
    const at = endedAt || this.now();
    this.closeThinking(item, at);
    for (const s of item.steps) {
      if (!s.endedAt) {
        s.endedAt = at;
        s.status = status === 'failed' ? 'failed' : 'done';
      }
    }
    item.status = status;
    item.endedAt = at;
    if (status === 'done') {
      item.error = null;
      const summary = resultSummary(item.lastText);
      const files = mergeFiles(item.lastFiles, item.files);
      item.result = summary || files.length ? { summary, files } : null;
    } else if (status === 'cancelled') {
      item.error = null;
    } else if (!item.error) {
      item.error = status === 'failed' ? FAILED_REASON : null;
    }
    this.statusChanged(item);
  }

  statusChanged (item) {
    this.changed(item, { now: true });
    this.chatChanged(item.chatId);
  }

  // --- live events of a tracked sub-agent (session.tool, agent, chat) ---

  onEvent (name, p) {
    const item = this.items.get(p?.sessionKey);
    if (!item) return false;
    const d = p.data && typeof p.data === 'object' ? p.data : {};
    const at = Number(p.ts) || this.now();
    if (name === 'session.tool' || (name === 'agent' && p.stream === 'tool')) {
      // Both streams carry the same call; the first one seen counts (keyed by toolCallId).
      if (d.phase === 'start') this.toolStart(item, d, at);
      else if (d.phase === 'result' || d.phase === 'end') this.toolEnd(item, d, at);
    } else if (name === 'agent' && p.stream === 'thinking') {
      if (typeof d.text === 'string') this.thinking(item, d.text, at);
    } else if (name === 'agent' && p.stream === 'lifecycle') {
      if (d.phase === 'start') {
        if (p.runId) item.runId = p.runId;
        item.yielded = false;
        this.rowStatus(item, 'running', null);
      }
    } else if (name === 'chat') {
      if (p.runId) item.runId = p.runId;
      if (p.state === 'final' && p.message) {
        const text = this.textOf(p.message);
        if (text.trim()) item.lastText = text;
        const files = this.filesOf(p.message, item.userId) || [];
        if (files.length) item.lastFiles = files;
      } else if (p.state === 'error' && p.errorMessage) {
        item.error = this.failedWith(item, p.errorMessage);
      }
    }
    return true;
  }

  /** sessions_spawn calls of a chat's session or a tracked sub-agent: the child's label and task, before its row. */
  noteSpawn (name, p) {
    const d = p?.data;
    if (name !== 'session.tool' && !(name === 'agent' && p?.stream === 'tool')) return;
    if (!d || String(d.name || '').toLowerCase() !== 'sessions_spawn' || !p.sessionKey) return;
    if (!this.items.has(p.sessionKey) && !this.store.chatByKey(p.sessionKey)) return;
    const k = `${p.sessionKey}|${d.toolCallId || ''}`;
    if (d.phase === 'start' && d.args && typeof d.args === 'object') {
      if (this.spawnCalls.size > 50) this.spawnCalls.delete(this.spawnCalls.keys().next().value);
      this.spawnCalls.set(k, { label: typeof d.args.label === 'string' ? d.args.label : '', task: typeof d.args.task === 'string' ? d.args.task : '' });
      return;
    }
    if (d.phase !== 'result' && d.phase !== 'end') return;
    const call = this.spawnCalls.get(k);
    const child = d.result?.details?.childSessionKey;
    if (!call || typeof child !== 'string') return;
    this.spawnCalls.delete(k);
    const item = this.items.get(child);
    if (item) {
      if (!item.titleFromLabel) {
        item.title = workTitle(call);
        item.titleFromLabel = !!call.label;
        this.changed(item, { now: true });
      }
      return;
    }
    this.spawnMeta.set(child, call);
    if (this.spawnMeta.size > 50) this.spawnMeta.delete(this.spawnMeta.keys().next().value);
  }

  toolStart (item, d, at) {
    const key = String(d.toolCallId || `${d.name}:${item.steps.length}`);
    if (item.byTool.has(key)) return;
    const parent = d.parentToolCallId ? item.byTool.get(String(d.parentToolCallId)) : null;
    const name = String(d.name || '').toLowerCase();
    const args = d.args && typeof d.args === 'object' ? d.args : {};
    if (name === 'write' || name === 'edit' || name === 'apply_patch') {
      const file = producedFileName(args.path ?? args.file_path);
      if (file && !item.files.some((f) => f.name === file)) item.files = [...item.files, { name: file }].slice(-MAX_FILES);
    }
    // A tool called inside a titled exec (code mode) is part of that step.
    if (parent && parent.titled) {
      item.byTool.set(key, { nested: true });
      return;
    }
    this.closeThinking(item, at);
    const { kind, label } = toolStep(d.name, args);
    const titled = /^(exec|bash)$/i.test(String(d.name)) && !!sanitizeLabel(args.title);
    const s = { id: `s${++item.stepCount}`, kind, label, titled, startedAt: at, endedAt: null, status: 'running' };
    item.byTool.set(key, s);
    this.addStep(item, s);
    this.changed(item);
  }

  toolEnd (item, d, at) {
    const name = String(d.name || '').toLowerCase();
    if (name === 'sessions_yield' && d.result?.details?.status === 'yielded') item.yielded = true;
    const s = item.byTool.get(String(d.toolCallId || ''));
    if (!s || s.nested || s.endedAt) return;
    s.endedAt = at;
    s.status = d.isError === true ? 'failed' : 'done';
    this.changed(item);
  }

  thinking (item, text, at) {
    let s = item.thinkingStep;
    if (!s) {
      s = { id: `s${++item.stepCount}`, kind: 'thinking', label: 'Thinking', summary: '', startedAt: at, endedAt: null, status: 'running' };
      item.thinkingStep = s;
      this.addStep(item, s);
      this.changed(item);
    }
    const summary = thinkingSummary(text);
    if (summary && summary !== s.summary) {
      s.summary = summary;
      this.changed(item);
    }
  }

  closeThinking (item, at) {
    const s = item.thinkingStep;
    if (!s) return;
    s.endedAt = at;
    s.status = 'done';
    item.thinkingStep = null;
  }

  addStep (item, s) {
    item.steps.push(s);
    if (item.steps.length > MAX_STEPS) item.steps.splice(0, item.steps.length - MAX_STEPS);
    if (item.byTool.size > 400) item.byTool = new Map([...item.byTool].slice(-100));
  }

  // --- snapshots ---

  /** The app's view of one item (see docs/API.md, "Background work"). */
  snapshot (item) {
    const desc = this.descendants(item);
    const status = this.effectiveStatus(item);
    const steps = [
      ...item.steps.map((s) => stepJson(s, null)),
      ...desc.flatMap((h) => h.steps.map((s) => stepJson(s, h.title))),
    ].sort((a, b) => a.startedAt - b.startedAt).slice(-MAX_STEPS);
    const live = steps.filter((s) => s.status === 'running');
    const current = status === 'running' ? (live.at(-1) || steps.at(-1) || null) : null;
    const endedAt = status === 'running' ? null : Math.max(item.endedAt || 0, ...desc.map((h) => h.endedAt || 0)) || item.endedAt;
    return {
      id: item.id,
      chatId: item.chatId,
      parentId: item.parentKey ? workId(item.parentKey) : null,
      runId: item.runId,
      title: item.title,
      model: item.model || null,
      modelLabel: modelLabel(item.model) || null,
      thinking: item.thinking || null,
      status,
      startedAt: item.startedAt,
      endedAt,
      elapsedMs: Math.max(0, (endedAt ?? this.now()) - item.startedAt),
      step: current ? { kind: current.kind, label: current.label, ...(current.summary ? { summary: current.summary } : {}), ...(current.helper ? { helper: current.helper } : {}) } : null,
      stepCount: item.stepCount + desc.reduce((n, h) => n + h.stepCount, 0),
      steps,
      helpers: desc.slice(0, MAX_HELPERS).map((h) => ({ id: h.id, title: h.title, status: this.effectiveStatus(h) })),
      tokens: item.tokens,
      result: status === 'done' ? item.result : null,
      error: status === 'failed' ? item.error : null,
      canCancel: status === 'running',
    };
  }

  /** Something about the item changed: tell its devices (now, or throttled for steps), store it, and its ancestors. */
  changed (item, { now = false } = {}) {
    for (const it of [item, ...this.ancestors(item)]) this.push(it, now);
  }

  push (item, now) {
    const fire = () => {
      clearTimeout(this.timers.get(`emit:${item.key}`));
      this.timers.delete(`emit:${item.key}`);
      item.lastEmit = this.now();
      const snap = this.snapshot(item);
      // The same state again (OpenClaw sends a row several times per change): nothing to tell.
      const { elapsedMs, ...state } = snap;
      const sig = JSON.stringify(state);
      if (sig === item.lastSig) return;
      item.lastSig = sig;
      this.save(item, snap);
      this.emitSnapshot(snap, item.userId);
    };
    if (now) return fire();
    const k = `emit:${item.key}`;
    if (this.timers.has(k)) return;
    const wait = Math.max(0, this.emitEveryMs - (this.now() - item.lastEmit));
    if (!wait) return fire();
    const t = setTimeout(fire, wait);
    t.unref?.();
    this.timers.set(k, t);
  }

  save (item, snap) {
    const data = JSON.stringify({
      ...snap, titleFromLabel: item.titleFromLabel,
      ownSteps: item.steps.map((s) => stepJson(s, null)), ownStepCount: item.stepCount, result: item.result, error: item.error,
    });
    this.db.prepare(`INSERT INTO background_work (id, session_key, chat_id, user_id, parent_key, status, started_at, ended_at, data)
      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
      ON CONFLICT(id) DO UPDATE SET status = excluded.status, ended_at = excluded.ended_at, data = excluded.data`)
      .run(item.id, item.key, item.chatId, item.userId, item.parentKey || '', item.status, item.startedAt, item.endedAt, data);
  }

  // --- queries ---

  /** Items of an account: everything running, and what finished in the last `sinceMs`. */
  recent (userId, { sinceMs = 24 * 3_600_000 } = {}) {
    const from = this.now() - sinceMs;
    return [...this.items.values()]
      .filter((i) => i.userId === userId && this.liveChat(i.chatId))
      .map((i) => this.snapshot(i))
      .filter((s) => s.status === 'running' || (s.endedAt ?? 0) >= from)
      .sort((a, b) => a.startedAt - b.startedAt);
  }

  /** A chat's items, newest `limit` top-level ones and their helpers, oldest first (any age). */
  forChat (chatId, { limit = 20 } = {}) {
    const roots = this.db.prepare("SELECT session_key FROM background_work WHERE chat_id = ? AND parent_key = '' ORDER BY started_at DESC LIMIT ?").all(chatId, limit);
    const out = [];
    for (const { session_key: key } of roots.reverse()) {
      const item = this.items.get(key) || this.stored(key);
      if (!item) continue;
      out.push(this.items.has(key) ? this.snapshot(item) : item);
      for (const h of this.items.has(key) ? this.descendants(item) : []) out.push(this.snapshot(h));
    }
    return out;
  }

  /** A stored snapshot that is no longer in memory (older than a week). */
  stored (key) {
    const r = this.db.prepare('SELECT data FROM background_work WHERE session_key = ?').get(key);
    if (!r) return null;
    try {
      const { titleFromLabel, ownSteps, ownStepCount, ...snap } = JSON.parse(r.data);
      return { ...snap, canCancel: false };
    } catch { return null; }
  }

  /** Top-level items of a chat still at work (the chat list's "working in background…"). */
  runningCount (chatId) {
    let n = 0;
    for (const i of this.items.values()) if (i.chatId === chatId && !i.parentKey && this.effectiveStatus(i) === 'running') n++;
    return n;
  }

  liveChat (chatId) {
    const c = this.store.chatById(chatId);
    return !!c && !c.deleted;
  }

  item (id, userId) {
    const item = this.byId.get(String(id));
    if (!item || (userId != null && item.userId !== userId) || !this.liveChat(item.chatId)) return null;
    return item;
  }

  // --- control ---

  /** Stop: the item and its helpers still running (helpers first). Returns the snapshot. */
  async cancel (id, userId) {
    const item = this.item(id, userId);
    if (!item) return null;
    const targets = [...this.descendants(item).reverse(), item].filter((i) => i.status === 'running' || i.yielded);
    for (const t of targets) {
      try {
        await this.request('sessions.abort', { key: t.key });
      } catch (e) {
        this.log(`background: stop ${t.id}: ${e.message}`);
        if (t === item) throw e;
      }
    }
    return this.snapshot(item);
  }

  // --- (re)connect ---

  subscribe (item) {
    if (item.subscribed) return;
    item.subscribed = true;
    Promise.resolve()
      .then(() => this.request('sessions.messages.subscribe', { key: item.key }))
      .catch((e) => {
        item.subscribed = false;
        this.log(`background: subscribe ${item.id}: ${e.message}`);
      });
  }

  /** OpenClaw (re)connected: subscriptions again, work started meanwhile, work that ended meanwhile. */
  async reconcile () {
    for (const i of this.items.values()) i.subscribed = false;
    const seen = new Set();
    try {
      const r = await this.request('sessions.list', { activeOnly: true, limit: 200 });
      const rows = (r?.sessions || []).filter((s) => s?.spawnedBy).sort((a, b) => (a.spawnDepth ?? 0) - (b.spawnDepth ?? 0));
      for (let pass = 0; pass < 3; pass++) {
        for (const row of rows) if (!seen.has(row.key) && this.sessionRow(row)) seen.add(row.key);
      }
    } catch (e) {
      this.log(`background: active list: ${e.message}`);
    }
    for (const item of [...this.items.values()]) {
      if (item.status !== 'running' || seen.has(item.key)) continue;
      try {
        const r = await this.request('sessions.describe', { key: item.key });
        const row = r?.session ?? r;
        if (row?.key) this.sessionRow({ ...row, key: item.key });
        else this.finish(item, 'failed', null);
      } catch (e) {
        if (/not.?found|unknown session/i.test(e.message)) {
          item.error = 'It was lost when the bot restarted';
          this.finish(item, 'failed', null);
        } else this.log(`background: describe ${item.id}: ${e.message}`);
      }
    }
    for (const item of this.items.values()) if (this.effectiveStatus(item) === 'running') this.subscribe(item);
  }

  stop () {
    for (const t of this.timers.values()) clearTimeout(t);
    this.timers.clear();
  }
}

function stepJson (s, helper) {
  return {
    id: s.id, kind: s.kind, label: s.label, ...(s.summary ? { summary: s.summary } : {}), ...(helper ? { helper } : s.helper ? { helper: s.helper } : {}),
    startedAt: s.startedAt, endedAt: s.endedAt ?? null, status: s.status,
  };
}

function mergeFiles (attached, written) {
  const out = [];
  for (const f of [...(attached || []), ...(written || [])]) {
    if (!f?.name || out.some((o) => o.name === f.name)) continue;
    out.push(f.fileId ? { name: f.name, fileId: f.fileId } : { name: f.name });
  }
  return out.slice(0, MAX_FILES);
}

/** One line of why it failed, without paths, keys or URLs. */
const FAILED_REASON = 'It stopped with an error. Ask the assistant what went wrong, or try again.';

function shortError (text) {
  const line = String(text || '').replace(/\\(.)/g, '$1').split(/\n| \| /)[0];
  return sanitizeLabel(line, 120) || 'It stopped with an error';
}
