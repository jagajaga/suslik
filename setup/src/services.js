// SPDX-License-Identifier: AGPL-3.0-only
// The "Connect your services" step: every service Suslik connects to, one by one, each with its own Connect and its own
// Skip (there is no "skip all": the owner asked to go through them). Pure; services-step.js draws it.
//
// How each one connects, the most a setup page can do for it:
// - `key`: a key (or two) typed here, checked live where the gate can (checkKey) and by its shape otherwise; it goes
//   to the new server with the other keys (keys.js names them), and the server's Settings ▸ Secrets shows it set, so
//   the feature is on from the start. ElevenLabs, DeepSeek, flight search.
// - `app`: a sign-in only the app can do (a phone login, a QR code, a token pasted where its account is chosen). Its
//   keys, if it needs some first (Telegram's api_id, WhatsApp's backup key), are typed here; Connect then records it
//   in CONNECT_IN_APP, and the server leaves one Inbox item "Finish connecting X" that opens its page in the app
//   (suslik/src/setup-notices.js CONNECT_IN_APP, which a test keeps equal to IN_APP below).
// - `google`: Gmail, Calendar, Contacts and Drive share one Google sign-in, through the owner's own Google OAuth client (typed
//   here). Once the new server is up and has the client, it publishes a one-time link (status
//   result.connect_links.google, suslik/src/connect.js registerGoogleSetupLink) that the page offers as "Sign in with
//   Google": it opens Google's consent in a new tab, with the server's own redirect, authorised by the link, never by
//   the setup code. The service is recorded in CONNECT_IN_APP too, so the app's Inbox still leads there if the
//   person closes the tab first; the app's Google page then shows it connected.
//
// - `guide`: a module the apps cannot add yet (it is added on the server, by its guide): Obsidian sync, LinkedIn (a
//   module the owner installs for themself) and the password manager. Connect records it in CONNECT_IN_APP too, and
//   the Inbox item opens its guide (setup-notices.js CONNECT_IN_APP, `guide`). The page names no command (no-commands
//   test): the guide does.
//
// Every connector of the catalog (connectors/catalog), every module of the installer that connects an account of the
// owner's (scripts/installer.py MODULES) and the owner-module example (docs/examples/owner-modules) is here: a test
// (test/services.test.mjs) fails when one is added there and not here.
import { keySpec, keysModel, keyValue } from './keys.js';
import { menu } from './paths.js';

export const CONNECT_IN_APP_KEY = 'CONNECT_IN_APP';
export const SERVICE_STATES = ['todo', 'connected', 'skipped', 'in-app'];
// The keys the gate can check live with the provider (api.checkKey); the rest are checked by their shape only.
export const CHECKED_KEYS = ['ELEVENLABS_API_KEY', 'DEEPSEEK_API_KEY', 'FIREFLIES_API_KEY'];
export const GOOGLE_CLIENT_KEYS = ['GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET'];
const SERVICES_APP_CONNECTIONS = menu('Settings', 'Connections');
// Where each `guide` service's guide is (setup-notices.js says the same; a test keeps them equal).
const SERVICES_DOCS = 'https://github.com/jagajaga/suslik/blob/main/docs/';

// Each group: { id, title, blurb, shared: keys typed once for the group, services: [...] }. Each service: { id, title,
// blurb, how: 'key' | 'app' | 'google' | 'guide', keys: [names] (all needed, or one of them with anyKey), where (the
// app's place), guide (`guide` only: its guide's address) }.
export const SERVICE_GROUPS = [
  {
    id: 'google',
    title: 'Google',
    blurb: 'One sign-in for Gmail, Calendar, Contacts and Drive. Connecting all requests mail management, calendar edits, read-only contacts and full Drive access. You can also choose services below.',
    shared: GOOGLE_CLIENT_KEYS,
    services: [
      { id: 'gmail', title: 'Gmail', blurb: 'The assistant reads, searches and drafts your mail.', how: 'google', keys: GOOGLE_CLIENT_KEYS,
        where: menu('Settings', 'Connections', 'Google') },
      { id: 'calendar', title: 'Google Calendar', blurb: 'Your events, and new ones when you ask.', how: 'google', keys: GOOGLE_CLIENT_KEYS,
        where: menu('Settings', 'Connections', 'Google') },
      { id: 'contacts', title: 'Google Contacts', blurb: 'Names and numbers, so people are known by name.', how: 'google', keys: GOOGLE_CLIENT_KEYS,
        where: menu('Settings', 'Connections', 'Google') },
      { id: 'drive', title: 'Google Drive', blurb: 'Includes Docs, Sheets and Slides. With fewer than four services, finish Drive in the app.', how: 'app', keys: GOOGLE_CLIENT_KEYS,
        where: menu('Settings', 'Connections', 'Google Drive') },
      { id: 'maps', title: 'Google Maps Timeline', blurb: 'Where you have been, as trips and places in your memory, from a Timeline export you send.', how: 'app', keys: [],
        where: menu('Memory', 'Location') },
    ],
  },
  {
    id: 'chats',
    title: 'Chats',
    blurb: 'Your chat history in your notes, and the assistant in your chats.',
    shared: [],
    services: [
      { id: 'telegram', title: 'Telegram account', blurb: "Your Telegram chats in Suslik's memory. Suslik signs in as one more device on your account.",
        how: 'app', keys: ['TG_API_ID', 'TG_API_HASH'], where: menu('Settings', 'Connections', 'Telegram account') },
      { id: 'whatsapp', title: 'WhatsApp', blurb: 'Your WhatsApp chats from their Google Drive backup; nothing is sent to WhatsApp.',
        how: 'app', keys: ['WHATSAPP_DECRYPTION_KEY'], where: menu('Settings', 'Connections', 'WhatsApp') },
      { id: 'bot', title: 'Telegram bot', blurb: 'Talk to the assistant in Telegram too, through a bot you make with @BotFather.',
        how: 'app', keys: [], where: menu('Settings', 'Connections', 'Telegram bot') },
      { id: 'slack', title: 'Slack', blurb: 'Search and read your Slack; it writes only after you approve the text.',
        how: 'app', keys: [], where: menu('Settings', 'Connections', 'Slack') },
    ],
  },
  {
    id: 'health',
    title: 'Health',
    blurb: 'Sleep, workouts and a daily health report.',
    shared: [],
    services: [
      { id: 'oura', title: 'Oura', blurb: 'Your sleep, HRV and readiness.', how: 'app', keys: [], where: menu('Settings', 'Connections', 'Oura') },
      { id: 'garmin', title: 'Garmin', blurb: 'Your workouts, steps and sleep from Garmin Connect.', how: 'app', keys: [], where: menu('Settings', 'Connections', 'Garmin') },
    ],
  },
  {
    id: 'voice',
    title: 'Voice',
    blurb: 'Speaker names in voice notes, and replies read aloud.',
    shared: [],
    services: [
      { id: 'elevenlabs', title: 'ElevenLabs', blurb: 'Voice notes transcribed with who said what, and replies read aloud in the app.',
        how: 'key', keys: ['ELEVENLABS_API_KEY'] },
    ],
  },
  {
    id: 'travel',
    title: 'Travel',
    blurb: 'Flight prices when you ask for flights.',
    shared: [],
    services: [
      { id: 'flights', title: 'Flight search', blurb: 'Live Google Flights prices (SerpApi) and cheapest-day calendars (Travelpayouts): one or both.',
        how: 'key', keys: ['SERPAPI_KEY', 'TRAVELPAYOUTS_TOKEN'], anyKey: true },
    ],
  },
  {
    id: 'ai',
    title: 'AI extras',
    blurb: 'A second AI for the bulk work.',
    shared: [],
    services: [
      { id: 'deepseek', title: 'DeepSeek', blurb: 'Reads facts out of imported chats and mail for less than your main AI.', how: 'key', keys: ['DEEPSEEK_API_KEY'] },
    ],
  },
  {
    id: 'meetings',
    title: 'Meetings',
    blurb: 'Recorded meetings, as notes you and the assistant can search.',
    shared: [],
    services: [
      { id: 'fireflies', title: 'Fireflies', blurb: 'Meetings the Fireflies bot recorded become meeting notes. Meeting notes also need an ElevenLabs key and an Anthropic API key.',
        how: 'app', keys: ['FIREFLIES_API_KEY'], where: menu('Settings', 'Connections', 'Meeting notes') },
    ],
  },
  {
    id: 'notes',
    title: 'Notes',
    blurb: 'Your notes on your own devices.',
    shared: [],
    services: [
      { id: 'obsidian', title: 'Obsidian sync', blurb: 'Your notes in Obsidian on every device, kept in step with the server by Self-hosted LiveSync. Its bridge has no licence from its author: adding it is your decision.',
        how: 'guide', keys: [], guide: `${SERVICES_DOCS}modules/sync.md` },
    ],
  },
  {
    id: 'accounts',
    title: 'Your accounts',
    blurb: 'Sites the assistant uses as you.',
    shared: [],
    services: [
      { id: 'linkedin', title: 'LinkedIn', blurb: "The assistant reads your LinkedIn and acts there when you ask, signed in as you. LinkedIn's terms do not allow automated access, so your account takes that risk.",
        how: 'guide', keys: [], guide: `${SERVICES_DOCS}examples/owner-modules/linkedin/README.md` },
      { id: 'logins', title: 'Password manager', blurb: 'The assistant signs in to sites with your saved logins (Proton Pass), and pays or books only after you approve with a code.',
        how: 'guide', keys: [], guide: `${SERVICES_DOCS}modules/logins.md` },
    ],
  },
  {
    id: 'network',
    title: 'Your computers',
    blurb: 'Reach a computer of yours from the assistant.',
    shared: [],
    services: [
      { id: 'tailnet', title: 'Tailscale', blurb: 'The assistant browses through a computer of yours, on your own Tailscale network.',
        how: 'app', keys: [], where: menu('Settings', 'Connections', 'Tailscale') },
    ],
  },
];

export const SERVICES = SERVICE_GROUPS.flatMap((g) => g.services.map((s) => ({ ...s, group: g.id })));
// The entries sharing the Google OAuth client can be selected in one go.
export const GOOGLE_SIGNIN_PARTS = SERVICES.filter((s) => s.group === 'google' && s.keys === GOOGLE_CLIENT_KEYS).map((s) => s.id);
const SERVICE_BY_ID = Object.fromEntries(SERVICES.map((s) => [s.id, s]));
// The ids CONNECT_IN_APP may carry: every service the app finishes (the server's own list, setup-notices.js).
export const IN_APP = SERVICES.filter((s) => s.how !== 'key').map((s) => s.id);

/** A service's spec, or null. */
export function serviceSpec(id) {
  return Object.hasOwn(SERVICE_BY_ID, id) ? SERVICE_BY_ID[id] : null;
}

/** What a key check said, as the page says it: the provider refused the key, or could not be asked. */
export function checkText(name, check) {
  const label = keySpec(name)?.label ?? name;
  if (check === 'bad') return `The ${label} was not accepted. Check it and paste it again.`;
  if (check === 'unknown') return `The ${label} could not be checked from here; your server checks it when it starts.`;
  return null;
}

// One service's keys: { given, errors, checking, notes, ready }. `ready`: every key it needs (or one, for anyKey) has a
// value of the right shape, none is being checked, and no check refused one.
function serviceKeys(s, values, checks) {
  const own = {};
  for (const name of s.keys) own[name] = values[name];
  const m = keysModel(own);
  const errors = {};
  const notes = {};
  let checking = false;
  for (const name of s.keys) {
    if (Object.hasOwn(m.errors, name)) { errors[name] = m.errors[name]; continue; }
    if (!m.given.includes(name) || !CHECKED_KEYS.includes(name)) continue;
    const c = checks[name];
    if (c === 'checking' || c === undefined) checking = true;
    else if (c === 'bad') errors[name] = checkText(name, 'bad');
    else if (c === 'unknown') notes[name] = checkText(name, 'unknown');
  }
  const given = s.keys.filter((name) => m.given.includes(name));
  const enough = s.anyKey ? given.length > 0 : given.length === s.keys.length;
  return { given, errors, notes, checking, ready: enough && !checking && Object.keys(errors).length === 0 };
}

/**
 * The step's whole state, pure. state: { decisions: { [id]: 'connect' | 'skip' }, values: { [KEY]: text },
 * checks: { [KEY]: 'checking' | 'ok' | 'bad' | 'unknown' } } (a checked key with no answer yet counts as checking).
 * Returns { services: [{ id, group, title, how, state, decision, connecting, checking, errors, notes, missing }], ready,
 * left: [ids still 'todo'], counts: { todo, connected, skipped, 'in-app' }, connectInApp: [ids], values: { KEY: value,
 * CONNECT_IN_APP? } }. A service is 'skipped' when skipped; 'connected' (a key service) or 'in-app' (one the app
 * finishes) once Connect was pressed and its keys are ready; 'todo' otherwise. `ready` when none is 'todo'. `values`
 * are what goes to the server: the keys of the services connected or finished in the app, as keys.js sends them, and
 * CONNECT_IN_APP when there is one to finish; nothing typed for a skipped service goes.
 */
export function servicesModel(state = {}) {
  const decisions = state.decisions ?? {};
  const values = state.values ?? {};
  const checks = state.checks ?? {};
  const services = SERVICES.map((s) => {
    const id = s.id;
    const decision = decisions[id] === 'connect' || decisions[id] === 'skip' ? decisions[id] : null;
    const k = serviceKeys(s, values, checks);
    let st = 'todo';
    if (decision === 'skip') st = 'skipped';
    else if (decision === 'connect' && k.ready) st = s.how === 'key' ? 'connected' : 'in-app';
    const missing = s.anyKey ? (k.given.length ? [] : [...s.keys]) : s.keys.filter((n) => !k.given.includes(n));
    return {
      id: s.id, group: s.group, title: s.title, how: s.how, state: st, decision,
      connecting: decision === 'connect' && st === 'todo', checking: decision === 'connect' && k.checking,
      errors: decision === 'connect' ? k.errors : {}, notes: decision === 'connect' ? k.notes : {}, missing,
    };
  });
  const counts = { todo: 0, connected: 0, skipped: 0, 'in-app': 0 };
  for (const s of services) { const st = s.state; counts[st] += 1; }
  const connectInApp = services.filter((s) => s.state === 'in-app').map((s) => s.id);
  const out = {};
  for (const s of services) {
    if (s.state !== 'connected' && s.state !== 'in-app') continue;
    const id = s.id;
    for (const name of SERVICE_BY_ID[id].keys) {
      const v = keyValue(name, values[name]);
      if (v !== '') out[name] = v;
    }
  }
  if (connectInApp.length) out[CONNECT_IN_APP_KEY] = connectInAppValue(connectInApp);
  return {
    services,
    ready: counts.todo === 0,
    left: services.filter((s) => s.state === 'todo').map((s) => s.id),
    counts,
    connectInApp,
    values: out,
  };
}

/** CONNECT_IN_APP's value: the ids, in the step's order, joined with "." (each is [a-z]+, so the gate's featureByte
 *  takes it). */
export function connectInAppValue(ids) {
  return IN_APP.filter((id) => ids.includes(id)).join('.');
}

/** The gate events for what the step sends: each value as a secret (CONNECT_IN_APP too, the gate's feature key). */
export function servicesEvents(values = {}) {
  return Object.entries(values).map(([key, value]) => ({ kind: 'setSecret', key, value }));
}

/** One line on what is decided and what is left, e.g. "3 of 14 decided: 1 connected, 1 to finish in the app, 1
 *  skipped. 11 left." */
export function servicesSummary(m) {
  const total = m.services.length;
  const decided = total - m.counts.todo;
  const parts = [];
  if (m.counts.connected) parts.push(`${m.counts.connected} connected`);
  if (m.counts['in-app']) parts.push(`${m.counts['in-app']} to finish in the app`);
  if (m.counts.skipped) parts.push(`${m.counts.skipped} skipped`);
  const head = `${decided} of ${total} decided` + (parts.length ? `: ${parts.join(', ')}.` : '.');
  return m.counts.todo ? `${head} ${m.counts.todo} left.` : `${head} All done.`;
}

/** Why Continue waits, or null: the services still to connect or skip, by name. */
export function servicesHint(m) {
  if (m.ready) return null;
  const names = m.left.map((id) => serviceSpec(id).title);
  const shown = names.length > 3 ? `${names.slice(0, 3).join(', ')} and ${names.length - 3} more` : names.join(', ');
  return `Connect or skip each service to go on. Left: ${shown}.`;
}

/** The chip on a row: what is decided, in words. */
export function serviceChip(s) {
  if (s.state === 'connected') return 'Connected';
  if (s.state === 'in-app') return s.how === 'guide' ? 'Guide in your Inbox' : 'Finish in the app';
  if (s.state === 'skipped') return 'Skipped';
  if (s.checking) return 'Checking';
  if (s.connecting) return 'Connecting';
  return 'To decide';
}

// The new server's name as the page knows it (the address it polls), or the URL it answers on.
const SERVICES_HOST_RE = new RegExp('^(?:https://)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+)/?$');

/** Where Google sends its answer on the new server (connect.js googleCallback): the redirect URI the owner's OAuth
 *  client must allow. null until the server's name is known. */
export function googleRedirectUri(host) {
  const m = typeof host === 'string' ? SERVICES_HOST_RE.exec(host.toLowerCase()) : null;
  return m ? `https://${m[1]}/api/v1/connect/google/callback` : null;
}

// The server's one-time link (status result.connect_links.google), as scripts/setup_boot.py makes it.
const SERVICES_GOOGLE_LINK_RE = new RegExp('^https://[a-z0-9.-]{4,253}/api/v1/connect/google/from-setup\\?t=[A-Za-z0-9_-]{43}$');

/** The "Sign in with Google" link for the parts chosen (gmail, calendar, contacts), or null without a link from the
 *  server or with no part to ask for. */
export function googleSigninLink(link, parts) {
  if (typeof link !== 'string' || !SERVICES_GOOGLE_LINK_RE.test(link)) return null;
  // The server requests all services on a new account only when parts is absent.
  // Never send a bare link for a subset. Drive alone uses the app's separate flow.
  if (!Array.isArray(parts)) return null;
  if (GOOGLE_SIGNIN_PARTS.every((p) => parts.includes(p))) return link;
  const asked = GOOGLE_SIGNIN_PARTS.filter((p) => p !== 'drive' && parts.includes(p));
  return asked.length ? `${link}&parts=${asked.join(',')}` : null;
}

/** The ids of the services that are finished in the app, where in the app, for the row's text. */
export function serviceWhere(id) {
  const s = SERVICE_BY_ID[id];
  if (!s || s.how === 'key' || s.how === 'guide') return null;
  return s.where ?? SERVICES_APP_CONNECTIONS;
}

/** How to connect a service after setup, in one sentence: where in the app, its key in the app's Secrets, or the
 *  guide to adding it on the server. For the done screen when the services did not reach the server. */
export function serviceLater(id) {
  const s = SERVICE_BY_ID[id];
  if (!s) return null;
  if (s.how === 'guide') return `Added on your server, by its guide: ${s.guide}`;
  if (s.how === 'key') return `In the app: ${menu('Settings', 'Secrets')}, ${s.keys.map((k) => keySpec(k)?.label ?? k).join(' or ')}.`;
  return `In the app: ${s.where ?? SERVICES_APP_CONNECTIONS}.`;
}
