// SPDX-License-Identifier: AGPL-3.0-only
// The guards of the chat organiser (src/organiser.js) and the review's "would file" mode (src/folders.js). Each takes
// the modules under test so organiser-mutants.test.js can break one rule in a copy and see its guard fail. All chats
// and folders are invented.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const DAY = 86400;
export const T = 1_800_000_000; // "now" for the organiser

/** A store with invented chats of different uses, Folders, and an Organiser with a scripted model and a fixed clock. */
export function setup (m, { answer = null, loops = null } = {}) {
  const store = new m.Store(m.openDb(':memory:'));
  const mk = (title, { age = 60, used = 40, wrote = true, msgs = 4, userId = 1, text = 'How do I do this?' } = {}) => {
    const c = store.createChat({ sessionKey: `agent:main:t:${title}`, title, userId, at: T - age * DAY });
    for (let i = 0; i < msgs; i++) {
      const at = T - used * DAY - (msgs - i) * 60;
      store.addMessage(c.id, { role: i % 2 === 0 && wrote ? 'user' : 'assistant', text: i === 0 ? text : 'Here it is.', date: at });
    }
    const last = store.db.prepare('SELECT MAX(id) AS id FROM messages WHERE chat_id = ?').get(c.id).id;
    store.updateChat(c.id, { last_read_id: last, named_at: 1 });
    return c.id;
  };
  const ids = {
    fresh: mk('Today plans', { used: 1 }),
    stale: mk('Old flight question', { used: 50 }),
    stale2: mk('Printer driver help', { used: 45 }),
    pinned: mk('Pinned chat', { used: 60 }),
    fav: mk('Recipe with a favourite', { used: 60 }),
    young: mk('New chat', { age: 1, used: 1 }),
    d1: mk('Inbox · 1 May', { age: 31, used: 30, wrote: false }),
    d2: mk('Inbox · 2 May', { age: 29, used: 28, wrote: false }),
    other: mk('Someone else', { used: 60, userId: 2 }),
  };
  store.db.prepare('UPDATE chats SET pin_rank = 1 WHERE id = ?').run(ids.pinned);
  store.db.prepare('UPDATE messages SET favourite_at = 1 WHERE chat_id = ? AND id = 1').run(ids.fav);
  const calls = [];
  const loopCalls = [];
  const ask = async (system, text, schema, opts) => {
    if (opts?.purpose === 'archive-loops') {
      // The open-loop check: nothing waits unless the test says so.
      loopCalls.push({ system, text, opts });
      const ids_ = [...text.matchAll(/^#(\d+)$/gm)].map((x) => Number(x[1]));
      return JSON.stringify({ chats: ids_.map((id) => (loops ? loops(id, ids) : { id, waits: false, promise: false })).filter(Boolean) });
    }
    calls.push({ system, text, opts });
    const ids_ = [...text.matchAll(/^#(\d+) /gm)].map((x) => Number(x[1]));
    return JSON.stringify({ chats: ids_.map((id) => (answer ? answer(id, ids) : { id, decision: 'archive', confidence: 0.95, why: 'Done and dormant', comeBack: '' })).filter(Boolean) });
  };
  const events = [];
  const handlers = {};
  const bridge = {
    on (t, f) { (handlers[t] ||= []).push(f); }, off () {},
    emit: (t, v, u) => events.push({ t, v, u }),
    emitChat (row) { for (const f of handlers.chat || []) f({ id: row.id, archived: !!row.archived }); },
    async updateChat (id, { archived }) { store.updateChat(id, { archived: archived ? 1 : 0 }); this.emitChat(store.chatById(id)); },
  };
  const folders = new m.Folders({ store, bridge, ask: async () => '{"chats":[]}', debounceMs: 0 });
  const org = new m.Organiser({ store, bridge, folders, ask, jobs: async () => [], now: () => T });
  org.budget.take = () => true;
  org.loopBudget.take = () => true;
  const fire = (t, v) => { for (const f of handlers[t] || []) f(v); };
  return { store, org, folders, ids, calls, loopCalls, events, fire, bridge };
}

const archivedIds = (p) => p.archive.map((a) => a.chatId).sort((a, b) => a - b);

export const guards = {
  /** Pinned, favourite, a draft, running work, Keep visible, a new chat, another account's: never, whatever the model says. */
  async 'hard guards hold whatever the model says' (m) {
    const { org, store, ids } = setup(m, { answer: (id) => ({ id, decision: 'archive', confidence: 1, why: 'x', comeBack: '' }) });
    store.db.prepare("INSERT INTO drafts (user_id, chat_id, body, updated_at) VALUES (1, ?, '{\"text\":\"hi\"}', 1)").run(ids.stale2);
    org.setMeta(ids.stale, { keep_visible: 1 });
    const p = await org.plan(1);
    for (const k of ['pinned', 'fav', 'young', 'stale', 'stale2', 'other']) assert.ok(!archivedIds(p).includes(ids[k]), `${k} is never archived`);
  },

  /** With the model unavailable (subscription used up, no network) every judged chat is kept; the obvious still is decided. */
  async 'a model that cannot answer keeps every judged chat' (m) {
    const { org, ids } = setup(m);
    org.ask = async () => { throw new Error('rate limited: weekly limit reached'); };
    let p = await org.plan(1);
    assert.deepEqual(archivedIds(p), [ids.d1], 'only the older digest, decided without the model');
    assert.ok(p.counts.kept >= 2 && p.counts.judged === 0, 'the middle is kept');
    const v = setup(m);
    v.org.budget.take = () => false; // the daily budget used up: the same
    p = await v.org.plan(1);
    assert.deepEqual(archivedIds(p), [v.ids.d1]);
  },

  /** Archive only at or above the kind's bar; unsure and below the bar keep. */
  async 'archive only when the model is sure enough' (m) {
    const { org, ids } = setup(m, { answer: (id, ids) => ({ id, decision: id === ids.stale ? 'archive' : 'unsure', confidence: id === ids.stale ? 0.9 : 0.99, why: 'Done', comeBack: '' }) });
    let p = await org.plan(1);
    assert.deepEqual(archivedIds(p), [ids.d1, ids.stale].sort((a, b) => a - b), 'the sure one and the older digest; unsure keeps');
    const low = setup(m, { answer: (id) => ({ id, decision: 'archive', confidence: 0.8, why: 'Done', comeBack: '' }) });
    p = await low.org.plan(1);
    assert.deepEqual(archivedIds(p), [low.ids.d1], 'below the bar: kept');
    // A chat of an active project needs more than a one-off question.
    const proj = setup(m, { answer: (id) => ({ id, decision: 'archive', confidence: 0.9, why: 'Done', comeBack: '' }) });
    const g = proj.folders.insertAuto(1, { title: 'Org', kind: 'organisation' }); // Suslik's project folder
    proj.folders.link(proj.ids.stale, g, 0.9, 'auto');
    p = await proj.org.plan(1);
    assert.ok(!archivedIds(p).includes(proj.ids.stale) && archivedIds(p).includes(proj.ids.stale2), 'a project chat at 0.9 stays, a question at 0.9 goes');
  },

  /** What he used lately never reaches the model; an older digest of a series is archived without it. */
  async 'prefilters decide the obvious without the model' (m) {
    const { org, ids, calls } = setup(m);
    const p = await org.plan(1);
    const sent = calls.map((c) => c.text).join('\n');
    assert.ok(!sent.includes('Today plans') && !sent.includes('Inbox ·'), 'recent and series chats are not judged');
    const d1 = p.archive.find((a) => a.chatId === ids.d1);
    assert.ok(d1 && /Older Inbox; newest is 2 May/.test(d1.reason));
    assert.ok(!archivedIds(p).includes(ids.d2), 'the newest digest stays');
  },

  /** The model sees his use and rhythm, the folders and their activity, and what the chat is about. */
  async 'the judgement sees rich context' (m) {
    const { org, calls } = setup(m);
    await org.plan(1);
    const t = calls[0].text;
    assert.match(t, /"Old flight question" \[question\]/);
    assert.match(t, /he opened \d+ \w+, wrote \d+ \w+; \d+ days used in 90; rhythm/);
    assert.match(t, /started by him: yes/);
    assert.match(t, /folders: no folder/);
    assert.match(t, /first: How do I do this\?/);
    assert.match(t, /He has \d+ chats; he used \d+ in the last 7 days/);
  },

  /** A chat is judged again only when its context changed. */
  async 'judgements are cached by context' (m) {
    const { org, store, ids, calls } = setup(m);
    await org.plan(1);
    const n = calls.length;
    await org.plan(1);
    assert.equal(calls.length, n, 'nothing changed: no new call');
    store.addMessage(ids.stale, { role: 'assistant', text: 'A new answer about something else', date: T - 40 * DAY });
    await org.plan(1);
    assert.equal(calls.length, n + 1, 'its context changed: judged again');
  },

  /** The first run only previews; he approves minus the unticked ones, which become Keep visible. */
  async 'the first run previews and waits for his approval' (m) {
    const { org, store, ids } = setup(m);
    await org.run(1);
    assert.ok(!store.chatById(ids.stale).archived && !store.chatById(ids.d1).archived, 'nothing archived before his tap');
    const v = org.view(1);
    assert.ok(v.preview.count >= 2 && v.preview.items.every((i) => i.reason));
    await org.approve(1, { exclude: [ids.stale2] }); await org.settled(1);
    assert.ok(store.chatById(ids.stale).archived && store.chatById(ids.d1).archived && !store.chatById(ids.stale2).archived);
    assert.ok(org.meta(ids.stale2).keep_visible, 'unticked: Keep visible');
    assert.ok(org.view(1).reasons[ids.stale], 'Archive shows the reason');
  },

  /** Undos and unticks raise a kind's bar; approvals lower it slowly; the batch limit is 10 in week one, then follows undos. */
  async 'thresholds learn from his corrections' (m) {
    assert.ok(m.barFor(0, 5) > m.barFor(0, 0) && m.barFor(0, 0) > m.barFor(40, 0) && m.barFor(400, 0) >= m.BAR_FLOOR);
    assert.equal(m.batchLimit({ approvedAt: 1, ok: 0, undone: 0, now: 1 + 86400 }), m.FIRST_WEEK_LIMIT);
    assert.ok(m.batchLimit({ approvedAt: 1, ok: 100, undone: 0, now: 1 + 30 * 86400 }) > m.FIRST_WEEK_LIMIT);
    assert.equal(m.batchLimit({ approvedAt: 1, ok: 10, undone: 5, now: 1 + 30 * 86400 }), 0, 'many undos: previews only');
    const { org, ids } = setup(m);
    await org.run(1);
    await org.approve(1); await org.settled(1);
    const run = org.view(1).note.run;
    await org.undo(1, { run });
    const bars = org.bars(1);
    assert.ok(Object.entries(bars).some(([k, b]) => b > (m.BASE_BARS[k] ?? m.BASE_BAR)), 'the undone kind needs more now');
    assert.equal(org.db.prepare('SELECT SUM(undone) AS n FROM organiser_bars').get().n >= 1, true);
    void ids;
  },

  /** Something aimed at him brings an archived chat back with a reason; a plain bot post does not. */
  async 'something for him brings a chat back' (m) {
    const { org, store, ids, fire } = setup(m);
    await org.run(1); await org.approve(1); await org.settled(1);
    assert.ok(store.chatById(ids.stale).archived);
    fire('message', { chatId: ids.stale, role: 'assistant', text: 'Status update.' });
    await new Promise((r) => setImmediate(r));
    assert.ok(store.chatById(ids.stale).archived, 'a plain post: stays archived');
    fire('message', { chatId: ids.stale, role: 'assistant', text: 'Shall I book it?' });
    await new Promise((r) => setImmediate(r));
    assert.ok(!store.chatById(ids.stale).archived, 'a question for him: back');
    assert.ok(org.db.prepare("SELECT 1 FROM organiser_log WHERE kind = 'unarchived' AND chat_id = ? AND reason LIKE 'Back:%'").get(ids.stale));
  },

  /** He brings a chat back himself: a correction; the second time it is Keep visible. */
  async 'his unarchive is remembered' (m) {
    const { org, store, ids, bridge } = setup(m);
    await org.run(1); await org.approve(1); await org.settled(1);
    store.updateChat(ids.stale, { archived: 0 }); bridge.emitChat(store.chatById(ids.stale));
    assert.equal(org.meta(ids.stale).comebacks, 1);
    await org.archiveItems(1, [{ chatId: ids.stale, kind: 'question', reason: 'x', confidence: 1 }]);
    store.updateChat(ids.stale, { archived: 0 }); bridge.emitChat(store.chatById(ids.stale));
    assert.ok(org.meta(ids.stale).keep_visible, 'twice: Keep visible');
  },

  /** A sure pick is filed at once, logged with Undo, but only once he approved the folder rules; before that it asks. */
  async 'sure filing acts with Undo once the rules are approved' (m) {
    const { folders, org, ids } = setup(m);
    const f = folders.create(1, { title: 'Travel bits', emoji: '🧳', chatIds: [ids.fav] });
    folders.budget.take = () => true;
    folders.onFiled = (...a) => org.logFiled(...a);
    const pick = (id, confidence) => { folders.ask = async () => JSON.stringify({ chats: [{ id, ref: `f${f.id}`, confidence, why: 'A flight question' }] }); return folders.review(1, [id]); };
    await pick(ids.fresh, 0.95);
    assert.ok(!folders.isMember(ids.fresh, f.id) && folders.pendingAdds(1).length === 1, 'not approved yet: a question, nothing filed');
    org.setState(1, { approved_at: 1, rules_ok: m.RULES });
    await pick(ids.young, 0.95);
    assert.ok(folders.isMember(ids.young, f.id), 'approved and sure: filed');
    await pick(ids.other, 0.95);
    await pick(ids.pinned, 0.85);
    assert.ok(!folders.isMember(ids.pinned, f.id), 'fairly sure: asked');
    await pick(ids.d2, 0.95); // a digest is not the model's to file
    const note = org.view(1).note;
    assert.equal(note.text, 'Filed New chat in 🧳 Travel bits');
    assert.equal(note.kind, 'filed');
    await org.undo(1, { run: note.run });
    assert.ok(!folders.isMember(ids.young, f.id) && folders.isRemoved(ids.young, f.id), 'Undo takes it out, for good');
    assert.equal(org.view(1).note, null);
  },

  /**
   * Suslik never offers to archive a chat and to file it at once: a chat in the preview, or archived by Suslik, is left
   * out of the folder suggestions (and the review), and offered again once he keeps it.
   */
  async 'a chat Suslik would archive is not offered for a folder' (m) {
    const { org, folders, ids } = setup(m);
    const f = folders.create(1, { title: 'Trips', emoji: '🧳', chatIds: [ids.fav] });
    folders.suggest(1, 'add', { folderId: f.id, chatIds: [ids.stale], score: 0.9, why: 'A flight question', source: 'review' });
    folders.suggest(1, 'add', { folderId: f.id, chatIds: [ids.stale2], score: 0.9, why: 'Printing for a trip', source: 'review' });
    folders.suggest(1, 'create', { title: 'Questions', emoji: '❓', chatIds: [ids.stale, ids.fresh] });
    const offered = () => folders.suggestionsJson(1).flatMap((s) => s.chatIds);
    assert.ok(offered().includes(ids.stale) && offered().includes(ids.stale2), 'before the organiser runs: offered');
    await org.run(1);
    const preview = org.view(1).preview.items.map((i) => i.chatId);
    assert.ok(preview.includes(ids.stale) && preview.includes(ids.stale2), 'both are in the preview');
    for (const id of preview) assert.ok(!offered().includes(id), `#${id} is in the preview: not offered for a folder`);
    assert.ok(offered().includes(ids.fresh), 'the rest of a new-folder suggestion is still offered');
    assert.equal(org.view(1).today.suggests, 0, 'the card counts only what is offered');
    const c = folders.suggestionsJson(1).find((s) => s.kind === 'create');
    folders.decide(1, c.id, true);
    const made = folders.rows(1).find((x) => x.title === 'Questions');
    assert.deepEqual(folders.members(made.id), [ids.fresh], 'accepting files only the chats he was shown');
    folders.ask = async () => JSON.stringify({ chats: [{ id: ids.stale, ref: `f${f.id}`, confidence: 0.95, why: 'A flight question' }] });
    folders.budget.take = () => true;
    assert.deepEqual(await folders.review(1, [ids.stale]), [], 'the review neither suggests nor files a held chat');
    await org.approve(1, { exclude: [ids.stale2] }); await org.settled(1);
    assert.ok(!offered().includes(ids.stale), 'archived by Suslik: still not offered');
    assert.ok(offered().includes(ids.stale2), 'he kept it: offered again');
    await org.undo(1, { chatId: ids.stale });
    assert.ok(offered().includes(ids.stale), 'he undid the archive: offered again');
  },

  /** A chat he put in a folder himself is judged as one he keeps to find again: the model is told, and its bar is higher. */
  async 'a chat he filed himself is judged with that' (m) {
    const { org, folders, ids, calls } = setup(m, { answer: (id) => ({ id, decision: 'archive', confidence: 0.9, why: 'Done', comeBack: '' }) });
    // A folder Suslik made, where he put one chat himself (a folder he made himself never loses a chat to Archive).
    const f = folders.insertAuto(1, { title: 'Travel', emoji: '🧳' });
    folders.link(ids.stale, f, 0.9, 'manual');
    folders.link(ids.stale2, f, 0.9, 'auto'); // filed by Suslik: says nothing about him
    const p = await org.plan(1);
    const block = (title) => calls.map((x) => x.text).join('\n').split(/\n(?=#\d+ ")/).find((b) => b.includes(`"${title}"`)) || '';
    assert.match(block('Old flight question'), /\[reference\][\s\S]*folders: Travel \(he filed it here; /);
    assert.match(block('Printer driver help'), /\[question\][\s\S]*folders: Travel \(\d/);
    assert.ok(!archivedIds(p).includes(ids.stale), 'at 0.9 the chat he filed stays');
    assert.ok(archivedIds(p).includes(ids.stale2), 'at 0.9 the question Suslik filed goes');
  },
  /**
   * Pressing Archive answers at once: the approval is recorded (the preview gives way to "Archiving N chats…") and the
   * chats are archived after it, in the background, each leaving the list as it goes; the note with Undo comes when all
   * are done.
   */
  async 'approving answers before the archiving is done' (m) {
    const { org, store, ids, events, bridge } = setup(m);
    await org.run(1);
    const n = org.view(1).preview.count;
    let open;
    const gate = new Promise((r) => { open = r; });
    const plain = bridge.updateChat.bind(bridge);
    let calls = 0;
    bridge.updateChat = async (...a) => { if (++calls > 1) await gate; return plain(...a); }; // the first chat goes through
    const answer = await Promise.race([org.approve(1), new Promise((r) => setTimeout(() => r('still waiting'), 300))]);
    assert.notEqual(answer, 'still waiting', 'approve answers while no chat could be archived yet');
    assert.deepEqual(answer.archiving, { count: n, done: 0, archived: 0, failed: false, reason: '', text: `Archiving ${n} chats…` });
    assert.equal(answer.preview, null, 'the preview is gone at once');
    assert.equal(answer.note, null, 'no note before it is done');
    assert.ok(answer.approved, 'his approval is recorded');
    assert.ok(events.some((e) => e.t === 'organiser' && e.v.archiving?.count === n), 'the apps are told it started');
    for (let i = 0; i < 50 && calls < 2; i++) await new Promise((r) => setImmediate(r));
    const mid = org.view(1);
    assert.equal(mid.archiving.archived, 1, 'one chat archived, the rest under way');
    assert.equal(mid.note, null, 'while it runs the line says "Archiving", not a note of a part');
    open();
    await org.settled(1);
    assert.ok(store.chatById(ids.stale).archived && store.chatById(ids.d1).archived, 'archived in the background');
    const v = org.view(1);
    assert.equal(v.archiving, null, 'done: no more "Archiving"');
    assert.equal(v.note.count, n, 'the note with Undo names the run');
    const last = events.filter((e) => e.t === 'organiser').at(-1).v;
    assert.ok(!last.archiving && last.note?.count === n, 'the apps are told it is done');
  },

  /** Pressed twice (two taps, two devices, a retried request): one job, each chat archived and logged once. */
  async 'approving twice archives once' (m) {
    const { org, ids, bridge } = setup(m);
    await org.run(1);
    const n = org.view(1).preview.count;
    let open;
    const gate = new Promise((r) => { open = r; });
    const plain = bridge.updateChat.bind(bridge);
    bridge.updateChat = async (...a) => { await gate; return plain(...a); };
    await org.approve(1);
    const again = await org.approve(1, { exclude: [ids.stale] });
    assert.equal(again.archiving.count, n, 'the second press changes nothing');
    org.startJob(1); // the ticker's restart check too
    open();
    await org.settled(1);
    const rows = org.db.prepare("SELECT chat_id, COUNT(*) AS k FROM organiser_log WHERE kind = 'archived' GROUP BY chat_id").all();
    assert.equal(rows.length, n);
    assert.ok(rows.every((r) => r.k === 1), 'each chat logged once');
    assert.equal(org.db.prepare("SELECT COUNT(DISTINCT run) AS r FROM organiser_log WHERE kind = 'archived'").get().r, 1, 'one run');
    assert.equal((await org.approve(1)).archiving, null, 'pressed after it is done: nothing starts');
  },

  /** A failure half way stops with what was archived and why, never "done"; Try again archives the rest in the same run. */
  async 'a failure half way is told as it is' (m) {
    const { org, store, bridge } = setup(m);
    await org.run(1);
    const items = org.view(1).preview.items;
    const n = items.length;
    assert.ok(n >= 3);
    const plain = bridge.updateChat.bind(bridge);
    let calls = 0;
    bridge.updateChat = async (...a) => { if (++calls === 3) throw new Error('OpenClaw did not answer'); return plain(...a); };
    await org.approve(1);
    await org.settled(1);
    let v = org.view(1);
    assert.deepEqual(v.archiving, { count: n, done: 2, archived: 2, failed: true, reason: 'OpenClaw did not answer', text: `Archived 2 of ${n} chats: OpenClaw did not answer` });
    assert.equal(v.note.count, 2, 'the note counts only what was archived, with Undo');
    assert.equal(items.filter((i) => store.chatById(i.chatId).archived).length, 2, 'the rest are still in his list');
    const run = v.note.run;
    await org.approve(1); await org.settled(1);
    v = org.view(1);
    assert.equal(v.archiving, null);
    assert.equal(v.note.count, n, 'Try again: the rest archived');
    assert.equal(v.note.run, run, 'in the same run, so one Undo takes it all back');
    assert.ok(items.every((i) => store.chatById(i.chatId).archived));
  },

  /** A restart half way: the saved job carries on with the chats still to archive (the ticker starts it again). */
  async 'a restart carries on the archiving' (m) {
    const { org, store, bridge } = setup(m);
    await org.run(1);
    const items = org.view(1).preview.items;
    const plain = bridge.updateChat.bind(bridge);
    let calls = 0;
    bridge.updateChat = async (...a) => { if (++calls === 2) { org.archiving.delete(1); throw new Error('stopped'); } return plain(...a); };
    // As if the process stopped after the first chat: the job is saved with the rest still to do, and no error.
    await org.approve(1); await org.settled(1);
    org.setJob(1, { ...org.job(1), error: '' });
    bridge.updateChat = plain;
    org.start({ firstDelayMs: 0, everyMs: 3600_000 });
    await new Promise((r) => setTimeout(r, 20));
    await org.settled(1);
    org.stop();
    assert.ok(items.every((i) => store.chatById(i.chatId).archived), 'every approved chat archived after the restart');
    assert.equal(org.view(1).archiving, null);
  },
};

// ------------------------------------------------------------------ the smart levels (Normal, Aggressive, Tidy)

/**
 * A store for the levels: a diary chat he writes in every day (so his active days are every day), and chats built from
 * a message spec: [role, days ago, text]. `opened` days ago (chat_views), `read` = all read (default) or not.
 */
export function setupLevels (m, { loops = null, people = [], events = {}, capState = null } = {}) {
  const s = setup(m, { loops });
  const { store, org } = s;
  store.db.prepare('UPDATE chats SET archived = 1 WHERE user_id = 1').run(); // the base chats stay out of the way
  const mk = (title, msgs, { created = 90, opened = [], read = true, muted = false, origin = 'app', viaTelegram = false } = {}) => {
    const c = store.createChat({ sessionKey: `agent:main:l:${title}`, title, userId: 1, at: T - created * DAY, origin });
    for (const [role, ago, text = role === 'user' ? 'Thanks, noted.' : 'Here it is.'] of msgs) {
      store.addMessage(c.id, { role, text, date: T - ago * DAY, clientId: role === 'user' && !viaTelegram ? `c-${title}-${ago}-${Math.random()}` : undefined });
    }
    const last = store.db.prepare('SELECT MAX(id) AS id FROM messages WHERE chat_id = ?').get(c.id).id || 0;
    store.updateChat(c.id, { last_read_id: read ? last : 0, named_at: 1, muted: muted ? 1 : 0 });
    for (const d of opened) store.db.prepare('INSERT INTO chat_views (chat_id, at) VALUES (?, ?)').run(c.id, T - d * DAY);
    return c.id;
  };
  const diary = [];
  for (let d = 60; d >= 0; d--) diary.push(['user', d, 'Day note'], ['assistant', d - 0.001, 'Saved.']);
  s.ids.diary = mk('Diary', diary, { created: 61 });
  org.people = async () => people;
  org.events = async (pid) => events[pid] || [];
  if (capState) {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'org-cap-'));
    fs.writeFileSync(path.join(dir, 'state.json'), JSON.stringify(capState));
    fs.writeFileSync(path.join(dir, 'owner-cap.json'), JSON.stringify({ cap: 0.3 }));
    org.capFile = path.join(dir, 'owner-cap.json');
  }
  return { ...s, mk };
}

/** A conversation he keeps up every `every` days for `n` times, the last `quiet` days ago. */
const talk = (every, n, quiet) => Array.from({ length: n }, (_, i) => quiet + (n - 1 - i) * every).flatMap((ago) => [['user', ago, 'Let us go on with this.'], ['assistant', ago - 0.001, 'Sure, done.']]);
const planIds = async (org, level, opts = {}) => (await org.plan(1, { level, ...opts })).archive.map((a) => a.chatId);

Object.assign(guards, {
  /**
   * Open loops are never archived at Gentle and Normal, whatever the clock says: the bot waits for his answer (the model's
   * call, or a question mark when it cannot be asked), his promise, his own last word, an open card or send card, an
   * Inbox item, an unread reply for him.
   */
  async 'open-loop chats are never archived' (m) {
    for (const level of ['gentle', 'normal']) {
      const L = setupLevels(m, { loops: (id, ids) => ({ id, waits: id === ids.waits || id === ids.asks, promise: id === ids.promise }),
        answer: null });
      const { mk, org, store, ids } = L;
      const old = [['user', 40, 'Can you look into this?'], ['assistant', 40, 'Here is what I found.']];
      ids.waits = mk('Bot waits', [...old, ['assistant', 39, 'Send me the signed form and I will file it.']]);
      ids.asks = mk('Bot asks', [...old, ['assistant', 39, 'Which of the two dates works for you?']]);
      ids.promise = mk('He promised', [['user', 40, 'I will send the numbers on Monday.'], ['assistant', 40, 'Noted.']]);
      ids.courtesy = mk('Courtesy', [...old, ['assistant', 39, 'Anything else I can help with?']]);
      ids.hisLast = mk('His last word', [...old, ['user', 39, 'One more thing about it']]);
      ids.card = mk('Open card', old);
      ids.send = mk('Send card', [...old, ['user', 38, 'ok'], ['assistant', 38, 'Done.']]);
      ids.inbox = mk('Inbox item', old);
      ids.unread = mk('Unread reply', old, { read: false });
      ids.plain = mk('Plain old', old);
      const lastMsg = (id) => store.db.prepare('SELECT MAX(id) AS id FROM messages WHERE chat_id = ?').get(id).id;
      store.db.prepare("INSERT INTO cards (id, chat_id, user_id, message_id, spec, state, created_at) VALUES ('k1', ?, 1, ?, ?, 'open', ?)").run(ids.card, lastMsg(ids.card), JSON.stringify({ kind: 'buttons', title: 'Pick', options: [{ id: 'a', label: 'A' }] }), T - 40 * DAY);
      store.db.prepare("INSERT INTO cards (id, chat_id, user_id, message_id, spec, state, created_at) VALUES ('k2', ?, 1, 1, ?, 'open', ?)").run(ids.send, JSON.stringify({ kind: 'buttons', title: 'Send it?', options: [{ id: 'send', label: 'Send' }] }), T - 41 * DAY);
      store.db.exec("CREATE TABLE IF NOT EXISTS inbox (id TEXT PRIMARY KEY, user_id INTEGER, title TEXT, body TEXT DEFAULT '', kind TEXT DEFAULT 'info', priority TEXT DEFAULT 'normal', target TEXT, actions TEXT DEFAULT '[]', dedupe_key TEXT, created_at INTEGER, expires_at INTEGER, read_at INTEGER, dismissed_at INTEGER, chat_id INTEGER, card TEXT)");
      store.db.prepare("INSERT INTO inbox (id, user_id, title, created_at, chat_id) VALUES ('i1', 1, 'Follow up', ?, ?)").run(T - 30 * DAY, ids.inbox);
      store.db.prepare("INSERT INTO inbox (id, user_id, title, created_at, chat_id, dismissed_at) VALUES ('i2', 1, 'Done', ?, ?, ?)").run(T - 30 * DAY, ids.plain, T - 20 * DAY);
      org.ask = (() => { const base = org.ask; return async (sys, text, schema, opts) => (opts?.purpose === 'archive' ? JSON.stringify({ chats: [...text.matchAll(/^#(\d+) /gm)].map((x) => ({ id: Number(x[1]), decision: 'archive', confidence: 1, why: 'Dormant', comeBack: '' })) }) : base(sys, text, schema, opts)); })();
      const got = await planIds(org, level);
      for (const k of ['waits', 'asks', 'promise', 'hisLast', 'card', 'send', 'inbox', 'unread']) assert.ok(!got.includes(ids[k]), `${level}: ${k} is an open loop, never archived`);
      assert.ok(got.includes(ids.plain) && got.includes(ids.courtesy), `${level}: the closed chats go (a courtesy question is not a loop)`);
      // The model cannot be asked (the memory share is used up): a question mark keeps the chat.
      org.loopBudget.take = () => false;
      for (const id of [ids.waits, ids.asks, ids.courtesy]) org.setMeta(id, { loop_msg: 0 });
      const rule = await planIds(org, level);
      assert.ok(!rule.includes(ids.asks) && !rule.includes(ids.courtesy), `${level}: without the model a question keeps the chat`);
      assert.ok(!rule.includes(ids.promise) && !rule.includes(ids.hisLast), `${level}: answers already given still hold`);
    }
  },

  /** Marked unread, in a folder he made himself, the newest of a dated series: never archived at Gentle and Normal. */
  async 'his own markers are never archived' (m) {
    const { mk, org, store, folders } = setupLevels(m);
    const old = [['user', 40, 'Question'], ['assistant', 40, 'Answer']];
    const unread = mk('Marked', old);
    store.db.prepare('UPDATE chats SET marked_unread = 1 WHERE id = ?').run(unread);
    const filed = mk('In his folder', old);
    folders.create(1, { title: 'Mine', chatIds: [filed] });
    const older = mk('Digest · 1 May', [['assistant', 40, 'Digest']], { created: 41 });
    const newest = mk('Digest · 2 May', [['assistant', 30, 'Digest']], { created: 31 });
    for (const level of ['gentle', 'normal']) {
      const got = await planIds(org, level);
      for (const id of [unread, filed, newest]) assert.ok(!got.includes(id), `${level}: never archived`);
      assert.ok(got.includes(older), `${level}: the older digest goes`);
    }
  },

  /** A conversation goes by its own rhythm: a monthly chat quiet 3 weeks stays; a daily or weekly one gone quiet goes. */
  async 'a chat goes by its own rhythm' (m) {
    const { mk, org } = setupLevels(m);
    const monthly = mk('Monthly', talk(25, 4, 23), { created: 120 });
    const daily = mk('Daily', talk(1, 10, 22), { created: 40 });
    const recent = mk('Daily, quiet 5 days', talk(1, 10, 5), { created: 30 });
    const weekly = mk('Weekly', talk(7, 6, 29), { created: 80 });
    const p = await org.plan(1, { level: 'normal' });
    const got = p.archive.map((a) => a.chatId);
    assert.ok(!got.includes(monthly) && !got.includes(recent), 'normal for their rhythm');
    assert.ok(got.includes(daily) && got.includes(weekly), 'fading');
    assert.equal(p.archive.find((a) => a.chatId === daily).reason, 'Quiet 3 weeks; you usually talk daily');
    assert.equal(p.archive.find((a) => a.chatId === weekly).reason, 'Quiet 4 weeks; you usually talk weekly');
  },

  /** Feeds and muted chats go after a week unopened at Normal, never while he reads them. */
  async 'feeds go fast unless he reads them' (m) {
    const { mk, org } = setupLevels(m);
    const posts = [['assistant', 20, 'Morning report'], ['assistant', 9, 'Morning report'], ['assistant', 1, 'Morning report']];
    const feed = mk('Report feed', posts, { opened: [8], read: false });
    const read = mk('Read feed', posts, { opened: [8, 10, 12], read: false });
    const muted = mk('Muted', talk(2, 5, 8), { muted: true, opened: [8] });
    // Read in Telegram: he answered one of 11 posts there.
    const tgPosts = (reply) => [50, 46, 42, 38, 34, 30, 24, 15, 10, 5, 1].flatMap((d) => (d === 24 ? [['assistant', d, 'Report'], ['user', reply, 'ok']] : [['assistant', d, 'Report']]));
    const tg = mk('Telegram feed', tgPosts(23), { origin: 'telegram', viaTelegram: true, read: false });
    const p = await org.plan(1, { level: 'normal' });
    const got = p.archive.map((a) => a.chatId);
    assert.ok(got.includes(feed) && got.includes(muted), 'unopened 8 days: gone');
    assert.ok(!got.includes(read), 'a feed he opens often stays');
    assert.equal(p.archive.find((a) => a.chatId === feed).reason, "Posts only; you haven't opened it in 8 days");
    const t = p.archive.find((a) => a.chatId === tg);
    assert.ok(t && t.reason === 'No reply from you in 3 weeks', 'a Telegram feed is told by his replies, never by "opened"');
    const e = m.engagement([{ role: 'assistant', date: T - 10 * DAY }, { role: 'user', date: T - 8 * DAY }, { role: 'assistant', date: T - 5 * DAY }, { role: 'assistant', date: T - 5 * DAY + 5 }]);
    assert.deepEqual([e.posts, e.replied, e.writes], [2, 1, 1], 'a post days after his message is a post; a second bubble is not');
    const tgFresh = mk('Telegram fresh', tgPosts(20), { origin: 'telegram', viaTelegram: true, read: false });
    assert.ok(!(await planIds(org, 'normal')).includes(tgFresh), 'a Telegram feed he replied to 20 days ago stays (3× clock)');
  },

  /** The clocks count the days he used Suslik at all: ten days away from the app do not empty his list. */
  async 'clocks count his active days' (m) {
    const { mk, org, store, ids } = setupLevels(m);
    store.db.prepare('DELETE FROM messages WHERE chat_id = ? AND date > ?').run(ids.diary, T - 11 * DAY); // away for 10 days
    const feed = mk('Report feed', [['assistant', 12, 'Report'], ['assistant', 1, 'Report']], { opened: [12], read: false });
    assert.ok(!(await planIds(org, 'normal')).includes(feed), '12 calendar days, 1 active day: stays at Normal');
    store.addMessage(ids.diary, { role: 'user', text: 'Back', date: T - 0.5 * DAY });
    for (let d = 2; d <= 9; d++) store.addMessage(ids.diary, { role: 'user', text: 'Day', date: T - d * DAY });
    assert.ok((await planIds(org, 'normal')).includes(feed), 'once he is back for a week: it goes');
  },

  /** The people who matter keep a chat; so does a calendar event with someone in it in the next 14 days. */
  async 'people and what is coming up keep a chat' (m) {
    const in10 = new Date((T + 10 * DAY) * 1000).toISOString();
    const in20 = new Date((T + 20 * DAY) * 1000).toISOString();
    const people = [{ id: 'p_close', name: 'Ada Kestrel', rank: 0.9 }, { id: 'p_soon', name: 'Bo Tamsin', rank: 0.2 }, { id: 'p_later', name: 'Cy Orrin', rank: 0.2 }, { id: 'p_one', name: 'Mark', rank: 0.99 }];
    const { mk, org } = setupLevels(m, { people, events: { p_soon: [{ start: in10 }], p_later: [{ start: in20 }] } });
    const q = (who) => [['user', 40, `Notes for ${who}`], ['assistant', 40, 'Here they are.']];
    const close = mk('Chat A', q('Ada Kestrel'));
    const soon = mk('Chat B', q('Bo Tamsin'));
    const later = mk('Chat C', q('Cy Orrin'));
    const word = mk('Chat D', q('mark the date'));
    const got = await planIds(org, 'normal');
    assert.ok(!got.includes(close), 'someone close: kept');
    assert.ok(!got.includes(soon), 'an event with someone in it in 10 days: kept');
    assert.ok(got.includes(later), 'an event in 20 days does not hold it');
    assert.ok(got.includes(word), 'a one-word name never matches a common word');
    const { mk: mk2, org: org2 } = setupLevels(m, { people: Array.from({ length: 30 }, (_, i) => ({ id: `p${i}`, name: `Person Number${i}`, rank: 0.1 })) });
    const many = Array.from({ length: 30 }, (_, i) => mk2(`Chat ${i}`, q(`Person Number${i}`)));
    const p = await org2.plan(1, { level: 'normal' });
    assert.ok(p.counts.upcomingUnchecked >= 30 - m.EVENT_LOOKUPS && p.archive.length <= m.EVENT_LOOKUPS, 'past the cap a chat stays this run');
    void many;
  },

  /** Reference chats (he comes back after long gaps, or wrote at length) are never in an unattended run. */
  async 'reference chats stay unless he tidies' (m) {
    const { mk, org } = setupLevels(m);
    const ref = mk('Reference', [['user', 200, 'x'.repeat(600)], ['assistant', 200, 'Saved.'], ['user', 100, 'And this'], ['assistant', 100, 'Ok']], { created: 201 });
    assert.ok(!(await planIds(org, 'normal')).includes(ref), 'not in an unattended run');
    const p = await org.plan(1, { level: 'normal', manual: true });
    const it = p.archive.find((a) => a.chatId === ref);
    assert.ok(it && it.reference, 'a manual Tidy may offer it, marked reference');
    assert.equal(p.archive[0].chatId, ref, 'riskiest first');
  },

  /** A chat he kept (unticked, undid, brought back) is never archived again for that reason, nor by an unattended run. */
  async 'a kept reason never comes back' (m) {
    const { mk, org, store, bridge } = setupLevels(m);
    const a = mk('One-off A', [['user', 80, 'Question'], ['assistant', 80, 'Answer']]);
    const b = mk('One-off B', [['user', 80, 'Question'], ['assistant', 80, 'Answer']]);
    const c = mk('One-off C', [['user', 80, 'Question'], ['assistant', 80, 'Answer']]);
    org.setLevel(1, 'normal');
    let v = await org.tidy(1);
    assert.ok(v.preview.manual && v.preview.title === `Archive ${v.preview.count} chats?`);
    await org.approve(1, { exclude: [a] }); await org.settled(1);
    assert.deepEqual(org.keptCodes(a), ['oneOff'], 'unticked: the reason is remembered');
    assert.ok(!org.meta(a).keep_visible, 'not made Keep visible: only that reason is off');
    store.updateChat(b, { archived: 0 }); bridge.emitChat(store.chatById(b)); // he brought it back himself
    assert.deepEqual(org.keptCodes(b), ['oneOff']);
    await org.undo(1, { chatId: c });
    assert.deepEqual(org.keptCodes(c), ['oneOff'], 'undone: remembered too');
    for (const id of [a, b, c]) assert.ok(!(await planIds(org, 'normal')).includes(id), 'never in an unattended run again');
    for (const id of [a, b, c]) assert.ok(!(await planIds(org, 'normal', { manual: true })).includes(id), 'not even in a Tidy for the same reason');
    const d = mk('One-off D', [['user', 80, 'Question'], ['assistant', 80, 'Answer']]);
    org.rejectReason(d, 'faded'); // kept once for another reason
    assert.ok(!(await planIds(org, 'normal')).includes(d), 'a Keep is a promise: no unattended run takes it, whatever the reason');
    assert.ok((await planIds(org, 'normal', { manual: true })).includes(d), 'a Tidy he asks for may offer it for a new reason');
    const row = org.db.prepare("SELECT undone FROM organiser_bars WHERE user_id = 1 AND kind = 'oneOff'").get();
    assert.ok(row && row.undone >= 3, 'each counted against the kind');
  },

  /** The open-loop check asks the cheap model only while the memory share allows, once per last message. */
  async 'the model is asked only within the memory share' (m) {
    const old = [['user', 40, 'Can you look into this?'], ['assistant', 40, 'Done; anything else?']];
    const used = setupLevels(m, { capState: { window: T + 3 * DAY, share: 0.3, total: 0.5, paused_until: T + 3 * DAY } });
    used.mk('Chat A', old);
    await used.org.plan(1, { level: 'normal' });
    assert.equal(used.loopCalls.length, 0, 'share used up: no call; the rule decides');
    const free = setupLevels(m, { capState: { window: T + 3 * DAY, share: 0.1, total: 0.5 } });
    free.mk('Chat A', old);
    await free.org.plan(1, { level: 'normal' });
    assert.equal(free.loopCalls.length, 1, 'share left: one call');
    assert.match(free.loopCalls[0].system, /waits/);
    await free.org.plan(1, { level: 'normal' });
    assert.equal(free.loopCalls.length, 1, 'same last message: answered from the cache');
    const stop = setupLevels(m, { capState: { window: T + 3 * DAY, share: 0.1, total: 0.96 } });
    stop.mk('Chat A', old);
    await stop.org.plan(1, { level: 'normal' });
    assert.equal(stop.loopCalls.length, 0, 'the week at its hard stop: no call');
  },

  /** A raised level previews first and waits for his tap; approving it lets the daily runs archive at that level. */
  async 'a raised level previews first' (m) {
    const { mk, org, store } = setupLevels(m);
    org.setState(1, { approved_at: T - 30 * DAY, last_run_at: 0, rules_ok: m.RULES });
    const one = mk('One-off', [['user', 20, 'Question'], ['assistant', 20, 'Answer']]);
    org.setLevel(1, 'aggressive');
    const r = await org.run(1, { force: true });
    assert.ok(r.preview, 'a preview');
    assert.ok(!store.chatById(one).archived, 'nothing archived before his tap');
    assert.ok(org.view(1).preview.items.some((i) => i.chatId === one && i.code === 'unused'));
    await org.approve(1); await org.settled(1);
    assert.equal(org.state(1).level_ok, 'aggressive');
    const two = mk('One-off 2', [['user', 20, 'Question'], ['assistant', 20, 'Answer']]);
    await org.run(1, { force: true });
    assert.ok(store.chatById(two).archived, 'approved: the daily run archives at Aggressive');
  },

  /** Tidy previews; Undo puts back the Tidy's own run, also while it is still archiving, and nothing else. */
  async 'tidy undo puts back its own run' (m) {
    const { mk, org, store, bridge } = setupLevels(m);
    org.setLevel(1, 'aggressive');
    const ids = Array.from({ length: 4 }, (_, i) => mk(`One-off ${i}`, [['user', 20, 'Question'], ['assistant', 20, 'Answer']]));
    const other = mk('Daily-run chat', [['user', 20, 'Question'], ['assistant', 20, 'Answer']]);
    await org.archiveItems(1, [{ chatId: other, kind: 'oneOff', code: 'oneOff', reason: 'x', confidence: 1 }]); // another run
    const v = await org.tidy(1);
    assert.equal(v.preview.count, 4);
    let open;
    const gate = new Promise((r) => { open = r; });
    const plain = bridge.updateChat.bind(bridge);
    let n = 0;
    bridge.updateChat = async (...a) => { if (a[1].archived && ++n === 2) await gate; return plain(...a); };
    await org.approve(1);
    for (let i = 0; i < 50 && n < 2; i++) await new Promise((r) => setImmediate(r));
    const undo = org.undo(1, { job: true }); // pressed while the second chat is being archived
    open();
    await undo; await org.settled(1);
    assert.ok(ids.every((id) => !store.chatById(id).archived), 'every chat of the Tidy is back, the one in flight too');
    assert.ok(store.chatById(other).archived, 'another run is not touched');
    assert.equal(org.view(1).archiving, null);
    // After a finished Tidy: Undo takes back that run.
    const w = await org.tidy(1);
    assert.equal(w.preview, null, 'what he took back is not offered again for that reason');
  },

  /** Every archive says why in one plain line (at most 60 characters, no raw dates). */
  async 'every archive has a plain reason' (m) {
    const { mk, org } = setupLevels(m);
    mk('Daily', talk(1, 10, 5), { created: 30 });
    mk('Feed', [['assistant', 9, 'Report']], { opened: [9] });
    mk('One-off', [['user', 70, 'Question'], ['assistant', 70, 'Answer']]);
    mk('No rhythm', [['user', 50, 'a'], ['assistant', 50, 'b'], ['user', 49, 'c'], ['assistant', 49, 'd'], ['user', 48, 'e']].concat([['assistant', 47.9, 'f']]));
    const normal = await org.plan(1, { level: 'normal' });
    const aggressive = await org.plan(1, { level: 'aggressive' });
    assert.ok(normal.archive.length >= 3 && aggressive.archive.length >= 3);
    for (const a of [...normal.archive, ...aggressive.archive]) {
      assert.ok(a.reason && a.reason.length <= 60, `short: ${a.reason}`);
      assert.doesNotMatch(a.reason, /\d{4}-\d{2}|\d+\/\d+/, 'no raw dates');
      assert.ok(a.code, 'with its code');
    }
  },

  /** "Tidy chats now" answers at once: he waits on the screen, so it never waits for a model; cached answers count. */
  async 'tidy answers at once without a model call' (m) {
    for (const level of ['gentle', 'aggressive']) {
      const { org, mk, ids } = setupLevels(m);
      mk('One-off', [['user', 20, 'Question'], ['assistant', 20, 'Answer']]);
      mk('Ten days ago', [['user', 10, 'Question'], ['assistant', 10, 'Answer']]);
      org.setLevel(1, level);
      let asked = 0;
      const base = org.ask;
      org.ask = async (...a) => { asked++; await new Promise(() => {}); return base(...a); }; // a model that never answers
      const v = await Promise.race([org.tidy(1), new Promise((r) => setTimeout(() => r('still waiting'), 500))]);
      assert.notEqual(v, 'still waiting', `${level}: the Tidy answers without waiting for the model`);
      assert.equal(asked, 0, `${level}: no model call while he waits`);
      void ids;
    }
    // Gentle with a cached judgement: the cached answer is used.
    const { org, store, ids } = setup(m);
    await org.plan(1, { level: 'gentle' }); // the daily run judged and cached
    org.ask = async () => { throw new Error('no call expected'); };
    const v = await org.tidy(1);
    assert.ok(v.preview && v.preview.items.some((i) => i.chatId === ids.stale), 'the cached judgement still archives');
    void store;
  },
});

// ------------------------------------------------------------------ Aggressive keeps only what he uses; new rules

const QA = (ago) => [['user', ago, 'Question'], ['assistant', ago, 'Answer']];
const inboxTable = (store) => store.db.exec("CREATE TABLE IF NOT EXISTS inbox (id TEXT PRIMARY KEY, user_id INTEGER, title TEXT, created_at INTEGER, expires_at INTEGER, dismissed_at INTEGER, chat_id INTEGER)");
const button = (id) => JSON.stringify({ kind: 'buttons', title: 'Pick', options: [{ id, label: 'A' }] });
const card = (store, id, chatId, spec, ago, messageId) => store.db.prepare("INSERT INTO cards (id, chat_id, user_id, message_id, spec, state, created_at) VALUES (?, ?, 1, ?, ?, 'open', ?)").run(id, chatId, messageId, spec, T - ago * DAY);
const lastId = (store, id) => store.db.prepare('SELECT MAX(id) AS id FROM messages WHERE chat_id = ?').get(id).id;

/** Aggressive, approved long ago under the old rules, with folders from before the folder rules: [his, auto x n]. */
async function oldUser (m, { level = 'aggressive', autos = 10 } = {}) {
  const L = setupLevels(m);
  const { org, folders, mk, store } = L;
  folders.budget.take = () => true;
  org.setState(1, { approved_at: T - 30 * DAY, last_run_at: 0, level, level_ok: level });
  const his = folders.create(1, { title: 'His own', emoji: '🎈' }).id;
  const auto = Array.from({ length: autos }, (_, i) => folders.insertAuto(1, { title: `Topic ${String.fromCharCode(65 + i)}`, emoji: '📁', kind: 'area' }));
  const old = mk('Old one', QA(20)); const used = mk('Used one', QA(2)); const hand = mk('Filed by hand', QA(20));
  folders.link(old, auto[0], 0.7, 'auto'); folders.link(old, auto[1], 0.8, 'auto'); folders.link(old, his, 0.9, 'manual');
  folders.link(used, auto[1], 0.7, 'auto'); folders.link(used, auto[9] || auto[2], 0.65, 'auto');
  folders.addChat(1, auto[2], hand); folders.addChat(1, auto[3], hand); folders.link(hand, auto[0], 0.95, 'auto');
  const seen = [];
  folders.ask = async (system, text, schema, opts) => {
    seen.push({ text, opts });
    if (opts.purpose === 'tidy') return JSON.stringify({ folders: [{ keep: `f${auto[0]}`, merge: auto.slice(7).map((i) => `f${i}`), title: 'Broad topic', emoji: '🗂️', description: 'All of it' }, ...auto.slice(1, 7).map((i) => ({ keep: `f${i}`, merge: [], title: '', emoji: '', description: '' }))] });
    if (opts.purpose === 'pick') return JSON.stringify({ chats: [{ id: old, ref: `f${auto[1]}`, confidence: 0.9, why: 'x' }, { id: used, ref: `f${auto[0]}`, confidence: 0.6, why: 'x' }] });
    return '{"chats":[]}';
  };
  const dump = () => JSON.stringify(['SELECT id, title, emoji, description, deleted FROM folders ORDER BY id', 'SELECT chat_id, folder_id, source, removed, score FROM chat_folders ORDER BY 1, 2', 'SELECT id, status FROM folder_suggestions ORDER BY id', 'SELECT id, archived FROM chats ORDER BY id'].map((q) => store.db.prepare(q).all()));
  return { ...L, his, auto, old, used, hand, seen, dump };
}

Object.assign(guards, {
  /** Aggressive: a week without use is enough; a folder, a person, length or a favourite message does not hold a chat. */
  async 'aggressive keeps only what he used this week' (m) {
    const { mk, org, folders, store } = setupLevels(m, { people: [{ id: 'p', name: 'Ada Kestrel', rank: 1 }] });
    const wrote = mk('Wrote', QA(6));
    const opened = mk('Opened', QA(40), { opened: [3] });
    const made = mk('Just made', [['assistant', 5, 'Hello']], { created: 5, read: false });
    const gone = {
      plain: mk('Plain', QA(8)),
      filed: mk('In his folder', QA(20)),
      person: mk('Person', [['user', 20, 'Notes for Ada Kestrel'], ['assistant', 20, 'Here.']]),
      reference: mk('Reference', [['user', 200, 'x'.repeat(600)], ['assistant', 200, 'Saved.'], ['user', 60, 'And'], ['assistant', 60, 'Ok']], { created: 201 }),
      favourite: mk('Favourite', QA(20)),
      daily: mk('Feed', [['assistant', 20, 'Report'], ['assistant', 1, 'Report']], { opened: [9], read: false }),
    };
    folders.create(1, { title: 'Mine', chatIds: [gone.filed] });
    store.db.prepare('UPDATE messages SET favourite_at = 1 WHERE chat_id = ?').run(gone.favourite);
    const p = await org.plan(1, { level: 'aggressive' });
    const got = p.archive.map((a) => a.chatId);
    for (const [k, id] of Object.entries(gone)) assert.ok(got.includes(id), `${k}: not used this week, goes`);
    assert.ok(![wrote, opened, made].some((id) => got.includes(id)), 'written in, opened or made this week: stay');
    assert.equal(p.archive.find((a) => a.chatId === gone.filed).reason, 'Not used in 3 weeks');
    // Ten days away from Suslik: the list is as he left it.
    store.db.prepare("DELETE FROM messages WHERE role = 'user' AND date > ?").run(T - 10 * DAY);
    store.db.prepare('DELETE FROM chat_views WHERE at > ?').run(T - 10 * DAY);
    const before = mk('Before he left', QA(12));
    assert.ok(!(await planIds(org, 'aggressive')).includes(before), 'counted back from the last day he used Suslik');
  },

  /** Aggressive still keeps his own marks and what he kept: pinned, main chat, draft, running work, Keep, marked unread. */
  async 'aggressive keeps what he marked' (m) {
    const { mk, org, store } = setupLevels(m);
    const k = Object.fromEntries(['pinned', 'draft', 'work', 'keep', 'kept', 'unread'].map((n) => [n, mk(n, QA(30))]));
    store.db.prepare('UPDATE chats SET pin_rank = 1 WHERE id = ?').run(k.pinned);
    store.db.prepare("INSERT INTO drafts (user_id, chat_id, body, updated_at) VALUES (1, ?, '{\"text\":\"hi\"}', 1)").run(k.draft);
    const cols = store.db.prepare('PRAGMA table_info(background_work)').all().filter((c) => c.notnull && c.dflt_value === null && !['chat_id', 'status'].includes(c.name) && !c.pk);
    store.db.prepare(`INSERT INTO background_work (chat_id, status${cols.map((c) => `, ${c.name}`).join('')}) VALUES (?, 'running'${cols.map((c) => (/INT/i.test(c.type) ? ', 1' : ", 'x'")).join('')})`).run(k.work);
    org.setMeta(k.keep, { keep_visible: 1 });
    org.rejectReason(k.kept, 'faded');
    store.db.prepare('UPDATE chats SET marked_unread = 1 WHERE id = ?').run(k.unread);
    for (const manual of [false, true]) {
      const got = await planIds(org, 'aggressive', { manual });
      for (const [n, id] of Object.entries(k)) assert.ok(!got.includes(id), `${n}: stays`);
    }
  },

  /** Aggressive: an Inbox item, an open card or a question holds a chat for two weeks, no longer. */
  async 'what waits for him holds a chat two weeks' (m) {
    const { mk, org, store, ids } = setupLevels(m, { loops: (id, ids) => ({ id, waits: [ids.asks, ids.asksOld].includes(id), promise: true }) });
    inboxTable(store);
    const holds = {}; const not = {};
    for (const [set, ago] of [[holds, 10], [not, 16]]) {
      set.inbox = mk(`Inbox ${ago}`, QA(30)); store.db.prepare('INSERT INTO inbox (id, user_id, title, created_at, chat_id) VALUES (?, 1, ?, ?, ?)').run(`i${ago}`, 'x', T - ago * DAY, set.inbox);
      set.card = mk(`Card ${ago}`, QA(30)); card(store, `c${ago}`, set.card, button('a'), ago, lastId(store, set.card));
      set.send = mk(`Send ${ago}`, [...QA(31), ['user', 30, 'ok']]); card(store, `s${ago}`, set.send, button('send'), ago, 1);
    }
    holds.asks = ids.asks = mk('Asks', [['user', 11, 'Book it'], ['assistant', 10, 'Which date works for you?']]);
    not.asksOld = ids.asksOld = mk('Asked long ago', [['user', 17, 'Book it'], ['assistant', 16, 'Which date works for you?']]);
    not.statement = mk('Says', [['user', 11, 'Book it'], ['assistant', 10, 'Booked.']]);
    const got = await planIds(org, 'aggressive');
    for (const [n, id] of Object.entries(holds)) assert.ok(!got.includes(id), `${n}, 10 days old: holds it`);
    for (const [n, id] of Object.entries(not)) assert.ok(got.includes(id), `${n}: does not hold it`);
    org.loopBudget.take = () => false;
    org.setMeta(ids.asks, { loop_msg: 0 });
    assert.ok(!(await planIds(org, 'aggressive')).includes(ids.asks), 'no model: a question mark holds it');
  },

  /** A new message brings back a chat archived for a week without use; a feed's post does not, nor an old message changed. */
  async 'a new message brings an unused chat back' (m) {
    const { mk, org, store, fire } = setupLevels(m);
    const talkId = mk('Talk', [...QA(20), ['user', 19, 'And this'], ['assistant', 19, 'Ok'], ['user', 18, 'Good']]);
    const feed = mk('Feed', [['assistant', 20, 'Report']], { opened: [15] });
    org.setState(1, { level: 'aggressive' });
    await org.archiveItems(1, (await org.plan(1)).archive);
    assert.ok(store.chatById(talkId).archived && store.chatById(feed).archived);
    const back = async (m2) => { fire('message', { role: 'assistant', text: 'News.', streaming: false, ...m2 }); await new Promise((r) => setImmediate(r)); return !store.chatById(m2.chatId).archived; };
    assert.ok(!(await back({ chatId: talkId, date: T - 19 * DAY })), 'an old message edited: stays');
    assert.ok(!(await back({ chatId: feed, date: T + 5 })), 'a post in a feed: stays');
    assert.ok(await back({ chatId: talkId, date: T + 5 }), 'a new message: back');
    store.addMessage(talkId, { role: 'assistant', text: 'News.', date: T + 5 });
    assert.ok(!(await planIds(org, 'aggressive')).includes(talkId), 'and it stays a week');
  },

  /** New rules, existing user: one preview of chats and folders, nothing changed before his tap, one Undo for it all. */
  async 'new rules wait for one approval and one Undo' (m) {
    const { org, folders, store, his, auto, old, used, hand, dump } = await oldUser(m);
    for (let i = 0; i < 2; i++) folders.record(1, 'add', { folderId: auto[i + 3], chatIds: [[old, used][i]], why: `x${i}` });
    const before = dump();
    assert.ok((await org.run(1)).preview);
    assert.equal(dump(), before, 'the preview changes nothing');
    const p = org.view(1).preview;
    assert.ok(p.items.some((i) => i.chatId === old) && !p.items.some((i) => i.chatId === used));
    assert.deepEqual([p.folders.before, p.folders.after, p.folders.closed, p.folders.text], [11, 8, 2, '11 folders become 8']);
    const broad = p.folders.rows.find((r) => r.id === auto[0]);
    assert.deepEqual([broad.title, broad.was, broad.from.length], ['Broad topic', 'Topic A', 3]);
    assert.ok(p.folders.rows.find((r) => r.id === his).yours);
    await org.run(1, { force: true });
    assert.equal(dump(), before, 'a daily run meanwhile archives nothing');
    await org.approve(1, { folders: true }); await org.settled(1);
    assert.ok(store.chatById(old).archived && !store.chatById(used).archived);
    assert.deepEqual([old, used, hand].map((id) => folders.foldersOf(id).map((f) => f.id)), [[auto[1]], [auto[0]], [auto[2], auto[3]]], 'one folder each: the pick, the pick; the one he filed stays where he put it');
    assert.equal(folders.rows(1).length, 8);
    const note = org.view(1).note;
    assert.match(note.text, /^Archived .*; 11 folders are now 8$/);
    await org.undo(1, { run: note.run });
    assert.equal(dump(), before, 'one Undo: the chats, the folders and the questions as they were');
    assert.equal(org.view(1).preview, null, 'and not offered again');
  },

  /** An app that does not show the folder part cannot approve it: the chats go, the folders stay offered. */
  async 'folders change only when he was shown them' (m) {
    const { org, folders, store, old } = await oldUser(m);
    await org.run(1);
    await org.approve(1); await org.settled(1);
    assert.ok(store.chatById(old).archived);
    assert.equal(folders.rows(1).length, 11, 'the folders are as they were');
    const v = org.view(1);
    assert.ok(v.preview.count === 0 && v.preview.folders.after === 8 && v.preview.title === 'Tidy your folders?', 'still offered');
    await org.approve(1, { folders: false });
    assert.equal(folders.rows(1).length, 11);
    assert.equal(org.view(1).preview, null, 'he said no: gone');
  },

  /** Gentle and Normal go on as they are: the folders are offered, the daily run does not wait for them. */
  async 'the other levels only get the folder part' (m) {
    const { org, store, hand } = await oldUser(m, { level: 'normal' });
    org.setState(1, { level_ok: 'aggressive' }); // he was at Aggressive once, under the old rules
    const r = await org.run(1);
    assert.ok(r.archived >= 1 && store.chatById(hand).archived, 'the daily run at Normal archives as before');
    assert.ok(org.view(1).preview.count === 0 && org.view(1).preview.folders, 'the folders wait for him');
    await org.approve(1, { folders: true });
    org.setLevel(1, 'aggressive');
    assert.ok((await org.run(1, { force: true })).preview, 'Aggressive is previewed when he turns to it');
  },

  /** He used a chat between the preview and his tap: it stays. */
  async 'a chat used since the preview stays' (m) {
    const { org, store, old } = await oldUser(m);
    await org.run(1);
    store.addMessage(old, { role: 'user', text: 'Back to this', date: T - 60 });
    store.addMessage(old, { role: 'assistant', text: 'Sure.', date: T - 50 });
    await org.approve(1, { folders: true }); await org.settled(1);
    assert.ok(!store.chatById(old).archived);
  },
});
