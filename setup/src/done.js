// SPDX-License-Identifier: AGPL-3.0-only
// The done screen. The pure model (links, countdown, texts) is separate from the DOM
// rendering so the model is tested without a document. renderDone takes the shared UI
// helpers (links.js, ui.js, resume.js) as `deps`, so this module imports only qr.js, ai.js's
// constant and keys.js's catalog.
import { qrMatrix, qrSvg } from './qr.js';
import { AI_GRAPH_OFF_LINE } from './ai.js';
import { KEYS_ADD_LATER, featuresOff } from './keys.js';

export const DONE_ANDROID_URL = 'https://github.com/jagajaga/suslik-android/releases/latest/download/suslik.apk';
export const DONE_MAC_URL = 'https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.zip';
export const DONE_TOKEN_CONSOLES = {
  hetzner: 'https://console.hetzner.cloud/',
  digitalocean: 'https://cloud.digitalocean.com/account/api/tokens',
};
export const DONE_GRAPH_OFF_TEXT = AI_GRAPH_OFF_LINE;
export const DONE_GRAPH_SMALL_TEXT = 'Memory graph stays off: it needs a server with 4 GB of memory or more.';
export const DONE_FEATURES_OFF_TEXT = 'These stay off until you add their keys: ';
export const DONE_EXPIRED_TEXT =
  'This pairing code has expired. Sign in on your phone with the username and password below and the code from your authenticator app.';

// The app link (contract §5): opens the Mac app.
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
    tokenConsole: DONE_TOKEN_CONSOLES[provider] || null,
    // the server's `features_off` (key names it has no value for); absent from an older server
    featuresOff: featuresOff(result.features_off),
  };
}

// How to add one later, with a real name as the example.
export function doneAddLater(off) {
  const first = off.length && off[0].keys.length ? off[0].keys[0] : 'NAME';
  return KEYS_ADD_LATER + ', for example `./install secret ' + first + '`.';
}

function doneMake(tag) {
  if (tag === 'div') return document.createElement('div');
  if (tag === 'code') return document.createElement('code');
  if (tag === 'h3') return document.createElement('h3');
  if (tag === 'span') return document.createElement('span');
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
function doneSection(title) {
  const section = doneEl('div', null, null, 'done-section');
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

  // The phone: scan the QR (or, once it expired, sign in by hand).
  const phoneSection = doneSection('Connect your phone');
  const phone = doneEl('div');
  phoneSection.appendChild(phone);
  body.appendChild(phoneSection);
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
    caption.appendChild(doneEl('p', "Scan with your phone's camera"));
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

  // The apps, and the Mac app's own pairing link.
  const appsSection = doneSection('Get the apps');
  const apps = doneEl('p');
  apps.appendChild(deps.anchor('Suslik for Android', model.androidUrl));
  apps.appendChild(document.createTextNode(' · '));
  apps.appendChild(deps.anchor('Suslik for Mac', model.macUrl));
  appsSection.appendChild(apps);
  const onMac = doneEl('p', 'Suslik for Mac already installed? ');
  const pair = deps.anchor('Open in Suslik for Mac', model.pairLink);
  pair.setAttribute('data-testid', 'done-pair-link');
  onMac.appendChild(pair);
  appsSection.appendChild(onMac);
  body.appendChild(appsSection);

  // The owner's sign-in, shown once.
  const signinSection = doneSection('Your sign-in');
  signinSection.appendChild(doneEl('p', 'Save these now. They are shown only once.', null, 'message warn'));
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
  // The authenticator: its own small heading, then its QR beside how to use it, like the phone's above.
  signinSection.appendChild(doneEl('p', 'Authenticator app', null, 'done-subhead'));
  const totpRow = doneEl('div', null, null, 'done-pair');
  if (totpMatrix) {
    const totp = qrSvg(totpMatrix, 6, 'Authenticator setup QR code');
    totp.setAttribute('data-testid', 'done-totp-qr');
    totp.setAttribute('class', 'qr small');
    totpRow.appendChild(totp);
  }
  const totpText = doneEl('div');
  totpText.appendChild(doneEl('p', totpMatrix ? 'Scan this with your authenticator app, or type the code in it.' : 'Type this code in your authenticator app.'));
  const secret = doneEl('p', 'Authenticator code: ', 'done-totp-text');
  secret.appendChild(doneEl('code', model.owner.totpSecret || model.owner.totpUri));
  totpText.appendChild(secret);
  totpRow.appendChild(totpText);
  signinSection.appendChild(totpRow);
  body.appendChild(signinSection);

  const finish = doneEl('div', null, null, 'done-section');
  if (model.graphOff) finish.appendChild(doneEl('p', model.graphOffText, 'done-graph-off', 'message info'));
  if (model.featuresOff.length) {
    const off = doneEl('div', null, 'done-features-off', 'message info done-off');
    off.appendChild(doneEl('p', DONE_FEATURES_OFF_TEXT + model.featuresOff.map((g) => g.title).join(', ') + '.'));
    const later = doneEl('p', null, 'done-add-later');
    doneAddLater(model.featuresOff).split('`').forEach((part, i) => {
      if (part) later.appendChild(i % 2 === 1 ? doneEl('code', part) : document.createTextNode(part));
    });
    off.appendChild(later);
    finish.appendChild(off);
  }

  if (model.tokenConsole) {
    const revoke = doneEl('p', 'Revoke the cloud token now; Suslik does not need it any more. ');
    revoke.appendChild(deps.anchor('Open the provider console', model.tokenConsole));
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
