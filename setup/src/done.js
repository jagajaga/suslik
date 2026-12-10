// SPDX-License-Identifier: AGPL-3.0-only
// The done screen. The pure model (links, countdown, texts) is separate from the DOM
// rendering so the model is tested without a document. renderDone takes the shared UI
// helpers (links.js, ui.js, resume.js) as `deps`, so this module imports only qr.js and keys.js's
// catalog.
import { qrMatrix, qrSvg } from './qr.js';
import { APP_CONNECTIONS, APP_SECRETS, KEYS_ADD_LATER, featuresOff } from './keys.js';
import { menu } from './paths.js';
import { backupLine, mediaLine } from './backups.js';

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
export const DONE_SCAN_TEXT = "Once the app is installed, scan this code with your phone's camera and tap the link: the app opens, connected to your server.";
// The authenticator code, in one plain sentence, and where to get an app for it.
export const DONE_TOTP_TEXT = 'An authenticator app on your phone shows a new 6-digit number every 30 seconds; Suslik asks for it, '
  + 'with your password, when you sign in without the QR code, for example on a new phone.';
export const DONE_TOTP_IPHONE_URL = 'https://apps.apple.com/app/google-authenticator/id388497605';
export const DONE_TOTP_ANDROID_URL = 'https://play.google.com/store/apps/details?id=com.google.android.apps.authenticator2';
export const DONE_TOTP_APPS_TEXT = 'No authenticator app yet? The Passwords app on an iPhone can do it, or get ';
// The cloud token: Suslik does not need it any more, and it can still create and delete servers. Where to delete it,
// click by click in the console's own words (cloud.js CLOUD_TOKEN_HOW made it there).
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
export const DONE_TOKEN_TEXT = 'Delete the token you gave this page. Your server does not need it, and it can still create and delete servers in your account. Your server keeps running.';
export const DONE_GRAPH_SMALL_TEXT = 'Memory graph stays off: it needs a server with 4 GB of memory or more.';
// The history imports are the owner's choice, made in the app where the sign-ins happen (Settings ▸ Connections).
export const DONE_HISTORY_TEXT = `Want your Telegram or WhatsApp chats in Suslik's memory? Turn the import on in the app: ${APP_CONNECTIONS}. Nothing is imported until you do.`;
export const DONE_FEATURES_OFF_TEXT = 'These stay off until you add their keys: ';
export const DONE_EXPIRED_TEXT =
  'This pairing code has expired. Sign in on your phone with the username and password below and the code from your authenticator app.';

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
export function doneModel(result, nowMs, provider = null) {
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

// Set once the user ticks "I saved them"; a later re-render must not warn again.
let doneSaved = false;
export function doneForgetSaved() {
  doneSaved = false;
}

// Returns { element, dispose }; dispose() removes the unload warning and the countdown timer.
// deps: { card, button, anchor, clearResume } from ui.js, links.js, resume.js; optional
// { now: () => ms, setInterval, clearInterval, window } for tests and timers.
export function renderDone(model, deps) {
  const win = deps.window || globalThis.window;
  const now = deps.now || Date.now;
  const body = doneEl('div', null, null, 'done-body');

  body.appendChild(doneEl('p', model.serverUrl, 'done-server-url', 'done-url'));

  // In the order she does it: 1. the app, 2. connect it (the QR opens the app, so it comes after the app),
  // 3. the sign-in to keep.
  const appsSection = doneSection('1. Get the app', 'done-apps');
  const apps = doneEl('p', null, null, 'done-links');
  if (model.iphoneUrl) {
    apps.appendChild(deps.anchor('Suslik for iPhone', model.iphoneUrl));
    apps.appendChild(document.createTextNode(' · '));
  }
  apps.appendChild(deps.anchor('Suslik for Android', model.androidUrl));
  apps.appendChild(document.createTextNode(' · '));
  apps.appendChild(deps.anchor('Suslik for Mac', model.macUrl));
  appsSection.appendChild(apps);
  if (model.iphoneUrl) {
    const iphone = doneEl('p', DONE_IPHONE_STEPS + ' ', 'done-iphone-steps');
    const testflight = deps.anchor('TestFlight in the App Store', DONE_TESTFLIGHT_APP_URL);
    if (testflight) iphone.appendChild(testflight);
    appsSection.appendChild(iphone);
  } else appsSection.appendChild(doneEl('p', DONE_IPHONE_INVITE_TEXT, 'done-iphone'));
  appsSection.appendChild(doneEl('p', DONE_ANDROID_STEPS));
  appsSection.appendChild(doneEl('p', DONE_MAC_STEPS));
  body.appendChild(appsSection);

  // The phone: scan the QR (or, once it expired, sign in by hand).
  const phoneSection = doneSection('2. Connect your phone', 'done-connect');
  const phone = doneEl('div');
  phoneSection.appendChild(phone);
  let timer = null;
  const every = deps.setInterval || globalThis.setInterval;
  const stop = deps.clearInterval || globalThis.clearInterval;
  const stopTimer = () => {
    if (timer !== null) stop(timer);
    timer = null;
  };
  const drawPhone = (current) => {
    phone.replaceChildren();
    if (current.expired) {
      phone.appendChild(doneEl('p', DONE_EXPIRED_TEXT, 'done-expired'));
      return;
    }
    const pairRow = doneEl('div', null, null, 'done-pair');
    const qr = qrSvg(qrMatrix(current.landingLink), 6, 'QR code to open Suslik on your phone');
    qr.setAttribute('data-testid', 'done-qr');
    pairRow.appendChild(qr);
    const caption = doneEl('div');
    caption.appendChild(doneEl('p', DONE_SCAN_TEXT));
    caption.appendChild(doneEl('p', `Code valid for ${current.countdown}`, 'done-countdown', 'done-countdown'));
    pairRow.appendChild(caption);
    phone.appendChild(pairRow);
  };
  drawPhone(model);
  if (!model.expired) {
    timer = every(() => {
      const nowMs = now();
      const left = Math.max(0, model.pairExpires - Math.floor(nowMs / 1000));
      if (left <= 0) {
        stopTimer();
        drawPhone({ ...model, expired: true, secondsLeft: 0, countdown: doneCountdown(0) });
      } else {
        const label = phone.querySelector('[data-testid="done-countdown"]');
        if (label) label.textContent = `Code valid for ${doneCountdown(left)}`;
      }
    }, 1000);
  }
  const onMac = doneEl('p', 'Suslik already installed on this Mac or iPhone? ');
  const pair = deps.anchor('Open in Suslik', model.pairLink);
  pair.setAttribute('data-testid', 'done-pair-link');
  onMac.appendChild(pair);
  phoneSection.appendChild(onMac);
  body.appendChild(phoneSection);

  // The owner's sign-in, shown once.
  const signinSection = doneSection('3. Save your sign-in', 'done-signin-section');
  signinSection.appendChild(doneEl('p', 'Save these now, in your password manager or on paper. This page shows them only once.', null, 'message warn'));
  const rows = doneEl('div', null, null, 'done-signin');
  const field = (label, value, testid) => {
    rows.appendChild(doneEl('span', label));
    rows.appendChild(doneEl('code', value, testid));
  };
  field('Username', model.owner.username, 'done-owner-username');
  field('Password', model.owner.password, 'done-owner-password');
  signinSection.appendChild(rows);
  let totpMatrix = null;
  try {
    totpMatrix = qrMatrix(model.owner.totpUri);
  } catch {
    totpMatrix = null; // too long for a QR: the text below still works
  }
  // The authenticator: what it is in one sentence, where to get one, then its QR beside how to add it.
  signinSection.appendChild(doneEl('p', 'Authenticator app', null, 'done-subhead'));
  signinSection.appendChild(doneEl('p', DONE_TOTP_TEXT, 'done-totp-what'));
  const where = doneEl('p', DONE_TOTP_APPS_TEXT, 'done-totp-apps');
  const forIphone = deps.anchor('Google Authenticator for iPhone', DONE_TOTP_IPHONE_URL);
  const forAndroid = deps.anchor('for Android', DONE_TOTP_ANDROID_URL);
  if (forIphone) where.appendChild(forIphone);
  where.appendChild(document.createTextNode(' or '));
  if (forAndroid) where.appendChild(forAndroid);
  where.appendChild(document.createTextNode('.'));
  signinSection.appendChild(where);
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
  signinSection.appendChild(totpRow);
  body.appendChild(signinSection);

  if (model.backup) {
    const backupSection = doneSection('Backups');
    const tone = model.backup.tone === 'ok' ? 'message ok' : model.backup.tone === 'error' ? 'message error' : 'message warn';
    backupSection.appendChild(doneEl('p', model.backup.text, 'done-backup', tone));
    if (model.media) backupSection.appendChild(doneEl('p', model.media, 'done-media'));
    body.appendChild(backupSection);
  }

  const finish = doneEl('div', null, null, 'done-section');
  if (model.keyUnchecked) finish.appendChild(doneEl('p', model.keyUnchecked, 'done-key-unchecked', 'message warn'));
  if (model.graphOff) finish.appendChild(doneEl('p', model.graphOffText, 'done-graph-off', 'message info'));
  if (model.featuresOff.length) {
    const off = doneEl('div', null, 'done-features-off', 'message info done-off');
    off.appendChild(doneEl('p', DONE_FEATURES_OFF_TEXT + model.featuresOff.map((g) => g.title).join(', ') + '.'));
    off.appendChild(doneEl('p', doneAddLater(model.featuresOff), 'done-add-later'));
    finish.appendChild(off);
  }
  finish.appendChild(doneEl('p', DONE_HISTORY_TEXT, 'done-history'));

  if (model.tokenConsole && model.tokenSteps) {
    const revoke = doneEl('div', null, 'done-revoke', 'done-revoke');
    revoke.appendChild(doneEl('p', 'Delete the cloud token', null, 'done-subhead'));
    revoke.appendChild(doneEl('p', DONE_TOKEN_TEXT));
    const list = doneEl('ol', null, null, 'click-path');
    for (const step of model.tokenSteps) list.appendChild(doneEl('li', step));
    revoke.appendChild(list);
    const consoleLink = deps.anchor(model.tokenConsoleText, model.tokenConsole);
    if (consoleLink) {
      consoleLink.setAttribute('class', 'button quiet open-site');
      revoke.appendChild(consoleLink);
    }
    finish.appendChild(revoke);
  }
  body.appendChild(finish);

  // A button with the checkbox role: ui.js owns the only inputs the page creates.
  const warn = (event) => {
    if (doneSaved) return;
    event.preventDefault();
    event.returnValue = '';
  };
  if (win && !doneSaved) win.addEventListener('beforeunload', warn);
  const dispose = () => {
    stopTimer();
    if (win) win.removeEventListener('beforeunload', warn);
  };
  const confirm = deps.button('I saved them', () => {
    if (doneSaved) return;
    doneSaved = true;
    confirm.setAttribute('aria-checked', 'true');
    dispose();
    deps.clearResume();
  });
  confirm.setAttribute('role', 'checkbox');
  confirm.setAttribute('aria-checked', doneSaved ? 'true' : 'false');
  confirm.setAttribute('data-testid', 'done-saved');
  finish.appendChild(confirm);

  const section = deps.card('Your Suslik is ready', body);
  section.setAttribute('data-testid', 'done');
  return { element: section, dispose };
}
