// SPDX-License-Identifier: AGPL-3.0-only

// The pairing landing page (contract §5): the QR code on the setup page opens <server>/pair?code=… in the phone's
// camera app, and this page hands the code to the app: Android's through an intent:// link, the iPhone's and the Mac's
// through suslik:// (both register the scheme; a universal link cannot be, as every server has its own domain). An
// iPhone (by its User-Agent) gets suslik:// as its Open in Suslik: Safari cannot open an intent:// link. Static HTML: no script, no third-party load, one hashed inline
// style, the mascot as a data: image. It never checks or spends the code (a link preview must not), and nothing here
// is logged. It looks like the setup page that sent the user here: the same look (../assets/look.css, which the setup
// page is built with too), THE card and THE buttons, the still aurora instead of the setup page's live one.
import crypto from 'node:crypto';
import { readFileSync } from 'node:fs';
import { PAIR_ALPHABET } from './pairing.js';

export const ANDROID_PACKAGE = 'me.jagajaga.suslik';
/** The release certificate's SHA-256, a public value: jagajaga/suslik-android `.github/release-cert.sha256`. */
export const ANDROID_CERT_SHA256 = '91:D0:30:23:2D:27:CF:CB:7F:C0:9A:59:CF:5A:2A:6E:9C:5C:5D:77:17:52:79:C7:1E:D5:F0:4E:C2:10:BD:E6';
export const APK_URL = 'https://github.com/jagajaga/suslik-android/releases/latest/download/suslik.apk';
export const MAC_URL = 'https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.dmg';
/** The iPhone app's TestFlight public link (setup/src/done.js and the landing page hold the same); '' shows the invite text. */
export const TESTFLIGHT_URL = 'https://testflight.apple.com/join/ABY4YEQX';
/** Shown instead of the TestFlight button while there is no public link. */
export const IPHONE_INVITE_TEXT = 'Suslik for iPhone is in TestFlight beta: ask for an invite.';

const CODE_RE = new RegExp(`^[${PAIR_ALPHABET}]{8}$`);

/** The look both of Suslik's pages share: tokens, background, THE card, THE button. */
export const LOOK = readFileSync(new URL('../assets/look.css', import.meta.url), 'utf8');
const MASCOT = `data:image/webp;base64,${readFileSync(new URL('../assets/mascot.webp', import.meta.url)).toString('base64')}`;

// This page's own layout, in the look's terms only (suslik/test/pair-page.test.js: no colour and no token of its own).
// Laid out like the setup page on a phone: the figure's head above the card, the card's buttons full width.
const LAYOUT = `
body { margin: 0; box-sizing: border-box; min-height: 100vh; padding: 0 1rem 1.5rem; display: flex; flex-direction: column; align-items: center; }
main { box-sizing: border-box; width: 100%; max-width: 28rem; margin-top: 0.25rem; }
main .button { align-self: stretch; }
.more { display: flex; flex-direction: column; gap: 0.75rem; border-top: 1px solid var(--card-edge); padding-top: 1.25rem; }
.more h2 { font-size: 1.05rem; line-height: 1.3; }
.note { font-size: 0.9rem; }
main > section:not(.more) { display: contents; }
main > section[hidden] { display: none; }
main > section > h1 + p { font-size: 1.05rem; margin-top: -0.35rem; }
`;

const STYLE = LOOK + LAYOUT.trim();

export const STYLE_HASH = crypto.createHash('sha256').update(STYLE).digest('base64');

const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

export function normalizeCode (code) {
  return typeof code === 'string' ? code.toUpperCase().replace(/[\s-]/g, '') : '';
}

const shell = (title, body) => ({
  styleHash: STYLE_HASH,
  html: `<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<meta name="robots" content="noindex">
<title>${esc(title)}</title>
<style>${STYLE}</style>
</head>
<body>
<img class="mascot" src="${MASCOT}" alt="" aria-hidden="true" width="437" height="559">
<main class="card">
${body}
</main>
</body>
</html>
`,
});

/** iPhone, iPod or an iPad that says so: Safari there cannot open Android's intent:// link. */
export function isIos (userAgent) {
  return /\b(iPhone|iPad|iPod)\b/.test(String(userAgent || ''));
}

/** The experimental instance's apps (docs/CHANNELS.md): their own Android package and link scheme ("Suslik Exp"). */
export const EXPERIMENTAL_SUFFIX = '.exp';
export const EXPERIMENTAL_SCHEME = 'suslik-exp';

export function pairPage ({ origin, code, userAgent = '', experimental = false, basePath = '' }) {
  const c = normalizeCode(code);
  if (!CODE_RE.test(c)) {
    return shell('Suslik pairing', `<h1>This link is incomplete</h1>
<p>The pairing code is missing or mistyped. Scan the code on your setup page again, or ask for a new one.</p>`);
  }
  const server = encodeURIComponent(origin);
  // An experimental instance pairs the separate "Suslik Exp" apps: their package and scheme, and the Android app this
  // server serves itself (its exp- build); the Mac app comes from its exp- releases, the iPhone one is not out yet.
  const pkg = experimental ? ANDROID_PACKAGE + EXPERIMENTAL_SUFFIX : ANDROID_PACKAGE;
  const apk = experimental ? `${origin}${basePath}/app/suslik.apk` : APK_URL;
  const mac = experimental ? 'https://github.com/jagajaga/suslik-mac/releases?q=exp-' : MAC_URL;
  const intent = `intent://pair?server=${server}&code=${c}#Intent;scheme=suslik;package=${pkg};S.browser_fallback_url=${encodeURIComponent(apk)};end`;
  const appLink = `${experimental ? EXPERIMENTAL_SCHEME : 'suslik'}://pair?server=${server}&code=${c}`;
  const iphoneApp = experimental ? '<p class="note">Suslik Exp for iPhone is not out yet.</p>'
    : TESTFLIGHT_URL ? `<a class="button quiet" href="${esc(TESTFLIGHT_URL)}">Get the iPhone app</a>` : `<p class="note">${esc(IPHONE_INVITE_TEXT)}</p>`;
  // No time on it: the setup page's code lasts until the first device pairs (a day at most), an app's own 15 minutes.
  const note = '<p class="note">Just installed the app? Come back here and tap Open in Suslik again.</p>';
  if (isIos(userAgent)) {
    return shell('Open Suslik', `<h1>Pair Suslik</h1>
<p>Open the app on this device to connect it to your server.</p>
<a class="button" href="${esc(appLink)}">Open in Suslik</a>
<section class="more">
<h2>No app yet</h2>
${iphoneApp}
</section>
${note}`);
  }
  return shell('Open Suslik', `<h1>Pair Suslik</h1>
<p>Open the app on this device to connect it to your server.</p>
<a class="button" href="${esc(intent)}">Open in Suslik</a>
<a class="button quiet" href="${esc(appLink)}">Open on iPhone or Mac</a>
<section class="more">
<h2>No app yet</h2>
<a class="button quiet" href="${esc(apk)}">Get the Android app</a>
<a class="button quiet" href="${esc(mac)}">Get the Mac app</a>
${iphoneApp}
</section>
${note}`);
}

// The Suslik-to-Suslik invite's landing page (docs/CIRCLES.md §10.4): another owner's app shows
// <server>/peer#<code>, and this page hands the code to this owner's app. The code stays in the fragment, which no
// browser sends, so this server never sees it and the page is the same for every invite. One hashed inline script
// copies the fragment into the buttons; Android gets it through intent://peer?c=<code> (an intent link has its own
// fragment), the iPhone and the Mac through <scheme>://peer#<code>.
export const PEER_CODE_RE = /^[A-Za-z0-9_-]{40,600}$/;
const PEER_SCRIPT = `(function(){var c=location.hash.slice(1);if(!${PEER_CODE_RE}.test(c))return;`
  + `var a=document.querySelectorAll("a[data-peer]");for(var i=0;i<a.length;i++)a[i].href=a[i].getAttribute("data-peer").replace("{c}",c);`
  + `document.getElementById("ok").hidden=false;document.getElementById("bad").hidden=true;})();`;
export const PEER_SCRIPT_HASH = crypto.createHash('sha256').update(PEER_SCRIPT).digest('base64');

export function peerPage ({ userAgent = '', experimental = false } = {}) {
  const pkg = experimental ? ANDROID_PACKAGE + EXPERIMENTAL_SUFFIX : ANDROID_PACKAGE;
  const scheme = experimental ? EXPERIMENTAL_SCHEME : 'suslik';
  const intent = `intent://peer?c={c}#Intent;scheme=${scheme};package=${pkg};end`;
  const appLink = `${scheme}://peer#{c}`;
  const buttons = isIos(userAgent)
    ? `<a class="button" href="#" data-peer="${esc(appLink)}">Open in Suslik</a>`
    : `<a class="button" href="#" data-peer="${esc(intent)}">Open in Suslik</a>
<a class="button quiet" href="#" data-peer="${esc(appLink)}">Open on iPhone or Mac</a>`;
  const page = shell('Connect a Suslik', `<section id="ok" hidden>
<h1>Connect a Suslik</h1>
<p>Someone invited your Suslik to connect with theirs. Open the invite in your Suslik app: there you say whose Suslik it is, and you both compare a safety number before it counts as verified.</p>
${buttons}
</section>
<section id="bad">
<h1>This link is incomplete</h1>
<p>The invite is missing or cut off. Ask for the link again, or scan the QR code in their Suslik app.</p>
</section>`);
  return { styleHash: page.styleHash, scriptHash: PEER_SCRIPT_HASH,
    html: page.html.replace('</body>', `<script>${PEER_SCRIPT}</script>\n</body>`) };
}

/** A one-message page in the same look (the end of "Link account" in the browser): a heading, a line, one button. */
export function messagePage ({ title, heading, text, button = null }) {
  const b = button && /^(suslik|https):\/\//.test(String(button.href)) ? `\n<a class="button" href="${esc(button.href)}">${esc(button.label)}</a>` : '';
  return shell(title, `<h1>${esc(heading)}</h1>
<p>${esc(text)}</p>${b}`);
}

/** Digital Asset Links for the app's link handling, signed with the release certificate (or `certSha256`; '' = none). */
export function assetLinks (certSha256 = ANDROID_CERT_SHA256, { experimental = false } = {}) {
  const cert = String(certSha256 || '').trim();
  if (!cert) return [];
  return [{
    relation: ['delegate_permission/common.handle_all_urls'],
    target: { namespace: 'android_app', package_name: experimental ? ANDROID_PACKAGE + EXPERIMENTAL_SUFFIX : ANDROID_PACKAGE,
      sha256_cert_fingerprints: [cert] },
  }];
}
