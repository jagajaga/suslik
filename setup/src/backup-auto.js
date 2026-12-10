// SPDX-License-Identifier: AGPL-3.0-only
// Where backups go, made for the person with the cloud token, no clicks:
//
// - Hetzner: a Storage Box (1 TB, bx11) in the server's location or the nearest one. The box's password is made here
//   and goes only to Hetzner (the gate's `boxPassword`); the server reaches the box over sftp with its OWN key, whose
//   public half it shows in its status (`backup_ssh_key`), which the gate puts in the box. So no backup credential
//   ever crosses this page to the server: only the box's address and user (BACKUP_SFTP_HOST/USER), once it is active.
// - DigitalOcean: a Spaces access key (the gate's `createSpacesKey`), whose two halves go only to the server as the
//   bucket's keys (BACKUP_S3_*); the server makes the private bucket itself in the droplet's region.
//
// The server asks for its keys during the install (action `keys`); they are sent once, so `sendKeys` waits here
// until the box is ready (or has failed), at most BOX_WAIT_MS. Nothing here fails setup: a box or key that could not
// be made leaves backups off, and the server and the done screen say so.

import { APP_BACKUPS, hetznerBoxLocationFor, spacesRegionFor } from './backups.js';

export const BOX_POLL_MS = 5000;
export const BOX_WAIT_MS = 10 * 60 * 1000;
// A-Z, a-z and 2-9 by their codes, less I, O, l and 0/1 that look alike
const SPAN = (from, n) => Array.from({ length: n }, (_, i) => String.fromCharCode(from + i)).join('');
const BOX_ALPHABET = (SPAN(65, 26) + SPAN(97, 26) + SPAN(50, 8)).split('').filter((c) => c !== 'I' && c !== 'O' && c !== 'l').join('');

/** A Storage Box password by Hetzner's policy: 32 characters with upper, lower, digit and a special character. */
export function newBoxPassword(random = (n) => crypto.getRandomValues(new Uint8Array(n))) {
  const bytes = random(40);
  let out = '';
  for (let i = 0; out.length < 28 && i < bytes.length; i++) {
    const b = bytes.at(i);
    if (b < 232) out += BOX_ALPHABET.charAt(b % BOX_ALPHABET.length);
  }
  return 'Aa1-' + out;
}

/** The box's state from a GET answer's body: {ready, host, user, failed}. */
export function boxState(body) {
  let j = null;
  try { j = JSON.parse(body); } catch (e) { j = null; }
  const b = j && typeof j === 'object' && j.storage_box && typeof j.storage_box === 'object' ? j.storage_box : null;
  if (b === null) return { ready: false, host: null, user: null, id: null };
  const host = typeof b.server === 'string' ? b.server : null;
  const user = typeof b.username === 'string' ? b.username : null;
  const id = Number.isInteger(b.id) ? b.id : null;
  return { ready: b.status === 'active' && host !== null && user !== null, host, user, id };
}

/** The id of the box named `name` in a list answer ({"storage_boxes": [...]}), or null. */
export function foundBox(body, name) {
  let j = null;
  try { j = JSON.parse(body); } catch (e) { j = null; }
  const list = j && Array.isArray(j.storage_boxes) ? j.storage_boxes : [];
  const b = list.find((x) => x && x.name === name && Number.isInteger(x.id));
  return b ? b.id : null;
}

/** The Spaces key's two halves from the create answer's body, or null. */
export function spacesKeyOf(body) {
  let j = null;
  try { j = JSON.parse(body); } catch (e) { j = null; }
  const k = j && typeof j === 'object' && j.key && typeof j.key === 'object' ? j.key : null;
  if (k === null || typeof k.access_key !== 'string' || typeof k.secret_key !== 'string') return null;
  return { accessKey: k.access_key, secretKey: k.secret_key };
}

// What the progress card says while the place is being made.
export const AUTO_TEXT = {
  boxMaking: 'Making your Storage Box at Hetzner…',
  boxReady: 'Your Storage Box is ready.',
  boxFailed: 'The Storage Box could not be made at Hetzner; setup goes on without backups. Set them up later in the Suslik app: ' + APP_BACKUPS + '.',
  keyMaking: 'Making the key for your backups at DigitalOcean…',
  keyReady: 'The key for your backups is ready.',
  keyFailed: 'DigitalOcean did not make a key for backups; setup goes on without them. Set them up later in the Suslik app: ' + APP_BACKUPS + '.',
};

/**
 * deps: { api (createApi's, with on), provider ('hetzner'|'digitalocean'), region, serverName, now, later(fn, ms) -> cancel }.
 * Returns { atCreate(), onStatus(body), sendKeys(send), text(), boxId(), dispose() }.
 */
export function backupAutomation(deps) {
  const { api, provider } = deps;
  const now = deps.now ?? (() => Date.now());
  const later = deps.later ?? ((f, ms) => { const id = setTimeout(f, ms); return () => clearTimeout(id); });
  let phase = 'idle';            // idle -> making -> ready | failed
  let text = null;
  let boxId = null;
  let startedAt = 0;
  let pendingSend = null;
  let cancel = null;
  let lookups = 0;
  const boxName = `${deps.serverName}-backups`;
  const offs = [];

  const settle = (ok, words) => {
    phase = ok ? 'ready' : 'failed';
    text = words;
    if (cancel) cancel();
    cancel = null;
    if (pendingSend) { const s = pendingSend; pendingSend = null; s(); }
    if (deps.onChange) deps.onChange();
  };

  if (provider === 'hetzner') {
    offs.push(api.on('storageBox', (note) => {
      if (phase !== 'making') return;
      const st = Number(note.status);
      if (note.op === 'create') {
        // no answer, or the provider's own trouble: the box may exist anyway; the gate looks it up by its name
        if (st === 0 || st >= 500) { lookups++; api.getStorageBox(); return; }
        if (st < 200 || st >= 300) { settle(false, AUTO_TEXT.boxFailed); return; }
        boxId = boxState(note.body).id;
        if (boxId === null) { settle(false, AUTO_TEXT.boxFailed); return; }
        poll();
      } else if (note.op === 'find') {
        boxId = foundBox(note.body, boxName);
        if (boxId !== null) poll();
        else if (lookups < 3 && now() - startedAt < BOX_WAIT_MS) { lookups++; cancel = later(() => api.getStorageBox(), BOX_POLL_MS); }
        else settle(false, AUTO_TEXT.boxFailed);
      } else if (note.op === 'get') {
        const s = st >= 200 && st < 300 ? boxState(note.body) : null;
        if (s && s.ready) {
          api.setSecret('BACKUP_SFTP_HOST', s.host);
          api.setSecret('BACKUP_SFTP_USER', s.user);
          settle(true, AUTO_TEXT.boxReady);
        } else poll();
      }
    }));
  } else if (provider === 'digitalocean') {
    offs.push(api.on('spacesKey', (note) => {
      if (phase !== 'making' || note.op !== 'create') return;
      const k = Number(note.status) >= 200 && Number(note.status) < 300 ? spacesKeyOf(note.body) : null;
      if (k === null) { settle(false, AUTO_TEXT.keyFailed); return; }
      api.setSecret('BACKUP_S3_ENDPOINT', `${spacesRegionFor(deps.region)}.digitaloceanspaces.com`);
      api.setSecret('BACKUP_S3_ACCESS_KEY', k.accessKey);
      api.setSecret('BACKUP_S3_SECRET_KEY', k.secretKey);
      settle(true, AUTO_TEXT.keyReady);
    }));
  }

  function poll() {
    if (now() - startedAt > BOX_WAIT_MS) { settle(false, AUTO_TEXT.boxFailed); return; }
    cancel = later(() => { if (phase === 'making') api.getStorageBox(boxId); }, BOX_POLL_MS);
  }

  return {
    // Before the answers go: the kind of place, so the server knows to wait for it (and SETUP_KEYS is sent). On
    // DigitalOcean the key is made at once; a box needs the server's key first (onStatus).
    atCreate() {
      if (provider === 'hetzner') {
        api.setSecret('BACKUP_KIND', 'storagebox');
        api.setSecret('boxPassword', newBoxPassword());
      } else if (provider === 'digitalocean') {
        api.setSecret('BACKUP_KIND', 's3');
        phase = 'making';
        startedAt = now();
        text = AUTO_TEXT.keyMaking;
        api.createSpacesKey(`suslik-backups-${deps.serverName}`);
      }
    },
    // A status answer from the new server: its public key starts the box.
    onStatus(body) {
      if (provider !== 'hetzner' || phase !== 'idle' || !body || typeof body.backup_ssh_key !== 'string') return;
      phase = 'making';
      startedAt = now();
      text = AUTO_TEXT.boxMaking;
      api.setAnswer('backupSshKey', body.backup_ssh_key);
      api.createStorageBox({ name: boxName, place: hetznerBoxLocationFor(deps.region) });
      if (deps.onChange) deps.onChange();
    },
    // The server asks for its keys: sent now, or once the place is ready or has failed.
    sendKeys(send) {
      if (phase === 'making') { pendingSend = send; return; }
      send();
    },
    text: () => text,
    boxId: () => boxId,
    // The server is deleted on this page: what was made for its backups goes too (a box is billed by the month).
    deleteMade() {
      if (provider === 'hetzner' && boxId !== null) api.deleteStorageBox(boxId);
      if (provider === 'digitalocean' && phase === 'ready') api.deleteSpacesKey();
    },
    dispose() { for (const off of offs) off(); if (cancel) cancel(); },
  };
}
