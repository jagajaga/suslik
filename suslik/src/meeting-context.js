// SPDX-License-Identifier: AGPL-3.0-only

// The context of a chat started from meetings ("Discuss", "Ask Суслик" on several selected recordings):
// what the bot is given (titles, dates, participants, summaries and transcripts, inside a character budget)
// and the visible first message that names the meetings, each a suslik://meeting link.
//
// Budget rules (all in characters of the prompt block):
// - The whole block fits in `budget` (default 150 000, SUSLIK_MEETING_CONTEXT_CHARS).
// - Every meeting's header (title, date, length, place, participants) and summary (description, key points,
//   decisions, action items; capped at SUMMARY_MAX per meeting) always go in.
// - What is left is shared among the transcripts: a short transcript keeps all its lines, and the others split
//   the rest equally (water-filling), so one long meeting cannot crowd out the others.
// - A transcript cut to fit keeps whole lines: about 70 % of its share from the beginning and 30 % from the end,
//   with a marker naming the cut span (times) so the bot can fetch it with `discuss.py transcript`.
// - A share below MIN_SHARE is not worth an excerpt: that meeting is given by its summary only.
// - When anything was cut, the visible message says so.

export const DEFAULT_BUDGET = 150_000;
export const SUMMARY_MAX = 6_000;
export const MIN_SHARE = 1_500;
const HEAD_PART = 0.7;
const DISCUSS = 'python3 /home/node/.openclaw/skills/meeting-discuss/discuss.py';

export function clock (seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  const two = (n) => String(n).padStart(2, '0');
  return s >= 3600 ? `${Math.floor(s / 3600)}:${two(Math.floor(s % 3600 / 60))}:${two(s % 60)}` : `${Math.floor(s / 60)}:${two(s % 60)}`;
}

/** "Oct 29, 14:05" / "29 окт., 14:05" (CLDR's day and short month through Intl) from the meetings service's local ISO time. */
export function meetingDate (iso, lang = 'en', { time = true } = {}) {
  const m = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?/.exec(String(iso || ''));
  if (!m) return '';
  const d = new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])));
  if (Number.isNaN(d.getTime()) || d.getUTCMonth() !== Number(m[2]) - 1) return '';
  let day;
  try { day = new Intl.DateTimeFormat(lang, { day: 'numeric', month: 'short', timeZone: 'UTC' }).format(d); } catch { day = new Intl.DateTimeFormat('en', { day: 'numeric', month: 'short', timeZone: 'UTC' }).format(d); }
  return m[4] && time ? `${day}, ${m[4]}:${m[5]}` : day;
}

function minutes (durationS, lang) {
  const n = Math.round((Number(durationS) || 0) / 60);
  return n > 0 ? (lang === 'ru' ? `${n} мин` : `${n} min`) : '';
}

/** Russian count words: 1 встреча, 2 встречи, 5 встреч. */
function ruPlural (n, one, few, many) {
  const d = n % 10;
  const h = n % 100;
  if (d === 1 && h !== 11) return one;
  if (d >= 2 && d <= 4 && (h < 12 || h > 14)) return few;
  return many;
}

export function countMeetings (n, lang = 'en') {
  return lang === 'ru' ? `${n} ${ruPlural(n, 'встреча', 'встречи', 'встреч')}` : `${n} meeting${n === 1 ? '' : 's'}`;
}

/** The chat's name: the meeting's title, two short titles joined, else "N meetings". */
export function chatTitle (recordings, lang = 'en') {
  const titles = recordings.map((r) => String(r.title || '').trim()).filter(Boolean);
  if (recordings.length === 1 && titles.length === 1) return titles[0].slice(0, 80);
  if (recordings.length === 2 && titles.length === 2 && titles[0].length + titles[1].length <= 50) return `${titles[0]} + ${titles[1]}`;
  return countMeetings(recordings.length, lang);
}

/** Transcript lines "[m:ss] Speaker: text" from the meetings service's /v1/recordings/<id>/detail. */
export function transcriptLines (detail) {
  const labels = new Map((detail?.speakers || []).map((s) => [s.speaker, s.label || `Speaker ${s.speaker}`]));
  return (detail?.turns || []).filter((t) => t && String(t.text || '').trim()).map((t) => ({
    start: Number(t.start) || 0,
    end: Number(t.end) || Number(t.start) || 0,
    text: `[${clock(t.start)}] ${labels.get(t.speaker) || `Speaker ${t.speaker}`}: ${String(t.text).replace(/\s+/g, ' ').trim()}`,
  }));
}

const size = (lines) => lines.reduce((n, l) => n + l.text.length + 1, 0);

/**
 * Whole lines of a transcript within `share` characters: everything if it fits, else a head and a tail with a
 * marker between them naming what was left out.
 */
export function trimLines (lines, share, recordingId) {
  const total = size(lines);
  if (total <= share) return { text: lines.map((l) => l.text).join('\n'), kept: total, total, cut: false };
  const marker = (a, b, n) => `[… ${n} line${n === 1 ? '' : 's'} ${clock(a)}–${clock(b)} left out to fit; full text: ${DISCUSS} transcript ${recordingId} --from ${clock(a)} --to ${clock(b)}]`;
  const room = share - marker(0, 0, 0).length - 40;
  const head = [];
  let used = 0;
  for (const l of lines) {
    if (used + l.text.length + 1 > room * HEAD_PART) break;
    head.push(l);
    used += l.text.length + 1;
  }
  const tail = [];
  for (let i = lines.length - 1; i >= head.length; i--) {
    const l = lines[i];
    if (used + l.text.length + 1 > room) break;
    tail.unshift(l);
    used += l.text.length + 1;
  }
  const gap = lines.slice(head.length, lines.length - tail.length);
  const out = [...head.map((l) => l.text), marker(gap[0].start, gap[gap.length - 1].end, gap.length), ...tail.map((l) => l.text)];
  return { text: out.join('\n'), kept: used, total, cut: true };
}

/** Equal shares of `room` among transcripts of the given sizes; one that needs less gives the rest back. */
export function shares (sizes, room) {
  const out = new Array(sizes.length).fill(0);
  let left = Math.max(0, room);
  let open = sizes.map((s, i) => i).filter((i) => sizes[i] > 0);
  while (open.length) {
    const each = Math.floor(left / open.length);
    const small = open.filter((i) => sizes[i] <= each);
    if (!small.length) {
      for (const i of open) out[i] = each;
      break;
    }
    for (const i of small) {
      out[i] = sizes[i];
      left -= sizes[i];
    }
    open = open.filter((i) => !small.includes(i));
  }
  return out;
}

function list (label, items) {
  const rows = (Array.isArray(items) ? items : []).map((a) => {
    if (a && typeof a === 'object') {
      const extra = [a.owner, a.due].filter(Boolean).join(', ');
      return `  - ${a.task || ''}${extra ? ` (${extra})` : ''}`;
    }
    return `  - ${a}`;
  }).filter((s) => s.trim() !== '-');
  return rows.length ? [`${label}:`, ...rows] : [];
}

/** A meeting's header and summary for the prompt (summary capped at SUMMARY_MAX). */
export function meetingHeader (r, i) {
  const when = [meetingDate(r.meeting_start), minutes(r.duration_s, 'en')].filter(Boolean).join(' · ');
  const out = [`## [${i + 1}] ${r.title || 'Untitled'}${when ? ` — ${when}` : ''}`, `id: ${r.id}`];
  const where = [r.event, r.place].filter(Boolean).join(' · ');
  if (where) out.push(`where: ${where}`);
  if (r.participants?.length) out.push(`participants: ${r.participants.join(', ')}`);
  if (r.invited?.length) out.push(`invited: ${r.invited.join(', ')}`);
  let summary = [
    ...(r.description ? [`summary: ${r.description}`] : []),
    ...list('key points', r.key_points),
    ...list('decisions', r.decisions),
    ...list('action items', r.action_items),
  ].join('\n');
  if (summary.length > SUMMARY_MAX) summary = summary.slice(0, SUMMARY_MAX - 1) + '…';
  if (summary) out.push(summary);
  return out.join('\n');
}

/**
 * Builds the chat's context. `recordings`: the meetings service's discussion rows (title, meeting_start, duration_s, place,
 * event, participants, invited, description, key_points, decisions, action_items); `details`: id -> the recording's
 * /detail (turns, speakers), missing when it could not be loaded.
 * Returns { prompt, message, title, trimmed, stats: [{id, kept, total}] }.
 */
export function buildMeetingContext (recordings, details, { lang = 'en', budget = DEFAULT_BUDGET } = {}) {
  const ru = lang === 'ru';
  const n = recordings.length;
  const intro = [
    `# Context of this chat: ${countMeetings(n)} (recordings)`,
    '',
    'The owner started this Suslik chat from these recordings in Meetings. Every message in this chat is about them ' +
    '(unless he clearly changes the subject): answer from the summaries and transcripts below, quoting short lines ' +
    'with their timestamps and saying which meeting they come from. This block stays the context for the whole chat. ' +
    `Where a transcript says lines were left out, fetch them with \`${DISCUSS} transcript <id> --from M:SS --to M:SS\` ` +
    '(or `--grep WORD`) when the question needs them.',
  ].join('\n');
  const heads = recordings.map(meetingHeader);
  const lines = recordings.map((r) => (details[r.id] ? transcriptLines(details[r.id]) : null));
  const framing = (i) => `\n\n### Transcript of [${i + 1}]\n`;
  const fixed = intro.length + heads.reduce((s, h, i) => s + 2 + h.length + framing(i).length, 0) + 200;
  const room = Math.max(0, budget - fixed);
  const sizes = lines.map((l) => (l ? size(l) : 0));
  const share = shares(sizes, room);
  const stats = [];
  const parts = [intro];
  recordings.forEach((r, i) => {
    let body;
    let kept = 0;
    if (!lines[i]) body = '(transcript could not be loaded; use discuss.py transcript if needed)';
    else if (!lines[i].length) body = '(no transcript)';
    else if (share[i] < Math.min(MIN_SHARE, sizes[i])) body = `(transcript left out to fit: use the summary, or \`${DISCUSS} transcript ${r.id} --grep WORD\`)`;
    else {
      const t = trimLines(lines[i], share[i], r.id);
      body = t.text;
      kept = t.kept;
    }
    stats.push({ id: r.id, kept, total: sizes[i] });
    parts.push(`${heads[i]}${framing(i)}${body}`);
  });
  const prompt = parts.join('\n\n');
  const trimmed = stats.some((s) => s.total > 0 && s.kept < s.total);
  return { prompt, message: contextMessage(), title: chatTitle(recordings, lang), trimmed, stats };

  function contextMessage () {
    const rows = recordings.map((r, i) => {
      // Day only: Telegram X breaks lines at ':' and a wrapped "16:\n08" reads badly.
      const when = [meetingDate(r.meeting_start, lang, { time: false }), minutes(r.duration_s, lang)].filter(Boolean).join(' · ');
      const title = String(r.title || (ru ? 'Без названия' : 'Untitled')).replace(/[[\]]/g, '');
      return `${i + 1}. [${title}](suslik://meeting/${encodeURIComponent(r.id)})${when ? ` — ${when}` : ''}`;
    });
    const out = [`📎 **${ru ? 'Контекст' : 'Context'}: ${countMeetings(n, lang)}**`, '', ...rows, ''];
    if (trimmed) {
      const total = stats.reduce((s, x) => s + x.total, 0);
      const kept = stats.reduce((s, x) => s + x.kept, 0);
      const pct = total ? Math.max(1, Math.round(kept / total * 100)) : 0;
      out.push(ru
        ? `✂️ Расшифровки вместе слишком длинные: я вижу сводки целиком и расшифровки, сокращённые до ${pct}% (недостающее дочитаю, если понадобится).`
        : `✂️ The transcripts are too long together: I have the summaries in full and the transcripts trimmed to ${pct}% (I can read the rest when a question needs it).`);
    } else {
      out.push(ru
        ? `Я вижу ${n === 1 ? 'её' : 'их'} участников, ${n === 1 ? 'сводку' : 'сводки'} и полные расшифровки. Спрашивайте.`
        : 'I have their participants, summaries and full transcripts. Ask away.');
    }
    return out.join('\n');
  }
}

/** The hidden preface of the chat's first prompt; the app never shows it (see displayText). */
export const CONTEXT_OPEN = '[Suslik meeting context — loaded when this chat was started; not shown to the owner]';
export const CONTEXT_CLOSE = '[His message:]';

export function withContext (context, prompt) {
  return `${CONTEXT_OPEN}\n${context}\n\n${CONTEXT_CLOSE}\n${prompt}`;
}
