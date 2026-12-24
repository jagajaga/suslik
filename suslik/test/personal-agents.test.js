// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { PersonalAgents, templates } from '../src/personal-agents.js';
import { linkedDiagram, toolFields } from '../src/agent-diagram.js';
import { AgentRunner } from '../src/agent-runner.js';
import { localDay, nextRun, nextMidnight } from '../src/agent-schedule.js';

const sec = str => Date.parse(str) / 1000;
const start = sec('2026-03-08T12:00Z');
function setup () {
  const calls = [];
  const cards = { close () {}, create (input) { calls.push(input); return { id: 'card' + calls.length }; } };
  const db = new DatabaseSync(':memory:');
  let chat = 1000;
  const bridge = { createChat: async () => ({ id: ++chat }) };
  const agents = new PersonalAgents({ db, bridge, cards, zone: () => 'UTC', now: () => start });
  const oc = { async request (method, spec) {
    calls.push({ method, spec });
    if (method === 'cron.add') return { id: 'job1' };
    return { entries: [{ action: 'finished', status: 'ok', usage: { costUsd: 1 } }] };
  } };
  const runner = new AgentRunner(agents, oc, async (id, body) => calls.push(body));
  return { agents, calls, runner, oc };
}

test('every template creates an inert draft and only the bound start answer activates it', async () => {
  const { agents, runner, calls } = setup();
  for (const t of templates) await agents.draft({ template: t.id }, 5);
  await runner.tick();
  assert.equal(calls.length, templates.length);
  assert.equal(agents.answer('other', { option: 'start' }), false);
  assert.ok(agents.list().every(a => a.state === 'draft'));
  assert.equal(agents.answer('card2', { option: 'edit' }), false);
  assert.ok(agents.list().every(a => a.state === 'draft'));
  agents.answer('card1', { option: 'start' });
  assert.equal(agents.list().filter(a => a.state === 'running').length, 1);
});

test('overnight windows belong to the starting day, midnight accounts for DST', () => {
  const schedule = { everyMinutes: 17, days: ['fri'], activeHours: { from: '22:15', to: '02:30' } };
  const next = t => nextRun(schedule, 'UTC', sec(t));
  assert.equal(next('2026-03-06T21:53Z'), sec('2026-03-06T22:15Z'));
  assert.equal(next('2026-03-06T23:59Z'), sec('2026-03-07T00:16Z'));
  assert.equal(next('2026-03-07T02:13Z'), sec('2026-03-13T22:15Z'));
  assert.equal(nextMidnight(sec('2026-03-08T05:00Z'), 'America/New_York'), sec('2026-03-09T04:00Z'));
});

async function running (env) {
  const { agents, runner } = env;
  const { agent: { id } } = await agents.draft({ template: 'rental', budget: { perDay: 1, total: 2 } });
  agents.command(id, 'start');
  agents.command(id, 'run');
  await Promise.all([runner.tick(), runner.tick()]);
  const runId = agents.get(id).bundle.runs[0].id;
  return { agentId: id, runId, sessionKey: 'agent:main:cron:job1:run:r1' };
}

test('isolated job, validated reports, dedup, feedback and approval, budget rollover', async () => {
  const env = setup();
  const { agents, runner, calls } = env;
  const report = await running(env);
  const id = report.agentId;
  assert.equal(calls.length, 1);
  assert.deepEqual(calls[0].spec.payload.toolsAllow, ['*']);
  assert.throws(() => runner.report({ ...report, sessionKey: 'agent:main' }), /active run/);
  const item = { key: 'first', fields: { title: { type: 'text', value: 'A' } } };
  assert.throws(() => runner.report({ ...report, items: [{ ...item, fields: { unknown: {} } }] }));
  runner.report({ ...report, items: [item], step: { kind: 'find', text: 'Found one' } });
  runner.report({ ...report, items: [item], summary: 'OK' });
  assert.throws(() => runner.report(report));
  await runner.tick();
  const { agent, runs, items } = agents.get(id).bundle;
  assert.equal(items.length, 1);
  assert.equal(items[0].history.length, 1);
  assert.equal(runs[0].steps[0].id, 1);
  assert.equal(agent.pauseReason, 'budget');
  assert.equal(agents.command(id, 'resume').agent.state, 'paused');
  const choose = kind => agents.command(id, 'action', { item: items[0].id, action: agent.actions.find(x => x.kind === kind).id });
  const rule = choose('teach').rules[0];
  assert.ok(rule.active);
  assert.equal(agents.command(id, 'undo', { rule: rule.id }).rules[0].active, false);
  choose('act');
  assert.ok(calls.at(-1).card);
  agents.now = () => start + 86400;
  await runner.tick();
  assert.equal(agents.get(id).bundle.agent.budget.spentToday, 0);
  assert.equal(agents.get(id).bundle.agent.state, 'running');
});

test('a later report cannot change the action behind an open draft request', async () => {
  const env = setup();
  const report = await running(env);
  const item = { key: 'first', fields: { title: { type: 'text', value: 'A' } } };
  env.runner.report({ ...report, items: [item] });
  const { agent, items } = env.agents.get(report.agentId).bundle;
  const action = agent.actions.find(x => x.kind === 'act').id;
  const request = env.agents.command(agent.id, 'action', { item: items[0].id, action });
  const card = request.items[0].history.at(-1).cardId;
  item.fields.title.value = 'Changed';
  env.runner.report({ ...report, items: [item] });
  assert.equal(env.agents.preparation(card, agent.chatId, { option: 'prepare' }), false);
  assert.match(env.agents.get(agent.id).bundle.items[0].history.at(-1).text, /changed/);
});

test('an unknown cost is estimated, so retries are never unmetered', async () => {
  const env = setup();
  const { agentId, runId } = await running(env);
  await env.runner.finish(agentId, runId, null);
  const { agent } = env.agents.get(agentId).bundle;
  assert.equal(agent.budget.spentTotal, agent.budget.perDay);
  assert.equal(agent.pauseReason, 'budget');
});

test('a failed run waits for the next slot, and only three in a row pause the agent', async () => {
  const notes = [];
  const { agents, oc } = setup();
  const runner = new AgentRunner(agents, oc, async (id, body) => notes.push(body));
  const { agent: { id } } = await agents.draft({ template: 'research', schedule: { everyMinutes: 30 },
    budget: { perDay: 5, total: 50 }, notify: { mode: 'new-only', push: 'matches' } });
  agents.command(id, 'start');
  let now = start;
  agents.now = () => now;
  const cycle = async (cost, ok) => {
    now = Math.max(now, agents.get(id).bundle.agent.nextRunAt);
    await runner.advance(id);
    const s = agents.get(id);
    if (ok) runner.report({ agentId: id, runId: s.bundle.runs[0].id, sessionKey: 'agent:main:cron:' + s.job.id, summary: 'Done' });
    await runner.finish(id, s.bundle.runs[0].id, cost, ok ? 'ok' : 'error');
    return agents.get(id).bundle.agent;
  };
  await cycle(0.1);
  assert.equal((await cycle(null)).budget.spentTotal, 0.2);
  assert.equal((await cycle(0.1, true)).state, 'running');
  await cycle(0.1);
  const second = await cycle(0.1);
  assert.equal(second.state, 'running');
  assert.ok(second.nextRunAt > now);
  assert.equal(notes.length, 0);
  assert.equal((await cycle(0.1)).pauseReason, 'error');
  assert.equal(notes.length, 1);
  agents.command(id, 'resume');
  assert.equal((await cycle(0.1)).state, 'running');
});

test('owner chat drafts via the plugin API, then a real app card starts only its own agent', async t => {
  const { openDb, Store } = await import('../src/db.js');
  const { Auth } = await import('../src/auth.js');
  const { Bridge } = await import('../src/bridge.js');
  const { Cards } = await import('../src/cards.js');
  const { buildServer, buildBotServer } = await import('../src/server.js');
  const { FakeOpenClaw } = await import('./fake-openclaw.js');
  const { loadConfig } = await import('./test-config.js');
  const config = loadConfig({ SUSLIK_SECRET_KEY: 'a'.repeat(64) });
  const db = openDb(':memory:');
  const store = new Store(db);
  const auth = new Auth({ db, config });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const cards = new Cards({ store, bridge });
  bridge.personalAgents = new PersonalAgents({ db, bridge, cards, zone: () => 'UTC' });
  const app = buildServer({ config, auth, bridge, store });
  const bot = buildBotServer({ token: 'local', cards, bridge });
  t.after(async () => { await app.close(); await bot.close(); db.close(); });
  const chat = await bridge.createChat('New', 1);
  const payload = { sessionKey: store.chatById(chat.id).session_key, agent: { template: 'fares' } };
  const draft = await bot.inject({ method: 'POST', url: '/internal/agents/draft', headers: { authorization: 'Bearer local' }, payload });
  assert.equal(draft.statusCode, 200, draft.body);
  const id = draft.json().id;
  const url = '/api/v1/agents/' + id;
  const headers = { authorization: 'Bearer ' + auth.issueToken('Phone').token };
  assert.equal((await app.inject({ url })).statusCode, 401);
  assert.equal((await bot.inject({ method: 'POST', url: url + '/start', headers: { authorization: 'Bearer local' } })).statusCode, 404);
  assert.equal((await app.inject({ url, headers })).json().agent.state, 'draft');
  cards.attachPending(chat.id, null);
  const card = bridge.personalAgents.get(id).card;
  const answer = { method: 'POST', url: '/api/v1/chats/' + chat.id + '/cards/' + card + '/answer', headers,
    payload: { action: 'option', option: 'start', clientId: 'start-from-phone' } };
  const res = await app.inject(answer);
  assert.equal(res.statusCode, 200, res.body);
  assert.equal(res.json().message.role, 'user');
  assert.equal(res.json().message.text, 'Start');
  assert.deepEqual((await app.inject(answer)).json().message, res.json().message);
  assert.equal((await app.inject({ ...answer, payload: { ...answer.payload, clientId: 'another' } })).statusCode, 409);
  const started = (await app.inject({ url, headers })).json().agent;
  assert.ok(bridge.listChats(1).some(c => c.id === started.chatId));
  const other = await bridge.personalAgents.draft({ template: 'rental' }, chat.id);
  cards.attachPending(chat.id, null);
  const otherCard = bridge.personalAgents.get(other.agent.id).card;
  const start = await app.inject({ method: 'POST', url: '/api/v1/agents/' + other.agent.id + '/start', headers, payload: {} });
  assert.equal(start.statusCode, 200, start.body);
  assert.equal(cards.row(otherCard).state, 'done');
  const state = bridge.personalAgents.get(other.agent.id);
  const media = [{ type: 'image', url: 'https://media.example.com/a.jpg' }];
  state.bundle.items.push({ id: 'it_result', agentId: other.agent.id, key: 'result',
    fields: { title: { type: 'text', value: 'Example' } }, status: 'new', firstSeen: 1,
    lastChanged: 1, history: [], actions: [], media });
  bridge.personalAgents.save(state);
  const act = async (action, text) => {
    const response = await app.inject({ method: 'POST', url: '/api/v1/agents/' + other.agent.id + '/action',
      headers, payload: { item: 'it_result', action, text } });
    assert.equal(response.statusCode, 200, response.body);
    return response.json();
  };
  const taught = await act('like', 'Near park');
  assert.equal(taught.items[0].status, 'shortlisted');
  assert.deepEqual(taught.items[0].media, media);
  assert.match(taught.rules[0].text, /Near park/);
  assert.equal(taught.rules[0].active, true);
  const proposed = await act(other.agent.actions.find(a => a.kind === 'act').id);
  const cardId = proposed.items[0].history.at(-1).cardId;
  const cancel = await app.inject({ method: 'POST', headers,
    url: '/api/v1/chats/' + other.agent.chatId + '/cards/' + cardId + '/answer',
    payload: { action: 'option', option: 'cancel', clientId: 'cancel-from-phone' } });
  assert.equal(cancel.statusCode, 200, cancel.body);
  assert.equal(cancel.json().message.role, 'user');
  assert.equal(cancel.json().message.text, 'Cancel');
  assert.equal((await app.inject({ url, headers })).json().agent.state, 'running');
  const propose = (agent, source = chat.id) => bot.inject({ method: 'POST', url: '/internal/agents/draft',
    headers: { authorization: 'Bearer local' }, payload: { sessionKey: store.chatById(source).session_key, agent } });
  assert.equal((await propose(payload.agent)).json().id, id, 'an exact retry after Start returns the running agent');
  const pause = await app.inject({ method: 'POST', url: url + '/pause', headers, payload: {} });
  assert.equal(pause.statusCode, 200, pause.body);
  const retry = await propose(payload.agent);
  assert.equal(retry.statusCode, 200, retry.body);
  assert.equal(retry.json().id, id, 'an exact retry leaves the previous schedule paused');
  const revision = { reviseId: id, goal: 'New goal' };
  const update = await propose(revision);
  assert.equal(update.statusCode, 200, update.body);
  assert.equal(update.json().id, id);
  assert.equal(update.json().approval, 'update and resume');
  const updateCard = bridge.personalAgents.get(id).card;
  const again = await propose(revision);
  assert.equal(again.statusCode, 200, again.body);
  assert.equal(again.json().id, id);
  assert.equal(bridge.personalAgents.get(id).card, updateCard);
  assert.equal(bridge.personalAgents.get(id).bundle.agent.state, 'paused');
  assert.equal((await propose({ ...revision, separate: true })).statusCode, 400, 'contradictory intent is invalid');
  cards.attachPending(chat.id, null);
  const approve = { ...answer, url: answer.url.replace(card, updateCard),
    payload: { ...answer.payload, clientId: 'approve-revision' } };
  assert.equal((await app.inject(approve)).statusCode, 200);
  assert.equal(bridge.personalAgents.get(id).bundle.agent.state, 'running');
  assert.equal(bridge.personalAgents.get(id).bundle.agent.goal, revision.goal);

  // The agent's dedicated chat is a second valid entry point, even when it has an active job.
  const working = bridge.personalAgents.get(id);
  working.job = { id: 'existing' };
  bridge.personalAgents.save(working);
  const own = await propose({ goal: 'Only nonstop flights' }, started.chatId);
  assert.equal(own.statusCode, 200, own.body);
  assert.equal(own.json().id, id);
  assert.equal(own.json().approval, 'update');
  const ownCard = bridge.personalAgents.get(id).card;
  cards.attachPending(started.chatId, null);
  assert.equal(cards.row(ownCard).chat_id, started.chatId);
  assert.equal(bridge.personalAgents.get(id).bundle.agent.goal, revision.goal);
  const save = { ...answer, url: '/api/v1/chats/' + started.chatId + '/cards/' + ownCard + '/answer',
    payload: { ...answer.payload, clientId: 'approve-in-own-chat' } };
  const saved = await app.inject(save);
  assert.equal(saved.statusCode, 200, saved.body);
  assert.deepEqual((await app.inject(save)).json().message, saved.json().message);
  const updated = bridge.personalAgents.get(id);
  assert.equal(updated.bundle.agent.goal, 'Only nonstop flights');
  assert.equal(updated.bundle.agent.chatId, started.chatId);
  assert.equal(updated.bundle.agent.createdFrom, chat.id);
  assert.equal(updated.job.id, 'existing');
  assert.equal(bridge.personalAgents.list().length, 2);
  assert.match(store.chatById(started.chatId).meeting_context, /Only nonstop flights/);
});

test('only changed media counts as a new revision and invalid galleries roll back', async () => {
  const env = setup();
  const report = await running(env);
  const item = { key: 'group', fields: {}, media: [{ type: 'video', url: 'https://media.example.com/one.mp4' }] };
  const submit = () => env.runner.report({ ...report, items: [item] });
  const action = env.agents.get(report.agentId).bundle.agent.actions[0];
  assert.throws(() => env.runner.report({ ...report, items: [{ ...item, actions: [action] }] }), /action id appears twice/);
  submit();
  submit();
  item.media[0].caption = 'Watch';
  submit();
  item.media[0].preview = 'https://127.0.0.1/poster';
  assert.throws(submit);
  const { items, runs } = env.agents.get(report.agentId).bundle;
  assert.equal(items[0].media[0].caption, 'Watch');
  assert.equal(items[0].media[0].preview, undefined);
  assert.deepEqual(runs[0].counts, { found: 3, new: 1, changed: 1 });
});

test('match the deleted cron job by session id, reject partial billing and enforce the total limit', async () => {
  for (const missingCostEntries of [0, 1]) {
    const env = setup();
    const report = await running(env);
    env.runner.report({ ...report, summary: 'Complete' });
    env.oc.request = async (method, params) => {
      if (method === 'cron.runs') return { entries: [{ action: 'finished', status: 'ok',
        sessionKey: report.sessionKey, sessionId: 'target', ts: start * 1000, usage: { input_tokens: 80 } }] };
      assert.equal(method, 'sessions.usage');
      assert.deepEqual(params, { startDate: '2026-03-08', endDate: '2026-03-08', limit: 1000 });
      return { sessions: [{ sessionId: 'other', usage: { totalCost: 9 } },
        { sessionId: 'target', usage: { totalCost: 2, missingCostEntries } }] };
    };
    env.agents.now = () => start + 75;
    await env.runner.advance(report.agentId);
    const { agent } = env.agents.get(report.agentId).bundle;
    assert.equal(agent.budget.spentTotal, missingCostEntries ? agent.budget.perDay : 2);
    assert.equal(agent.pauseReason, 'budget');
    if (missingCostEntries) continue;
    env.agents.now = () => start + 86400;
    await env.runner.advance(report.agentId);
    assert.equal(env.agents.get(report.agentId).bundle.agent.state, 'paused');
  }
});

test('date and reported condition finish the agent and block run now', async () => {
  for (const ends of [{ date: '2026-03-08' }, { condition: 'Done' }]) {
    const { agents, runner } = setup();
    const { agent: { id } } = await agents.draft({ template: 'research', ends, schedule: { everyMinutes: 30 } });
    agents.command(id, 'start');
    if (ends.condition) {
      await runner.advance(id);
      const runId = agents.get(id).bundle.runs[0].id;
      runner.report({ agentId: id, runId, sessionKey: 'agent:main:cron:job1:run:r1', conditionMet: true, summary: 'Done' });
      await runner.finish(id, runId, 0.1, 'ok');
    }
    assert.equal(agents.get(id).bundle.agent.state, 'finished');
    assert.throws(() => agents.command(id, 'run'));
  }
});

test('stream connects while idle, resumes at the next step and ends when device access is removed', async t => {
  const { default: Fastify } = await import('fastify');
  const { registerPersonalAgents } = await import('../src/personal-agents.js');
  const { agents, runner } = setup();
  const report = await running({ agents, runner });
  agents.db.exec('CREATE TABLE devices (id INTEGER PRIMARY KEY, revoked_at INTEGER); INSERT INTO devices VALUES(7,NULL)');
  const app = Fastify();
  app.addHook('preHandler', async req => { req.device = { id: 7, user_id: req.headers.owner ? 1 : 2 }; });
  registerPersonalAgents(app, agents);
  const base = await app.listen({ host: '127.0.0.1', port: 0 });
  const url = base + '/api/v1/agents/' + report.agentId + '/stream';
  const signal = AbortSignal.timeout(5000);
  t.after(() => { app.server.closeAllConnections(); return app.close(); });
  assert.equal((await fetch(url, { signal })).status, 403);
  const emit = text => runner.report({ ...report, step: { kind: 'info', text } });
  emit('earlier');
  const res = await fetch(url, { signal, headers: { owner: 'yes', 'last-event-id': '1' } });
  assert.match(res.headers.get('content-type'), /text\/event-stream/);
  emit('next');
  agents.db.exec('UPDATE devices SET revoked_at=1');
  emit('private');
  const text = await res.text();
  assert.match(text, /id: 2\nevent: step/);
  assert.match(text, /next/);
  assert.doesNotMatch(text, /earlier|private/);
  assert.equal(agents.events.listenerCount(report.agentId), 0);
});

test('draft retries are idempotent and only an explicit choice links same-title plans', async () => {
  const { agents, calls } = setup();
  const first = { template: 'fares', goal: 'Compare next week' };
  const [a, b] = await Promise.all([agents.draft(first, 8), agents.draft(first, 8)]);
  assert.equal(a.agent.id, b.agent.id);
  assert.equal(calls.length, 1);
  const next = { ...first, goal: 'Compare tomorrow' };
  await assert.rejects(agents.draft(next, 8), /separate/);
  const distinct = await agents.draft({ ...next, separate: true }, 8);
  const otherChat = await agents.draft(first, 9);
  assert.equal(agents.list().length, 3);
  await assert.rejects(agents.draft({ ...first, reviseId: a.agent.id }, 9), /this chat/);
  await assert.rejects(agents.draft({ ...first, reviseId: a.agent.id }), /this chat/);
  const input = { reviseId: a.agent.id, goal: 'Different destination' };
  const updated = await agents.draft(input, 8);
  assert.equal((await agents.draft(input, 8)).agent.id, updated.agent.id);
  assert.deepEqual(agents.list().map(a => a.id), [updated.agent.id, otherChat.agent.id, distinct.agent.id]);
  assert.equal(agents.history(updated.agent.id).revisions[0].id, a.agent.id);
  assert.throws(() => agents.command(a.agent.id, 'start'), /read-only/);
  assert.throws(() => agents.beforeAnswer('card1', { option: 'start' }), /replaced/);
  agents.answer('card1', { option: 'start' });
  assert.equal(agents.get(updated.agent.id).bundle.agent.state, 'draft');
});

test('Edit is bound to the source chat, expires, and never starts a schedule', async () => {
  const { agents } = setup();
  const { agent } = await agents.draft({ template: 'fares' }, 12);
  assert.equal(agents.answer('card1', { option: 'edit' }), false);
  await agents.draft({ template: 'fares' }, 13);
  const updated = await agents.draft({ goal: 'Compare only direct flights' }, 12);
  assert.equal(agents.history(agent.id).currentId, updated.agent.id);
  assert.equal(updated.agent.state, 'draft');
  assert.equal(agents.list().length, 2);
  agents.answer(agents.get(updated.agent.id).card, { option: 'edit' });
  agents.now = () => start + 3600;
  await assert.rejects(agents.draft({ template: 'fares', goal: 'New plan' }, 12), /separate/);
});

test('chat changes require the latest approval and preserve spending accrued after the proposal', async () => {
  const { agents } = setup();
  const { agent: { id, chatId, goal } } = await agents.draft({ template: 'research', budget: { perDay: 1, total: 3 } }, 8);
  agents.command(id, 'start');
  await assert.rejects(agents.draft({ reviseId: id, goal: 'From elsewhere' }, 9), /this chat/);
  const cancel = await agents.draft({ reviseId: id, goal: 'Not this' }, chatId);
  assert.equal(cancel.agent.id, id);
  agents.answer(agents.get(id).card, { option: 'stop' });
  assert.equal(agents.get(id).bundle.agent.state, 'running');
  assert.equal(agents.get(id).bundle.agent.goal, goal);
  await agents.draft({ reviseId: id, goal: 'Keep this' }, 8);
  const stale = agents.get(id).card;
  await agents.draft({ reviseId: id, goal: 'Keep the latest' }, chatId);
  const card = agents.get(id).card;
  assert.notEqual(stale, card);
  agents.answer(stale, { option: 'start' });
  assert.equal(agents.get(id).bundle.agent.goal, goal);
  const active = agents.get(id);
  agents.now = () => start + 86400;
  active.day = localDay(agents.now(), 'UTC');
  Object.assign(active.bundle.agent.budget, { spentToday: 1, spentTotal: 2 });
  agents.save(active);
  const reloaded = new PersonalAgents(agents);
  reloaded.beforeAnswer(card, { option: 'start' });
  reloaded.answer(card, { option: 'start' });
  const result = reloaded.get(id).bundle.agent;
  assert.equal(result.goal, 'Keep the latest');
  assert.equal(result.budget.spentToday, 1);
  assert.equal(result.budget.spentTotal, 2);
  assert.equal(result.pauseReason, 'budget');
  assert.deepEqual(reloaded.list().map(a => a.id), [id]);
});

test('one approval resumes an agent after an error, a stop or a previous end date', async () => {
  for (const state of ['paused', 'stopped', 'finished']) {
    const { agents, runner } = setup();
    const { agent: { id, chatId } } = await agents.draft({ template: 'research', schedule: { everyMinutes: 30 },
      ...(state === 'finished' && { ends: { date: '2026-03-08' } }) }, 8);
    agents.command(id, 'start');
    if (state === 'stopped') agents.command(id, 'stop');
    if (state === 'paused') {
      for (let i = 0; i < 3; i++) {
        if (i) agents.command(id, 'run');
        await runner.advance(id);
        await runner.finish(id, agents.get(id).bundle.runs[0].id, 0.1, 'error');
      }
      assert.equal(agents.get(id).bundle.agent.pauseReason, 'error');
    }
    const before = agents.get(id).bundle;
    const change = state === 'finished' ? { ends: { date: '2026-04-08' } } : {};
    const proposed = await agents.draft({ reviseId: id, ...change }, chatId);
    assert.equal(proposed.agent.id, id);
    const pending = agents.get(id);
    assert.equal(pending.bundle.agent.state, state);
    assert.ok(pending.card);
    agents.beforeAnswer(pending.card, { option: 'start' });
    agents.answer(pending.card, { option: 'start' });
    const after = agents.get(id).bundle;
    assert.equal(after.agent.state, 'running');
    assert.equal(after.agent.pauseReason, null);
    assert.ok(after.agent.nextRunAt);
    assert.deepEqual(after.runs, before.runs);
    assert.equal(after.agent.budget.spentTotal, before.agent.budget.spentTotal);
    assert.deepEqual(agents.list().map(a => a.id), [id]);
  }
});

test('explicit reconciliation preserves all six earlier rows, their results and their spending, with one schedule', async () => {
  const { agents, runner, calls } = setup();
  const ids = [];
  for (let n = 0; n < 7; n++) {
    agents.now = () => start + n;
    const { agent } = await agents.draft({ template: 'research', schedule: { everyMinutes: 30 }, separate: true, goal: 'Revision ' + n,
      budget: { perDay: 5, total: 9 } }, 55);
    ids.push(agent.id);
    if (n >= 5) agents.command(agent.id, 'start');
  }
  const current = ids.pop();
  const former = ids.at(-1);
  const previous = agents.get(former);
  previous.bundle.items.push({ id: 'it_old', agentId: former, key: 'old', fields: { title: { type: 'text', value: 'Old' } },
    status: 'new', firstSeen: 1, lastChanged: 1, history: [], actions: [] });
  previous.bundle.agent.budget.spentTotal = previous.bundle.agent.budget.spentToday = 1;
  agents.save(previous);
  const latest = agents.get(current);
  latest.bundle.agent.budget.spentTotal = latest.bundle.agent.budget.spentToday = 2;
  agents.save(latest);
  const reloaded = new PersonalAgents(agents);
  assert.equal(reloaded.list().length, 7, 'startup alone never merges agents');
  const reconcile = previousIds => reloaded.command(current, 'reconcile', { previousIds });
  assert.throws(() => reconcile([...ids, current]));
  assert.throws(() => reconcile([former, former]));
  assert.throws(() => reconcile([...ids, 'missing']));
  assert.equal(agents.list().length, 7);
  const kept = reconcile(ids);
  assert.equal(kept.agent.budget.spentTotal, 3);
  assert.equal(kept.agent.budget.spentToday, 3);
  assert.deepEqual(agents.list().map(a => a.id), [current]);
  assert.deepEqual(agents.db.prepare("SELECT id FROM personal_agents WHERE state IN ('running','paused')").all().map(row => row.id), [current]);
  assert.deepEqual(agents.history(current).revisions.map(a => a.id), ids.toReversed());
  assert.equal(agents.get(former).bundle.items[0].key, 'old');
  assert.throws(() => reconcile(ids));
  assert.equal(agents.get(current).bundle.agent.budget.spentTotal, 3);
  agents.command(current, 'run');
  await runner.tick();
  assert.equal(calls.filter(c => c.method === 'cron.add').length, 1);
});

test('history and redacted workers are owner-only and workers use only the agent chat', async t => {
  const { default: Fastify } = await import('fastify');
  const { registerPersonalAgents } = await import('../src/personal-agents.js');
  const { agents } = setup();
  const old = (await agents.draft({ template: 'research' }, 42)).agent;
  const current = (await agents.draft({ reviseId: old.id, goal: 'Updated goal' }, 42)).agent;
  const expected = { id: 'work', parentId: null, status: 'running', title: 'Search', stepCount: 1,
    startedAt: 123, endedAt: null, step: { label: 'Read' } };
  agents.bridge.background = { forChat (chatId) {
    assert.equal(chatId, current.chatId);
    assert.notEqual(chatId, 42);
    return [{ ...expected, chatId, thinking: 'secret', result: 'secret', step: { label: 'Read', summary: 'secret' } },
      { ...expected, chatId: 42, title: 'Other chat' }];
  } };
  const app = Fastify();
  t.after(() => app.close());
  app.addHook('preHandler', async req => { req.device = { user_id: req.headers.owner ? 1 : 2 }; });
  registerPersonalAgents(app, agents);
  const url = '/api/v1/agents/' + current.id;
  const headers = { owner: 'true' };
  assert.equal((await app.inject({ url: url + '?includeRevisions=1' })).statusCode, 403);
  assert.equal((await app.inject({ method: 'POST', url: url + '/reconcile', payload: { previousIds: [old.id] } })).statusCode, 403);
  const plain = (await app.inject({ url, headers })).json();
  assert.equal(plain.workers, undefined);
  const expanded = (await app.inject({ url: url + '?includeRevisions=1', headers })).json();
  assert.deepEqual(expanded.workers, [expected]);
  assert.equal(expanded.revisions[0].id, old.id);
  const earlier = '/api/v1/agents/' + old.id;
  assert.equal((await app.inject({ url: earlier, headers })).json().agent.goal, old.goal);
  assert.deepEqual((await app.inject({ url: earlier + '?revisions=1', headers })).json(),
    { currentId: current.id, revisions: expanded.revisions });
  const edit = { method: 'POST', url: url + '/edit', payload: { goal: 'New task', expectedGoal: current.goal } };
  const remove = { method: 'POST', url: url + '/delete', payload: { confirm: true } };
  assert.equal((await app.inject(edit)).statusCode, 403);
  assert.equal((await app.inject(remove)).statusCode, 403);
  assert.equal((await app.inject({ ...edit, headers })).json().agent.goal, 'New task');
  assert.equal((await app.inject({ ...edit, headers })).statusCode, 409);
  assert.deepEqual((await app.inject({ ...remove, headers })).json(), { ok: true });
  assert.equal((await app.inject({ url, headers })).statusCode, 404);
});

test('a failed reconciliation rolls back, and paused agents stay under owner control', async () => {
  const { agents } = setup();
  const make = async chat => {
    const { agent } = await agents.draft({ template: 'fares', separate: true }, chat);
    agents.command(agent.id, 'start');
    agents.command(agent.id, 'pause');
    return agent.id;
  };
  const old = await make(2);
  const keep = await make(2);
  const other = await make(3);
  const reconcile = ids => agents.command(keep, 'reconcile', { previousIds: ids });
  assert.throws(() => reconcile([other]), /another chat/);
  const busy = agents.get(old);
  busy.job = { id: 'active' };
  agents.save(busy);
  assert.throws(() => reconcile([old]), /busy/);
  busy.job = null;
  agents.save(busy);
  agents.db.exec(`CREATE TRIGGER abort_save BEFORE UPDATE ON personal_agents WHEN NEW.id='${keep}'
    BEGIN SELECT RAISE(ABORT,'storage failed'); END`);
  assert.throws(() => reconcile([old]), /storage failed/);
  assert.equal(agents.get(old).bundle.agent.state, 'paused');
  assert.equal(agents.history(keep).revisions.length, 0);
  agents.db.exec('DROP TRIGGER abort_save');
  assert.equal(reconcile([old]).agent.state, 'paused');
  assert.equal(agents.get(keep).bundle.agent.nextRunAt, null);
  assert.equal(agents.get(other).bundle.agent.state, 'paused');
});

test('same schedule revision waits for the next paid slot and respects total spending', async () => {
  const { agents } = setup();
  const old = (await agents.draft({ template: 'fares' }, 99)).agent;
  agents.command(old.id, 'start');
  const s = agents.get(old.id);
  s.bundle.agent.lastRunAt = start - 60;
  s.bundle.agent.nextRunAt = start + 3600;
  s.bundle.agent.budget.spentTotal = 1;
  agents.save(s);
  const next = await agents.draft({ reviseId: old.id, goal: 'Revision' }, 99);
  assert.equal(next.agent.id, old.id);
  agents.answer(agents.get(old.id).card, { option: 'start' });
  const approved = agents.get(old.id).bundle.agent;
  assert.equal(approved.nextRunAt, start + 3600);
  assert.equal(approved.budget.spentTotal, 1);
  const limited = await agents.draft({ reviseId: approved.id, budget: { perDay: 1, total: 1 } }, 99);
  assert.equal(limited.agent.id, old.id);
  agents.answer(agents.get(old.id).card, { option: 'start' });
  const paused = agents.get(old.id).bundle.agent;
  assert.equal(paused.pauseReason, 'budget');
  assert.equal(paused.nextRunAt, null);
  assert.equal(paused.budget.spentTotal, 1);
});

test('rejected batches stay open for corrections and never become successful empty reports', async () => {
  const env = setup();
  const report = await running(env);
  const { runner, agents } = env;
  const title = { type: 'text', value: 'A' };
  const items = [{ key: 'first', fields: { title } }, { key: 'second', fields: { title, wrong: title } }];
  assert.throws(() => runner.report({ ...report, items }), /retry/);
  assert.throws(() => runner.report({ ...report, summary: 'Two results' }), /rejected/);
  assert.equal(agents.get(report.agentId).bundle.items.length, 0);
  assert.equal(agents.get(report.agentId).bundle.runs[0].counts.found, 0);
  delete items[1].fields.wrong;
  const link = agents.get(report.agentId).bundle.agent.fields.find(f => f.type === 'link').key;
  items[1].fields[link] = { type: 'link', value: 'https://example.com/product' };
  const result = runner.report({ ...report, items, summary: 'Two leads' });
  assert.equal(result.accepted, 2);
  assert.equal(result.counts.new, 2);
  const snapshot = agents.get(report.agentId);
  assert.deepEqual(snapshot.bundle.items[0].fields[link], { type: 'link', url: 'https://example.com/product' });
  assert.equal(snapshot.bundle.items[0].match, false);
  assert.equal(snapshot.job.retryItems, undefined);
  assert.throws(() => runner.report({ ...report, items }), /active run/);
});

test('missing retry pauses on error and still accounts for usage', async () => {
  const env = setup();
  const report = await running(env);
  assert.throws(() => env.runner.report({ ...report, items: [{ key: 'item', fields: [] }] }), /retry/);
  await env.runner.finish(report.agentId, report.runId, 0.21, 'ok');
  const { agent, runs } = env.agents.get(report.agentId).bundle;
  assert.equal(agent.budget.spentTotal, 0.21);
  assert.equal(runs[0].status, 'error');
  assert.match(runs[0].summary, /invalid fields/);
});

test('worker updates invalidate only the matching agent chat for its owner', async () => {
  const { runner, agents } = setup();
  const { agent } = await agents.draft({ template: 'research' }, 99);
  const messages = [];
  agents.events.on(agent.id, e => messages.push(e));
  runner.workerChanged(99, 1);
  runner.workerChanged(agent.chatId, 2);
  assert.equal(messages.length, 0);
  runner.workerChanged(agent.chatId, 1);
  assert.deepEqual(messages, [{ type: 'agent', data: agent }]);
});

test('the next isolated run receives stable keys without copying private item history', async () => {
  const env = setup();
  const report = await running(env);
  const a = env.agents.get(report.agentId).bundle.agent;
  const link = a.fields.find(f => f.type === 'link').key;
  const item = { key: 'known', fields: { [link]: { type: 'link', url: 'https://example.com/known' },
    title: { type: 'text', value: 'Private full title' } } };
  env.runner.report({ ...report, items: [item], summary: 'One lead' });
  await env.runner.finish(report.agentId, report.runId, 0.1, 'ok');
  env.agents.command(a.id, 'run');
  await env.runner.tick();
  const message = env.calls.filter(c => c.method === 'cron.add').at(-1).spec.payload.message;
  const { seen, requiredKeysByType } = JSON.parse(message.split('\n').at(-1));
  assert.deepEqual(requiredKeysByType.link, ['type', 'url']);
  assert.deepEqual(requiredKeysByType.image, ['type', 'urls']);
  assert.deepEqual(seen, [{ key: 'known', status: 'new', url: 'https://example.com/known' }]);
  assert.ok(!message.includes('Private full title'));
});

test('partial reports keep evidence without repeating old actions, matches or measurements', async () => {
  const env = setup();
  const report = await running(env);
  const read = () => env.agents.get(report.agentId).bundle.items[0];
  const submit = patch => env.runner.report({ ...report, items: [{ key: 'first', ...patch }] });
  const media = [{ type: 'video', url: 'https://example.com/tour.mp4' }];
  const fields = {
    photos: { type: 'image', urls: ['https://example.com/1.jpg', 'https://example.com/2.jpg'] },
    url: { type: 'link', url: 'https://example.com/listing' },
    title: { type: 'text', value: 'Notes from the plans' },
    area: { type: 'number', value: 42 },
  };
  const action = { id: 'apply', label: 'Apply', kind: 'act', payload: { intent: 'Request a draft' } };
  const layout = env.agents.get(report.agentId).bundle.agent.layouts[0].id;
  submit({ fields, media, match: true, actions: [action], layout });
  const price = { type: 'money', amount: 1000, currency: 'EUR' };
  const update = { fields: { price } };
  submit(update);
  submit(update);
  const item = read();
  assert.deepEqual(item.fields, { ...fields, price });
  assert.deepEqual(item.media, media);
  assert.equal(item.layout, layout);
  assert.equal(item.history.length, 2);
  assert.deepEqual(item.actions, []);
  assert.equal(item.match, false);
  assert.equal(item.points.area.length, 1);
  assert.equal(item.points.price.length, 1);

  assert.throws(() => submit({ fields: { unknown: null } }), /retry/);
  assert.throws(() => submit({ fields: { photos: null }, media: null }), /retry/);
  assert.deepEqual(read(), item);
  submit({ fields: { photos: null, title: null }, media: [], layout: null });
  assert.deepEqual(read().fields, { url: fields.url, area: fields.area, price });
  assert.deepEqual(read().media, []);
  assert.equal(read().layout, null);
});

test('different item keys and replacement source links never inherit old photos', async () => {
  const env = setup();
  const report = await running(env);
  const submit = item => env.runner.report({ ...report, items: [item] });
  const original = { key: 'one', fields: {
    url: { type: 'link', url: 'https://example.com/1' },
    photos: { type: 'image', urls: ['https://example.com/1.jpg'] },
  }, media: [{ type: 'image', url: 'https://example.com/2.jpg' }] };
  submit(original);
  submit({ key: 'two', fields: { url: original.fields.url } });
  submit({ key: 'one', fields: { url: { type: 'link', value: 'https://example.com/3' } } });
  const { items } = env.agents.get(report.agentId).bundle;
  assert.equal(items.length, 2);
  for (const item of items) {
    assert.equal(item.fields.photos, undefined);
    assert.deepEqual(item.media, []);
  }
});

test('widget links stay in the app and out of the next search and feedback examples', async () => {
  const env = setup();
  const report = await running(env);
  const snapshot = env.agents.get(report.agentId);
  snapshot.bundle.agent.fields.push({ key: 'evidence', label: 'Drawing', type: 'link' });
  env.agents.save(snapshot);
  const link = 'https://example.org/app/widget/id/private-token';
  const url = 'https://example.org/public';
  const item = { key: 'known', fields: {
    evidence: { type: 'link', url: link },
    url: { type: 'link', url },
    title: { type: 'text', value: 'A drawing ' + link },
  } };
  env.runner.report({ ...report, items: [item], summary: 'Found one' });
  const result = env.agents.get(report.agentId).bundle.items[0];
  env.agents.command(report.agentId, 'action', { item: result.id, action: 'like', text: link });
  await env.runner.finish(report.agentId, report.runId, 0.1, 'ok');
  env.agents.command(report.agentId, 'run');
  await env.runner.tick();
  const message = env.calls.filter(c => c.method === 'cron.add').at(-1).spec.payload.message;
  const { seen, memory } = JSON.parse(message.split('\n').at(-1));
  assert.equal(seen[0].url, url);
  assert.equal(memory[0].example.url.url, url);
  assert.doesNotMatch(message, /private-token/);
  env.runner.report({ ...report, runId: env.agents.get(report.agentId).bundle.runs[0].id,
    items: [{ key: item.key, fields: { title: { type: 'text', value: 'New title' } } }] });
  assert.equal(env.agents.get(report.agentId).bundle.items[0].fields.evidence.url, link);
  const logs = [];
  env.runner.log = msg => logs.push(msg);
  env.oc.request = async () => { throw new Error('RPC failed for ' + link); };
  await env.runner.tick();
  assert.equal(logs.length, 1);
  assert.doesNotMatch(logs[0], /private-token/);
});

test('stored evidence requirements apply to each merged result, including retries', async () => {
  const env = setup();
  const report = await running(env);
  const snapshot = env.agents.get(report.agentId);
  snapshot.bundle.agent.fields.push({ key: 'missing', type: 'text', label: 'Evidence gaps' });
  snapshot.evidence = { required: ['photos', 'title'], reason: 'missing' };
  env.agents.save(snapshot);
  const read = () => env.agents.get(report.agentId).bundle;
  const text = value => ({ type: 'text', value });
  const title = text('First');
  const photos = { type: 'image', urls: ['https://example.com/1.jpg'] };
  const full = { key: 'first', fields: { title, photos }, match: true };
  const partial = { key: 'second', fields: { title: text('Second') } };
  const send = (...items) => env.runner.report({ ...report, items, evidence: null });
  assert.throws(() => send(full, partial), /Missing photos/);
  assert.throws(() => env.runner.report({ ...report, summary: 'Saved' }), /retry/i);
  assert.equal(read().items.length, 0);
  partial.fields.missing = text('   ');
  assert.throws(() => send(partial), /Missing photos/);
  partial.fields.missing = text('Source blocks gallery access');
  assert.throws(() => send({ ...partial, match: true }), /Missing photos/);
  send(full, partial);
  send({ key: 'first', fields: { area: { type: 'number', value: 14 } }, match: true });
  assert.throws(() => send({ key: 'first', fields: { title: text(' ') } }), /Missing title/);
  assert.throws(() => send({ key: 'first', fields: { photos: null } }), /Missing photos/);
  assert.throws(() => send({ key: 'second', fields: {}, match: true }), /Missing photos/);
  send(partial);
  env.runner.report({ ...report, summary: 'Two results' });
  await env.runner.finish(report.agentId, report.runId, 0.1, 'ok');
  env.agents.command(report.agentId, 'run');
  await env.runner.tick();
  const message = env.calls.filter(c => c.method === 'cron.add').at(-1).spec.payload.message;
  const { seen, evidence } = JSON.parse(message.split('\n').at(-1));
  assert.deepEqual(evidence, snapshot.evidence);
  assert.deepEqual(seen.map(x => x.missing), [['photos'], []]);
  const runId = read().runs[0].id;
  env.runner.report({ ...report, runId, items: [{ key: 'second', fields: { photos, missing: null }, match: true }] });
  assert.deepEqual(read().items[0].fields, { title: partial.fields.title, photos });
});

test('inspection requires an active matching run and successful retrieval before a verified match', async () => {
  const env = setup();
  const report = await running(env);
  assert.equal((await env.runner.toolPolicy({ ...report, send: true })).allowed, false);
  assert.equal((await env.runner.toolPolicy({ sessionKey: 'agent:main:cron:job10' })).personal, false);
  const photo = 'https://example.com/image.jpg';
  const state = env.agents.get(report.agentId);
  state.evidence = { required: ['photos'], reason: 'title', inspect: true };
  env.agents.save(state);
  const media = args => env.runner.media({ ...report, ...args });
  const urls = [photo];
  assert.throws(() => media({ urls, sessionKey: 'agent:main:cron:job10' }), /active/);
  assert.throws(() => media({ urls, runId: 'old' }), /active/);
  assert.throws(() => media({ urls: ['https://example.com/widget/id/token'] }), /public/);
  assert.throws(() => media({ inspected: urls }), /Unknown/);
  assert.deepEqual(media({ urls }), { ok: true });
  assert.ok(!JSON.stringify(env.agents.get(report.agentId).job).includes(photo));
  const items = [{ key: 'one', fields: { photos: { type: 'image', urls } }, match: true }];
  assert.throws(() => env.runner.report({ ...report, items }), /inspection/);
  env.runner.report({ ...report, items: [{ ...items[0], match: false,
    fields: { ...items[0].fields, title: { type: 'text', value: 'Could not inspect image' } } }] });
  assert.throws(() => env.runner.report({ ...report, items }), /inspection/);
  media({ inspected: urls });
  env.runner.report({ ...report, items, summary: 'Complete' });
  assert.throws(() => media({ urls }), /active/);
});

test('interactive diagram is scoped to an owner result and rotates after a change', async () => {
  const env = setup();
  const report = await running(env);
  const { agentId } = report;
  env.agents.bridge.config = { publicOrigin: 'https://example.com', basePath: '/app' };
  env.agents.bridge.store = { chatById: () => ({ user_id: 1 }) };
  const state = env.agents.get(agentId);
  state.bundle.agent.fields.push({ key: 'drawing', type: 'link', label: 'Diagram' });
  env.agents.save(state);
  const block = { x: 0, y: 0, w: 60, h: 40, label: 'Input', detail: 'Details' };
  const spec = { field: 'drawing', title: 'Flow', note: '<script>bad()</script>', blocks: [block] };
  const submit = diagram => env.runner.report({ ...report, items: [{ key: 'flow', fields: {}, diagram }] });
  const fields = () => env.agents.get(agentId).bundle.items[0].fields;
  const view = token => linkedDiagram(env.agents, agentId, token);
  assert.throws(() => submit({ ...spec, blocks: [block, block] }), /diagram/);
  submit(spec);
  const token = fields().drawing.url.split('/').pop();
  assert.ok(view(token).html.includes('&lt;script&gt;'));
  assert.equal(view(token + 'x'), null);
  assert.deepEqual(toolFields(fields()), {});
  submit(undefined);
  assert.ok(view(token));
  submit({ ...spec, note: 'Updated' });
  assert.equal(view(token), null);
  const next = fields().drawing.url.split('/').pop();
  assert.ok(view(next));
  env.agents.bridge.store.chatById = () => ({ user_id: 2 });
  assert.equal(view(next), null);
  submit(null);
  assert.equal(fields().drawing, undefined);
});

test('an optional evidence policy stays on the server and follows revisions', async () => {
  const { agents } = setup();
  const evidence = { required: ['photos'], reason: 'title', inspect: true };
  await assert.rejects(agents.draft({ template: 'rental', evidence: { ...evidence, reason: 'bad' } }), /evidence/);
  const { agent } = await agents.draft({ template: 'rental', evidence }, 5);
  assert.equal(agent.evidence, undefined);
  const revised = await agents.draft({ reviseId: agent.id, goal: 'Updated objective' }, 5);
  assert.deepEqual(agents.get(revised.agent.id).evidence, evidence);
});

for (const end of ['pause', 'finish', 'delete']) test('only an app tap can release the waiting tool call before ' + end, async t => {
  const { openDb, Store } = await import('../src/db.js');
  const { Bridge } = await import('../src/bridge.js');
  const { Cards } = await import('../src/cards.js');
  const { buildBotServer } = await import('../src/server.js');
  const { FakeOpenClaw } = await import('./fake-openclaw.js');
  const { loadConfig } = await import('./test-config.js');
  const db = openDb(':memory:');
  const store = new Store(db);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config: loadConfig({ SUSLIK_SECRET_KEY: 'a'.repeat(64) }) });
  const cards = new Cards({ store, bridge });
  const agents = bridge.personalAgents = new PersonalAgents({ db, bridge, cards, zone: () => 'UTC', now: () => start });
  const notifications = [];
  const runner = bridge.agentRunner = new AgentRunner(agents, setup().oc, async (id, body) => notifications.push({ id, body }));
  const bot = buildBotServer({ token: 'local', cards, bridge });
  t.after(async () => { await bot.close(); db.close(); });
  const { sessionKey, agentId, runId } = await running({ agents, runner });
  const chatId = agents.get(agentId).bundle.agent.chatId;
  const payload = { sessionKey, name: 'exec', detail: '{"command":"pwd"}' };
  const url = '/internal/agents/tool-policy';
  const method = 'POST';
  assert.equal((await bot.inject({ method, url, payload })).statusCode, 401);
  assert.equal((await runner.toolPolicy({ ...payload, detail: 'password' })).allowed, false);
  assert.equal((await runner.toolPolicy({ ...payload, detail: 'x'.repeat(32001) })).allowed, false);
  const fromJob = (path, data) => bot.inject({ method, url: '/internal/agents/' + path,
    headers: { authorization: 'Bearer local' }, payload: { sessionKey, agentId, runId, ...data } });
  assert.equal((await fromJob('results', {})).json().agent.id, agentId);
  assert.equal((await fromJob('results', { sessionKey: 'agent:main:cron:other' })).statusCode, 409);
  assert.equal((await fromJob('gallery', { key: 'missing' })).statusCode, 400);
  const pending = bot.inject({ method, url, payload, headers: { authorization: 'Bearer local' } }).then(r => r.json());
  for (let i = 0; i < 50 && !agents.toolApprovals.size; i++) await new Promise(resolve => setImmediate(resolve));
  const [id] = agents.toolApprovals.keys();
  assert.ok(id);
  assert.equal(JSON.parse(cards.row(id).spec).text, payload.detail);
  const answer = { action: 'option', option: 'allow', clientId: 'approved' };
  await assert.rejects(cards.settle(cards.row(id), answer, { via: 'telegram' }), /unavailable/);
  const full = JSON.stringify({ command: '```' + 'x'.repeat(1250) + 'END' });
  const another = runner.toolPolicy({ ...payload, detail: full });
  const secondId = [...agents.toolApprovals.keys()].at(-1);
  assert.notEqual(id, secondId);
  const longMessage = store.message(chatId, cards.row(secondId).message_id);
  assert.ok(longMessage.text.includes('END'));
  assert.ok(!longMessage.text.includes('```x'));
  assert.equal(notifications.length, 1);
  assert.equal(notifications[0].id, 1);
  assert.ok(!JSON.stringify(notifications).includes('pwd'));
  await cards.answer(chatId, id, answer, 1);
  assert.equal((await pending).allowed, true);
  await cards.answer(chatId, id, answer, 1);
  assert.ok(agents.toolApprovals.has(secondId));
  await cards.answer(chatId, secondId, { ...answer, option: 'deny', clientId: 'denied' }, 1);
  assert.equal((await another).allowed, false);
  const controller = new AbortController();
  const disconnected = runner.toolPolicy(payload, controller.signal);
  controller.abort();
  assert.equal((await disconnected).allowed, false);
  const stale = runner.toolPolicy(payload);
  if (end === 'pause') agents.command(agentId, 'pause');
  else if (end === 'delete') {
    agents.command(agentId, 'delete', { confirm: true });
    assert.equal(store.chatById(chatId).meeting_context, '');
    assert.ok(!store.chatById(chatId).deleted);
  } else await runner.finish(agentId, runId, 0.1, 'ok');
  assert.equal((await stale).allowed, false);
  assert.equal(agents.toolApprovals.size, 0);
  assert.equal((await runner.toolPolicy(payload)).allowed, false);
});

test('always allow is a per-agent owner grant that can be turned off', async t => {
  const { openDb, Store } = await import('../src/db.js');
  const { Bridge } = await import('../src/bridge.js');
  const { Cards } = await import('../src/cards.js');
  const { FakeOpenClaw } = await import('./fake-openclaw.js');
  const { loadConfig } = await import('./test-config.js');
  const db = openDb(':memory:');
  t.after(() => db.close());
  const store = new Store(db);
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config: loadConfig({ SUSLIK_SECRET_KEY: 'a'.repeat(64) }) });
  const cards = new Cards({ store, bridge });
  const agents = bridge.personalAgents = new PersonalAgents({ db, bridge, cards, zone: () => 'UTC', now: () => start });
  const runner = bridge.agentRunner = new AgentRunner(agents, setup().oc, async () => {});
  const { sessionKey, agentId } = await running({ agents, runner });
  const { chatId } = agents.get(agentId).bundle.agent;
  const ask = (name, params) => runner.toolPolicy({ sessionKey, name, detail: JSON.stringify(params) });
  const last = () => [...agents.toolApprovals.keys()].at(-1);
  const options = id => JSON.parse(cards.row(id).spec).options.map(o => o.id);
  const tap = (id, option) => cards.answer(chatId, id, { action: 'option', option, clientId: id + option }, 1);

  // Tools outside the grant never offer it, and a forged tap is refused.
  const admin = ask('gateway', { action: 'restart' });
  assert.deepEqual(options(last()), ['allow', 'deny']);
  await assert.rejects(tap(last(), 'always'));
  await tap(last(), 'deny');
  assert.equal((await admin).allowed, false);

  const first = ask('exec', { command: 'pwd' });
  const firstId = last();
  const second = ask('browser', { action: 'click' });
  const mail = ask('gmail__send_email', { to: 'a@example.com' });
  const mailId = last();
  assert.deepEqual(options(firstId), ['allow', 'always', 'deny']);
  await tap(firstId, 'always');
  assert.equal((await first).allowed, true);
  assert.equal((await second).allowed, true);
  assert.ok(agents.toolApprovals.has(mailId));
  await tap(mailId, 'deny');
  assert.equal((await mail).allowed, false);

  assert.equal((await ask('exec', { command: 'curl https://example.com; cat /home/node/.openclaw/workspace/a' })).allowed, true);
  // A reassuring method name grants nothing.
  const connector = ask('web__open', {});
  const waiting = ask('web__open', { page: 2 });
  const other = ask('web__type', {});
  await tap([...agents.toolApprovals.keys()].at(-3), 'always');
  assert.equal((await connector).allowed, true);
  assert.equal((await waiting).allowed, true);
  assert.equal((await ask('web__open', { page: 3 })).allowed, true);
  assert.equal(agents.toolApprovals.size, 1);
  await tap(last(), 'deny');
  assert.equal((await other).allowed, false);
  assert.equal((await ask('exec', { command: 'pwd' })).allowed, true);
  assert.equal((await runner.toolPolicy({ sessionKey, name: 'message', send: true })).allowed, false);
  assert.equal((await ask('exec', { command: 'echo password' })).allowed, false);
  for (const command of ['openclaw message send', 'docker ps', 'ssh host']) {
    const asked = ask('exec', { command });
    assert.deepEqual(options(last()), ['allow', 'deny']);
    await tap(last(), 'deny');
    assert.equal((await asked).allowed, false);
  }

  // The grant survives an approved edit, but not the owner's "Ask me again".
  agents.command(agentId, 'edit', { goal: 'Another goal' });
  const grant = agents.get(agentId).grant;
  assert.deepEqual([grant.own, grant.tools], [true, ['web__open']]);
  await tap(grant.card, 'ask');
  const closed = ask('web__open', {});
  await tap(last(), 'always');
  assert.equal((await closed).allowed, true);
  assert.equal(agents.get(agentId).grant.own, false);
  const again = ask('exec', { command: 'pwd' });
  assert.deepEqual(options(last()), ['allow', 'always', 'deny']);
  await tap(last(), 'always');
  assert.equal((await again).allowed, true);
  agents.command(agentId, 'stop');
  assert.equal(agents.get(agentId).grant, undefined);
});

test('saved galleries page by key, without leaking private links or repeating checks on unchanged results', async () => {
  const env = setup();
  const report = await running(env);
  const snapshot = env.agents.get(report.agentId);
  snapshot.evidence = { required: ['photos'], reason: 'title', inspect: true };
  env.agents.save(snapshot);
  const urls = Array.from({ length: 5 }, (_, i) => 'https://example.com/image-' + i);
  const item = { key: 'saved', fields: { photos: { type: 'image', urls },
    title: { type: 'text', value: 'Unconfirmed' } }, media: [{ type: 'image', url: urls[0] }] };
  env.runner.report({ ...report, items: [item] });
  const read = offset => env.runner.gallery({ ...report, key: 'saved', offset });
  assert.throws(() => read(-1), /offset/);
  assert.throws(() => env.runner.gallery({ ...report, key: 'saved', runId: 'stale' }), /active/);
  assert.deepEqual(read(0), { ok: true, urls: urls.slice(0, 4), total: 5, nextOffset: 4 });
  assert.deepEqual(read(4), { ok: true, urls: urls.slice(4), total: 5, nextOffset: null });
  env.runner.media({ ...report, urls: read(0).urls });
  env.runner.media({ ...report, inspected: read(0).urls });
  env.runner.report({ ...report, summary: 'Partial' });
  await env.runner.finish(report.agentId, report.runId, 0.1, 'ok');
  env.agents.command(report.agentId, 'run');
  await env.runner.tick();
  const msg = env.calls.filter(c => c.method === 'cron.add').at(-1).spec.payload.message;
  assert.equal(JSON.parse(msg.split('\n').at(-1)).seen[0].unchecked, 1);
  assert.ok(!msg.includes(urls[0]));
});

test('redirected images, previews and plan links keep their inspection across reports', async () => {
  const env = setup();
  const report = await running(env);
  const snapshot = env.agents.get(report.agentId);
  snapshot.bundle.agent.fields.push({ key: 'drawing', type: 'link', label: 'Diagram' });
  snapshot.evidence = { required: ['photos'], reason: 'title', inspect: true };
  env.agents.save(snapshot);
  const photo = 'https://images.example/file';
  const direct = 'https://cdn.example/assets/40bd001563085fc35165329ea1ff5c5ecbdbbeef/raw';
  const unchanged = 'https://images.example/unchanged';
  const urls = [photo, unchanged];
  const media = args => env.runner.media({ ...report, ...args });
  const result = (url, key = 'saved') => ({ key, match: true,
    fields: { photos: { type: 'image', urls: [url, unchanged] }, drawing: { type: 'link', url } },
    media: [{ type: 'image', url, preview: url }] });
  const send = (...items) => env.runner.report({ ...report, items });
  const read = () => env.agents.get(report.agentId);
  const receipt = { inspected: urls, destinations: [direct, null] };
  assert.throws(() => media(receipt), /Unknown/);
  assert.throws(() => media({ urls, destinations: [direct, null] }), /Invalid/);
  media({ urls });
  for (const destinations of [[], [direct], [null, 1], ['http://cdn.example/file', null],
    ['https://site.local/a', null], [direct + '?token=123', null], [direct + '/widget/x', null]]) {
    assert.throws(() => media({ inspected: urls, destinations }), /Invalid/);
  }
  assert.throws(() => send(result(direct)), /inspection/);
  send({ ...result(photo), match: false, fields: { ...result(photo).fields, title: { type: 'text', value: 'Pending' } } });
  media(receipt);
  assert.deepEqual(env.runner.gallery({ ...report, key: 'saved' }).urls, [direct, unchanged]);
  send(result(photo), result(direct, 'new'));
  const check = () => {
    const state = read();
    for (const item of state.bundle.items) {
      assert.deepEqual(item.fields.photos.urls, [direct, unchanged]);
      assert.equal(item.fields.drawing.url, direct);
      assert.equal(item.media[0].url, direct);
      assert.equal(item.media[0].preview, direct);
      assert.equal(state.inspections[item.id].length, 2);
    }
  };
  check();
  media({ urls: [direct] });
  media({ inspected: [direct] });
  send(result(photo));
  check();
  assert.throws(() => send(result(direct + '-other')), /inspection/);
});

test('photo projections bind to requested views on the same saved gallery', async () => {
  const env = setup();
  const report = await running(env);
  const state = env.agents.get(report.agentId);
  env.agents.bridge.config = { publicOrigin: 'https://example.com' };
  state.bundle.agent.fields.push({ key: 'drawing', type: 'link', label: 'Diagram' });
  env.agents.save(state);
  const key = 'projection';
  const urls = [1, 2, 3].map(i => 'https://example.com/' + i);
  const photos = { type: 'image', urls };
  const submit = (fields, diagram) => env.runner.report({ ...report, items: [{ key, fields, diagram }] });
  submit({ photos });
  const cameras = [1, 2, 3].map(i => ({ photo: '0' + i + '.jpg', x: i, y: 0, dx: 0, dy: -1 }));
  const wall = { a: [1, 2], b: [3, 5], views: cameras.map(c => c.photo) };
  const save = w => env.runner.gallery({ ...report, key, sources: urls, projections: [{ cameras, walls: [w] }] });
  assert.throws(() => save(wall), /source gallery/);
  env.runner.media({ ...report, urls });
  assert.throws(() => save({ ...wall, a: ['<script>', 1] }), /source gallery/);
  assert.ok(save(wall).ok);
  const diagram = { field: 'drawing', title: 'Estimated', note: 'Partial',
    blocks: [{ x: 0, y: 0, w: 60, h: 40, label: 'Input', detail: 'Details' }] };
  const result = () => Object.values(env.agents.get(report.agentId).diagrams)[0].data;
  submit({}, diagram);
  assert.deepEqual(result().groups[0].walls[0].views, [1, 2, 3]);
  submit({ photos: { ...photos, urls: urls.slice(1) } }, diagram);
  assert.equal(result().groups, undefined);
});

test('edit a running task while preserving the job and rejecting lost updates', async () => {
  const env = setup();
  const { agents, runner } = env;
  const { agentId: id } = await running(env);
  const before = agents.get(id);
  const expectedGoal = before.bundle.agent.goal;
  const goal = 'Required\nOnly direct trips';
  const chat = { title: 'Custom' };
  agents.bridge.store = { chatById: () => null, updateChat: (_, fields) => Object.assign(chat, fields) };
  for (const bad of [false, '  ', 'a'.repeat(4001)]) assert.throws(() => agents.command(id, 'edit', { goal: bad }), /4000/);
  assert.throws(() => agents.command(id, 'edit', { goal, budget: { perDay: -1 } }));
  const pending = runner.advance(id);
  agents.command(id, 'edit', { goal, expectedGoal });
  before.bundle.agent.goal = goal;
  assert.deepEqual(agents.get(id), before);
  assert.equal(chat.title, 'Custom');
  assert.ok(chat.meeting_context.endsWith(goal));
  assert.throws(() => agents.command(id, 'edit', { goal: 'Overwritten', expectedGoal }), /Reload/);
  await pending;
  assert.equal(agents.get(id).bundle.agent.goal, goal);
  assert.equal(agents.get(id).bundle.runs.length, 1);
});

test('editing schedule and limits mid-run preserves results, feedback and the single paid job', async () => {
  const env = setup();
  const { agents, runner, calls } = env;
  const report = await running(env);
  const id = report.agentId;
  runner.report({ ...report, items: [{ key: 'first', fields: { title: { type: 'text', value: 'A' } } }] });
  const { agent, items } = agents.get(id).bundle;
  agents.command(id, 'action', { item: items[0].id, action: agent.actions.find(x => x.kind === 'teach').id });
  const before = agents.get(id);
  const schedule = { everyMinutes: 45 };
  const edited = agents.command(id, 'edit', { schedule, budget: { perDay: 4, total: 8 }, title: 'Updated search' });
  assert.equal(edited.agent.state, 'running');
  assert.equal(edited.agent.nextRunAt, start + 45 * 60);
  assert.deepEqual(edited.agent.schedule, schedule);
  assert.equal(edited.agent.title, 'Updated search');
  assert.equal(edited.agent.budget.perDay, 4);
  assert.equal(edited.agent.budget.total, 8);
  assert.deepEqual(edited.items, before.bundle.items);
  assert.deepEqual(edited.rules, before.bundle.rules);
  assert.deepEqual(edited.runs, before.bundle.runs);
  assert.deepEqual(agents.get(id).job, before.job);
  runner.report({ ...report, summary: 'OK' });
  await runner.tick();
  await runner.tick();
  assert.equal(agents.get(id).bundle.agent.budget.spentTotal, 1);
  assert.equal(calls.filter(c => c.method === 'cron.add').length, 1);
});

test('a run cannot finish a newly changed stopping condition', async () => {
  for (const editFirst of [true, false]) {
    const { agents, runner } = setup();
    const { agent: { id } } = await agents.draft({ template: 'research', schedule: { everyMinutes: 30 }, ends: { condition: 'Old' } });
    agents.command(id, 'start');
    await runner.advance(id);
    const runId = agents.get(id).bundle.runs[0].id;
    const change = () => agents.command(id, 'edit', { ends: { condition: 'New' } });
    if (editFirst) change();
    runner.report({ agentId: id, runId, sessionKey: 'agent:main:cron:job1:run:r1', conditionMet: true, summary: 'Old' });
    if (!editFirst) change();
    await runner.finish(id, runId, 0.1, 'ok');
    assert.equal(agents.get(id).bundle.agent.state, 'running');
  }
});

test('edit on the card refines a proposal, a direct owner change invalidates it', async () => {
  const { agents } = setup();
  const { agent: { id, chatId, goal } } = await agents.draft({ template: 'research' }, 5);
  agents.command(id, 'start');
  await agents.draft({ goal: 'New objective' }, chatId);
  assert.equal(agents.answer(agents.get(id).card, { option: 'edit' }), false);
  assert.equal(agents.get(id).bundle.agent.goal, goal);
  await agents.draft({ schedule: { everyMinutes: 75 } }, chatId);
  agents.answer(agents.get(id).card, { option: 'start' });
  assert.equal(agents.get(id).bundle.agent.goal, 'New objective');
  assert.equal(agents.get(id).bundle.agent.schedule.everyMinutes, 75);
  await agents.draft({ goal: 'Stale proposal' }, chatId);
  const stale = agents.get(id).card;
  agents.command(id, 'edit', { goal: 'Owner change' });
  assert.equal(agents.answer(stale, { option: 'start' }), false);
  assert.equal(agents.get(id).bundle.agent.goal, 'Owner change');
});

test('a direct edit of a stopped agent resumes only on explicit request', async () => {
  const { agents } = setup();
  const { agent: { id } } = await agents.draft({ template: 'research' });
  agents.command(id, 'start');
  agents.command(id, 'stop');
  const stopped = agents.command(id, 'edit', { goal: 'Updated' }).agent;
  assert.equal(stopped.state, 'stopped');
  assert.equal(stopped.nextRunAt, null);
  const resumed = agents.command(id, 'edit', { goal: 'Final', resume: true }).agent;
  assert.equal(resumed.state, 'running');
  assert.equal(resumed.goal, 'Final');
  assert.equal(resumed.id, id);
});

test('confirmed deletion removes the revision family and pending proposals only', async () => {
  const { agents } = setup();
  const remove = id => agents.command(id, 'delete', { confirm: true });
  const unrelated = (await agents.draft({ template: 'fares' }, 5)).agent.id;
  const base = (await agents.draft({ template: 'research' }, 5)).agent.id;
  agents.command(base, 'start');
  // Existing installs can still have pending replacement rows from the older chat flow.
  const draft = async (goal, replaces = base) => {
    const { agent } = await agents.draft({ template: 'research', goal, separate: true }, 5);
    agents.save({ ...agents.get(agent.id), replaces });
    return agent.id;
  };
  remove(await draft('discard'));
  assert.equal(agents.get(base).bundle.agent.state, 'running');
  const id = await draft('update');
  agents.command(id, 'start');
  const next = await draft('another proposal', id);
  const card = agents.get(next).card;
  const closed = [];
  agents.cards.close = c => closed.push(c);
  assert.throws(() => remove(base), /read-only/);
  assert.throws(() => agents.command(id, 'delete', { confirm: 'true' }), /Confirm/);
  assert.deepEqual(remove(id), { ok: true });
  for (const gone of [base, next, id]) assert.throws(() => agents.get(gone), /Unknown/);
  assert.deepEqual(agents.list().map(a => a.id), [unrelated]);
  assert.ok(closed.includes(card));
  assert.equal(agents.answer(card, { option: 'start' }), false);
});

test('deletion retires even an in-flight cron.add and denies late requests', async () => {
  for (const inFlight of [true, false]) {
    const { agents, runner, calls } = setup();
    const { agent: { id } } = await agents.draft({ template: 'fares' });
    agents.command(id, 'start');
    agents.command(id, 'run');
    const adding = runner.advance(id);
    if (!inFlight) await adding;
    let ended;
    agents.events.on(id, event => { ended = event.type; });
    agents.command(id, 'delete', { confirm: true });
    await adding;
    assert.equal(ended, 'deleted');
    assert.equal(calls.at(-1).method, 'cron.remove');
    assert.equal(calls.at(-1).spec.id, 'job1');
    assert.deepEqual(await runner.toolPolicy({ sessionKey: 'agent:main:cron:job1' }), { personal: true, allowed: false });
    await runner.tick();
    assert.deepEqual(agents.list(), []);
  }
});
