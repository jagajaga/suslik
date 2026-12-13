// SPDX-License-Identifier: AGPL-3.0-only
// The "More features" step: the optional keys the assistant's features use, what each unlocks,
// where to get it, and what stays off without it. Pure; services-step.js draws it.
//
// Every key here is one the installed stack reads (scripts/stack-init.py SCOPES, the scheduler's
// secrets.env); the names are the gate's (Gate/Encode.lean FeatureKey.envName), the server's
// (stack/setup/status.py FEATURE_KEYS) and the wire's (wire.js FEATURE_KEY_CODES), and
// test/keys.test.mjs keeps the four lists equal, but for KEYS_NOT_ASKED. A key goes only to the new server: the gate sends
// it in its own request (POST /setup/keys) once the server asks, never in the cloud-init.
//
// Features that need a sign-in no key can replace (a phone login, a Google consent screen) are
// `later` lines: where in the Suslik app to connect them once the server is up, never a field and
// never a command (the person may never have seen a terminal; test/no-commands.test.mjs).
import { menu } from './paths.js';

// Where the apps connect accounts and set keys (Settings ▸ Connections and Settings ▸ Secrets in
// suslik-android and suslik-mac; the server side is suslik/src/connect.js).
export const APP_CONNECTIONS = menu('Settings', 'Connections');
export const APP_SECRETS = menu('Settings', 'Secrets');
export const KEYS_ADD_LATER = `Add or change a key later in the Suslik app: ${APP_SECRETS}.`;

export const KEY_GROUPS = [
  {
    id: 'voice',
    title: 'Voice',
    blurb: 'Speaker names in voice notes and read-aloud',
    keys: [
      {
        name: 'ELEVENLABS_API_KEY',
        label: 'ElevenLabs API key',
        unlocks: 'Voice notes transcribed with who said what, and replies read aloud in the app.',
        link: 'https://elevenlabs.io/app/settings/api-keys',
        linkText: 'Get one at ElevenLabs',
        skip: 'Skip it and voice notes have no speaker names, and the app reads aloud with the phone\'s own voice.',
      },
    ],
    later: [],
  },
  {
    id: 'google',
    title: 'Gmail and Calendar',
    blurb: 'Your mail and calendar, through your own Google app',
    keys: [
      {
        name: 'GOOGLE_OAUTH_CLIENT_ID',
        label: 'Google OAuth client ID',
        unlocks: 'Lets the assistant read your mail and calendar through a Google app of your own.',
        link: 'https://console.cloud.google.com/apis/credentials',
        linkText: 'Create a Desktop OAuth client in Google Cloud',
        skip: 'Skip it and Gmail and Calendar stay off.',
        pair: 'GOOGLE_OAUTH_CLIENT_SECRET',
      },
      {
        name: 'GOOGLE_OAUTH_CLIENT_SECRET',
        label: 'Google OAuth client secret',
        unlocks: 'The secret that comes with the client ID above.',
        link: null,
        linkText: null,
        skip: null,
        pair: 'GOOGLE_OAUTH_CLIENT_ID',
      },
    ],
    later: [
      `Then connect your Google account in the Suslik app: ${menu('Settings', 'Connections', 'Gmail and Calendar')}. Google asks for your consent in the browser; a key cannot replace it.`,
    ],
  },
  {
    id: 'travel',
    title: 'Flight search',
    blurb: 'Live and cached flight prices',
    keys: [
      {
        name: 'SERPAPI_KEY',
        label: 'SerpApi key',
        unlocks: 'Live Google Flights prices when you ask the assistant for flights.',
        link: 'https://serpapi.com/manage-api-key',
        linkText: 'Get one at SerpApi (100 free searches a month)',
        skip: 'Skip it and the assistant cannot look up live flight prices.',
      },
      {
        name: 'TRAVELPAYOUTS_TOKEN',
        label: 'Travelpayouts API token',
        unlocks: 'Cheapest-day calendars from Aviasales\' price cache.',
        link: 'https://app.travelpayouts.com/profile/api-token',
        linkText: 'Get one at Travelpayouts',
        skip: 'Skip it and there are no cheapest-day calendars.',
      },
    ],
    later: [],
  },
  {
    id: 'meetings',
    title: 'Meeting notes',
    blurb: 'Meetings Fireflies recorded, as notes',
    keys: [
      {
        name: 'FIREFLIES_API_KEY',
        label: 'Fireflies API key',
        unlocks: 'Lets your server read the meetings Fireflies recorded.',
        link: 'https://app.fireflies.ai/integrations/custom/fireflies',
        linkText: `Get it in Fireflies: ${menu('Integrations', 'Fireflies API')}`,
        skip: 'Skip it and Fireflies meetings are not imported.',
      },
    ],
    later: [],
  },
  {
    id: 'imports',
    title: 'Chat imports',
    blurb: 'WhatsApp and Telegram history in your notes',
    keys: [
      {
        name: 'WHATSAPP_DECRYPTION_KEY',
        label: 'WhatsApp backup key (64 characters)',
        unlocks: 'Decrypts your WhatsApp backup so your chats become notes.',
        link: null,
        linkText: null,
        where: `On your phone: ${menu('WhatsApp', 'Settings', 'Chats', 'Chat backup', 'End-to-end encrypted backup')}.`,
        skip: 'Skip it and WhatsApp chats are not imported.',
        hexChars: 64,
      },
      {
        name: 'TG_API_ID',
        label: 'Telegram api_id',
        unlocks: 'Lets the Telegram backup fetch your contacts and media.',
        link: 'https://my.telegram.org/apps',
        linkText: `Get it at ${menu('my.telegram.org', 'API development tools')}`,
        skip: 'Skip it and the Telegram backup has no contacts or media.',
        pair: 'TG_API_HASH',
        numeric: true,
      },
      {
        name: 'TG_API_HASH',
        label: 'Telegram api_hash',
        unlocks: 'The hash that comes with the api_id above.',
        link: null,
        linkText: null,
        skip: null,
        pair: 'TG_API_ID',
      },
      {
        name: 'DEEPSEEK_API_KEY',
        label: 'DeepSeek API key',
        unlocks: 'Reads facts out of imported chats and mail for less.',
        link: 'https://platform.deepseek.com/api_keys',
        linkText: 'Get one at DeepSeek',
        skip: 'Skip it and imports use your main AI key.',
      },
    ],
    later: [
      `Both imports are optional; nothing is imported until you turn one on in the Suslik app (${APP_CONNECTIONS}).`,
      `Telegram: import your Telegram chats into Suslik's memory. Suslik signs in as one more device on your account; you can remove it anytime in ${menu('Telegram', 'Settings', 'Devices')}.`,
      "WhatsApp: import your WhatsApp chats from your Google Drive backup into Suslik's memory. Needs your backup's 64-character key and a Google sign-in; nothing is sent to WhatsApp.",
    ],
  },
  {
    id: 'later',
    title: 'Connect later in the app',
    blurb: 'Sign-ins that no key can replace',
    keys: [],
    later: [
      `Telegram bot chat: make a bot with @BotFather, then paste its token in the Suslik app: ${menu('Settings', 'Connections', 'Telegram bot')}, and send the bot a message.`,
      `Tailscale: switch it on in the Suslik app, ${menu('Settings', 'Connections', 'Tailscale')}, then sign in to Tailscale.`,
    ],
  },
];

export const KEY_NAMES = KEY_GROUPS.flatMap((g) => g.keys.map((k) => k.name));

// Keys the gate, the wire and the server still take, but the page does not ask for. None now: FIREFLIES_API_KEY is
// asked on the services step (services.js `fireflies`), which leaves the meetings module's steps in the app's Inbox.
export const KEYS_NOT_ASKED = [];

// What the page fills in itself and sends with the keys, never typed: the services the person chose to finish in the
// app (services.js CONNECT_IN_APP: their ids joined with "."). The gate, the wire and the server take it as a key.
export const KEYS_MADE = ['CONNECT_IN_APP'];

const KEY_BY_NAME = Object.fromEntries(KEY_GROUPS.flatMap((g) => g.keys.map((k) => [k.name, k])));

/** A key's spec as KEY_GROUPS has it (label, link, where, pair, ...), or null. */
export function keySpec(name) {
  return Object.hasOwn(KEY_BY_NAME, name) ? KEY_BY_NAME[name] : null;
}

// The gate's featureByte (Gate/Wire.lean): [A-Za-z0-9_.:/+=-], 1-512 bytes.
const KEYS_VALUE_RE = new RegExp('^[A-Za-z0-9_.:/+=-]{1,512}$');
const KEYS_SPACES_RE = new RegExp('[\\s-]+', 'g');
const KEYS_NUMBER_RE = new RegExp('^[0-9]{1,12}$');

/** What the user typed, as it is sent: surrounding space dropped; the WhatsApp key's spaces and dashes too, and its
 * letters (0-9, a-f, as WhatsApp shows them) lower-case, as the server keeps it (selfadmin/secret_formats.py). */
export function keyValue(name, text) {
  const t = typeof text === 'string' ? text.trim() : '';
  return KEY_BY_NAME[name]?.hexChars ? t.replace(KEYS_SPACES_RE, '').toLowerCase() : t;
}

// values: { NAME: text }. given: the names with a value, in KEY_NAMES order; errors: a message per
// name filled in wrongly or missing its pair; ready: no errors (every key is optional).
export function keysModel(values = {}) {
  const errors = {};
  const given = [];
  for (const name of KEY_NAMES) {
    const k = KEY_BY_NAME[name];
    const v = keyValue(name, values[name]);
    if (v === '') continue;
    given.push(name);
    if (k.hexChars && !new RegExp(`^[0-9a-f]{${k.hexChars}}$`).test(v)) errors[name] = `That is not a ${k.hexChars}-character key (0-9, a-f).`;
    else if (k.numeric && !KEYS_NUMBER_RE.test(v)) errors[name] = 'The api_id is a number.';
    else if (!KEYS_VALUE_RE.test(v)) errors[name] = 'A key has only letters, digits and _ . : / + = -';
  }
  for (const name of given) {
    const pair = KEY_BY_NAME[name].pair;
    if (pair && !given.includes(pair) && !errors[name]) errors[pair] = `Needed with the ${KEY_BY_NAME[name].label}.`;
  }
  return { given, errors, ready: Object.keys(errors).length === 0 };
}

/** The gate events for the keys: each one as a secret, then SETUP_KEYS when there is any. */
export function keyEvents(values = {}) {
  const m = keysModel(values);
  if (!m.ready) throw new Error('the keys are not ready: ' + Object.keys(m.errors).join(', '));
  const events = m.given.map((name) => ({ kind: 'setSecret', key: name, value: keyValue(name, values[name]) }));
  if (events.length) events.push({ kind: 'setAnswer', key: 'setupKeys', value: 'yes' });
  return events;
}

/** How many of a group's keys have a value. */
export function groupCount(group, values = {}) {
  return group.keys.filter((k) => { const name = k.name; return keyValue(name, values[name]) !== ''; }).length;
}

/**
 * For the done screen: the features still off, from the server's `features_off` (the key names it
 * has no value for), grouped as the step shows them. Each: { title, keys: [label], skip }.
 */
export function featuresOff(namesOff) {
  if (!Array.isArray(namesOff)) return [];
  const off = new Set(namesOff.filter((n) => typeof n === 'string'));
  // Chat imports is never "off": its keys only add to the imports, which are turned on in the app (DONE_HISTORY_TEXT).
  return KEY_GROUPS.filter((g) => g.id !== 'imports' && g.keys.some((k) => off.has(k.name))).map((g) => ({
    title: g.title,
    keys: g.keys.filter((k) => off.has(k.name)).map((k) => k.name),
  }));
}

/** The data-testid of a key's field. */
export function keyTestId(name) {
  return 'more-key-' + name.toLowerCase().replaceAll('_', '-');
}
