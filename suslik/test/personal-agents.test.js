// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { PersonalAgents, templates } from '../src/personal-agents.js';
import { AgentRunner } from '../src/agent-runner.js';
import { nextRun, nextMidnight } from '../src/agent-schedule.js';

const sec = str => Date.parse(str) / 1000;
const start = sec('2026-03-08T12:00Z');
function setup () {
  const calls = [];
  const cards = { close () {}, create (input) { calls.push(input); return { id: 'card' + calls.length }; } };
  const db = new DatabaseSync(':memory:');
  const bridge = { createChat: async () => ({ id: 8 }) };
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
  assert.deepEqual(calls[0].spec.payload.toolsAllow, ['web_search', 'web_fetch', 'suslik_agent_report']);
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

test('unknown cost pauses instead of making an unmetered retry', async () => {
  const env = setup();
  const { agentId, runId } = await running(env);
  await env.runner.finish(agentId, runId, null);
  assert.equal(env.agents.get(agentId).bundle.agent.pauseReason, 'error');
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
    assert.equal(agent.budget.spentTotal, missingCostEntries ? 0 : 2);
    assert.equal(agent.pauseReason, missingCostEntries ? 'error' : 'budget');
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
