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
    const group = byTarget.get(c.target) || { ids: [], titles: [], how: c.how };
    if (!group.ids.includes(id)) { group.ids.push(id); group.titles.push(c.title); }
    byTarget.set(c.target, group);
  }
  return [...byTarget].map(([target, g]) => ({
    title: `Finish connecting ${joinNames(g.titles)}`,
    body: `On the setup page you chose to connect ${joinNames(g.titles)} in the app. Tap to open its page. ${g.how}`,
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
