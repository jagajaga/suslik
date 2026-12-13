// SPDX-License-Identifier: AGPL-3.0-only

// What a first run leaves off, said once in the Inbox at start-up so nothing is half-working in silence.

export const GRAPH_SMALL_MACHINE = 'This server has too little memory to run Suslik\'s long-term memory: it needs 4 GB of memory or more.';
export const GRAPH_NO_KEY = 'Long-term memory reads facts out of your notes with an Anthropic or OpenAI API key, or a Claude subscription; a ChatGPT subscription cannot be used for it. Add a key in the app: Settings ▸ Secrets, Anthropic API key (or OpenAI API key).';

// The setup page's "More features" keys (setup/src/keys.js), by the feature each turns on. The Fireflies key is passed
// over: meeting notes are a module switched on in Settings ▸ Connections, which asks for its keys itself.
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

// The services the owner chose to finish in the app on the setup page's "Connect your services" step (its ids:
// setup/src/services.js IN_APP, which a test keeps equal; CONNECT_IN_APP, then scripts/setup_boot.py
// SETUP_CONNECT_IN_APP). Each becomes an Inbox item "Finish connecting X" that opens that connection's page in the apps
// (suslik://settings/<page>, the pages the apps open: connections-<id> for Settings ▸ Connections' own, ext-<id> for a
// service of the catalog, google-setup for Google's guided setup). Services one page connects together (Gmail,
// Calendar and Contacts are one Google sign-in) share one item. Ids the server does not know are passed over.
export const CONNECT_IN_APP = {
  gmail: { title: 'Gmail', target: 'suslik://settings/google-setup', how: 'Sign in with Google there; Gmail, Calendar and Contacts are one sign-in.' },
  calendar: { title: 'Google Calendar', target: 'suslik://settings/google-setup', how: 'Sign in with Google there; Gmail, Calendar and Contacts are one sign-in.' },
  contacts: { title: 'Google Contacts', target: 'suslik://settings/google-setup', how: 'Sign in with Google there; Gmail, Calendar and Contacts are one sign-in.' },
  drive: { title: 'Google Drive', target: 'suslik://settings/ext-google-drive', how: 'Once Google is linked, allow Drive there.' },
  maps: { title: 'Google Maps Timeline', target: 'suslik://settings/memory-import', how: 'Export your Timeline on your phone and send the file to the assistant; the Memory page says how.' },
  telegram: { title: 'Telegram account', target: 'suslik://settings/connections-telegram', how: 'Sign in to Telegram there; Suslik signs in as one more device.' },
  whatsapp: { title: 'WhatsApp', target: 'suslik://settings/connections-whatsapp', how: 'Sign in to the Google account your WhatsApp backs up to there.' },
  bot: { title: 'Telegram bot', target: 'suslik://settings/connections-bot', how: 'Make a bot with @BotFather and paste its token there.' },
  slack: { title: 'Slack', target: 'suslik://settings/ext-slack', how: 'Make the Slack app from the link there and paste its token.' },
  oura: { title: 'Oura', target: 'suslik://settings/ext-oura', how: 'Sign in to Oura there.' },
  garmin: { title: 'Garmin', target: 'suslik://settings/ext-garmin', how: 'Sign in to Garmin Connect there.' },
  tailnet: { title: 'Tailscale', target: 'suslik://settings/connections-tailnet', how: 'Switch it on there, then sign in to Tailscale.' },
  fireflies: { title: 'Fireflies', target: 'suslik://settings/connections', how: 'Switch meeting notes on there; your Fireflies key is saved. Meeting notes also need an ElevenLabs key and an Anthropic API key.' },
  // Modules the apps cannot add yet (setup/src/services.js `guide`): the item opens the guide to adding it on the server.
  obsidian: { title: 'Obsidian sync', guide: true, target: 'https://github.com/jagajaga/suslik/blob/main/docs/modules/sync.md', how: 'Its bridge has no licence from its author: adding it is your decision.' },
  linkedin: { title: 'LinkedIn', guide: true, target: 'https://github.com/jagajaga/suslik/blob/main/docs/examples/owner-modules/linkedin/README.md', how: "LinkedIn's terms do not allow automated access, so your account takes that risk." },
  logins: { title: 'Password manager', guide: true, target: 'https://github.com/jagajaga/suslik/blob/main/docs/modules/logins.md', how: 'It signs in with your saved logins, and pays or books only after you approve with a code.' },
};

function joinNames (names) {
  return names.length < 2 ? names.join('') : `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`;
}

/** The Inbox items for the services to finish in the app: one per page, in the order chosen. */
export function connectNotices (ids = []) {
  const byTarget = new Map();
  for (const id of ids) {
    if (!Object.hasOwn(CONNECT_IN_APP, id)) continue;
    const c = CONNECT_IN_APP[id];
    const group = byTarget.get(c.target) || { ids: [], titles: [], how: c.how, guide: Boolean(c.guide) };
    if (!group.ids.includes(id)) { group.ids.push(id); group.titles.push(c.title); }
    byTarget.set(c.target, group);
  }
  return [...byTarget].map(([target, g]) => ({
    title: `Finish connecting ${joinNames(g.titles)}`,
    body: g.guide
      ? `On the setup page you chose to connect ${joinNames(g.titles)}. The apps cannot add it yet: it is added on your server. Tap to open its guide. ${g.how}`
      : `On the setup page you chose to connect ${joinNames(g.titles)} in the app. Tap to open its page. ${g.how}`,
    kind: 'setup',
    priority: 'normal',
    target,
    dedupe: `setup-connect-${g.ids.join('-')}`,
  }));
}

/** Inbox items for what is off, and for the services to finish in the app: { title, body, kind: 'setup', priority,
 * target?, dedupe }. Empty when everything is on and nothing was left for the app. */
export function setupNotices ({ graphState = 'on', featuresOff = [], connectInApp = [] } = {}) {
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
  out.push(...connectNotices(connectInApp));
  return out;
}

/**
 * Sends each notice once, ever: an owner row with the notice's dedupe key, dismissed or old, means it was already said.
 * (The inbox's own dedupe only covers live items from the last day.) A failure to send one is logged and does not stop the rest.
 * The Inbox takes a few items a minute (inbox.js limits): what it refuses for that (429) is sent again a minute later,
 * by `later` (a timer that does not hold the process), so a long list of services to finish in the app all arrive.
 */
export async function sendSetupNotices ({ inbox, notify, setup, userId = 1, log = () => {}, later = laterTimer, tries = 5 }) {
  await sendNotices({ inbox, notify, userId, log, later, tries }, setupNotices(setup));
}

const RETRY_MS = 61_000;

function laterTimer (fn, ms) {
  const t = setTimeout(fn, ms);
  t.unref?.();
}

async function sendNotices (ctx, notices) {
  const { inbox, notify, userId, log, later, tries } = ctx;
  const again = [];
  for (const notice of notices) {
    const { dedupe, ...n } = notice;
    try {
      const said = inbox.db.prepare('SELECT 1 FROM inbox WHERE user_id = ? AND dedupe_key = ? LIMIT 1').get(userId, dedupe);
      if (said) continue;
      await notify(userId, { ...n, dedupeKey: dedupe });
    } catch (e) {
      if (e?.status === 429 && tries > 1) again.push(notice);
      else log(`setup notice ${dedupe} failed: ${e.message}`);
    }
  }
  if (again.length) later(() => { sendNotices({ ...ctx, tries: tries - 1 }, again).catch((e) => log(`setup notices failed: ${e.message}`)); }, RETRY_MS);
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
