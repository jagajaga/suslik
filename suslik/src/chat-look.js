// SPDX-License-Identifier: AGPL-3.0-only

// How a chat looks in the app's list: the title it shows and its avatar (emoji on a category
// colour, or a generated picture). No imports, so db.js can use it without a cycle; the logic
// that fills these columns lives in naming.js and avatars.js.

/** Fixed category list the namer picks from; each has one calm, dark-theme friendly colour. */
export const CATEGORY_COLORS = {
  mail: '#2F6497',
  fundraising: '#2B7A62',
  meetings: '#6A4F9C',
  legal: '#7A5F35',
  travel: '#1F7F8F',
  code: '#3E4F86',
  finance: '#3A7D45',
  health: '#A2434F',
  home: '#9A6232',
  learning: '#A67A1E',
  writing: '#844F87',
  research: '#2F6F7E',
  shopping: '#A2533C',
  personal: '#925171',
  other: '#56626F',
};
export const CATEGORIES = Object.keys(CATEGORY_COLORS);

/** The bot's main session: a fixed avatar, never renamed or redrawn per topic. */
export const MAIN_LOOK = { emoji: '🐿️', category: 'other', color: '#8A6A45' };
export const DEFAULT_EMOJI = '💬';

/** Columns on `chats` added for naming and avatars (db.js adds the missing ones on start). */
export const CHAT_LOOK_COLUMNS = [
  ['auto_title', "TEXT NOT NULL DEFAULT ''"],      // LLM title ('' = none yet / naming failed)
  ['emoji', "TEXT NOT NULL DEFAULT ''"],           // LLM emoji
  ['category', "TEXT NOT NULL DEFAULT ''"],        // one of CATEGORIES
  ['named_at', 'INTEGER NOT NULL DEFAULT 0'],      // when naming succeeded (0 = not yet)
  ['naming_tries', 'INTEGER NOT NULL DEFAULT 0'],  // failed naming attempts (gives up after a few)
  ['title_locked', 'INTEGER NOT NULL DEFAULT 0'],  // 1 = the user named the chat himself
  ['custom_emoji', "TEXT NOT NULL DEFAULT ''"],    // emoji the user picked
  ['avatar_mode', "TEXT NOT NULL DEFAULT 'auto'"], // auto (picture when titled) | emoji (no picture)
  ['avatar_file_id', 'TEXT'],                      // files.id of the picture (origin 'avatar')
  ['avatar_title', "TEXT NOT NULL DEFAULT ''"],    // the title the current picture was drawn for
  ['avatar_version', 'INTEGER NOT NULL DEFAULT 0'], // bumped on every avatar change (cache-busting)
];

export function isMainChat (row) {
  return String(row?.session_key || '').endsWith(':main');
}

/** Title shown: the user's own if he renamed the chat, else the LLM's, else the derived one. */
export function displayTitle (row) {
  if (isMainChat(row) || row.title_locked) return row.title;
  return row.auto_title || row.title;
}

/** A title worth drawing a picture for (a user title or an LLM one, not a first-line guess). */
export function meaningfulTitle (row) {
  if (row.title_locked) return String(row.title || '').trim();
  return String(row.auto_title || '').trim();
}

/** `avatar` in the chat JSON (docs/API.md). */
export function avatarJson (row) {
  if (isMainChat(row)) {
    return { ...MAIN_LOOK, fileId: row.avatar_file_id || null, version: row.avatar_version || 0 };
  }
  const category = CATEGORY_COLORS[row.category] ? row.category : 'other';
  return {
    emoji: row.custom_emoji || row.emoji || DEFAULT_EMOJI,
    category,
    color: CATEGORY_COLORS[category],
    fileId: row.avatar_mode === 'emoji' ? null : (row.avatar_file_id || null),
    version: row.avatar_version || 0,
  };
}
