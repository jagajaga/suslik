// SPDX-License-Identifier: AGPL-3.0-only

// What a first run leaves off, said once in the Inbox at start-up so nothing is half-working in silence.

export const GRAPH_SMALL_MACHINE = 'This server has too little memory to run Suslik\'s long-term memory: it needs 4 GB of memory or more.';
export const GRAPH_NO_KEY = 'Long-term memory reads facts out of your notes with an Anthropic or OpenAI API key, or a Claude subscription; a ChatGPT subscription cannot be used for it. Add a key in the app: Settings ▸ Secrets, Anthropic API key (or OpenAI API key).';

// The setup page's "More features" keys (setup/src/keys.js), by the feature each turns on. Meeting notes are not one:
// a server the page sets up cannot switch them on (docs/modules/meetings.md), so nothing here offers them, and the
// Fireflies key setup always reports as not given is passed over.
export const FEATURE_NAMES = {
  ELEVENLABS_API_KEY: 'speaker names in voice notes and read-aloud',
  GOOGLE_OAUTH_CLIENT_ID: 'Gmail and Calendar',
  GOOGLE_OAUTH_CLIENT_SECRET: 'Gmail and Calendar',
  SERPAPI_KEY: 'live flight prices',
  TRAVELPAYOUTS_TOKEN: 'cheapest-day flight calendars',
  WHATSAPP_DECRYPTION_KEY: 'WhatsApp import',
  TG_API_ID: 'Telegram contacts and media in the backup',
  TG_API_HASH: 'Telegram contacts and media in the backup',
  DEEPSEEK_API_KEY: 'cheaper fact reading for imports',
};

/** Inbox items for what is off: { title, body, kind: 'setup', priority, dedupe }. Empty when everything is on. */
export function setupNotices ({ graphState = 'on', featuresOff = [] } = {}) {
  const out = [];
  if (graphState !== 'on') {
    out.push({
      title: 'Your knowledge graph is off',
      body: graphState === 'off-small-machine' ? GRAPH_SMALL_MACHINE : GRAPH_NO_KEY,
      kind: 'setup',
      priority: 'normal',
      dedupe: 'setup-graph-off',
    });
  }
  const off = featuresOff.filter((k) => Object.hasOwn(FEATURE_NAMES, k));
  if (off.length) {
    const features = [...new Set(off.map((k) => FEATURE_NAMES[k]))];
    out.push({
      title: 'Some features are off',
      body: `Setup was not given their keys, so these stay off: ${features.join('; ')}. ` +
        'Add a key in the app: Settings ▸ Secrets. Gmail and Calendar, WhatsApp and Telegram are then ' +
        'connected in Settings ▸ Connections.',
      kind: 'setup',
      priority: 'normal',
      dedupe: 'setup-features-off',
    });
  }
  return out;
}

/**
 * Sends each notice once, ever: an owner row with the notice's dedupe key, dismissed or old, means it was already said.
 * (The inbox's own dedupe only covers live items from the last day.) A failure to send one is logged and does not stop the rest.
 */
export async function sendSetupNotices ({ inbox, notify, setup, userId = 1, log = () => {} }) {
  for (const { dedupe, ...n } of setupNotices(setup)) {
    try {
      const said = inbox.db.prepare('SELECT 1 FROM inbox WHERE user_id = ? AND dedupe_key = ? LIMIT 1').get(userId, dedupe);
      if (said) continue;
      await notify(userId, { ...n, dedupeKey: dedupe });
    } catch (e) { log(`setup notice ${dedupe} failed: ${e.message}`); }
  }
}

// Backups that need the owner, said in the Inbox until they are done: no place for backups yet (the Linux setup's
// default is "later, in the app"), or a backup key nobody has confirmed saving (scripts/backup_key.py confirmed_at;
// the setup page and the terminal show the key once). Read from the connector's backup summary (extensions.js
// shapeOverview, scripts/backup_page.py summary).
export const BACKUPS_OFF = {
  title: 'Backups are off',
  body: 'Nothing on this server is backed up yet. Choose where backups go in the app: Settings ▸ Backups.',
  dedupe: 'backup-off',
};
export const BACKUP_KEY_UNCONFIRMED = {
  title: 'Save your backup key',
  body: 'Without the backup key nobody can read your backups, not even you. Open Settings ▸ Backups, save the key ' +
    'somewhere safe (a password manager is best) and confirm it there. This reminder stops once it is confirmed.',
  dedupe: 'backup-key-unconfirmed',
};
// A dismissed reminder comes back after this long while the thing is still not done.
export const BACKUP_REMIND_MS = 3 * 86_400_000;
export const BACKUP_CHECK_MS = 6 * 3_600_000;

/** Which reminder the backup summary calls for: BACKUPS_OFF, BACKUP_KEY_UNCONFIRMED or null. An older connector (no
 * `destination` in its summary) or none at all calls for nothing: never a reminder from what is not known. */
export function backupReminder (backup) {
  if (!backup || typeof backup !== 'object' || !('destination' in backup)) return null;
  if (!backup.destination) return BACKUPS_OFF;
  if (backup.keyConfirmed !== true && backup.canConfirmKey === true && !backup.keyProblem) return BACKUP_KEY_UNCONFIRMED;
  return null;
}

/**
 * Reminds the owner of the backup reminder that applies (backupReminder): never while one is still in the Inbox, and
 * again only BACKUP_REMIND_MS after the last was made or dismissed; dismisses the other's (and its own, once done). `readBackup` returns the
 * connector's raw backup summary (undefined: unknown). Never throws: a failure is logged.
 */
export async function remindBackups ({ inbox, notify, readBackup, userId = 1, log = () => {} }) {
  try {
    const raw = await readBackup();
    if (raw === undefined) return null;
    const want = backupReminder(raw);
    const nowS = inbox.now();
    for (const r of [BACKUPS_OFF, BACKUP_KEY_UNCONFIRMED]) {
      if (r === want) continue;
      inbox.db.prepare('UPDATE inbox SET dismissed_at = ? WHERE user_id = ? AND dedupe_key = ? AND dismissed_at IS NULL')
        .run(nowS, userId, r.dedupe);
    }
    if (!want) return null;
    const live = inbox.db.prepare('SELECT 1 FROM inbox WHERE user_id = ? AND dedupe_key = ? AND dismissed_at IS NULL LIMIT 1').get(userId, want.dedupe);
    const since = nowS - Math.floor(BACKUP_REMIND_MS / 1000);
    const recent = inbox.db.prepare(`SELECT 1 FROM inbox WHERE user_id = ? AND dedupe_key = ? AND (created_at > ? OR dismissed_at > ?)
      LIMIT 1`).get(userId, want.dedupe, since, since);
    if (live || recent) return null;
    await notify(userId, { title: want.title, body: want.body, kind: 'setup', priority: 'normal', dedupeKey: want.dedupe });
    return want.dedupe;
  } catch (e) {
    log(`backup reminder failed: ${e.message}`);
    return null;
  }
}
