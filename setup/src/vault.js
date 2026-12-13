// SPDX-License-Identifier: AGPL-3.0-only
// What this tab keeps of the secrets typed into it, so a reload keeps the setup's progress: the cloud token, the AI
// keys, the optional keys, the Claude sign-in and, on the Linux path, the setup code and the address. Only in this
// tab's sessionStorage (gone when the tab closes; never the browser's lasting storage, never a cookie), and read back only into this
// page's own gate, which sends each value only where the gate allows it (setup/gate/README.md). The page says so
// (VAULT_NOTE).
export const VAULT_NOTE = 'Your keys and tokens stay in this browser tab only, until you close it, so a reload keeps your place. '
  + 'Each goes only to where it is used: the token to your cloud provider, each key to your new server and to its own service, which checks it.';

const VAULT_KEY = 'suslik-setup-secrets';
const VAULT_TEXT_RE = new RegExp('^[\\x21-\\x7e]{1,600}$');
const VAULT_FIELDS = ['cloudToken', 'cloudProvider', 'anthropicKey', 'openaiKey', 'setupCode', 'linuxAddress'];

const text = (v) => (typeof v === 'string' && VAULT_TEXT_RE.test(v) ? v : '');

// raw (parsed JSON) -> the kept shape, every field checked; unknown fields dropped.
export function cleanVault(raw) {
  const out = { keys: {}, signin: null, backups: null };
  if (raw === null || typeof raw !== 'object') return out;
  for (const f of VAULT_FIELDS) out[f] = text(raw[f]);
  if (raw.keys && typeof raw.keys === 'object') {
    for (const [k, v] of Object.entries(raw.keys)) if (new RegExp('^[A-Z][A-Z0-9_]{1,40}$').test(k) && text(v)) out.keys[k] = v;
  }
  if (raw.signin && typeof raw.signin === 'object') out.signin = raw.signin;
  if (raw.backups && typeof raw.backups === 'object') {
    const b = {};
    for (const [k, v] of Object.entries(raw.backups)) if (new RegExp('^[a-zA-Z]{1,20}$').test(k) && typeof v === 'string' && v.length <= 600) b[k] = v;
    out.backups = b;
  }
  return out;
}

export function tabVault(store) {
  const s = () => store ?? globalThis.sessionStorage;
  let cache = null;
  const load = () => {
    if (cache !== null) return cache;
    try { cache = cleanVault(JSON.parse(s().getItem(VAULT_KEY))); } catch (e) { cache = cleanVault(null); }
    return cache;
  };
  const save = () => {
    try { s().setItem(VAULT_KEY, JSON.stringify(cache)); } catch (e) { /* storage off: a reload asks again */ }
  };
  return {
    get(field) { return load()[field] ?? ''; },
    set(field, value) {
      if (!VAULT_FIELDS.includes(field)) throw new Error('not kept: ' + field);
      load()[field] = text(value);
      save();
    },
    keys() { return { ...load().keys }; },
    setKey(name, value) {
      const v = load();
      if (text(value)) v.keys[name] = value; else delete v.keys[name];
      save();
    },
    signin() { return load().signin; },
    setSignin(value) { load().signin = value ?? null; save(); },
    backups() { return load().backups; },
    setBackups(value) { load().backups = value ?? null; save(); },
    clear() {
      cache = cleanVault(null);
      try { s().removeItem(VAULT_KEY); } catch (e) { /* nothing to clear */ }
    },
  };
}
