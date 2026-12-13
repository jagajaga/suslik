// SPDX-License-Identifier: AGPL-3.0-only
// Test-only helpers shared by the tests that replay setup/test/wire-vectors.json: hex, and a
// decoder for event bytes written from the tables in Gate/Wire.lean (independent of wire.js).
const fromUtf8 = new TextDecoder('utf-8', { fatal: true });

export const hexToBytes = (h) => Uint8Array.from(h.match(/../g) ?? [], (x) => parseInt(x, 16));
export const bytesToHex = (b) => Array.from(b, (x) => x.toString(16).padStart(2, '0')).join('');

export const SECRET_NAMES_FOR_TEST = ['cloudToken', 'anthropicKey', 'openaiKey', 'setupCode', 'fetchToken', 'signinCode',
  'boxPassword', ...Array(8).fill(undefined), 'ELEVENLABS_API_KEY', 'DEEPSEEK_API_KEY', 'GOOGLE_OAUTH_CLIENT_ID',
  'GOOGLE_OAUTH_CLIENT_SECRET', 'WHATSAPP_DECRYPTION_KEY', 'TG_API_ID', 'TG_API_HASH', 'FIREFLIES_API_KEY',
  'SERPAPI_KEY', 'TRAVELPAYOUTS_TOKEN', 'BACKUP_S3_ENDPOINT', 'BACKUP_S3_BUCKET', 'BACKUP_S3_ACCESS_KEY',
  'BACKUP_S3_SECRET_KEY', 'BACKUP_KIND', 'BACKUP_SFTP_HOST', 'BACKUP_SFTP_USER', 'CONNECT_IN_APP'];

/** The event object for well-formed event bytes, or null. */
export function decodeEventForTest(b) {
  let at = 0;
  const need = (n) => { if (at + n > b.length) throw new RangeError('short'); };
  const u8 = () => { need(1); return b[at++]; };
  const u16 = () => { need(2); at += 2; return b[at - 2] | (b[at - 1] << 8); };
  const u32 = () => { need(4); at += 4; return new DataView(b.buffer, b.byteOffset).getUint32(at - 4, true); };
  const bytes = () => { const n = u32(); need(n); at += n; return b.slice(at - n, at); };
  const text = () => fromUtf8.decode(bytes());
  const one = (names, c) => { if (c < 1 || c > names.length || names[c - 1] === undefined) throw new RangeError('code'); return names[c - 1]; };
  // 7 is the Storage Box password; codes 8-15 are unused; 16-33 are the "More features" keys
  // (Gate/Wire.lean FeatureKey.code)
  const secrets = SECRET_NAMES_FOR_TEST;
  // 9 is the server's ssh key for its Storage Box (setBoxSshKey), sent as an answer code
  const answers = ['ownerName', 'ownerTz', 'aiProvider', 'monthlyLimit', 'setupPageOrigin', 'importCap', 'setupKeys', 'namePrefix',
    'backupSshKey'];
  const bare = { 2: 'chooseLinux', 6: 'checkToken', 7: 'loadCatalog', 9: 'tick', 10: 'delete',
    13: 'sendLinuxAnswers', 14: 'renderCloudInit', 16: 'sendSigninCode', 17: 'retry', 18: 'sendKeys',
    23: 'deleteSpacesKey', 26: 'sendKeysLate' };
  try {
    const tag = u8();
    let ev;
    if (bare[tag]) ev = { kind: bare[tag] };
    else if (tag === 1) ev = { kind: 'chooseCloud', provider: one(['hetzner', 'digitalocean'], u8()) };
    else if (tag === 3) ev = { kind: 'setSecret', key: one(secrets, u8()), value: text() };
    else if (tag === 4) ev = { kind: 'setAnswer', key: one(answers, u8()), value: text() };
    else if (tag === 5) {
      ev = { kind: 'setRelease', version: text(), sha256: text(), url: text() };
      const p = u8();
      if (p > 1) return null;
      ev.prerelease = p === 1;
    } else if (tag === 8) ev = { kind: 'create', region: text(), size: text(), name: text() };
    else if (tag === 11) ev = { kind: 'setLinuxServer', text: text() };
    else if (tag === 12) ev = { kind: 'resume', serverId: text(), name: text() };
    else if (tag === 19) ev = { kind: 'createStorageBox', name: text(), place: text() };
    else if (tag === 20) ev = { kind: 'getStorageBox', id: text() };
    else if (tag === 21) ev = { kind: 'deleteStorageBox', id: text() };
    else if (tag === 22) ev = { kind: 'createSpacesKey', name: text() };
    else if (tag === 24) ev = { kind: 'checkKey', key: one(secrets, u8()) };
    else if (tag === 25) ev = { kind: 'pollRelay', topic: text() };
    else if (tag === 15) ev = { kind: 'serverShown', ip: [u8(), u8(), u8(), u8()].join('.') };
    else if (tag === 200) ev = { kind: 'response', id: u32(), status: u16(), body: bytes() };
    else if (tag === 201) ev = { kind: 'netError', id: u32() };
    else return null;
    return at === b.length ? ev : null;
  } catch {
    return null;
  }
}
