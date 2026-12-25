// SPDX-License-Identifier: AGPL-3.0-only

// "Thinking steps": what the bot is doing during a turn, as short human labels for the app.
//
// OpenClaw streams a turn's work to operator connections: `session.tool` (tool start/update/result
// with the tool's name and sanitized arguments; the bot's exec calls carry a human `title`) and
// `agent` events (`stream: "thinking"` with the model's reasoning summary text, `lifecycle`,
// `item`). This module turns them into a small, sanitized step list per run. Nothing here is
// stored as a message, mirrored to Telegram or pushed: the bridge emits it as an `activity` event
// to live sockets only.
//
// What never leaves this module: command text, code, tool output, file paths (only a note's own
// name), URLs (only the host name), anything that looks like a key, token or e-mail address,
// and reasoning beyond one short sentence.

export const KINDS = ['thinking', 'memory', 'note', 'command', 'browse', 'agent', 'wait', 'tool'];
const MAX_LABEL = 64;
const MAX_SUMMARY = 90;
const MAX_STEPS = 40;

/** The bot's own places (its workspace, media and the vault; config.js sets them from the instance's settings). */
let ownRoots = ['/home/node/.openclaw/workspace', '/home/node/.openclaw/media', '/vault'];
export function setOwnRoots (roots) { ownRoots = [...new Set((roots || []).filter(Boolean).map((r) => String(r).replace(/\/+$/, '')))]; }

/**
 * A path that is hidden or inside a hidden directory below the bot's own places (".env", "~/.ssh/id_rsa",
 * "~/.openclaw/credentials/…"): where keys and configuration live. Never shown, not even its name. Structure only:
 * the bot's workspace may itself sit in a hidden directory, so what counts is the part below the deepest own place.
 */
export function hiddenPath (path) {
  const p = String(path || '');
  const root = ownRoots.filter((r) => p === r || p.startsWith(r + '/')).sort((a, b) => b.length - a.length)[0];
  const rest = root ? p.slice(root.length) : p;
  return rest.split(/[\\/]/).some((part) => part.length > 1 && part.startsWith('.') && part !== '..');
}

/** Plain-text cleanup shared by every label: no paths, URLs, flags, code, secrets; one line. */
export function sanitizeLabel (input, max = MAX_LABEL, { capitalize = true } = {}) {
  let s = String(input ?? '');
  s = s.replace(/[\u0000-\u001f\u007f]+/g, ' ');
  s = s.replace(/```[\s\S]*?(```|$)/g, ' ');
  s = s.replace(/`[^`]*`/g, ' ');
  // URLs → host name only.
  s = s.replace(/\b(?:https?|ftp|wss?):\/\/([^\s/?#:]+)[^\s]*/gi, (_, host) => host.replace(/^www\./, ''));
  s = s.replace(/\b[\w.+-]+@[\w-]+(\.[\w-]+)+\b/g, ' ');          // e-mail addresses
  s = s.replace(/(^|\s)(~\S*|\.{0,2}[\\/]\S*)/g, ' ');                // absolute, home, relative paths
  s = s.replace(/\S*\\\S*/g, ' ');                                  // Windows paths, escapes
  // "Hale/Northwind" stays; "dir/sub/file", "dir/file.md" go.
  s = s.replace(/\S*\/\S*/g, (w) => (/\/.*\//.test(w) || /\.[a-z0-9]{1,6}\b/i.test(w) || /^[^/]*[:.]/.test(w) ? ' ' : w));
  s = s.replace(/(^|\s)--?[a-z][\w-]*(=\S*)?/gi, ' ');              // command-line flags
  s = s.replace(/\b[\w.-]+=\S*/g, ' ');                              // KEY=value
  s = s.replace(/\$\{?[A-Z_][A-Z0-9_]*\}?/g, ' ');                   // $VARS
  s = s.replace(/\b(?=[A-Za-z0-9_-]{20,}\b)(?=[^\s]*\d)[A-Za-z0-9_-]+\b/g, ' '); // ids, hashes, keys
  s = s.replace(/\b[0-9a-f]{12,}\b/gi, ' ');
  s = s.replace(/(^|\s)\.[\w.-]+/g, ' ');                           // hidden files: .env, .pem
  s = s.replace(/[|&;<>{}[\]$*^\\]+/g, ' ');                         // shell / code punctuation
  // A script or data file reads as its name: "gmail.py" → "gmail".
  s = s.replace(/\b([\w-]+)\.(py|sh|js|mjs|cjs|ts|json|jsonl|ya?ml|toml|sqlite|db|csv|log|txt|md|html?)\b/gi, '$1');
  s = s.replace(/\s+([,.;:!?…])/g, '$1').replace(/\s{2,}/g, ' ').trim();
  s = s.replace(/^[\s,.;:–—-]+|[\s,;:–—-]+$/g, '');
  if (!s) return '';
  if (capitalize) s = s[0].toLocaleUpperCase() + s.slice(1);
  if (s.length > max) {
    const cut = s.slice(0, max - 1);
    const space = cut.lastIndexOf(' ');
    s = (space > max * 0.6 ? cut.slice(0, space) : cut).replace(/[\s,.;:–—-]+$/, '') + '…';
  }
  return s;
}

/** A short quoted fragment of a search query or name, or '' when nothing safe is left. */
function quoted (value, max = 36) {
  const q = sanitizeLabel(value, max, { capitalize: false });
  return q ? ` “${q}”` : '';
}

const forQ = (value) => {
  const q = quoted(value);
  return q ? ` for${q}` : '';
};

/** A note's own name ("Real Meetings/2026-10-30 Dinner.md" → "2026-10-30 Dinner"); '' for anything secret-looking. */
export function noteName (path) {
  const p = String(path || '');
  if (!p || hiddenPath(p)) return '';
  const base = p.split(/[\\/]/).filter(Boolean).pop() || '';
  if (!/\.(md|markdown|txt|pdf|docx?)$/i.test(base)) return '';
  const name = base.replace(/\.[^.]+$/, '').replace(/[_]+/g, ' ').trim();
  return sanitizeLabel(name.replace(/[\\/]/g, ' '), 40);
}

function host (url) {
  try {
    return new URL(String(url)).hostname.replace(/^www\./, '');
  } catch {
    return '';
  }
}

/**
 * Kind and label of one tool call: friendly text for every known tool, the exec call's own
 * human title when it has one. Never the command, code or output.
 */
export function toolStep (name, args) {
  const a = args && typeof args === 'object' ? args : {};
  const tool = String(name || '').trim();
  const lower = tool.toLowerCase();
  const step = (kind, label) => ({ kind, label: sanitizeLabel(label) || fallbackLabel(kind) });
  switch (lower) {
    case 'suslik_widget':
    case 'openclaw.suslik_widget':
    case 'openclaw_direct.suslik_widget':
      return step('tool', 'Creating a widget');
    case 'exec_command':
    case 'functions.exec':
    case 'exec':
    case 'bash': {
      // The bot's own title says what the command does; the kind stays a command (no guessing from its words).
      const title = sanitizeLabel(a.title);
      if (title) return { kind: 'command', label: title };
      return step('command', 'Running a command');
    }
    case 'process': {
      const action = String(a.action || '').toLowerCase();
      if (action === 'kill' || action === 'stop') return step('command', 'Stopping a background task');
      if (action === 'write' || action === 'send-keys' || action === 'paste') return step('command', 'Answering a running command');
      if (action === 'list') return step('wait', 'Checking background tasks');
      return step('wait', 'Checking on a background task');
    }
    case 'memory_search':
    case 'memory_get':
      return step('memory', `Searching memory${forQ(a.query)}`);
    case 'sessions_search':
      return step('memory', `Searching past chats${forQ(a.query)}`);
    case 'sessions_history':
      return step('memory', 'Reading a past chat');
    case 'sessions_list':
      return step('memory', 'Looking through chats');
    case 'read': {
      const nm = noteName(a.path ?? a.file_path);
      return nm ? step('note', `Reading “${nm}”`) : step('note', 'Reading a file');
    }
    case 'write': {
      const nm = noteName(a.path ?? a.file_path);
      return nm ? step('note', `Writing “${nm}”`) : step('note', 'Writing a file');
    }
    case 'edit':
    case 'apply_patch': {
      const nm = noteName(a.path ?? a.file_path);
      return nm ? step('note', `Editing “${nm}”`) : step('note', 'Editing a file');
    }
    case 'ls':
    case 'glob':
    case 'grep':
    case 'find':
      return step('note', 'Looking through files');
    case 'pdf':
      return step('note', 'Reading a PDF');
    case 'view_image':
    case 'image':
      return step('note', 'Looking at an image');
    case 'skills_read':
      return step('tool', `Reading the${quoted(a.name, 30)} skill`.replace(/the skill$/, 'a skill'));
    case 'skills_search':
      return step('tool', 'Looking for a skill');
    case 'web_search':
      return step('browse', `Searching the web${forQ(a.query)}`);
    case 'web_fetch': {
      const h = host(a.url);
      return step('browse', h ? `Reading ${h}` : 'Reading a web page');
    }
    case 'browser': {
      const h = host(a.targetUrl ?? a.url);
      return step('browse', h ? `Browsing ${h}` : 'Using the browser');
    }
    case 'computer':
      return step('browse', 'Using the computer');
    case 'sessions_spawn':
    case 'subagents':
    case 'spawn_agent': {
      const label = sanitizeLabel(a.label ?? a.title, 40);
      return step('agent', label ? `Starting a helper: ${label}` : 'Starting a helper agent');
    }
    case 'sessions_send':
    case 'agents_send':
      return step('agent', 'Messaging a helper agent');
    case 'agents_list':
      return step('agent', 'Looking at helper agents');
    case 'sessions_yield':
    case 'agents_wait':
    case 'wait':
    case 'collab.wait':
      return step('wait', 'Waiting for results');
    case 'message':
    case 'conversations_send':
      return step('tool', 'Sending a message');
    case 'conversations_list':
      return step('memory', 'Looking through conversations');
    case 'automations':
    case 'cron':
      return step('tool', 'Setting up an automation');
    default:
      break;
  }
  // The memory servers' tools (graph-tools, graphiti): a search when asked something, else memory work.
  const ask = a.question ?? a.query;
  if (/^graph(iti|-tools)__/.test(lower)) return step('memory', ask != null ? `Searching memory${forQ(ask)}` : 'Using memory');
  if (a.query != null) return step('memory', `Searching${forQ(a.query)}`);
  const words = sanitizeLabel(tool.replace(/^[a-z0-9-]+__/i, '').replace(/[_.-]+/g, ' ').toLocaleLowerCase(), 30);
  return step('tool', words ? `Using ${words.toLocaleLowerCase()}` : 'Using a tool');
}

function fallbackLabel (kind) {
  return {
    thinking: 'Thinking', memory: 'Searching memory', note: 'Reading a note', command: 'Running a command',
    browse: 'Browsing', agent: 'Asking a helper agent', wait: 'Waiting', tool: 'Using a tool',
  }[kind] || 'Working';
}

/**
 * One short line from the model's reasoning summary: its first sentence, in the owner's terms
 * ("The user wants…" → "You want…"), sanitized and capped. '' when there is no sentence yet.
 */
export function thinkingSummary (text, complete = false) {
  const t = String(text || '').replace(/\*\*([^*]+)\*\*/g, '$1').trim();
  if (!t) return '';
  // A heading line ("**Planning the search**") is the summary itself.
  const firstLine = t.split('\n').map((l) => l.trim()).find(Boolean) || '';
  let sentence = firstLine.match(/^.*?[.!?…](?=\s|$)/)?.[0] || '';
  if (!sentence) {
    if (!complete && firstLine.length < 40 && !t.includes('\n')) return ''; // still arriving
    sentence = firstLine;
  }
  sentence = sentence
    .replace(/^The user's\b/, 'Your').replace(/\bthe user's\b/g, 'your')
    .replace(/^The user is\b/, 'You are').replace(/\bthe user is\b/g, 'you are')
    .replace(/^The user (\w+?)s\b/, (_, v) => `You ${v}`)
    .replace(/^The user\b/, 'You').replace(/\bthe user\b/g, 'you')
    .replace(/[.!]$/, '');
  return sanitizeLabel(sentence, MAX_SUMMARY);
}

/**
 * Steps of the turns running now, per run. Snapshots are small and complete, so the app just
 * replaces what it shows. Finished runs are kept briefly so a socket opened right after still sees
 * the final "thought for" state.
 *
 * A run whose end never arrives must not stay "thinking…" for ever (owner: chats last
 * active days ago said "thinking…" after restarts): it ends when OpenClaw's connection drops
 * ([stopAll]), shortly after its lifecycle ends without a chat final ([ended]), and after
 * [staleMs] with no event at all.
 */
export class ActivityTracker {
  constructor ({ now = () => Date.now(), emit = () => {}, thinkingEveryMs = 600, endGraceMs = 30_000, staleMs = 30 * 60_000 } = {}) {
    this.now = now;
    this.emitSnapshot = emit;
    this.thinkingEveryMs = thinkingEveryMs;
    this.endGraceMs = endGraceMs;
    this.staleMs = staleMs;
    /** runId → run state */
    this.runs = new Map();
    this.timers = new Map();
  }

  run (runId, chatId, at) {
    let r = this.runs.get(runId);
    if (!r) {
      r = { runId, chatId, startedAt: at ?? this.now(), endedAt: null, answerAt: null, phase: 'working', steps: [], byTool: new Map(), thinking: null, lastEmit: 0, messageId: null, seenAt: 0 };
      this.runs.set(runId, r);
    }
    r.seenAt = this.now();
    return r;
  }

  snapshot (r) {
    const steps = r.steps.slice(-MAX_STEPS).map((s) => ({
      id: s.id, kind: s.kind, label: s.label, ...(s.summary ? { summary: s.summary } : {}),
      startedAt: s.startedAt, endedAt: s.endedAt, status: s.status,
    }));
    return {
      chatId: r.chatId, runId: r.runId, phase: r.phase, active: r.phase !== 'done',
      startedAt: r.startedAt, endedAt: r.endedAt, answerAt: r.answerAt,
      thoughtMs: Math.max(0, (r.answerAt ?? r.endedAt ?? this.now()) - r.startedAt),
      messageId: r.messageId, steps,
    };
  }

  push (r, { soon = false } = {}) {
    const fire = () => {
      clearTimeout(this.timers.get(r.runId));
      this.timers.delete(r.runId);
      r.lastEmit = this.now();
      this.emitSnapshot(this.snapshot(r));
    };
    if (!soon) return fire();
    if (this.timers.has(r.runId)) return;
    const wait = Math.max(0, this.thinkingEveryMs - (this.now() - r.lastEmit));
    if (!wait) return fire();
    this.timers.set(r.runId, setTimeout(fire, wait));
  }

  closeThinking (r, at) {
    const s = r.thinking;
    if (!s) return;
    s.endedAt = at;
    s.status = 'done';
    r.thinking = null;
  }

  /** The turn started (lifecycle start or the first chat status). */
  start (runId, chatId, at) {
    if (this.runs.get(runId)?.phase === 'done') return;
    const fresh = !this.runs.has(runId);
    const r = this.run(runId, chatId, at);
    if (fresh) this.push(r);
  }

  /** Keep one setup step and one step per public Codex note, even when
   * updates repeat or the last update arrives after the tool starts. */
  codexProgress (runId, chatId, stream, data, at) {
    const r = this.runs.get(runId);
    if (!r || r.chatId !== chatId || r.phase !== 'working') return;
    if (stream === 'codex_app_server.lifecycle') {
      if (r.steps.length || !['startup', 'thread_ready', 'turn_starting'].includes(data.phase)) return;
      this.showSummary(r, 'Starting Codex', at);
      return;
    }
    const { itemId, progressText, phase } = data;
    if (!itemId || !['start', 'update', 'end'].includes(phase) || typeof progressText !== 'string') return;
    const step = r.steps.find((s) => s.itemId === itemId);
    if (step && step !== r.thinking) return;
    // Wait for a complete sentence or the end of a short note.
    const summary = thinkingSummary(progressText, phase === 'end');
    if (!summary) return;
    if (!step) this.closeThinking(r, at);
    this.showSummary(r, summary, at, itemId);
  }

  /** Reasoning text so far for the current thinking segment (cumulative, as OpenClaw sends it). */
  thinking (runId, chatId, text, at = this.now()) {
    const r = this.run(runId, chatId, at);
    if (r.phase === 'done') return;
    if (r.phase === 'answering') r.phase = 'working';
    this.showSummary(r, thinkingSummary(text), at);
  }

  /** A working note the model wrote beside a tool call: a step of its own, before that tool's when it already runs. */
  note (runId, chatId, text, toolCallId, at = this.now()) {
    const r = this.run(runId, chatId, at);
    if (r.phase === 'done') return;
    const summary = thinkingSummary(text, true);
    if (!summary || r.steps.some((s) => s.toolCallId && s.toolCallId === toolCallId)) return;
    const tool = r.byTool.get(String(toolCallId || ''));
    const i = tool ? r.steps.indexOf(tool) : -1;
    if (i < 0) this.closeThinking(r, at);
    const start = i < 0 ? at : tool.startedAt;
    r.steps.splice(i < 0 ? r.steps.length : i, 0, { id: `n${r.steps.length + 1}`, kind: 'thinking', label: 'Thinking', summary, toolCallId, startedAt: start, endedAt: start, status: 'done' });
    if (r.phase === 'answering') r.phase = 'working';
    this.push(r);
  }

  showSummary (r, summary, at, itemId) {
    let s = r.thinking;
    if (!s) {
      s = { id: `t${r.steps.length + 1}`, kind: 'thinking', label: 'Thinking', summary, itemId, startedAt: at, endedAt: null, status: 'running' };
      r.steps.push(s);
      r.thinking = s;
      this.push(r);
    }
    if (summary && summary !== s.summary) {
      s.summary = summary;
      this.push(r, { soon: true });
    }
  }

  toolStart (runId, chatId, { toolCallId, parentToolCallId, name, args }, at = this.now()) {
    const r = this.run(runId, chatId, at);
    if (r.phase === 'done') return;
    const key = String(toolCallId || `${name}:${r.steps.length}`);
    if (r.byTool.has(key)) return;
    // A tool called from inside a titled exec (code mode) is part of that step, not a new one.
    const parent = parentToolCallId ? r.byTool.get(String(parentToolCallId)) : null;
    if (parent && parent.titled) {
      r.byTool.set(key, { nested: true, endedAt: null });
      return;
    }
    this.closeThinking(r, at);
    r.phase = 'working';
    const { kind, label } = toolStep(name, args);
    const titled = /^(exec|bash)$/i.test(String(name)) && !!sanitizeLabel(args?.title);
    const s = { id: `s${r.steps.length + 1}`, kind, label, titled, startedAt: at, endedAt: null, status: 'running' };
    r.byTool.set(key, s);
    r.steps.push(s);
    this.push(r);
  }

  toolEnd (runId, { toolCallId, isError }, at = this.now()) {
    const r = this.runs.get(runId);
    if (r) r.seenAt = this.now();
    const s = r?.byTool.get(String(toolCallId || ''));
    if (!s || s.nested || s.endedAt) return;
    s.endedAt = at;
    s.status = isError ? 'failed' : 'done';
    this.push(r);
  }

  /** Reply text started streaming: the live element goes away (steps stay for "Show steps"). */
  answering (runId, chatId, at = this.now()) {
    const r = this.runs.get(runId);
    if (r) r.seenAt = this.now();
    if (!r || r.phase !== 'working') return;
    this.closeThinking(r, at);
    r.phase = 'answering';
    if (r.answerAt == null) r.answerAt = at;
    this.push(r);
  }

  /** The turn ended; `messageId` is the reply the steps belong to. Returns the final snapshot. */
  finish (runId, { messageId = null, at = this.now() } = {}) {
    const r = this.runs.get(runId);
    if (!r || r.phase === 'done') return null;
    this.closeThinking(r, at);
    for (const s of r.steps) {
      if (!s.endedAt) {
        s.endedAt = at;
        s.status = 'done';
      }
    }
    r.phase = 'done';
    r.endedAt = at;
    r.messageId = messageId;
    this.push(r);
    // Kept a little while for late sockets, then forgotten (never stored).
    setTimeout(() => {
      if (this.runs.get(runId) === r) this.runs.delete(runId);
    }, 5 * 60_000).unref?.();
    return this.snapshot(r);
  }

  /**
   * The run's lifecycle ended (OpenClaw's `agent` lifecycle end or error). Its chat final normally follows at once
   * and finishes it with its reply; a run that never sends one (an internal run on the chat's session, a final lost
   * in a reconnect) is finished after [endGraceMs].
   */
  ended (runId) {
    const r = this.runs.get(runId);
    if (!r || r.phase === 'done') return;
    setTimeout(() => this.finish(runId), this.endGraceMs).unref?.();
  }

  /**
   * OpenClaw's connection dropped (it restarted, or the network did): the end events of the runs at work are lost, so
   * they end here. A run that goes on after the reconnect starts no new "thinking…" (its run id stays done).
   */
  stopAll (at = this.now()) {
    const stopped = [];
    for (const r of [...this.runs.values()]) if (r.phase !== 'done' && this.finish(r.runId, { at })) stopped.push(r.chatId);
    return stopped;
  }

  /** Runs with no event for [staleMs] end: nothing at work stays silent that long without its end being lost. */
  expire (at = this.now()) {
    for (const r of [...this.runs.values()]) if (r.phase !== 'done' && at - r.seenAt >= this.staleMs) this.finish(r.runId, { at });
  }

  /** Snapshots of runs still working, or finished in the last few minutes, for these chats. */
  current (chatIds) {
    this.expire();
    const want = new Set(chatIds);
    return [...this.runs.values()].filter((r) => want.has(r.chatId)).map((r) => this.snapshot(r));
  }
}
