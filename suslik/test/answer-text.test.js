// SPDX-License-Identifier: AGPL-3.0-only
// The drawn blocks of an answer as words (src/answer-text.js): the function, and every place of the gateway that shows an
// answer as plain text or hands it to something that cannot draw.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { openDb, Store } from '../src/db.js';
import { Bridge, replyPreface } from '../src/bridge.js';
import { resultSummary } from '../src/background.js';
import { digestInput, plainDigest, turnLine } from '../src/chat-merge.js';
import { gatherSources } from '../src/dossier.js';
import { chatMarkdown } from '../src/export.js';
import { Find } from '../src/find.js';
import { Folders } from '../src/folders.js';
import { Mentions } from '../src/mentions.js';
import { namingTranscript, realTurns } from '../src/naming.js';
import { Organiser } from '../src/organiser.js';
import { previewChats, previewInbox } from '../src/previews.js';
import { apnsMessage } from '../src/push.js';
import { BLOCKS, answerAsText, blockTitle, messageWords } from '../src/answer-text.js';
import { splitForTelegram } from '../src/telegram-format.js';
import { TelegramMirror } from '../src/telegram-mirror.js';
import { Tidy } from '../src/tidy.js';
import { speechText } from '../src/tts.js';
import { loadConfig } from './test-config.js';
import { FakeOpenClaw } from './fake-openclaw.js';

const SRC = new URL('../src/', import.meta.url);
const VIEW = '<title>How tea brews</title>\n<col gap="12">\n  <text size="13">**Kettle** at 95 C</text>\n\n  <svg viewBox="0 0 360 90"><title>inner</title><rect x="10" y="10" width="160" height="40"/>\n  <text x="90" y="35">Kettle 95 C</text></svg>\n</col>';
const ANSWER = `Hot water takes the taste out.\n\n\`\`\`view\n${VIEW}\n\`\`\`\n\nThree minutes are enough.`;
const WORDS = `Hot water takes the taste out.\n\n[How tea brews]\n\nThree minutes are enough.`;

test('a drawing is its title in brackets, or nothing; the rest of the answer stays as it is', () => {
  assert.equal(answerAsText(ANSWER), WORDS);
  assert.equal(answerAsText('One.\n\n```svg\n<svg><rect/></svg>\n```\n\nTwo.'), 'One.\n\nTwo.', 'no title: no gap either');
  assert.equal(answerAsText('```svg\n<svg/>\n```'), '');
  assert.equal(answerAsText('~~~SVG width=3\n<svg><title>A</title></svg>\n~~~\nB'), '[A]\nB');
  assert.equal(answerAsText('- x\n  ```svg\n  <svg><title>A</title>\n  ```\n- y'), '- x\n[A]\n- y');
  assert.equal(answerAsText(`${ANSWER}\n\n\`\`\`svg\n<svg><title>Second</title></svg>\n\`\`\``), `${WORDS}\n\n[Second]`);
  for (const language of BLOCKS) assert.equal(answerAsText(`\`\`\`${language}\n<title>A</title>\n\`\`\``), '[A]', language);
  for (const same of ['', 'plain', '```js\nsvg\n```', 'an ```svg``` span', '```svg x``` y\nz', '````markdown\n```svg\n<svg><title>A</title></svg>\n```\n````', '```svgx\n<svg/>\n```']) assert.equal(answerAsText(same), same);
  assert.equal(answerAsText(null), '');
});

test('a block still being written never shows its code', () => {
  const words = new Set();
  for (let n = 0; n <= ANSWER.length; n++) words.add(answerAsText(ANSWER.slice(0, n)));
  for (const w of words) assert.doesNotMatch(w, /<|viewBox|Kettle|width|gap=|size=/, w);
});

test('the title: one line, its entities read, comments and markup off, never endless', () => {
  assert.equal(blockTitle('<svg><!-- <title>no</title> --><title lang="en">\n A &amp; B\n &lt;c&gt; &copy; 1 < 2 > 0</title><title>2</title>'), 'A & B <c> &copy; 1 < 2 > 0');
  assert.equal(blockTitle('<svg><title><tspan>x</tspan></title>'), 'x');
  for (const none of ['<svg><title></title></svg>', '<svg><title>open', '<svg><titles>a</titles>', '<svg><!-- <title>a</title>', '']) assert.equal(blockTitle(none), '');
  assert.equal(blockTitle(`<title>${'й'.repeat(500)}</title>`).length, 200);
  // Text made to be slow to read: each is over in a moment.
  const at = performance.now();
  for (const bad of ['<!--', '<title>', '<title', '<!-- -->', '<', '&amp']) {
    answerAsText(`\`\`\`view\n${bad.repeat(1_000_000 / bad.length)}`);
  }
  assert.ok(performance.now() - at < 2000, `${Math.round(performance.now() - at)} ms`);
});

test('his own messages stay as he wrote them', () => {
  assert.equal(messageWords({ role: 'user', text: ANSWER }), ANSWER);
  assert.equal(messageWords({ role: 'assistant', text: ANSWER }), WORDS);
});

/** A chat with a question and the answer with a drawing, in a gateway without a network. */
function chatWithAnswer () {
  const store = new Store(openDb(':memory:'));
  const bridge = new Bridge({ store, oc: new FakeOpenClaw(), config: loadConfig({ SUSLIK_PACE_MS: '0' }) });
  const chat = store.createChat({ sessionKey: 'agent:main:tea', title: 'Tea', origin: 'app', userId: 1 });
  store.addMessage(chat.id, { role: 'user', text: 'How does tea brew?', date: 1_800_000_000 });
  const answer = store.addMessage(chat.id, { role: 'assistant', text: ANSWER, date: 1_800_000_060 });
  return { store, bridge, chat, answer, rows: store.db.prepare('SELECT * FROM messages').all() };
}

// Every file that turns an answer into words, and what comes out of it. A place is added here with the file it is in.
const PLACES = {
  'telegram-mirror.js: the copy in the chat\'s topic': async () => {
    const sent = [];
    const mirror = Object.assign(Object.create(TelegramMirror.prototype), { cfg: { chatId: 5 }, files: null, api: { call: async (_, p) => { sent.push(p.text); return { message_id: 1 }; } } });
    await mirror.postMessage(7, { role: 'assistant', text: `${ANSWER}\n\n${'Long tail. '.repeat(600)}` }, '', null);
    assert.ok(sent.length > 1, 'split after the drawing became words');
    return sent.join('\n');
  },
  'previews.js: the chat list': ({ bridge }) => {
    const [whole] = bridge.listChats(1);
    assert.equal(whole.lastMessage.text, ANSWER, 'without ?preview= the message is whole');
    const [row] = previewChats([whole], 2000);
    assert.equal(row.lastMessage.textTruncated, true, 'the app knows it is not the whole text');
    return row.lastMessage.text;
  },
  'previews.js: the inbox': () => previewInbox([{ id: 'a', body: ANSWER }], 2000)[0].body,
  'tts.js: read aloud': () => speechText(ANSWER),
  'naming.js: the chat\'s name': ({ rows }) => namingTranscript(realTurns(rows)),
  'bridge.js: a title from the first line': ({ store, bridge }) => {
    const chat = store.createChat({ sessionKey: 'agent:main:own', title: '', origin: 'app', userId: 1 });
    store.addMessage(chat.id, { role: 'assistant', text: ANSWER.slice(ANSWER.indexOf('```')) });
    return bridge.titleFromMessages(chat.id);
  },
  'bridge.js: the quote before his reply': ({ answer }) => replyPreface(answer),
  'bridge.js: search': ({ bridge }) => {
    assert.equal(bridge.search(1, 'viewbox').messages.length, 0, 'the drawing is not searched');
    assert.equal(bridge.search(1, 'kettle').messages.length, 0);
    const [found] = bridge.search(1, '[how tea brews]').messages;
    assert.equal(found.text, ANSWER, 'the message found is whole');
    return answerAsText(found.text);
  },
  'find.js: universal search': async ({ store, bridge }) => {
    const find = new Find({ store, bridge });
    try {
      find.syncLocal();
      const hits = async (q) => (await find.find(1, { q, types: 'message' })).groups.flatMap((g) => g.items);
      assert.equal((await hits('viewBox')).length, 0, 'the drawing is not searched');
      return JSON.stringify(await hits('brews'));
    } finally { find.stop?.(); }
  },
  'chat-merge.js: digests and chats about chats': ({ rows }) => `${digestInput(rows)}\n${turnLine(rows[1])}\n${plainDigest([rows[1]]).summary}`,
  'folders.js: the folder organiser': ({ store, bridge }) => new Folders({ store, bridge, config: loadConfig() }).chatDigest(1, { long: true }).map((c) => c.line).join('\n'),
  'tidy.js: similar chats': ({ store, bridge }) => new Tidy({ store, bridge, config: loadConfig() }).candidates(1)[0].turns.map((t) => t.text).join('\n'),
  'organiser.js: open loops': async ({ store, bridge, chat, rows }) => {
    let asked = '';
    const organiser = new Organiser({ store, bridge, config: loadConfig(), ask: async (_, text) => { asked = text; return '{}'; } });
    organiser.ask = async (_, text) => { asked = text; return '{}'; };
    await organiser.loopsAsked(1, [{ chat, tail: rows }]);
    return asked;
  },
  'mentions.js: a chat he names': async ({ store, chat }) => new Mentions({ store }).describe(1, { ref: `chat:${chat.id}` }, 4000),
  'dossier.js: a person\'s page': async ({ store }) => {
    const g = await gatherSources({ pid: 'p1', store, userId: 1, vault: null, msGet: async () => ({ id: 'p1', name: 'Three minutes', aliases: [] }) });
    return g.sources.map((s) => s.text).join('\n');
  },
  'background.js: what a background task said': () => resultSummary(ANSWER),
};

for (const [place, run] of Object.entries(PLACES)) {
  test(`drawn blocks are words in ${place}`, async () => {
    const out = await run(chatWithAnswer());
    assert.match(out, /How tea brews/);
    assert.doesNotMatch(out, /```|<\/?svg|<title|&lt;(?:col|svg)|<col|inner|viewBox|Kettle/);
  });
}

test('a push carries no text of the answer at all', () => {
  const m = apnsMessage({ kind: 'message', chatId: '1', messageId: '2' });
  assert.equal(m.payload.aps.alert.body, 'New reply');
});

test('the apps and the Markdown export get the block as the bot wrote it', async () => {
  const { bridge, chat, rows } = chatWithAnswer();
  assert.equal((await bridge.history(chat.id, 0, 10, 1)).messages.at(-1).text, ANSWER);
  assert.ok(chatMarkdown({ title: 'Tea' }, rows.map((r) => ({ ...r, attachments: [] }))).includes(VIEW.replace(/\n{3,}/g, '\n\n')));
});

// A new file that reads answers has to say here what it does with a drawing: words (PLACES above), or why not.
const WHOLE = {
  'archive-rules.js': 'dates only',
  'cards.js': 'the owner\'s own words, and which message a card goes on',
  'db.js': 'the message itself, for the apps',
  'export.js': 'the Markdown export keeps the block',
  'live.js': 'the answer in the call, for the apps',
  'mac-tools.js': 'which message a tool call goes on',
  'new-thread.js': 'through chat-merge.js',
  'personal-agents.js': 'whether the chat has a message',
  'reply-dupes.js': 'merges copies of a message, whole',
  'widgets.js': 'which message a widget goes on',
};

test('every file that reads messages is in one of the two lists', () => {
  const listed = new Set([...Object.keys(PLACES).map((p) => p.split(':')[0]), ...Object.keys(WHOLE)]);
  const readers = fs.readdirSync(SRC).filter((f) => f.endsWith('.js') && /(?:FROM|JOIN) messages\b|messageText\(|\blastMessage\b/.test(fs.readFileSync(new URL(f, SRC), 'utf8')));
  assert.ok(readers.length > 15, 'the pattern still finds them');
  assert.deepEqual(readers.filter((f) => !listed.has(f)), []);
});

test('the splitter for Telegram never sees a drawing longer than a message', () => {
  const big = `Before.\n\n\`\`\`svg\n<svg><title>Big</title>${'<rect x="1" y="1" width="5" height="5"/>\n'.repeat(500)}</svg>\n\`\`\`\n\nAfter.`;
  assert.deepEqual(splitForTelegram(answerAsText(big)), ['Before.\n\n[Big]\n\nAfter.']);
});

test('a long answer OpenClaw cut inside a drawing is read whole from the stored row', async () => {
  const { store, bridge } = chatWithAnswer();
  const long = `Intro.\n\n\`\`\`svg\n<svg viewBox="0 0 360 90"><title>Long</title>\n${'<rect x="1" y="1" width="5" height="5"/>\n'.repeat(300)}</svg>\n\`\`\`\n\nThe end.`;
  const shown = `${long.slice(0, 8000)}\n...(truncated)...`;
  const row = { role: 'assistant', content: [{ type: 'text', text: shown }], timestamp: 1_800_000_000_000, __openclaw: { id: 'oc-9' } };
  const read = (rawMessage) => { bridge.files = rawMessage && { rawMessage }; return bridge.wholeText(row, shown); };
  const say = (text) => ({ role: 'assistant', content: [{ type: 'text', text }] });
  assert.equal(read(null), shown, 'no stored row to read: as it came');
  assert.equal(read(() => null), shown);
  assert.equal(read(() => say('Another message.')), shown, 'another text is never taken for it');
  assert.equal(read((id) => (id === 'oc-9' ? say(long) : null)), long);
  // And a row on its way in is stored whole, a cut one stored before is made whole.
  const chat = store.createChat({ sessionKey: 'agent:main:long', title: 'Long', origin: 'app', userId: 1 });
  bridge.files = null;
  assert.equal(bridge.ingestRow(chat, row, { emit: false }).text, shown);
  bridge.files = { rawMessage: () => say(long), fromManaged: () => null };
  assert.equal(bridge.ingestRow(chat, row, { emit: false }).text, long);
});
