// SPDX-License-Identifier: AGPL-3.0-only

// What an app install reports about itself, so push problems are visible without the phone.
// Only these fields are kept; strings are capped; nothing secret (no tokens) is accepted.

const FIELDS = {
  appVersionName: 'string', appVersionCode: 'number', androidSdk: 'number', model: 'string',
  playServices: 'string', firebaseConfigured: 'boolean', fcmToken: 'boolean', pushActive: 'boolean',
  pushRegistered: 'boolean', lastPushError: 'string', notificationsPermission: 'boolean',
  notificationsEnabled: 'boolean', foregroundService: 'boolean', backgroundConnection: 'boolean',
  batteryOptimized: 'boolean',
};

/**
 * Sections of counts the app adds (flat: numbers, booleans, short strings): `files` (photos and files sent, kept,
 * fetched — SusDiagnostics, since 0.29.1.47766), `uploads` (the recordings watcher) and `updates` (the app's own update
 * check: checkedAt, problem, pending, available; update-health.js). They were dropped here until 2026-11-15, which hid
 * why the owner's sent photos stayed blank.
 */
const SECTIONS = ['files', 'uploads', 'updates'];
const SECTION_KEY = /^[A-Za-z][A-Za-z0-9_]{0,39}$/;

/** A string that reads as a credential: one unbroken run of 16+ letters, digits and -_./+= with both letters and digits. */
const CREDENTIAL = /(?=[^\s]*\d)(?=[^\s]*[A-Za-z])[A-Za-z0-9_\-./+=]{16,}/;

function cleanSection (v) {
  if (v == null || typeof v !== 'object' || Array.isArray(v)) return null;
  const out = {};
  for (const [k, x] of Object.entries(v).slice(0, 40)) {
    if (!SECTION_KEY.test(k)) continue;
    if (typeof x === 'number' && Number.isFinite(x)) out[k] = x;
    else if (typeof x === 'boolean') out[k] = x;
    else if (typeof x === 'string' && !CREDENTIAL.test(x)) out[k] = x.replace(/[\u0000-\u001f]+/g, ' ').slice(0, 200);
  }
  return out;
}

export function cleanDiagnostics (body) {
  const out = {};
  for (const [k, type] of Object.entries(FIELDS)) {
    const v = body?.[k];
    if (v == null || typeof v !== type) continue;
    if (type === 'string') out[k] = v.replace(/[\u0000-\u001f]+/g, ' ').slice(0, 300);
    else if (type === 'number') { if (Number.isFinite(v)) out[k] = v; }
    else out[k] = v;
  }
  for (const k of SECTIONS) {
    const v = cleanSection(body?.[k]);
    if (v) out[k] = v;
  }
  return out;
}

/** One log line: field=value pairs (strings quoted). */
export function diagnosticsLine (deviceId, d) {
  return `diagnostics: device ${deviceId} ` + Object.entries(d).map(([k, v]) => `${k}=${typeof v === 'string' || (v && typeof v === 'object') ? JSON.stringify(v) : v}`).join(' ');
}
