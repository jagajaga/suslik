# SPDX-License-Identifier: AGPL-3.0-only
"""Writes frontdesk/vectors/*.json: the shared test vectors every implementation of frontdesk/PROTOCOL.md checks
itself against (the apps, the asker page, the gateway, federation). Invented values only.

    python3 frontdesk/make_vectors.py            # rewrite the vectors
    python3 frontdesk/make_vectors.py --check    # exit 1 if they would change (CI: tests/test_frontdesk_proto.py)

Everything deterministic is pinned byte for byte. ECDSA and HPKE are randomised, so their vectors carry one output
made once, which every implementation must accept, and tampered copies it must refuse; regenerating keeps the old
randomised outputs unless the deterministic parts under them changed."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402

import chains as CH  # noqa: E402
import proto as P  # noqa: E402

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vectors")


def det(label: str, n: int = 32) -> bytes:
    """Deterministic 'random' bytes for vectors."""
    return hashlib.sha256(b"suslik-vectors:" + label.encode()).digest()[:n]


def key(label: str) -> ec.EllipticCurvePrivateKey:
    scalar = int.from_bytes(det("key:" + label), "big") % (2 ** 255) + 1
    return ec.derive_private_key(scalar, ec.SECP256R1())


def pad(label: str):
    return lambda n: [det(f"pad:{label}:{i}") for i in range(n)]


def b64(label: str, n: int = 16) -> str:
    return P.b64u(det(label, n))


def old(name: str) -> dict:
    try:
        with open(os.path.join(OUT, name), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def keep_sig(prev: dict, msg_hex: str, make):
    """Reuse a randomised output made before if what it covers is unchanged."""
    if prev.get("msg_hex") == msg_hex and prev.get("sig"):
        return prev["sig"]
    return make()


def dcbor_vectors() -> dict:
    ok = [None, True, False, 0, 23, 24, 255, 256, 65535, 65536, 4294967296, -1, -24, -25, 2 ** 53 - 1, -(2 ** 53 - 1),
          "", "a", "Zürich ✓", "😀", [], [1, [2, 3]], {}, {"b": 1, "a": 2, "aa": 3},
          {"heads": {"askers": "00" * 32}, "op": "policy.set", "ts": 1765700000000}]
    bad = [{"why": "a float", "json": "1.5"}, {"why": "an integer past 2^53", "json": str(2 ** 53)},
           {"why": "a duplicate key", "json": '{"a":1,"a":2}'}]
    bad_cbor = [{"why": "a byte string", "cbor_hex": "4100"}, {"why": "indefinite length", "cbor_hex": "9fff"},
                {"why": "unsorted keys", "cbor_hex": "a2616201616102"}, {"why": "a long form of a small int",
                                                                         "cbor_hex": "1817"},
                {"why": "trailing bytes", "cbor_hex": "0000"}]
    return {"about": "dcbor(json) must equal cbor_hex; the bad ones must be refused, both ways",
            "ok": [{"json": v, "cbor_hex": P.dcbor(v).hex()} for v in ok], "bad_json": bad, "bad_cbor": bad_cbor}


def keys_vectors() -> dict:
    out = []
    for name in ("phone", "mac", "recovery", "desk-core"):
        k = key(name)
        pub = P.pub_of(k)
        out.append({"name": name, "priv_scalar_hex": f"{k.private_numbers().private_value:064x}", "pub": pub,
                    "key_id": P.key_id(pub)})
    return {"about": "P-256; pub = base64url(SEC1 uncompressed); key_id = hex(sha256(SEC1))[:32]", "keys": out}


HEADS = {"approvers": "a1" * 32, "askers": "b2" * 32, "release": "c3" * 32, "changes": "d4" * 32}


def env_for(op: str, k, n: int = 1) -> dict:
    return {"salt": b64(f"salt:{op}"), "id": det(f"id:{op}", 10).hex(), "op": op, "ts": 1765700000000,
            "nonce": b64(f"nonce:{op}"), "key": P.key_id(P.pub_of(k)), "ctr": n, "heads": dict(HEADS)}


def envelope_vectors() -> dict:
    prev = {c["name"]: c for c in old("envelope.json").get("cases", [])}
    phone = key("phone")
    cases = []
    # one change: a single leaf
    leaf = {"t": "change", "salt": b64("leaf:policy"), "chain": "release", "op": "policy.set", "obj": "tc_aaaaaaaa",
            "base_version": 2, "body": {"intents": {"availability": "free_busy_day"}, "contours": ["ct_bbbbbbbb"]}}
    cases.append(("one change", env_for("policy.set", phone), [leaf]))
    # a decision: two leaves per decision, two decisions
    to = {"channel": "link", "asker": "as_aaaaaaaa", "person": "pp_aaaaaaaa"}
    leaves = []
    for j in range(2):
        page = {"t": "decision.page", "salt": b64(f"leaf:page{j}"), "ask": f"ak_{'q' * 7}{j}",
                "ask_sha256": f"{j + 1:02x}" * 32,
                "body_sha256": f"{j + 5:02x}" * 32, "to": to, "heads_approvers": HEADS["approvers"]}
        sender = {"t": "decision.sender", "salt": b64(f"leaf:sender{j}"), "ask": page["ask"],
                  "ask_sha256": page["ask_sha256"], "do": "send", "kind": "template",
                  "card_sha256": f"{j + 9:02x}" * 32, "to": to, "body_sha256": page["body_sha256"],
                  "preview_sha256": f"{j + 7:02x}" * 32, "page_leaf": P.leaf_hash(page).hex()}
        leaves += [page, sender]
    cases.append(("a batch of two decisions", env_for("asks.decide", phone, 7), leaves))
    # one card's decision (asks.decide1) with its Remember: page 0, sender 1, then the change leaf
    page, sender = leaves[0], dict(leaves[1], widen=None)
    widen = {"t": "change", "salt": b64("leaf:widen"), "chain": "release", "op": "policy.widen",
             "obj": "widen:pp_aaaaaaaa:whereabouts", "base_version": 0,
             "body": {"person": "pp_aaaaaaaa", "intent": "whereabouts", "contour": None, "precision": "city",
                      "from_ask": sender["ask"], "once": False, "void": False}}
    sender["widen"] = P.leaf_hash(widen).hex()
    cases.append(("one card's decision with its change leaf", env_for("asks.decide1", phone, 8),
                  [page, sender, widen]))
    out = []
    for name, env, lv in cases:
        hs = [P.leaf_hash(x) for x in lv]
        root, paths = P.merkle(hs, pad(name))
        msg = P.envelope_message(env, root)
        sig = keep_sig(prev.get(name, {}), msg.hex(), lambda: P.sign_raw(phone, msg))
        assert all(P.verify_leaf(env, x, i, p, sig, P.pub_of(phone)) for i, (x, p) in enumerate(zip(lv, paths)))
        out.append({"name": name, "env": env, "C_hex": P.commitment(env).hex(), "label": P.label_for(env["op"]).decode(),
                    "leaves": [{"leaf": x, "leaf_hash": h.hex(), "index": i, "path": p}
                               for i, (x, h, p) in enumerate(zip(lv, hs, paths))],
                    "root_hex": root.hex(), "msg_hex": msg.hex(), "pub": P.pub_of(phone), "sig": sig,
                    "tampered": [
                        {"why": "another ts", "env_patch": {"ts": env["ts"] + 1}},
                        {"why": "another heads.approvers", "env_patch": {"heads": {**HEADS, "approvers": "a2" * 32}}},
                        {"why": "another leaf body", "leaf0_patch": {"salt": b64("other salt")}},
                        {"why": "index off by one", "index0": 1},
                    ]})
    return {"about": "C = sha256(dcbor(env without heads.approvers)); leaf hash = sha256(0x00 ‖ dcbor(leaf)); inner = "
                     "sha256(0x01 ‖ L ‖ R); depth 8, padding listed nowhere (random in real use, fixed here); "
                     "msg = label ‖ C ‖ heads.approvers ‖ root; sig = ECDSA P-256 SHA-256 raw r||s over msg. Every "
                     "leaf must verify with its path; every tampered variant must fail.",
            "cases": out}


def component_vectors() -> dict:
    prev = old("component.json")
    k = key("desk-core")
    obj = {"ask": "ak_qqqqqqq0", "state": "open", "parts": [{"intent": "availability", "precision": "free_busy_day"}]}
    msg = P.component_message("desk-core", "card", obj)
    sig = keep_sig(prev, msg.hex(), lambda: P.component_sign(k, "desk-core", "card", obj))
    return {"about": "msg = 'suslik-<component>-<kind>-v1' ‖ sha256(dcbor(obj)); raw r||s", "component": "desk-core",
            "kind": "card", "obj": obj, "msg_hex": msg.hex(), "pub": P.pub_of(k), "sig": sig}


def seal_vectors() -> dict:
    prev = old("seal.json")
    seed = det("audit-seed")
    pub = P.xwing_pub(seed)
    pt = "Dana asked about the 3rd: sealed for the audit".encode()
    sealed = prev.get("sealed") if prev.get("pub") == pub and prev.get("plaintext") == pt.decode() else None
    if not sealed:
        sealed = P.seal(pub, "audit", pt)
    assert P.open_sealed(seed, "audit", sealed) == pt
    return {"about": "HPKE base mode, KEM X-Wing (MLKEM768-X25519, 0x647a), HKDF-SHA256, AES-256-GCM; info = "
                     "'suslik-seal-<purpose>-v1', aad empty; sealed = base64url(enc ‖ ct). Private key = 32-byte seed; "
                     "SHAKE256(seed, 96): [0:64] ML-KEM-768 d‖z, [64:96] X25519; pub = mlkem_pk(1184) ‖ x25519_pk(32)",
            "seed_hex": seed.hex(), "pub": pub, "purpose": "audit", "plaintext": pt.decode(), "sealed": sealed}


def asker_vectors() -> dict:
    ask = {"text": "Is Alex free on the 9th in the evening?", "owner_only": False, "lang": "en",
           "tz": "Europe/Lisbon"}
    ah = P.ask_sha256(ask)
    gate_nonce = b64("gate-nonce")
    cred = P.pub_of(key("dana-passkey"))
    nonce = b64("confirm-nonce", 8)
    secret = det("enrol", 16)
    return {"ask": ask, "ask_sha256": ah, "ask_cbor_hex": P.dcbor(ask).hex(),
            "webauthn": {"gate_nonce": gate_nonce, "ts": 1765700000000,
                         "challenge_b64u": P.b64u(P.webauthn_challenge(gate_nonce, 1765700000000, ah))},
            "confirm": {"cred_pub": cred, "cred_hash": P.hx(P.unb64u(cred)), "asker": "as_aaaaaaaa", "nonce": nonce,
                        "code": P.confirmation_code(cred, "as_aaaaaaaa", nonce)},
            "typed_code": {"secret_hex": secret.hex(), "code": P.typed_code(secret)}}


def chain_vectors() -> dict:
    """A tiny circles directory: a genesis and one record in each of approvers and release."""
    prev = old("chain.json")
    with tempfile.TemporaryDirectory() as d:
        phone, mac, rec = key("phone"), key("mac"), key("recovery")
        comps = {"desk-core": P.pub_of(key("desk-core"))}
        g = {"v": 1, "approvers": [{"key": P.key_id(P.pub_of(phone)), "pub": P.pub_of(phone), "kind": "hardware",
                                    "agree_sha256": P.agree_sha256(P.xwing_pub(det("phone-agree")))},
                                   {"key": P.key_id(P.pub_of(rec)), "pub": P.pub_of(rec), "kind": "recovery"}],
             "audit_pub": P.xwing_pub(det("audit-seed")), "recovery_pub": P.xwing_pub(det("recovery-seed")),
             "components": comps, "blob_sha256": "e5" * 32, "ts": 1765700000000, "salt": b64("gsalt"),
             "hmac": ""}
        secret = det("enrol", 16)
        g["hmac"] = P.genesis_mac(secret, g)
        graw = P.dcbor(g)
        CH.write_atomic(os.path.join(d, "anchor", "genesis.cbor"), graw)
        for c in P.CHAINS:                              # as scripts/stack-init.py makes them
            os.makedirs(os.path.join(d, "log", c))
        gh = P.fingerprint(graw)
        heads = {c: gh for c in P.CHAINS}
        old_recs = prev.get("records", [])
        records = []

        def add(chain, op, obj, body, signer, ctr, name):
            env = {"salt": b64(f"csalt:{name}"), "id": det(f"cid:{name}", 10).hex(), "op": op,
                   "ts": 1765700000000 + ctr, "nonce": b64(f"cnonce:{name}"), "key": P.key_id(P.pub_of(signer)),
                   "ctr": ctr, "heads": dict(heads)}
            leaf = {"t": "change", "salt": b64(f"cleaf:{name}"), "chain": chain, "op": op, "obj": obj,
                    "base_version": 0, "body": body}
            root, paths = P.merkle([P.leaf_hash(leaf)], pad(name))
            msg = P.envelope_message(env, root)
            o = next((r for r in old_recs if r.get("name") == name and r.get("msg_hex") == msg.hex()), None)
            sig = o["sig"] if o else P.sign_raw(signer, msg)
            signed = {"env": env, "leaves": [{"leaf": leaf, "index": 0, "path": paths[0]}], "sig": sig}
            r = CH.append(d, signed)[0]
            heads[chain] = r.hash
            raw = open(CH.record_path(d, chain, r.seq), "rb").read()
            records.append({"name": name, "msg_hex": msg.hex(), "sig": sig, "cbor_hex": raw.hex(),
                            "committed_hex": P.dcbor(CH.committed(P.dcbor_decode(raw))).hex(), "hash": r.hash})

        add("approvers", "approver.add", P.key_id(P.pub_of(mac)),
            {"key": P.key_id(P.pub_of(mac)), "pub": P.pub_of(mac), "kind": "hardware",
             "agree_sha256": P.agree_sha256(P.xwing_pub(det("mac-agree"))), "wraps_sha256": P.hx(det("mac-wraps"))},
            phone, 1, "add mac")
        add("release", "policy.set", "tc_aaaaaaaa", {"intents": {"availability": "segments"}}, mac, 1, "policy by mac")
        st = CH.verify(d)
        return {"about": "anchor/genesis.cbor and log/<chain>/<seq>.cbor; head = sha256 of the newest record's "
                         "committed form (committed_hex: the record with env replaced by C, key, op and "
                         "heads_approvers; no time or counter), or of the genesis while a chain is empty; every "
                         "reader replays from the genesis. The fingerprint (shown by the apps, pinned by an invite link's f= and by "
                         "the asker page) is sha256 of genesis_committed_hex: the genesis with ts and salt replaced "
                         "by C = sha256(dCBOR({salt, ts})), never of genesis_hex",
                "genesis_hex": graw.hex(), "genesis_committed_hex": P.dcbor(P.genesis_committed(g)).hex(),
                "fingerprint": st.fingerprint,
                "short_fingerprint": P.short_fingerprint(st.fingerprint), "enrol_secret_hex": secret.hex(),
                "records": records, "heads": st.heads,
                "valid_keys": sorted(st.valid_keys())}


def devices_vectors() -> dict:
    """The devices' key-agreement keys and the wrapped audit keys (PROTOCOL.md §14): one invented owner's approvers
    chain with every kind of record that carries wraps, the files beside each, and who holds which audit key after it.
    Each set of wraps passes desk-core's check (devices.wraps_row). HPKE is randomised, so a wrap made before is kept
    while its key, purpose and seeds are unchanged."""
    import devices as DV
    import release_vectors as RV
    import release_world as RW
    HOUR, DAY = 3600_000, 24 * 3600_000
    kept = {(w["to"], w["purpose"], tuple(w["seeds"])): w["wrap"] for w in old("devices.json").get("wraps", [])}
    wraps_out, steps = [], []
    with tempfile.TemporaryDirectory() as d:
        w = RW.World(d, label="devices")
        # each invented device's keys, made the first time a step names it
        keys = RV._Labelled(lambda n: RW.key(f"devices:{n}"), phone=w.phone, recovery=w.recovery)
        kid = RV._Labelled(lambda n: P.key_id(P.pub_of(keys[n])))
        agree = RV._Labelled(lambda n: RW.det(f"devices:agree:{kid[n]}"))
        seeds = [RW.det("devices:audit")]                                            # A0, the genesis's
        rec_seed = {"recovery": RW.det("devices:rseed"), "recovery2": RW.det("devices:rseed2"),
                    "recovery3": RW.det("devices:rseed3")}
        held = {"phone": [0], "recovery": [0]}

        def wrap(to, seed, purpose, which):
            pub, names = P.xwing_pub(seed), [f"A{i}" for i in which]
            sealed = kept.get((to, purpose, tuple(names)))
            try:                                      # kept only while it still opens to the same seeds
                ok = sealed is not None and P.open_seeds(seed, purpose, sealed) == [seeds[i] for i in which]
            except Exception:                         # noqa: BLE001 - made under another key: made again
                ok = False
            if not ok:
                sealed = P.seal_seeds(pub, purpose, [seeds[i] for i in which])
            wraps_out.append({"to": to, "purpose": purpose, "seeds": names, "wrap": sealed})
            return sealed

        def step(what, at, op, by, obj, body, devices, full, recovery=(), target=None):
            everything = list(range(len(seeds)))
            files = {"v": 1, "devices": {kid[n]: wrap(n, agree[n], "device", everything if full else everything[-1:])
                                         for n in devices},
                     "recovery": {P.hx(P.unb64u(P.xwing_pub(rec_seed[n]))): wrap(n, rec_seed[n], "audit", everything)
                                  for n in recovery}}
            body = {**body, "wraps_sha256": P.dhash(files)}
            st = w.state()
            CH.settle_rotations(st, at)
            DV.wraps_row(d, st, kid[by], op, body, files, at)                        # what desk-core checks
            signed = w.sign_leaves(w.envelope(op, keys[by], ts=at), [w.change("approvers", op, obj, body)], keys[by])
            r = CH.append(d, signed)[0]
            for n in devices:
                held[n] = sorted({*held.get(n, []), *(everything if full else everything[-1:])})
            for n in recovery:
                held[n] = everything
            with open(CH.record_path(d, "approvers", r.seq), "rb") as f:
                raw = f.read()
            after = w.state()
            steps.append({"what": what, "op": op, "by": by, "ts": at, "record_hex": raw.hex(),
                          "agree_pub": P.xwing_pub(agree[target]) if op == "approver.add" else None, "wraps": files,
                          "audit_pub_now": P.hx(P.unb64u(after.effective_audit_pub(at))),
                          "audit_pub_a_day_later": P.hx(P.unb64u(after.effective_audit_pub(at + DAY))),
                          "held": {n: [f"A{i}" for i in v] for n, v in held.items()}})
            return r.seq

        def add(what, at, by, new):
            step(what, at, "approver.add", by, f"approver:{kid[new]}",
                 {"key": kid[new], "pub": P.pub_of(keys[new]), "kind": "hardware",
                  "agree_sha256": P.agree_sha256(P.xwing_pub(agree[new]))}, [new], True, target=new)

        def new_seed():
            seeds.append(RW.det(f"devices:audit:{len(seeds)}"))
            return P.xwing_pub(seeds[-1])

        def revoke(what, at, by, target, devices, recovery):
            return step(what, at, "approver.revoke", by, f"approver:{kid[target]}",
                        {"key": kid[target], "audit_pub": new_seed()}, devices, False, recovery)

        t = RW.NOW
        add("the phone adds the mac: every audit key, wrapped to it", t, "phone", "mac")
        add("the phone adds the tablet", t + HOUR, "phone", "tablet")
        revoke("the phone revokes the tablet: A1 to the phone, the mac and the recovery key, not to the tablet",
               t + 2 * HOUR, "phone", "tablet", ["phone", "mac"], ["recovery"])
        step("the recovery key rotates to recovery2: A2 waits a day with it, and goes to the new recovery key only",
             t + 3 * HOUR, "recovery.rotate", "recovery", "recovery",
             {"new": {"key": kid["recovery2"], "pub": P.pub_of(keys["recovery2"])},
              "recovery_pub": P.xwing_pub(rec_seed["recovery2"]), "audit_pub": new_seed(),
              "blob_sha256": P.hx(b"an invented blob")}, ["phone", "mac"], False, ["recovery2"])
        add("the phone adds the ipad while the rotation is pending: A2 is in its list", t + 4 * HOUR, "phone", "ipad")
        revoke("the phone revokes the ipad while the rotation is pending: A3 to the pending recovery key only, not to "
               "the old one, and in force from now on, after the rotation too", t + 5 * HOUR, "phone", "ipad",
               ["phone", "mac"], ["recovery2"])
        add("recovery2, in force after a day, adds a found device", t + 28 * HOUR, "recovery2", "found")
        seq = revoke("recovery2 revokes the mac, enrolled more than 72 hours ago: it waits, and the mac, suspended, "
                     "gets no A4", t + 80 * HOUR, "recovery2", "mac", ["phone", "found"], ["recovery2"])
        step("the phone cancels that revocation: the mac gets every audit key, A4 with them", t + 81 * HOUR,
             "recovery.cancel", "phone", "recovery", {"seq": seq}, ["mac"], True)
        seq = step("recovery2 rotates to recovery3: A5, and none to the found device, which recovery2 added",
                   t + 82 * HOUR, "recovery.rotate", "recovery2", "recovery",
                   {"new": {"key": kid["recovery3"], "pub": P.pub_of(keys["recovery3"])},
                    "recovery_pub": P.xwing_pub(rec_seed["recovery3"]), "audit_pub": new_seed(),
                    "blob_sha256": P.hx(b"another invented blob")}, ["phone", "mac"], False, ["recovery3"])
        revoke("the phone revokes the found device: A6, which recovery2 does not get", t + 83 * HOUR, "phone", "found",
               ["phone", "mac"], ["recovery3"])
        step("the phone cancels the rotation: A7, in force at once, and every audit key to recovery2, which is whole "
             "again; recovery3 opens nothing sealed from now on", t + 84 * HOUR, "recovery.cancel", "phone", "recovery",
             {"seq": seq, "audit_pub": new_seed()}, ["phone", "mac"], False, ["recovery2"])
        return {"about": "The approver devices' key-agreement keys and the wrapped audit keys (frontdesk/PROTOCOL.md "
                         "§14). A key-agreement key is an X-Wing key; agree_sha256 is sha256 of its 1216 bytes. A "
                         "device's wrap is seal(agree_pub, \"device\", dCBOR({audit_seeds: [hex, oldest first]})), "
                         "a recovery key's the same with purpose \"audit\". wraps_sha256 is sha256(dCBOR(wraps)), "
                         "where wraps = {v, devices: {key id: wrap}, recovery: {sha256 of the recovery_pub: wrap}}. "
                         "Each step's record is the next on the approvers chain; `agree_pub` and `wraps` are posted "
                         "beside it. `held`: the audit keys each device and recovery key holds after the step; "
                         "audit_pub_now and audit_pub_a_day_later: sha256 of the audit key in force at the step's ts and 24 hours "
                         "later. `wraps` at the top lists every wrap with what it opens to.",
                "genesis_hex": w.genesis_raw.hex(), "names": kid,
                "agree_seeds": {n: s.hex() for n, s in agree.items()},
                "genesis_agree_pubs": {kid["phone"]: P.xwing_pub(agree["phone"])},
                "recovery_seeds": {n: s.hex() for n, s in rec_seed.items()},
                "audit_seeds": {f"A{i}": s.hex() for i, s in enumerate(seeds)},
                "audit_pubs": {f"A{i}": P.hx(P.unb64u(P.xwing_pub(s))) for i, s in enumerate(seeds)},
                "steps": steps, "wraps": wraps_out}


def dates_vectors() -> dict:
    """The {date} the apps fill into desk-core's words, in every language of the words pack: one date in each month
    (its day varying, so every weekday and both one- and two-digit days occur) in each form, and a range."""
    import datetime as dt

    import core_routes as CR
    cases = []
    for lang in ("en", "ru"):
        for m in range(1, 13):
            d = dt.date(2027, m, 2 * m + 3)
            for form in ("day", "day_year", "weekday"):
                cases.append({"lang": lang, "date": d.isoformat(), "form": form, "text": CR.format_date(lang, d, form)})
            e = d + dt.timedelta(days=1)
            cases.append({"lang": lang, "from": d.isoformat(), "to": e.isoformat(), "form": "day",
                          "text": CR.format_range(lang, d, e)})
    return {"about": "Dates as the apps write them into desk-core's words (core_words.json `date.*`): month and "
                     "weekday names, the forms day, day_year and weekday, and a range with the pack's dash",
            "cases": cases}


def main() -> int:
    check = "--check" in sys.argv
    out = {"dcbor.json": dcbor_vectors(), "keys.json": keys_vectors(), "envelope.json": envelope_vectors(),
           "component.json": component_vectors(), "seal.json": seal_vectors(), "asker.json": asker_vectors(),
           "chain.json": chain_vectors(), "dates.json": dates_vectors(),
           "devices.json": devices_vectors()}
    os.makedirs(OUT, exist_ok=True)
    changed = []
    for name, v in out.items():
        text = json.dumps(v, indent=1, ensure_ascii=False, sort_keys=False) + "\n"
        path = os.path.join(OUT, name)
        try:
            same = open(path, encoding="utf-8").read() == text
        except FileNotFoundError:
            same = False
        if not same:
            changed.append(name)
            if not check:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
    if check and changed:
        print("vectors would change:", ", ".join(changed))
        return 1
    print("changed:" if changed else "unchanged", ", ".join(changed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
