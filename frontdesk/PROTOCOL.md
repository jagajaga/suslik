# The front desk's wire format

The bytes every signer and verifier of circles agree on: the owner's apps (Kotlin; Swift in SuslikUI), the asker page
(JS), the gateway (JS), the front desk (Python, `frontdesk/`), federation and fed-signer (Rust), and the keyring. The
design is the circles design (jagajaga/suslik#94) (§8.2 keys, logs, cards and decisions). The reference code is
`frontdesk/proto.py` (encodings, signatures, the Merkle tree, sealing) and `frontdesk/chains.py` (the genesis, the
chains, marks). Each implementation checks itself against `frontdesk/vectors/*.json`, which
`frontdesk/make_vectors.py` writes; `tests/test_frontdesk_proto.py` keeps the three in step. `vectors/writes.json`
lists every route that takes the owner's envelope, with its ops, their objects and their order;
`frontdesk/make_writes.py` generates it from the handlers. All values are invented.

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
    is the number of earlier records with the same `(chain, obj)`, counting those the envelope's own earlier leaves
    make; a stale one is refused, and with it the envelope. desk-core takes no second change of one object in an
    envelope of the `approvers` chain, nor beside a decision.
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

**The genesis bundle**: `{v, approvers: [{key, pub, kind, agree_sha256?}], audit_pub, recovery_pub, components: {name: pub},
blob_sha256, ts, salt, hmac}`.

- `approvers` holds exactly one `kind: "recovery"` key and at least one `"hardware"` key. A hardware entry is exactly
  `{key, pub, kind, agree_sha256}` and the recovery entry exactly `{key, pub, kind}`. `agree_sha256` names the device's
  key-agreement key (§14); no two entries name the same one. A bundle where a device has none is refused.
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
| `approver.add` | `{key, pub, kind: "hardware", agree_sha256, wraps_sha256}` | signed by a valid approver; one the recovery key adds is provisional for 72 h |
| `approver.revoke` | `{key, audit_pub, wraps_sha256}` | sets a new audit key (§14); any approver, except that the recovery approver is replaced only by rotation; the recovery key's revocation of a device enrolled > 72 h ago waits 72 h |
| `component.add` | `{name, pub}` | must equal what the component published in `pub/<name>/key.pub` |
| `recovery.rotate` | `{new: {key, pub}, recovery_pub, audit_pub, wraps_sha256, blob_sha256}` | signed by the old recovery key; takes effect, with its new audit key, 24 h after `env.ts` unless cancelled |
| `recovery.cancel` | of a rotation `{seq, audit_pub, wraps_sha256}`, of a revocation `{seq, wraps_sha256}` | cancels a pending rotation (a hardware approver, never the recovery key) and sets a new audit key (§14), or a pending revocation (a device enrolled > 72 h ago, never its target); `seq` is an integer, never a bool |

Each body has exactly the fields above. `agree_sha256`, `wraps_sha256` and `blob_sha256` are 64 lowercase hex digits.
An `agree_sha256` names no key-agreement key another approver of the chain ever had, and an `audit_pub` is no audit key
the chain ever had. A record that breaks one of these does not verify. What `agree_sha256` and `wraps_sha256` name is
not in the chain (§14): a reader that is not the owner's device checks only their shape.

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
- `recovery.cancel {seq, wraps_sha256}` of that revocation is signed by another hardware approver enrolled more than 72 h ago. A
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
- **The asker page has no times at all**: it gets the committed forms (§2), so it counts a waiting revocation or
  rotation at once, as a hold that `recovery.cancel` ends. The key counts again from the cancel on; what it signed on
  an approvers head within the hold stays refused. While a rotation waits, or once it took effect (the page cannot
  tell which), a record by the old recovery key only narrows: a device it adds is held until the rotation is
  cancelled, and a component key it sets is dropped. The steps of `vectors/approvers-fold.json` where the page must
  therefore differ are listed in `tests/asker-page/chain.test.mjs`.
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

**The audit key in force** (`State.effective_audit_pub(now)`) is the one set by the newest record, by `seq`, that has
taken effect: the genesis; an `approver.revoke` from its record on, also one that waits 72 hours and one cancelled
later; a rotation's `recovery.cancel` from its record on; a `recovery.rotate` once its day has passed. So when a
device is revoked while a rotation is pending, the revocation's key stays in force after the rotation takes effect:
the revoked device was given the rotation's. Everything sealed to the owner's devices is sealed to this key: the audit
log, digest questions and the daily summaries.

`State.effective_recovery_pub(now)` is the newest recovery public key whose rotation has taken effect, never one
still pending. The keyring escrows its master key to it, and fed-signer re-encrypts the root key to it.

**Ops of the other chains.** These are reserved names; each owner's reader enforces their bodies.

- `askers`: `asker.invite`, `asker.pending`, `asker.nonce`, `asker.confirm`, `asker.revoke`, `asker.suspend`,
  `asker.peer`, `root.pin` (ids and keys only).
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
  - How desk-gate folds them (`gate.fold`), failing closed: an `asker.revoke` without `cred_sha256` cuts off the
    whole asker and every device the chain has named for it; a later `asker.invite` of that asker lets her ask again
    with new devices only. A device named while she is revoked, and one desk-gate registered before the revoke's
    signed time, stay cut off. `asker.confirm` confirms a device only after an `asker.nonce` for it and that asker.
    `asker.suspend` holds the asker (§7.2) without revoking her, and an invite does not lift it. Only an asker's
    newest `asker.invite` token opens anything: a re-invite replaces every earlier link of hers, used or not, and an
    `asker.peer` leaves her none, as every reader keeps one token per asker (`vectors/askers-fold.json`). A
    whole-asker revoke keeps her link shut until a re-invite replaces it.
- `release`:
  - `policy.set` (its optional `registry`: saved in the registry's form; only such a circle gets a confirmed trip of
    no contour), `policy.set2` (the same circle's levels themselves: `{circle, kinds, parts, registry}`, and
    `blocked: true` for a circle that blocks; read below),
    `policy.widen`, `circle.members` (ids only);
  - `wording.set`, `budgets.set`, `owner.name`;
  - `statement.mark`, `quote.mark`, `trip.confirm` (hashes, contours, receivers: `"by_part"` names every circle whose
    policy ticks all of the mark's contours, as it ticks them now);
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
  - **A fresh set-up needs no `heads.accept`** (`chains.check_marks`). A reader that finds its marks missing notes it in
    `marks/<reader>/restored.json`: `{at, genesis, first}`, with the ms of that look, the genesis fingerprint, and
    whether it had never written any mark. It removes the file once every mark is written; one about another genesis
    counts as none. With `first` true and `0 <= at - ts <= 3,600,000`, `ts` being the genesis' own, it takes the chains
    and writes its marks. Otherwise it waits for a `heads.accept` signed after `at`.
    - A look before `ts` (the device that signed is a little fast) is no look yet: nothing is written, and the reader
      looks again by itself when its clock reaches `ts`. desk-core and the host's login take a genesis dated at most 2
      minutes ahead of their clock.
    - **Its limit:** within that hour a reader cannot tell a fresh set-up from a folder whose marks were all deleted. Who
      can delete them in the first hour can also show it shortened logs.
- `changes`: everything else, names included: `person.name`, `circle.name`, `contour.name`, `floor.set`, `label.set`,
  `statement.text`, `settings.set`, and `peer.*` unless it narrows release.

**How readers fold the release chain** (`sender.release_state`; the bodies of every op are in suslik/docs/API.md,
"Circles: asks, approval, circles, askers", section "Ops"):

- The newest record of an `obj` replaces the one before. A body not of the documented shape is skipped, which only
  ever releases less.
- `policy.set`'s `intents` map each intent to a precision: `availability`, `plans` and `meeting_request` on `none`,
  `free_busy_day`, `free_busy_travel_day`, `segments`; `whereabouts` on `none`, `country`, `city`; the quote intents
  on `none`, `quotable`. A missing intent is `none`. A contour not in the newest `contours.set`, deleted or
  `never_out` is never allowed.
- `policy.set2` and `policy.set` share the obj `policy:<circle>`: the newest of either is the circle's policy. A
  `policy.set2` signs the levels the owner ticked: `kinds` maps each kind of frontdesk/circle_parts.json to a level
  number or `ask`/`never`, `parts` each part that is on (a contour id) to its level, `registry` the table's version (an
  int, never a bool). Every reader derives its `intents` and `contours` with `ticks.derive` against the newest
  `contours.set` at the end of the fold (so a later `contours.set` applies to it): each level capped to what the
  table enforces, each part by its contour's `kind` (a part whose kind changed since keeps at most the new kind's
  finest level), a part deleted or `never_out` dropped. A body of any other shape (a level that is not a number or
  `ask`/`off`/`never`, a map or a list included; an unknown kind, level or part) releases nothing and fails no
  reader; it never falls back to an older record of the circle. desk-core refuses such a body before it is
  appended (422 `bad_policy`, `ticks.readable`). The one optional key is the Blocked marker, `blocked`: exactly
  `true`, with every kind `ask`, `off` or `never` and `parts` `{}` (anything ticked beside it is no body: 422
  `bad_policy`, and a reader releases nothing for it). Every other circle's body has no `blocked` key at all, never
  `blocked: false`. `contours.set` entries carry an optional `kind` (`work`, `interests`,
  `personal_life`, or `null`). Only a circle signed with `policy.set2` gets part rows (below): its part levels say how
  detailed a fact (`facts`, the table's tier 1 to `fact_tiers`) may be; a circle signed with `policy.set` gets only
  the facts the owner marked.
- `circle.members` is the whole list, exactly `{circle, people}` with `circle` the one its obj `members:<circle>`
  names and `people` a list of person ids, each once (`ticks.members_of`). A body of any other shape empties the
  circle: it never falls back to the list signed before; desk-core refuses one before it is appended (422
  `bad_members`).
- **Circles are independent sets.** A person is in every circle whose newest list names them, and gets the union of
  what each circle allows, never more: `policy_for` gives each circle's policy (`each`, with the person's widenings)
  and their union. Whatever has none of his parts is read from the union: each intent at the finest precision any of
  their circles allows (an answer's part is one intent), so the day rows' availability and country; clock hours
  (`times`, `local`) only where ONE circle tells both the segments and the city (`sender.hours_allowed`). Whatever
  has his parts is checked against one circle at a time and goes when ONE circle allows all of it alone
  (`sender.any_circle`): a trip (whereabouts, every part of it, the registry's form for a trip of no part, the
  receivers, the lead time), a found trip, a quote (a quote intent, every contour of the mark, the receivers) and a
  part row (every part at its tier). So a part never reaches someone through a circle that has it off because another
  circle of theirs tells something else: in a circle that tells where he is and has job A off, and one that has job A
  on and tells nothing of where he is, a trip of job A goes to nobody. When no circle lets it go, the refusal is
  the first (by id) of a circle that shares the thing and refuses it for something else, before `policy_intent`,
  `policy_contour` and `policy_part` (that circle does not share it at all); a trip's parts are checked before
  where he is, so a circle that has a part of it off says `policy_contour`. The drafter's list of what is not shared
  reads the circles the same way (`draft_schema.not_ticked`; travel is shared where one circle tells where he is).
  An automatic answer goes through one circle, the first (by id) with a switch on for every intent and named by the
  item, at that circle's own policy alone (`sender.auto_policy`, through `sender._auto_policy`): every row of it is
  checked against that circle, and desk-core runs the same `sender.auto_draft` before it binds one, so an answer
  whose rows tell more (another circle's country, clock hours) stays a card at once, rather than be handed on for a
  co-signature that will not come. Its draft is written from that same circle's own policy (`sender.draft_policy`):
  desk-core hands the proxy its own signed reading of the ask (`parse`, §12), both pick the circle by `auto_circle`
  over its intents, and both read the rows and the parts not shared (the context hash) under that circle alone, as the
  senders check it, so an answer for someone in two circles is not refused for the other circle's parts.
  Budgets: each the largest of the person's circles', then the person's own; an automatic answer takes its own
  circle's budgets alone, then the person's own (`ReleaseState.budget(person, circle)`). A person in no circle gets
  nothing.
- **A list that blocks** (`sender.ReleaseState.blocked_by`, `ticks.blocks`, the one check every reader runs): a
  circle whose newest policy record is a `policy.set2` carrying the signed marker `blocked` (as the registry's
  Blocked circle signs it), or an old-form `policy.set` that turns nothing on (no intent above `none` and no
  contour), is a block list. A `policy.set2` decides by the marker alone: one with no `blocked` key never blocks, even
  when every kind and part is `ask`, `off` or `never`. Such a circle simply shares nothing, and its people get what
  their other circles allow, so a new or emptied circle cuts nobody off. A `blocked` key of any value blocks (desk-core
  takes only `true`; fail closed). The old form has no marker: one that shares nothing keeps blocking until the owner
  saves that circle again, and desk-core reads it back as `form: "old"` (`ticks.form_of`) with `blocked: true` and
  nothing ticked (`ticks.ticks_of`), so the app asks him whether it blocks (he signs `policy.set2` with
  `blocked: true`) or simply shares nothing (with no `blocked`), and a choice signed back as it reads keeps the block.
  A `policy.set` never carries `blocked`: desk-core refuses one that does (422 `bad_policy`), and one signed anyway
  blocks, whatever else it turns on (fail closed). The marker is signed, so a server can neither add nor remove it.
  Before deploying the marker, `scripts/circles-blocked-audit.py` lists (read-only, counts and circle ids only) every
  circle whose newest policy record is a `policy.set2` that shares nothing with no marker: it blocked before, not
  since.
  Anyone on it gets nothing from any circle, however many others they are in: `policy_for` gives them
  nothing (no widening counts either) and `auto_circle` no circle, in the senders, the day signer (no rows) and
  desk-core alike; only the polite no goes. What he signed decides, never what it releases today, so a circle
  whose parts were deleted since is no block. desk-core lists such a person under `several` with `blocked`, under
  each circle's `blocked` and in the people list's `blocked` (the lists that block them), and refuses them in an
  accepted proposal (409 `blocked_member`). No question of theirs reaches a model (no parse, no draft, the card's
  `ready_reason` is `blocked` and its suggestion `failed` with `why: "blocked"`), and none is urgent.
- A `policy.widen` signed before the person's newest join into a circle they are in now is void, as is one naming a
  contour whose version changed, or that was deleted, merged or split, after it was signed. `once` widenings count
  only for `from_ask`.
- Receivers of a mark count a circle only for members who joined it before the mark was signed: adding a member is a
  widening until the owner confirms the mark again. `"by_part"` and a circle among the receivers count only through
  the circle that allows the mark's parts. A trip is released to a person one of whose circles allows all its
  contours and a whereabouts precision that is not `none`.
- A `statement.mark`, `quote.mark` or `trip.confirm` holds only while none of its contours changed version (a merge,
  split or new description bumps it) or was deleted after it was signed (`marks_hold`; §5.5 of the circles design).
- A change record signed in an `asks.decide` (batch) envelope never counts, wherever it sits; every reader skips
  it. One signed in an `asks.decide1` envelope counts like any change record.
- `budgets.set`'s scope is its `obj`: `budgets:default`, then `budgets:<circle>`, then `budgets:<person>`, over the
  defaults. Senders use `days_ask`, `days_month` and `gate_share`.
- A `stop.all` holds until a `lift.stop` names its hash; `heads.min` raises the oldest heads a sender accepts, per
  chain, and never lowers them. On the direct path desk-gate holds an answer to it by its slices (§12).
- An `asks.undo` takes back every decision for its ask that did not see it. A decision may leave only if its signed
  `env.heads.release` is at or after the ask's newest `asks.undo` in `release` (`chains.decided_after_undo`): the order
  is the chain's, never the clocks'. So the decision taken back stays taken back, and the owner can decide the ask
  again. An automatic answer, which no one signs per ask, never leaves after an undo. Senders refuse with `undone`;
  desk-core refuses such a decision when it is posted, with 409 `heads`.

## 5. Component signatures

```
msg = "suslik-<component>-<kind>-v1" ‖ H(dCBOR(obj))        sig = raw r‖s
```

Kinds include `card` and `bind` (desk-core; the day signer co-signs a `bind`), `slice`, `manifest`, `flags` and `head` (desk-export and the day signer), `verdict`
(by `draft-check`'s key, now only desk-core's compatibility `proceed`, §13), `parse` (desk-llm-proxy), `mark` (every reader), and `digest`. Vectors: `vectors/component.json`.

## 6. Sealing

- **The suite.** HPKE (RFC 9180) in base mode: KEM X-Wing (MLKEM768-X25519, id 0x647a), HKDF-SHA256, AES-256-GCM.
  `info` is `"suslik-seal-<purpose>-v1"` and `aad` is empty. The sealed value is base64url(enc ‖ ciphertext).
- **Private keys** are 32-byte seeds. SHAKE256(seed, 96) gives `[0:64]` as ML-KEM-768's d‖z and `[64:96]` as the
  X25519 key. A public key is mlkem_pk (1184 bytes) ‖ x25519_pk (32 bytes).
- **Purposes:** `audit`, `device`, `digest`, `verdict`, `revocation`, `history`, `keyring`, `root`. The keyring escrows its
  32-byte master key as `seal(effective_recovery_pub, "keyring", master)` (§4). When a `recovery.rotate` takes effect
  and changes `effective_recovery_pub`, the keyring re-locks every stored key (keyring/krstore.py `relock`): a new
  32-byte master key, every KEK in `keyring.db` sealed again under it and a new generation of every contour's KEK, in
  one transaction, with the new master key's escrow to the new recovery key written beside the old one before it
  commits; then `escrow.json`, and the old master key's escrows are removed. contour-seal's next pass re-wraps every
  envelope to the new generations under new data keys, and the keyring retires the old generations once the sealed
  store's status, written after the re-lock, no longer uses them. An old backup opened with the old recovery code then
  opens nothing the sealed store holds now; a pending or cancelled rotation changes nothing. fed-signer escrows its root key the
  same way as `seal(effective_recovery_pub, "root", root)`, kept in `DATA_DIR/federation/root-sealed` as
  `{v, fp, root, recovery_sha256, sealed, revocation, at}` and backed up. `revocation` is its pre-signed revocation
  notice (`{kind: "revoked", signed: {v, kind, root, fp, ts}, sig}`, the circles design, §10) as
  `seal(effective_recovery_pub, "revocation", notice)`, so the owner can revoke the root with the recovery code alone.
- **The recovery code and its keys.** The recovery code is 128 random bits, typed as 26 base32 characters (§4). The
  app keeps the recovery blob on the server as `{v, salt, nonce, ct}`: `anchor/recovery-blob.cbor`, written with the
  genesis and not changed by a rotation, and for each `recovery.rotate` a new one, `desk/recovery/<blob_sha256>.cbor`.
  desk-core serves the blob in force: the newest rotation's once it has taken effect (§4), else the genesis's. It throws
  a cancelled rotation's blob away, and keeps the blob of every code that took effect: a code works only with its own
  blob's salt, and the escrow in an older backup is sealed to the key from before the last rotation.
  - **Derivation.** `out = Argon2id(password = the 16 code bytes, salt = blob.salt (16 bytes), t = 3,
    m = 262144 KiB, p = 1, length = 64)`.
  - **The two keys.** `out[0:32]` is the recovery X-Wing seed; its public key is `recovery_pub`. `out[32:64]` is the
    blob key.
  - **The ciphertext.** `ct` = AES-256-GCM(blob key, nonce (12 bytes), dCBOR({recovery_approver: hex P-256 scalar,
    audit_seeds: [hex], pins: {fingerprint}}), aad = "suslik-recovery-blob-v1").
  - **Restoring.** Anything that must restore from the code (the app, or the host with `--new-recovery-code`) reads
    the blob's salt, derives `out`, and so holds the recovery seed. The host tries each blob, and takes the one whose
    public key the escrow names (`rp` in the keyring's `escrow.json`: the first 32 hex of SHA-256 of the key's text).
- Vectors: `vectors/seal.json`, a seed and a sealed text that every implementation must open.

## 7. Askers

- **The canonical ask** is `{text, owner_only, lang, tz}`, with `text` in NFC. `ask_sha256` = hex(H(dCBOR(ask))).
- **The WebAuthn challenge** is H(gate_nonce (16 bytes) ‖ ts (8 bytes, big-endian ms) ‖ ask_sha256 (32 bytes)).
- **Passkeys** must be ES256. A credential's key hash is hex(H(SEC1)).
- **The sign count.** desk-gate keeps, next to each credential's key, the highest sign count it has sent in an
  assertion that verified (0 until its first). When either that count or the new one is non-zero, the new one must be
  strictly greater (WebAuthn L3 §6.1.1, §7.2), or the sign-in or the request fails as any other failure does. A passkey
  that has always sent 0, as synced passkeys do, passes every time. A refused count reaches desk-core as
  `{type: "cred_count", cred_sha256}` (§12), once per credential a day at most. desk-core keeps no count of its own: it
  never verifies a sign-in, and every assertion it gets with an ask is one desk-gate has already verified and counted.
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
| day row, trip row, flag statement, his-days statement, days head | `row`, `row`, `flags`, `hisdays`, `head` | `day-signer` | `days/` (the head also, byte for byte, in `days-head/`, the only part desk-gate mounts) |
| quote row, part row, manifest, release head | `row`, `manifest`, `head` | `desk-export` | `release/`, `release-head/` |
| parse | `parse` | `desk-llm-proxy` | (returned to desk-core) |
| draft | `draft` | `desk-llm-proxy` | (returned to desk-core; kept in `desk-open/<ask>.json`) |
| verdict (old apps only, §13) | `verdict` | `draft-check`'s key, held by `desk-core` | (returned by `GET /v1/asks/:id/check`) |
| card, audit head | `card`, `audit` | `desk-core` | `core/` |
| bind (phase 3) | `bind` | `desk-core` | `check-in/auto/<ask>.json` |
| bind co-signature (phase 3) | `bind` | `day-signer` | `days/auto/<ask>.json` |
| delivery receipt | `receipt` | `desk-gate` (later `fed-signer`) | `queue/` |
| reader mark | `mark` | every reader | `marks/<reader>/mark.cbor` |
| digest question | `digest` | `day-signer`, `desk-export` | `digest/horizon/`, `digest/export/` |
| daily summary (phase 3) | `digest` | `desk-gate` (later `fed-signer`) | `digest/summary/` |

**The objects**:

- **Day row**: `{v, k: "day", id: "d:<person>:<YYYY-MM-DD>", person, precision, date, state, segs, times, local,
  place, export_seq, heads, not_after}`.
  - `place` is `null` or `{country}`, the ISO 3166-1 alpha-2 code of his home zone by tzdata's `zone.tab` (never
    `zone1970.tab`, which gives one zone to several countries), an old zone name through its link
    (`proto.zone_country`). It is `null` where whereabouts is `none` for this person, on a day with a trip he told or
    one that is hidden, when no country has his zone, and when his country has more than one UTC offset on that date.
    It never names a city in this version. An answer names it in brackets after his date, by CLDR's name of the
    country (`territories.json`), only where the his-days statement says `name_place`.
  - `precision` is the person's availability precision.
  - `state` is `free | busy | travel`, with `travel` only at `free_busy_travel_day` or finer and only where this
    person may receive the trip. At `segments`, `state` is the day's coarsest state.
  - `segs` is `{morning, afternoon, evening}` at `segments`, otherwise `null`.
  - `times` is `{segment: [start_ms, end_ms]}` only when one circle of this person's tells both the segments and
    whereabouts at `city`
    (the asker's clock times reveal the owner's zone, which is finer than a country with several; a sender refuses a
    row with hours for anyone else, `row_precision`, and desk-core drafts from none), otherwise `null`; `local` is `{segment: ["HH:MM", "HH:MM"]}` in
    the owner's home zone, for the preview, with the same rule.
- **Trip row**: `{v, k: "trip", id: "t:<person>:<trip id>", person, precision, trip, from, to, country, city,
  record, sources, export_seq, heads, not_after}`.
  - `sources` is what a found trip's evidence came from: `["calendar"]`, `["notes"]` or `["calendar", "notes"]` (an
    event of his calendar, a fact of his memory; graph-tools/trip_detect.py says it, and the day signer takes a
    candidate only where "calendar" is there exactly when it cites an event). `[]` for a trip he confirmed: his own
    word. The apps name where Suslik found a trip from this field alone; no sender reads it.
  - `city` is non-null only at whereabouts `city`.
  - `record` is the hash of the owner's `trip.confirm` record, or `null` for a trip Suslik found itself.
  - A found trip (graph-tools/trip_detect.py writes `trips-found/candidates.json`; the owner is never asked "Is this a
    trip?") also carries `detected`, its id (`tf_` + 32 hex: the hash of its evidence, equal to `trip`), and
    `contours`, its own (no record of his binds them). The day signer signs one only while no `trip.confirm` of his
    names that id (edited, or deleted: "Not right?") or meets its days (the `from` and `to` a body names, which "Not
    right?" carries, as the id changes with the evidence; and the dates of every trip he confirmed, moved or deleted
    ones too, kept in `day-signer/trip-spans.json` after their content is gone); its `country` is an ISO 3166-1
    alpha-2 code of a country with a time zone, told by CLDR's name in the body's language; its `city` only where the
    town part of the place of one of his own calendar events among its evidence, in its dates, is that city (his notes
    alone tell the country); and its days say `auto: false` in every flag statement. The town part is refused, never
    guessed: never a lone or the first part (as likely a venue or a street), only the last part that is not a
    country, and only where it holds a postcode (a US state code and ZIP point to the part before them) or has no
    digit and a country follows it. Every found trip
    the day signer read and did not drop is listed, signed for someone or `held`, in `days/found.json` (`{v, k:
    "found", trips: [{id, from, to, country, city, held, sources}], export_seq, heads, not_after}`, kind `found`), which
    Settings shows with "Not right?". Days are matched, never the country. The dates a found trip had when he spoke
    about its id (an edit to his own dates included) are kept too, also where trip_detect cited the same evidence
    anew before the day signer's next run (`day-signer/found-dates.json` keeps the dates of every found id it read).
    A sender refuses one whose id or days (a body's `from` and `to`) the owner has spoken about (`trip_overridden`),
    one starting inside the circle's lead time from the manifest's `from` (`trip_lead`), one with a contour the policy
    does not allow (`policy_contour`), and one in the dates of an automatic answer's part (`auto_found_trip`): it goes
    only in a draft he approves.
- **Quote row**: `{v, k: "quote", id: "q:<person>:<statement or fact id>", person, kind: "statement" | "fact", text,
  sha256, salt, mark, export_seq, heads, not_after}`.
  - `mark` is the hash of the `statement.mark` or `quote.mark` record that confirmed it for this person.
  - `sha256` is the hash that mark binds: the salted content hash for a statement, or hex(H(UTF-8 text)) for a fact.
  - `salt` is the statement's content salt (`null` for a fact), so a sender recomputes the salted hash from `text`.
- **Part row**: `{v, k: "part", id: "p:<person>:edge:<uuid>", person, key: "edge:<uuid>", contours, tier, never: [],
  text, sha256, export_seq, heads, not_after}`, in `release/<person>/parts/<sha256(id)>.json`.
  - One of his facts as the labeller sorted it (graph-tools/contour_label.py): `contours` its parts, `tier` how
    detailed it is (1 general to 3 specific), `never` the never-without-asking categories it touches (only an empty
    list is ever signed). `sha256` is hex(H(UTF-8 text)).
  - desk-export signs one for each person in a circle signed with `policy.set2` when every one of its parts is on
    there, in that one circle, at a level whose `facts` is at least `tier` (a fact of two parts goes to someone in
    two circles only where one of them has both); never one about someone else, naming someone, in separate
    storage, unsorted, labelled before the labeller asked its tier, or not canonical; the newest 400 at most.
  - It is for the drafter alone: desk-llm-proxy and desk-core read it only through `sender.check_part_row` (the same
    rules against the person's policy now), and a sender refuses it in any answer (`wrong_row`). The drafter tells it
    in its own words, never quoted.
- **Manifest**: `{v, k: "manifest", person, export_seq, heads, not_after, from, to, trips, quotes, parts?,
  quote_stats}` (`parts`: desk-export's only).
  - `from` and `to` bound the days this person has rows for. The day signer's `from` is today in the owner's home
    zone, and its `not_after`, like every row and head of that run, is at most the next midnight there, so a fresh
    manifest is today's: a sender takes "today" as the manifest's `from`. No row, manifest or head names the zone,
    which stays in `log/content` for the day signer alone.
  - `trips` and `quotes` list ids; a left-out row shows.
  - `kept` is `null` or `{date, until}`: his yesterday's row, still covered until `until` (ms), one slot (35 minutes)
    after his midnight, so an answer approved just before it leaves at its slot as approved. `from` stays his today. A
    sender takes a date from `from` to `to`, or `kept.date` before `kept.until` (`sender.in_manifest`); an automatic
    answer takes nothing before `from`.
  - Each signer signs a manifest of its own rows: the day signer's carries `from`, `to` and `trips` (with `quotes: []`,
    `quote_stats: {}`, and no `parts`), desk-export's carries `quotes`, `parts` and `quote_stats` (with `from` and
    `to` null, `trips: []`).
    Senders take only the day signer's; desk-core ranks quotes with desk-export's.
- **Flag statement**: `{v, k: "flags", person, from, to, flag: bool, auto: bool, export_seq, heads, not_after}`.
  - Signed on request: desk-core writes `check-in/flags/<person>_<from>_<to>`, and the day signer answers within seconds (it looks at that
    folder at every poll).
  - `flag: false` is an explicit "no flag".
  - `auto: true` says the range may also go out automatically (phase 3): no flag, and no day in it is busy from an
    unsorted event or one the owner has not labelled himself, nor from such events' smoothed pattern. A series marked
    "may show" would clear that; no such record exists yet, so these days always fall back to approval.
- **His-days statement**: `{v, k: "hisdays", id: "h:<person>:<ask>", ask, ask_sha256, asked_at, asker_tz, reading,
  person, parts, at, export_seq, heads, not_after}`, kind `hisdays`, by `day-signer`.
  - It turns the asker's dates into HIS dates: a question's part is a stretch of real time in the asker's zone, and
    the day signer, which alone knows his zone, compares it with his parts of the day. A sender never uses the asker's
    date as his date.
  - `ask`, `ask_sha256` and `asked_at` are the question's as received, `asker_tz` its `tz`. `reading` is the reading
    the day signer worked from, which it verified itself: `{kind: "proxy", sha256: dhash(the proxy-signed parse obj)}`
    or `{kind: "substitute", sha256: hex(leaf_hash(the owner's parse.substitute leaf))}`. The second is reserved: the
    app makes that leaf, salt and all, in the envelope of the decision itself, so no statement can name it before the
    owner signs, and the body he signs is drafted before that. In this version a decision with a substitute reading
    gets no statement, and its parts that tell days do not go (`no_statement`); he can still send his own words.
  - `parts` has one entry per part that tells days (`availability`, `plans`, `meeting_request`, `whereabouts`), in
    the parse's order, and none for any other part: `{n, dates, cut, dropped, name_place, whole, reason}`.
    - `n` is the part's index in the parse's `asks`, as in Adjust.
    - `dates` are his ISO dates in order, and the only dates an answer of the part names. `dropped` are his dates the
      asked stretch touches that the answer leaves out (an edge it only grazes, or, where `name_place`, a date of his
      outside the asked dates): never named, never counted.
    - `cut` is `{date: [first, last]}`: for each date not told whole, the parts of his day (`morning`, `afternoon`,
      `evening`, first to last) the answer tells, as the day signer computes them (what is still running, what the
      asked stretch reaches). A date not in `cut` is told whole, and `[morning, evening]` is not a cut. A by-segment
      answer tells exactly those parts (`render.told_segments`); a coarse one (free or busy by day) is about his whole
      date by nature and says the day's own state. A `meeting_request` part's `cut` is `{}`: its answer is the slot in
      her time, the slot's week, or his whole dates around it.
    - `name_place`: the answer names where these dates lie (the day row's `place`), because the asked day reaches
      into his parts on two dates or on another date.
    - `whole`: one asked day or slot touches two of his dates, so the part is answered for all of them or not at all.
    - `reason` is `null`, or why there is no draft: `night` (only his night), `two_days` (the wording cannot keep
      his two dates apart, or must name a place it may not), `other_day` (one other date of his, and no place may be
      named), `away` (a place to name on a day he is away), `past` (his date is over for him), `no_range` (the
      reading gives the part no dates; its `dates` are empty).
  - desk-core asks for it on each card that tells days and drafts only from it. The card names it, `hisdays_sha256`
    = dhash(obj), so the body hash the owner signs binds it. It rides on the outbound item as `hisdays`, shaped as the
    flag statement; the sender leaf gets no new field.
  - Every sender checks it (`sender.check_hisdays`, `hisdays_code`): signed by the day signer, fresh, `id`, `ask`,
    `ask_sha256`, `asked_at`, `asker_tz`, `person` and `reading` equal to its own (`wrong_statement`; none:
    `no_statement`), one well-formed entry for exactly the parts that tell days (`wrong_statement`). A part whose
    `reason` is not `null` does not go (`not_answerable`). Adjust's `range` is in his dates, within the entry's
    (`widens_range`), and all of them when `whole` (`one_of_two_days`). Every sender rebuilds the answer's parts
    from the statement (`sender.resolve_parts`), so a body that names a date outside `dates`, or by segment a part
    outside `cut`, does not render again (`rerender_mismatch`); where `name_place`, each of its dates is followed
    by the day row's country in brackets (`render.place_name`, CLDR's name in the body's language), and a row with
    no `place` gives `no_place`. A day row's `place` is null or `{country}`, and null
    where the policy's `where` is `none` (`row_precision`). The senders also refuse a part whose last asked date is
    over in the asker's zone and 14 hours more have gone by (`passed`); the precise "period over" is desk-core's and
    the day signer's.
  - `vectors/hisdays.json` has the cases: a zone's country, a statement for a question, a part with its Adjust,
    `passed`, and the manifest's `kept`.
- **Head**: `{v, k: "head", signer, export_seq, heads, at, not_after}`.
- **Draft**: `{v, k: "draft", ask_sha256, asker, context_sha256, dropped, kind, why, text, preview, lang, used,
  missing, model, at}`: a reply the drafter wrote for the owner to read, never an answer. `asker` is the proxy's own
  reading of the proof it verified (an asker or a peer asker; it writes nothing for an owner preview); the person is
  the one the askers chain binds that asker to. `kind` is `answer`, `holding` (it will come back to them) or
  `decline` (a polite no), with `why: null`; or `null` with `text`, `preview` null and `why` `model` (the model's
  output was not the schema) or `unsafe_text` (the text or its preview was not in §11's canonical form for the owner's
  and the reply's languages, was longer than 1200 characters, or named a fact it was not given). `text` is in `lang`
  (the ask's language when there is a pack for it, else the owner's); `preview` is the same reply in the owner's
  language when `lang` is not his, else null. `used` lists the ids of the rows it tells (an `answer` telling none is
  a `holding`); `missing` lists the data parts (`calendar`, `travel`, `own_parts`) the question needed and this
  person's policy does not share, as the proxy computed it. `context_sha256` is `draft_schema.context_sha256` over
  the rows and his-days statement it was written from (their objects without `export_seq`, `heads`, `not_after`,
  `at`) and the parts not shared; `dropped` counts what desk-core gave that failed the proxy's check (sender._rows,
  or check_part_row, the day manifest, the limits of 14 day rows, 4 trips, 20 quotes and 20 part rows of at most 500
  characters) and was never read.
  desk-core shows a draft only when it verifies under desk-llm-proxy's key for this ask's hash and asker, and its
  text and preview are canonical again (`draft_schema.verify`). It leaves as the owner's own words (§10 `kind:
  "owner"`), which he signs over its exact text, or, in a circle that answers by itself, as that circle's automatic
  answer when he has not answered first (§10 "Suslik's written answer"): then and only then the text that goes is the
  draft's, never a template sentence.
- **Parse**: `{v, k: "parse", ask_sha256, asker, cred_sha256, ask_lang, ask_tz, asked_at, parse, translations:
  [{lang, text}] (0–2), model, at}`. `asker` and `cred_sha256` (hex of the credential's `cred_sha256`) are the proxy's
  own reading of the assertion it verified (a peer ask: the peer asker and `null`; an owner preview: both `null`); `ask_lang` and
  `ask_tz` are the ask's own, byte for byte. The model's output never sets them. desk-core takes a parse only when all
  four match the ask it holds (§10), and when it was made for that very ask (`asked_at`): the same person may ask the
  same words again, and an older reading of "tomorrow" names another day. It never looks a parse up by `ask_sha256`.
  - `asked_at` (ms) is the time signed with the ask, as the proxy verified it: the assertion's `ts`, a preview's
    `env.ts`, a peer frame's `at`. The days in `parse` are counted from the asker's date at that moment, however late
    the question is read, so nothing desk-core says about when it came moves them. The same words asked on two days
    have one `ask_sha256`, so desk-core and every sender take a parse only when `asked_at` equals the time signed with
    the ask as they received it (`sender.read_for`; a sender: `wrong_parse`). A parse signed before this field has
    none: desk-core and the senders take it by its `at` (not more than 5 minutes before the ask's time), and never
    for an automatic answer.
  - A question whose `tz` names no time zone (`proto.zone`) is not read (`zone`); it waits for the owner, unread.
  - `parse` is §6.3's schema exactly, or `{"asks": [{"intent": "other", "range": null, "slot": null, "topic":
    null}], "about": "unclear", "lang": <owner's>}` when the model's output failed the schema.
  - A substitute parse the owner picks ("No AI reads this") is a `change` leaf `parse.substitute` in his decision, with
    the same shape.
- **Verdict** (deprecated): `{v, k: "verdict", body_sha256, class: "proceed", at}`. draft-check, which read the
  owner's texts and Suslik's drafts before they left, is gone: nothing waits for a verdict, and no sender asks for
  one. desk-core signs this object at once, `proceed` always, with the draft-check component key, only for old app
  builds that still ask for it (§13).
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
  - **Nobody asks one today.** By the owner's decisions the day signer decides whose each calendar is and reads it as
    it is now (no "Is this your calendar?", no "Seen all": the rules below), Suslik finds his trips itself (no "Is
    this a trip?"), and desk-export leaves a quote mark whose fact changed out without asking. Each run of the day
    signer and of desk-export publishes an empty list, so a question an older run left goes; the format above stays
    for the kinds' words. A `calendar.classify` or `calendar.seen` an older app signs is still taken: a class is his
    word on that calendar, and `calendar.seen` is read by no one.
- **Whose calendar it is** (`daysign.calendar_class`, from each calendar of the fetch: `access_role`, `primary`,
  `generated`, `data_owner`, as scripts/calendar-export.py writes them from Google's calendar list; on an
  experimental instance scripts/desk-inputs.py copies them from the main instance's calendar-settings.json, with
  `account_address`, since its calendar ids are "account/name"):
  - a class he signed (`calendar.classify`) first;
  - "not mine": a calendar Google generated (holidays, birthdays), or one he can only read (`reader`,
    `freeBusyReader`);
  - "mine": his primary calendar, or one whose data owner is he (his address in that account: its
    `account_address`, else its primary calendar's id);
  - "shared": one he can write (`owner`, `writer`, `writerWithoutPrivateAccess`) whose data owner is someone else;
  - unclassified: any other (no access role, no data owner for a calendar he can write, or a data owner where his
    own address is not known: a copy from before the main instance's export named them). Its events count as plain
    busy, and every range is flagged: fail-closed where the fetch does not say;
  - one calendar listed under two of his accounts (his primary shared read-only into another): his if any listing
    proves it, else unclassified where the listings disagree.
  Google's `organizer.self` and `attendees[].self` are about the calendar a copy is on, not about him: on Kim's
  calendar Kim's events and answers read as "self". So they count for him only on his own calendars; anywhere else he
  is found by his accounts' addresses (`organizer_me`, `creator_me`, `my_response` in the fetch); a shared calendar
  with any copy that lacks them (an export from before them) is unclassified. Events of "not mine"
  calendars never count; of shared ones only those he organised or made, or is invited to (accepted, tentative, or not
  answered yet), by his address; of his own every one, so an invitation from anyone, one made from mail and the
  assistant's make his days busy at once (busy releases nothing about them; a run of three such hidden days is
  flagged). Declined (his own answer), cancelled and shown-as-free timed events never count. An event counts from the
  first run that reads it, and a change he has not looked at holds no day. A found trip's city comes only from an
  event on his own calendar that he organised and made himself (`creator_me`: not one a delegate put there).
- **The day table's rules** (`frontdesk/daysign.py`): a segment is busy when the owner's own events cover at least
  half of it, or any event he did not organise overlaps it; a day is busy when two of its three segments are, and
  `travel` only where the trip is released to this person at `free_busy_travel_day` or finer. Rows run from today
  (home zone) to the calendar fetch's `until`, at most 366 days (today + 365). A flag statement's `flag` is true when the range
  touches a run of three or more fully busy days caused by hidden events, a trip withheld from this person, or while
  any calendar is unclassified.

## 10. The card and the decision

**The card** (kind `card`, signed by desk-core):

```
{ v, k: "card", id: "cd_…", ask: "ak_…", channel: "link", asker, person, circle, circles,
  question: { ask: {text, owner_only, lang, tz}, ask_sha256, assertion: Assertion },
  parse: {obj, sig, by} | null,
  parts: [ { n, intent, range, slot, precision, status: "draft" | "no_draft", reason, rows: [ids], quotes: [ids] } ],
  body: { kind: "template", text, lang, preview, preview_lang } | null,
  flag: {obj, sig, by} | null,
  hisdays: {obj, sig, by} | null, hisdays_sha256: hex | null,
  device: "pending" | "confirmed",
  first: bool,
  widen: Widen | null,
  risk: [ { code, dates: [YYYY-MM-DD], blocking: bool } ],
  ready: bool, ready_reason, state: "open" | "sent" | "closed" | "changed",
  received_at, expires_at,
  suggestion: { state: "drafting" | "ready" | "failed", why, signed: {obj, sig, by} | null,
                quotes?: [ { id, text } ] } | null,
  heads, export_seq }
```

- `circles` are every circle the person is in, sorted; `circle` is the one when there is exactly one, else `null`
  (for apps that show one).
- `suggestion` is the drafter's written reply for this question (§9 "Draft"). `null` where none is written: no
  drafter, an owner's preview, an ask held or over its budget. `drafting`: not written yet (desk-core writes it after
  the card, once the question is read). `ready`: `signed` is the proxy-signed draft. `failed` with `why`: `paused`
  (the model or the subscription's allowance is not reachable now; desk-core asks again after 1, 5, 15 and 60 minutes,
  then hourly, and the card is signed again when it comes), `no_ai` (the asker asked that no AI reads it), `blocked`
  (the person is on a list that blocks: no model reads their question, and only the polite no goes), `changed`
  (a ready draft withdrawn: a fact it was written from is no longer among the person's current rows as it was, and no
  new draft replaced it; or those rows cannot be read now), `model` or `unsafe_text` (`signed` then carries the
  proxy's draft with no text), `no_facts` (a question no template answers from his calendar, one about someone else
  or of any other kind, that no fact of the parts the person's circles share touches, or that the writer could only
  give a "holding" reply to: the card comes with no draft, and nothing goes to the model when no shared fact touches
  it; never before desk-export has looked at the question's want, frontdesk/wants.py), `facts_late` (desk-export has
  not looked at the question's want for 10 minutes: the draft still comes once it has). `quotes`, on a ready draft: the facts of his own (part rows, quotes) it tells, by row id and text, for the owner
  to see under it. desk-core drafts only while the person's signed rows are there and fresh (not between
  the owner's midnight and the day signer's next run), and again only when the facts say something new: a row it had
  says something else, a trip or the owner's own words came or went, the his-days statement or the parts shared
  changed. His days moving on at midnight are not new. At most 3 drafts per ask; a ready draft stays when a later one
  fails, and is shown at all, only while every fact it was written from (not only those it cites) is still among the
  person's current rows, passing the senders' row check and saying the same; a day that left the window at his
  midnight is past, not withdrawn; otherwise it is withdrawn, also when no new draft can be written (the 3 are used,
  or it was refused), and the card never shows it. desk-llm-proxy gives the same signed draft again for the same ask
  and facts for 15 minutes (in memory only), so a draft desk-core did not receive is not lost. Its clear text lives
  with the question in `desk-open/`, never in `circles.db`. **Send** is the owner's own words, `kind: "owner"`, with
  `body.text` the draft's `text` (as he edited it, for **Edit**); **Decline** is quiet
  (the unsigned dismiss: nothing is sent), and **Tell {person} no** on the declined card is `kind: "refusal"`. Both
  signed ones are the decisions below, unchanged. An app that does not know the field ignores it.

- `reason` is one of `policy_intent`, `policy_contour`, `policy_precision`, `over_budget`, `hold`, `unconfirmed`,
  `stale`, `no_calendar`, `beyond_calendar` (a day past the last the day signer has rows for), `not_classified`, `today`, `past`, `blocking`, `unseen`, `told_changed`, `no_match`,
  `about_other` (old cards only), `other` (also a question about someone else: the drafter answers it from the parts
  his circles share), `owner_only`, `suspended`; `over_budget` only on cards of old builds (there are no ask budgets:
  only a burst far above the person's own rate, or a sweep across his days, holds questions, `hold`); for a part that tells days, also the his-days statement's
  `night`, `two_days`, `other_day` and `away` (§9), `no_dates` (the part names no day) and `no_statement` (a
  reading the owner substituted: there is no statement for it).
- `hisdays` is the day signer's his-days statement a card that tells days was drafted from (§9), and
  `hisdays_sha256` = dhash of its obj, so the card hash the owner signs binds it. desk-core drafts such a part only
  from a statement made for this very ask, its `asked_at`, zone and reading; until one is there, the part waits
  (`stale`) and the card is drafted again when it comes. An answer leaves with the statement of the day signer's
  newest run, and only while it says what the card's said; otherwise the card goes back to the owner.
- **Someone on a list that blocks** (§4): `parts` is empty, `body` null and `ready_reason` is `blocked`,
  whether or not the question was read before they were put on it; nothing of it goes to a model and it is never
  urgent. The owner can still say no (or write his own words). Taken off that list, it is read and drafted as any.
- **A question that was not read.** `parse` is null and `parts` is empty in two cases, and `ready_reason` says which.
  - `owner_only`: the asker chose that no AI reads it (`risk` has `no_ai`).
  - `unread`: the model was out of reach, too slow or busy. desk-core asks again after 1, 5, 15 and 60 minutes, then
    every hour until the ask ends, and then signs a new card. `unreadable`: it asks no more, since the parser refused
    this very ask or two answers failed the check; also a preview that was not read. An app shows the words of `ready.<ready_reason>`; it must not say
    that the asker asked for no AI. The owner can always answer in his own words.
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
- **Names** come from the verified `changes` records: `person.name`, `circle.name` and `contour.name`. A part's is
  `{contour, name_sha}` at `contour:<ct>`; a rename is a new record, and until it is signed the old name stays in force.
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
  - `kind: "owner"` carries `body: {text}`.
  - `check` and `second` are what old app builds still sign (a verdict's hash, and the second step of a held one).
    desk-core and every sender accept them and ignore them: no verdict is asked for on any send path, and the
    decision the owner signed is the authority.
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
  quotes: {"<n>": [quote row ids]} }
```

It names no time: desk-gate sends it at once and says when (§12, `slot`).

- **The chains a sender compares.** `SenderState.chains` names the chains the sender verified itself, and desk-gate
  passes `GATE_CHAINS` = approvers, askers, release (it never mounts `changes`). Envelope heads and slice heads still
  name all four chains, which the signatures cover, but a sender looks up, orders and checks `heads.min` only on the
  chains it verified.
- **One card's decision** is op `asks.decide1`: its page leaf at index 0 and its sender leaf at 1, and the sender
  refuses a second decision under the same envelope, whichever goes first (its ledger keeps `C`; `not_alone`). A
  decision that brings a change leaf (a `policy.widen` of Remember, or `substitute`, the owner's `parse.substitute`
  when "No AI reads this") must be one card's: under `asks.decide` the sender refuses it (`change_in_batch`).
- **An owner-written body** (`kind: "owner"`) and a `flagged: true` card are valid only under `asks.decide1`
  (`not_alone`, `flagged`).
- **Batches.** Every decision of a batch shares the envelope's nonce and counter. A sender sends each once, by its ask
  id, and refuses a nonce or counter it has seen under another envelope (`replay`). Its ledger keeps
  `nonces` and `ctrs` as `{c: hex C, at}`.
- **Recipients' devices.** The gate keeps which device credential sent the ask (`asks[ask].cred`). An
  `asker.revoke` of that `cred_sha256` stops every answer to it (`device_revoked`), approved or automatic.
  - **Only to a confirmed phone.** Every answer, owner-signed or automatic, goes only to a device the askers chain
    confirms under that asker: an `asker.confirm` after its `asker.nonce`, the fold of `vectors/askers-fold.json`.
  - A device that is only pending, or whose code was sent, is refused as `unconfirmed`. So is one the chain never
    named, or an ask whose `cred` is missing. This holds for every kind: a template, parts of one, his own words, the
    polite no, and a card in a batch.
  - The sender checks it at the fetch and again at the slot, on the chain as it is then.
  - `device_revoked` keeps its place before it, so a revoked device is still refused as before.
  - `unconfirmed` voids the decision, as the codes below do; it is not a hold. A decision signed for an unconfirmed
    phone never waits for the confirm and goes later by itself: once he confirms the phone, he decides again.
  - desk-core refuses such a decision itself (`results[].code` `unconfirmed`, nothing queued). Its automatic answers
    read the askers chain as it is at the release moment, never the card's copy.
  - The question still reaches him as a card under "a phone to confirm", which offers confirming that phone and
    Decline (the quiet dismiss), and nothing that sends.
- **Parts.** `n` is the part's index in the parse's `asks`. The sender leaf's `parts` (Adjust) is
  `[{n, precision?, range?, meeting?: "accept" | "suggest"}]`: only those parts are sent, each only narrower than the
  person's policy now and the parse's range. Ranges are clamped to the day manifest's `from` through `from` + 365, the
  day signer's horizon (one constant, `render.HORIZON_DAYS`). A `meeting_request` part answers with availability on
  the slot's day, `accept` ("That works"), or `suggest` (the slot's ISO week from tomorrow). `sender.resolve_parts` is the one resolution desk-core drafts with and senders recompute.
- **`quotes`** is desk-core's ranked choice per quote part; the body hash binds it, and every quote must be marked for
  this person.
- **Flags.** The days a body tells are the days of every part with a range whose intent is `availability`, `plans`,
  `meeting_request` or `whereabouts` (`render.told_days`). Such a body needs the day signer's flag statement: its
  signature verifies, `person` is the card's, `from` to `to` covers every told day, and it is fresh. With
  `flag: false` it goes. With `flag: true` it goes only if the sender leaf says `flagged: true` under
  `asks.decide1` (the owner saw the flag line and signed that card alone). No statement: refused, also signed alone.
  - The app follows the same rule on the statement itself, never on desk-core's `risk`. `flag: true`: it shows the
    line, sends the card only alone, and signs `flagged: true`. `flag: false`: it leaves `flagged` out. No statement
    that verifies, covers the days and has not expired (`not_after`): no Send for the draft, the card is still being
    checked. The owner's own words and the polite no tell no days of the calendar and need no statement.
  - A Remember can bring in days that the card doesn't tell. If one of them is flagged and the leaf doesn't say
    `flagged: true`, desk-core answers `refused`, code `flagged`, and writes nothing, so the Remember isn't taken
    either. The card still shows no line, and the same decision is refused again: an app offers no Remember that
    changes the days an answer tells.
  - `flagged: true` covers the days, not a reason: a second change on a day he was already warned about takes nothing
    back.
  - The statement says yes or no for the days asked about. It names neither the days that cause a flag nor the reason,
    so the line the owner sees says no more than that.
- **The released-days budget** counts every distinct day a part tells and every day of each trip the body names (the
  whole trip, as its line shows it, even past the asked range), against
  `days_per_ask`, and against the channel's share of `days_per_month` over 30 days in the sender's own ledger.
- **Refusal codes** (never the body, the question or a name): `stopped`, `unknown_ask`, `no_envelope`, `wrong_op`,
  `unknown_head`, `key_not_valid`, `decision_expired`, `bad_signature`, `bad_leaf`, `page_leaf_mismatch`, `wrong_ask`,
  `replay`, `change_in_batch`, `wrong_channel`, `wrong_recipient`, `asker_revoked`, `no_owner_name`, `wrong_parse`,
  `bad_parse`, `no_parse`, `no_template`, `no_range`, `past`, `bad_adjust`, `widens_policy`, `widens_range`,
  `policy_intent`, `policy_contour`, `not_a_receiver`, `row_precision`, `wrong_row`, `wrong_signer`,
  `unknown_signer`, `bad_component_signature`, `signed_shape`, `stale`, `older_than_head`, `below_heads_min`,
  `left_out_row`, `outside_manifest`, `trip_not_confirmed`, `trip_overridden`, `trip_lead`, `quote_not_marked`, `quote_hash`, `quote_not_sent`,
  `flagged`, `rerender_mismatch`, `preview_mismatch`, `not_canonical`, `canonical_<code>`, `no_body`,
  `body_hash_mismatch`, `over_budget`, `render`, `malformed`, `not_alone`,
  `device_revoked`, `contour_changed`, `no_head` (no signed head of that signer seen yet), `wrong_manifest`,
  `wrong_widen`, `asker_suspended`, `no_statement`, `wrong_statement`, `not_answerable`, `no_place`,
  `one_of_two_days`, `passed`, `unconfirmed` (every answer, owner-signed or automatic), and for phase 3 `first_ask`, `auto_intent`, `auto_off`, `today`,
  `auto_blocked`, `auto_bind`, `auto_found_trip`, `auto_draft`, `auto_context`, `auto_quote`, `auto_ungranted`,
  `auto_uncited`, `auto_template`.
- `asker_suspended` is a hold, not a refusal of the decision: the asker is suspended (`asker.suspend`, `on: true`),
  which holds new answers and nothing else. desk-core keeps the decision and sends it again once the suspension is
  lifted. `asker_revoked` voids it, as every code does but the freshness ones (`older_than_head`, `stale`,
  `below_heads_min`, `no_head`, `unknown_head`), on which desk-core fetches the rows again. The sender checks the
  suspension last, for owner-signed and automatic answers alike, so a decision it holds fails no other check.
- On success the sender records the receipt (§9) in its ledger, and only then delivers.

**Automatic answers (phase 3)** are items no one signed per ask, checked by the sender (`sender._check`, its `_check_auto` part) with the same
vectors (`type: "auto"` cases):

```
{ type: "auto", ask, switches: [auto_switch.set record hash], rows, manifest, flag, parse, hisdays, slot_at,
  approved, bind, cosig, draft }
```

**Suslik's written answer.** In a circle that answers by itself, what goes when the owner does not answer first is
Suslik's draft (§9 "Draft"), never a template sentence (the owner's choice: "send Suslik's answer if I don't").
It is the only form: an item with no `draft` is refused (`auto_template`) by the one function the senders, the day
signer and desk-core itself run (`sender.auto_draft`), and the asker page refuses an automatic answer with no draft.
The body is the draft's `text` exactly, and `sender.auto_draft` also requires, besides the rules below:

- every part's intent is granted above `none` by the circle's own policy (`auto_ungranted`), read from the policy
  itself before the parts are resolved, and never from what desk-core made of a part;
- `draft` verifies under desk-llm-proxy's key with kind `draft`, for this ask's hash and asker, with `kind:
  "answer"` (a `holding` reply or a polite no never goes by itself), `dropped: 0`, and a canonical text of at most
  1200 characters (`auto_draft`; `not_canonical`);
- the draft's `used` names at least one of the rows in `rows` and no other row (`auto_uncited`): an answer that
  tells nothing of the owner's data never goes by itself;
- every row in `rows` passes the senders' own row check now, under the circle's own policy (`check_draft_row`:
  signer, this person, fresh, precision, the parts of a `policy.set2` and their tiers, receivers): a day row after
  today and within the manifest (`today`), a trip row listed in the manifest (`outside_manifest`) and never a found
  one (`auto_found_trip`), a quote or part row (desk-export's) only where the circle's policy has `quotes_auto`
  (`auto_quote`; `policy.set2` never sets it, so in practice never): desk-core writes such a circle's draft without
  his own words and parts;
- `draft_schema.context_sha256` over those rows, the his-days statement (`hisdays`, fresh, for this ask and person)
  and the parts the circle's policy does not share equals the draft's `context_sha256` (`auto_context`): every fact it
  was given is still there, saying the same, nothing came or left, and the circle shares what it shared;
- the flag statement (`flag: false`, `auto: true`) covers the parts' days and every day row's date.

desk-core sends Suslik's written answer for an open ask at a digest's release moment only when, besides every rule
here, the ask came and its draft was ready by that digest's time, and the card has said it goes (`auto.goes`, over
this very text) since that time without a break (so the owner had "Goes automatically at {time}" in front of him for
the whole delay, and nothing goes while, or after, the card says it waits for him). That digest went out on time
(within 5 minutes of its moment): one sent late, after desk-core was down over its moment or once his digest times
moved to a time already past, releases nothing, and the card names the next digest's release. A change of his digest
times or home zone, or the person taken out of the circle (or its switch turned off), breaks the card's word at
once, even when put back before desk-core's next tick. Further, the ask is not held, suspended or over budget, he has not sent
another text of his own for it through the old check route (`writing`, §13), and it is not a first answer to the person
(`approved`), nor one whose answer he took back (`undone`). Anything short of that: nothing goes, and the question waits for him. The app reads the moment as the
card item's `auto.release_at` (suslik/docs/API.md).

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
  and one circle of the person's has a verified `auto_switch.set` on for it, named in `switches` (the same circle for
  every part: the first by id with every switch on and named, `sender.auto_circle`);
- each part is at the circle's own precision: no `policy.widen`, no Adjust, and the proxy-signed parse, never a
  substitute;
- the ask came from a confirmed device credential of that asker (`asks[ask].cred` in the gate's record, confirmed by
  `asker.confirm` on the askers chain), and the owner has approved an answer to this person (`approved`, below);
- no part tells today (every day is after the day manifest's `from`, which is today in the home zone), a verified
  flag statement with `flag: false` and `auto: true` covers every day it tells, the slices are fresh, and the budgets
  hold;
- the day signer's his-days statement for this question holds (as for an answer item) and says, for every part that
  tells days, exactly the asker's own dates, whole, with nothing `cut` or `dropped` and no `name_place`: where his
  days and hers differ there is no automatic answer (`auto_blocked`);
- the parse names the ask as the gate received it: its `asker`, `cred_sha256`, `ask_lang`, `ask_tz` and `asked_at`
  equal the gate's record's asker, cred, `ask.lang`, `ask.tz` and the assertion's `ts` (`wrong_parse` for the last);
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
  manifest and flag signed by itself and fresh against its own current head, never desk-core's copies trusted (for
  Suslik's written answer also desk-export's rows it was written from, where `quotes_auto` lets them in);
- dhash(`{text}`) of its own rendering is `obj.body_sha256`; for Suslik's written answer, every rule of `draft`
  above, from the rows in the item (desk-export's checked by their own `not_after` and heads: it reads no export
  head), and dhash(`{text}`) of the draft's text is `obj.body_sha256`;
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
  the body is the ready draft's text that passed sender.auto_draft just before, and `received_at ≤ at ≤ slot_at`.
  Otherwise the ask stays a card, waiting for the owner.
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
  owner's canonical sentence). Its vectors are `vectors/render.json`, byte for byte.
- Every body that leaves is in canonical form, template bodies included.

## 12. Services and their APIs

Bearers are files: `DATA_DIR/circles/keys/<client>-<server>/bearer`, made by `scripts/stack-init.py`.

- **desk-gate (public).** On the asker host, under `/v1/` (§14.2):
  - `POST /v1/webauthn/register/options`, `POST /v1/webauthn/register`, `POST /v1/webauthn/login/options`,
    `POST /v1/webauthn/login`;
  - `POST /v1/asks/options` returns `{gate_nonce, ts}` for the next ask's challenge;
  - `POST /v1/asks`, `GET /v1/asks`, `GET /v1/approvers?head=`, `GET /v1/nonce`, `POST /v1/push`, `POST /v1/narrow`;
  - `GET /v1/session`, and `DELETE /v1/session` to sign out on this device.
- **desk-gate's details** (`frontdesk/gate.py`). Every route but `/v1/narrow`, `/v1/nonce` (POST) and the WebAuthn
  routes needs the session cookie `__Host-desk`; without one the answer is a bare 404. That includes
  `/v1/approvers`: the page loads the chain and the owner's words only once signed in, and shows the fixed fallback
  ("the owner") before. A cookie that is unknown or expired, or whose device is cut off (revoked on either path,
  from before a whole-asker revoke and a re-invite, or registered under another genesis), gets the same 404, whatever
  the body. desk-gate keeps the genesis each passkey registered under: after a reset ("Re-invite everyone", the circles
  design §8.2) every device from before is cut off on every cookie route and loses its push subscription, and its asker
  registers a fresh passkey through the new invite (§7.1 step 10). A store from before this rule kept no genesis per
  passkey, and its passkeys read as from another one. A `POST` or `DELETE` whose `Origin` is not the asker page's gets
  the same 404. The router is one table,
  `ROUTES`; `tests/test_frontdesk_gate_access.py` checks every route in it against every caller state (the circles
  design §14.2, "Who may read what").
  - `POST /v1/asks` with no time zone, or with one that does not exist, is refused with `400 {"error":"tz"}`, before
    its assertion is looked at; nothing is stored. Old names that still stand for a zone are taken (`proto.zone`).
  - A device the owner has not confirmed in the current chain sees only the asks it sent itself, on `GET /v1/asks`.
    A reset also voids the nonces relayed under the old genesis. A suspended asker's devices stay confirmed.
  - Both rate limits answer `429 {"error":"rate"}`: the edge's per client address, and desk-gate's per session on
    `POST /v1/asks/options` and `POST /v1/push/options`. The page shows one line for either.
  - `GET /v1/session` returns `{asker, cred, device, nonce, nonce_id}`, where `cred` is the credential's key hash,
    `device` is `confirmed` (an `asker.confirm` names it), `pending` (an `asker.pending` does) or `registered`, `nonce`
    says whether `GET /v1/nonce` has this device's code now, and `nonce_id` which nonce that is: the first 16 hex of
    the sha-256 of its `nonce`, never the nonce or the code, and null for none. The page reads it again while the
    device is unconfirmed, so it shows the code, a new code when the owner sends a new nonce, and the confirmation
    without a reload.
  - `DELETE /v1/session`, with no body (one is a bare 400), ends this session and nothing else: the device stays
    registered, confirmed and subscribed, and its other sessions stay live. It returns `200 {"ok": true}` with the
    cookie expired (`Max-Age=0`, the attributes it was set with); the ended cookie then gets the 404 of any other.
  - `GET /v1/approvers` returns `{genesis, records, words, narrowed, vapid}`: the committed genesis and every
    `approvers` record's committed form (§4) as base64url dCBOR, never the files, so no owner's time or counter
    leaves desk-gate on this path; the `wording.set` page forms, the `approver.revoke` page forms received on the
    narrowing path, and the push key's SEC1 (base64url), or null with push off. It always returns the whole chain.
  - `POST /v1/push/options` returns `{gate_nonce, ts}`. `POST /v1/push {subscription: {endpoint, p256dh, auth},
    assertion}` takes a subscription whose endpoint is `https` on a host of `DESK_PUSH_HOSTS`, with an assertion over
    the §7 challenge in which `dhash(subscription)` takes the place of `ask_sha256`. A device cut off loses its
    subscription as soon as desk-gate reads the revoke, on either path.
  - `POST /v1/narrow {signed: {env, leaves: [{leaf, index, path}], sig}}` takes `change` leaves of `asker.revoke`,
    `approver.revoke`, `auto_switch.set` (only with `on: false`), `stop.all`, `heads.min` and `asks.undo`, signed by
    a key valid at the gate's current `approvers` head and not revoked on this path. It returns 202 `{applied}`.
    An `approver.revoke` is held to the approvers chain's own rules (`chains.approver_rule`, §4) on desk-gate's
    clock: one the chain would refuse is refused, and nothing of it is kept. A recovery-key revocation that waits
    suspends its target at once: that key signs nothing that leaves, only what `chains.SUSPENDED_MAY` names, and the
    revocation is not served on `/v1/approvers` (the page would count it for good). A key suspended in the chain is
    held the same way. A `recovery.cancel` in the chain ends it here too: every copy of the target's waiting
    revocation signed on an approvers head before the cancel counts no more, whether the chain ever had that copy or
    not. One signed on a head at or after the cancel suspends again.
    A `heads.min` names record hashes by chain (`heads`; any other shape is refused). From then on desk-gate lets out
    only answers whose rows and manifest were computed at or after every head it names, of the chains desk-gate
    mounts, and nothing at all while one of them is not in its chain: desk-core then left out a record the owner's app
    saw. The owner's own text and a refusal (`kind` `owner` or `refusal`) are computed from no slice and carry no
    manifest, so only the chain is asked; any other answer without a manifest is refused. A `lift.stop` of its leaf
    hash lifts it, as any narrowing here.
    **A device removed here undoes nothing** (`Gate.standing`). The `approvers` chain may get an `approver.revoke`
    later than desk-gate, or never, if desk-core withholds it, and until then the chains take what the device signs. So
    while the chain does not have a removal kept here, and no counting `lift.stop` took it back, any record the removed
    device signed after it, of any kind, holds everything: desk-gate fetches no outbound item and releases no stored
    answer, and refuses and voids none of them, as when it cannot read its chains.
    - "After" is a place in the chain: the record's position in its chain against the head of that chain in the
      *removing* device's envelope (`env.heads`, kept with the removal). Nothing the removed device signs says when,
      neither its `ts` nor its `heads`. If the removing device was behind, a record of before counts as after. If
      desk-gate's chain does not have one of those heads, or the store kept none, everything is held too.
    - A device that such a record adds counts as the removed one, and so does any it adds.
    - A `lift.stop` signed by the removed device after its removal takes nothing back: no stop, not its own removal, nor
      another's. One from before goes on counting, and so does one by any other valid device. What another device's
      lift brings back starts to count from that lift on, never what it signed while it was out.
    - An asker whom such a record names (a late invite) cannot register or sign in, and her sessions read as none.
    - For a removal that waits 72 hours, what `chains.narrows` allows its target still counts as nothing signed.
    - The hold ends by itself, with no restart, as soon as the chain has the removal (for one that waits, as soon as it
      waits there): from then on the chains' own rules apply. It is read from the chains and the kept narrowings each
      time, so neither a restart nor the order in which the two arrive changes it. A removed device that signs nothing
      more holds nothing.
    - **Known limit.** What the removed device signed before its removal reached the chain stays valid there, for every
      reader. A taken-over desk-core could withhold the removal, append a device the removed one adds, and only then
      append the removal: the hold ends, and the added device signs answers. Closing this needs the chains to refuse an
      `approver.revoke` that was not signed at the newest `approvers` head. Nor does desk-gate see the `changes` chain,
      so a late record there holds nothing here.
    An `asker.revoke` of a whole asker taken here holds until the `askers` chain has an `asker.invite` of that asker
    signed later (`env.ts`), and then only for devices registered after the revoke arrived; one of a device holds.
    An `asks.undo` of an answer that has not left yet takes it back as a refusal at the slot does: its stored answer,
    its ledger row, the senders' record of it and the `undone` notice to desk-core (below), in one transaction. An
    undo that came only on this path has no place in the chain yet: it stops every decision for its ask until the same
    signed record is in `release`, and then §4's order applies. One desk-core refused never gets there (a second tap,
    a second device, an undo signed again after 409 `stale`). It stops counting once `release` has an undo of the same
    ask at a later position than the `env.heads.release` it was signed at, and that newer one counts; while the chain
    does not have that head, it counts on.
    An undo names the ask, not the answer. So the first time desk-gate gets one, it takes back the answer it holds
    for that ask, whatever head the undo was signed at (a device whose logs are behind undoes the newest answer all
    the same), except when `release` has this very undo and the decision was signed at or after its position: that is
    a late copy of one the owner had in sight. What an undo took back is kept by its commitment `C` and refused as
    `undone` for good, also when desk-core sends the same signed decision again; a new decision has another `C`. An
    undo posted again takes nothing back. The senders' ledger is read, checked against
    and written back as one step at a fetch, so a take-back running beside it is never lost; a count one answer
    started (a person's receipts) keeps what later answers added.
  - `POST /v1/nonce {signed}` takes `asker.nonce` leaves the same way, and sends the "code ready" notice to that
    credential's subscription only; `GET /v1/nonce` returns the page form for the session's credential, or null, and
    null once the chain confirms it.
  - `GET /v1/asks` returns `{asks: [{id, ask_sha256, received_at, no_answer_after, state}]}`, `state` being `held`,
    `sent`, `waiting`, `closed`, `failed` or `answered`; an answered one adds `answer` (the `decision.page` page form
    and `body: {text}`), `answered_at` and `visible_until`, and a failed one `why`: `refused` (desk-core refused it)
    or `not_checked` (held until too late: the chain never named its device). `held` and `failed` say what the
    asker's own device and desk-core's intake did, never anything the owner decided. Times are ms. `POST /v1/asks`
    returns `{state, ask}`, `state` being `held` or `sent`.
  - An outbound `answer` item is `{type: "answer", ask, decision: {env, sig, page: {leaf, index, path}, sender: {leaf,
    index, path}}, rows, manifest, flag, hisdays, parse, quotes}`. A template's text is the senders' check's
    own rendering from the signed rows; desk-core need not send it, and a `body: {text}` it sends must be that same
    text. An owner's own text travels in the `decision.sender` leaf. Either way, what leaves hashes to the
    `body_sha256` the owner signed. Release heads are read from `release-head/` (desk-export) and `days-head/` (the day signer).
  - Phase 3: an outbound `auto` item is `{type: "auto", ask, switches: [hash of each auto_switch.set record], rows,
    manifest, flag, hisdays, parse, bind, cosig, slot_at, draft}`: Suslik's written answer, the only form
    (§10; one with no `draft` is refused, `auto_template`). The gate takes only switches in its own release chain, on, the
    newest for their circle and intent, all of one circle, and not switched off on the direct path; then the senders'
    `check_auto`. **The binding.** No one signs an automatic answer per ask, so two components bind it to its ask,
    its asker and its text:
    - `bind: {obj, sig, by: "desk-core"}`, where `obj` (dCBOR, every field required, no other) is
      `{v: 1, k: "auto", ask, ask_sha256, to: {channel: "link", asker, person}, body_sha256, at}`: `ask_sha256` is
      `ask_sha256(ask)`, `body_sha256` is `dhash({text})` of the body, the draft's text (Suslik's written answer),
      `at` is ms. desk-core signs it with its genesis component key, kind `bind` (message
      `suslik-desk-core-bind-v1` ‖ H(dCBOR(obj))), only over a draft its own run of `sender.auto_draft` passed, and
      when its stored asker and person are those of `to`.
    - `cosig: {sig, by: "day-signer"}`: the day signer's signature over the same `obj`, kind `bind` (message
      `suslik-day-signer-bind-v1` ‖ H(dCBOR(obj))), made only when its own run of `sender.auto_draft` over the item
      passes and the draft's text hashes to `body_sha256` (its rules are in §10). The two messages differ from each other and from every
      card's (`suslik-desk-core-card-v1`), and every verifier also requires `obj.k == "auto"`, which no card has.
    - The parse desk-llm-proxy signs for an ask names it: `asker`, `cred_sha256`, `ask_lang` and `ask_tz` (the ask's
      own `lang` and `tz`; the parse's `lang` stays the model's reading).

    desk-gate refuses (`gate_bind`), at the fetch and again at the slot, an auto item without both, or whose `bind.by`
    or `cosig.by` is not as above, whose signatures do not verify under the two components' keys in the approver
    chain, whose `obj` has another shape, `v` or `k`, or whose `obj.ask`, `ask_sha256`, `to.channel` or `to.asker`
    differ from the item's ask and its stored row. It also requires `received_at ≤ at ≤ slot_at`, `body_sha256` to
    equal `dhash({text})` of the senders' rendering, and the parse's `asker`, `cred_sha256`, `ask_lang` and `ask_tz`
    to equal the ask as it received it. The senders' `check_auto` checks the same (§10). desk-gate holds no key the
    page needs and signs nothing of it: it relays `bind` and `cosig` unchanged.
    `slot_at` (ms) is the digest's release moment or, desk-core composing just after it, the next whole minute (one
    for all of that digest's automatic answers; `at` is never after it). The gate cannot read the digest times (they
    live in `changes`), so it takes a moment only on a whole minute, within 5 minutes of its own clock, 10 minutes or
    more after the ask, and at most 6 distinct moments in any 24 hours; it delivers at that moment exactly, never at
    a slot.
  - An automatic answer in `GET /v1/asks` is `{auto: true, ask_sha256, body: {text}, switches: [page form], parse,
    flag, rows, bind, cosig, draft?}`, `parse`, `flag`, `draft` and each row `{obj, sig, by}`, `bind` and `cosig` as
    above. With `draft` (Suslik's written answer) `rows` is empty: the asker gets the text, as of an answer the owner
    signs himself, never a row it was written from.
  - **The invite link** is `https://<asker host>/#i=<asker>&t=<token>&f=<fingerprint>`, with `&n=<name>` optional.
    It is all in the fragment, so no server receives it or logs it, and the page takes it out of the address bar.
    `i` is the asker id (`[A-Za-z0-9_\-:.]{1,80}`), `t` base64url of the 16-byte invite token, `f` the hex
    fingerprint. `n` is the owner's display name as his app had it, as base64url (no padding) of its UTF-8, cleaned
    by the writer and again by the reader with one rule (`vectors/invite_name.json`):
    1. drop every code point of general category Cc, Zl or Zp, and the Bidi_Control set (U+061C, U+200E, U+200F,
       U+202A to U+202E, U+2066 to U+2069); other format characters (ZWJ among them) stay;
    2. trim White_Space code points at both ends;
    3. keep at most the first 64 extended grapheme clusters (UAX #29);
    4. while its UTF-8 is over 512 bytes, drop the last cluster.

    An empty result leaves `n` out, and a link without it opens as before. The page ignores an `n` over 4096
    characters, not base64url or not UTF-8. Anyone can forge a link, so the page treats `n` as the link's word
    only: it shows it as plain text with `asker.name_from_link` until the asker signs in, and from then on only the
    owner-signed `owner.name`, never both.
  - **What the page binds to** (the circles design §7.1 step 10). It pins two things from its invite links, and only
    from there: the genesis `fingerprint` and the `asker` id; a session never changes either.
    - The first link pins both (so does any link once storage is lost). A link with another fingerprint never
      replaces the pin silently: the page shows `asker.reset`, and takes the link only once a fresh passkey for it
      registers. A link with the same fingerprint and another asker re-pins the asker only when its token is fresh
      (not one this browser has registered with) and its passkey then registers (`POST /v1/webauthn/register` 200); a
      used token, or one desk-gate refuses, changes nothing.
    - While a session is live the page takes no link for another asker: it shows only `asker.other_signed_in` and
      an `asker.sign_out` button, which sends `DELETE /v1/session`, and then the link's own sign-in. Nothing of the
      session shows beside that line. A load without the link shows the session as before.
    - It keeps, for each genesis fingerprint, the highest approvers head it has seen, and every chain it fetches must
      contain that head: a chain without it (revocations cut off, or a fork that leaves them out) verifies nothing,
      and the page keeps the head it had. A chain that extends it moves the kept head forward.

    At ask time it keeps `{id, ask, h}` with `h = ask_sha256(ask)`. An answer is matched to its ask by `id` alone and
    checked against that `h` and the pinned asker, never against an `ask_sha256` or asker the gate supplies. Every key
    comes from the approver chain replayed from the pinned genesis (component keys from the genesis and
    `component.add`), never from the gate. The page takes exactly the committed forms' fields, re-encodes each to the
    same bytes, and checks the fingerprint as H of the committed genesis and each head as H of the committed record. It
    has no `ctr` or time to check and no clock, so it counts a `recovery.rotate` at once, at its `seq`: the old recovery
    key is revoked there and the new one valid from there; a `recovery.cancel` revokes the new key at its own `seq` and
    leaves the old one revoked. A record of an `asks.decide` batch moves the head and changes no key. A key revoked
    anywhere in the chain it fetched verifies nothing; a revocation the gate serves beside the chain counts only when it
    is signed as its own change, never from inside a batch of decisions.
    - An owner's answer: the `decision.page` leaf has exactly the fields of `proto.PAGE_KEYS` (`t`, `salt`, `ask`,
      `ask_sha256`, `body_sha256`, `to`, `heads_approvers`); its `ask` must be the kept `id`, its `ask_sha256` `h`,
      its `to.asker` the pinned asker, its `heads_approvers` the head the answer names, and its `body_sha256`
      `dhash({text})` of the text shown.
    - An automatic answer, failing closed on anything missing or unknown: `bind` verified under desk-core's key and
      `cosig` under the day signer's (the auto co-signer), both over the same `obj` of exactly the fields `ask`,
      `ask_sha256`, `at`, `body_sha256`, `k`, `to` and `v`, with `v: 1` and `k: "auto"`; `obj.ask` the kept `id`,
      `obj.ask_sha256` `h`, `obj.to.channel` `link`, `obj.to.asker` the pinned asker; `dhash({text})` of the text shown
      equal to `obj.body_sha256`; the flag's `person` equal to `obj.to.person`; the parse for `h`, with
      template intents only, whose `asker` is the pinned asker, whose `ask_lang` and `ask_tz` are the kept ask's `lang`
      and `tz`, and whose `cred_sha256` is this browser's key hash when it holds the key (a synced passkey may not); the
      day signer's `flag: false` with `auto: true`; and owner-signed switches, on, of one circle, covering every intent.
      And `draft` (Suslik's written answer, always: an automatic answer without it fails): verified under
      desk-llm-proxy's key with kind `draft`, `k: "draft"`, `kind: "answer"`, its `ask_sha256` `h`, its `asker` the
      pinned asker and its `text` the text shown, with no rows at all. It labels the answer as automatic. The page has no clock it trusts, so it checks nothing about `at`.
    - An answer that fails, or whose ask this browser never kept, is never shown: the page says it could not check
      it (`asker.unchecked`), or, with no pin at all, to open the invite link on this device (`asker.new_device`).
- **desk-core ← desk-gate** on `desk-core`:
  - `POST /v1/inbound {type: "ask", ask_id, asker, ask, assertion, received_at}`; desk-gate mints `ask_id` as `ak_`
    and 16 characters of upper-case base32 (80 random bits), the only form desk-core takes for a link ask;
  - `POST /v1/inbound {type: "register", asker, cred, cred_pub}`: `cred` is the credential id (base64url), the one each
    assertion's `cred` names; `cred_pub` the SEC1 key, whose hash (§7) desk-core computes itself;
  - `POST /v1/inbound {type: "cred_count", cred_sha256}`, exactly those two fields: a passkey sent a sign count that
    did not go up (§7), so its key may have been copied. Only the key hash, once per credential a day at most.
    desk-core flags that device with the time it heard it (`copied_at` on `GET /askers`) until the device is revoked
    or its asker invited again. It answers `{ok: true}`, also for a hash it does not know, which changes nothing;
    another field or a malformed hash is `400 bad_cred_count`;
  - `POST /v1/inbound {type: "held", asker, cred_sha256, n}`, exactly those four fields: how many asks desk-gate holds
    now for this device of this asker (below: a device the askers chain does not name yet), `n` an integer from 0 to
    20. Only the count: never a text, an id or a time. desk-gate queues it after each ask it holds, and after each round
    that sent or failed some of them, behind the asks it sent, so the last one desk-core takes is the count now.
    desk-core keeps it on the device's row in `GET /v1/asks`'s `to_confirm` (suslik/docs/API.md, "Asks"). It answers
    `{ok: true}`, also for a device it does not know, which changes nothing; another field, a malformed hash or a count
    out of range is `400 bad_held`;
  - The four notices below name the decision they are about in `C`: its envelope's commitment, or for an automatic
    answer the `dhash` of its bound `obj` (§10), hex, the same when desk-core queues that decision again. desk-core
    applies a notice only to the decision it holds under that `C`. One about an earlier decision of the ask, sent again
    because desk-core's answer to it was lost, changes nothing and gets `state: "unknown"`, so desk-gate stops sending
    it. Another field, or a `C` of another form, is a 400;
  - `POST /v1/inbound {type: "slot", ask, C, slot_at}`: desk-gate has stored an answer and will send it at `slot_at`
    (ms). An answer the owner signed goes at once: `slot_at` is the moment desk-gate stored it, and it is released on
    the gate's next pass (right after the outbound round that fetched it, and at the latest on its next 10-second
    tick). An automatic answer's is its digest's release moment. It queues this in the transaction that stores the
    answer. desk-core shows the owner no other time; until this arrives the decision has none. It answers
    `{ok, state: "queued" | "unknown"}`;
  - `POST /v1/inbound {type: "undone", ask, C}`: an `asks.undo` took back an answer desk-gate had stored, and it will not
    leave. For each answer it fetched desk-gate says exactly one of `sent`, `refused` and `undone`. After an undo
    desk-core holds the decision as `undoing` until it hears one of them, so the owner never reads "taken back" of an
    answer that went: `undone` or `refused` opens the ask again, and `sent` means the undo came too late. It answers
    `{ok, state: "undone" | "unknown"}`;
  - `POST /v1/inbound {type: "sent", ask, C}`: an answer or automatic answer passed its slot's check and is now the
    page's to show. desk-gate queues it in the transaction that releases the answer, so it goes once, and never for
    one taken back. desk-core then drops the ask's question, card and queued copy at once. It answers
    `{ok, state: "sent" | "unknown"}`;
  - `POST /v1/inbound {type: "refused", ask, C, code}`: an `answer` or `auto` item that did not leave. `code` is the
    senders' own code (such as `older_than_head`; `error` when the check itself failed), or `gate_` and the gate's
    reason as a slug (such as `gate_auto_off`) when the gate's own checks refused it, always `[a-z][a-z0-9_]{0,39}`.
    On a freshness code (`older_than_head`, `stale`, `below_heads_min`, `no_head`, `unknown_head`) desk-core fetches
    the rows, manifest and flag again and queues the same owner-signed decision (or automatic answer) at a new cursor,
    with no new signature, while the body still renders to the signed `body_sha256` and `preview_sha256` (for an
    automatic answer: the same switches and body, `flag.auto: true`), at most three times per ask, each logged. On
    `gate_heads_min` and `gate_heads_min_ahead_of_the_chain` (the direct path's `heads.min`, above) it does the same,
    but only once the fetched slices come from other heads than the refused copy's (for an answer without slices: once
    the chains have moved), and these rounds count towards nothing. Until then the decision stays `queued` and waits,
    with `payload.waits` naming the components it waits for (the signers behind the chains, or `desk-core` when its
    chain lacks the record); the app reads them as `decided.waits_for`. An undo ends the wait at once, and the end of
    the ask ends it with the event `changed`. Any
    other code, or a body that would differ, voids the decision: the ask is open again with a fresh card and the
    owner gets the event `changed`. The code `asker_suspended` is a hold, not a void: the gate sends it when it holds
    an item back because its asker is suspended (§7.2), and desk-core keeps the decision (state `suspended`) and
    queues the same item again once the owner lifts the suspension, while its copy is kept. A second copy of an
    answer desk-gate already holds or has sent (the same `C`) is acknowledged with no notice. It answers
    `{ok, state: "reissued" | "waiting" | "held" | "changed" | "unknown"}`. The asker sees
    nothing of it: the ask stays as any unanswered ask does on the page, and a later item for it is checked afresh.
    The gate sends it from two places: when it fetches the item, and at the item's slot (or release moment). An item
    that passed at the fetch is stored but not shown; when its slot comes, on the gate's own clock, the gate runs its
    own checks and the senders' check again, against the chains as they are then and the slot's time. The day
    signer's heads, the ask and the senders' ledger stay as they were at the fetch, and the item's own ledger row
    is left out. So Stop all, a revoked asker, device or approver key, a narrowed circle, a switch turned off, or
    rows past their `not_after` (home midnight) all hold it back. So does the ask's close: an ask closes on the
    gate's clock unless an answer went first, so an item whose slot (or moment) falls at or after `close_at` is
    refused at the fetch, and one whose slot's check runs only after it is refused there (`gate_closed`). One that fails is taken back in one transaction:
    its stored answer, its ledger row and the senders' record of it. Then this notice goes. If the chains cannot be
    read at the slot, it waits for them and nothing is refused;
  - desk-gate sends these in order and stops at the first failure (desk-core down, 5xx, 408 or 429), and drops an
    item desk-core answers with any other 4xx, so one it can never take holds up nothing behind it. An `ask` so
    dropped has failed: its text goes, and `GET /v1/asks` shows it as `failed` (`why: "refused"`), never as waiting;
  - desk-gate sends an `ask` only from a device the askers chain names for that asker (`asker.pending` or
    `asker.confirm`), as desk-core takes no other. One from a device registered but not named yet is held in desk-gate
    (`held` on `GET /v1/asks`) and joins the queue, with its own `received_at`, once the chain names the device. One
    still held an hour before its assertion is too old for desk-core (`ask_ttl` after its `ts`) has failed
    (`why: "not_checked"`). Held asks count toward the queue's cap, and one asker may have at most 20 held at once:
    past either, `POST /v1/asks` answers `503 {"error":"busy"}`;
  - `GET /v1/outbound?after=<cursor>&wait=<s>` is a long poll of the items of §10, `close`, `nonce`, `narrow` and `withdraw`:
    `{items: [{cursor, item}], cursor}`, cursors being integers; the gate keeps the last one and asks after it.
    Asking after `N` acknowledges every item up to `N`, so desk-gate moves its cursor past an item in the same
    transaction that stores the item for its slot or queues its refusal notice. Any other item is safe to apply
    twice. A crash before that commit fetches the item again; one after it never does. A failing database stops
    the round where it is. desk-core then deletes the acknowledged items' clear text, except an answer that a stale
    refusal could still re-queue (until desk-gate has told its slot and that has passed by 15 minutes). No item's clear text is kept longer than
    two days, acknowledged or not.
  - `withdraw` is `{type: "withdraw", ask, C}`. The day signer has flagged a day that the answer `C` tells since the owner
    signed it, and his signature does not say `flagged: true` (or it is an automatic answer). Because the slot's check
    keeps the signer's head as it was at the fetch, desk-core asks for the answer back: once, and only when the store
    holds a valid statement of the signer's newest run over the same days with `flag: true`. Nothing else is a reason:
    not the same statement signed again, not a missing one. If desk-gate still holds `C`, it takes it back as at a refusal and sends `refused` with
    `gate_withdrawn`, and the card is in front of the owner again (`changed`). If `C` has gone, or another answer is
    there, nothing happens. Like every item it can be applied twice. A change that the day signer has not seen yet (it
    runs at least every 15 minutes) is not caught.
- **desk-core ← gateway** on `desk`: `/v1/<route>` for each owner route of the circles design §14.1, behind the
  gateway's bearer. Request and response bodies pass through unchanged.
- **desk-core → its federation module** (`frontdesk/peers.py`, mounted by `core_routes.mount_peers`): the module's
  answer hand-off. `send_answer(ctx, item)` takes a peer's answer item once per `item.decision.C` and answers a repeat
  as it answered the first: `{id, send_at}`, `send_at` in epoch ms. Sent means exactly that answer, whatever happened to
  an earlier attempt; the module writes `peer.answer.sent` into the audit once, with it. What it raises, as status and
  code:
  - final, recorded at once: `400 bad_item` (not an answer, not a send, no body, no 64-hex `C`), `404 no_peer_ask`,
    `409 template_to_peer`, `400 bad_request`, `403 refused` (no open ask, answered or closed, the peer not bound or
    revoked, the decision does not verify), `403 signer_refused` (fed-signer's own checks refused the co-signature);
  - a hold, kept by its code: `409 asker_suspended`, as above, handed over again once the owner lifts the suspension;
  - temporary, tried again: `503 signer_unreachable` (fed-signer not reached or its answer not read: it may have
    co-signed the frame, but nothing was queued), `503 unreachable` (federation not reached or timed out), `502 internal`
    and `502 unauthorized` (federation's 500 and 401).

  A repeat is the same frame at every step, so an answer goes once or not at all:
  - the module keeps one frame id per `C`, whatever the attempts before came to;
  - federation notes the frame (its id, peer, ask, body and minute) before it asks fed-signer. A frame id it has queued
    gets its first reply again, also after the ask closed, before any other check; the same id for another peer, ask or
    body is refused. It keeps this for 14 days, beside the MLS secrets and, like them, outside the backup;
  - fed-signer gives the same decision the same co-signature again for the very same signed bytes, through every check
    anew (Stop all, the approval's age and keys, the binding, the suspension). Anything else stays
    "approval already used". A Stop all refuses every answer (`stopped`), first, as the senders do (§10).
- **federation → desk-core**, the module's receive loop (`GET /v1/receive`, then `POST /v1/ack`): `received_at` is in
  epoch ms. An item desk-core fails on is set aside in the module's own store, acknowledged, and tried again after 5
  seconds, doubling to an hour, for 14 days; the items after it are handled meanwhile. federation's other times
  (`send_at`, `paired_at`, `expires`, a card's `at`) are in epoch seconds: the module gives `send_at` on in ms, and the
  owner's routes say the unit of each (suslik/docs/API.md, "Connected Susliks").
- **desk-llm-proxy ← desk-llm** on `desk-llm`: `POST /v1/parse {text_obj, signature}`, where `signature` is the asker
  assertion, the owner's `preview` envelope or a peer's co-signed frame. It returns `{obj, sig, by}` (the parse). The
  proxy serves each signed ask once, one parse and two translations, and answers 409 `served` after that. What counts
  is the ask that was signed, never its text: two people may ask the same question, one person may ask it twice, and a
  preview may be repeated under a new signature. An ask of any kind signed longer ago than the ask TTL, or more than 5
  minutes ahead, is refused, so the record may forget it then. Its record names an ask by
  `hex(H("suslik-served-ask-v1" ‖ 0x00 ‖ dCBOR([kind, …])))` over what was signed: `["assertion", cred_sha256, gate_nonce, ts, ask_sha256]`, `["preview", key,
  id, ask_sha256]` (the envelope's `key` and `id`), or `["peer", hex(H(co-signed input))]` (§10). Never over signature
  bytes, since one message can have a second valid signature.
- **The keyring → desk-export** (phase 5) runs on a Unix socket, `DATA_DIR/circles/keyring-sock/desk-export/kr.sock`,
  with a token file beside it: `POST /v1/unwrap {items: [{ref, envelope}]}` returns `{items: [{ref, data} | {ref,
  error}]}`. A ref is `edge:<uuid>` or `episode:<uuid>`. desk-export exports no item the keyring refuses, and never
  holds a contour key.
- **desk-llm-proxy ← desk-llm** on `desk-llm`: `POST /v1/draft {text_obj, signature, rows, manifest, hisdays,
  parse}`: the same signed ask (an asker's or a peer's; an owner preview is refused, `asker`), the rows desk-core read
  for it from the release store (`[{obj, sig, by}]`, at most 200), the person's day manifest and the his-days
  statement (each `{obj, sig, by}` or null), and `parse`: null, or the proxy's own signed parse of this very ask and
  asker (a link ask's, never one the owner substituted), whose intents pick the circle that answers it by itself
  (`sender.draft_policy`): the draft is then written from that circle's own policy, never more than the union. A
  parse not signed by the proxy, or for another ask or asker, is refused (403 `parse`) before the model is asked. It
  returns `{obj, sig, by}` (the draft, §9). It answers 409 `served` for a second draft of
  the same ask from the same facts and 409 `drafts` after 3 drafts of one ask, 503 `provider` when the model gave no
  answer (that try is not counted), 403 with the code of any other refusal. Its record names a draft by
  `served_name("draft", <the ask's served name>, context_sha256)` and keeps the count under `served_name("drafts",
  <the ask's served name>)`.
- **desk-core → desk-llm** on `desk-llm`: `POST /v1/parse` and `POST /v1/draft` with the same bodies. desk-llm forwards
  each to the proxy in a fresh worker per request.

## 13. Owner texts, bodies and invite links (added with desk-core)

- **`body_sha256`** and `preview_sha256` are §10's `dhash({"text": T})` over the canonical text.
- **Text leaves.** An envelope whose only leaf is `{t: "text", salt, sha256}` signs one text without making a record:
  - op `preview`: `sha256` is the `ask_sha256` (§7) of the canonical ask `{text, owner_only: false, lang, tz}` the
    owner typed for "What would Dana get for…?". desk-llm-proxy accepts it in place of an asker assertion; nothing
    else accepts op `preview`.
  - op `draft.check` (deprecated, old app builds only): `sha256` is the `body_sha256` (§10) of an owner-written body
    in canonical form, posted to `POST /v1/asks/:id/check`. There is no draft check any more: desk-core verifies the
    leaf, and at once signs a `proceed` verdict (§9) over that body with the draft-check component key, which stays
    pinned in the genesis for this alone (desk-core mounts `keys/draft-check/` read-only). `GET /v1/asks/:id/check`
    returns it, so an old build that verifies it against the pinned key goes on to post its decision; without the
    key the check says `failed`. The decision does not depend on it (§10: `check` and `second` are ignored), and new
    builds post the decision directly. A text posted this way marks the card as one he is writing on for 30 minutes
    (`writing`): it is not drafted again meanwhile, and its automatic answer waits.
- **The invite link** is `https://<asker host>/#i=<asker id>&t=<token>&f=<fingerprint>`: the 128-bit invite token
  (base64url), and the genesis fingerprint (hex). `asker.invite` binds only `token_sha256` = hex(H(token bytes)), so
  no server ever holds the token.
- **The enrolment QR** is the text `suslik-genesis:v1:<secret as typed_code>:<components hash>`, where the
  components hash is hex(H(dCBOR({name: pub}))) over every component the login published. On the typed path the app
  checks the components the server shows against `mac` = base64url(HMAC-SHA256(secret, `"suslik-components-v1"` ‖
  dCBOR(components))).
- **The ops' bodies** of every chain, and which owner route takes each, are listed in suslik/docs/API.md, "Circles:
  asks, approval, circles, askers", section "Ops".

## 14. The devices' key-agreement keys and the wrapped audit keys

**Key-agreement keys.** Each approver device has, beside its signing key, an X-Wing key pair (§6) that it makes itself.
It keeps the 32-byte seed wrapped by a hardware key (the Secure Enclave; on Android a Keystore key), as it keeps the
audit seeds. `agree_pub` is the public key, base64url of 1216 bytes, and `agree_sha256` = hex(H(those bytes)).

**Wraps.** A device's wrap is `seal(agree_pub, "device", dCBOR({audit_seeds: [hex]}))`, and a recovery key's is
`seal(recovery_pub, "audit", …)` of the same plaintext, with the seeds oldest first. The wraps of one record are:

```
wraps = {v: 1, devices: {<key id>: wrap}, recovery: {<hex(H(recovery_pub's bytes))>: wrap}}
wraps_sha256 = hex(H(dCBOR(wraps)))
```

| Record | `devices`: exactly | Seeds in each | `recovery`: exactly |
|---|---|---|---|
| `approver.add` | the new device | all the signer holds | none |
| `approver.revoke` | every device still an approver, provisional ones too, but not the target and no suspended device | the new one | a pending rotation's key, or the one in force when none is pending: all seeds, the new one last |
| `recovery.rotate` | the same, but no device the old recovery key added | the new one | the new recovery key: all seeds, the new one last |
| `recovery.cancel` of a rotation | as for a revocation, with no target | the new one | the recovery key in force: all seeds, the new one last |
| `recovery.cancel` of a revocation | its target, which got no wrap while it was suspended | all the signer holds | none |

- **A lost key file.** A device already on the chain whose key desk-core can't read, or whose bytes don't match its
  `agree_sha256`, may be left out of `devices`, so that a lost file never keeps a stolen device in. A wrap for it is
  taken too. The app keeps the last verified copy of every `agree_pub` and wraps from that; without one it signs
  without the device, and says that the device won't read new items until it is added again. A new device's own wrap
  (`approver.add`) is never left out.
- **The new key.** The signer of an `approver.revoke`, a `recovery.rotate` or a rotation's cancel draws a new 32-byte seed; `audit_pub` is its
  public key. It keeps the seed itself, also when no wrap in the record is for it.
- **A device the old recovery key added** is one its `approver.add` was signed by that key, or by such a device while
  that device was provisional (`Approver.via`). One added by such a device after its 72 hours counts as any other.
- **A cancelled rotation's** audit key never comes into force. Its seed stays in the lists; nothing is sealed to it.
- **Where they are.** The chain holds only the hashes. The bytes sit in `devices/<sha256>.bin` (a key's 1216 bytes, or
  `dCBOR(wraps)`), which desk-core alone mounts, and which is backed up. The genesis devices' keys are written there by
  the login, before the genesis that names them. desk-core serves them only to the owner's devices
  (`GET /v1/approvers/audit-keys`). No other reader sees a wrap or a key-agreement key.
- **What desk-core checks** before it appends such a record, at the state it appends to: the hashes, that every key is
  an X-Wing public key, that `devices` and `recovery` hold exactly the entries above, and that each wrap has the size of
  the list it must hold. Else 422 `bad_wraps`, and nothing is appended. It cannot open a wrap.
- **An `approver.revoke` names the newest approvers record** in its `heads`, else 409 `heads` and nothing is appended.
  desk-core alone asks for this; no reader of a chain does.
- **What an app checks** before it uses them: each hash against the signed record; that its own wrap opens; and that the
  new seed's public key is the record's `audit_pub`. If one fails, it says so and keeps the seeds it has.
- **Once a rotation is pending, the old recovery key gets nothing new**, since it may be the leaked one. So a recovery
  with the old code during those 24 hours doesn't open what was sealed since a revocation made in them. The next new
  audit key ends that: a cancel's wrap gives the old code every seed again, and a cancelled key opens nothing sealed
  after the cancel.

Vectors: `vectors/devices.json` (every kind of record above with its files, and who holds which seed after it) and
`vectors/approvers-fold.json` (the audit key in force and the devices to wrap for after every step).

**Adding a device.**
- **The relay.** The new device makes its approver key (P-256, signing) and its key-agreement key. It shows a fresh
  128-bit secret as a typed code (§4) or QR, and posts `POST /api/v1/approvers/pending {pub, agree_pub, mac}`, where
  `mac` = base64url(HMAC-SHA256(secret, "suslik-approver-v1" ‖ dCBOR({pub, agree_pub}))).
- **The enrolled device** types or scans the code, fetches the entry, checks `mac`, shows both fingerprints for
  comparison, and signs `approver.add`, which it posts with `agree_pub` and `wraps` beside it. It then posts the pins
  with `POST /api/v1/approvers/pending/pins {pins: {fingerprint}, mac}`, where `mac` = HMAC(secret, "suslik-pins-v1" ‖
  dCBOR(pins)), and the new device reads them back with `GET`. The gateway and desk-core only relay, and each entry
  expires after 15 minutes, single use.
- **Recovery blob pins** are `{components: hex(H(dCBOR(genesis.components))), recovery_pub}`, not the genesis
  fingerprint, which would be circular because the genesis carries `blob_sha256`.
