// SPDX-License-Identifier: AGPL-3.0-only
// The "Backups" step: where the nightly encrypted backup goes. Pure; backups-step.js draws it.
//
// The owner picks an S3-compatible bucket (Hetzner Object Storage, DigitalOcean Spaces, or any other), or no backups.
// Neither Hetzner nor DigitalOcean lets this page make the bucket's keys with the server token without sending them
// through it, so the person makes them in the provider's console (the steps are its own words) and pastes them here.
// The four values are "More features"-style keys (Gate/Wire.lean FeatureKey codes 26-29): the gate sends them only to
// the new server, once it asks, never to the provider. The server checks the bucket itself (scripts/backup_dest.py:
// writes, reads back and deletes a test object; makes the bucket when none is named) before it says backups are on.
import { menu } from './paths.js';

// The server's names for them (stack/setup/status.py BACKUP_KEYS, scripts/backup_dest.py KEYS).
// The first four are an S3-compatible bucket; then the kind ('s3' or 'storagebox') and a Hetzner Storage
// Box's sftp host and user.
export const BACKUP_KEY_NAMES = ['BACKUP_S3_ENDPOINT', 'BACKUP_S3_BUCKET', 'BACKUP_S3_ACCESS_KEY', 'BACKUP_S3_SECRET_KEY',
  'BACKUP_KIND', 'BACKUP_SFTP_HOST', 'BACKUP_SFTP_USER'];

// Where the apps change it later (suslik-android, suslik-mac: Settings ▸ Backups).
export const APP_BACKUPS = menu('Settings', 'Backups');

// Hetzner Object Storage's locations and DigitalOcean's Spaces regions: <id>.your-objectstorage.com,
// <id>.digitaloceanspaces.com.
export const HETZNER_LOCATIONS = [
  { id: 'fsn1', label: 'Falkenstein, Germany' },
  { id: 'nbg1', label: 'Nuremberg, Germany' },
  { id: 'hel1', label: 'Helsinki, Finland' },
];
export const SPACES_REGIONS = [
  { id: 'nyc3', label: 'New York' }, { id: 'sfo3', label: 'San Francisco 3' }, { id: 'sfo2', label: 'San Francisco 2' },
  { id: 'ams3', label: 'Amsterdam' }, { id: 'fra1', label: 'Frankfurt' }, { id: 'lon1', label: 'London' },
  { id: 'tor1', label: 'Toronto' }, { id: 'sgp1', label: 'Singapore' }, { id: 'blr1', label: 'Bangalore' },
  { id: 'syd1', label: 'Sydney' }, { id: 'atl1', label: 'Atlanta' }, { id: 'ric1', label: 'Richmond' },
];

// What each choice says, in the provider's own words for its console.
export const BACKUP_HOW = {
  hetzner: {
    title: 'Hetzner Object Storage',
    summary: 'Paste the keys of a Hetzner Object Storage bucket. At most about €6.50 a month.',
    url: 'https://console.hetzner.com/projects',
    linkText: 'Open the Hetzner Console',
    steps: [
      'In the Hetzner Console open a project (or make one with + New project).',
      `In the menu on the left: ${menu('Security', 'S3 Credentials', 'Generate credentials')}.`,
      'Name them Suslik backups, then copy the access key and the secret key. Hetzner shows the secret key only once.',
    ],
    cost: 'Hetzner bills Object Storage by the hour, at most about €6.50 a month plus VAT, while a bucket exists.',
  },
  digitalocean: {
    title: 'DigitalOcean Spaces',
    summary: 'Paste the keys of a DigitalOcean Space. From $5 a month.',
    url: 'https://cloud.digitalocean.com/spaces/access_keys',
    linkText: 'Open Spaces access keys at DigitalOcean',
    steps: [
      `In DigitalOcean open ${menu('Spaces Object Storage', 'Access Keys', 'Create Access Key')}.`,
      'Choose Full Access, name it Suslik backups, and click Create Access Key.',
      'Copy the access key and the secret key. DigitalOcean shows the secret key only once.',
    ],
    cost: 'DigitalOcean charges for Spaces from $5 a month.',
  },
  s3: {
    title: 'Another S3-compatible storage',
    summary: 'Paste the address, bucket and keys of any S3 service.',
    steps: [
      'Make a private bucket at your storage provider (Amazon S3, Backblaze B2, Cloudflare R2, Wasabi or any other S3 service).',
      'Make an access key that may read and write that bucket.',
      'Paste the service\'s S3 address, the bucket\'s name and both keys below.',
    ],
    cost: null,
  },
};

export const BACKUP_INTRO = 'Every night Suslik saves an encrypted copy of everything, and your chat photos, to storage of your own.';
// The rest, for whoever opens "How it works" (backups-step.js), the same for every place.
export const BACKUP_DETAILS = [
  'Everything is encrypted on your server before it leaves it: your memory, notes, chats and settings, and the photos and files from your chats, which then do not fill your server\'s disk.',
  'Your new server writes, reads back and deletes a test file there before it says backups are on.',
];
export const BACKUP_KEY_NOTE = 'The keys go only to your new server, once it asks for them, never to your cloud provider.';
export const BACKUP_LATER = `Change it later in the Suslik app: ${APP_BACKUPS}.`;
export const BACKUP_LATER_TEXT = `Your server starts without backups. Turn them on in the Suslik app (${APP_BACKUPS}); until you do, the app's inbox reminds you.`;
export const BACKUP_SKIP_WARNING = 'Without backups, losing this server loses your memory, notes and chat history for '
  + 'good, and photos and files from your chats are kept on its own disk, which a long history can fill. '
  + `You can set backups up later in the Suslik app: ${APP_BACKUPS}.`;

// The gate's featureByte (Gate/Wire.lean): [A-Za-z0-9_.:/+=-], 1-512 bytes. The server checks the same shapes
// (scripts/backup_dest.py).
const HOST_RE = new RegExp('^(?=.{3,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$');
const BUCKET_RE = new RegExp('^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$');
const ACCESS_RE = new RegExp('^[A-Za-z0-9_.:/+=-]{4,256}$');
const SECRET_RE = new RegExp('^[A-Za-z0-9_.:/+=-]{8,512}$');

/** The host an endpoint names: https:// and a trailing / dropped, lower case; '' for nothing. */
export function endpointHost(text) {
  let t = typeof text === 'string' ? text.trim().toLowerCase() : '';
  if (t.startsWith('https://')) t = t.slice('https://'.length);
  if (t.endsWith('/')) t = t.slice(0, -1);
  return t;
}

/** The Object Storage location nearest the server's region: its own when it has one, else Falkenstein. */
export function hetznerLocationFor(region) {
  const r = typeof region === 'string' ? region : '';
  return HETZNER_LOCATIONS.find((l) => r.startsWith(l.id)) ? r.slice(0, 4) : 'fsn1';
}

/** The Spaces region for a droplet's region: the same one when it has Spaces, else one in the same city, else Amsterdam. */
export function spacesRegionFor(region) {
  const r = typeof region === 'string' ? region : '';
  if (SPACES_REGIONS.some((s) => s.id === r)) return r;
  const city = SPACES_REGIONS.find((s) => r.length > 3 && s.id.slice(0, 3) === r.slice(0, 3));
  return city ? city.id : 'ams3';
}

/** A Storage Box's location for the server's region: Hetzner has them in Falkenstein and Helsinki only. */
export function hetznerBoxLocationFor(region) {
  return typeof region === 'string' && region.startsWith('hel1') ? 'hel1' : 'fsn1';
}

// What the page makes for the person with the cloud token (backup-auto.js): nothing to copy.
export const BACKUP_AUTO = {
  storagebox: {
    label: 'A Storage Box at Hetzner',
    hint: 'Made for you, nothing to copy.',
    summary: 'Suslik makes a 1 TB Storage Box in your Hetzner account. About €3.20 a month.',
    how: [
      'It is made once your server is up, in Falkenstein or Helsinki, whichever is nearer.',
      'Your server reaches it with a key of its own: there is no password to keep.',
      'The price includes VAT. Hetzner bills it until you delete the Storage Box.',
    ],
  },
  spaces: {
    label: 'Spaces at DigitalOcean',
    hint: 'Made for you, nothing to copy.',
    summary: 'Suslik makes a private bucket in your DigitalOcean account. From $5 a month.',
    how: [
      'This page makes a Spaces key with your token, and your server makes the bucket with it, near the server.',
      'DigitalOcean bills Spaces until you delete the bucket.',
    ],
  },
};

/** The choices a path offers, the recommended first: the cloud provider's own storage, made for the person; on
 * Linux (and another provider) the S3 services, with their console steps. */
export function backupChoices(provider) {
  if (provider === 'hetzner') return ['storagebox', 's3', 'none'];
  if (provider === 'digitalocean') return ['spaces', 's3', 'none'];
  return ['later', 'hetzner', 'digitalocean', 's3', 'none'];
}

/** The default choice for a path: the cloud provider's own storage, made for the person; on Linux (and another
 * provider), "later, in the app": nothing to fill in now, and the app's inbox reminds the owner until backups are on. */
export function defaultChoice(provider) {
  return provider === 'hetzner' ? 'storagebox' : provider === 'digitalocean' ? 'spaces' : 'later';
}

/**
 * state: { choice: hetzner|digitalocean|s3|none|null, place, region, endpoint, bucket, accessKey, secretKey }.
 * Returns { ready, errors: {field: text}, endpoint (the host the keys go to), values: {NAME: value} (empty for none) }.
 * `ready` needs a choice: no backups is a choice the person makes, never the default.
 */
export function backupsModel(state = {}) {
  const errors = {};
  const choice = state.choice ?? null;
  if (choice === null) return { ready: false, errors: { choice: 'Choose where backups go, or no backups.' }, endpoint: '', values: {} };
  if (choice === 'none' || choice === 'later') return { ready: true, errors, endpoint: '', values: {} };
  if (choice === 'storagebox' || choice === 'spaces') return { ready: true, errors, endpoint: '', values: {}, auto: choice };
  const host = choice === 'hetzner' ? `${state.place || 'fsn1'}.your-objectstorage.com`
    : choice === 'digitalocean' ? `${state.region || 'ams3'}.digitaloceanspaces.com` : endpointHost(state.endpoint);
  const bucket = typeof state.bucket === 'string' ? state.bucket.trim() : '';
  const access = typeof state.accessKey === 'string' ? state.accessKey.trim() : '';
  const secret = typeof state.secretKey === 'string' ? state.secretKey.trim() : '';
  if (choice === 's3') {
    if (host === '') errors.endpoint = 'Paste the S3 address, such as s3.eu-central-1.amazonaws.com.';
    else if ((state.endpoint ?? '').trim().toLowerCase().startsWith('http://') || !HOST_RE.test(host)) {
      errors.endpoint = 'That is not an S3 address: a host name such as s3.eu-central-1.amazonaws.com, or https:// and that name.';
    }
    if (bucket === '') errors.bucket = 'Name the bucket backups go to.';
  }
  if (bucket !== '' && (!BUCKET_RE.test(bucket) || bucket.includes('..'))) {
    errors.bucket = 'A bucket name has 3 to 63 lower-case letters, digits, dots and dashes, and starts and ends with a letter or digit.';
  }
  if (access === '') errors.accessKey = 'Paste the access key.';
  else if (!ACCESS_RE.test(access)) errors.accessKey = 'An access key has only letters, digits and _ . : / + = -';
  if (secret === '') errors.secretKey = 'Paste the secret key.';
  else if (!SECRET_RE.test(secret)) errors.secretKey = 'A secret key has only letters, digits and _ . : / + = -';
  const ready = Object.keys(errors).length === 0;
  const values = ready ? {
    BACKUP_S3_ENDPOINT: host, ...(bucket ? { BACKUP_S3_BUCKET: bucket } : {}), BACKUP_S3_ACCESS_KEY: access, BACKUP_S3_SECRET_KEY: secret,
  } : {};
  return { ready, errors, endpoint: host, values };
}

/** The gate events for where backups go: each value as a secret. SETUP_KEYS comes with the keys' own (keys.js). */
export function backupEvents(state = {}) {
  const m = backupsModel(state);
  if (!m.ready) throw new Error('where backups go is not ready: ' + Object.keys(m.errors).join(', '));
  return Object.entries(m.values).map(([key, value]) => ({ kind: 'setSecret', key, value }));
}

/**
 * The done screen's Backups line, from the server's result.backup (stack/setup/status.py note_backup):
 * { tone: ok|warn|error, text }. Never a key, never a path.
 */
export function backupLine(backup) {
  const b = backup && typeof backup === 'object' ? backup : null;
  const said = (x) => (typeof x === 'string' && x.trim() !== '' ? x.trim() : null);
  if (b === null) return { tone: 'warn', text: `Backups: this server did not say. Look in the Suslik app: ${APP_BACKUPS}.` };
  const where = said(b.where);
  if (b.state === 'on' && b.first === 'ok') {
    return { tone: 'ok', text: `Backups: on, to ${where ?? 'your bucket'}. The first backup worked, and restoring it as a test worked too.` };
  }
  if (b.state === 'on' && b.first === 'running') return { tone: 'warn', text: `Backups: on, to ${where ?? 'your bucket'}. The first backup is still running.` };
  if (b.state === 'on') return { tone: 'error', text: `Backups: on, to ${where ?? 'your bucket'}, but the first backup did not work. ${said(b.message) ?? ''}`.trim() };
  if (b.state === 'failed') return { tone: 'error', text: `Backups: off. ${said(b.message) ?? `The bucket did not pass the server's check. ${BACKUP_LATER}`}` };
  return { tone: 'warn', text: `Backups: off. ${said(b.message) ?? BACKUP_SKIP_WARNING}` };
}

/** Where chat photos and files are kept, as the server said it (result.backup.media), or null. */
export function mediaLine(backup) {
  const m = backup && typeof backup === 'object' && typeof backup.media === 'string' ? backup.media.trim() : '';
  return m === '' ? null : m;
}

/** The progress row's detail while the server checks the bucket and makes the first backup. */
export function backupProgress(backup) {
  const b = backup && typeof backup === 'object' ? backup : null;
  if (b === null) return null;
  if (b.state === 'checking') return 'Checking the bucket from your server…';
  if (b.state === 'failed') return 'The bucket did not pass the check: backups stay off. Setup goes on.';
  if (b.state === 'off') return 'Backups are off.';
  if (b.first === 'running') return 'Making the first backup and restoring it as a test…';
  if (b.first === 'ok') return 'The first backup and its restore test worked.';
  if (b.first === 'failed') return 'The first backup did not work: the last screen says why.';
  return 'The bucket passed the check.';
}

