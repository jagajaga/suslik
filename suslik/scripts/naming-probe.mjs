// SPDX-License-Identifier: AGPL-3.0-only

// Live check of chat naming on realistic snippets (costs a few cents): Haiku, then the OpenAI fallback.
//   SUSLIK_ANTHROPIC_KEY_FILE=... SUSLIK_OPENAI_KEY_FILE=... node scripts/naming-probe.mjs
import { loadConfig } from '../src/config.js';
import { openDb, Store } from '../src/db.js';
import { Namer, realTurns, namingTranscript } from '../src/naming.js';

const m = (role, text) => ({ role, text, attachments: '[]', streaming: 0 });
const CASES = [
  [m('user', 'Exec completed (calm-zep, code 0) :: ok'), m('assistant', 'Noted — that was just the tail output.'),
    m('user', 'Разбери входящие в почте за неделю, что срочно?'), m('assistant', 'Нашёл 14 писем, срочные: счёт от юриста, приглашение на звонок…')],
  [m('user', 'Can you help me set up the Fireflies integration so meeting notes land in Notion?'), m('assistant', 'Sure. First create an API key in Fireflies settings, then…')],
  [m('user', 'Хочу поехать в Мадрид в декабре на 5 дней, что посмотреть и где жить?'), m('assistant', 'Отличная идея! Районы: Ретиро, Маласанья, Чуэка…')],
  [m('user', 'what does a 30-day notice clause in my lease mean?'), m('assistant', 'It means either side has to tell the other 30 days ahead…')],
  [m('user', '[Заметка администратора, не от пользователя] reindex'), m('assistant', '💾 Learned: updated `gmail-bulk-triage`'),
    m('user', 'Напомни записаться к стоматологу на следующей неделе'), m('assistant', 'Поставил напоминание на понедельник 10:00.')],
  [m('user', 'Draft the monthly team update: shipped the Mac app, hired 2 engineers'), m('assistant', 'Here is a draft:\n\nHi all, quick update for October…')],
];

const config = loadConfig(process.env);
const namer = new Namer({ store: new Store(openDb(':memory:')), config, log: (s) => console.log('  ' + s) });
for (const [i, msgs] of CASES.entries()) {
  const t = namingTranscript(realTurns(msgs));
  const a = await namer.anthropic(t, `case${i}`).catch((e) => ({ error: e.message }));
  const o = await namer.openai(t, `case${i}`).catch((e) => ({ error: e.message }));
  console.log(`case ${i}: haiku ${JSON.stringify(a)} | openai ${JSON.stringify(o)}`);
}
