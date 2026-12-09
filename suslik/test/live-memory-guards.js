// SPDX-License-Identifier: AGPL-3.0-only
// The guards of the live call's memory (src/live-memory.js, and how src/live.js puts it into the bot's turn): the
// question searches with the last minute of the transcript and the people on the call, every source is time-boxed,
// answers are cached per call (a late one kept for the next question), the lookups only read, the bot is told when
// memory has nothing, and the records go into the turn. Each guard takes the modules under test, so
// live-memory-mutants.test.js can run it against a copy with one rule broken and see it fail. All people are invented.
import assert from 'node:assert/strict';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const seg = (seq, t0, text, speaker = 'them') => ({ seq, speaker, t0, t1: t0 + 4, text });
/** A pack as graph-tools' ask writes it: title, how to read it, language line, then the sections. */
export const PACK = '# Evidence for: x\n(Gathered from … the ground truth.)\nHis records are written in 1 language(s)\n\n## Passages\n▸ [Gmail/Northwind/budget.md] 2026-12-03\n    Ann: the pilot budget is 40k\n▸ [Meetings/2026-11-12 Q3 review.md] 2026-11-12\n    Ann promised the deck by Friday\n_(ask: 2.9s)_';

/** Invented notes: what most of them say is filler; the topic words are in few. */
export const NOTES = [...Array.from({ length: 97 }, (_, i) => `What did we agree with them about week ${i}? We said they would call.`), 'The pilot budget', 'Weather in Varmond', 'forty thousand'];

/** Fakes of every source, recording each call. `askMs`: how long the records search takes. */
export function sources ({ askMs = 0, pack = PACK } = {}) {
  const calls = { ask: [], get: [], ms: [], search: [], cached: [] };
  const graphs = {
    enabled: true,
    ask: async (q, terms) => { calls.ask.push({ q, terms }); await sleep(askMs); return pack; },
    get: async (view, q) => {
      calls.get.push({ view, ...q });
      if (q.to === 'Ann Lee') return { nodes: [{ id: 'p_ann', pin: [1, 0] }], summary: { direct: true, directEvidence: [{ kind: 'dm', count: 40, date: '2026-11-02' }] } };
      throw Object.assign(new Error('unknown'), { status: 404 });
    },
  };
  const vault = {
    // The notes index: People notes, and how many of the invented notes below hold a word (filler is in most of them).
    db: { prepare: (sql) => ({
      all: () => [{ name: 'Ann Lee' }, { name: 'Boris Petrov' }],
      get: (match) => (/notes_fts/.test(sql) ? { n: NOTES.filter((t) => t.toLowerCase().split(/\W+/).includes(match.replace(/"/g, ''))).length } : { n: NOTES.length }),
    }) },
    search: (q, o) => { calls.search.push(q); return { notes: /budget|Ann/i.test(q) ? [{ path: 'Notes/budget.md', title: 'Pilot budget', dir: 'Notes', date: '2026-11-30', snippet: 'cap at 40k' }] : [] }; },
  };
  const meetingsApi = async (method, p) => {
    calls.ms.push({ method, p });
    if (p.startsWith('/v1/people?')) return { people: /Boris/.test(p) ? [{ id: 'p_boris', name: 'Boris Petrov' }] : [] };
    if (p === '/v1/people/p_ann') return { recordings: [{ id: 'r1', title: 'Q3 review', meeting_start: '2026-11-12T10:00:00+01:00' }], events: [] };
    if (p === '/v1/people/p_boris') return { recordings: [], events: [] };
    if (p === '/v1/recordings/r1/detail') return { summary: { action_items: JSON.stringify([{ task: 'Send the deck', owner: 'Ann', due: '2026-11-15' }]) } };
    return null;
  };
  const dossiers = { cached: (u, pid) => { calls.cached.push(pid); return pid === 'p_ann' ? { summary: 'Runs the Northwind pilot; his main contact there.', facts: [{ text: 'Lives in Denver', sources: ['S1'] }], threads: [{ who: 'you', text: 'Send the signed NDA', sources: ['S2'] }], sources: [{ id: 'S1', kind: 'meeting', title: 'Q3 review', date: '2026-11-12' }, { id: 'S2', kind: 'email', title: 'NDA', date: '2026-12-03' }] } : null; } };
  return { graphs, vault, meetingsApi, dossiers, calls };
}

export const guards = {
  async 'the search uses the question, the last minute of the transcript and the people' ({ LiveMemory }) {
    const s = sources();
    const m = new LiveMemory({ ...s, timeoutMs: 300 });
    await m.retrieve('c1', { question: 'What budget did we agree?', segments: [seg(1, 0, 'Weather in Varmond was lovely'), seg(2, 200, 'The pilot needs forty thousand euros, they said'), seg(3, 230, 'Kubernetes migration slips')], people: [{ name: 'Ann Lee' }] });
    const q = { question: s.calls.ask[0].q, terms: s.calls.ask[0].terms };
    assert.equal(q.question, 'What budget did we agree?');
    assert.equal(q.terms[0], 'Ann Lee');
    assert.ok(q.terms.includes('budget') && q.terms.includes('pilot') && q.terms.includes('thousand'), q.terms.join(','));
    assert.ok(!q.terms.includes('Varmond'), 'more than a minute ago: not searched');
    assert.ok(!q.terms.some((t) => /^(what|agree|said|they)$/i.test(t)), `filler by his notes is not searched: ${q.terms.join(',')}`);
  },
  async 'a slow source does not hold the question past its box' ({ LiveMemory }) {
    const s = sources({ askMs: 400 });
    const m = new LiveMemory({ ...s, timeoutMs: 60 });
    const t0 = Date.now();
    const r = await m.retrieve('c1', { question: 'What budget?', people: [{ name: 'Ann Lee' }] });
    assert.ok(Date.now() - t0 < 300, `took ${Date.now() - t0} ms`);
    assert.ok(r.late.includes('the records search'));
    assert.match(r.text, /Pilot budget/);   // the fast sources still answer
  },
  async 'one search per question per call, a late answer kept for the next' ({ LiveMemory }) {
    const s = sources({ askMs: 120 });
    const m = new LiveMemory({ ...s, timeoutMs: 30 });
    const a = await m.retrieve('c1', { question: 'What budget?' });
    assert.equal(a.counts.passages, 0);
    await sleep(150);
    const b = await m.retrieve('c1', { question: 'What budget?' });
    assert.equal(s.calls.ask.length, 1);
    assert.equal(b.counts.passages, 2);
  },
  async 'the cache expires' ({ LiveMemory }) {
    const s = sources();
    let now = 1_000_000;
    const m = new LiveMemory({ ...s, timeoutMs: 200, now: () => now, cacheMs: 60_000 });
    await m.retrieve('c1', { question: 'What budget?' });
    now += 61_000;
    await m.retrieve('c1', { question: 'What budget?' });
    assert.equal(s.calls.ask.length, 2);
  },
  async 'a question whose search is late falls back on the call\'s last pack' ({ LiveMemory }) {
    const s = sources({ askMs: 0 });
    const m = new LiveMemory({ ...s, timeoutMs: 200 });
    await m.retrieve('c1', { question: 'What budget?' });
    s.graphs.ask = async () => { await sleep(300); return PACK; };
    m.timeoutMs = 30;
    const r = await m.retrieve('c1', { question: 'Something else entirely?' });
    assert.match(r.text, /from an earlier lookup in this call/);
    assert.equal(r.counts.passages, 2);
  },
  async 'the lookups only read' ({ LiveMemory }) {
    const s = sources();
    const m = new LiveMemory({ ...s, timeoutMs: 500 });
    m.notice('c1', 'Boris Petrov joined');
    await m.retrieve('c1', { question: 'What did Ann Lee promise?', people: [{ name: 'Ann Lee' }] });
    await sleep(20);
    assert.ok(s.calls.ms.length >= 3);
    assert.deepEqual([...new Set(s.calls.ms.map((c) => c.method))], ['GET']);
  },
  async 'people get rich briefs, and a name said in the call gets one' ({ LiveMemory }) {
    const s = sources();
    const m = new LiveMemory({ ...s, timeoutMs: 500 });
    const r = await m.retrieve('c1', { question: 'What do I owe Ann Lee?', people: [{ name: 'Ann Lee' }] });
    assert.match(r.text, /who they are to him: Runs the Northwind pilot/);
    assert.match(r.text, /past meetings \(1 recorded\): "Q3 review" 12 Nov 2026/);
    assert.match(r.text, /Send the deck \(Ann, by 2026-11-15\) \[call "Q3 review" 12 Nov 2026\]/);
    assert.match(r.text, /he owes: Send the signed NDA \[email "NDA" 3 Dec 2026\]/);
    assert.match(r.text, /Lives in Denver \[meeting "Q3 review" 12 Nov 2026\]/);
    m.notice('c1', 'and then Boris Petrov said no');
    await sleep(20);
    assert.ok(m.briefsDone('c1').some((b) => b.name === 'Boris Petrov' && b.personId === 'p_boris'));
  },
  async 'the bot is told when memory has nothing' ({ LiveMemory }) {
    const m = new LiveMemory({ graphs: { enabled: true, ask: async () => '# Evidence\n(x)\n\nNothing found in any store for this question.', get: async () => { throw Object.assign(new Error('x'), { status: 404 }); } }, timeoutMs: 200 });
    const r = await m.retrieve('c1', { question: 'Who is Zed?' });
    assert.match(r.text, /Memory found nothing for this question/);
  },
  async 'the records go into the bot\'s turn' ({ askMessage }) {
    const msg = askMessage({ at: '01:00', news: '[00:10] Them: hi', question: 'What budget?', memory: '[From his records: x]\nPilot budget 40k' });
    assert.ok(msg.indexOf('Pilot budget 40k') > msg.indexOf('[00:10] Them: hi') && msg.indexOf('Pilot budget 40k') < msg.indexOf('His question'));
    const quick = askMessage({ at: '01:00', news: '', question: 'Action items', action: 'actions', memory: '[From his records: x]\nopen since 12 Nov' });
    assert.match(quick, /open since 12 Nov/);
  },
};
