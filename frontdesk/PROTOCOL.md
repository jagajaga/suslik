# The front desk's wire format

The bytes every signer and verifier of circles agree on: the owner's apps (Kotlin; Swift in SuslikUI), the asker page
(JS), the gateway (JS), the front desk (Python, `frontdesk/`), federation and fed-signer (Rust), and the keyring. The
design is [docs/CIRCLES.md](../docs/CIRCLES.md) (§8.2 keys, logs, cards and decisions). The reference code is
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

Under `DATA_DIR/circles/`, each directory has one writer (docs/CIRCLES.md §4).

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
- `release`:
  - `policy.set`, `policy.widen`, `circle.members` (ids only);
  - `wording.set`, `budgets.set`, `owner.name`;
  - `statement.mark`, `quote.mark`, `trip.confirm` (hashes, contours, receivers);
  - `auto_switch.set`, `stop.all`, `lift.stop`, `heads.min`;
  - `keyring.grant`, `keyring.revoke` (`{principal: "component:<name>" | "profile:<id>", contour, unwrap: bool}`).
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
- **Purposes:** `audit`, `digest`, `verdict`, `revocation`, `history`.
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

## 9. Still to come in this file (phase 2)

Cards, slices and manifests, flag statements, draft-check verdicts, the body canonical form, template rendering and
the senders' checks, each with vectors (`render.json`, `canonical.json`, `sender-checks.json`).
