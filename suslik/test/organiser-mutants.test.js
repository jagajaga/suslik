// SPDX-License-Identifier: AGPL-3.0-only
// Every guard of the chat organiser can fail: each mutant copies src/ (inside the package, so its dependencies
// resolve), breaks one rule in the copy, and the guard that holds that rule must then fail.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { guards } from './organiser-guards.js';

const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const O = 'organiser.js';
const R = 'archive-rules.js';
const MUTANTS = [
  ['hard guards hold whatever the model says', O, "if (chat.pin_rank > 0) return 'pinned';", ''],
  ['hard guards hold whatever the model says', O, "if (this.db.prepare('SELECT 1 FROM messages WHERE chat_id = ? AND favourite_at > 0').get(chat.id)) return 'favourite message';", ''],
  ['hard guards hold whatever the model says', O, "if (this.meta(chat.id).keep_visible) return 'keep visible';", ''],
  ['archive only when the model is sure enough', O, "j.confidence >= bars[m.kind]", 'j.confidence >= 0'],
  ['prefilters decide the obvious without the model', O, 'if (now - use.lastUse < recent ||', 'if (false ||'],
  ['prefilters decide the obvious without the model', O, "if (kind === 'series' && use.lastUse < head.created_at) {", 'if (false) {'],
  ['the judgement sees rich context', O, "rhythm ${use.rhythm ? `about every ${use.rhythm} days` : 'none yet'}", ''],
  ['judgements are cached by context', O, 'if (meta.judged_hash === h &&', 'if (false &&'],
  ['the first run previews and waits for his approval', O, 'if (!st.approved_at) {', 'if (false) {'],
  ['thresholds learn from his corrections', O, '+ 0.8 * undoRate', '+ 0'],
  ['archive only when the model is sure enough', O, 'project: 0.95 }', 'project: 0.85 }'],
  ['something for him brings a chat back', O, "/\\?\\s*$/.test(String(m.text || '')) ? 'Back: a question for you'", "false ? 'Back: a question for you'"],
  ['his unarchive is remembered', O, "this.setMeta(id, { archived_log: 0, comebacks: meta.comebacks + 1, keep_visible: meta.comebacks + 1 >= 2 ? 1 : meta.keep_visible });", 'this.setMeta(id, { archived_log: 0, comebacks: meta.comebacks + 1, keep_visible: meta.keep_visible });'],
  ['sure filing waits two weeks as would-file', 'folders.js', 'if (this.fileTrial(userId)) p.wouldFile = true;', 'if (false) p.wouldFile = true;'],
  ['a model that cannot answer keeps every judged chat', O, "      if (!j) { counts.kept++; continue; }", "      if (!j) { counts.archive++; archive.push({ chatId: m.c.id, title: '', kind: m.kind, reason: 'x', confidence: 1, comeBack: 0, lastUse: 0 }); continue; }"],
  ['a chat Suslik would archive is not offered for a folder', 'folders.js', 'const chats = all.filter((c) => !held.has(c.id));', 'const chats = all;'],
  ['a chat Suslik would archive is not offered for a folder', 'folders.js', '&& !declined.has(c.id) && !held.has(c.id));', '&& !declined.has(c.id));'],
  ['a chat Suslik would archive is not offered for a folder', 'folders.js', 'const shown = (p.chatIds || []).filter((c) => !held.has(c));', 'const shown = p.chatIds || [];'],
  ['a chat Suslik would archive is not offered for a folder', O, 'if (folders) folders.held = (userId) => this.held(userId);', ''],
  ['a chat Suslik would archive is not offered for a folder', O, 'c.archived = 1 AND oc.archived_log > 0\').all(userId)) ids.add(r.chat_id);', 'c.archived = 1 AND oc.archived_log > 0\').all(userId)) void r;'],
  ['a chat he filed himself is judged with that', O, "if (filedByHim) return 'reference';", ''],
  ['a chat he filed himself is judged with that', O, "${f.byHim ? 'he filed it here; ' : ''}", ''],
  ['approving answers before the archiving is done', O, '    this.startJob(userId);\n    return this.view(userId);', '    await this.startJob(userId);\n    return this.view(userId);'],
  ['approving answers before the archiving is done', O, 'if (runs && st.approved_at && !(job && !job.error)) {', 'if (runs && st.approved_at) {'],
  ['approving twice archives once', O, 'if (!this.archiving.has(userId)) {', 'if (true) {'],
  ['a failure half way is told as it is', O, "this.setJob(userId, { ...job, error: clip(e.message || String(e), 80) });", 'job.left.shift(); job.done++; this.setJob(userId, job); continue;'],
  ['a failure half way is told as it is', O, 'const r = await this.archiveItems(userId, [it], job.run);', 'const r = await this.archiveItems(userId, [it]);'],
  ['a restart carries on the archiving', O, 'if (job && !job.error) this.startJob(u);', ''],
  // The smart levels.
  ['open-loop chats are never archived', O, "return 'inbox';", "return '';"],
  ['open-loop chats are never archived', O, "if (sendAction(JSON.parse(k.spec))) return 'send card';", 'void k;'],
  ['open-loop chats are never archived', O, "if (cards.some((k) => (k.message_id || last.id) > hisLast)) return 'card';", ''],
  ['open-loop chats are never archived', O, "if (last.role === 'user') return 'his last word';", ''],
  ['open-loop chats are never archived', O, "last.id > Math.max(hisLast, chat.last_read_id || 0)) return 'unread reply';", "false) return 'unread reply';"],
  ['open-loop chats are never archived', O, "{ add('question'); continue; }", '{ void 0; }'],
  ['open-loop chats are never archived', O, "} else if (a) { add(a === 'promise' ? 'his promise' : 'waits for him'); continue; }", '}'],
  ['open-loop chats are never archived', O, 'p.archive = await this.withoutLoops(userId, p.archive, p.counts);', ''],
  ['open-loop chats are never archived', O, "out.set(id, c.waits === false && c.promise === false ? '' : c.promise === true && c.waits !== true ? 'promise' : 'waits');", "out.set(id, c.waits === true ? 'waits' : '');"],
  ['his own markers are never archived', O, "if (chat.marked_unread) return 'marked unread';", ''],
  ['his own markers are never archived', O, "AND f.origin = 'manual'\").get(chat.id)) return 'his own folder';", "AND f.origin = 'manual'\").get(chat.id)) return '';"],
  ['his own markers are never archived', O, "if (st && this.seriesHeads(chat.user_id).get(st)?.id === chat.id) return 'newest of a series';", ''],
  ['a chat goes by its own rhythm', R, 'if (quiet < Math.max(c.mult * s.rhythm, c.floor) * k) return null;', 'if (quiet < c.floor * k) return null;'],
  ['a chat goes by its own rhythm', R, 'aggressive: { feed: 2, muted: 2, oneOff: 5, mult: 2.5, floor: 4, noRhythm: 14 },', 'aggressive: { feed: 2, muted: 2, oneOff: 5, mult: 2.5, floor: 21, noRhythm: 14 },'],
  ['feeds go fast unless he reads them', R, 'if ((s.opensRecent || 0) >= ACTIVE_OPENS) return null; // a feed he reads', ''],
  ['feeds go fast unless he reads them', R, 'if (s.telegram) {', 'if (false) {'],
  ['feeds go fast unless he reads them', R, "if (bound || series || eng.writes === 0) return 'feed';", "if (bound || series) return 'feed';"],
  ['feeds go fast unless he reads them', R, 'const startsTurn = !prev || m.date - prev.date > TURN_GAP;', "const startsTurn = !prev || (prev.role !== 'user' && m.date - prev.date > TURN_GAP);"],
  ['clocks count his active days', R, 'const active = s.active ||', 'const active = null ||'],
  ['people and what is coming up keep a chat', O, '>= CLOSE_RANK)) { counts.people++; continue; }', '>= 2)) { counts.people++; continue; }'],
  ['people and what is coming up keep a chat', O, 'if (soon) { counts.upcoming++; continue; }', ''],
  ['people and what is coming up keep a chat', O, 'if (unchecked) { counts.upcomingUnchecked++; continue; }', ''],
  ['people and what is coming up keep a chat', R, ".split(' ').filter(Boolean).length >= 2 &&", ".split(' ').filter(Boolean).length >= 1 &&"],
  ['reference chats stay unless he tidies', O, 'if (reference && !manual) { counts.reference++; continue; }', ''],
  ['a kept reason never comes back', O, 'if (kept.length && !manual) { counts.keptByHim++; continue; }', ''],
  ['a kept reason never comes back', R, 'const go = (code, reason) => (kept.has(code) ? null : { code, reason });', 'const go = (code, reason) => ({ code, reason });'],
  ['a kept reason never comes back', O, '        else this.rejectReason(it.chatId, it.code);', ''],
  ['a kept reason never comes back', O, "    this.rejectReason(id, meta.code);\n    this.emit(chat.user_id);", '    this.emit(chat.user_id);'],
  ['a kept reason never comes back', O, '        this.rejectReason(r.chat_id, m.code);', ''],
  ['the model is asked only within the memory share', O, 'if (!this.shareLeft()) {', 'if (false) {'],
  ['the model is asked only within the memory share', O, 'if (meta.loop_msg === lastId) out.set(x.chat.id, meta.loop);', 'if (false) out.set(x.chat.id, meta.loop);'],
  ['the model is asked only within the memory share', O, 'if (Number(st.total) >= HARD_STOP) return false;', ''],
  ['a raised level previews first', O, 'if (levelRank(st.level) > levelRank(st.level_ok)) {', 'if (false) {'],
  ['tidy undo puts back its own run', O, 'if (this.cancelled.has(userId)) {', 'if (false) {'],
  ['tidy undo puts back its own run', O, "if (teach) for (const it of j.left || []) this.rejectReason(it.chatId, it.code);", ''],
  ['tidy answers at once without a model call', O, '    if (this.cachedOnly) return out; // a Tidy he waits for: the rule decides what was never asked\n', ''],
  ['tidy answers at once without a model call', O, '    if (this.cachedOnly) return out; // a Tidy he waits for: what was never judged stays\n', ''],
  ['every archive has a plain reason', O, 'reason: clip(x.d.reason, 60),', "reason: `${x.d.reason} since 2026-01-01`,"],
];

for (const [guard, file, from, to] of MUTANTS) {
  test(`mutant: ${guard} (${from.slice(0, 40)}…)`, async () => {
    assert.ok(guards[guard], `no guard named ${guard}`);
    const dir = fs.mkdtempSync(path.join(PKG, '.mutant-'));
    try {
      fs.cpSync(path.join(PKG, 'src'), path.join(dir, 'src'), { recursive: true });
      const f = path.join(dir, 'src', file);
      const text = fs.readFileSync(f, 'utf8');
      assert.equal(text.split(from).length, 2, `the mutant's text is in src/${file} once: ${from}`);
      fs.writeFileSync(f, text.replace(from, to));
      const url = (x) => pathToFileURL(path.join(dir, 'src', x)).href;
      const { openDb, Store } = await import(url('db.js'));
      const { Folders } = await import(url('folders.js'));
      const mod = await import(url('organiser.js'));
      await assert.rejects(Promise.resolve().then(() => guards[guard]({ ...mod, Folders, openDb, Store })), `the guard "${guard}" fails with the rule broken`);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });
}
