// SPDX-License-Identifier: AGPL-3.0-only

// The pairing landing page (contract §5): the QR code on the setup page opens <server>/pair?code=… in the phone's
// camera app, and this page hands the code to the app. Static HTML: no script, no third-party load, one hashed inline
// style. It never checks or spends the code (a link preview must not), and nothing here is logged.
import crypto from 'node:crypto';
import { PAIR_ALPHABET } from './pairing.js';

export const ANDROID_PACKAGE = 'me.jagajaga.suslik';
/** The release certificate's SHA-256, a public value: jagajaga/suslik-android `.github/release-cert.sha256`. */
export const ANDROID_CERT_SHA256 = '91:D0:30:23:2D:27:CF:CB:7F:C0:9A:59:CF:5A:2A:6E:9C:5C:5D:77:17:52:79:C7:1E:D5:F0:4E:C2:10:BD:E6';
export const APK_URL = 'https://github.com/jagajaga/suslik-android/releases/latest/download/suslik.apk';
export const MAC_URL = 'https://github.com/jagajaga/suslik-mac/releases/latest/download/Suslik.zip';

const CODE_RE = new RegExp(`^[${PAIR_ALPHABET}]{8}$`);

const STYLE = `
:root{color-scheme:light dark;--bg:#f6f5f1;--fg:#1d1d1b;--mut:#5f5e57;--card:#ffffff;--line:#d9d6cc;--edge:#938f83;--btn:#1f5f4a;--btnfg:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#161815;--fg:#f0efe8;--mut:#a3a298;--card:#202320;--line:#43483e;--edge:#6c7266;--btn:#7bc9a8;--btnfg:#0e1a14}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px;background:var(--bg);color:var(--fg);font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
main{width:100%;max-width:26rem;padding:28px 22px;background:var(--card);border:1px solid var(--line);border-radius:16px}
h1{margin:0 0 6px;font-size:1.4rem;line-height:1.2}
p{margin:0 0 18px;color:var(--mut)}
a.btn{display:block;min-height:48px;padding:13px 16px;margin:0 0 10px;border-radius:12px;background:var(--btn);color:var(--btnfg);font-weight:600;text-align:center;text-decoration:none}
a.alt{background:transparent;color:var(--fg);border:1px solid var(--edge);font-weight:500}
h2{margin:22px 0 8px;font-size:.85rem;font-weight:600;color:var(--mut);text-transform:uppercase;letter-spacing:.06em}
.note{margin:16px 0 0;font-size:.9rem}
`.trim();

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
<main>
${body}
</main>
</body>
</html>
`,
});

export function pairPage ({ origin, code }) {
  const c = normalizeCode(code);
  if (!CODE_RE.test(c)) {
    return shell('Suslik pairing', `<h1>This link is incomplete</h1>
<p>The pairing code is missing or mistyped. Scan the code on your setup page again, or ask for a new one.</p>`);
  }
  const server = encodeURIComponent(origin);
  const intent = `intent://pair?server=${server}&code=${c}#Intent;scheme=suslik;package=${ANDROID_PACKAGE};S.browser_fallback_url=${encodeURIComponent(APK_URL)};end`;
  const appLink = `suslik://pair?server=${server}&code=${c}`;
  return shell('Open Suslik', `<h1>Pair Suslik</h1>
<p>Open the app on this device to connect it to your server.</p>
<a class="btn" href="${esc(intent)}">Open in Suslik</a>
<a class="btn" href="${esc(appLink)}">Open in Suslik for Mac</a>
<h2>No app yet</h2>
<a class="btn alt" href="${esc(APK_URL)}">Get the Android app</a>
<a class="btn alt" href="${esc(MAC_URL)}">Get the Mac app</a>
<p class="note">Just installed the app? Come back here and tap Open in Suslik again. This link works for 15&nbsp;minutes.</p>`);
}

/** Digital Asset Links for the app's link handling, signed with the release certificate (or `certSha256`; '' = none). */
export function assetLinks (certSha256 = ANDROID_CERT_SHA256) {
  const cert = String(certSha256 || '').trim();
  if (!cert) return [];
  return [{
    relation: ['delegate_permission/common.handle_all_urls'],
    target: { namespace: 'android_app', package_name: ANDROID_PACKAGE, sha256_cert_fingerprints: [cert] },
  }];
}
