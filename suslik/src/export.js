// SPDX-License-Identifier: AGPL-3.0-only

// A chat as one Markdown document, for "Export chat" in the app (shared from there).

const pad = (n) => String(n).padStart(2, '0');

/** UTC "2026-10-31 22:10": the export is read later and elsewhere, so no local zone is implied. */
export function stamp (unixSec) {
  const d = new Date(unixSec * 1000);
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
}

/** A file name safe on every system, from the chat title; "chat" when nothing is left. */
export function exportFileName (title, unixSec) {
  const base = String(title || '').normalize('NFKC')
    .replace(/[\\/:*?"<>|\u0000-\u001f]+/g, ' ')
    .replace(/\s+/g, ' ').trim().slice(0, 60).trim() || 'chat';
  const d = new Date(unixSec * 1000);
  return `${base} ${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}.md`;
}

function size (bytes) {
  if (!(bytes > 0)) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

/**
 * @param chat    { title, origin }
 * @param rows    messages oldest first: { role, text, date, attachments: [{ name, size }] }
 * @param opts    { botName, now }
 */
export function chatMarkdown (chat, rows, { botName = 'Suslik', now = Math.floor(Date.now() / 1000) } = {}) {
  const out = [`# ${String(chat.title || 'Chat').replace(/\s+/g, ' ').trim()}`, ''];
  const note = [`Exported from Suslik on ${stamp(now)} UTC.`];
  if (chat.origin === 'telegram') note.push('This conversation was started in Telegram.');
  out.push(`_${note.join(' ')}_`, '');
  for (const m of rows) {
    const who = m.role === 'user' ? 'You' : botName;
    const text = String(m.text || '').trim();
    const files = (m.attachments || []).filter((a) => a && a.name);
    if (!text && !files.length) continue;
    out.push('---', '', `**${who}** · ${stamp(m.date)}`, '');
    if (text) out.push(text, '');
    for (const a of files) {
      const s = size(a.size);
      out.push(`- 📎 ${a.name}${s ? ` (${s})` : ''}`);
    }
    if (files.length) out.push('');
  }
  return out.join('\n').replace(/\n{3,}/g, '\n\n').trimEnd() + '\n';
}
