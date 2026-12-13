// SPDX-License-Identifier: AGPL-3.0-only
// The gate's byte wire format, page side: events to bytes, the gate's output to objects.
//
// Mirrors the tables in setup/gate/Gate/Wire.lean exactly. All integers are little-endian;
// `bytes` is a u32 length, then the bytes. Text fields are UTF-8. Anything that does not
// match the tables throws: the page never sends a malformed event and never trusts a
// malformed output.

const EVENT_TAGS = {
  chooseCloud: 1,
  chooseLinux: 2,
  setSecret: 3,
  setAnswer: 4,
  setRelease: 5,
  checkToken: 6,
  loadCatalog: 7,
  create: 8,
  tick: 9,
  delete: 10,
  setLinuxServer: 11,
  resume: 12,
  sendLinuxAnswers: 13,
  renderCloudInit: 14,
  serverShown: 15,
  sendSigninCode: 16,
  retry: 17,
  sendKeys: 18,
  // backups: a Hetzner Storage Box, a DigitalOcean Spaces key (Gate/Backup.lean)
  createStorageBox: 19,
  getStorageBox: 20,
  deleteStorageBox: 21,
  createSpacesKey: 22,
  deleteSpacesKey: 23,
  // a key typed before Create, checked at its own service (the note carries the HTTP status only)
  checkKey: 24,
  // Linux, no server yet: the ntfy.sh topic the machine reports its address to
  pollRelay: 25,
  // the server asks for the "More features" keys a second time, late in the install
  sendKeysLate: 26,
  response: 200,
  netError: 201,
};

const PROVIDERS = { hetzner: 1, digitalocean: 2 };
const SECRET_KEYS = {
  cloudToken: 1, anthropicKey: 2, openaiKey: 3, setupCode: 4, signinCode: 6,
  // the password the page makes up for a Storage Box: only in the box create, never to the server
  boxPassword: 7,
};
// The "More features" keys (Gate/Wire.lean FeatureKey.code), by their name on the server.
export const FEATURE_KEY_CODES = {
  ELEVENLABS_API_KEY: 16, DEEPSEEK_API_KEY: 17, GOOGLE_OAUTH_CLIENT_ID: 18, GOOGLE_OAUTH_CLIENT_SECRET: 19,
  WHATSAPP_DECRYPTION_KEY: 20, TG_API_ID: 21, TG_API_HASH: 22, FIREFLIES_API_KEY: 23, SERPAPI_KEY: 24,
  TRAVELPAYOUTS_TOKEN: 25,
  // where backups go (backups.js; the server checks the bucket itself)
  BACKUP_S3_ENDPOINT: 26, BACKUP_S3_BUCKET: 27, BACKUP_S3_ACCESS_KEY: 28, BACKUP_S3_SECRET_KEY: 29,
  BACKUP_KIND: 30, BACKUP_SFTP_HOST: 31, BACKUP_SFTP_USER: 32,
  // not a secret: the services the person chose to connect in the app later (`telegram.whatsapp.google`)
  CONNECT_IN_APP: 33,
};
for (const [name, wireCode] of Object.entries(FEATURE_KEY_CODES)) SECRET_KEYS[name] = wireCode;
// A secret key that only some builds have (the pre-release token) registers itself here.
export function registerSecretKey(name, wireCode) {
  SECRET_KEYS[name] = wireCode;
}

const ANSWER_KEYS = {
  ownerName: 1, ownerTz: 2, aiProvider: 3, monthlyLimit: 4, setupPageOrigin: 5, importCap: 6, setupKeys: 7, namePrefix: 8,
  // the new server's ssh public key for its Storage Box: sent like an answer, kept apart by the gate
  // (never in an answers file or a cloud-init), and only in the box create
  backupSshKey: 9,
};
const METHODS = { 1: 'GET', 2: 'POST', 3: 'DELETE' };
const OPS = {
  1: 'checkToken', 2: 'catalogA', 3: 'catalogB', 4: 'create', 5: 'getServer',
  6: 'findServer', 7: 'delete', 8: 'status', 9: 'linuxAnswers', 10: 'signinCode', 11: 'retry', 12: 'keys',
  13: 'createBox', 14: 'getBox', 15: 'findBox', 16: 'deleteBox', 17: 'createSpacesKey', 18: 'deleteSpacesKey',
  19: 'keyCheckAnthropic', 20: 'keyCheckOpenai', 21: 'keyCheckElevenlabs', 22: 'keyCheckDeepseek',
  23: 'keyCheckFireflies', 24: 'relay', 25: 'keysLate',
};
// The op of a `storageBox` or `spacesKey` note, as the page reads it.
const BOX_OPS = { 13: 'create', 14: 'get', 15: 'find', 16: 'delete' };
const SPACES_OPS = { 17: 'create', 18: 'delete' };

const utf8 = new TextEncoder();
const fromUtf8 = new TextDecoder('utf-8', { fatal: true });
// A provider's answer passed through to the page: never refused for its bytes.
const lenientUtf8 = new TextDecoder('utf-8');

class Writer {
  constructor() { this.parts = []; this.length = 0; }
  push(arr) { this.parts.push(arr); this.length += arr.length; }
  u8(n) { this.push(Uint8Array.of(checkInt(n, 0xff))); }
  u16(n) { checkInt(n, 0xffff); this.push(Uint8Array.of(n & 0xff, n >>> 8)); }
  u32(n) {
    checkInt(n, 0xffffffff);
    this.push(Uint8Array.of(n & 0xff, (n >>> 8) & 0xff, (n >>> 16) & 0xff, n >>> 24));
  }
  bytes(b) {
    if (!(b instanceof Uint8Array)) throw new TypeError('wire: expected a Uint8Array');
    this.u32(b.length);
    this.push(b);
  }
  text(s) {
    if (typeof s !== 'string') throw new TypeError('wire: expected a string');
    this.bytes(utf8.encode(s));
  }
  done() {
    const out = new Uint8Array(this.length);
    let at = 0;
    for (const p of this.parts) { out.set(p, at); at += p.length; }
    return out;
  }
}

function checkInt(n, max) {
  if (!Number.isInteger(n) || n < 0 || n > max) throw new RangeError(`wire: ${n} out of range`);
  return n;
}

function code(table, name, what) {
  if (!Object.hasOwn(table, name)) throw new RangeError(`wire: unknown ${what} ${name}`);
  return table[name];
}

const WIRE_IPV4_RE = new RegExp('^(\\d{1,3})\\.(\\d{1,3})\\.(\\d{1,3})\\.(\\d{1,3})$');

function octets(ip) {
  const m = typeof ip === 'string' && WIRE_IPV4_RE.exec(ip);
  const parts = m ? m.slice(1).map(Number) : [];
  if (parts.length !== 4 || parts.some((x) => x > 255)) {
    throw new RangeError(`wire: not an address a.b.c.d: ${ip}`);
  }
  return parts;
}

/** The bytes of one event `{kind, ...fields}` (see the table in Gate/Wire.lean). */
export function encodeEvent(ev) {
  const w = new Writer();
  w.u8(code(EVENT_TAGS, ev.kind, 'event'));
  switch (ev.kind) {
    case 'chooseCloud': w.u8(code(PROVIDERS, ev.provider, 'provider')); break;
    case 'setSecret': w.u8(code(SECRET_KEYS, ev.key, 'secret')); w.text(ev.value); break;
    case 'setAnswer': w.u8(code(ANSWER_KEYS, ev.key, 'answer')); w.text(ev.value); break;
    case 'setRelease':
      if (typeof ev.prerelease !== 'boolean') throw new TypeError('wire: prerelease is a boolean');
      w.text(ev.version); w.text(ev.sha256); w.text(ev.url); w.u8(ev.prerelease ? 1 : 0);
      break;
    case 'create': w.text(ev.region); w.text(ev.size); w.text(ev.name); break;
    case 'setLinuxServer': w.text(ev.text); break;
    case 'resume': w.text(ev.serverId); w.text(ev.name); break;
    case 'createStorageBox': w.text(ev.name); w.text(ev.place); break;
    case 'getStorageBox': case 'deleteStorageBox': w.text(ev.id); break;
    case 'createSpacesKey': w.text(ev.name); break;
    case 'checkKey': w.u8(code(SECRET_KEYS, ev.key, 'secret')); break;
    case 'pollRelay': w.text(ev.topic); break;
    case 'serverShown': for (const o of octets(ev.ip)) w.u8(o); break;
    case 'response': w.u32(ev.id); w.u16(ev.status); w.bytes(ev.body); break;
    case 'netError': w.u32(ev.id); break;
    default: break; // no fields
  }
  return w.done();
}

class Reader {
  constructor(b) { this.b = b; this.at = 0; }
  need(n) { if (this.at + n > this.b.length) throw new RangeError('wire: output too short'); }
  u8() { this.need(1); const i = this.at; this.at += 1; return this.b[i]; }
  u16() {
    this.need(2);
    const b = this.b, i = this.at, j = i + 1;
    this.at += 2;
    return b[i] | (b[j] << 8);
  }
  u32() {
    this.need(4);
    const b = this.b, i = this.at, j = i + 1, k = i + 2, l = i + 3;
    this.at += 4;
    return (b[i] | (b[j] << 8) | (b[k] << 16) | (b[l] << 24)) >>> 0;
  }
  bytes() {
    const n = this.u32();
    this.need(n);
    const v = this.b.slice(this.at, this.at + n);
    this.at += n;
    return v;
  }
  text() { return fromUtf8.decode(this.bytes()); }
}

function op(c) {
  if (!Object.hasOwn(OPS, c)) throw new RangeError(`wire: unknown op ${c}`);
  return OPS[c];
}

function opOf(table, c) {
  if (!Object.hasOwn(table, c)) throw new RangeError(`wire: unknown op ${c}`);
  return table[c];
}

// The page's name of a secret kind, by its wire code.
function secretName(c) {
  for (const name of Object.keys(SECRET_KEYS)) if (SECRET_KEYS[name] === c) return name;
  throw new RangeError(`wire: unknown secret ${c}`);
}

function readItem(r) {
  const kind = r.u8();
  switch (kind) {
    case 1: {
      const id = r.u32();
      const m = r.u8();
      if (!Object.hasOwn(METHODS, m)) throw new RangeError(`wire: unknown method ${m}`);
      const url = r.text();
      const n = r.u32();
      const headers = [];
      for (let i = 0; i < n; i++) headers.push([r.text(), r.text()]);
      return { kind: 'request', id, method: METHODS[m], url, headers, body: r.bytes() };
    }
    case 2: return { kind: 'tokenOk' };
    case 3: return { kind: 'tokenRejected', status: r.u16() };
    case 4: {
      const part = r.u8();
      if (part !== 1 && part !== 2) throw new RangeError(`wire: unknown catalog part ${part}`);
      return { kind: 'catalog', part, body: r.bytes() };
    }
    case 5: return { kind: 'serverKnown', id: r.text(), name: r.text(), host: r.text() };
    case 6: return { kind: 'providerError', op: op(r.u8()), status: r.u16(), body: r.bytes() };
    case 7: return { kind: 'status', status: r.u16(), body: r.bytes() };
    case 8: return { kind: 'deleted' };
    case 9: return { kind: 'invalid', what: r.text() };
    case 10: return { kind: 'ignored', why: r.text() };
    case 11: return { kind: 'answersAccepted' };
    case 12: return { kind: 'cloudInit', text: r.text() };
    case 13: return { kind: 'posted', op: op(r.u8()), status: r.u16() };
    case 14: return { kind: 'serverStopped' };
    case 15: return { kind: 'storageBox', op: opOf(BOX_OPS, r.u8()), status: r.u16(), body: lenientUtf8.decode(r.bytes()) };
    case 16: return { kind: 'spacesKey', op: opOf(SPACES_OPS, r.u8()), status: r.u16(), body: lenientUtf8.decode(r.bytes()) };
    case 17: return { kind: 'keyChecked', key: secretName(r.u8()), status: r.u16() };
    case 18: return { kind: 'relay', status: r.u16(), body: lenientUtf8.decode(r.bytes()) };
    default: throw new RangeError(`wire: unknown output kind ${kind}`);
  }
}

/** The items of one gate output (see the table in Gate/Wire.lean). */
export function decodeOutput(bytes) {
  if (!(bytes instanceof Uint8Array)) throw new TypeError('wire: expected a Uint8Array');
  const r = new Reader(bytes);
  const n = r.u32();
  const items = [];
  for (let i = 0; i < n; i++) items.push(readItem(r));
  if (r.at !== bytes.length) throw new RangeError('wire: bytes left after the output');
  return items;
}
