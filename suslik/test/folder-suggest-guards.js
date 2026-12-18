// SPDX-License-Identifier: AGPL-3.0-only
// The guards of folder suggestions (src/folders.js review): one suggestion per chat, a confidence threshold, a series
// of dated digest chats filed like the rest of its series and never by topic, a dismissed chat never suggested again,
// folders described to the model by their description and the chats in them, and a reason under every suggestion.
// Each guard takes the module under test, so folder-suggest-mutants.test.js can run it against a copy with one guard
// broken and see it fail. All chats and folders are invented.
import assert from 'node:assert/strict';

/** A store with invented chats for owner 1 (and one of account 2), and Folders over it with a scripted model. */
export function setup ({ Folders, openDb, Store }, answers = {}) {
  const store = new Store(openDb(':memory:'));
  const mk = (title, userText, botText, userId = 1) => {
    const c = store.createChat({ sessionKey: `agent:main:t:${title}`, title, userId });
    if (userText) store.addMessage(c.id, { role: 'user', text: userText });
    store.addMessage(c.id, { role: 'assistant', text: botText });
    store.updateChat(c.id, { named_at: 1 });
    return c.id;
  };
  const ids = {
    kiln: mk('Kiln temperature log', 'What cone for stoneware?', 'Cone 6 for most stoneware.'),
    glaze: mk('Glaze recipe test', 'Why did my glaze crawl?', 'Too thick an application.'),
    lease: mk('Studio lease renewal', 'Should I sign the lease for the studio?', 'Check the break clause first.'),
    invoice: mk('Invoice for the gallery', 'Draft an invoice for Harbor Gallery', 'Here is the invoice.'),
    tide: mk('Tide tables for Saturday', 'When is low tide?', 'At 14:05.'),
    inbox1: mk('Inbox · 3 May', '', 'Three new letters: the gallery, the landlord, a newsletter.'),
    inbox2: mk('Inbox · 4 May', '', 'Two new letters: the clay supplier and the bank.'),
    inbox3: mk('Inbox · 5 May', '', 'One new letter: Harbor Gallery asks about the invoice.'),
    other: mk('Someone else', 'hi', 'hello', 2),
  };
  const calls = [];
  const ask = async (system, text, schema, opts) => {
    calls.push({ system, text, opts });
    const a = answers[opts.purpose] ?? (opts.purpose === 'review' ? { chats: [] } : { folders: [] });
    return JSON.stringify(typeof a === 'function' ? a(text, ids) : a);
  };
  const bridge = { on () {}, off () {}, emit () {} };
  const folders = new Folders({ store, bridge, ask, debounceMs: 0 });
  const mkFolder = (title, emoji, description, chatIds = []) => {
    const id = folders.insertAuto(1, { title, emoji, description, kind: 'area' });
    for (const c of chatIds) folders.link(c, id, 0.9, 'auto');
    return id;
  };
  const f = {
    pottery: mkFolder('Pottery', '🏺', 'His ceramics practice: clay, glazes, firing', [ids.kiln]),
    business: mkFolder('Studio business', '🧾', 'Running the studio: rent, invoices, the gallery', [ids.invoice]),
    home: mkFolder('Home life', '🏡', 'Everyday life and errands', [ids.tide]),
  };
  return { store, folders, ids, f, calls };
}

const ref = (id) => `f${id}`;
const open = (folders) => folders.suggestionsJson(1).filter((s) => s.kind === 'add');

export const guards = {
  /** The review gives one folder per chat; two picks for one chat leave only the surer one. */
  async 'one suggestion per chat from the review' (m) {
    const { folders, ids, f } = setup(m, {
      review: () => ({ chats: [
        { id: ids.glaze, ref: ref(f.business), confidence: 0.8, why: 'a cost question' },
        { id: ids.glaze, ref: ref(f.pottery), confidence: 0.88, why: 'Glazes, like your kiln chat' },
      ] }),
    });
    await folders.review(1, [ids.glaze]);
    assert.deepEqual(open(folders).map((s) => [s.chatIds, s.folderId]), [[[ids.glaze], f.pottery]], 'one suggestion, the surer folder');
    const parsed = m.parseReview(JSON.stringify({ chats: [{ id: 7, ref: 'f1', confidence: 0.95, why: 'a' }, { id: 7, ref: 'f2', confidence: 0.8, why: 'b' }] }), [7], new Set(['f1', 'f2']));
    assert.deepEqual(parsed.map((p) => p.ref), ['f1'], 'the parsed answer has one pick per chat, the surer');
  },

  /** A chat keeps one open suggestion: a less sure one for another folder is dropped, a surer one replaces it. */
  async 'one open suggestion per chat in the store' (m) {
    const { folders, ids, f } = setup(m);
    assert.ok(folders.suggest(1, 'add', { folderId: f.business, chatIds: [ids.lease], score: 0.8, why: 'rent' }));
    assert.equal(folders.suggest(1, 'add', { folderId: f.home, chatIds: [ids.lease], score: 0.78, why: 'home' }), false);
    assert.deepEqual(open(folders).map((s) => s.folderId), [f.business]);
    assert.ok(folders.suggest(1, 'add', { folderId: f.pottery, chatIds: [ids.lease], score: 0.9, why: 'the studio' }));
    assert.deepEqual(open(folders).map((s) => [s.chatIds, s.folderId]), [[[ids.lease], f.pottery]], 'the surer one replaced it');
  },

  /** Old rows with the same chat twice (made before) are shown once. */
  async 'a chat is shown once even over old duplicate rows' (m) {
    const { folders, ids, f } = setup(m);
    folders.record(1, 'add', { folderId: f.business, chatIds: [ids.glaze, ids.lease] });
    folders.record(1, 'add', { folderId: f.home, chatIds: [ids.glaze] });
    const rows = open(folders).flatMap((s) => s.chatIds);
    assert.deepEqual(rows.sort(), [ids.glaze, ids.lease].sort(), 'each chat once');
  },

  /** Below SUGGEST_MIN nothing is suggested. */
  async 'nothing below the confidence threshold' (m) {
    const { folders, ids, f } = setup(m, {
      review: () => ({ chats: [
        { id: ids.glaze, ref: ref(f.pottery), confidence: m.SUGGEST_MIN - 0.05, why: 'maybe glazes' },
        { id: ids.lease, ref: ref(f.business), confidence: m.SUGGEST_MIN, why: 'Rent for the studio' },
      ] }),
    });
    await folders.review(1, [ids.glaze, ids.lease]);
    assert.deepEqual(open(folders).map((s) => s.chatIds[0]), [ids.lease]);
  },

  /** A dated digest is never sent to the model for topic filing: it would land in whatever it mentions. */
  async 'a digest series is never filed by topic' (m) {
    const { folders, ids, calls } = setup(m, { assign: () => ({ folders: [] }), organise: { folders: [] }, similar: { chats: [] } });
    await folders.organise(1).catch(() => {}); // no folders in the answer: it throws after the prompt is sent
    await folders.similar(1, folders.rows(1)[0].id);
    await folders.review(1, null);
    await folders.assign(ids.inbox3);
    assert.deepEqual(calls.map((c) => c.opts.purpose).sort(), ['organise', 'review', 'similar']);
    for (const c of calls) assert.ok(!/Inbox · \d/.test(c.text.split(/Chats to file|\n\nChat:|\nChats \(\d+\):|Other chats/)[1] || ''), `${c.opts.purpose}: a digest is not a chat to file`);
    assert.ok(!calls.some((c) => c.opts.purpose === 'assign'), 'a digest chat is not assigned by topic');
    assert.equal(open(folders).length, 0, 'no folder chosen by hand for the series yet: nothing suggested');
  },

  /** A digest goes where the owner put the rest of its series by hand, with that as the reason. */
  async 'a digest series follows the owner\'s own filing' (m) {
    const { folders, ids, f } = setup(m);
    folders.addChat(1, f.home, ids.inbox1);
    folders.addChat(1, f.home, ids.inbox2);
    const filed = [];
    folders.onFiled = (...a) => filed.push(a);
    await folders.review(1, null);
    assert.deepEqual(filed.map((x) => [x[1], x[2]]), [[ids.inbox3, f.home]], 'filed there at once');
    assert.match(filed[0][3], /other "Inbox" chats/);
  },

  /** A dismissed chat is never suggested again, for any folder, by the review or by a re-sort. */
  async 'a dismissed chat is never suggested again' (m) {
    const { folders, ids, f } = setup(m, {
      review: () => ({ chats: [{ id: ids.glaze, ref: ref(f.business), confidence: 0.85, why: 'costs' }] }),
    });
    folders.suggest(1, 'add', { folderId: f.home, chatIds: [ids.glaze], score: 0.8, why: 'x' });
    folders.decide(1, open(folders)[0].id, false);
    await folders.review(1, null);
    assert.equal(open(folders).length, 0, 'not for another folder either');
  },

  /** Each folder reaches the model with its emoji, title, description and the chats in it; each chat with its content. */
  async 'the review sees folder descriptions, the chats in them and the chat\'s content' (m) {
    const { folders, ids, f, calls } = setup(m);
    folders.addChat(1, f.business, ids.lease);
    await folders.review(1, [ids.glaze]);
    const t = calls.find((c) => c.opts.purpose === 'review').text;
    assert.match(t, /🏺 Pottery[^\n]*His ceramics practice: clay, glazes, firing/, 'the description');
    assert.match(t, new RegExp(`f${f.business}: [^\\n]*\\n[^\\n]*"Studio lease renewal"; "Invoice for the gallery"`), 'the chats in it, his own picks first');
    assert.match(t, /Glaze recipe test\n {2}first: Why did my glaze crawl\?/, 'the chat\'s own words, not only its title');
    assert.ok(!t.includes('Someone else'), 'never another account\'s chats');
  },

  /** Every suggestion carries one short line of reason, which the apps show. */
  async 'each suggestion carries its reason' (m) {
    const { folders, ids, f } = setup(m, {
      review: () => ({ chats: [{ id: ids.glaze, ref: ref(f.pottery), confidence: 0.85, why: 'Glaze trouble,\nlike your kiln chat' }] }),
    });
    await folders.review(1, null);
    assert.deepEqual(open(folders).map((s) => s.why), ['Glaze trouble, like your kiln chat']);
  },

  /** A new folder the re-sort proposes that an existing folder already means is not made or offered: its chats go there. */
  async 'a new folder that means an existing one files into it' (m) {
    const { folders, ids, f, calls } = setup(m, {
      organise: (t, ids) => ({ folders: [{ ref: 'new1', kind: 'area', title: 'Ceramics', emoji: '🏺', description: 'clay and glazes', chats: [{ id: ids.glaze, score: 0.9 }, { id: ids.kiln, score: 0.9 }] }] }),
      same: (t) => ({ folders: [{ ref: 'new1', same: t.match(/^(f\d+): 🏺 Pottery/m)[1] }] }),
    });
    await folders.organise(1);
    const same = calls.find((c) => c.opts.purpose === 'same');
    assert.ok(same && /Pottery \(His ceramics practice[^\n]*"Kiln temperature log"/.test(same.text), 'the check sees the existing folder\'s description and chats');
    assert.ok(!folders.rows(1).some((x) => x.title === 'Ceramics'), 'no second folder for the same thing');
    assert.ok(!folders.suggestionsJson(1).some((s) => s.kind === 'create'), 'and none suggested');
    assert.ok(folders.members(f.pottery).includes(ids.glaze), 'its chat is filed into the existing folder');
  },

  /** An old merge question stays only while the folders share their chats, and says so. */
  async 'a merge only of folders that share their chats' (m) {
    const { folders, ids, f } = setup(m);
    const merges = () => folders.suggestionsJson(1).filter((s) => s.kind === 'merge');
    folders.record(1, 'merge', { fromId: f.home, intoId: f.business });
    folders.link(ids.tide, f.business, 0.9, 'auto');
    assert.deepEqual(merges().map((s) => s.why), ['Its only chat is already in Studio business']);
    folders.removeChat(1, f.business, ids.tide);
    assert.equal(merges().length, 0, 'no longer sharing: the merge goes');
  },

  /** One folder per chat: a chat that has one is not asked about, and gets no second by itself. */
  async 'a chat that has its folder is left there' (m) {
    const { folders, ids, f, calls } = setup(m, {
      review: () => ({ chats: [{ id: ids.kiln, ref: ref(f.home), confidence: 0.95, why: 'x' }] }),
      assign: () => ({ folders: [{ ref: ref(f.home), score: 0.95 }] }),
    });
    await folders.review(1, null);
    await folders.assign(ids.kiln);
    assert.deepEqual(folders.foldersOf(ids.kiln).map((x) => x.id), [f.pottery]);
    assert.ok(!calls.some((c) => c.text.includes(`#${ids.kiln} `)), 'nor sent to the model');
  },

  /** Every suggestion the apps get carries a reason, whatever its kind and however old. */
  async 'every suggestion has a reason, whatever its kind' (m) {
    const { folders, ids, f } = setup(m);
    folders.link(ids.tide, f.business, 0.9, 'auto');
    folders.record(1, 'add', { folderId: f.pottery, chatIds: [ids.glaze] });
    folders.record(1, 'create', { title: 'Sailing', emoji: '⛵', chatIds: [ids.tide, ids.lease] });
    folders.record(1, 'merge', { fromId: f.home, intoId: f.business });
    const all = folders.suggestionsJson(1);
    assert.deepEqual(all.map((s) => s.kind).sort(), ['add', 'create', 'merge']);
    for (const s of all) assert.ok(typeof s.why === 'string' && s.why.trim().length > 0, `${s.kind} has a reason`);
  },

  /** The open suggestions made the old way are replaced by one review; when it fails they stay. */
  async 'resuggest replaces the old open suggestions once' (m) {
    let fail = true;
    const { folders, ids, f } = setup(m);
    folders.record(1, 'add', { folderId: f.business, chatIds: [ids.glaze, ids.lease] });
    folders.record(1, 'add', { folderId: f.pottery, chatIds: [ids.glaze] }); // the very pick the review makes again
    folders.db.prepare('INSERT INTO folder_state (user_id, built_at, organised_at) VALUES (1, 1, 1)').run();
    folders.ask = async (s, t, schema, opts) => JSON.stringify((() => { if (fail) throw new Error('model down'); return { chats: [{ id: ids.glaze, ref: ref(f.pottery), confidence: 0.9, why: 'Glazes' }] }; })());
    await assert.rejects(folders.resuggest(1), /model down/);
    assert.equal(folders.pendingAdds(1).length, 2, 'a failed review keeps the old ones');
    fail = false;
    await folders.resuggest(1);
    assert.deepEqual(open(folders).map((s) => [s.chatIds, s.folderId, s.why]), [[[ids.glaze], f.pottery, 'Glazes']]);
    assert.equal(folders.db.prepare('SELECT suggest_version FROM folder_state WHERE user_id = 1').get().suggest_version, m.SUGGEST_VERSION);
  },
};
