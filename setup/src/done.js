// SPDX-License-Identifier: AGPL-3.0-only
// The done screen. The pure model (links, countdown, texts) is separate from the DOM
// rendering so the model is tested without a document. renderDone takes the shared UI
// helpers (links.js, ui.js, resume.js) as `deps`, so this module imports only qr.js and keys.js's
// catalog.
import { qrMatrix, qrSvg } from './qr.js';
import { APP_CONNECTIONS, APP_SECRETS, KEYS_ADD_LATER, featuresOff } from './keys.js';
import { menu } from './paths.js';
import { backupLine, mediaLine } from './backups.js';
import { googleSigninLink, serviceLater, serviceSpec } from './services.js';

export const DONE_ANDROID_URL = 'https://github.com/jagajaga/suslik-android/releases/latest/download/suslik.apk';
// The disk image, as the landing page links it (site/build.mjs): open it and drag Suslik to Applications.
export const DONE_MAC_URL = 'https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.dmg';
// The iPhone app's TestFlight public link (the landing page's too); '' would show the invite text instead
// (suslik/src/pair-page.js TESTFLIGHT_URL holds the same).
export const DONE_IPHONE_URL = 'https://testflight.apple.com/join/ABY4YEQX';
export const DONE_IPHONE_INVITE_TEXT = 'Suslik for iPhone is in TestFlight beta: ask for an invite.';
// TestFlight, the App Store app the beta installs through (the iPhone's first step).
export const DONE_TESTFLIGHT_APP_URL = 'https://apps.apple.com/app/testflight/id899247664';
export const DONE_IPHONE_STEPS = 'On your iPhone: install TestFlight from the App Store, then open Suslik for iPhone and tap Install.';
export const DONE_ANDROID_STEPS = 'On Android: open Suslik for Android, download the file and tap it to install (allow your browser to install apps if asked).';
export const DONE_MAC_STEPS = 'On a Mac (macOS 26 or later): open Suslik for Mac and drag Suslik to Applications.';
export const DONE_SCAN_TEXT = "Scan with your phone’s camera and tap the link. Install Suslik first if you need it.";
// The authenticator code, in one plain sentence, and where to get an app for it.
export const DONE_TOTP_TEXT = 'An authenticator app on your phone shows a new 6-digit number every 30 seconds; Suslik asks for it, '
  + 'with your password, when you sign in without the QR code, for example on a new phone.';
export const DONE_TOTP_IPHONE_URL = 'https://apps.apple.com/app/google-authenticator/id388497605';
export const DONE_TOTP_ANDROID_URL = 'https://play.google.com/store/apps/details?id=com.google.android.apps.authenticator2';
export const DONE_TOTP_APPS_TEXT = 'No authenticator app yet? The Passwords app on an iPhone can do it, or get ';
// The cloud token. Neither provider lets this page delete it (Hetzner's API has no tokens; DigitalOcean's has none to
// list or delete, and its OAuth revoke cannot be called from a browser), so: Hetzner, one short manual step, said why;
// DigitalOcean, made with a 30-day expiry (cloud.js CLOUD_TOKEN_HOW), so it ends by itself.
export const DONE_TOKEN_CONSOLES = {
  hetzner: 'https://console.hetzner.cloud/projects',
  digitalocean: 'https://cloud.digitalocean.com/account/api/tokens',
};
// The console button's words, named like the steps above it.
export const DONE_TOKEN_CONSOLE_TEXT = { hetzner: 'Open the Hetzner Console', digitalocean: 'Open DigitalOcean' };
// The same words as the terminal's (scripts/setup_terminal.py UNCHECKED_TEXT).
export function doneKeyUnchecked(who) {
  const name = String(who).slice(0, 40);
  return `Your ${name} API key is not checked yet: this server could not reach ${name} during setup. If the assistant does not answer, check that this server reaches the internet, and the key in the app: ${APP_SECRETS}.`;
}
export const DONE_GRAPH_OFF_TEXT = 'Memory graph stays off without an Anthropic or OpenAI API key or a Claude subscription.';
export const DONE_TOKEN_STEPS = {
  hetzner: ['Open the Hetzner Console and the project you made for Suslik.', `In the menu on the left: ${menu('Security', 'API tokens')}.`, 'In the row of the token named Suslik, open the menu (⋯) and choose Delete.'],
  digitalocean: [`Open DigitalOcean: ${menu('API', 'Tokens')}.`, 'In the row of the token named Suslik, open More and choose Delete.', 'Confirm with Delete Token.'],
};
export const DONE_TOKEN_TEXT = {
  hetzner: 'Your server does not need the token any more, and it can still create and delete servers in that project. Hetzner gives pages no way to delete a token, so this one step is yours (about 20 seconds). Your server keeps running.',
  digitalocean: 'Your server does not need the token any more. It stops working by itself 30 days after you made it; delete it sooner if you like. Your server keeps running.',
};
export const DONE_TOKEN_TITLE = { hetzner: 'Delete the Hetzner token', digitalocean: 'Your DigitalOcean token expires by itself' };
export const DONE_GRAPH_SMALL_TEXT = 'Memory graph stays off: it needs a server with 4 GB of memory or more.';
// The history imports are the owner's choice, made in the app where the sign-ins happen (Settings ▸ Connections).
export const DONE_HISTORY_TEXT = `Want your Telegram or WhatsApp chats in Suslik's memory? Turn the import on in the app: ${APP_CONNECTIONS}. Nothing is imported until you do.`;
export const DONE_FEATURES_OFF_TEXT = 'These stay off until you add their keys: ';
export const DONE_EXPIRED_TEXT =
  'This pairing code has expired. Use Sign in without the QR below to connect your device.';
// The first device shortens the original deadline (suslik/src/pairing.js redeem).
export const DONE_WAITS_TEXT = 'Valid for up to 24 hours. Once you connect a device, you have at most 15 minutes to add others.';
export const DONE_SIGNIN_TITLE = 'Sign in without the QR';
export const DONE_SIGNIN_NOTE = 'Use these Suslik credentials in the app. Keep them in your password manager.';
// The backup key (scripts/backup_key.py): shown once here, with a check that says it is saved.
export const DONE_BACKUP_KEY_TEXT = 'Save this key in your password manager or on paper before connecting your first device. '
  + 'It appears here only once. You need it to restore your backups if you lose this server.';

// The app link (contract §5): opens the Mac app, or the iPhone app (it registers suslik:// too).
export function pairLink(serverUrl, pairCode) {
  return `suslik://pair?server=${encodeURIComponent(serverUrl)}&code=${pairCode}`;
}

// The QR payload (contract §5): an ordinary HTTPS link the phone's camera opens.
export function landingLink(serverUrl, pairCode) {
  return `${serverUrl}/pair?code=${pairCode}`;
}

export function doneCountdown(secondsLeft) {
  const s = Math.max(0, Math.floor(secondsLeft));
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
}

const DONE_SECRET_RE = new RegExp('[?&]secret=([^&]+)');

// `result` is the §3 result object, `nowMs` is Date.now(), `provider` is the cloud provider
// id ('hetzner', 'digitalocean') or null for a Linux or Mac install.
export const DONE_GOOGLE_TITLE = 'Sign in with Google';
export const DONE_GOOGLE_TEXT = 'Sign in once and review the permissions Google shows for your account. '
  + 'The link works for an hour. After that, the app\'s Inbox has an item that does the same.';

export const DONE_SERVICES_TITLE = 'Services not connected yet';
// The server waits LATE_KEYS_WAIT (20 minutes) for the services step, then finishes without it (result.late_keys).
export const DONE_SERVICES_MISSED = 'Your server stopped waiting for Connect your services (it waits 20 minutes), so nothing chosen there reached it. '
  + 'You can still connect them later.';
export const DONE_SERVICES_UNDECIDED = 'Setup finished before you decided on these. Connect them after setup:';

/** The services that did not reach the server, each with how to connect it after setup: { missed, items: [{ id,
 *  title, text, guide }] }, or null when there is none. `ids`: from the services step (main.js). */
export function doneServicesLeft(ids, missed) {
  const items = (Array.isArray(ids) ? ids : []).map((id) => serviceSpec(id)).filter(Boolean).map((s) => ({
    id: s.id,
    title: s.title,
    text: s.how === 'guide' ? 'Added on your server, by its guide.' : serviceLater(s.id),
    guide: s.how === 'guide' ? s.guide : null,
  }));
  return items.length ? { missed: Boolean(missed), items } : null;
}

// googleParts: the Google parts the person connected in the services step (services.js GOOGLE_SIGNIN_PARTS).
// servicesLeft: the services step's ids that did not reach the server (main.js), for doneServicesLeft.
export function doneModel(result, nowMs, provider = null, googleParts = [], servicesLeft = []) {
  const secondsLeft = Math.max(0, result.pair_expires - Math.floor(nowMs / 1000));
  const expired = secondsLeft <= 0;
  const totpUri = result.owner.totp_uri;
  const secretMatch = DONE_SECRET_RE.exec(totpUri);
  return {
    serverUrl: result.server_url,
    pairLink: pairLink(result.server_url, result.pair_code),
    landingLink: landingLink(result.server_url, result.pair_code),
    pairExpires: result.pair_expires,
    secondsLeft,
    expired,
    countdown: doneCountdown(secondsLeft),
    owner: {
      username: result.owner.username,
      password: result.owner.password,
      totpUri,
      totpSecret: secretMatch ? decodeURIComponent(secretMatch[1]) : null,
    },
    graphOff: result.graph !== 'on',
    graphOffText: result.graph === 'off-small-machine' ? DONE_GRAPH_SMALL_TEXT : DONE_GRAPH_OFF_TEXT,
    androidUrl: DONE_ANDROID_URL,
    macUrl: DONE_MAC_URL,
    iphoneUrl: DONE_IPHONE_URL,
    tokenConsole: DONE_TOKEN_CONSOLES[provider] || null,
    tokenSteps: DONE_TOKEN_STEPS[provider] || null,
    tokenConsoleText: DONE_TOKEN_CONSOLE_TEXT[provider] || 'Open the provider console',
    tokenTitle: DONE_TOKEN_TITLE[provider] || null,
    tokenText: DONE_TOKEN_TEXT[provider] || null,
    // the backup key as the server groups it for a person (result.backup_key), or null: no backups, or an older server
    // the server's one-time "Sign in with Google" link (result.connect_links.google), for the parts chosen; or null
    googleLink: googleSigninLink(result.connect_links && result.connect_links.google, googleParts),
    // what Connect your services did not get to the server: the late round timed out, or rows were never decided
    servicesLeft: doneServicesLeft(servicesLeft, result.late_keys === 'missed'),
    backupKey: typeof result.backup_key === 'string' && result.backup_key.trim() !== '' ? result.backup_key.trim() : null,
    // the server could not reach the AI's provider to check the key (scripts/setup_boot.py check_key)
    keyUnchecked: typeof result.key_unchecked === 'string' && result.key_unchecked !== '' ? doneKeyUnchecked(result.key_unchecked) : null,
    // the server's `features_off` (key names it has no value for); absent from an older server
    featuresOff: featuresOff(result.features_off),
    // where backups go and how the first one went (result.backup; an older server says nothing: no section)
    backup: result.backup === undefined ? null : backupLine(result.backup),
    media: result.backup === undefined ? null : mediaLine(result.backup),
  };
}

// Where to add them later: the app, never the server's terminal.
export function doneAddLater(off) {
  return off.length ? KEYS_ADD_LATER + ` Accounts are connected there too: ${APP_CONNECTIONS}.` : KEYS_ADD_LATER;
}

function doneMake(tag) {
  if (tag === 'div') return document.createElement('div');
  if (tag === 'code') return document.createElement('code');
  if (tag === 'h3') return document.createElement('h3');
  if (tag === 'span') return document.createElement('span');
  if (tag === 'ol') return document.createElement('ol');
  if (tag === 'ul') return document.createElement('ul');
  if (tag === 'li') return document.createElement('li');
  return document.createElement('p');
}

function doneEl(tag, text, testid, className) {
  const el = doneMake(tag);
  if (text !== undefined && text !== null) el.textContent = text;
  if (testid) el.setAttribute('data-testid', testid);
  if (className) el.setAttribute('class', className);
  return el;
}

// A titled group of the done card.
function doneSection(title, testid) {
  const section = doneEl('div', null, testid, 'done-section');
  section.appendChild(doneEl('h3', title));
  return section;
}

// Set once the backup key is ticked as saved; a later re-render must not warn again.
let doneSaved = false;
export function doneForgetSaved() {
  doneSaved = false;
}

// Returns { element, dispose }; dispose() removes the unload warning and the expiry timer.
// deps: { card, button, anchor, disclosure, copy? } from ui.js and links.js; optional { window, now } for tests.
export function renderDone(model, deps) {
  const win = deps.window || globalThis.window;
  const body = doneEl('div', null, null, 'done-body');

  body.appendChild(doneEl('p', model.serverUrl, 'done-server-url', 'done-url'));

  // Pairing can end the setup session. Offer to save the one-time key first.
  let confirm = null;
  if (model.backupKey) {
    const keySection = doneSection('Save your backup key', 'done-backup-key');
    keySection.appendChild(doneEl('p', DONE_BACKUP_KEY_TEXT));
    const keyRow = doneEl('div', null, null, 'done-key');
    keyRow.appendChild(doneEl('code', model.backupKey, 'done-backup-key-text'));
    keySection.appendChild(keyRow);
    const row = doneEl('div', null, null, 'actions');
    if (deps.copy) {
      const copy = deps.button('Copy', async () => { copy.textContent = (await deps.copy(model.backupKey)) ? 'Copied' : 'Select it and copy it'; }, { kind: 'quiet' });
      row.appendChild(copy);
    }
    confirm = deps.button('I saved it', () => {
      if (doneSaved) return;
      doneSaved = true;
      confirm.setAttribute('aria-checked', 'true');
      confirm.textContent = 'Saved';
      stopWarning();
    }, { kind: 'quiet' });
    confirm.setAttribute('role', 'checkbox');
    confirm.setAttribute('aria-checked', doneSaved ? 'true' : 'false');
    confirm.setAttribute('data-testid', 'done-saved');
    if (doneSaved) confirm.textContent = 'Saved';
    row.appendChild(confirm);
    keySection.appendChild(row);
    body.appendChild(keySection);
  }

  const phoneSection = doneSection('Connect your device', 'done-connect');
  const pairing = doneEl('div');
  pairing.setAttribute('aria-live', 'polite');
  const expire = () => pairing.replaceChildren(doneEl('p', DONE_EXPIRED_TEXT, 'done-expired'));
  let expiryTimer = null;
  if (model.expired) {
    expire();
  } else {
    const pairRow = doneEl('div', null, null, 'done-pair');
    const qr = qrSvg(qrMatrix(model.landingLink), 6, 'QR code to open Suslik on your phone');
    qr.setAttribute('data-testid', 'done-qr');
    pairRow.appendChild(qr);
    const caption = doneEl('div');
    caption.appendChild(doneEl('p', DONE_SCAN_TEXT));
    const onMac = doneEl('p', 'Suslik already on this Mac or iPhone? ', null, 'note');
    const pair = deps.anchor('Open in Suslik', model.pairLink);
    pair.setAttribute('data-testid', 'done-pair-link');
    onMac.appendChild(pair);
    caption.appendChild(onMac);
    caption.appendChild(doneEl('p', DONE_WAITS_TEXT, 'done-waits', 'note'));
    pairRow.appendChild(caption);
    pairing.appendChild(pairRow);
    // Remove both ways of using the expired code. Never reveal credentials on an unattended timer.
    expiryTimer = win.setTimeout(expire, Math.max(0, model.pairExpires * 1000 - (deps.now ?? Date.now)()));
  }
  phoneSection.appendChild(pairing);
  // Keep the manual alternative next to the pairing code.
  const signin = doneEl('div', null, null, 'done-signin-body');
  signin.appendChild(doneEl('p', DONE_SIGNIN_NOTE, null, 'note'));
  const rows = doneEl('div', null, null, 'done-signin');
  const field = (label, value, testid) => {
    rows.appendChild(doneEl('span', label));
    rows.appendChild(doneEl('code', value, testid));
  };
  field('Username', model.owner.username, 'done-owner-username');
  field('Password', model.owner.password, 'done-owner-password');
  signin.appendChild(rows);
  let totpMatrix = null;
  try {
    totpMatrix = qrMatrix(model.owner.totpUri);
  } catch {
    totpMatrix = null; // too long for a QR: the text below still works
  }
  signin.appendChild(doneEl('p', 'Set up your authenticator app', null, 'done-subhead'));
  signin.appendChild(doneEl('p', DONE_TOTP_TEXT, 'done-totp-what'));
  const where = doneEl('p', DONE_TOTP_APPS_TEXT, 'done-totp-apps');
  const forIphone = deps.anchor('Google Authenticator for iPhone', DONE_TOTP_IPHONE_URL);
  const forAndroid = deps.anchor('for Android', DONE_TOTP_ANDROID_URL);
  if (forIphone) where.appendChild(forIphone);
  where.appendChild(document.createTextNode(' or '));
  if (forAndroid) where.appendChild(forAndroid);
  where.appendChild(document.createTextNode('.'));
  signin.appendChild(where);
  const totpRow = doneEl('div', null, null, 'done-pair');
  if (totpMatrix) {
    const totp = qrSvg(totpMatrix, 6, 'Authenticator setup QR code');
    totp.setAttribute('data-testid', 'done-totp-qr');
    totp.setAttribute('class', 'qr small');
    totpRow.appendChild(totp);
  }
  const totpText = doneEl('div');
  totpText.appendChild(doneEl('p', totpMatrix ? 'In the authenticator app, add an account and scan this, or type the setup key below.' : 'In the authenticator app, add an account and type this setup key.'));
  const secret = doneEl('p', 'Setup key: ', 'done-totp-text');
  secret.appendChild(doneEl('code', model.owner.totpSecret || model.owner.totpUri));
  totpText.appendChild(secret);
  totpRow.appendChild(totpText);
  signin.appendChild(totpRow);
  const signinBox = deps.disclosure(DONE_SIGNIN_TITLE, 'Username, password and authenticator', [signin], { testid: 'done-signin-section', expanded: model.expired });
  phoneSection.appendChild(signinBox.element);

  // The apps, one line each, for who has none yet.
  const apps = doneEl('ul', null, 'done-apps', 'done-apps');
  const appLine = (testid, text, link, more) => {
    const li = doneEl('li', null, testid);
    if (link) li.appendChild(link);
    // what to do, under the link, as its own line
    const how = doneEl('span', text, null, 'done-app-how');
    if (more) { how.appendChild(document.createTextNode(' ')); how.appendChild(more); }
    li.appendChild(how);
    apps.appendChild(li);
  };
  if (model.iphoneUrl) appLine('done-iphone-steps', 'Install TestFlight from the App Store first, then tap Install.', deps.anchor('Suslik for iPhone', model.iphoneUrl), deps.anchor('TestFlight', DONE_TESTFLIGHT_APP_URL));
  else apps.appendChild(doneEl('li', DONE_IPHONE_INVITE_TEXT, 'done-iphone'));
  appLine('done-android', 'Download the file and tap it to install.', deps.anchor('Suslik for Android', model.androidUrl));
  appLine('done-mac', 'macOS 26 or later: open it and drag Suslik to Applications.', deps.anchor('Suslik for Mac', model.macUrl));
  phoneSection.appendChild(apps);
  body.appendChild(phoneSection);

  // Google, chosen in Connect your services: the one sign-in that needs the finished server.
  if (model.googleLink) {
    const google = doneSection(DONE_GOOGLE_TITLE, 'done-google');
    google.appendChild(doneEl('p', DONE_GOOGLE_TEXT));
    const go = deps.anchor('Sign in with Google', model.googleLink);
    if (go) {
      go.setAttribute('class', 'button open-site');
      go.setAttribute('data-testid', 'done-google-link');
      google.appendChild(go);
    }
    body.appendChild(google);
  }

  if (model.servicesLeft) {
    const left = doneSection(DONE_SERVICES_TITLE, 'done-services-left');
    left.appendChild(doneEl('p', model.servicesLeft.missed ? DONE_SERVICES_MISSED : DONE_SERVICES_UNDECIDED));
    const list = doneEl('ul', null, null, 'done-services');
    for (const item of model.servicesLeft.items) {
      const li = doneEl('li', null, 'done-service-' + item.id);
      li.appendChild(doneEl('span', item.title, null, 'done-service-title'));
      li.appendChild(doneEl('span', item.text, null, 'done-service-how'));
      const guide = item.guide ? deps.anchor('Open its guide', item.guide) : null;
      if (guide) li.appendChild(guide);
      list.appendChild(li);
    }
    const count = model.servicesLeft.items.length;
    const hint = count === 1 ? model.servicesLeft.items[0].title : count + ' services';
    left.appendChild(deps.disclosure('How to connect later', hint, [list], { testid: 'done-services-more' }).element);
    body.appendChild(left);
  }

  // The cloud token.
  if (model.tokenConsole && model.tokenSteps && model.tokenTitle) {
    const revoke = doneSection(model.tokenTitle, 'done-revoke');
    revoke.appendChild(doneEl('p', model.tokenText));
    const list = doneEl('ol', null, null, 'click-path');
    for (const step of model.tokenSteps) list.appendChild(doneEl('li', step));
    revoke.appendChild(list);
    const consoleLink = deps.anchor(model.tokenConsoleText, model.tokenConsole);
    if (consoleLink) {
      consoleLink.setAttribute('class', 'button quiet open-site');
      revoke.appendChild(consoleLink);
    }
    body.appendChild(revoke);
  }

  // Worth knowing: how the first backup went, what is off and why.
  const notes = doneEl('div', null, 'done-notes', 'done-section');
  if (model.backup) {
    const tone = model.backup.tone === 'ok' ? 'message ok' : model.backup.tone === 'error' ? 'message error' : 'message warn';
    notes.appendChild(doneEl('p', model.backup.text, 'done-backup', tone));
    if (model.media) notes.appendChild(doneEl('p', model.media, 'done-media', 'note'));
  }
  if (model.keyUnchecked) notes.appendChild(doneEl('p', model.keyUnchecked, 'done-key-unchecked', 'message warn'));
  if (model.graphOff) notes.appendChild(doneEl('p', model.graphOffText, 'done-graph-off', 'message info'));
  if (model.featuresOff.length) {
    const off = doneEl('div', null, 'done-features-off', 'message info done-off');
    off.appendChild(doneEl('p', DONE_FEATURES_OFF_TEXT + model.featuresOff.map((g) => g.title).join(', ') + '.'));
    notes.appendChild(off);
  }
  if (notes.children.length) body.appendChild(notes);
  const later = [];
  if (model.featuresOff.length) later.push(doneEl('p', doneAddLater(model.featuresOff), 'done-add-later'));
  later.push(doneEl('p', DONE_HISTORY_TEXT, 'done-history', 'note'));
  body.appendChild(deps.disclosure('Optional settings', model.featuresOff.length ? 'Service keys and chat history' : 'Chat history',
    later, { testid: 'done-later' }).element);

  // Leaving warns only while the backup key, shown only here, is not ticked as saved.
  const warn = (event) => {
    if (doneSaved) return;
    event.preventDefault();
    event.returnValue = '';
  };
  const warns = Boolean(model.backupKey) && !doneSaved;
  if (win && warns) win.addEventListener('beforeunload', warn);
  function stopWarning() {
    if (win) win.removeEventListener('beforeunload', warn);
  }
  // The resume record stays: a reload comes back to this screen until an app pairs (main.js clears it on 410).
  const section = deps.card('Your Suslik is ready', body);
  section.setAttribute('data-testid', 'done');
  function dispose() {
    stopWarning();
    if (expiryTimer !== null) win.clearTimeout(expiryTimer);
  }
  return { element: section, dispose };
}
