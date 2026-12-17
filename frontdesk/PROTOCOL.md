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
- **label** is `suslik-decide-v1` for the decision ops `asks.decide` and `asks.decide1`, and `suslik-change-v1` for
  every other op. The op is inside C, so ops stay domain-separated.
- **What C hides.** C is salted, so a party given only C, such as the asker page, learns neither when nor how often
  the owner signed. Chain records are committed the same way (§4). `heads.approvers` is signed in clear, so the page can check which approver chain the signature
  stands on.
- **Leaves.** `leaf_hash = H(0x00 ‖ dCBOR(leaf))` and `inner = H(0x01 ‖ left ‖ right)`, as in RFC 6962.
- **The tree.** It has a fixed depth of 8 (up to 256 leaves). Padding leaves are 32 fresh random bytes each, never a
  constant, so a path never shows the batch size. A path is the 8 sibling hashes, bottom up, with the leaf's
  `index`; bit *i* of `index` says whether the sibling at level *i* is on the left.
- **Leaf types** (closed). Every leaf carries `t` and a 128-bit `salt`.
  - `change`: `{t, salt, chain, op, obj, base_version, body}`. It becomes a record of `chain` (§4). `base_version`
    is the number of earlier records with the same `(chain, obj)`; a stale one is refused.
  - `decision.page`: `{t, salt, ask, ask_sha256, body_sha256, to, heads_approvers}`. This is the only leaf the
    asker page receives. `ask` is the ask id, so the signed answer is bound to its ask: the page leaf, the sender
    leaf and the outbound item name the same one, or the answer is refused.
  - `decision.sender`: `{t, salt, ask, ask_sha256, do, kind, card_sha256, to, body_sha256, preview_sha256, page_leaf,
    body?, check?, widen?, second?}`. `page_leaf` is the hex hash of its page leaf. The sender gets this leaf, the
    page leaf, and both paths.
  - `text`: `{t, salt, sha256}`, an owner signature over one text that is not a record (§13). It is never appended
    to a chain, and a decision batch refuses it.
- **Decision ops.** `asks.decide` is a batch: `decision.*` leaves only, any number of cards. `asks.decide1` is one
  card's decision: its page leaf at index 0, its sender leaf at 1, then the `change` leaves that card brings (a
  Remember's `policy.widen`, a `parse.substitute`). The padding hides how many leaves an envelope has, so only the op
  tells a batch from one card: every reader (the fold, desk-export, the senders) applies a `change` leaf only from an
  `asks.decide1` envelope or an ordinary change envelope, never from `asks.decide`. This holds on every chain: an
  `approver.add`, an `asker.confirm`, a `calendar.classify` or a `heads.accept` signed in a batch is on its chain and
  counts for nothing (`chains.Record.in_batch`).

**On the wire** (JSON): `{env, leaves: [{leaf, index, path}], sig}`. A party that must not see the envelope gets
`{C, key, op, heads_approvers, leaf, index, path, sig}`.

Vectors: `vectors/envelope.json` (one change, a batch of two decisions, and one card's decision with its change leaf,
each with tampered copies that must fail).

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
blob_sha256, ts, salt, hmac}`.

- `approvers` holds exactly one `kind: "recovery"` key and at least one `"hardware"` key.
- `audit_pub` and `recovery_pub` are X-Wing public keys (§6).
- `components` maps component names (`proto.COMPONENTS`) to their keys.
- `hmac` is base64url of HMAC-SHA256(enrolment secret, `"suslik-genesis-v1" ‖ dCBOR(bundle without hmac)`).
- `salt` is 128 random bits (base64url) that commit `ts`. **The committed genesis** is the bundle with `ts` and
  `salt` replaced by `C` = hex(H(dCBOR(`{salt, ts}`))). It is all the asker page is given, so it does not learn when
  circles was set up; the file keeps `ts` and `salt` as the opening.
- **The fingerprint** is hex(H(dCBOR(committed genesis))), never H of the file. The terminal and the app compare it as
  `short_fingerprint` (20 digits in groups of 5), an invite link and the asker page pin the full fingerprint, and it
  is every chain's first head. `vectors/chain.json` carries `genesis_hex`, `genesis_committed_hex` and the
  fingerprint every reader must give.
- **The enrolment secret and the recovery code** are each 128 bits, shown as 26 base32 characters (`typed_code`).

**A record**: `{v: 1, chain, seq, prev, env, leaf, index, path, sig}`. The file keeps the whole envelope: it is the
opening of the record's committed form.

- **The committed form** (`chains.committed`) is the record with `env` replaced by what a signature check needs in
  clear: `{v, chain, seq, prev, C, key, op, heads_approvers, leaf, index, path, sig}`, where `C` is the envelope's
  commitment (§3, hex), `key` and `op` are `env.key` and `env.op`, and `heads_approvers` is `env.heads.approvers`. When
  the owner signed and how often (`ts`, `ctr`, `nonce`, `id`) stay inside the salted `C`. It is all a reader without
  the opening (the asker page, through desk-gate's `/v1/approvers`) is given, and it is enough to check every
  signature and every `prev`.
- **A record's hash**, and so a chain's head, is H(dCBOR(committed form)), never H of the file. `prev` is the
  previous record's hash. For the first record of each chain it is the genesis fingerprint, which is also that
  chain's head while it is empty.
- Readers that hold the files (desk-core, desk-gate, the senders, the day signer, desk-export, the owner's apps)
  read the time and counter from `env`: the counter check, the recovery delay and every time rule use the opening.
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
| `approver.add` | `{key, pub, kind: "hardware", audit_wrap?}` | signed by a valid approver; `audit_wrap` is the audit key sealed to the new device; one the recovery key adds is provisional for 72 h |
| `approver.revoke` | `{key}` | any approver, except that the recovery approver is replaced only by rotation; the recovery key's revocation of a device enrolled > 72 h ago waits 72 h |
| `component.add` | `{name, pub}` | must equal what the component published in `pub/<name>/key.pub` |
| `recovery.rotate` | `{new: {key, pub}, recovery_pub, audit_pub}` | signed by the old recovery key; takes effect 24 h after `env.ts` unless cancelled |
| `recovery.cancel` | `{seq}` | cancels a pending rotation (a hardware approver, never the recovery key) or a pending revocation (a device enrolled > 72 h ago, never its target); `seq` is an integer, never a bool |

**The 72-hour rules** (`chains.approver_rule(st, key, op, body, ts, now_ms=None)`; the circles design, §8.2). Every
reader applies them on replay. desk-core calls the same function with its own clock before it takes an approvers
change.
- **Time on the approvers chain.** The chain takes no future `env.ts`: desk-core refuses an approvers change signed
  more than 2 s after its clock, or more than 30 s before it (`clock`). Both bounds are the writer's, at write
  time: a replay never applies them, however late it runs. desk-core also judges every time rule below twice, at
  the change's time and at its own clock, and refuses with `clock` when the two outcomes differ: a change signed
  just before a due time or a 72-hour edge and sent after it is never taken as if the edge had not passed (the
  app re-signs at the server's time). A record signed more than 5 s before
  the newest `env.ts` the chain has seen is refused by desk-core (`ts_order`) and by every replay. Each approvers
  record takes effect at that newest `env.ts`, its own included (`State.approvers_at`): every time rule below, its
  waits and its `added_ms` read that time, so a record signed a little earlier never un-settles a wait or cancels
  one that has fallen due.
- A device added by the recovery key, or by a provisional device, is provisional until 72 h after the recovery key
  added it. Until then it revokes no approver added before it, whatever revocation is pending, and cancels nothing.
- The recovery key's `approver.revoke` of a hardware approver enrolled more than 72 h ago takes effect 72 h after its
  `env.ts`, unless the target revoked another approver within the 72 h before it (then at once). Its target is
  suspended from that record on: it signs nothing on the approvers chain, and on the others only `stop.all`,
  `asker.revoke` and an `asker.suspend` whose `on` is `true` (`chains.narrows`; lifting a suspension widens). No decision it signs is valid
  (`State.key_valid(key, pos)` is false for it unless asked about a narrowing). A hardware approver's own revocation of
  a suspended device takes effect at once.
- `recovery.cancel {seq}` of that revocation is signed by another hardware approver enrolled more than 72 h ago. A
  device never cancels its own revocation, and a suspended device cancels nothing.
- A `recovery.rotate` while another is pending (not cancelled, not yet in effect) is refused: the first in the chain
  wins.
- The revocation (or a rotation) is in effect at its due time, `effective_ms`: a record on any chain signed at or
  after it by the target (or the old recovery key) is refused (`State.removed_by`), whatever approvers record comes
  after. A reader replaying the chain also marks the target revoked at the first approvers record signed after the
  due time; `settle_rotations(st, now)` does the same for the current state, and desk-core settles by its clock on
  every request.
- `vectors/approvers-fold.json` holds these rules as signed steps that every chain reader replays (desk-core,
  desk-gate, fed-signer, federation, the apps). Each step gives the writer's verdict at the step's clock
  (`now_ms`), whether the clock-less replay takes the record, and the whole settled state after it. The two differ
  only where the writer's clock is the guard (`clock`): a replay has no clock. A change approver_rule passes but the
  replay refuses (a shape such as an `approver.add` whose key is not a string) is answered `refused`: desk-core's
  append replays the chain with it on. Every rule has a step a writer takes and one it refuses, and each 72-hour,
  2-second and 5-second boundary has a step 1 ms past it and one exactly on it.
- **Replay limits: they need an honest writer.** A replay has no clock, so two things only desk-core's checks stop.
  A writer that bypassed desk-core could do both, and every reader would take the result.
  - (a) A forward-dated approvers record settles pending 72-hour waits early on replay. For example, the recovery key
    revokes a seasoned device at `t`, and a record dated `t + 72 h + 1 ms` follows at once: the device is revoked.
    desk-core takes no approvers change signed more than 2 s after its clock, so such a record never comes through
    it.
  - (b) `State.removed_by` judges a record on the other chains at the removed signer's own `env.ts`. A removed device
    can sign a narrowing after its due time, date it just before, and sign it against a head from before the
    revocation settled; a replay takes it. desk-core settles by its clock on every request and refuses it.
  - (c) A replay judges every time rule at the record's own time (its newest approvers time), never at the time it
    was written. A writer could sign a change just before an edge and post it after the edge had passed: a cancel
    of a revocation or rotation that had fallen due, a provisional device's change, a device's cancel before it is
    72 hours enrolled, the recovery key's revocation of a device as if it were younger or had revoked more
    recently, a rotation while another is still pending. A replay takes the outcome at the signed time. desk-core
    judges each rule at its clock too and refuses any change whose outcome differs (`clock`). What it takes still
    counts from the signed time, up to 30 s before desk-core's clock: a 72-hour or 24-hour wait a change starts can
    end up to 30 s sooner than one counted from its arrival, never more.

`State.effective_recovery_pub(now)` is the newest recovery public key whose rotation has taken effect, never one
still pending. The keyring escrows its master key to it, and fed-signer re-encrypts the root key to it.

**Ops of the other chains.** These are reserved names; each owner's reader enforces their bodies.

- `askers`: `asker.invite`, `asker.pending`, `asker.nonce`, `asker.confirm`, `asker.revoke`, `asker.suspend`, `asker.peer`,
  `root.pin` (ids and keys only).
  - `asker.invite`, `asker.pending`, `asker.nonce`, `asker.confirm`, `asker.revoke`, `asker.suspend`: `obj` = the
    bare asker id, the body's `asker` (core_ops.OPS derives it; never `revoke:<id>` or the like). Every reader refuses
    an `asker.invite` whose `obj` is not its body's `asker`, with no change to any asker; it would name one asker to
    the readers that key by `obj` and another to those that key by the body.
  - Every reader folds it the same way, checked by `vectors/askers-fold.json`. A device goes `pending`,
    `nonce_sent`, `confirmed`, one record each and in that order; a record out of order changes nothing. A
    whole-asker `asker.revoke` (no `cred_sha256`) revokes every device the asker has, and a device registered while
    the asker is revoked is revoked.
  - `asker.suspend`: body `{asker, on}`, `on` a boolean and required; a record without one changes nothing.
  - `asker.peer`: `obj` = the asker id, body `{person, root}`, where `root` is the peer's root fingerprint.
  - An `asker.invite` or `asker.peer` for an asker already known brings it back (`revoked` cleared) with its devices
    as they were (revoked ones stay revoked) and its suspension, if any (`vectors/askers-fold.json`).
  - An asker's link opens only with the newest `asker.invite`'s token (`token_sha256`): a re-invite cuts every earlier
    link. A peer asker has no token, and `asker.peer` naming a link asker clears it. The vector pins it per step.
  - A device (`cred_sha256`) that `asker.pending`, `asker.nonce` or `asker.confirm` names under two different askers
    is revoked under both, whichever came first, and stays revoked. One asker's key registered again through
    another's link never counts as confirmed for either.
  - A `cred_sha256` that is not exactly 64 lowercase hex (`proto.cred_ok`: not empty, not uppercase, no trailing
    newline, a string) names no device. An `asker.pending`, `asker.nonce` or `asker.confirm` carrying one changes
    nothing; an `asker.revoke` carrying one revokes the whole asker (`vectors/askers-fold.json`).
  - A peer asker has no devices: an `asker.revoke` naming one revokes the whole peer, as federation reads it.
    desk-core's `DELETE /askers/:id?device=` refuses one for a peer asker (`peer_device`).
  - `root.pin`: `obj` = our own root fingerprint, body `{}`.
- `release`:
  - `policy.set`, `policy.widen`, `circle.members` (ids only);
  - `wording.set`, `budgets.set`, `owner.name`;
  - `statement.mark`, `quote.mark`, `trip.confirm` (hashes, contours, receivers);
  - `auto_switch.set`, `stop.all`, `lift.stop`, `heads.min`;
  - `keyring.grant`, `keyring.revoke` (`{principal: "component:<name>" | "profile:<id>", contour, unwrap: bool}`),
    with `obj = "keyring:<principal>:<contour>"`, so `base_version` counts per grant;
  - `heads.accept`: `{heads: {chain: hex}, seqs: {chain: n}}`. The owner's app signs it after a restore, once it has
    checked the heads against those it last saw (the circles design §8.2, "After a restore"). desk-core takes it
    signed alone, within 30 s before its clock and 2 s after it (`clock`), naming every chain's current head and
    seq (409 `heads` otherwise). A reader whose mark is missing accepts the chains when the newest `heads.accept`
    signed after it found the mark missing names the heads at its own position (`chains._names_its_heads`): on
    `release` its own predecessor, and on every other chain a head after which each record was signed against a
    `release` head at or after the `heads.accept`, with `seqs` their positions. An older or rolled-back head needs a
    fresh one. The reader then writes its mark. So that one `heads.accept` is enough, desk-core refuses any change
    signed before the newest one: against an older `release` head 409 `heads`, dated before it 422 `clock`.
- `changes`: everything else, names included: `person.name`, `circle.name`, `contour.*`, `floor.set`, `label.set`,
  `statement.text`, `settings.set`, and `peer.*` unless it narrows release.

**How readers fold the release chain** (`sender.release_state`; the bodies of every op are in suslik/docs/API.md,
"Circles: asks, approval, circles, askers", section "Ops"):

- The newest record of an `obj` replaces the one before. A body not of the documented shape is skipped, which only
  ever releases less.
- `policy.set`'s `intents` map each intent to a precision: `availability`, `plans` and `meeting_request` on `none`,
  `free_busy_day`, `free_busy_travel_day`, `segments`; `whereabouts` on `none`, `country`, `city`; the quote intents
  on `none`, `quotable`. A missing intent is `none`. A contour not in the newest `contours.set`, deleted or
  `never_out` is never allowed.
- `circle.members` is the whole list. A person in two circles is in none. A `policy.widen` signed before the person's
  last move into a circle is void, as is one naming a contour whose version changed, or that was deleted, merged or
  split, after it was signed. `once` widenings count only for `from_ask`.
- Receivers of a mark count a circle only for members who joined before the mark was signed: adding a member is a
  widening until the owner confirms the mark again. A trip is released to a person whose policy allows all its
  contours and whose whereabouts precision is not `none`.
- A `statement.mark`, `quote.mark` or `trip.confirm` holds only while none of its contours changed version (a merge,
  split or new description bumps it) or was deleted after it was signed (`marks_hold`; §5.5 of the circles design).
- A change record signed in an `asks.decide` (batch) envelope never counts, wherever it sits; every reader skips
  it. One signed in an `asks.decide1` envelope counts like any change record.
- `budgets.set`'s scope is its `obj`: `budgets:default`, then `budgets:<circle>`, then `budgets:<person>`, over the
  defaults. Senders use `days_ask`, `days_month` and `gate_share`.
- A `stop.all` holds until a `lift.stop` names its hash; `asks.undo` takes an ask back for good; `heads.min` raises
  the oldest heads a sender accepts, per chain, and never lowers them.

## 5. Component signatures

```
msg = "suslik-<component>-<kind>-v1" ‖ H(dCBOR(obj))        sig = raw r‖s
```

Kinds include `card` and `bind` (desk-core; the day signer co-signs a `bind`), `slice`, `manifest`, `flags` and `head` (desk-export and the day signer), `verdict`
(draft-check), `parse` (desk-llm-proxy), `mark` (every reader), and `digest`. Vectors: `vectors/component.json`.

## 6. Sealing

- **The suite.** HPKE (RFC 9180) in base mode: KEM X-Wing (MLKEM768-X25519, id 0x647a), HKDF-SHA256, AES-256-GCM.
  `info` is `"suslik-seal-<purpose>-v1"` and `aad` is empty. The sealed value is base64url(enc ‖ ciphertext).
- **Private keys** are 32-byte seeds. SHAKE256(seed, 96) gives `[0:64]` as ML-KEM-768's d‖z and `[64:96]` as the
  X25519 key. A public key is mlkem_pk (1184 bytes) ‖ x25519_pk (32 bytes).
- **Purposes:** `audit`, `digest`, `verdict`, `revocation`, `history`, `keyring`, `root`. The keyring escrows its
  32-byte master key as `seal(effective_recovery_pub, "keyring", master)` (§4). fed-signer escrows its root key the
  same way as `seal(effective_recovery_pub, "root", root)`, kept in `DATA_DIR/federation/root-sealed` as
  `{v, fp, root, recovery_sha256, sealed, at}` and backed up.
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

- **One live link asker per person.** desk-core refuses an `asker.invite` that names a new asker id for a person
  whose link asker is not revoked as a whole (422 `person_has_asker`). A re-invite names the same asker id, and its
  token replaces the old one in every reader (§4). A peer asker for the same person is not counted.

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
| day row, trip row, flag statement, days head | `row`, `row`, `flags`, `head` | `day-signer` | `days/` (the head also, byte for byte, in `days-head/`, the only part desk-gate mounts) |
| quote row, manifest, release head | `row`, `manifest`, `head` | `desk-export` | `release/`, `release-head/` |
| parse | `parse` | `desk-llm-proxy` | (returned to desk-core) |
| verdict | `verdict` | `draft-check` | `check-out/` |
| card, audit head | `card`, `audit` | `desk-core` | `core/` |
| bind (phase 3) | `bind` | `desk-core` | `check-in/auto/<ask>.json` |
| bind co-signature (phase 3) | `bind` | `day-signer` | `days/auto/<ask>.json` |
| delivery receipt | `receipt` | `desk-gate` (later `fed-signer`) | `queue/` |
| reader mark | `mark` | every reader | `marks/<reader>/mark.cbor` |
| digest question | `digest` | `day-signer`, `desk-export` | `digest/horizon/`, `digest/export/` |
| daily summary (phase 3) | `digest` | `desk-gate` (later `fed-signer`) | `digest/summary/` |

**The objects**:

- **Day row**: `{v, k: "day", id: "d:<person>:<YYYY-MM-DD>", person, precision, date, state, segs, times, local,
  export_seq, heads, not_after}`.
  - `precision` is the person's availability precision.
  - `state` is `free | busy | travel`, with `travel` only at `free_busy_travel_day` or finer and only where this
    person may receive the trip. At `segments`, `state` is the day's coarsest state.
  - `segs` is `{morning, afternoon, evening}` at `segments`, otherwise `null`.
  - `times` is `{segment: [start_ms, end_ms]}` only when this person's whereabouts precision is `country` or finer
    (the asker's clock times reveal the owner's zone), otherwise `null`; `local` is `{segment: ["HH:MM", "HH:MM"]}` in
    the owner's home zone, for the preview, with the same rule.
- **Trip row**: `{v, k: "trip", id: "t:<person>:<trip id>", person, precision, trip, from, to, country, city,
  record, export_seq, heads, not_after}`.
  - `city` is non-null only at whereabouts `city`.
  - `record` is the hash of the owner's `trip.confirm` record.
- **Quote row**: `{v, k: "quote", id: "q:<person>:<statement or fact id>", person, kind: "statement" | "fact", text,
  sha256, salt, mark, export_seq, heads, not_after}`.
  - `mark` is the hash of the `statement.mark` or `quote.mark` record that confirmed it for this person.
  - `sha256` is the hash that mark binds: the salted content hash for a statement, or hex(H(UTF-8 text)) for a fact.
  - `salt` is the statement's content salt (`null` for a fact), so a sender recomputes the salted hash from `text`.
- **Manifest**: `{v, k: "manifest", person, export_seq, heads, not_after, from, to, trips, quotes, quote_stats}`.
  - `from` and `to` bound the days this person has rows for. The day signer's `from` is today in the owner's home
    zone, and its `not_after`, like every row and head of that run, is at most the next midnight there, so a fresh
    manifest is today's: a sender takes "today" as the manifest's `from`. No row, manifest or head names the zone,
    which stays in `log/content` for the day signer alone.
  - `trips` and `quotes` list ids; a left-out row shows.
  - Each signer signs a manifest of its own rows: the day signer's carries `from`, `to` and `trips` (with `quotes: []`,
    `quote_stats: {}`), desk-export's carries `quotes` and `quote_stats` (with `from` and `to` null, `trips: []`).
    Senders take only the day signer's; desk-core ranks quotes with desk-export's.
- **Flag statement**: `{v, k: "flags", person, from, to, flag: bool, auto: bool, export_seq, heads, not_after}`.
  - Signed on request: desk-core writes `check-in/flags/<person>_<from>_<to>`, and the next run answers.
  - `flag: false` is an explicit "no flag".
  - `auto: true` says the range may also go out automatically (phase 3): no flag, and no day in it is busy from an
    unsorted event or one the owner has not labelled himself, nor from such events' smoothed pattern. A series marked
    "may show" would clear that; no such record exists yet, so these days always fall back to approval.
- **Head**: `{v, k: "head", signer, export_seq, heads, at, not_after}`.
- **Parse**: `{v, k: "parse", ask_sha256, asker, cred_sha256, ask_lang, ask_tz, parse, translations: [{lang, text}]
  (0–2), model, at}`. `asker` and `cred_sha256` (hex of the credential's `cred_sha256`) are the proxy's own reading
  of the assertion it verified (a peer ask: the peer asker and `null`; an owner preview: both `null`); `ask_lang` and
  `ask_tz` are the ask's own, byte for byte. The model's output never sets them. desk-core takes a parse only when all
  four match the ask it holds (§10).
  - `parse` is §6.3's schema exactly, or `{"asks": [{"intent": "other", "range": null, "slot": null, "topic":
    null}], "about": "unclear", "lang": <owner's>}` when the model's output failed the schema.
  - A substitute parse the owner picks ("No AI reads this") is a `change` leaf `parse.substitute` in his decision, with
    the same shape.
- **Verdict**: `{v, k: "verdict", body_sha256, class: "proceed" | "held" | "failed", detail, at}`.
  - `detail` is sealed (§6, purpose `verdict`) to the approver devices' audit key.
  - Without the data it compares against, the class is `failed` with `detail.reason` `no_graph` (no driver, or the
    graph refused) or `no_vault`: nothing is called clean unchecked.
- **Receipt**: `{v, k: "receipt", ask, person, asker, released_days, at}`. This is the sender's own ledger entry.
  "Not the person's first answer" is never read from receipts: it is the owner's own approval, `approved` (§10).
- **Reader mark**: `{v, k: "mark", reader, seqs: {chain: n}, heads, at}`.
- **Digest question** (kind `digest`, by `day-signer` in `digest/horizon/`, by `desk-export` in `digest/export/`):
  `{v, k: "digest", id, kind, seq, sealed_sha256}`, where `kind` is `calendar | trip | event | seen | lapsed`, `seq`
  goes up per signer, and `sealed_sha256` = hex(H(the sealed text's ASCII)). The file `<id>.cbor` is
  dCBOR(`{obj, sig, by, sealed}`); `sealed` = `seal(audit_pub, "digest", dCBOR(plaintext))` to the newest effective
  audit key, and `plaintext` = `{v, kind, text, detail, answers: [{id, label, change: {chain, op, obj, body}}]}`.
  Every word is from the owner-language pack; each answer's `change` is exactly the change leaf content the app signs
  when the owner taps it (`calendar.classify` with `calendar` = hex(H(calendar id)); "Seen all" is `calendar.seen`
  over the exact `[event id, updated, event_sha]` list shown, where a deletion is `[event id, "", ""]`; a lapsed
  quote is `quote.mark` with `sha256: null`). `id` = the first 32 hex of `dhash(plaintext)`, so an unchanged question
  is not sealed again. `head.cbor` beside them is a signed head whose `ids` lists the questions current now.
  - **What "Seen all" signs is what it shows.** A `seen` question's plaintext also has `entries`, one per signed item,
    in the same order: `{item, kind, label, date, time, title}`.
    - `item` is the signed `[event id, updated, event_sha]`, whole.
    - `kind` is `new` (no version of it seen yet), `changed`, or `removed`, which is exactly an item `[event id, "", ""]`.
    - `label` is the pack's word for the kind. `date` ("Tue 12 Jan") and `time` ("08:00", or the pack's "all day") are in
      the owner's home zone; a removed event's are the ones he last saw.
    - `title` is one line of at most 200 characters, with line breaks, controls, hidden and direction-changing
      characters removed ("(no title)" if nothing is left), and null exactly for `removed`: the day signer keeps no
      titles.
    - All of these come from the pack, never the owner's wording.
    - `detail` repeats the entries as lines, for an app older than `entries`. No other kind of question has `entries`.
  - A `calendar` question's plaintext also has `name`, the calendar's name, cleaned as a title is (empty if nothing is
    left, and then the app says so and does not sign). Only `calendar` has it.
  - The day signer asks about at most 200 items at a time, by date, and nothing past them is in `items`; the rest is
    asked once these are signed. `text` (the question's) counts them all. An event with no readable date is neither
    shown nor signed, and counts on no day.
  - **The app** draws one row per entry, never `detail`, and signs only when all of this holds, and otherwise refuses (a
    missing `entries` included):
    - the change is `calendar.seen`, chain `changes`, obj `seen`, its body exactly `{items}`;
    - `items` and `entries` have the same length, at most 200, and each `entries[i].item` equals `items[i]`;
    - each `kind` is one of the three, `removed` exactly where `updated` and `event_sha` are both empty;
    - `label`, `date` and `time` are non-empty, and so is `title` unless the kind is `removed`, when it is null;
    - none of them has a line break, a control, or a hidden or direction-changing character.

    Both lists may be empty: the first "Seen all" of an empty calendar.
  `event_sha` = `dhash({start, end, all_day, status, transparency, self_response, organizer_self, event_type,
  calendar_id})` of the horizon record (`frontdesk/daysign.py`).
- **The day table's rules** (`frontdesk/daysign.py`): a segment is busy when the owner's own events cover at least
  half of it, or any event he did not organise overlaps it; a day is busy when two of its three segments are, and
  `travel` only where the trip is released to this person at `free_busy_travel_day` or finer. Rows run from today
  (home zone) to the calendar fetch's `until`, at most 366 days (today + 365). A flag statement's `flag` is true when the range
  touches a run of three or more fully busy days caused by hidden or unseen events, an unseen change, a trip withheld
  from this person, or while any calendar is unclassified.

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
  `about_other`, `other`, `owner_only`, `suspended`.
- **A suspended asker** (`asker.suspend` with `on: true`; one without a boolean `on` changes nothing, and a re-invite
  keeps a suspension) still asks: the ask is parsed and drafted, its devices stay confirmed. Only its answers wait: the
  card is held with `ready_reason: "suspended"` and no body, a decision is refused with `asker_suspended`, and no
  automatic answer goes. Lifting it (`on: false`) drafts that person's open asks again.
- **The flag.** A card whose told days have no flag statement yet has `flag: null` and `ready_reason: "checking"`;
  desk-core redrafts it as soon as the day signer writes the statement it asked for. At decision time the item's
  flag (like its rows and manifest) is read from the store again; if what it says (`flag`, `auto`, `from`, `to`)
  differs from the card's, or there is none, the decision answers `changed`. A decided link ask's text and card
  stay in `desk-open/` until the answer is delivered (desk-gate's receipt, `{type: "sent", ask}`, §12), the ask closes,
  or `ask_ttl` passes, whichever comes first (circles design §7.6). A refusal that comes later than the queued
  copy (desk-gate down at the slot) still puts the card back in front of the owner; one after even the question has
  gone closes the ask, and he is told. desk-core's own summary
  of automatic answers (who got what, and what fell back) is never kept in clear: each release run's part,
  dCBOR(`{v, k: "auto_summary", day, sent: [{ask, person, intent, body, preview}], fell_back: [{ask, person,
  reason}]}`), is sealed (§6, purpose `digest`) to the newest effective audit key, and kept for two days beside its
  counts. `preview` is the owner-language render of the same answer, the card's `body.preview` from the card the
  bind was signed from; a reader shows the body alone when a part has none (written before it existed).
- **Card words.** Risk lines and `ready_reason` are codes. The words for them, and for intents and precisions, are
  the app's (§15.2), from `vectors/words.json`.
- **Names** come from the verified `changes` records: `person.name`, `circle.name` and `contour.*`.
- **The assertion** is WebAuthn's own fields, base64url: `{cred, authenticatorData, clientDataJSON, signature,
  gate_nonce, ts}`. The app verifies it against the credential key in the `askers` chain.
- `card_sha256` is hex(H(dCBOR(card))).

**A decision** is §3's envelope with op `asks.decide` (a batch of cards) or `asks.decide1` (one card alone). Its
leaves:

- **page:** `{t: "decision.page", salt, ask, ask_sha256, body_sha256, to: {channel, asker, person},
  heads_approvers}`. Its `ask`, `ask_sha256`, `body_sha256` and `to` equal the sender leaf's (`page_leaf_mismatch`),
  whose `ask` is the outbound item's (`wrong_ask`); desk-core refuses the decision as `bad_leaf` first.
- **sender:** `{t: "decision.sender", salt, ask, ask_sha256, do: "send", kind: "template" | "owner" | "refusal",
  card_sha256, to, body_sha256, preview_sha256, page_leaf, body?, check?, widen?, parts?, second?}`.
  - `kind: "owner"` carries `body: {text}` and `check`: the verdict's hash, plus `second: true` when the owner
    confirmed a held verdict.
  - `parts` is the list of part numbers sent ("Send the parts I can answer"), and any Adjust as `[{n, precision?,
    range?}]`, which only narrows.
  - `widen` is the hash of a `policy.widen` change leaf in the same envelope (`asks.decide1` only). That widen is for
    the card's own person and names its ask as `from_ask`; a sender refuses a card whose envelope holds a widen it
    does not name, or one for another person or ask (`wrong_widen`). A `policy.widen` under `asks.decide1` with no
    `from_ask` is no Remember, and the fold skips it. The chain keeps change leaves only, so desk-export cannot see
    the card's person: the sender's check is where a mismatched Remember stops.
- `asks.undo`: `{ask}`, posted to desk-core and on the direct narrowing path.

**Hashes the leaves bind:**

- **Bodies.** `body_sha256` = `dhash({"text": T})` for every kind (template, owner and refusal), where `T` is the
  outgoing body exactly as sent. A sender refuses a body whose `T` is not already in canonical form (§11). Likewise,
  `preview_sha256` = `dhash({"text": P})` over the owner-language preview.
- **`check`** = `dhash(verdict.obj)`. The verdict travels beside the decision as `{obj, sig, by: "draft-check"}`. A
  verdict of class `held` also needs `second: true` in the sender leaf, under `asks.decide1` (the owner confirms a
  held text on that card alone; a sender refuses a `held` verdict under `asks.decide`). `failed` is never sent.
- **`ask_sha256`.** For a link asker it is §7's canonical ask. For a peer it is `dhash(frame)` over the inbound MLS
  ask frame, co-signature included: `{v, type: "ask", id, at, body: {text, owner_only, lang?, tz?}, cosig}`. The
  frame names which peer asked which ask, which the link canonical ask does not.
- **Recipients.** For a link asker, `to` = `{channel: "link", asker, person}`. For a peer, `to` = `{channel: "group",
  asker, person, members: [peer root fingerprints, sorted]}`. The page and sender leaves carry the same `to`, and
  every sender (desk-gate, fed-signer) refuses a decision whose two `to`s differ or whose `channel` is not its own.

**The sender's checks** (desk-gate now, fed-signer in phase 4) are in `frontdesk/sender.py`, with
`vectors/sender-checks.json` (§7.1 step 9). The outbound item from desk-core:

```
{ type: "answer", ask, decision: {C, env, page: {leaf, index, path}, sender: {leaf, index, path}, sig,
                                  substitute?: {leaf, index, path}},
  rows: [{obj, sig, by}], manifest: {obj, sig, by}, flag: {obj, sig, by} | null, parse: {obj, sig, by} | null,
  verdict: {obj, sig, by} | null, quotes: {"<n>": [quote row ids]}, slot_at }
```

- **The chains a sender compares.** `SenderState.chains` names the chains the sender verified itself, and desk-gate
  passes `GATE_CHAINS` = approvers, askers, release (it never mounts `changes`). Envelope heads and slice heads still
  name all four chains, which the signatures cover, but a sender looks up, orders and checks `heads.min` only on the
  chains it verified.
- **One card's decision** is op `asks.decide1`: its page leaf at index 0 and its sender leaf at 1, and the sender
  refuses a second decision under the same envelope, whichever goes first (its ledger keeps `C`; `not_alone`). A
  decision that brings a change leaf (a `policy.widen` of Remember, or `substitute`, the owner's `parse.substitute`
  when "No AI reads this") must be one card's: under `asks.decide` the sender refuses it (`change_in_batch`).
- **An owner-written body** (`kind: "owner"`), a `held` verdict's `second: true` and a `flagged: true` card are
  valid only under `asks.decide1` (`not_alone`, `held`, `flagged`).
- **Batches.** Every decision of a batch shares the envelope's nonce and counter. A sender sends each once, by its ask
  id, and refuses a nonce or counter it has seen under another envelope (`replay`). Its ledger keeps
  `nonces` and `ctrs` as `{c: hex C, at}`.
- **Recipients' devices.** When the gate knows which device credential sent the ask (`asks[ask].cred`), an
  `asker.revoke` of that `cred_sha256` stops every answer to it (`device_revoked`), approved or automatic.
- **Parts.** `n` is the part's index in the parse's `asks`. The sender leaf's `parts` (Adjust) is
  `[{n, precision?, range?, meeting?: "accept" | "suggest"}]`: only those parts are sent, each only narrower than the
  person's policy now and the parse's range. Ranges are clamped to the day manifest's `from` through `from` + 365, the
  day signer's horizon (one constant, `render.HORIZON_DAYS`). A `meeting_request` part answers with availability on
  the slot's day, `accept` ("That works"), or `suggest` (the slot's ISO week from tomorrow). `sender.resolve_parts` is the one resolution desk-core drafts with and senders recompute.
- **`quotes`** is desk-core's ranked choice per quote part; the body hash binds it, and every quote must be marked for
  this person.
- **Flags.** A body telling days needs a day-signer flag statement with `flag: false` over all of them, or the sender
  leaf's `flagged: true` under `asks.decide1` (the owner saw the flag line and signed that card alone).
- **The released-days budget** counts every distinct day a part tells and every day of each trip the body names (the
  whole trip, as its line shows it, even past the asked range), against
  `days_per_ask`, and against the channel's share of `days_per_month` over 30 days in the sender's own ledger.
- **Refusal codes** (never the body, the question or a name): `stopped`, `unknown_ask`, `no_envelope`, `wrong_op`,
  `unknown_head`, `key_not_valid`, `decision_expired`, `bad_signature`, `bad_leaf`, `page_leaf_mismatch`, `wrong_ask`,
  `replay`, `change_in_batch`, `wrong_channel`, `wrong_recipient`, `asker_revoked`, `no_owner_name`, `wrong_parse`,
  `bad_parse`, `no_parse`, `no_template`, `no_range`, `past`, `bad_adjust`, `widens_policy`, `widens_range`,
  `policy_intent`, `policy_contour`, `not_a_receiver`, `row_precision`, `wrong_row`, `wrong_signer`,
  `unknown_signer`, `bad_component_signature`, `signed_shape`, `stale`, `older_than_head`, `below_heads_min`,
  `left_out_row`, `outside_manifest`, `trip_not_confirmed`, `quote_not_marked`, `quote_hash`, `quote_not_sent`,
  `flagged`, `rerender_mismatch`, `preview_mismatch`, `not_canonical`, `canonical_<code>`, `no_body`,
  `body_hash_mismatch`, `verdict_mismatch`, `held`, `over_budget`, `render`, `malformed`, `not_alone`,
  `device_revoked`, `contour_changed`, `no_head` (no signed head of that signer seen yet), `wrong_manifest`,
  `wrong_widen`, `asker_suspended`, and for phase 3 `unconfirmed`, `first_ask`, `auto_intent`, `auto_off`, `today`,
  `auto_blocked`, `auto_bind`.
- `asker_suspended` is a hold, not a refusal of the decision: the asker is suspended (`asker.suspend`, `on: true`),
  which holds new answers and nothing else. desk-core keeps the decision and sends it again once the suspension is
  lifted. `asker_revoked` voids it, as every code does but the freshness ones (`older_than_head`, `stale`,
  `below_heads_min`, `no_head`, `unknown_head`), on which desk-core fetches the rows again. The sender checks the
  suspension last, for owner-signed and automatic answers alike, so a decision it holds fails no other check.
- On success the sender records the receipt (§9) in its ledger, and only then delivers.

**Automatic answers (phase 3)** are items no one signed per ask, checked by the sender (`sender._check`, its `_check_auto` part) with the same
vectors (`type: "auto"` cases):

```
{ type: "auto", ask, switches: [auto_switch.set record hash], rows, manifest, flag, parse, slot_at, approved, bind,
  cosig }
```

`approved` is the first-answer proof, `{C, env, sender: {leaf, index, path}, sig}`: an answer item's `decision`
without its page leaf. desk-core picks the newest owner-signed `asks.decide` or `asks.decide1` it holds whose sender
leaf has `do: "send"`, a kind other than `refusal`, and `to.person` equal to this answer's person, and that carries
no owner words in clear: a template send without an added sentence (an owner body never outlives its ask, §7.6). It
keeps that one beside the open asks (`desk-open/approved/<person>.json`, never backed up). With none, there is no
automatic answer: the ask stays a card, counted under `fell_back` as `no_approval`, and the card is not ready, its
`ready_reason` `no_approval` (the circles design §8.4; the line `reason.no_approval` says automatic answers to the
person start after one standard answer). Once a decision keeps a proof, the person's cards that read `no_approval`, and no
others, are drafted again. `approved` is not part of the bind.

The sender sends one only when all of these hold:

- every part's intent is a template intent (`availability`, `whereabouts`, `plans`, `meeting_request`; never a quote)
  and the person's circle has a verified `auto_switch.set` on for it, named in `switches`;
- each part is at the circle's own precision: no `policy.widen`, no Adjust, and the proxy-signed parse, never a
  substitute;
- the ask came from a confirmed device credential of that asker (`asks[ask].cred` in the gate's record, confirmed by
  `asker.confirm` on the askers chain), and the owner has approved an answer to this person (`approved`, below);
- no part tells today (every day is after the day manifest's `from`, which is today in the home zone), a verified
  flag statement with `flag: false` and `auto: true` covers every day it tells, the slices are fresh, and the budgets
  hold;
- the parse names the ask as the gate received it: its `asker`, `cred_sha256`, `ask_lang` and `ask_tz` equal the
  gate's record's asker, cred, `ask.lang` and `ask.tz`;
- `bind` and `cosig` hold: `bind` = `{obj, sig, by: "desk-core"}` and `cosig` = `{sig, by: "day-signer"}`, both
  verifying with kind `bind` under the two components' keys from the approver chain, over one `obj` of exactly
  `v, k, ask, ask_sha256, to, body_sha256, at` with `v: 1` and `k: "auto"`; `obj.ask` is the item's ask,
  `obj.ask_sha256` its hash, `obj.to` = `{channel, asker, person}` of the gate's record, `obj.body_sha256` =
  dhash(`{text}`) of the sender's own rendering, and `received_at ≤ obj.at ≤ slot_at`.

A parse field or a bind that fails is `auto_bind`; a missing or failing `approved` is `first_ask`, never `auto_bind`.

**`approved`, the first-answer proof** (the circles design §8.4). An automatic answer goes only to a person the owner
has already answered himself. The proof is one sender leaf of a decision he signed, `approved` = `{C, env, sender:
{leaf, index, path}, sig}`: `item.decision` without its page leaf. desk-core attaches the newest one it holds for the
person, the same object in the item it writes to `check-in/auto/` and the one it hands desk-gate; it is not part of the
bind `obj`. Every checker (the senders and the day signer) requires, refusing with `first_ask`:

- `env` well formed, `C` = `commitment(env)` and `env.op` `asks.decide` or `asks.decide1` (one card or a batch);
- `env.key` valid at `env.heads.approvers` and still valid at the checker's own current approvers head: a key revoked
  at any time since, also after it signed, mints no proof;
- the leaf in the envelope's Merkle root at `index` with `path`, under `sig` by `env.key`;
- the leaf a `decision.sender` with `do: "send"`, `kind` `template` or `owner` (never `refusal`), and `to.person` the
  answer's person.

It has no age limit: an answer the owner approved once counts for good.

**The day signer's co-signature.** The day signer reads `check-in/auto/<ask>.json` = `{item, bind}`, written by
desk-core, and signs `days/auto/<ask>.json` = `{obj, sig, by: "day-signer"}`, kind `bind`, only when every one of
these holds (`sender.cosign_check`); on any refusal it writes nothing. Of `check-in/` it mounts only `check-in/auto/`
and `check-in/flags/`, both read-only:

- no Stop all holds (`stopped`): the owner's brake holds on the last signer too, whatever desk-core and the gate do;
- `bind` verifies under desk-core's key with kind `bind`, its `obj` has exactly the fields above with `v: 1` and
  `k: "auto"`, and `obj.ask` is the file's name and `item.ask`;
- the parse verifies under desk-llm-proxy's key, for `obj.ask_sha256`, naming `obj.to.asker`; on the day signer's own
  fold of the askers chain that asker is not revoked, `obj.to` is `{channel, asker, person}` of it, and
  the parse's `cred_sha256` is one of its confirmed devices. It never holds the ask or the asker's text: it renders
  with the parse's `ask_lang` and `ask_tz`;
- `approved`, as above, for that person;
- every rule of an automatic answer above (switches, precision, today, the flag, freshness, the budgets), from rows,
  manifest and flag signed by itself and fresh against its own current head, never desk-core's copies trusted;
- dhash(`{text}`) of its own rendering is `obj.body_sha256`;
- `obj.at ≤ slot_at`, `obj.at` no later than its own clock plus 5 minutes, and `slot_at` within a day of its own
  clock. It cannot check `received_at`, which only the gate holds;
- last, the asker is not suspended (`asker_suspended`), so every code that voids comes first.

Its ledger, `DATA_DIR/circles/day-signer/auto-ledger.json` (with `versions.json`, backed up with the rest of
`day-signer/`), keeps what it co-signed: per ask the bind's hash, and per person the released days, so the budgets
hold for automatic answers even against a gate that lies about its own ledger. A second read of the same ask with the
same `obj` writes the same co-signature again and counts nothing twice; another `obj` for an ask already co-signed is
`replay`. Written again (its file gone, within a day of `slot_at`), the co-signature passes every check above again,
against the ledger without that ask's own days: only the replay of its own ask is relaxed. It removes
`days/auto/<ask>.json` a day after `slot_at`, and forgets the bind's hash 31 days after it (the ask stays in the
replay set). Only the service (`daysign.py --serve`) co-signs, and every pass that reads or writes the ledger or
`days/` holds `day-signer/.lock`.

**The bind and its co-signature.** desk-core queues an automatic answer only once the day signer has co-signed what
it is about to send:

```
bind = { v: 1, k: "auto", ask, ask_sha256, to: { channel: "link", asker, person }, body_sha256, at }
```

- `body_sha256` = dhash(`{text}`) over the body the asker reads (in the asker's language, never the owner's preview),
  and `at` is when desk-core signed. desk-core signs `bind` with kind `bind`, never `card`, and only when the
  proxy-signed parse names this asker (`parse.asker == to.asker`) and this ask (`parse.ask_sha256 == ask_sha256`),
  the body it renders again is the card's, and `received_at ≤ at ≤ slot_at`. Otherwise the ask falls back to a card.
- desk-core writes `check-in/auto/<ask>.json` = `{item, bind: {obj, sig, by: "desk-core"}}` (mode 0600) and keeps
  the decision in state `cosign`. The day signer, having run its own checks, signs the same `obj` with kind `bind`
  and writes `days/auto/<ask>.json` = `{obj, sig, by: "day-signer"}`.
- desk-core takes the co-signature only when its `obj` is byte for byte its own bind and the signature verifies under
  the day signer's key; it then queues the item with `bind` = desk-core's `{obj, sig, by}` and `cosig` =
  `{sig, by: "day-signer"}`. With no co-signature 30 minutes after `slot_at`, the answer falls back: the ask is open
  again with a fresh card, and the day's summary counts it under `fell_back` with the reason `no_cosign`.

The sender's ledger keeps each automatic answer, `{ask, person, intents, days, at}`. `sender.publish_summary` writes
the day's summary to `digest/summary/<from>.cbor` as dCBOR(`{obj, sig, by, sealed}`), signed by the sender with kind
`digest`: `obj` = `{v, k: "summary", from, to, count, sealed_sha256}` and `sealed` = `seal(audit_pub, "digest",
dCBOR({v, k: "summary", from, to, sent: [{ask, person, intents, released_days}]}))`. Who got what stays sealed to the
approver devices.

The asker page receives `{C, key, op, heads_approvers, leaf: page leaf, index, path, sig, body}`, plus the approver
chain from `GET /v1/approvers`.

## 11. Bodies: the canonical form and the templates

- **The canonical form** (§8.2) is `frontdesk/canonical.py`, `canonical(text, langs)`, with `vectors/canonical.json`
  (passes, and refusals with their code and character). In order:
  1. refuse lone surrogates and code points unassigned in Unicode 14.0, the pinned data in
     `frontdesk/unicode/ucd-14.0.0.json` (made by `frontdesk/make_unicode.py` from Unicode's own files, pinned by
     SHA-256). 14.0 is what the oldest supported Python carries, so NFC is the same on every runtime;
  2. NFC;
  3. a run of White_Space becomes one space, one line break if it holds one, a blank line if it holds two or more;
     lines and the whole are trimmed;
  4. outside standard emoji sequences (Unicode's emoji-sequences, emoji-zwj-sequences and emoji-variation-sequences,
     matched longest first), refuse controls (`control`), bidi controls (`bidi`), tag characters (`tag`), other
     format characters (`format`), private use (`private_use`), variation selectors (`variation_selector`), other
     default-ignorable code points (`default_ignorable`), and regional indicators that are not a flag
     (`emoji_sequence`);
  5. allow a character whose Script_Extensions meet the allowed scripts (Latin, plus each language pack's `scripts`
     for the owner's and the asker's languages), or which is Common or Inherited and not a letter (`script`);
  6. per word (a run of letters, marks and digits): the UTS #39 resolved script set over augmented
     Script_Extensions is not empty (`mixed_script`); digits of one numbering system (`mixed_digits`); at most four
     combining marks on a letter, none twice, counting the marks a composed letter carries in its NFD (`marks`);
  7. refuse URLs (`url`), looked for in the text with each character folded by NFKC (and U+3002, U+FF61, U+FE12 as
     "."), so look-alike dots, colons and slashes count; the code names the character as written: a scheme and `//`,
     `www.`, a dot between a letter or digit and two letters, a dotted IPv4 address, `mailto:`, `javascript:` and
     `vbscript:` anywhere, and a scheme at a word's start that forms a link. Its part is the run of non-spaces
     after the colon, less the sentence punctuation it ends with (`.,;:!?)]}>'"»”’…`); it forms a link when that
     part is not empty and either the scheme is one apps open as it stands (`opens` in
     `frontdesk/unicode/uri-schemes.json`: `tel`, `sms`, `callto`, `facetime`, `skype`, `geo`, `tg`, `bitcoin`, …,
     with `opens_source` saying where they come from) or it is in that file's `schemes` (IANA's registry, pinned by
     `frontdesk/make_uri_schemes.py`, plus `javascript`, `vbscript` and `tg`) and the
     part holds one of `/ @ + % = ? # & ~ \` (`file:/…`, `data:text/…`, `news:a@b`). So `tel:+1…`, `geo:0,0` and
     `tg:x` are refused, and "Tel: 555 0100", "Info:soon", "Session:2 is fine", "meet at:10" and "Info:)" are prose;
  8. refuse an empty text (`empty`) and one over 2,000 code points (`too_long`).
- **Templates** live in `frontdesk/lang/<lang>.json`: `scripts`, `months`, `weekdays`, and the templates `t`, whose
  `{placeholders}` the code fills. The owner's wording is in `wording.set` records in `release`; an override naming a
  placeholder the code does not supply for that key is ignored, everywhere alike.
- **Rendering** is `frontdesk/render.py`, `render(parts, rows, lang, wording, owner_name, asker_tz, owner_lang,
  person)`, which returns the body (in `lang`: the asker's language when a pack has it, else the owner's) and the
  owner-language preview, from the resolved parts and the rows' objects. Also `render_refusal` (the polite no),
  `render_holding` (the holding reply) and `with_sentence` ("Add a sentence": the template body, a blank line, the
  owner's canonical sentence, which needs its own verdict). Its vectors are `vectors/render.json`, byte for byte.
- Every body that leaves is in canonical form, template bodies included.

## 12. Services and their APIs

Bearers are files: `DATA_DIR/circles/keys/<client>-<server>/bearer`, made by `scripts/stack-init.py`.

- **desk-gate (public).** On the asker host, under `/v1/` (§14.2):
  - `POST /v1/webauthn/register/options`, `POST /v1/webauthn/register`, `POST /v1/webauthn/login/options`,
    `POST /v1/webauthn/login`;
  - `POST /v1/asks/options` returns `{gate_nonce, ts}` for the next ask's challenge;
  - `POST /v1/asks`, `GET /v1/asks`, `GET /v1/approvers?head=`, `GET /v1/nonce`, `POST /v1/push`, `POST /v1/narrow`.
- **desk-core ← desk-gate** on `desk-core`:
  - `POST /v1/inbound {type: "ask", ask_id, asker, ask, assertion, received_at}`;
  - `POST /v1/inbound {type: "register", asker, cred, cred_pub}`;
  - `POST /v1/inbound {type: "refused", ask, code}` when the senders' check refused a queued item. On a
    freshness code (`older_than_head`, `stale`, `below_heads_min`, `no_head`, `unknown_head`) desk-core fetches the
    rows, manifest and flag again and queues the same owner-signed decision (or automatic answer) at a new cursor,
    with no new signature, while the body still renders to the signed `body_sha256` and `preview_sha256` (for an
    automatic answer: the same switches and body, `flag.auto: true`), at most three times per ask, each logged. Any
    other code, or a body that would differ, voids the decision: the ask is open again with a fresh card and the
    owner gets the event `changed`. The code `asker_suspended` is a hold, not a void: desk-core keeps the decision
    (state `suspended`) and queues the same item again once the owner lifts the suspension, while its copy is kept.
    It answers `{ok, state: "reissued" | "held" | "changed" | "unknown"}`;
  - `POST /v1/inbound {type: "sent", ask}` once desk-gate has delivered an answer: desk-core drops its question, card
    and queued copy at once. It answers `{ok, state: "sent" | "unknown"}`;
  - `POST /v1/inbound {type: "cred_count", cred_sha256}`, exactly those two fields, once a passkey's sign-in was
    refused because its signature count did not go up (desk-gate sends at most one per passkey per day): the passkey
    may have been copied. desk-core flags that device with the time it heard it (`copied_at` on `GET /askers`) until
    the device is revoked or its asker invited again. It answers `{ok: true}`, also for a hash it does not know, which
    changes nothing; another field or a malformed hash is `400 bad_cred_count`;
  - `GET /v1/outbound?after=<cursor>` is a long poll of the items of §10, `close`, `nonce` and `narrow`. desk-gate
    stores the cursor only once it has handled the items up to it, so `after` acknowledges them: desk-core then
    deletes their clear text, except an answer that a stale refusal could still re-queue (until its slot has passed
    by 15 minutes). No item's clear text is kept longer than two days, acknowledged or not.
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

## 13. Owner texts, bodies and invite links (added with desk-core)

- **`body_sha256`** and `preview_sha256` are §10's `dhash({"text": T})` over the canonical text.
- **Text leaves.** An envelope whose only leaf is `{t: "text", salt, sha256}` signs one text without making a record:
  - op `preview`: `sha256` is the `ask_sha256` (§7) of the canonical ask `{text, owner_only: false, lang, tz}` the
    owner typed for "What would Dana get for…?". desk-llm-proxy accepts it in place of an asker assertion; nothing
    else accepts op `preview`.
  - op `draft.check`: `sha256` is the `body_sha256` (§10) of an owner-written body in canonical form. draft-check accepts only texts signed
    this way (`check-in/<ask>.json`: `{signed: {env, leaves, sig}, text, lang, owner_lang, asker_lang}`).
- **The invite link** is `https://<asker host>/#i=<asker id>&t=<token>&f=<fingerprint>`: the 128-bit invite token
  (base64url), and the genesis fingerprint (hex). `asker.invite` binds only `token_sha256` = hex(H(token bytes)), so
  no server ever holds the token.
- **The enrolment QR** is the text `suslik-genesis:v1:<secret as typed_code>:<components hash>`, where the
  components hash is hex(H(dCBOR({name: pub}))) over every component the login published. On the typed path the app
  checks the components the server shows against `mac` = base64url(HMAC-SHA256(secret, `"suslik-components-v1"` ‖
  dCBOR(components))).
- **The ops' bodies** of every chain, and which owner route takes each, are listed in suslik/docs/API.md, "Circles:
  asks, approval, circles, askers", section "Ops".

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
