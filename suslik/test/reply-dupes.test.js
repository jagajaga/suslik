// SPDX-License-Identifier: AGPL-3.0-only
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { openDb, Store, messageJson } from '../src/db.js';
import { Auth } from '../src/auth.js';
import { Bridge } from '../src/bridge.js';
import { Cards } from '../src/cards.js';
import { TG_SCHEMA } from '../src/telegram-mirror.js';
import { buildInternalServer } from '../src/server.js';
import { mergeDuplicateReplies } from '../src/reply-dupes.js';
import { unshownText } from '../src/run-text.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const NARRATION = 'Now the card for sending.';
const ANSWER = 'I forwarded the Acme Corp invoice to billing@example.com. Mail confirmed it was sent.';

test('what a run\'s rows already show is taken off its live text, whatever the joins and hidden secrets', () => {
  const rows = [{ id: 1, text: NARRATION }, { id: 2, text: ANSWER }];
  assert.equal(unshownText(`${NARRATION}\n\n${ANSWER}`, rows).rest, '', 'the joined final');
  assert.equal(unshownText(`${NARRATION}\n${ANSWER}`, rows).rest, '', 'joined with one line break');
  assert.equal(unshownText(`${NARRATION}\n\n${ANSWER}\n\nOne more thing.`, rows).rest, 'One more thing.', 'only what is new');
  assert.equal(unshownText(ANSWER, rows).rest, '', 'a later reply alone');
  assert.equal(unshownText(ANSWER.slice(0, 40), rows).rest, '', 'a late stream frame short of a row');
  assert.equal(unshownText('Now the card', rows).rest, 'Now the card', 'too short to be taken for a row');
  assert.equal(unshownText(`${NARRATION}ish and more`, rows).rest, `${NARRATION}ish and more`, 'a row is taken off only at a word end');
  assert.equal(unshownText('paste ?code=abc123 here', [{ id: 1, text: 'paste ?code=*** here' }]).rest, '', 'a secret the transcript hides');
  assert.equal(unshownText('Totally different reply.', rows).rest, 'Totally different reply.');
  const long = `Start ${'x '.repeat(50)}end.`;
  const cut = { id: 3, text: `${long.slice(0, 40)}\n...(truncated)...` };
  assert.deepEqual(unshownText(`${long}\n\n${ANSWER}`, [cut, { id: 4, text: ANSWER }]).grow, [{ row: cut, text: long }], 'a cut row gets its whole text up to the next row');
});

function setup () {
  const db = openDb(':memory:');
  db.exec(TG_SCHEMA);
  const store = new Store(db);
  const config = loadConfig({ SUSLIK_PACE_MS: '0' });
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config });
  const cards = new Cards({ store, bridge, ownerTelegramId: '1' });
  const events = [];
  for (const t of ['message', 'messages.deleted']) bridge.on(t, (e) => events.push({ t, e }));
  const internal = buildInternalServer({ auth: new Auth({ db, config }), bridge, db });
  return { db, store, bridge, cards, events, internal };
}

/** A chat as stored before the fix: the run's two rows, then the joined copy with the card. */
function seed ({ store, db }) {
  const chat = store.createChat({ sessionKey: 'agent:main:suslik:1' });
  const run = 'card-c_0123456789ab';
  const add = (role, text, ocId, extra = {}) => {
    const m = store.addMessage(chat.id, { role, text, runId: run, ocId });
    return Object.keys(extra).length ? store.updateMessage(chat.id, m.id, extra) : m;
  };
  add('user', '✓ Набросать ответы 2 из 21', 'oc-u');
  const narration = add('assistant', NARRATION, 'oc-1');
  const answer = add('assistant', ANSWER, 'oc-2');
  const copy = add('assistant', `${NARRATION}\n\n${ANSWER}`, null, { favourite_at: 1795309400, favourite_changed_at: 1795309400000 });
  db.prepare("INSERT INTO cards (id, chat_id, user_id, message_id, run_id, spec, created_at) VALUES ('c_send', ?, 1, ?, ?, '{}', 0)").run(chat.id, copy.id, run);
  store.updateMessage(chat.id, copy.id, { card: JSON.stringify({ id: 'c_send', kind: 'checklist', title: 'Какие черновики отправить?', state: 'open' }) });
  db.prepare("INSERT INTO tg_posts (chat_id, message_id, tg_ids, at) VALUES (?, ?, '[901]', 0)").run(chat.id, copy.id);
  const quoting = store.updateMessage(chat.id, store.addMessage(chat.id, { role: 'user', text: 'Send both' }).id, { reply_to: copy.id });
  // A run error shown twice (2026-11-07), and a card the bot posted as a message of its own (not a copy).
  const err = 'The provider refused this request (category: bio).';
  const errRow = store.addMessage(chat.id, { role: 'assistant', text: err, runId: 'e1', ocId: 'oc-e' });
  const errCopy = store.addMessage(chat.id, { role: 'assistant', text: `⚠️ ${err}`, runId: 'e1' });
  store.addMessage(chat.id, { role: 'assistant', text: 'Three drafts ready.', runId: 'r3', ocId: 'oc-3' });
  const ownCard = store.addMessage(chat.id, { role: 'assistant', text: 'Reply to Person B?', runId: 'r3' });
  return { chat, narration, answer, copy, quoting, errRow, errCopy, ownCard };
}

const visible = (store, chatId) => store.db.prepare('SELECT * FROM messages WHERE chat_id = ? AND hidden = 0 ORDER BY id').all(chatId);

test('merge-duplicates: a dry run lists the copies and changes nothing', async () => {
  const env = setup();
  const s = seed(env);
  const before = JSON.stringify(env.db.prepare('SELECT * FROM messages').all());
  const r = (await env.internal.inject({ method: 'POST', url: '/internal/messages/merge-duplicates', payload: {} })).json();
  assert.equal(r.apply, false);
  assert.deepEqual(r.merged.map((m) => [m.copy, m.keep, m.kind]), [[s.copy.id, s.answer.id, 'joined'], [s.errCopy.id, s.errRow.id, 'error']]);
  assert.deepEqual(r.skipped.map((m) => m.copy), [s.ownCard.id], 'a card message of its own is not a copy');
  assert.equal(JSON.stringify(env.db.prepare('SELECT * FROM messages').all()), before);
  assert.equal(env.events.length, 0);
});

test('merge-duplicates --apply: one message per reply, the card, star, Telegram copy and quotes moved, devices told', async () => {
  const env = setup();
  const { store, db, events } = env;
  const s = seed(env);
  const r = (await env.internal.inject({ method: 'POST', url: '/internal/messages/merge-duplicates', payload: { apply: true } })).json();
  assert.equal(r.merged.length, 2);
  assert.deepEqual(r.merged[0].carried, ['card', 'star', 'telegram copy', `reply ${s.quoting.id}`]);

  const bot = visible(store, s.chat.id).filter((m) => m.role === 'assistant' && m.run_id === s.copy.run_id).map(messageJson);
  assert.deepEqual(bot.map((m) => m.text), [NARRATION, ANSWER]);
  assert.equal(bot[1].card.id, 'c_send', 'the card is on the answer');
  assert.equal(bot[1].favourite, true);
  assert.equal(db.prepare("SELECT message_id FROM cards WHERE id = 'c_send'").get().message_id, s.answer.id);
  assert.equal(db.prepare('SELECT message_id FROM tg_posts WHERE chat_id = ?').get(s.chat.id).message_id, s.answer.id);
  assert.equal(store.message(s.chat.id, s.quoting.id).reply_to, s.answer.id);
  assert.equal(store.message(s.chat.id, s.copy.id).hidden, 1, 'the copy is hidden, not dropped from the database');
  assert.equal(store.message(s.chat.id, s.errCopy.id).hidden, 1);
  assert.equal(store.message(s.chat.id, s.ownCard.id).hidden, 0);

  assert.deepEqual(events.filter((e) => e.t === 'messages.deleted').map((e) => e.e), [{ chatId: s.chat.id, messageIds: [s.copy.id, s.errCopy.id] }]);
  const updated = events.filter((e) => e.t === 'message').map((e) => e.e.id);
  assert.ok(updated.includes(s.answer.id) && updated.includes(s.quoting.id), 'the kept reply and the quoting message are sent again');

  const again = (await env.internal.inject({ method: 'POST', url: '/internal/messages/merge-duplicates', payload: { apply: true } })).json();
  assert.equal(again.merged.length, 0, 'nothing left to merge');
});

test('merge-duplicates: a reply the transcript cut takes the whole text from its copy', () => {
  const env = setup();
  const { store } = env;
  const chat = store.createChat({ sessionKey: 'agent:main:suslik:2' });
  const long = `Полный текст скрипта. ${'строка '.repeat(1500)}Конец.`;
  const row = store.addMessage(chat.id, { role: 'assistant', text: `${long.slice(0, 8000)}\n...(truncated)...`, runId: 'r', ocId: 'oc-1', attachments: [{ fileId: 'f1', name: 'a.js', size: 1 }] });
  const copy = store.addMessage(chat.id, { role: 'assistant', text: long, runId: 'r' });
  const r = mergeDuplicateReplies(env.bridge, { apply: true });
  assert.deepEqual(r.merged.map((m) => [m.copy, m.keep, m.kind, m.carried]), [[copy.id, row.id, 'cut', ['whole text']]]);
  const kept = store.message(chat.id, row.id);
  assert.ok(kept.text === long, `whole text kept (${kept.text.length} of ${long.length} chars)`);
  assert.equal(JSON.parse(kept.attachments).length, 1, 'its files stay');
});

test('merge-duplicates leaves a copy whose rows the owner deleted, one where both carry a card, one with words of its own', () => {
  const env = setup();
  const { store } = env;
  const chat = store.createChat({ sessionKey: 'agent:main:suslik:3' });
  const row = store.addMessage(chat.id, { role: 'assistant', text: ANSWER, runId: 'r', ocId: 'oc-1' });
  store.q.hideMessage.run(chat.id, row.id);
  const copy = store.addMessage(chat.id, { role: 'assistant', text: ANSWER, runId: 'r' });
  const carded = store.addMessage(chat.id, { role: 'assistant', text: NARRATION, runId: 'r2', ocId: 'oc-2' });
  store.updateMessage(chat.id, carded.id, { card: '{"id":"c_a"}' });
  const copy2 = store.addMessage(chat.id, { role: 'assistant', text: NARRATION, runId: 'r2' });
  store.updateMessage(chat.id, copy2.id, { card: '{"id":"c_b"}' });
  store.addMessage(chat.id, { role: 'assistant', text: ANSWER, runId: 'r4', ocId: 'oc-4' });
  const more = store.addMessage(chat.id, { role: 'assistant', text: `${ANSWER}\n\nAnd a part no row has.`, runId: 'r4' });
  const r = mergeDuplicateReplies(env.bridge, { apply: true });
  assert.equal(r.merged.length, 0);
  assert.deepEqual(r.skipped.map((m) => m.copy), [copy2.id, more.id], 'the deleted reply\'s copy is the only one shown: not a copy');
  assert.equal(store.message(chat.id, copy.id).hidden, 0);
  assert.equal(store.message(chat.id, copy2.id).hidden, 0);
});
