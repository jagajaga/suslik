// SPDX-License-Identifier: AGPL-3.0-only

// A monthly AI spend watch: adds up what the assistant cost this month and says so in the Inbox at 80 % and 100 % of the
// limit the owner set at the provider (the provider stops answering at its limit; this warns before and when it does).
import fs from 'node:fs';
import zlib from 'node:zlib';
import { DatabaseSync } from 'node:sqlite';
import { OWNER_ID } from './auth.js';

const LIMIT_URLS = {
  anthropic: 'https://console.anthropic.com/settings/limits',
  openai: 'https://platform.openai.com/settings/organization/limits',
};
const PROVIDER_NAMES = { anthropic: 'Anthropic', openai: 'OpenAI' };

/** 'YYYY-MM' (UTC) of a time in ms. */
export function monthOf (ms) {
  return new Date(ms).toISOString().slice(0, 7);
}

/**
 * The cost in USD of one transcript event, 0 unless it is an assistant message of the provider.
 * Event shape, read from the pinned OpenClaw image (ghcr.io/openclaw/openclaw:2026.10.2, never a live install):
 *   { type: 'message', timestamp: ISO, message: { role: 'assistant', provider, model, usage: { input, output, cacheRead,
 *     cacheWrite, cost: { input, output, cacheRead, cacheWrite, total } } } }
 * `message.usage.cost.total` is set by calculateUsageCost in /app/node_modules/@openclaw/ai/dist/src-*.mjs (the sum of the
 * four parts, or the provider's billed amount); `message.provider` is the model's provider id ('anthropic', 'openai');
 * dist/export-html/template.js reads the same fields (entry.timestamp, msg.role, msg.provider, msg.usage.cost).
 */
export function costOfEvent (event, providerPrefix) {
  const m = event?.message;
  if (!m || m.role !== 'assistant' || typeof m.provider !== 'string' || !m.provider.startsWith(providerPrefix)) return 0;
  const total = m.usage?.cost?.total;
  return typeof total === 'number' && Number.isFinite(total) ? total : 0;
}

/** The Inbox item for a level ('warn' | 'reached'); `dedupe` is the key (callers send it as dedupeKey). */
export function spendNotice ({ level, spentUsd, limitUsd, provider, month }) {
  const key = String(provider || '').replace(/-key$/, '');
  const name = PROVIDER_NAMES[key] || 'your AI provider';
  const reached = level === 'reached';
  const spent = Math.round(spentUsd);
  const limit = Math.round(limitUsd);
  return {
    title: reached ? `AI spending: you reached your $${limit} monthly limit` : `AI spending: $${spent} of your $${limit} monthly limit`,
    body: reached
      ? `The assistant and the memory import have used about $${spent} this month, which is your $${limit} limit at ${name}. It stops answering until you raise the limit or the month ends.`
      : `The assistant and the memory import have used about $${spent} of the $${limit} monthly limit you set at ${name}. When the limit is reached the assistant stops answering; raise it there to keep it going.`,
    kind: 'spend',
    priority: reached ? 'high' : 'normal',
    dedupe: `spend-${level}-${month}`,
    target: LIMIT_URLS[key] || '',
  };
}

export class SpendWatch {
  constructor ({ db, config, notify, clock = Date.now, log = () => {} }) {
    this.db = db;
    this.config = config;
    this.notify = notify;
    this.clock = clock;
    this.log = log;
    const { limitUsd, provider } = config.spend;
    this.limitUsd = limitUsd;
    this.provider = provider;
    // 'anthropic-key' is the setting; OpenClaw names the provider 'anthropic'.
    this.prefix = String(provider || '').replace(/-key$/, '');
    this.enabled = limitUsd > 0 && !!this.prefix && !/subscription/.test(provider);
    this.timer = null;
    if (this.enabled) db.exec('CREATE TABLE IF NOT EXISTS spend_state (key TEXT PRIMARY KEY, value REAL NOT NULL)');
  }

  #get (key) { return this.db.prepare('SELECT value FROM spend_state WHERE key = ?').get(key)?.value ?? 0; }

  #set (key, value) { this.db.prepare('INSERT INTO spend_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value').run(key, value); }

  /** Reads agent rows after the last one seen into per-month sums. */
  #scanAgent (nowMs) {
    const file = this.config.sources?.assistantMemory;
    if (!file || !fs.existsSync(file)) return;
    let agent;
    try {
      agent = new DatabaseSync(file, { readOnly: true });
      const rows = agent.prepare('SELECT rowid AS id, event_json, event_zstd FROM transcript_events WHERE rowid > ? ORDER BY rowid').all(this.#get('rowid'));
      if (!rows.length) return;
      const sums = new Map();
      for (const r of rows) {
        try {
          const json = r.event_json || (r.event_zstd ? zlib.zstdDecompressSync(Buffer.from(r.event_zstd)).toString('utf8') : '');
          if (!json) continue;
          const event = JSON.parse(json);
          const usd = costOfEvent(event, this.prefix);
          if (!usd) continue;
          const at = event.timestamp ?? event.message?.timestamp;
          const ms = typeof at === 'number' ? at : Date.parse(at);
          const month = monthOf(Number.isFinite(ms) ? ms : nowMs);
          sums.set(month, (sums.get(month) || 0) + usd);
        } catch (e) { this.log(`spend: row ${r.id}: ${e.message}`); }
      }
      this.db.exec('BEGIN');
      try {
        for (const [month, usd] of sums) this.#set(`usd:${month}`, this.#get(`usd:${month}`) + usd);
        this.#set('rowid', rows[rows.length - 1].id);
        this.db.exec('COMMIT');
      } catch (e) { this.db.exec('ROLLBACK'); throw e; }
    } finally {
      try { agent?.close(); } catch { /* closed */ }
    }
  }

  /** Proactive's ledgers are small and rewritten: read whole, only this month's lines. */
  #ledgerUsd (month) {
    let sum = 0;
    for (const f of this.config.spend.ledgerFiles || []) {
      let text;
      try { text = fs.readFileSync(f, 'utf8'); } catch { continue; }
      for (const line of text.split('\n')) {
        if (!line.trim()) continue;
        try {
          const { at, usd } = JSON.parse(line);
          if (typeof usd === 'number' && Number.isFinite(usd) && monthOf(Date.parse(at)) === month) sum += usd;
        } catch { /* a torn line */ }
      }
    }
    return sum;
  }

  /** What the memory import spent this month (scripts/memory_import.py books it under "month:YYYY-MM" when a monthly limit is set). */
  #importUsd (month) {
    const file = this.config.spend.importLedger;
    if (!file) return 0;
    try {
      const usd = JSON.parse(fs.readFileSync(file, 'utf8'))?.windows?.[`month:${month}`]?.spent;
      return typeof usd === 'number' && Number.isFinite(usd) && usd > 0 ? usd : 0;
    } catch { return 0; }
  }

  async tick () {
    if (!this.enabled) return null;
    const now = this.clock();
    const month = monthOf(now);
    try { this.#scanAgent(now); } catch (e) { this.log(`spend: agent database: ${e.message}`); }
    // The assistant's own (agent rows: the spend_state the memory import reads back) plus proactive's and the import's.
    const spentUsd = this.#get(`usd:${month}`) + this.#ledgerUsd(month) + this.#importUsd(month);
    const ratio = spentUsd / this.limitUsd;
    const level = ratio >= 1 ? 'reached' : ratio >= 0.8 ? 'warn' : 'none';
    if (level !== 'none' && !this.#get(`said:${level}:${month}`)) {
      const { dedupe, ...notice } = spendNotice({ level, spentUsd, limitUsd: this.limitUsd, provider: this.provider, month });
      try {
        await this.notify(OWNER_ID, { ...notice, dedupeKey: dedupe });
        this.#set(`said:${level}:${month}`, 1);
      } catch (e) { this.log(`spend notice ${dedupe} failed: ${e.message}`); }
    }
    return { month, spentUsd, limitUsd: this.limitUsd, level };
  }

  start () {
    if (!this.enabled) return;
    const run = () => this.tick().catch((e) => this.log(`spend: ${e.message}`));
    run();
    this.timer = setInterval(run, this.config.spend.everyMs);
    this.timer.unref?.();
  }
}
