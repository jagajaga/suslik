// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { ActivityTracker, KINDS, noteName, sanitizeLabel, thinkingSummary, toolStep } from '../src/activity.js';
import { openDb, Store } from '../src/db.js';
import { Bridge } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

// --- labels ---

test('exec steps use their human title, as a command: no kind guessed from its words', () => {
  assert.deepEqual(toolStep('exec', { title: 'Search memory for Hale/Northwind context', command: 'rg -n Hale /vault' }),
    { kind: 'command', label: 'Search memory for Hale/Northwind context' });
  assert.deepEqual(toolStep('exec', { title: 'Read the dinner note', code: 'fs.readFileSync(x)' }), { kind: 'command', label: 'Read the dinner note' });
  assert.deepEqual(toolStep('exec', { title: 'Check the OAuth token scope' }), { kind: 'command', label: 'Check the OAuth token scope' }, 'words about secrets are not secrets');
  assert.deepEqual(toolStep('exec', { title: 'Check gmail.py for unread' }), { kind: 'command', label: 'Check gmail for unread' });
  // No title: never the command itself.
  assert.deepEqual(toolStep('exec', { command: 'cat ~/.openclaw/credentials/x.token' }), { kind: 'command', label: 'Running a command' });
});

test('known tools read naturally', () => {
  assert.deepEqual(toolStep('memory_search', { query: 'Greg Hale dinner' }), { kind: 'memory', label: 'Searching memory for “Greg Hale dinner”' });
  assert.deepEqual(toolStep('read', { path: '/vault/People/Person B.md' }), { kind: 'note', label: 'Reading “Person B”' });
  assert.deepEqual(toolStep('web_search', { query: 'nightfall launch' }), { kind: 'browse', label: 'Searching the web for “nightfall launch”' });
  assert.deepEqual(toolStep('web_fetch', { url: 'https://www.example.com/a/b?token=x' }), { kind: 'browse', label: 'Reading example.com' });
  assert.deepEqual(toolStep('browser', { action: 'open', targetUrl: 'https://news.ycombinator.com/item?id=1' }), { kind: 'browse', label: 'Browsing news.ycombinator.com' });
  assert.deepEqual(toolStep('sessions_spawn', { label: 'research', task: 'a long private brief' }), { kind: 'agent', label: 'Starting a helper: Research' });
  assert.deepEqual(toolStep('sessions_yield', {}), { kind: 'wait', label: 'Waiting for results' });
  assert.deepEqual(toolStep('process', { action: 'poll', sessionId: 'abc' }), { kind: 'wait', label: 'Checking on a background task' });
  assert.deepEqual(toolStep('graph-tools__ask', { question: 'who is Bryan' }), { kind: 'memory', label: 'Searching memory for “who is Bryan”' });
  assert.deepEqual(toolStep('some_new_tool', {}), { kind: 'tool', label: 'Using some new tool' });
  for (const name of ['exec', 'read', 'process', 'web_search', 'sessions_spawn', 'x']) assert.ok(KINDS.includes(toolStep(name, {}).kind));
});

test('labels never carry paths, secrets, commands, addresses or long ids', () => {
  const nasty = [
    ['exec', { title: 'cat /home/node/.openclaw/credentials/suslik-notify.token' }],
    ['exec', { title: 'Run curl -H Authorization=Bearer sk-abcdef1234567890abcdef https://api.x.com/v1/keys' }],
    ['exec', { title: 'Mail ars@example.com about `rm -rf ~/x` with $API_KEY' }],
    ['exec', { title: 'Open ~/notes/private/plan.md and ./run.sh --force' }],
    ['exec', { title: 'Check C:\\Users\\me\\secret.txt' }],
    ['read', { path: '/home/node/.openclaw/credentials/suslik-notify.token' }],
    ['read', { path: '/home/node/.openclaw/workspace/.secrets/plan.md' }],
    ['write', { path: '/etc/app/.env', content: 'TOKEN=abc' }],
    ['memory_search', { query: 'token ghp_1234567890abcdefghijklmnop' }],
  ];
  for (const [name, args] of nasty) {
    const { label } = toolStep(name, args);
    assert.ok(label.length > 0 && label.length <= 64, label);
    assert.doesNotMatch(label, /\/|\\|~|\.token|\.env|sk-|ghp_|@|\$|rm -rf|--force|Authorization|Bearer|secret|password|credential/i, `${name}: ${label}`);
  }
  assert.equal(sanitizeLabel('List files in /tmp and ~ too'), 'List files in and too');
  assert.equal(noteName('/vault/.private/a.md'), '', 'hidden below the vault');
  assert.equal(noteName('~/.ssh/notes.md'), '', 'hidden');
  assert.equal(noteName('/home/node/.openclaw/workspace/out/Plan.md'), 'Plan', 'the workspace itself sits in a hidden directory');
  assert.equal(noteName('/x/run.sh'), '');
  assert.equal(noteName('Real Meetings/2026-10-30 Dinner with Charles.md'), '2026-10-30 Dinner with Charles');
});

test('labels are one short line, cut at a word', () => {
  const long = sanitizeLabel('Search every meeting transcript from October and November for the word Nightfall and its variants');
  assert.ok(long.length <= 64);
  assert.match(long, /…$/);
  assert.doesNotMatch(long, /\s…$/);
  assert.equal(sanitizeLabel('line one\nline two'), 'Line one line two');
  assert.equal(sanitizeLabel(''), '');
});

test('thinking summary: first sentence, owner-facing, short, sanitized', () => {
  assert.equal(thinkingSummary('The user wants to know about the dinner with Charles. Let me search memory.'), 'You want to know about the dinner with Charles');
  assert.equal(thinkingSummary("The user's question is about Nightfall. More."), 'Your question is about Nightfall');
  assert.equal(thinkingSummary('The user is asking about X. Then'), 'You are asking about X');
  assert.equal(thinkingSummary('I should check /vault/People/Bryan.md first.'), 'I should check first');
  assert.equal(thinkingSummary('**Planning the search**\n\nI will look'), 'Planning the search');
  assert.equal(thinkingSummary('Let me'), '', 'nothing until a sentence is there');
  const s = thinkingSummary('A'.repeat(10) + ' ' + 'word '.repeat(60) + '.');
  assert.ok(s.length <= 90);
});

// --- tracker ---

function tracker () {
  let t = 1000;
  const out = [];
  const tr = new ActivityTracker({ now: () => t, emit: (s) => out.push(s), thinkingEveryMs: 0 });
  return { tr, out, at: (v) => { t = v; } };
}

test('a turn: thinking, a titled exec with a nested tool, answer, finish', () => {
  const { tr, out, at } = tracker();
  tr.start('r1', 7, 1000);
  at(1500);
  tr.thinking('r1', 7, 'Let me');
  tr.thinking('r1', 7, 'Let me check memory for this. Then answer.');
  at(2000);
  tr.toolStart('r1', 7, { toolCallId: 'c1', name: 'exec', args: { title: 'Search memory for Charles', code: 'x' } });
  tr.toolStart('r1', 7, { toolCallId: 'c2', parentToolCallId: 'c1', name: 'memory_search', args: { query: 'Charles' } });
  at(5000);
  tr.toolEnd('r1', { toolCallId: 'c2' });
  tr.toolEnd('r1', { toolCallId: 'c1' });
  at(6000);
  tr.answering('r1', 7);
  at(9000);
  const fin = tr.finish('r1', { messageId: 42 });
  assert.equal(fin.phase, 'done');
  assert.equal(fin.active, false);
  assert.equal(fin.messageId, 42);
  assert.equal(fin.thoughtMs, 5000, 'thought until the answer began');
  assert.deepEqual(fin.steps.map((s) => [s.kind, s.label, s.summary ?? null, s.status]), [
    ['thinking', 'Thinking', 'Let me check memory for this', 'done'],
    ['command', 'Search memory for Charles', null, 'done'],
  ], 'the nested memory_search is part of the titled exec');
  assert.equal(fin.steps[0].endedAt, 2000, 'thinking ends when the tool starts');
  const answering = out.find((s) => s.phase === 'answering');
  assert.ok(answering && answering.active);
  // Every snapshot is plain data: no raw args, titles, ids of nested calls.
  for (const s of out) assert.doesNotMatch(JSON.stringify(s), /"args"|"code"|"query"|titled|nested/);
  assert.equal(tr.finish('r1'), null, 'finishing twice is a no-op');
});

test('a failed tool is marked failed; an untitled exec keeps nested steps', () => {
  const { tr } = tracker();
  tr.toolStart('r2', 1, { toolCallId: 'a', name: 'exec', args: { command: 'x' } });
  tr.toolStart('r2', 1, { toolCallId: 'b', parentToolCallId: 'a', name: 'web_search', args: { query: 'q' } });
  tr.toolEnd('r2', { toolCallId: 'b', isError: true });
  const snap = tr.finish('r2');
  assert.deepEqual(snap.steps.map((s) => s.status), ['done', 'failed']);
});

// --- bridge: live only ---

test('bridge forwards activity to the account only, stores nothing, mirrors nothing, pushes nothing', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  const mirrored = [];
  bridge.mirror = new Proxy({}, { get: (_, k) => (...a) => { mirrored.push(k); return k === 'attach' ? a[0] : null; } });
  const acts = [];
  const msgs = [];
  bridge.on('activity', (a, userId) => acts.push({ a, userId }));
  bridge.on('message', (m) => msgs.push(m));
  oc.connect();
  await settle();
  const chat = store.createChat({ sessionKey: 'agent:main:dashboard:x', title: 't', origin: 'app' });
  const key = chat.session_key;
  const before = store.db.prepare('SELECT COUNT(*) n FROM messages').get().n;
  oc.push('chat', { runId: 'run1', sessionKey: key, state: 'status', phase: 'preparing_workspace' });
  oc.push('agent', { runId: 'run1', sessionKey: key, stream: 'lifecycle', ts: 10, data: { phase: 'start', startedAt: 10 } });
  oc.push('agent', { runId: 'run1', sessionKey: key, stream: 'thinking', ts: 20, data: { text: 'The user wants the dinner notes. Searching.', delta: 'x' } });
  oc.push('session.tool', { runId: 'run1', sessionKey: key, stream: 'tool', ts: 30, label: 'session row', data: { phase: 'start', name: 'exec', toolCallId: 't1', args: { title: 'Search memory for dinner', code: 'secret code' } } });
  oc.push('session.tool', { runId: 'run1', sessionKey: key, stream: 'tool', ts: 40, data: { phase: 'result', name: 'exec', toolCallId: 't1', result: { content: [{ type: 'text', text: 'TOOL OUTPUT' }] } } });
  // A heartbeat run and another session's events are ignored.
  oc.push('agent', { runId: 'hb', sessionKey: key, stream: 'thinking', isHeartbeat: true, data: { text: 'Heartbeat. Check.' } });
  oc.push('session.tool', { runId: 'other', sessionKey: 'agent:main:unknown', stream: 'tool', data: { phase: 'start', name: 'exec', toolCallId: 'z', args: { title: 'x' } } });
  assert.equal(store.db.prepare('SELECT COUNT(*) n FROM messages').get().n, before, 'steps are not messages');
  assert.equal(msgs.length, 0);
  oc.push('chat', { runId: 'run1', sessionKey: key, state: 'delta', deltaText: 'Here', message: { role: 'assistant', content: [{ type: 'text', text: 'Here' }] } });
  oc.push('chat', { runId: 'run1', sessionKey: key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: 'Here you go' }] } });
  await settle();
  assert.ok(acts.length >= 4);
  assert.ok(acts.every(({ a, userId }) => a.chatId === chat.id && a.runId === 'run1' && userId === 1));
  const last = acts.at(-1).a;
  assert.equal(last.phase, 'done');
  const reply = store.db.prepare("SELECT id FROM messages WHERE chat_id = ? AND role = 'assistant'").get(chat.id);
  assert.equal(last.messageId, reply.id, 'the steps belong to the reply');
  assert.deepEqual(last.steps.map((s) => s.label), ['Thinking', 'Search memory for dinner']);
  assert.equal(last.steps[0].summary, 'You want the dinner notes');
  assert.ok(acts.some(({ a }) => a.phase === 'answering'));
  const wire = JSON.stringify(acts);
  assert.doesNotMatch(wire, /secret code|TOOL OUTPUT|session row|Heartbeat/);
  assert.ok(!mirrored.some((k) => /activity|step/i.test(String(k))), 'the Telegram mirror is never told');
  assert.deepEqual(bridge.activity.current([chat.id]).map((a) => a.phase), ['done'], 'a socket opened right after sees the final state');
  assert.deepEqual(bridge.activity.current([999]), []);
});

// --- runs whose end is lost (owner: old chats said "thinking…" after restarts) ---

test('a run with no event for staleMs ends; one still sending events does not', () => {
  const { tr, out, at } = tracker();
  tr.start('quiet', 1, 1000);
  tr.start('busy', 2, 1000);
  at(1000 + 29 * 60_000);
  tr.toolStart('busy', 2, { toolCallId: 'x', name: 'web_search', args: { query: 'q' } });
  at(1000 + 30 * 60_000);
  assert.deepEqual(tr.current([1, 2]).map((a) => [a.chatId, a.active]), [[1, false], [2, true]]);
  assert.equal(out.at(-1).chatId, 1, 'connected apps are told the quiet run ended');
  assert.equal(out.at(-1).active, false);
});

test('a lifecycle end with no chat final ends the run after the grace period', async () => {
  const tr = new ActivityTracker({ emit: () => {}, thinkingEveryMs: 0, endGraceMs: 5 });
  tr.start('internal', 3);
  tr.ended('internal');
  assert.equal(tr.current([3])[0].active, true, 'the chat final normally follows: no early end');
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(tr.current([3])[0].active, false);
});

test('bridge: OpenClaw going away ends the runs at work and their typing', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  const acts = [];
  const typing = [];
  bridge.on('activity', (a) => acts.push(a));
  bridge.on('typing', (t) => typing.push(t));
  oc.connect();
  await settle();
  const chat = store.createChat({ sessionKey: 'agent:main:dashboard:y', title: 't', origin: 'app' });
  oc.push('chat', { runId: 'cut', sessionKey: chat.session_key, state: 'status' });
  oc.push('agent', { runId: 'cut', sessionKey: chat.session_key, stream: 'thinking', ts: 20, data: { text: 'Looking.' } });
  await settle();
  assert.equal(bridge.activity.current([chat.id])[0].active, true);
  oc.disconnect();
  await settle();
  assert.equal(acts.at(-1).active, false, 'apps are told the run ended');
  assert.deepEqual(typing.at(-1), { chatId: chat.id, active: false });
  assert.deepEqual(bridge.activity.current([chat.id]).map((a) => a.active), [false], 'an app connecting later sees it ended');
  // The run going on after a reconnect does not bring "thinking…" back.
  oc.connect();
  oc.push('agent', { runId: 'cut', sessionKey: chat.session_key, stream: 'thinking', ts: 30, data: { text: 'Still looking.' } });
  await settle();
  assert.equal(bridge.activity.current([chat.id])[0].active, false);
});

test('Codex live rows fill missing steps, keep public commentary, and never leak tool data', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  const snapshots = [];
  bridge.on('activity', (a) => snapshots.push(a));
  oc.connect();
  await settle();
  const sessionKey = 'agent:main:dashboard:codex';
  const chat = store.createChat({ sessionKey, title: 'Widgets', origin: 'app' });
  const other = store.createChat({ sessionKey: 'agent:main:dashboard:other', title: 'Other', origin: 'app' });
  const runId = 'running';
  const call = {
    role: 'assistant', __openclaw: { runId },
    content: [
      { type: 'thinking', thinking: 'PRIVATE', text: 'PRIVATE' },
      { type: 'reasoning', text: 'PRIVATE' },
      { type: 'text', text: 'Creating a game. PRIVATE', textSignature: '{"phase":"commentary"}' },
      { type: 'toolCall', id: 'tool-a', name: 'openclaw_direct.suslik_widget', arguments: { html: 'PRIVATE' } },
    ],
  };
  const result = { role: 'toolResult', toolCallId: 'tool-a', isError: true, content: [{ type: 'text', text: 'PRIVATE' }] };
  const live = (message, extra) => oc.push('session.message', { sessionKey, message, ...extra });
  live(call);
  assert.equal(snapshots.length, 0, 'transcript rows cannot create runs');
  oc.push('chat', { runId, sessionKey, state: 'status' });
  live(call, { isHeartbeat: true });
  live(call, { sessionKey: other.session_key });
  live(call, { runId: 'wrong' });
  live({ ...call, __openclaw: {} });
  oc.histories.set(sessionKey, [call]);
  await bridge.syncChat(chat);
  assert.equal(snapshots.length, 1, 'no steps from sync, other chats, unknown runs or heartbeats');
  live(call);
  assert.deepEqual(snapshots.at(-1).steps.map((s) => s.summary || s.label), ['Creating a game', 'Creating a widget']);
  oc.push('agent', { sessionKey, runId, stream: 'tool', data: { phase: 'start', toolCallId: 'tool-a', name: 'suslik_widget' } });
  live(result, { runId });
  live(call);
  assert.equal(snapshots.at(-1).steps.at(-1).status, 'failed');
  oc.push('session.tool', { sessionKey, runId, data: { phase: 'start', toolCallId: 'tool-b', name: 'exec', args: { title: 'Retry the widget' } } });
  live({ ...call, content: [call.content[2], { type: 'toolCall', id: 'tool-b', name: 'exec', arguments: { title: 'PRIVATE' } }] });
  assert.equal(snapshots.at(-1).steps.at(-1).label, 'Retry the widget');
  live({ ...call, content: [{ type: 'toolCall', id: 'tool-c', name: 'exec', arguments: { title: 'PRIVATE' } }] });
  assert.equal(snapshots.at(-1).steps.at(-1).label, 'Running a command');
  assert.equal(store.db.prepare('SELECT COUNT(*) n FROM messages').get().n, 0);
  oc.push('chat', { sessionKey, runId, state: 'final', message: { role: 'assistant', content: 'Finished' } });
  const done = snapshots.at(-1);
  assert.equal(done.phase, 'done');
  assert.ok(done.messageId);
  assert.equal(done.steps.length, 4, 'one step per tool even when both projections arrive');
  assert.doesNotMatch(JSON.stringify(snapshots), /PRIVATE|tool-a|arguments/);
  live(call);
  assert.equal(snapshots.at(-1), done, 'late transcript rows cannot reopen a finished run');
});

test('native Codex shows setup and public notes before a tool, even without signed commentary rows', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig() });
  const snapshots = [];
  bridge.on('activity', (a) => snapshots.push(a));
  const sessionKey = 'agent:main:dashboard:native';
  const chat = store.createChat({ sessionKey });
  const turn = { sessionKey, runId: 'native' };
  const emit = (stream, data, extra = {}) => oc.push('agent', { ...turn, stream, data, ...extra });
  const note = { source: 'codex-app-server', kind: 'preamble', itemId: 'n1', phase: 'update', progressText: 'Checking the widget. PRIVATE', title: 'PRIVATE' };
  const steps = () => snapshots.at(-1).steps.map((s) => s.summary || s.label);
  oc.push('chat', { ...turn, state: 'status' });
  emit('codex_app_server.lifecycle', { phase: 'startup' });
  emit('codex_app_server.lifecycle', { phase: 'thread_ready' });
  emit('item', { ...note, kind: 'reasoning' });
  emit('item', { ...note, source: 'unknown' });
  emit('item', note, { isHeartbeat: true });
  emit('item', note, { sessionKey: store.createChat({ sessionKey: sessionKey + '-other' }).session_key });
  emit('item', { ...note, progressText: 'Check' });
  assert.deepEqual(steps(), ['Starting Codex']);
  emit('item', note);
  emit('item', { ...note, phase: 'end' });
  assert.deepEqual(steps(), ['Starting Codex', 'Checking the widget']);
  emit('tool', { phase: 'start', toolCallId: 'tool', name: 'exec', args: { title: 'Test widget' } });
  emit('item', { ...note, phase: 'end' });
  emit('tool', { phase: 'result', toolCallId: 'tool' });
  emit('item', { ...note, itemId: 'n2', phase: 'end', progressText: 'Проверяю результат' });
  assert.deepEqual(steps(), ['Starting Codex', 'Checking the widget', 'Test widget', 'Проверяю результат']);
  assert.deepEqual(snapshots.at(-1).steps.map((s) => s.status), ['done', 'done', 'done', 'running']);
  assert.equal(bridge.activity.current([chat.id])[0].steps.length, 4);
  oc.push('chat', { ...turn, state: 'final', message: { role: 'assistant', content: 'Ready' } });
  emit('item', { ...note, itemId: 'late' });
  assert.equal(snapshots.at(-1).phase, 'done');
  assert.ok(snapshots.at(-1).messageId);
  assert.ok(!JSON.stringify(snapshots).includes('PRIVATE'));
});

test('Codex preambles stay in activity through live delivery, final and history replay', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig() });
  oc.connect();
  await settle();
  const sessionKey = 'agent:main:dashboard:notes';
  const chat = store.createChat({ sessionKey });
  const turn = { sessionKey, runId: 'native' };
  const sent = [];
  bridge.on('message', (m) => sent.push(m.text));
  const history = [];
  oc.push('chat', { ...turn, state: 'status' });
  for (const [itemId, text] of [['one', 'Checking the calendar.'], ['two', 'Comparing times.']]) {
    const note = {
      role: 'assistant', content: [{ type: 'text', text }], stopReason: 'stop',
      openclawStreamFallback: { source: 'segment', itemId, replacementText: text },
      __openclaw: { id: itemId, runId: turn.runId },
    };
    history.push(note);
    oc.push('agent', { ...turn, stream: 'item', data: { phase: 'end', source: 'codex-app-server', kind: 'preamble', itemId, progressText: text } });
    oc.push('session.message', { ...turn, message: note });
    oc.push('chat', { ...turn, state: 'delta', message: note });
  }
  assert.deepEqual(sent, []);
  const answer = { role: 'assistant', content: [{ type: 'text', text: 'Tuesday works.' }], __openclaw: { id: 'answer', runId: turn.runId, runTerminal: true } };
  oc.push('chat', { ...turn, state: 'delta', message: answer });
  oc.push('session.message', { ...turn, message: answer });
  oc.push('chat', { ...turn, state: 'final', message: answer });
  oc.histories.set(sessionKey, [...history, answer]);
  await bridge.syncChat(chat);
  await bridge.resyncChat(chat.id);
  const rows = store.messagesBefore(chat.id, Number.MAX_SAFE_INTEGER, 30);
  assert.deepEqual(rows.map(m => m.text), ['Tuesday works.']);
  assert.ok(sent.length && sent.every(m => m === 'Tuesday works.'));
  const [activity] = bridge.activity.current([chat.id]);
  assert.deepEqual(activity.steps.map(s => s.summary), ['Checking the calendar', 'Comparing times']);
  assert.equal(activity.messageId, rows[0].id);
});
