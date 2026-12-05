// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { BackgroundTracker, modelLabel, producedFileName, resultSummary, workId, workTitle } from '../src/background.js';
import { openDb, Store } from '../src/db.js';
import { Bridge, extractText } from '../src/bridge.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw, row } from './fake-openclaw.js';

const tick = () => new Promise((r) => setTimeout(r, 0));
const settle = async () => { for (let i = 0; i < 20; i++) await tick(); };

const CHAT_KEY = 'agent:main:main:thread:100000001:108112';
const CHILD = 'agent:main:subagent:17bd65fc-5b33-423f-a785-bf0b5d9906ad';
const INNER = 'agent:main:subagent:63bb37b8-be17-417b-8b74-d669702e2443';

/** A roster row as OpenClaw 2026.11.4 sends it in sessions.changed (shape captured live, 2026-11-16). */
const subRow = (key, spawnedBy, extra = {}) => ({
  key, sessionKey: key, spawnedBy, parentSessionKey: spawnedBy, kind: 'spawn-child', spawnDepth: spawnedBy === CHAT_KEY ? 1 : 2,
  subagentRole: 'orchestrator', label: 'Project A research', status: 'running', hasActiveRun: true, activeRunIds: ['r1'],
  model: 'claude-fable-5-2', modelProvider: 'anthropic', thinkingLevel: 'high', createdAt: 1_000, startedAt: 1_000, ...extra,
});
const changed = (r) => ({ sessionKey: r.key, reason: 'send', ...r, session: { ...r } });
const tool = (key, phase, name, toolCallId, args, extra = {}) => ({ sessionKey: key, runId: 'r1', stream: 'tool', ts: extra.ts ?? 2_000, data: { phase, name, toolCallId, ...(args ? { args } : {}), ...extra.data } });

// --- labels ---

test('model, title, result and file names read naturally and safely', () => {
  assert.equal(modelLabel('claude-fable-5-2'), 'Fable 5.2');
  assert.equal(modelLabel('anthropic/claude-opus-5-5'), 'Opus 5.5');
  assert.equal(modelLabel('gpt-6'), 'gpt-6');
  assert.equal(modelLabel(''), '');
  assert.equal(workTitle({ label: 'Project A research', task: 'x' }), 'Project A research');
  assert.equal(workTitle({ task: '## Collect project material from /vault/Real Meetings\nThen…' }), 'Collect project material from Meetings');
  assert.equal(workTitle({}), 'Background task');
  assert.equal(resultSummary('**Done.** Collected 14 quotes from 9 meetings into `/home/node/.openclaw/workspace/out/deck.md`.\n\n- a\n- b'),
    'Done. Collected 14 quotes from 9 meetings into. a b');
  assert.ok(resultSummary('word '.repeat(100)).length <= 200);
  // Live, 2026-11-16: a listed path left "( and four backups)", the file name in code marks was dropped.
  assert.equal(resultSummary('I listed 5 entries (`/home/node/x/AGENTS.md` and four backups) and wrote `bg-live-check.md` with `ok`.'),
    'I listed 5 entries (and four backups) and wrote bg-live-check with ok.');
  assert.equal(resultSummary('Ran `rm -rf /tmp/x` then (/a/b/c) done'), 'Ran then done');
  assert.equal(producedFileName('/home/node/.openclaw/workspace/out/Project_A material.md'), 'Project A material.md');
  assert.equal(producedFileName('/x/deck.PPTX'), 'deck.pptx');
  for (const p of ['/x/run.sh', '/x/.env', '/vault/.secrets/plan.md', '/home/node/.config/a.txt', '/x/.hidden.md', '']) assert.equal(producedFileName(p), '', p);
  assert.match(workId(CHILD), /^bg_[0-9a-f]{16}$/);
  assert.equal(workId(CHILD), workId(CHILD));
});

// --- bridge: one task end to end ---

async function bridgeSetup () {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  bridge.background.emitEveryMs = 0;
  const bg = [];
  const chats = [];
  const msgs = [];
  bridge.on('background', (b, userId) => bg.push({ b, userId }));
  bridge.on('chat', (c, userId) => chats.push({ c, userId }));
  bridge.on('message', (m) => msgs.push(m));
  oc.connect();
  await settle();
  const chat = store.createChat({ sessionKey: CHAT_KEY, title: 'Project A', origin: 'app' });
  store.addMessage(chat.id, { role: 'user', text: 'collect project material' });
  return { store, oc, bridge, bg, chats, msgs, chat };
}

test('a sub-agent of a chat becomes its background task: title, model, steps, done with summary and file; never messages', async () => {
  const { store, oc, bridge, bg, chats, msgs, chat } = await bridgeSetup();
  const before = store.db.prepare('SELECT COUNT(*) n FROM messages').get().n;
  oc.push('sessions.changed', changed(subRow(CHILD, CHAT_KEY)));
  await settle();
  assert.ok(oc.calls.some((c) => c.method === 'sessions.messages.subscribe' && c.params.key === CHILD), 'its live events are subscribed');
  let b = bg.at(-1).b;
  assert.equal(bg.at(-1).userId, 1);
  assert.deepEqual([b.chatId, b.parentId, b.title, b.model, b.modelLabel, b.thinking, b.status, b.startedAt, b.canCancel],
    [chat.id, null, 'Project A research', 'claude-fable-5-2', 'Fable 5.2', 'high', 'running', 1_000, true]);
  assert.equal(chats.at(-1).c.backgroundRunning, 1, 'the chat list knows it works in the background');
  assert.equal(bridge.listChats(1).find((c) => c.id === chat.id).backgroundRunning, 1);

  oc.push('agent', { sessionKey: CHILD, runId: 'r1', stream: 'lifecycle', ts: 1_100, data: { phase: 'start' } });
  oc.push('agent', { sessionKey: CHILD, runId: 'r1', stream: 'thinking', ts: 1_200, data: { text: 'The user wants quotes from November meetings. Start with the 12th.' } });
  oc.push('session.tool', tool(CHILD, 'start', 'exec', 'c1', { title: 'Read meeting notes for 12 Nov', code: 'const secret = fs.readFileSync(x)' }, { ts: 2_000 }));
  oc.push('session.tool', tool(CHILD, 'start', 'read', 'c2', { path: '/vault/Real Meetings/2026-11-12 Meeting 1.md' }, { ts: 2_010, data: { parentToolCallId: 'c1' } }));
  oc.push('session.tool', tool(CHILD, 'result', 'read', 'c2', null, { ts: 2_500, data: { result: { content: [{ type: 'text', text: 'TRANSCRIPT TEXT' }] } } }));
  oc.push('session.tool', tool(CHILD, 'result', 'exec', 'c1', null, { ts: 2_600, data: { result: { content: [{ type: 'text', text: 'TOOL OUTPUT' }] } } }));
  oc.push('session.tool', tool(CHILD, 'start', 'write', 'c3', { path: '/home/node/.openclaw/workspace/out/Project A material.md', content: 'PRIVATE DRAFT' }, { ts: 3_000 }));
  oc.push('agent', { sessionKey: CHILD, runId: 'r1', stream: 'tool', ts: 3_000, data: { phase: 'start', name: 'write', toolCallId: 'c3' } });
  await settle();
  b = bg.at(-1).b;
  assert.equal(b.status, 'running');
  assert.deepEqual(b.step, { kind: 'note', label: 'Writing “Project A material”' }, 'the current step');
  assert.deepEqual(b.steps.map((s) => [s.kind, s.label, s.status]), [
    ['thinking', 'Thinking', 'done'],
    ['command', 'Read meeting notes for 12 Nov', 'done'],
    ['note', 'Writing “Project A material”', 'running'],
  ], 'a tool inside a titled exec is part of that step; the same call on two streams is one step');
  assert.equal(b.steps[0].summary, 'You want quotes from November meetings');
  assert.equal(b.stepCount, 3);

  // Its reply to the bot and its transcript rows are not the chat's messages.
  oc.push('chat', { sessionKey: CHILD, runId: 'r1', state: 'delta', deltaText: 'Collected', message: { role: 'assistant', content: [{ type: 'text', text: 'Collected' }] } });
  oc.push('session.message', { sessionKey: CHILD, message: row('assistant', 'RAW CHILD ROW', { id: 'x1', runId: 'r1' }) });
  oc.push('chat', { sessionKey: CHILD, runId: 'r1', state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: '**Done.** Collected 14 quotes from 9 meetings. Saved as /home/node/.openclaw/workspace/out/x.md' }] } });
  oc.push('sessions.changed', changed(subRow(CHILD, CHAT_KEY, { status: 'done', hasActiveRun: false, activeRunIds: [], endedAt: 1_081_000, totalTokens: 250469, outputTokens: 60933 })));
  await settle();
  assert.equal(store.db.prepare('SELECT COUNT(*) n FROM messages').get().n, before, 'no messages from the sub-agent');
  assert.equal(msgs.length, 0);
  b = bg.at(-1).b;
  assert.equal(b.status, 'done');
  assert.equal(b.endedAt, 1_081_000);
  assert.equal(b.elapsedMs, 1_080_000, '18 min');
  assert.equal(b.step, null);
  assert.equal(b.canCancel, false);
  assert.deepEqual(b.tokens, { total: 250469, output: 60933 });
  assert.deepEqual(b.result, { summary: 'Done. Collected 14 quotes from 9 meetings. Saved as', files: [{ name: 'Project A material.md' }] });
  assert.ok(b.steps.every((s) => s.status !== 'running'));
  const n = bg.length;
  oc.push('sessions.changed', changed(subRow(CHILD, CHAT_KEY, { status: 'done', hasActiveRun: false, activeRunIds: [], endedAt: 1_081_000, totalTokens: 250469, outputTokens: 60933, reason: 'subagent-status' })));
  await settle();
  assert.equal(bg.length, n, 'the same row again sends nothing');
  assert.equal(chats.at(-1).c.backgroundRunning, 0);
  const wire = JSON.stringify(bg);
  assert.doesNotMatch(wire, /TRANSCRIPT TEXT|TOOL OUTPUT|PRIVATE DRAFT|RAW CHILD ROW|const secret|subagent:|\/home\/|\/vault\//, 'no transcript, output, code, paths or session keys');

  // Kept: a reopened app gets it from the REST snapshot.
  assert.deepEqual(bridge.background.recent(1, { sinceMs: Infinity }).map((x) => [x.id, x.status]), [[b.id, 'done']]);
  assert.deepEqual(bridge.background.recent(1), [], 'finished over a day ago: only in the chat\'s own list');
  assert.deepEqual(bridge.chatBackground(chat.id, 1).items.map((x) => x.title), ['Project A research']);
  assert.deepEqual(bridge.background.recent(2), [], 'nothing for another account');
  assert.throws(() => bridge.chatBackground(chat.id, 2), /Chat not found/);
});

test('only sub-agents of a chat count: other sessions and the chat itself are left alone', async () => {
  const { oc, bg } = await bridgeSetup();
  oc.push('sessions.changed', changed(subRow('agent:main:subagent:aaaa', 'agent:main:cron:x')));
  oc.push('sessions.changed', changed({ ...subRow('agent:main:subagent:bbbb', null), spawnedBy: undefined }));
  oc.push('session.tool', tool('agent:main:subagent:aaaa', 'start', 'exec', 'z', { title: 'x' }));
  await settle();
  assert.equal(bg.length, 0);
});

test('a failed sub-agent says why in one safe line; a stopped one is cancelled; old finished ones are not news', async () => {
  const { oc, bg, bridge } = await bridgeSetup();
  oc.push('sessions.changed', changed(subRow(CHILD, CHAT_KEY)));
  oc.push('sessions.changed', changed(subRow(CHILD, CHAT_KEY, {
    status: 'failed', hasActiveRun: false, activeRunIds: [], endedAt: 4_000,
    lastRunError: "LLM request rejected: Claude Code 2\\.1\\.280 does not support this model; see https://docs.example.com/x?key=abc | 400",
  })));
  await settle();
  let b = bg.at(-1).b;
  assert.equal(b.status, 'failed');
  // the raw error stays in the log; the app gets a plain reason
  assert.equal(b.error, 'It stopped with an error. Ask the assistant what went wrong, or try again.');
  assert.doesNotMatch(b.error, /LLM|key=abc|400/);
  oc.push('sessions.changed', changed(subRow(INNER, CHAT_KEY, { label: 'Second try' })));
  await settle();
  const second = bg.at(-1).b;
  const stop = await bridge.cancelBackground(second.id, 1);
  assert.equal(stop.item.id, second.id);
  assert.deepEqual(oc.calls.filter((c) => c.method === 'sessions.abort').map((c) => c.params.key), [INNER]);
  await assert.rejects(bridge.cancelBackground(second.id, 2), /No such background task/);
  oc.push('sessions.changed', changed(subRow(INNER, CHAT_KEY, { label: 'Second try', status: 'killed', hasActiveRun: false, activeRunIds: [], endedAt: 5_000 })));
  await settle();
  b = bg.at(-1).b;
  assert.deepEqual([b.title, b.status, b.error, b.result, b.canCancel], ['Second try', 'cancelled', null, null, false]);
  const n = bg.length;
  oc.push('sessions.changed', changed(subRow('agent:main:subagent:old', CHAT_KEY, { status: 'done', hasActiveRun: false, activeRunIds: [], endedAt: Date.now() - 3_600_000 })));
  await settle();
  assert.equal(bg.length, n, 'a long-finished helper seen again is not a new task');
});

// --- nesting ---

function trackerSetup ({ yieldGraceMs = 50 } = {}) {
  const store = new Store(openDb(':memory:'));
  const chat = store.createChat({ sessionKey: CHAT_KEY, title: 't', origin: 'app' });
  let t = 10_000;
  const calls = [];
  const out = [];
  const changedChats = [];
  const tr = new BackgroundTracker({
    store, now: () => t, emitEveryMs: 0, yieldGraceMs,
    request: async (method, params) => { calls.push({ method, params }); return {}; },
    emit: (s) => out.push(s), chatChanged: (id) => changedChats.push(id),
    textOf: (m) => extractText(m?.content),
  });
  return { store, chat, tr, calls, out, changedChats, at: (v) => { t = v; } };
}

test('nested helpers belong to the same chat; a yielded orchestrator stays running until its helpers are done and it answers', async () => {
  const { tr, out, chat, at, calls } = trackerSetup({ yieldGraceMs: 60_000 });
  tr.sessionRow(subRow(CHILD, CHAT_KEY, { label: 'Project research' }));
  tr.onEvent('session.tool', tool(CHILD, 'start', 'sessions_spawn', 'sp', { label: 'Read November meetings', task: 'Read them' }, { ts: 10_100 }));
  tr.noteSpawn('session.tool', tool(CHILD, 'start', 'sessions_spawn', 'sp', { label: 'Read November meetings', task: 'Read them' }));
  tr.noteSpawn('session.tool', tool(CHILD, 'result', 'sessions_spawn', 'sp', null, { data: { result: { details: { status: 'accepted', childSessionKey: INNER } } } }));
  tr.sessionRow(subRow(INNER, CHILD, { label: undefined, createdAt: 10_200 }));
  const inner = out.at(-2);
  const root = out.at(-1);
  assert.equal(inner.title, 'Read November meetings', 'title from the spawn call when the row has no label');
  assert.equal(inner.parentId, root.id);
  assert.equal(inner.chatId, chat.id);
  assert.deepEqual(root.helpers, [{ id: inner.id, title: 'Read November meetings', status: 'running' }]);
  await settle();
  assert.ok(calls.some((c) => c.method === 'sessions.messages.subscribe' && c.params.key === INNER));
  // The orchestrator waits for its helper: the roster says "done" meanwhile.
  tr.onEvent('session.tool', tool(CHILD, 'start', 'sessions_yield', 'y', {}, { ts: 10_300 }));
  tr.onEvent('session.tool', tool(CHILD, 'result', 'sessions_yield', 'y', null, { ts: 10_301, data: { result: { details: { status: 'yielded' } } } }));
  tr.sessionRow(subRow(CHILD, CHAT_KEY, { status: 'done', hasActiveRun: false, activeRunIds: [], endedAt: 10_400 }));
  at(20_000);
  tr.onEvent('session.tool', tool(INNER, 'start', 'read', 'r', { path: '/vault/Real Meetings/2026-11-12 Meeting 1.md' }, { ts: 20_000 }));
  let snap = tr.snapshot(tr.items.get(CHILD));
  assert.equal(snap.status, 'running', 'still working while its helper works');
  assert.deepEqual(snap.step, { kind: 'note', label: 'Reading “2026-11-12 Meeting 1”', helper: 'Read November meetings' }, 'the helper\'s step is the task\'s current step');
  assert.equal(tr.runningCount(chat.id), 1, 'one task in the chat, helpers not counted');
  tr.sessionRow(subRow(INNER, CHILD, { status: 'done', hasActiveRun: false, activeRunIds: [], endedAt: 30_000 }));
  snap = tr.snapshot(tr.items.get(CHILD));
  assert.equal(snap.status, 'running', 'its helper is done; it has yet to answer');
  // Its next turn (the helper's result) and its answer.
  tr.onEvent('agent', { sessionKey: CHILD, runId: 'announce:1', stream: 'lifecycle', ts: 31_000, data: { phase: 'start' } });
  tr.onEvent('chat', { sessionKey: CHILD, runId: 'announce:1', state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: 'The project material is ready.' }] } });
  tr.sessionRow(subRow(CHILD, CHAT_KEY, { status: 'done', hasActiveRun: false, activeRunIds: [], endedAt: 32_000 }));
  snap = tr.snapshot(tr.items.get(CHILD));
  assert.deepEqual([snap.status, snap.endedAt, snap.result?.summary, snap.runId], ['done', 32_000, 'The project material is ready.', 'announce:1']);
  assert.equal(tr.runningCount(chat.id), 0);
});

test('a yielded orchestrator that never answers is done a grace period after its helpers', async () => {
  const { tr } = trackerSetup({ yieldGraceMs: 20 });
  tr.sessionRow(subRow(CHILD, CHAT_KEY));
  tr.onEvent('session.tool', tool(CHILD, 'result', 'sessions_yield', 'y', null, { data: { result: { details: { status: 'yielded' } } } }));
  tr.sessionRow(subRow(CHILD, CHAT_KEY, { status: 'done', hasActiveRun: false, activeRunIds: [], endedAt: 10_400 }));
  assert.equal(tr.snapshot(tr.items.get(CHILD)).status, 'running');
  await new Promise((r) => setTimeout(r, 60));
  assert.equal(tr.snapshot(tr.items.get(CHILD)).status, 'done');
});

test('stop aborts the helpers first, then the task', async () => {
  const { tr, calls } = trackerSetup();
  tr.sessionRow(subRow(CHILD, CHAT_KEY));
  tr.sessionRow(subRow(INNER, CHILD));
  const s = await tr.cancel(workId(CHILD), 1);
  assert.equal(s.id, workId(CHILD));
  assert.deepEqual(calls.filter((c) => c.method === 'sessions.abort').map((c) => c.params.key), [INNER, CHILD]);
  assert.equal(await tr.cancel(workId(CHILD), 2), null, 'not another account\'s');
});

// --- restarts ---

test('stored work survives a gateway restart and is settled against OpenClaw on connect', async () => {
  const { store, tr, chat } = trackerSetup();
  tr.sessionRow(subRow(CHILD, CHAT_KEY));
  tr.onEvent('session.tool', tool(CHILD, 'start', 'web_search', 'w', { query: 'Project A' }));
  tr.sessionRow(subRow(INNER, CHAT_KEY, { label: 'Still going' }));
  tr.stop();
  // A new gateway process on the same database.
  const calls = [];
  const out = [];
  const tr2 = new BackgroundTracker({
    store, emitEveryMs: 0, emit: (s) => out.push(s),
    request: async (method, params) => {
      calls.push({ method, params });
      if (method === 'sessions.list') return { sessions: [subRow(INNER, CHAT_KEY, { label: 'Still going' })] };
      if (method === 'sessions.describe') return { session: { ...subRow(CHILD, CHAT_KEY), status: 'done', hasActiveRun: false, activeRunIds: [], endedAt: 99_000 } };
      return {};
    },
  });
  const loaded = tr2.recent(1, { sinceMs: Infinity });
  assert.deepEqual(loaded.map((s) => [s.title, s.status]), [['Project A research', 'running'], ['Still going', 'running']]);
  assert.equal(loaded[0].steps[0].label, 'Searching the web for “Project A”', 'steps kept');
  await tr2.reconcile();
  assert.deepEqual(calls.filter((c) => c.method === 'sessions.list').map((c) => c.params), [{ activeOnly: true, limit: 200 }]);
  assert.deepEqual(calls.filter((c) => c.method === 'sessions.describe').map((c) => c.params.key), [CHILD], 'only what is no longer active is looked up');
  const after = Object.fromEntries(tr2.recent(1, { sinceMs: Infinity }).map((s) => [s.title, s.status]));
  assert.deepEqual(after, { 'Project A research': 'done', 'Still going': 'running' });
  assert.deepEqual(calls.filter((c) => c.method === 'sessions.messages.subscribe').map((c) => c.params.key), [INNER], 'live events of running work again');
  assert.equal(tr2.forChat(chat.id).length, 2);
});

// --- OpenClaw status notices ---

test('OpenClaw status notices are not bot messages', async () => {
  const store = new Store(openDb(':memory:'));
  const oc = new FakeOpenClaw();
  const bridge = new Bridge({ store, oc, config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  oc.connect();
  await settle();
  const chat = store.createChat({ sessionKey: 'agent:main:dashboard:n', title: 't', origin: 'app' });
  const notice = { type: 'text', text: 'Thinking level clamped to medium for anthropic/claude-opus-5-5 (requested adaptive; preference retained).', openclawStatusNotice: true };
  // A run whose only output is the notice (live final), then one with an answer and the notice.
  oc.push('chat', { runId: 'n1', sessionKey: chat.session_key, state: 'final', message: { role: 'assistant', content: [notice] } });
  oc.push('chat', { runId: 'n2', sessionKey: chat.session_key, state: 'final', message: { role: 'assistant', content: [{ type: 'text', text: 'Fable 5.2 high, only here.' }, notice] } });
  // The transcript row keeps the marker too.
  oc.push('session.message', { sessionKey: chat.session_key, message: { role: 'assistant', content: [notice], timestamp: Date.now(), __openclaw: { id: 'oc-n', runId: 'n1' } } });
  await settle();
  const texts = store.db.prepare("SELECT text FROM messages WHERE chat_id = ? AND role = 'assistant'").all(chat.id).map((m) => m.text);
  assert.deepEqual(texts, ['Fable 5.2 high, only here.']);
  assert.equal(extractText([notice, { type: 'text', text: 'Hi' }]), 'Hi');
  assert.equal(extractText([{ type: 'text', text: 'Thinking level clamped to medium (an ordinary sentence)' }]), 'Thinking level clamped to medium (an ordinary sentence)', 'only the marker decides');
});
