# The front desk's wire format

The bytes every signer and verifier of circles agree on: the owner's apps (Kotlin; Swift in SuslikUI), the asker page
(JS), the gateway (JS), the front desk (Python, `frontdesk/`), federation and fed-signer (Rust), and the keyring. The
design is the circles design (jagajaga/suslik#94) (§8.2 keys, logs, cards and decisions). The reference code is
`frontdesk/proto.py` (encodings, signatures, the Merkle tree, sealing) and `frontdesk/chains.py` (the genesis, the
chains, marks). Each implementation checks itself against `frontdesk/vectors/*.json`, which
`frontdesk/make_vectors.py` writes; `tests/test_frontdesk_proto.py` keeps the three in step. All values are invented.

Version 1. Everything signed carries `v: 1` or a `-v1` label; a reader refuses a version it does not know, and an app
shows "Update the app to decide this card" (§15.2).

## 1. Encodings

- **Values.** Everything signed or hashed is a JSON value of this subset: objects with text keys, arrays, text,
  integers with |n| < 2^53, `true`, `false`, `null`. There are no floats and no byte strings. Hashes are lowercase
  hex text. Salts, nonces, keys and signatures are base64url text without padding, with exactly one spelling
  (`unb64u` refuses stray bits).
- **dCBOR(v)** is the RFC 8949 §4.2.1 deterministic CBOR of such a value:
  - integers and lengths in their shortest form;
  - definite lengths only;
  - map keys sorted bytewise by their own encoding, with no duplicates.

  Decoders refuse anything `dCBOR` would not have written (`vectors/dcbor.json`, `bad_cbor`).
- **H** is SHA-256. `dhash(v)` = hex(H(dCBOR(v))).

## 2. Keys and signatures

- **Every signing key is P-256**: approver keys (the Secure Enclave, the Android Keystore), component keys, and
  passkeys (ES256 only).
- **A public key** is base64url of the 65-byte SEC1 uncompressed point. **A key id** is hex(H(SEC1))[:32].
- **Signatures** are ECDSA with SHA-256 over the message bytes, encoded as raw `r ‖ s` (64 bytes). Apps convert the
  DER their keystores return. Verifiers accept high and low S.

## 3. Owner signatures: envelopes, leaves, the Merkle root

One biometric covers one envelope. An envelope signs a **Merkle root over typed, salted leaves**: one leaf for a
single change, two per decision in a batch, several when a Save touches several chains. Each recipient gets only its
own leaf and the path to the root.

```
env  = { salt, id, op, ts, nonce, key, ctr, heads: { approvers, askers, release, changes } }
C    = H(dCBOR(env with heads.approvers removed))
msg  = label ‖ C ‖ bytes(heads.approvers) ‖ root          (16 + 32 + 32 + 32 bytes)
sig  = ECDSA-P256-SHA256(msg), raw r‖s
```

- **The envelope fields.**
  - `salt`: 128 random bits.
  - `id`: random hex, the idempotency key.
  - `ts`: epoch milliseconds.
  - `nonce`: at least 128 bits.
  - `key`: the signer's key id.
  - `ctr`: a per-key counter; each `(key, ctr)` names one envelope only.
  - `heads`: the four chain heads the signer saw.
- **label** is `suslik-decide-v1` for `asks.decide` and `suslik-change-v1` for every other op. The op is inside C,
  so ops stay domain-separated.
- **What C hides.** C is salted, so a party given only C, such as the asker page, learns neither when nor how often
  the owner signed. `heads.approvers` is signed in clear, so the page can check which approver chain the signature
  stands on.
- **Leaves.** `leaf_hash = H(0x00 ‖ dCBOR(leaf))` and `inner = H(0x01 ‖ left ‖ right)`, as in RFC 6962.
- **The tree.** It has a fixed depth of 8 (up to 256 leaves). Padding leaves are 32 fresh random bytes each, never a
  constant, so a path never shows the batch size. A path is the 8 sibling hashes, bottom up, with the leaf's
  `index`; bit *i* of `index` says whether the sibling at level *i* is on the left.
- **Leaf types** (closed). Every leaf carries `t` and a 128-bit `salt`.
  - `change`: `{t, salt, chain, op, obj, base_version, body}`. It becomes a record of `chain` (§4). `base_version`
    is the number of earlier records with the same `(chain, obj)`; a stale one is refused.
  - `decision.page`: `{t, salt, ask_sha256, body_sha256, to, heads_approvers}`. This is the only leaf the asker page
    receives.
  - `decision.sender`: `{t, salt, ask, ask_sha256, do, kind, card_sha256, to, body_sha256, preview_sha256, page_leaf,
    body?, check?, widen?, second?}`. `page_leaf` is the hex hash of its page leaf. The sender gets this leaf, the
    page leaf, and both paths.
- **Decision batches** (`asks.decide`) hold only `decision.*` leaves. The exception is a single card's Remember: one
  decision plus one `change` leaf. A sender or desk-export refuses a `change` leaf that arrives in a batch of more
  than one decision.

**On the wire** (JSON): `{env, leaves: [{leaf, index, path}], sig}`. A party that must not see the envelope gets
`{C, key, op, heads_approvers, leaf, index, path, sig}`.

Vectors: `vectors/envelope.json` (one change, and a batch of two decisions, each with tampered copies that must fail).

## 4. The genesis and the four chains

Under `DATA_DIR/circles/`, each directory has one writer (the circles design §4).

| Path | What | Writer |
|---|---|---|
| `anchor/genesis.cbor` | dCBOR of the genesis bundle | `./install module login circles` (or once, the `circles` login route) |
| `log/<chain>/<seq %010d>.cbor` | one record per file | desk-core |
| `log/content/<hash>.cbor` | `{salt, text}`; `hash` = hex(H(file)) | desk-core |
| `pub/<component>/key.pub` | the component's own public key | each component |
| `marks/<reader>/<chain>.json` | `{seq, head}`, the reader's high-water mark (not backed up) | each reader |

**The genesis bundle**: `{v, approvers: [{key, pub, kind}], audit_pub, recovery_pub, components: {name: pub},
blob_sha256, ts, hmac}`.

- `approvers` holds exactly one `kind: "recovery"` key and at least one `"hardware"` key.
- `audit_pub` and `recovery_pub` are X-Wing public keys (§6).
- `components` maps component names (`proto.COMPONENTS`) to their keys.
- `hmac` is base64url of HMAC-SHA256(enrolment secret, `"suslik-genesis-v1" ‖ dCBOR(bundle without hmac)`).
- **The fingerprint** is hex(H(genesis.cbor)), which the terminal and the app compare as `short_fingerprint`: 20
  digits in groups of 5. An invite link pins the full fingerprint.
- **The enrolment secret and the recovery code** are each 128 bits, shown as 26 base32 characters (`typed_code`).

**A record**: `{v: 1, chain, seq, prev, env, leaf, index, path, sig}`.

- `prev` is H of the previous record's file. For the first record of each chain it is H(genesis.cbor), which is also
  that chain's head while it is empty.
- `prev` is not under the owner's signature. The chain enforces it, and the signer's `env.heads[chain]` must be
  `prev` or an older head of the same chain, so changes signed offline still append.

**Replay (`chains.verify`)**, done by every reader for itself, never trusting desk-core:

1. The approvers chain first, then the others.
2. Each record: well formed, at its `seq`, follows `prev`, a `change` leaf for this chain, and its `env.heads` all
   heads of those chains.
3. The signer was a valid approver at the approvers head it signed against, and not revoked at any approvers head
   this chain has already acknowledged. So a revoked key's stashed signatures stop once the owner signs anything
   newer in that chain.
4. The signature verifies through the Merkle path, `(key, ctr)` is not reused by another envelope, and
   `base_version` is current.
5. A reader refuses any chain behind its mark, or rewritten below it. A missing mark (after a restore) means nothing
   is released until an approver signs the current heads.

**Approvers-chain ops**:

| Op | Body | Rule |
|---|---|---|
| `approver.add` | `{key, pub, kind: "hardware", audit_wrap?}` | signed by a valid approver; `audit_wrap` is the audit key sealed to the new device |
| `approver.revoke` | `{key}` | any approver, except that the recovery approver is replaced only by rotation |
| `component.add` | `{name, pub}` | must equal what the component published in `pub/<name>/key.pub` |
| `recovery.rotate` | `{new: {key, pub}, recovery_pub, audit_pub}` | signed by the old recovery key; takes effect 24 h after `env.ts` unless cancelled |
| `recovery.cancel` | `{seq}` | a hardware approver cancels a pending rotation |

`State.effective_recovery_pub(now)` is the newest recovery public key whose rotation has taken effect, never one
still pending. The keyring escrows its master key to it, and fed-signer re-encrypts the root key to it.

**Ops of the other chains.** These are reserved names; each owner's reader enforces their bodies.

- `askers`: `asker.invite`, `asker.pending`, `asker.confirm`, `asker.revoke`, `asker.suspend`, `asker.peer`,
  `root.pin` (ids and keys only).
  - `asker.peer`: `obj` = the asker id, body `{person, root}`, where `root` is the peer's root fingerprint.
  - `root.pin`: `obj` = our own root fingerprint, body `{}`.
- `release`:
  - `policy.set`, `policy.widen`, `circle.members` (ids only);
  - `wording.set`, `budgets.set`, `owner.name`;
  - `statement.mark`, `quote.mark`, `trip.confirm` (hashes, contours, receivers);
  - `auto_switch.set`, `stop.all`, `lift.stop`, `heads.min`;
  - `keyring.grant`, `keyring.revoke` (`{principal: "component:<name>" | "profile:<id>", contour, unwrap: bool}`),
    with `obj = "keyring:<principal>:<contour>"`, so `base_version` counts per grant;
  - `heads.accept`: `{heads: {chain: hex}, seqs: {chain: n}}`. The owner's app signs it after a restore, once it has
    checked the heads against those it last saw (the circles design §8.2, "After a restore"). A reader whose mark is
    missing accepts the chains when the newest `heads.accept` names their current heads, and then writes its mark.
- `changes`: everything else, names included: `person.name`, `circle.name`, `contour.*`, `floor.set`, `label.set`,
  `statement.text`, `settings.set`, and `peer.*` unless it narrows release.

## 5. Component signatures

```
msg = "suslik-<component>-<kind>-v1" ‖ H(dCBOR(obj))        sig = raw r‖s
```

Kinds include `card` (desk-core), `slice`, `manifest`, `flags` and `head` (desk-export and the day signer), `verdict`
(draft-check), `parse` (desk-llm-proxy), `mark` (every reader), and `digest`. Vectors: `vectors/component.json`.

## 6. Sealing

- **The suite.** HPKE (RFC 9180) in base mode: KEM X-Wing (MLKEM768-X25519, id 0x647a), HKDF-SHA256, AES-256-GCM.
  `info` is `"suslik-seal-<purpose>-v1"` and `aad` is empty. The sealed value is base64url(enc ‖ ciphertext).
- **Private keys** are 32-byte seeds. SHAKE256(seed, 96) gives `[0:64]` as ML-KEM-768's d‖z and `[64:96]` as the
  X25519 key. A public key is mlkem_pk (1184 bytes) ‖ x25519_pk (32 bytes).
- **Purposes:** `audit`, `digest`, `verdict`, `revocation`, `history`, `keyring`, `root`. The keyring escrows its
  32-byte master key as `seal(effective_recovery_pub, "keyring", master)` (§4). fed-signer escrows its root key the
  same way as `seal(effective_recovery_pub, "root", root)`, kept in `DATA_DIR/federation/root-sealed` as
  `{v, fp, root, recovery_sha256, sealed, revocation, at}` and backed up. `revocation` is its pre-signed revocation
  notice (`{kind: "revoked", signed: {v, kind, root, fp, ts}, sig}`, the circles design, §10) as
  `seal(effective_recovery_pub, "revocation", notice)`, so the owner can revoke the root with the recovery code alone.
- **The recovery code and its keys.** The recovery code is 128 random bits, typed as 26 base32 characters (§4). The
  app keeps the recovery blob on the server: `anchor/recovery-blob.cbor`, written with the genesis and replaced by
  each `recovery.rotate`, as `{v, salt, nonce, ct}`.
  - **Derivation.** `out = Argon2id(password = the 16 code bytes, salt = blob.salt (16 bytes), t = 3,
    m = 262144 KiB, p = 1, length = 64)`.
  - **The two keys.** `out[0:32]` is the recovery X-Wing seed; its public key is `recovery_pub`. `out[32:64]` is the
    blob key.
  - **The ciphertext.** `ct` = AES-256-GCM(blob key, nonce (12 bytes), dCBOR({recovery_approver: hex P-256 scalar,
    audit_seeds: [hex], pins: {fingerprint}}), aad = "suslik-recovery-blob-v1").
  - **Restoring.** Anything that must restore from the code (the app, or the host with `--new-recovery-code`) reads
    the blob's salt, derives `out`, and so holds the recovery seed.
- Vectors: `vectors/seal.json`, a seed and a sealed text that every implementation must open.

## 7. Askers

- **The canonical ask** is `{text, owner_only, lang, tz}`, with `text` in NFC. `ask_sha256` = hex(H(dCBOR(ask))).
- **The WebAuthn challenge** is H(gate_nonce (16 bytes) ‖ ts (8 bytes, big-endian ms) ‖ ask_sha256 (32 bytes)).
- **Passkeys** must be ES256. A credential's key hash is hex(H(SEC1)).
- **The confirmation code** is the first 8 bytes of H(credential SEC1 ‖ asker id (UTF-8) ‖ the owner's 64-bit
  nonce), read big-endian, mod 10^6, as six digits.

Vectors: `vectors/asker.json`.

## 8. Chain vectors

`vectors/chain.json` is a whole tiny circles directory: a genesis with one device, one recovery key and desk-core,
then an `approver.add` of a second device (signed by the first) and a `policy.set` signed by the second. A reader
that writes the files out and replays them must reach `heads` and `valid_keys`.

## 9. Release objects (signed by components)

Every object below is signed with §5's component signature (`kind` named per object). The JSON wire form is
`{obj, sig, by}`, where `by` is the component's name. Every object carries `v: 1`. Freshness fields shared by the
release objects:

- `export_seq` is the signer's run counter, which never goes down;
- `heads` holds the four chain heads the signer verified;
- `not_after` is epoch ms, 2 hours after signing.

**Who signs what** (§7.4: the two signers, neither of them desk-core):

| Object | kind | Signer | Directory |
|---|---|---|---|
| day row, trip row, flag statement, days head | `row`, `row`, `flags`, `head` | `day-signer` | `days/` |
| quote row, manifest, release head | `row`, `manifest`, `head` | `desk-export` | `release/`, `release-head/` |
| parse | `parse` | `desk-llm-proxy` | (returned to desk-core) |
| verdict | `verdict` | `draft-check` | `check-out/` |
| card, audit head | `card`, `audit` | `desk-core` | `core/` |
| delivery receipt | `receipt` | `desk-gate` (later `fed-signer`) | `queue/` |
| reader mark | `mark` | every reader | `marks/<reader>/mark.cbor` |
| digest question | `digest` | `day-signer`, `desk-export` | `digest/horizon/`, `digest/export/` |

**The objects**:

- **Day row**: `{v, k: "day", id: "d:<person>:<YYYY-MM-DD>", person, precision, date, state, segs, export_seq,
  heads, not_after}`.
  - `precision` is the person's availability precision.
  - `state` is `free | busy | travel`, with `travel` only at `free_busy_travel_day` or finer and only where this
    person may receive the trip. At `segments`, `state` is the day's coarsest state.
  - `segs` is `{morning, afternoon, evening}` at `segments`, otherwise `null`.
- **Trip row**: `{v, k: "trip", id: "t:<person>:<trip id>", person, precision, trip, from, to, country, city,
  record, export_seq, heads, not_after}`.
  - `city` is non-null only at whereabouts `city`.
  - `record` is the hash of the owner's `trip.confirm` record.
- **Quote row**: `{v, k: "quote", id: "q:<person>:<statement or fact id>", person, kind: "statement" | "fact", text,
  sha256, mark, export_seq, heads, not_after}`.
  - `mark` is the hash of the `statement.mark` or `quote.mark` record that confirmed it for this person.
  - `sha256` is the hash that mark binds: the salted content hash for a statement, or hex(H(UTF-8 text)) for a fact.
- **Manifest**: `{v, k: "manifest", person, export_seq, heads, not_after, from, to, trips, quotes, quote_stats}`.
  - `from` and `to` bound the days this person has rows for.
  - `trips` and `quotes` list ids; a left-out row shows.
- **Flag statement**: `{v, k: "flags", person, from, to, flag: bool, export_seq, heads, not_after}`.
  - Signed on request: desk-core writes `check-in/flags/<person>_<from>_<to>`, and the next run answers.
  - `flag: false` is an explicit "no flag".
- **Head**: `{v, k: "head", signer, export_seq, heads, at, not_after}`.
- **Parse**: `{v, k: "parse", ask_sha256, parse, translations: [{lang, text}] (0–2), model, at}`.
  - `parse` is §6.3's schema exactly, or `{"asks": [{"intent": "other", "range": null, "slot": null, "topic":
    null}], "about": "unclear", "lang": <owner's>}` when the model's output failed the schema.
  - A substitute parse the owner picks ("No AI reads this") is a `change` leaf `parse.substitute` in his decision, with
    the same shape.
- **Verdict**: `{v, k: "verdict", body_sha256, class: "proceed" | "held" | "failed", detail, at}`.
  - `detail` is sealed (§6, purpose `verdict`) to the approver devices' audit key.
- **Receipt**: `{v, k: "receipt", ask, person, asker, released_days, at}`. This is the sender's own ledger entry. The
  app uses "a receipt exists for this person" as "not the first answered ask" (§15.2).
- **Reader mark**: `{v, k: "mark", reader, seqs: {chain: n}, heads, at}`.

## 10. The card and the decision

**The card** (kind `card`, signed by desk-core):

```
{ v, k: "card", id: "cd_…", ask: "ak_…", channel: "link", asker, person, circle,
  question: { ask: {text, owner_only, lang, tz}, ask_sha256, assertion: Assertion },
  parse: {obj, sig, by} | null,
  parts: [ { n, intent, range, slot, precision, status: "draft" | "no_draft", reason, rows: [ids], quotes: [ids] } ],
  body: { kind: "template", text, lang, preview, preview_lang } | null,
  flag: {obj, sig, by} | null,
  device: "pending" | "confirmed",
  first: bool,
  widen: Widen | null,
  risk: [ { code, dates: [YYYY-MM-DD], blocking: bool } ],
  ready: bool, ready_reason, state: "open" | "sent" | "closed" | "changed",
  received_at, expires_at, heads, export_seq }
```

- `reason` is one of `policy_intent`, `policy_contour`, `policy_precision`, `over_budget`, `hold`, `unconfirmed`,
  `stale`, `no_calendar`, `not_classified`, `today`, `past`, `blocking`, `unseen`, `told_changed`, `no_match`,
  `about_other`, `other`, `owner_only`.
- **Card words.** Risk lines and `ready_reason` are codes. The words for them, and for intents and precisions, are
  the app's (§15.2), from `vectors/words.json`.
- **Names** come from the verified `changes` records: `person.name`, `circle.name` and `contour.*`.
- **The assertion** is WebAuthn's own fields, base64url: `{cred, authenticatorData, clientDataJSON, signature,
  gate_nonce, ts}`. The app verifies it against the credential key in the `askers` chain.
- `card_sha256` is hex(H(dCBOR(card))).

**A decision** is §3's envelope with op `asks.decide`. Its leaves:

- **page:** `{t: "decision.page", salt, ask_sha256, body_sha256, to: {channel, asker, person}, heads_approvers}`.
- **sender:** `{t: "decision.sender", salt, ask, ask_sha256, do: "send", kind: "template" | "owner" | "refusal",
  card_sha256, to, body_sha256, preview_sha256, page_leaf, body?, check?, widen?, parts?, second?}`.
  - `kind: "owner"` carries `body: {text}` and `check`: the verdict's hash, plus `second: true` when the owner
    confirmed a held verdict.
  - `parts` is the list of part numbers sent ("Send the parts I can answer"), and any Adjust as `[{n, precision?,
    range?}]`, which only narrows.
  - `widen` is the hash of a `policy.widen` change leaf in the same envelope (one card only).
- `asks.undo`: `{ask}`, posted to desk-core and on the direct narrowing path.

**Hashes the leaves bind:**

- **Bodies.** `body_sha256` = `dhash({"text": T})` for every kind (template, owner and refusal), where `T` is the
  outgoing body exactly as sent. A sender refuses a body whose `T` is not already in canonical form (§11). Likewise,
  `preview_sha256` = `dhash({"text": P})` over the owner-language preview.
- **`check`** = `dhash(verdict.obj)`. The verdict travels beside the decision as `{obj, sig, by: "draft-check"}`. A
  verdict of class `held` also needs `second: true` in the sender leaf, and `failed` is never sent.
- **`ask_sha256`.** For a link asker it is §7's canonical ask. For a peer it is `dhash(frame)` over the inbound MLS
  ask frame, co-signature included: `{v, type: "ask", id, at, body: {text, owner_only, lang?, tz?}, cosig}`. The
  frame names which peer asked which ask, which the link canonical ask does not.
- **Recipients.** For a link asker, `to` = `{channel: "link", asker, person}`. For a peer, `to` = `{channel: "group",
  asker, person, members: [peer root fingerprints, sorted]}`. The page and sender leaves carry the same `to`, and
  every sender (desk-gate, fed-signer) refuses a decision whose two `to`s differ or whose `channel` is not its own.

**The sender's checks** (desk-gate now, fed-signer in phase 4) are in frontdesk/sender.py (to come), with
`vectors/sender-checks.json` (§7.1 step 9). The outbound item from desk-core:

```
{ type: "answer", ask, decision: {C, env, page: {leaf, index, path}, sender: {leaf, index, path}, sig},
  rows: [{obj, sig, by}], manifest: {obj, sig, by}, flag: {obj, sig, by} | null, parse: {obj, sig, by} | null,
  verdict: {obj, sig, by} | null, slot_at }
```

The asker page receives `{C, key, op, heads_approvers, leaf: page leaf, index, path, sig, body}`, plus the approver
chain from `GET /v1/approvers`.

## 11. Bodies: the canonical form and the templates

- **The canonical form** (§8.2) is frontdesk/canonical.py (to come), with `vectors/canonical.json`, which also lists the
  refusals.
- **Templates** live in frontdesk/lang/<lang>.json (to come). The owner's wording is in `wording.set` records in `release`.
- **Rendering** is frontdesk/render.py (to come), `render(parts, values, lang, wording, owner_name, asker_tz, owner_tz)`, which
  returns the body and the owner-language preview. Its vectors are `vectors/render.json`, byte for byte.

## 12. Services and their APIs

Bearers are files: `DATA_DIR/circles/keys/<client>-<server>/bearer`, made by `scripts/stack-init.py`.

- **desk-gate (public).** On the asker host, under `/v1/` (§14.2):
  - `POST /v1/webauthn/register/options`, `POST /v1/webauthn/register`, `POST /v1/webauthn/login/options`,
    `POST /v1/webauthn/login`;
  - `POST /v1/asks/options` returns `{gate_nonce, ts}` for the next ask's challenge;
  - `POST /v1/asks`, `GET /v1/asks`, `GET /v1/approvers?head=`, `GET /v1/nonce`, `POST /v1/push`, `POST /v1/narrow`.
- **desk-gate's details** (`frontdesk/gate.py`). Every route but `/v1/approvers`, `/v1/narrow`, `/v1/nonce` (POST)
  and the WebAuthn routes needs the session cookie `__Host-desk`; without one the answer is a bare 404.
  - `GET /v1/session` returns `{asker, cred, device}`, where `cred` is the credential's key hash and `device` is
    `confirmed` (an `asker.confirm` names it), `pending` (an `asker.pending` does) or `registered`.
  - `GET /v1/approvers` returns `{genesis, records, words, narrowed, vapid}`: the genesis and every `approvers`
    record as base64url dCBOR, the `wording.set` page forms, the `approver.revoke` page forms received on the
    narrowing path, and the push key's SEC1 (base64url), or null with push off. It always returns the whole chain.
  - `POST /v1/push/options` returns `{gate_nonce, ts}`. `POST /v1/push {subscription: {endpoint, p256dh, auth},
    assertion}` takes a subscription whose endpoint is `https` on a host of `DESK_PUSH_HOSTS`, with an assertion over
    the §7 challenge in which `dhash(subscription)` takes the place of `ask_sha256`.
  - `POST /v1/narrow {signed: {env, leaves: [{leaf, index, path}], sig}}` takes `change` leaves of `asker.revoke`,
    `approver.revoke`, `auto_switch.set` (only with `on: false`), `stop.all`, `heads.min` and `asks.undo`, signed by
    a key valid at the gate's current `approvers` head and not revoked on this path. It returns 202 `{applied}`.
  - `POST /v1/nonce {signed}` takes `asker.nonce` leaves the same way; `GET /v1/nonce` returns the page form for the
    session's credential, or null.
  - `GET /v1/asks` returns `{asks: [{id, ask_sha256, received_at, no_answer_after, state}]}`, `state` being `sent`,
    `waiting`, `closed` or `answered`; an answered one adds `answer` (the `decision.page` page form and
    `body: {text}`), `answered_at` and `visible_until`. Times are ms.
  - An outbound `answer` item is `{type: "answer", ask, decision: {env, sig, page: {leaf, index, path}, sender: {leaf,
    index, path}}, body: {text}, rows, manifest}`. `body` is the text desk-core rendered from a template, which the
    senders' check renders again from the signed rows; an owner's own text travels in the `decision.sender` leaf
    instead. Release heads are read from `release-head/` (desk-export) and `days-head/` (the day signer).
  - Phase 3: an outbound `auto` item is `{type: "auto", ask, switches: [hash of each auto_switch.set record], rows,
    manifest, flag, parse, slot_at}`. The gate takes only switches in its own release chain, on, the newest for their
    circle and intent, all of one circle, and not switched off on the direct path; then the senders' `check_auto`.
    `slot_at` (ms) is the digest's release moment. The gate cannot read the digest times (they live in `changes`), so it
    takes a moment only on a whole minute, within 5 minutes of its own clock, 10 minutes or more after the ask, and
    at most 6 distinct moments in any 24 hours; it delivers at that moment exactly, never at a slot.
  - An automatic answer in `GET /v1/asks` is `{auto: true, ask_sha256, body: {text}, switches: [page form], parse,
    flag, rows}`, the last three `{obj, sig, by}`. The page checks each against the approver chain (component keys
    from the genesis and `component.add`): desk-llm-proxy's parse for this ask's hash with template intents only, the
    day signer's `flag: false`, its rows for that same person, and owner-signed switches, on, of one circle, covering
    every intent. It labels the answer as automatic. The wording itself is the senders' rendering, which the page
    does not repeat.
- **desk-core ← desk-gate** on `desk-core`:
  - `POST /v1/inbound {type: "ask", ask_id, asker, ask, assertion, received_at}`;
  - `POST /v1/inbound {type: "register", asker, cred, cred_pub}`;
  - `GET /v1/outbound?after=<cursor>` is a long poll of the items of §10, `close`, `nonce` and `narrow`.
- **desk-core ← gateway** on `desk`: `/v1/<route>` for each owner route of the circles design §14.1, behind the
  gateway's bearer. Request and response bodies pass through unchanged.
- **desk-llm-proxy ← desk-llm** on `desk-llm`: `POST /v1/parse {text_obj, signature}`, where `signature` is the asker
  assertion or the owner's `preview` envelope. It returns `{obj, sig, by}` (the parse).
- **The keyring → desk-export** (phase 5) runs on a Unix socket, `DATA_DIR/circles/keyring-sock/desk-export/kr.sock`,
  with a token file beside it: `POST /v1/unwrap {items: [{ref, envelope}]}` returns `{items: [{ref, data} | {ref,
  error}]}`. A ref is `edge:<uuid>` or `episode:<uuid>`. desk-export exports no item the keyring refuses, and never
  holds a contour key.
- **desk-core → desk-llm** on `desk-llm`: `POST /v1/parse` with the same body. desk-llm forwards it to the proxy in a
  fresh worker per request.

## 14. Adding a device, and the audit key's wrap

- **The relay.** The new device makes its approver key (P-256, signing) and a P-256 key-agreement key (the Secure
  Enclave; on Android a Keystore `PURPOSE_AGREE_KEY` key). It shows a fresh 128-bit secret as a typed code (§4) or
  QR, and posts `POST /api/v1/approvers/pending {pub, agree_pub, mac}`, where `mac` = base64url(HMAC-SHA256(secret,
  "suslik-approver-v1" ‖ dCBOR({pub, agree_pub}))).
- **The enrolled device** types or scans the code, fetches the entry, checks `mac`, shows both fingerprints for
  comparison, and signs `approver.add {key, pub, kind: "hardware", audit_wrap}`. It then posts the pins with
  `POST /api/v1/approvers/pending/pins {pins: {fingerprint}, mac}`, where `mac` = HMAC(secret, "suslik-pins-v1" ‖
  dCBOR(pins)), and the new device reads them back with `GET`. The gateway and desk-core only relay, and each entry
  expires after 15 minutes, single use.
- **`audit_wrap`** = base64url of HPKE base mode with DHKEM(P-256, HKDF-SHA256), HKDF-SHA256 and AES-256-GCM, to
  `agree_pub`. `info` is "suslik-audit-wrap-v1", `aad` is empty, and the output is `enc ‖ ct`. The plaintext is
  dCBOR({audit_seeds: [hex, newest last]}). A device keeps its own copy wrapped by its own hardware key.
- **Recovery blob pins** are `{components: hex(H(dCBOR(genesis.components))), recovery_pub}`, not the genesis
  fingerprint, which would be circular because the genesis carries `blob_sha256`.
