// SPDX-License-Identifier: AGPL-3.0-only
// The asker page's checks (frontdesk/PROTOCOL.md): deterministic CBOR, SHA-256 and P-256 through WebCrypto, the Merkle
// path, the owner's signature over a page leaf, the approver chain replayed from the genesis the invite link pins,
// the canonical ask, the WebAuthn challenge and the confirmation code. No I/O, no DOM: the same file runs in the
// browser and under node's test runner against frontdesk/vectors/*.json.

const enc = new TextEncoder();
const subtle = globalThis.crypto.subtle;
export const MAX_INT = 2 ** 53 - 1;
export const MERKLE_DEPTH = 8;

export class ProtoError extends Error {}

// ── words that count ──
/** The plural form of a count n in a language (CLDR cardinal rules, integers): a word that counts comes as
 *  "<key>#<form>" (scripts/asker_page.py). en: one, other; ru: one, few, many. A language this page has no rule for,
 *  or no language, is "other"; it never throws. */
export function plural(lang, n) {
  if (!Number.isSafeInteger(n) || n < 0) return "other";
  if (lang === "en") return n === 1 ? "one" : "other";
  if (lang === "ru") {
    const d = n % 10, h = n % 100;
    if (d === 1 && h !== 11) return "one";
    if (d >= 2 && d <= 4 && !(h >= 12 && h <= 14)) return "few";
    return "many";
  }
  return "other";
}

// ── text encodings ──
const B64U = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

export function b64u(bytes) {
  let s = "";
  for (let i = 0; i < bytes.length; i += 3) {
    const n = (bytes[i] << 16) | ((bytes[i + 1] ?? 0) << 8) | (bytes[i + 2] ?? 0);
    const chars = [n >> 18, (n >> 12) & 63, (n >> 6) & 63, n & 63].map((x) => B64U[x]);
    s += chars.slice(0, bytes.length - i >= 3 ? 4 : bytes.length - i + 1).join("");
  }
  return s;
}

export function unb64u(s) {
  if (typeof s !== "string" || s.length % 4 === 1) throw new ProtoError("not base64url");
  const out = [];
  let bits = 0, acc = 0;
  for (const c of s) {
    const v = B64U.indexOf(c);
    if (v < 0) throw new ProtoError("not base64url");
    acc = (acc << 6) | v;
    bits += 6;
    if (bits >= 8) {
      bits -= 8;
      out.push((acc >> bits) & 255);
    }
  }
  const bytes = Uint8Array.from(out);
  if (b64u(bytes) !== s) throw new ProtoError("not canonical base64url");
  return bytes;
}

export function hex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

export function unhex32(s) {
  if (typeof s !== "string" || !/^[0-9a-f]{64}$/.test(s)) throw new ProtoError("not a 32-byte lowercase hex hash");
  return Uint8Array.from(s.match(/../g), (h) => parseInt(h, 16));
}

export function concat(...parts) {
  const n = parts.reduce((a, p) => a + p.length, 0);
  const out = new Uint8Array(n);
  let i = 0;
  for (const p of parts) {
    out.set(p, i);
    i += p.length;
  }
  return out;
}

export function utf8(s) {
  return enc.encode(s);
}

// ── deterministic CBOR (RFC 8949 §4.2.1) of a JSON value ──
function head(major, n) {
  if (n < 24) return Uint8Array.of((major << 5) | n);
  if (n < 0x100) return Uint8Array.of((major << 5) | 24, n);
  if (n < 0x10000) return Uint8Array.of((major << 5) | 25, n >> 8, n & 255);
  if (n < 0x100000000) return Uint8Array.of((major << 5) | 26, n >>> 24, (n >> 16) & 255, (n >> 8) & 255, n & 255);
  const b = new Uint8Array(9);
  b[0] = (major << 5) | 27;
  let x = BigInt(n);
  for (let i = 8; i >= 1; i--) {
    b[i] = Number(x & 255n);
    x >>= 8n;
  }
  return b;
}

function cmpBytes(a, b) {
  for (let i = 0; i < Math.min(a.length, b.length); i++) if (a[i] !== b[i]) return a[i] - b[i];
  return a.length - b.length;
}

export function dcbor(v) {
  if (v === null) return Uint8Array.of(0xf6);
  if (v === true) return Uint8Array.of(0xf5);
  if (v === false) return Uint8Array.of(0xf4);
  if (typeof v === "number") {
    if (!Number.isInteger(v) || Math.abs(v) > MAX_INT) throw new ProtoError("not an integer in range");
    return v >= 0 ? head(0, v) : head(1, -1 - v);
  }
  if (typeof v === "string") {
    const b = utf8(v);
    return concat(head(3, b.length), b);
  }
  if (Array.isArray(v)) return concat(head(4, v.length), ...v.map(dcbor));
  if (typeof v === "object") {
    const items = Object.entries(v).map(([k, x]) => [dcbor(k), dcbor(x)]);
    items.sort((a, b) => cmpBytes(a[0], b[0]));
    return concat(head(5, items.length), ...items.flat());
  }
  throw new ProtoError("not a JSON value");
}

export function dcborDecode(b) {
  const dec = new TextDecoder("utf-8", { fatal: true });
  function one(i, depth) {
    if (depth > 64) throw new ProtoError("nested too deep");
    if (i >= b.length) throw new ProtoError("truncated");
    const major = b[i] >> 5, info = b[i] & 31;
    i += 1;
    if (major === 7) {
      if (info === 20) return [false, i];
      if (info === 21) return [true, i];
      if (info === 22) return [null, i];
      throw new ProtoError("unsupported simple value");
    }
    let n;
    if (info < 24) n = info;
    else if (info >= 24 && info <= 27) {
      const size = 1 << (info - 24);
      if (i + size > b.length) throw new ProtoError("truncated");
      let x = 0n;
      for (let k = 0; k < size; k++) x = (x << 8n) | BigInt(b[i + k]);
      if (x > BigInt(MAX_INT) + 1n) throw new ProtoError("integer out of range");
      n = Number(x);
      i += size;
    } else throw new ProtoError("indefinite length");
    if (major === 0) return [n, i];
    if (major === 1) return [-1 - n, i];
    if (major === 3) {
      if (i + n > b.length) throw new ProtoError("truncated");
      return [dec.decode(b.subarray(i, i + n)), i + n];
    }
    if (major === 4) {
      const out = [];
      for (let k = 0; k < n; k++) {
        let x;
        [x, i] = one(i, depth + 1);
        out.push(x);
      }
      return [out, i];
    }
    if (major === 5) {
      const out = {};
      for (let k = 0; k < n; k++) {
        let key, x;
        [key, i] = one(i, depth + 1);
        if (typeof key !== "string" || Object.hasOwn(out, key)) throw new ProtoError("bad map key");
        [x, i] = one(i, depth + 1);
        out[key] = x;
      }
      return [out, i];
    }
    throw new ProtoError("byte strings and tags are not used");
  }
  const [v, end] = one(0, 0);
  if (end !== b.length) throw new ProtoError("trailing bytes");
  if (cmpBytes(dcbor(v), b) !== 0) throw new ProtoError("not deterministic CBOR");
  return v;
}

// ── hashes and signatures ──
export async function sha256(bytes) {
  return new Uint8Array(await subtle.digest("SHA-256", bytes));
}

export async function dhash(v) {
  return hex(await sha256(dcbor(v)));
}

export async function keyId(pub) {
  return hex(await sha256(unb64u(pub))).slice(0, 32);
}

export async function verifyRaw(pub, msg, sig) {
  try {
    const raw = unb64u(pub);
    const s = unb64u(sig);
    if (raw.length !== 65 || raw[0] !== 4 || s.length !== 64) return false;
    const key = await subtle.importKey("raw", raw, { name: "ECDSA", namedCurve: "P-256" }, false, ["verify"]);
    return await subtle.verify({ name: "ECDSA", hash: "SHA-256" }, key, s, msg);
  } catch {
    return false;
  }
}

const LEAF_TYPES = new Set(["change", "decision.page", "decision.sender", "text"]);

export async function leafHash(leaf) {
  if (!leaf || typeof leaf !== "object" || !LEAF_TYPES.has(leaf.t) || typeof leaf.salt !== "string")
    throw new ProtoError("not a typed, salted leaf");
  if (unb64u(leaf.salt).length !== 16) throw new ProtoError("a leaf's salt is 128 bits");
  return sha256(concat(Uint8Array.of(0), dcbor(leaf)));
}

export async function merkleRootFrom(leafH, index, path) {
  if (!Number.isInteger(index) || index < 0 || index >= 1 << MERKLE_DEPTH || !Array.isArray(path) ||
      path.length !== MERKLE_DEPTH) throw new ProtoError("a path has exactly 8 hashes");
  let h = leafH;
  for (const sib of path) {
    const s = unhex32(sib);
    h = await sha256(concat(Uint8Array.of(1), index & 1 ? s : h, index & 1 ? h : s));
    index >>= 1;
  }
  return h;
}

/** The owner's decision ops: a batch of cards, or one card with its change leaves (frontdesk/PROTOCOL.md). */
export const DECIDE_OPS = new Set(["asks.decide", "asks.decide1"]);

export function labelFor(op) {
  return utf8(DECIDE_OPS.has(op) ? "suslik-decide-v1" : "suslik-change-v1");
}

/** C = sha256(dcbor(env without heads.approvers)). */
export async function commitment(env) {
  const c = { ...env, heads: Object.fromEntries(Object.entries(env.heads).filter(([k]) => k !== "approvers")) };
  return sha256(dcbor(c));
}

/** The page's own check of a page form {C, key, op, heads_approvers, leaf, index, path, sig} against a public key. */
export async function verifyPageForm(pf, pub) {
  try {
    const root = await merkleRootFrom(await leafHash(pf.leaf), pf.index, pf.path);
    const msg = concat(labelFor(pf.op), unhex32(pf.C), unhex32(pf.heads_approvers), root);
    return await verifyRaw(pub, msg, pf.sig);
  } catch {
    return false;
  }
}

// ── the approver chain, replayed from the pinned genesis ──
// What desk-gate serves is the committed forms (PROTOCOL.md §4): the genesis with its `ts` and `salt` replaced by C,
// and each record with its envelope replaced by C, key, op and heads_approvers. No time and no counter reaches the
// page, so it checks no counter (that is inside C) and has no clock to wait out a delay with.
// Both key lists equal frontdesk/proto.py genesis_committed and chains.py committed (tests/test_asker_page_committed.py).
const GENESIS_COMMITTED = ["C", "approvers", "audit_pub", "blob_sha256", "components", "hmac", "recovery_pub", "v"];
const RECORD_COMMITTED = ["C", "chain", "heads_approvers", "index", "key", "leaf", "op", "path", "prev", "seq", "sig", "v"];

function committedForm(raw, keys, what) {
  const o = dcborDecode(raw);
  if (!o || typeof o !== "object" || Array.isArray(o) || Object.keys(o).sort().join() !== keys.join())
    throw new ProtoError(`${what} is not in its committed form`);
  if (hex(dcbor(o)) !== hex(raw)) throw new ProtoError(`${what} is not in canonical dCBOR`);
  return o;
}

/** Replays the approvers chain: the committed genesis's bytes plus the committed records' (base64url). Throws
 *  ProtoError on anything that does not verify. Returns {fingerprint, approvers: {key: {pub, kind, added, revokedAt,
 *  held}}, positions, head, seq, components: {name: pub}}. The fingerprint and every head are sha256 of those bytes. A
 *  revocation anywhere in it counts against a key.
 *
 *  Two changes wait and may be cancelled (PROTOCOL.md §4): the recovery key's revocation of a device, and a rotation of
 *  the recovery key. When each takes effect depends on times the page is not given, so both count at once here, as a
 *  hold on the key: `held` is [{from, to, why, unsure}], `to` null until `recovery.cancel` of the change at `why`. The
 *  key counts again from the cancel on; what it signed on a head within the hold stays refused. A device's own
 *  revocation of another is for good.
 *
 *  The old recovery key still signs approvers changes while its rotation waits, and none afterwards, and the page
 *  cannot tell which of the two it sees: such a record is on the chain, but only narrows. A device it adds is held
 *  with it (`unsure`), a component key it sets is dropped, and what it revokes is revoked. A record signed in a batch
 *  of decisions is checked and linked but applied by no reader (PROTOCOL.md §2), so not here either. */
export async function replayApprovers(genesisBytes, recordsB64u) {
  const g = committedForm(genesisBytes, GENESIS_COMMITTED, "the genesis");
  if (g.v !== 1 || !Array.isArray(g.approvers))
    throw new ProtoError("the genesis has the wrong fields");
  const fingerprint = hex(await sha256(genesisBytes));
  const approvers = {};
  for (const a of g.approvers) {
    if (!a || (a.kind !== "hardware" && a.kind !== "recovery") || (await keyId(a.pub)) !== a.key)
      throw new ProtoError("an approver's key id does not match its key");
    approvers[a.key] = { pub: a.pub, kind: a.kind, added: 0, revokedAt: null, held: [] };
  }
  // the components' keys: the genesis's, then each `component.add` (verified below like every approvers record)
  const components = {};
  for (const [name, pub] of Object.entries(g.components || {})) if (typeof pub === "string") components[name] = pub;
  const positions = { [fingerprint]: 0 };
  let head = fingerprint;
  const versions = {};
  const waits = new Map();          // what a cancel may name: its seq, {key: the one held, nu: a rotation's new key}
  let seq = 0;
  for (const rb of recordsB64u) {
    const raw = unb64u(rb);
    seq += 1;
    const r = committedForm(raw, RECORD_COMMITTED, `approvers #${seq}`);
    if (r.v !== 1 || r.chain !== "approvers" || r.seq !== seq || r.prev !== head)
      throw new ProtoError(`approvers #${seq} is out of place`);
    const leaf = r.leaf;
    if (!leaf || leaf.t !== "change" || leaf.chain !== "approvers" || typeof leaf.body !== "object")
      throw new ProtoError(`approvers #${seq} is not an approvers change`);
    const ap = positions[r.heads_approvers];
    if (ap === undefined) throw new ProtoError(`approvers #${seq} was signed against an unknown head`);
    const signer = approvers[r.key];
    const [hold, ...more] = signer?.held.filter((h) => h.to === null) ?? [];
    if (!signer || signer.added > ap || signer.revokedAt !== null || [hold, ...more].some((h) => h && !h.unsure))
      throw new ProtoError(`approvers #${seq} is not signed by a valid approver`);
    const root = await merkleRootFrom(await leafHash(leaf), r.index, r.path);
    const msg = concat(labelFor(r.op), unhex32(r.C), unhex32(r.heads_approvers), root);
    if (!(await verifyRaw(signer.pub, msg, r.sig))) throw new ProtoError(`approvers #${seq}: bad signature`);
    if (leaf.base_version !== (versions[leaf.obj] ?? 0)) throw new ProtoError(`approvers #${seq} is stale`);
    versions[leaf.obj] = leaf.base_version + 1;
    head = hex(await sha256(raw));
    positions[head] = seq;
    if (r.op === "asks.decide") continue;           // in a batch of decisions: on the chain, applied by no reader
    const b = leaf.body;
    if (leaf.op === "approver.add") {
      if (b.kind !== "hardware" || (await keyId(b.pub)) !== b.key || approvers[b.key])
        throw new ProtoError(`approvers #${seq}: a bad approver.add`);
      approvers[b.key] = { pub: b.pub, kind: "hardware", added: seq, revokedAt: null,
                           held: hold ? [{ ...hold, from: seq }] : [] };
    } else if (leaf.op === "approver.revoke") {
      const t = typeof b.key === "string" ? approvers[b.key] : null;
      const waiting = t?.held.some((h) => h.to === null && !h.unsure);
      if (!t || t.revokedAt !== null || t.kind === "recovery" || (waiting && signer.kind === "recovery"))
        throw new ProtoError(`approvers #${seq}: a bad revoke`);
      if (signer.kind === "recovery") {
        t.held.push({ from: seq, to: null, why: seq, unsure: false });
        waits.set(seq, { key: b.key });
      } else t.revokedAt = seq;
    } else if (leaf.op === "recovery.rotate") {
      if (signer.kind !== "recovery" || hold) throw new ProtoError(`approvers #${seq}: a rotation needs the recovery key`);
      const nu = b.new || {};
      if (typeof nu.pub !== "string" || (await keyId(nu.pub)) !== nu.key || approvers[nu.key])
        throw new ProtoError(`approvers #${seq}: a bad new recovery key`);
      waits.set(seq, { key: r.key, nu: nu.key });
      signer.held.push({ from: seq, to: null, why: seq, unsure: true });
      approvers[nu.key] = { pub: nu.pub, kind: "recovery", added: seq, revokedAt: null, held: [] };
    } else if (leaf.op === "recovery.cancel") {
      const w = waits.get(b.seq);
      if (!w || signer.kind !== "hardware" || approvers[w.key].revokedAt !== null)
        throw new ProtoError(`approvers #${seq}: a bad cancel`);
      if (hold) continue;                            // by a device the page is not sure of: it lifts nothing
      waits.delete(b.seq);
      for (const a of Object.values(approvers)) for (const h of a.held) if (h.why === b.seq) h.to ??= seq;
      if (w.nu) approvers[w.nu].revokedAt ??= seq;
    } else if (leaf.op === "component.add") {
      if (typeof b.name !== "string" || typeof b.pub !== "string") throw new ProtoError(`approvers #${seq}: a bad add`);
      if (hold) delete components[b.name];
      else components[b.name] = b.pub;
    } else {
      throw new ProtoError(`approvers #${seq}: ${leaf.op} does not belong here`);
    }
  }
  return { fingerprint, approvers, components, positions, head, seq };
}

/** An owner-signed page form, checked against the replayed chain: the head it was signed on is in the chain, the key
 *  was valid there and not held, it is revoked nowhere in the chain (nor on the direct path, `revoked`) and under no
 *  hold now, and the signature holds. */
export async function verifyOwnerSigned(pf, chain, revoked = new Set()) {
  if (!pf || typeof pf !== "object") return "missing";
  const at = chain.positions[pf.heads_approvers];
  if (at === undefined) return "head";
  const a = chain.approvers[pf.key];
  if (!a || a.added > at) return "key";
  if (a.revokedAt !== null || revoked.has(pf.key) ||
      a.held.some((h) => h.to === null || (h.from <= at && at < h.to))) return "revoked";
  if (!(await verifyPageForm(pf, a.pub))) return "signature";
  return "";
}

/** Approver revocations posted on the direct path, which desk-gate serves beside the chain: each an approvers
 *  `approver.revoke` change, not signed in a decision, and signed by a valid approver of the chain (ownerChange).
 *  desk-gate serves none that waits (PROTOCOL.md §12). Returns the set of revoked key ids. */
export async function directRevocations(narrowed, chain) {
  const out = new Set();
  for (const pf of narrowed || []) {
    const b = await ownerChange(pf, chain, "approvers", "approver.revoke");
    if (typeof b?.key === "string") out.add(b.key);
  }
  return out;
}

// ── what the owner signs for the page outside an answer: his name, his wording, a device's nonce ──
/** A page form of a `change` leaf of `chainName` with `op`, signed in a change envelope, never in a decision (a
 *  change signed in a batch of decisions counts for nothing, PROTOCOL.md §3, and none of these rides in one card's),
 *  by a key valid on the chain and revoked nowhere. Returns the leaf's body, or null. */
export async function ownerChange(pf, chain, chainName, op, revoked = new Set()) {
  const l = pf?.leaf;
  if (!l || l.t !== "change" || l.chain !== chainName || l.op !== op || typeof pf.op !== "string" ||
      DECIDE_OPS.has(pf.op) || !l.body || typeof l.body !== "object" || Array.isArray(l.body)) return null;
  return (await verifyOwnerSigned(pf, chain, revoked)) === "" ? l.body : null;
}

/** The owner's signed words among those GET /v1/approvers serves: his display name, cleaned by the invite name's rule
 *  (it is shown where the link's would be), and the holding reply in `lang`. The last of each that verifies wins.
 *  {name, holding}, each null when there is none. */
export async function ownerWords(words, chain, lang, revoked = new Set()) {
  let name = null, holding = null;
  for (const pf of words || []) {
    const n = await ownerChange(pf, chain, "release", "owner.name", revoked);
    const clean = n ? cleanInviteName(n.name) : null;
    if (clean) name = clean;
    const w = await ownerChange(pf, chain, "release", "wording.set", revoked);
    if (w && w.lang === lang && typeof w.templates?.holding === "string") holding = w.templates.holding;
  }
  return { name, holding };
}

/** The owner's confirmation nonce for this device (the circles design §9.1 step 5): an `asker.nonce` of the askers
 *  chain naming this asker and this browser's key hash. The nonce, or null. */
export async function confirmNonce(pf, chain, asker, credSha256, revoked = new Set()) {
  const b = await ownerChange(pf, chain, "askers", "asker.nonce", revoked);
  return b && b.asker === asker && b.cred_sha256 === credSha256 && typeof b.nonce === "string" ? b.nonce : null;
}

/** The highest approvers head this browser has seen, against a chain served now (the circles design §7.1 step 10:
 *  "at least up to the highest head it has seen before"). A count would not do: a gate holding a revoked key can serve
 *  a fork as long as the real chain, with the revocation left out. So the chain must hold that very head; its own head
 *  is then at or past it, the larger of the two, and the one to keep. Returns the head to keep, or null when the chain
 *  does not hold the seen one (cut off, or forked), and nothing on it may verify. No head seen yet: the chain's own. */
export function keptHead(chain, seenHead) {
  if (!chain) return null;
  if (seenHead == null) return chain.head;
  return holdsHead(chain, seenHead) ? chain.head : null;
}

function holdsHead(chain, head) {
  return typeof head === "string" && Object.hasOwn(chain.positions, head);
}

/** A decision.page leaf's fields, exactly (PROTOCOL.md §3; proto.PAGE_KEYS), sorted. */
const PAGE_KEYS = ["ask", "ask_sha256", "body_sha256", "heads_approvers", "salt", "t", "to"];

/** An answer {C, key, op, heads_approvers, leaf: page leaf, index, path, sig, body: {text}} for this page's ask: the
 *  id and hash it kept when it asked (`askId`, `askSha256`), the asker its invite pinned. The page leaf has exactly
 *  PAGE_KEYS and names the ask by id as well as by hash, so an answer to an earlier, identical question never stands for a later one. Returns ""
 *  when it verifies, or a short reason.
 *  `seenHead` is the highest approvers head this browser has seen: a chain that does not hold it (revocations cut off,
 *  or a fork without them) fails. */
export async function verifyAnswer(ans, { chain, askId, askSha256, asker, seenHead = null, revoked = new Set() }) {
  if (!ans || !DECIDE_OPS.has(ans.op) || ans.leaf?.t !== "decision.page") return "shape";
  if (Object.keys(ans.leaf).sort().join() !== PAGE_KEYS.join()) return "shape";
  if (!askId || !askSha256 || !asker) return "not mine";
  if (seenHead !== null && !holdsHead(chain, seenHead)) return "chain cut";
  const l = ans.leaf;
  if (l.ask !== askId || l.ask_sha256 !== askSha256) return "another ask";
  if (l.to?.channel !== "link" || l.to?.asker !== asker) return "another asker";
  if (l.heads_approvers !== ans.heads_approvers) return "head";
  if (typeof ans.body?.text !== "string" || (await dhash({ text: ans.body.text })) !== l.body_sha256) return "body";
  return verifyOwnerSigned(ans, chain, revoked);
}

/** An owner's answer to an ask this browser did not send: one GET /v1/asks lists for a confirmed device because another
 *  device of the same asker sent it (the ux-asker-page plan's S4). `item` is the gate's list item as served, {id,
 *  ask_sha256, answer}; `ownIds` the Set of every ask id this browser kept when it asked. This browser never saw that
 *  question, and desk-gate drops its text on delivery, so the id and hash can only be the gate's: the answer passes
 *  every check verifyAnswer makes, against those, and so verifies only when the owner signed exactly that id and hash,
 *  for this pinned asker, with a key valid on a chain that holds `seenHead`, revoked nowhere, over this very text.
 *  An ask of this browser's own is refused here ("own ask"): it is checked only against the hash this browser kept
 *  (verifyAnswer), never against the gate's. An automatic answer is refused too ("auto"): its parse check needs the
 *  question's lang and tz and this browser's own key, which another device's ask does not have; it stays unchecked.
 *  What a lying gate can still do: list only some of this asker's asks, in any order, with any times (none of
 *  received_at, answered_at, visible_until is signed, and the page leaf names no time: its `t` is the leaf's type), so
 *  it can show an old answer of this asker's as if it were the newest. It cannot change a word of an answer, show one
 *  the owner signed for another asker or for another ask id, nor one signed by a key revoked on the chain or the
 *  direct path. Returns "" when it verifies, or a short reason. */
export async function verifyOtherDevice(item, { chain, asker, ownIds, seenHead = null, revoked = new Set() }) {
  if (!(ownIds instanceof Set)) return "own asks";
  if (!item || typeof item !== "object") return "shape";
  if (ownIds.has(item.id)) return "own ask";
  if (item.answer?.auto === true) return "auto";
  return verifyAnswer(item.answer, { chain, askId: item.id, askSha256: item.ask_sha256, asker, seenHead, revoked });
}

// ── phase 3: an automatic answer, verified by its envelope (the circles design §7.2, §19 phase 3) ──
/** A component-signed object {obj, sig, by} (PROTOCOL.md §5), by `by` = the expected signer, with the key the
 *  approver chain enrolled for it. Returns the object, or null. */
export async function verifyComponent(o, signer, kind, chain) {
  if (!o || typeof o !== "object" || o.by !== signer || !o.obj || typeof o.obj !== "object" || o.obj.v !== 1)
    return null;
  const pub = chain.components?.[signer];
  if (!pub) return null;
  try {
    const msg = concat(utf8(`suslik-${signer}-${kind}-v1`), await sha256(dcbor(o.obj)));
    return (await verifyRaw(pub, msg, o.sig)) ? o.obj : null;
  } catch {
    return null;
  }
}

const AUTO_INTENTS = new Set(["availability", "whereabouts", "plans", "meeting_request"]);

// PROTOCOL.md §12: an automatic answer is bound to its ask, its asker and its text by desk-core and co-signed by the
// auto co-signer, each under its own component key from the approver chain, with kind `bind`.
export const BIND_SIGNER = "desk-core";
export const AUTO_COSIGNER = "day-signer";
const BIND_FIELDS = ["ask", "ask_sha256", "at", "body_sha256", "k", "to", "v"];

/** An automatic answer {auto: true, ask_sha256, body: {text}, switches: [page form], parse, flag, rows: [], bind,
 *  cosig, draft}: Suslik's written answer, never a template. Its text is the draft's, which desk-llm-proxy signed for
 *  this ask and asker as a real answer, and it comes with no rows at all; one with no draft fails ("draft").
 *  For this page's own ask, checked only against what the page pinned itself: `askId`, `askSha256` and `ask` as it
 *  kept them when it asked, `asker` from its invite, and `credSha256` when it holds its key. Both bindings (desk-core's
 *  and the co-signer's) over one obj naming that ask, that asker and this text; the parse desk-llm-proxy signed for
 *  this question, naming the same asker and the ask's own lang and tz; a day signer's explicit "no flag" that also lets
 *  the range go out automatically (`auto: true`); and the owner's own `auto_switch.set` records, on, for one circle,
 *  covering every intent the parse found. Every key comes from the approver chain replayed from the pinned genesis.
 *  Anything missing or unknown fails. Returns "" or a short reason. */
export async function verifyAuto(ans, { chain, askId, askSha256, ask, asker, credSha256 = null, seenHead = null,
                                        revoked = new Set() }) {
  if (!ans || ans.auto !== true || typeof ans.body?.text !== "string" || !ans.body.text) return "shape";
  if (!askId || !askSha256 || !ask || !asker) return "not mine";
  if (seenHead !== null && !holdsHead(chain, seenHead)) return "chain cut";
  const b = ans.bind, c = ans.cosig;
  if (!b || typeof b !== "object" || Object.keys(b).sort().join() !== "by,obj,sig" ||
      !c || typeof c !== "object" || Object.keys(c).sort().join() !== "by,sig") return "bind";
  const o = await verifyComponent(b, BIND_SIGNER, "bind", chain);
  if (!o || !(await verifyComponent({ obj: b.obj, sig: c.sig, by: c.by }, AUTO_COSIGNER, "bind", chain)))
    return "bind";
  if (Object.keys(o).sort().join() !== BIND_FIELDS.join() || o.k !== "auto") return "bind";
  if (o.ask !== askId || o.ask_sha256 !== askSha256) return "another ask";
  if (o.to?.channel !== "link" || o.to?.asker !== asker || typeof o.to?.person !== "string") return "another asker";
  if ((await dhash({ text: ans.body.text })) !== o.body_sha256) return "body";
  const parse = await verifyComponent(ans.parse, "desk-llm-proxy", "parse", chain);
  if (!parse || parse.k !== "parse" || parse.ask_sha256 !== askSha256) return "parse";
  if (parse.asker !== asker || parse.ask_lang !== ask.lang || parse.ask_tz !== ask.tz) return "another asker";
  if (credSha256 && parse.cred_sha256 !== credSha256) return "another asker";
  const intents = (parse.parse?.asks || []).map((a) => a?.intent);
  if (!intents.length || !intents.every((i) => AUTO_INTENTS.has(i))) return "intent";
  const flag = await verifyComponent(ans.flag, "day-signer", "flags", chain);
  if (!flag || flag.k !== "flags" || flag.flag !== false || flag.auto !== true || flag.person !== o.to.person)
    return "flag";
  // never a template: Suslik's written answer, his for this ask, or nothing
  const draft = await verifyComponent(ans.draft, "desk-llm-proxy", "draft", chain);
  if (!draft || draft.k !== "draft" || draft.kind !== "answer" || draft.ask_sha256 !== askSha256 ||
      draft.asker !== asker || draft.text !== ans.body.text) return "draft";
  if (!Array.isArray(ans.rows) || ans.rows.length) return "rows";   // a draft comes with no row at all
  if (!Array.isArray(ans.switches) || !ans.switches.length) return "switch";
  const circles = new Set();
  const on = new Set();
  for (const pf of ans.switches) {
    const l = pf?.leaf;
    if (l?.t !== "change" || l.chain !== "release" || l.op !== "auto_switch.set" || l.body?.on !== true ||
        DECIDE_OPS.has(pf.op)) return "switch";
    const why = await verifyOwnerSigned(pf, chain, revoked);
    if (why) return `switch ${why}`;
    circles.add(l.body.circle);
    on.add(l.body.intent);
  }
  if (circles.size !== 1) return "switch";
  if (!intents.every((i) => on.has(i))) return "switch";
  return "";
}

// ── asks, passkeys, the confirmation code ──
export async function askSha256(ask) {
  const keys = Object.keys(ask).sort().join(",");
  if (keys !== "lang,owner_only,text,tz" || typeof ask.owner_only !== "boolean")
    throw new ProtoError("an ask is exactly {text, owner_only, lang, tz}");
  if (ask.text.normalize("NFC") !== ask.text) throw new ProtoError("the question is not NFC");
  return dhash(ask);
}

export async function webauthnChallenge(gateNonce, ts, askHex) {
  const n = unb64u(gateNonce);
  if (n.length !== 16) throw new ProtoError("the gate's nonce is 128 bits");
  const t = new Uint8Array(8);
  let x = BigInt(ts);
  for (let i = 7; i >= 0; i--) {
    t[i] = Number(x & 255n);
    x >>= 8n;
  }
  return sha256(concat(n, t, unhex32(askHex)));
}

export async function confirmationCode(credPubSec1, askerId, nonceB64u) {
  const nonce = unb64u(nonceB64u);
  if (nonce.length !== 8) throw new ProtoError("the confirmation nonce is 64 bits");
  const d = await sha256(concat(credPubSec1, utf8(askerId), nonce));
  let x = 0n;
  for (let i = 0; i < 8; i++) x = (x << 8n) | BigInt(d[i]);
  return (x % 1000000n).toString().padStart(6, "0");
}

/** The SEC1 point of an ES256 credential from the SPKI DER the browser gives (getPublicKey()): its last 65 bytes. */
export function sec1FromSpki(spki) {
  const b = new Uint8Array(spki);
  const p = b.subarray(b.length - 65);
  if (b.length !== 91 || p[0] !== 4) throw new ProtoError("not a P-256 public key");
  return Uint8Array.from(p);
}

/** The invite link's fragment: #i=<asker id>&t=<token, base64url>&f=<fingerprint, hex> (PROTOCOL.md §13). */
export function parseInvite(fragment) {
  const p = new URLSearchParams(String(fragment || "").replace(/^#/, ""));
  const i = p.get("i"), t = p.get("t"), f = p.get("f");
  if (!i || !/^[A-Za-z0-9_\-:.]{1,80}$/.test(i) || !t || !f || !/^[0-9a-f]{64}$/.test(f)) return null;
  try {
    if (unb64u(t).length !== 16) return null;
  } catch {
    return null;
  }
  return { asker: i, token: t, fingerprint: f, name: decodeInviteName(p.get("n")) };
}

// ── the invite link's owner name (PROTOCOL.md, "The invite link"; frontdesk/vectors/invite_name.json) ──
// Anyone can forge a link, so the page cleans the name again itself and treats it as the link's word only.
const NAME_DROP = /[\p{Cc}\p{Zl}\p{Zp}\u061C\u200E\u200F\u202A-\u202E\u2066-\u2069]/gu;
const NAME_TRIM = /^\p{White_Space}+|\p{White_Space}+$/gu;
export const NAME_MAX_CLUSTERS = 64, NAME_MAX_BYTES = 512, NAME_MAX_CHARS = 4096;

/** The clean rule, writer's and reader's alike: drop Cc, Zl, Zp and the Bidi_Control set; trim White_Space; keep at
 *  most 64 extended grapheme clusters, then drop the last while the UTF-8 is over 512 bytes. null when nothing is
 *  left, or when this browser cannot count grapheme clusters (it then shows no link name at all). */
export function cleanInviteName(s) {
  if (typeof s !== "string" || typeof Intl?.Segmenter !== "function") return null;
  const t = s.replace(NAME_DROP, "").replace(NAME_TRIM, "");
  const out = [];
  for (const { segment } of new Intl.Segmenter("und", { granularity: "grapheme" }).segment(t)) {
    if (out.length === NAME_MAX_CLUSTERS) break;
    out.push(segment);
  }
  while (out.length && utf8(out.join("")).length > NAME_MAX_BYTES) out.pop();
  return out.length ? out.join("") : null;
}

/** An `n` value from a link: base64url (no padding) of UTF-8, cleaned again here. null for anything else. */
export function decodeInviteName(n) {
  if (typeof n !== "string" || !n || n.length > NAME_MAX_CHARS) return null;
  try {
    return cleanInviteName(new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(unb64u(n)));
  } catch {
    return null;
  }
}
