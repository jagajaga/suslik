// SPDX-License-Identifier: AGPL-3.0-only
// The only place that makes an <a>. A link is made only for a URL on this list.
const LINK_PREFIXES = [
  'suslik://pair?',
  'https://github.com/jagajaga/',
  // the iPhone app's public TestFlight beta (done.js)
  'https://testflight.apple.com/join/',
  // TestFlight itself, and the authenticator apps the done screen names (done.js)
  'https://apps.apple.com/app/testflight/id899247664',
  'https://apps.apple.com/app/google-authenticator/id388497605',
  'https://play.google.com/store/apps/details?id=com.google.android.apps.authenticator2',
  'https://console.hetzner.cloud/',
  // where backups go (backups.js): Hetzner's S3 credentials
  'https://console.hetzner.com/projects',
  'https://cloud.digitalocean.com/',
  'https://console.anthropic.com/',
  'https://platform.openai.com/',
  'https://claude.ai/',
  // Claude's sign-in page (signin.js CLAUDE_SIGNIN, scripts/subscription_signin.py CLAUDE)
  'https://claude.com/cai/oauth/authorize?',
  'https://auth.openai.com/',
  // where the "More features" keys come from (keys.js)
  'https://elevenlabs.io/app/settings/api-keys',
  'https://console.cloud.google.com/apis/credentials',
  'https://serpapi.com/manage-api-key',
  'https://app.travelpayouts.com/profile/api-token',
  'https://my.telegram.org/apps',
  'https://platform.deepseek.com/api_keys',
  'https://app.fireflies.ai/integrations/custom/fireflies',
  // the guides of the modules the apps cannot add yet (services.js `guide`)
  'https://github.com/jagajaga/suslik/blob/main/docs/',
];

const LINKS_BAD_RE = new RegExp('[\\s\\\\\\u0000-\\u001f\\u007f-\\u009f\\u2028\\u2029]');
// The new server's one-time "Sign in with Google" (services.js googleSigninLink; suslik/src/connect.js
// registerGoogleSetupLink): on the server's own name, that one path, a 43-character token and the parts asked for.
const LINKS_SERVER_RE = new RegExp('^https://[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?/api/v1/connect/google/from-setup\\?t=[A-Za-z0-9_-]{43}'
  + '(?:&parts=(?:gmail|calendar|contacts)(?:,(?:gmail|calendar|contacts)){0,2})?$');

// Returns url when it is safe to link, else null. Whitespace, control characters and backslashes
// are refused so the browser cannot read the URL differently from this check.
export function safeLink(url) {
  if (typeof url !== 'string') return null;
  if (LINKS_BAD_RE.test(url)) return null;
  return LINK_PREFIXES.some((p) => url.startsWith(p)) || LINKS_SERVER_RE.test(url) ? url : null;
}

// An <a> with the text as text; null when the URL is not safe. https links open in a new tab so
// the page (and a running setup) stays; the app link does not.
export function anchor(text, url, doc = document) {
  const href = safeLink(url);
  if (href === null) return null;
  const a = doc.createElement('a');
  a.textContent = text;
  a.href = href;
  a.setAttribute('rel', 'noopener noreferrer');
  if (href.startsWith('https://')) a.setAttribute('target', '_blank');
  return a;
}
