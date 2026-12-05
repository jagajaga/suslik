// SPDX-License-Identifier: AGPL-3.0-only
// The guards of the chat organiser (src/organiser.js) and the review's "would file" mode (src/folders.js). Each takes
// the modules under test so organiser-mutants.test.js can break one rule in a copy and see its guard fail. All chats
// and folders are invented.
import assert from 'node:assert/strict';

const DAY = 86400;
export const T = 1_800_000_000; // "now" for the organiser

/** A store with invented chats of different uses, Folders, and an Organiser with a scripted model and a fixed clock. */
export function setup (m, { answer = null } = {}) {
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
  const ask = async (system, text, schema, opts) => {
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
  const fire = (t, v) => { for (const f of handlers[t] || []) f(v); };
  return { store, org, folders, ids, calls, events, fire, bridge };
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
    const f = low.folders.create(1, { title: 'Org', chatIds: [low.ids.stale] });
    low.folders.db.prepare("UPDATE folders SET kind = 'organisation' WHERE id = ?").run(f.id);
    const proj = setup(m, { answer: (id) => ({ id, decision: 'archive', confidence: 0.9, why: 'Done', comeBack: '' }) });
    const g = proj.folders.create(1, { title: 'Org', chatIds: [proj.ids.stale] });
    proj.folders.db.prepare("UPDATE folders SET kind = 'organisation' WHERE id = ?").run(g.id);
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

  /** Sure picks into a folder of the owner's own make are only shown for two weeks, then filed with Undo. */
  async 'sure filing waits two weeks as would-file' (m) {
    const { folders, store, ids } = setup(m);
    const f = folders.create(1, { title: 'Travel bits', emoji: '🧳', chatIds: [ids.d1, ids.d2, ids.fav] });
    folders.ask = async () => JSON.stringify({ chats: [{ id: ids.stale, ref: `f${f.id}`, confidence: 0.95, why: 'A flight question' }] });
    folders.budget.take = () => true;
    await folders.review(1, [ids.stale]);
    const s = folders.suggestionsJson(1).find((x) => x.chatIds.includes(ids.stale));
    assert.ok(s && s.wouldFile, 'shown as would-file during the trial');
    assert.ok(!folders.isMember(ids.stale, f.id));
    folders.db.prepare('UPDATE folder_state SET file_trial_until = 1 WHERE user_id = 1').run();
    folders.decide(1, s.id, false); // he said no to that one; another chat
    let filed = null;
    folders.onFiled = (...a) => { filed = a; };
    folders.ask = async () => JSON.stringify({ chats: [{ id: ids.stale2, ref: `f${f.id}`, confidence: 0.95, why: 'Printing for travel' }] });
    await folders.review(1, [ids.stale2]);
    assert.ok(folders.isMember(ids.stale2, f.id) && filed && filed[2] === f.id, 'after the trial: filed and logged');
    void store;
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
    const f = folders.create(1, { title: 'Travel', chatIds: [ids.stale] });
    folders.link(ids.stale2, f.id, 0.9, 'auto'); // filed by Suslik: says nothing about him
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
