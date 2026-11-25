// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { openDb } from '../src/db.js';
import { SpendWatch, costOfEvent, monthOf, spendNotice } from '../src/spend.js';

const NOV = Date.parse('2026-11-24T12:00:00Z');
const DEC = Date.parse('2026-12-02T12:00:00Z');

function setup ({ limitUsd = 100, provider = 'anthropic-key', ledgers = [], now = NOV, importWindows = null } = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'spend-'));
  const agent = path.join(dir, 'openclaw-agent.sqlite');
  const a = new DatabaseSync(agent);
  a.exec(fs.readFileSync(new URL('./fixtures/openclaw-agent-usage.sql', import.meta.url), 'utf8'));
  a.close();
  const ledgerFiles = ledgers.map((lines, i) => {
    const f = path.join(dir, `ledger${i}.jsonl`);
    fs.writeFileSync(f, lines.map((l) => JSON.stringify(l)).join('\n') + '\n');
    return f;
  });
  let importLedger = '';
  if (importWindows) {
    importLedger = path.join(dir, 'ledger.json');
    fs.writeFileSync(importLedger, JSON.stringify({ windows: importWindows }));
  }
  const sent = [];
  const t = { now };
  const watch = new SpendWatch({
    db: openDb(':memory:'),
    config: { spend: { limitUsd, provider, ledgerFiles, importLedger, everyMs: 900_000 }, sources: { assistantMemory: agent } },
    notify: async (userId, body) => { sent.push({ userId, body }); },
    clock: () => t.now,
  });
  return { watch, sent, agent, t };
}

test('month to date counts only this month and this provider', async () => {
  const { watch } = setup();
  const r = await watch.tick();
  assert.equal(r.spentUsd, 83);
  assert.equal(r.level, 'warn');
  assert.equal(r.month, '2026-11');
});

test('the ledger files add their usd for this month', async () => {
  const { watch } = setup({ ledgers: [[{ at: '2026-11-15T08:00:00Z', usd: 20 }, { at: '2026-10-15T08:00:00Z', usd: 99 }]] });
  const r = await watch.tick();
  assert.equal(r.spentUsd, 103);
  assert.equal(r.level, 'reached');
});

test('the memory import counts toward the month, its other windows do not', async () => {
  const { watch } = setup({ importWindows: { 'month:2026-11': { spent: 12.5, reserved: 3 }, 'day:2026-11-24': { spent: 4, reserved: 0 }, 'month:2026-10': { spent: 50 } } });
  const plain = setup();
  assert.equal((await watch.tick()).spentUsd, (await plain.watch.tick()).spentUsd + 12.5);
});

test('each level notifies once per month', async () => {
  const { watch, sent, agent, t } = setup();
  await watch.tick();
  await watch.tick();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].body.dedupeKey, 'spend-warn-2026-11');
  assert.equal(sent[0].body.kind, 'spend');
  assert.equal(sent[0].body.dedupe, undefined);
  const a = new DatabaseSync(agent);
  const ins = a.prepare('INSERT INTO transcript_events (session_id, seq, event_json) VALUES (?, ?, ?)');
  const ev = (usd, at) => JSON.stringify({ timestamp: at, message: { role: 'assistant', provider: 'anthropic', usage: { cost: { total: usd } } } });
  ins.run('s9', 1, ev(30, '2026-11-20T00:00:00Z'));
  await watch.tick();
  await watch.tick();
  assert.equal(sent.length, 2);
  assert.equal(sent[1].body.dedupeKey, 'spend-reached-2026-11');
  assert.equal(sent[1].body.priority, 'high');
  t.now = DEC;
  ins.run('s9', 2, ev(85, '2026-12-01T00:00:00Z'));
  a.close();
  const r = await watch.tick();
  assert.equal(r.level, 'warn');
  assert.equal(r.spentUsd, 85);
  assert.equal(sent.length, 3);
  assert.equal(sent[2].body.dedupeKey, 'spend-warn-2026-12');
});

test('no limit or a subscription switches it off', async () => {
  assert.equal(setup({ limitUsd: 0 }).watch.enabled, false);
  assert.equal(setup({ provider: 'claude-subscription' }).watch.enabled, false);
  assert.equal(setup().watch.enabled, true);
  const off = setup({ limitUsd: 0 });
  assert.equal(await off.watch.tick(), null);
  assert.equal(off.sent.length, 0);
});

test('the notice says how much, of what, and where to raise it', () => {
  const n = spendNotice({ level: 'warn', spentUsd: 83.4, limitUsd: 100, provider: 'anthropic-key', month: '2026-11' });
  assert.equal(n.title, 'AI spending: $83 of your $100 monthly limit');
  assert.match(n.body, /stops answering/);
  assert.equal(n.target, 'https://console.anthropic.com/settings/limits');
  assert.equal(n.kind, 'spend');
  assert.equal(n.priority, 'normal');
  assert.equal(n.dedupe, 'spend-warn-2026-11');
  const r = spendNotice({ level: 'reached', spentUsd: 100, limitUsd: 100, provider: 'openai-key', month: '2026-11' });
  assert.equal(r.priority, 'high');
  assert.equal(r.target, 'https://platform.openai.com/settings/organization/limits');
  assert.equal(r.dedupe, 'spend-reached-2026-11');
});

test('a reread does not double count', async () => {
  const { watch } = setup();
  const a = await watch.tick();
  const b = await watch.tick();
  assert.equal(a.spentUsd, 83);
  assert.equal(b.spentUsd, 83);
});

test('a restart keeps the sum and the notices already sent', async () => {
  const { watch, sent, agent } = setup();
  await watch.tick();
  const again = new SpendWatch({ db: watch.db, config: watch.config, notify: async (u, b) => { sent.push(b); }, clock: () => NOV });
  const r = await again.tick();
  assert.equal(r.spentUsd, 83);
  assert.equal(sent.length, 1);
  assert.ok(agent);
});

test('costOfEvent and monthOf', () => {
  const ev = (p, total, role = 'assistant') => ({ message: { role, provider: p, usage: { cost: { total } } } });
  assert.equal(costOfEvent(ev('anthropic', 2.5), 'anthropic'), 2.5);
  assert.equal(costOfEvent(ev('openai', 2.5), 'anthropic'), 0);
  assert.equal(costOfEvent(ev('anthropic', 2.5, 'user'), 'anthropic'), 0);
  assert.equal(costOfEvent(ev('anthropic', NaN), 'anthropic'), 0);
  assert.equal(costOfEvent({ message: { role: 'assistant', provider: 'anthropic' } }, 'anthropic'), 0);
  assert.equal(costOfEvent(null, 'anthropic'), 0);
  assert.equal(monthOf(Date.parse('2026-12-31T23:59:59Z')), '2026-12');
});
