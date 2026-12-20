# SPDX-License-Identifier: AGPL-3.0-only
"""Approver chains for the asker page's replay (tests/asker-page/chain.test.mjs), each as desk-gate serves it
(gate.approvers_doc: committed forms), with owner-signed page forms to check against it. Invented keys only.

  python3 tests/asker-page/chain_cases.py      prints one JSON object {case: {genesis, records, raw_genesis, files,
                                               forms: {name: page form}}}"""
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [os.path.join(ROOT, "frontdesk"), os.path.join(ROOT, "tests")]

import chains as CH  # noqa: E402
import gate as G  # noqa: E402
import proto as P  # noqa: E402
from frontdesk_kit import Owner  # noqa: E402


def served(o: Owner) -> dict:
    """What GET /v1/approvers gives the page, and the files themselves, which it must refuse."""
    st = o.state()
    files = []
    for rec in st.records["approvers"]:
        with open(CH.record_path(o.dir, "approvers", rec.seq), "rb") as f:
            files.append(f.read())
    with open(os.path.join(o.dir, "anchor", "genesis.cbor"), "rb") as f:
        raw_genesis = f.read()
    return {"genesis": P.b64u(P.dcbor(P.genesis_committed(st.genesis))),
            "records": [P.b64u(P.dcbor(CH.committed(P.dcbor_decode(r)))) for r in files],
            "raw_genesis": P.b64u(raw_genesis), "files": [P.b64u(r) for r in files],
            "fingerprint": st.fingerprint, "head": st.heads["approvers"]}


def form(o: Owner, key, name: str, chain="release", op="owner.name", body=None, env_op=None, t="change") -> dict:
    """An owner.name signed by `key` at the approvers head as it is now, as a page form; or another change (`chain`,
    `op`, `body`), signed under envelope op `env_op` (the change's own by default), with leaf type `t`. Not appended:
    a key the chain does not count yet signs nothing a reader of the files takes, but a compromised gate could serve
    it."""
    leaf = {**o.change(chain, op, op, body if body is not None else {"name": name, "lang": "en"}), "t": t}
    signed = o.sign(env_op or op, [leaf], key=key)
    it = signed["leaves"][0]
    return G.page_form(signed["env"], it["leaf"], it["index"], it["path"], signed["sig"])


ASK = {"text": "Are you free on Friday?", "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}
ASK_ID = "ak_friday_2"           # the page's own ask; ak_friday_1 is an earlier one in the same words
# asked on another device of the same asker: this browser never kept its text, only the gate lists its id and hash
ELSEWHERE = {"text": "Can I borrow the ladder on Sunday?", "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}


def answer(o: Owner, key, text="Yes, come by at nine.", asker="as_dana", heads=None, ask_id=ASK_ID, extra=None,
           ask=ASK) -> dict:
    """An owner's answer to `ask` as GET /v1/asks serves it: the decision.page page form and the text, signed by `key`
    at the heads as they are now (or `heads`). `ask_id` None leaves the leaf's `ask` out; `extra` adds fields."""
    env = o.envelope("asks.decide", key=key, heads=heads)
    page = {"t": "decision.page", "salt": P.salt(), **({"ask": ask_id} if ask_id else {}),
            "ask_sha256": P.ask_sha256(ask),
            "body_sha256": P.dhash({"text": text}), "to": {"channel": "link", "asker": asker, "person": "pe_dana"},
            "heads_approvers": env["heads"]["approvers"], **(extra or {})}
    s = P.sign_envelope(key, env, [page])
    it = s["leaves"][0]
    return {**G.page_form(s["env"], it["leaf"], it["index"], it["path"], s["sig"]), "body": {"text": text}}


def add_approver(o: Owner, key=None, by=None):
    kid = P.key_id(P.pub_of(key))
    return o.commit("approvers", "approver.add", f"approver:{kid}",
                    {"key": kid, "pub": P.pub_of(key), "kind": "hardware"}, key=by)


def by_hand(o: Owner, key, leaf) -> str:
    """The committed form of one approvers record signed by `key` and linked after the chain's head, written as a writer
    that skips the readers' checks would: never appended, since chains.py would refuse it."""
    st = o.state()
    signed = o.sign(leaf["op"], [leaf], key=key)
    it = signed["leaves"][0]
    rec = {"v": P.VERSION, "chain": "approvers", "seq": st.seq("approvers") + 1, "prev": st.heads["approvers"],
           "env": signed["env"], "leaf": leaf, "index": it["index"], "path": it["path"], "sig": signed["sig"]}
    return P.b64u(P.dcbor(CH.committed(rec)))


def new_recovery(o: Owner, key):
    return {"new": {"key": P.key_id(P.pub_of(key)), "pub": P.pub_of(key)},
            "recovery_pub": P.xwing_pub(os.urandom(32)), "audit_pub": P.xwing_pub(os.urandom(32))}


def fold() -> dict:
    """frontdesk/vectors/approvers-fold.json, its approvers steps as the page would get them: each record in its
    committed form (the one that is no dCBOR as it is), the writer's verdict, and after each step which keys may sign an
    owner's answer at the head."""
    with open(os.path.join(ROOT, "frontdesk", "vectors", "approvers-fold.json"), encoding="utf-8") as f:
        v = json.load(f)
    steps = []
    for n, s in enumerate(v["steps"]):
        if s["chain"] != "approvers":
            continue
        raw = bytes.fromhex(s["record_hex"])
        record = raw if s["verdict"] == "malformed" else P.dcbor(CH.committed(P.dcbor_decode(raw)))
        steps.append({"n": n, "what": s["what"], "verdict": s["verdict"], "record": P.b64u(record),
                      "valid": sorted(k for k, a in s["state"]["approvers"].items() if a["key_valid"]["decision"])})
    genesis = P.genesis_committed(P.dcbor_decode(bytes.fromhex(v["genesis_hex"])))
    return {"genesis": P.b64u(P.dcbor(genesis)), "names": v["names"], "steps": steps}


def main() -> None:
    out = {}
    with tempfile.TemporaryDirectory() as tmp:
        # no approvers record yet: the genesis alone, whose file says when circles was set up
        o = Owner(os.path.join(tmp, "empty"))
        out["empty"] = {**served(o), "forms": {"phone": form(o, o.phone, "Alex")}}

        # a rotation of the recovery key: its revocation of the old key counts at once, the new key is valid from it
        o = Owner(os.path.join(tmp, "rotation"))
        before = form(o, o.recovery, "Alex")
        nu = P.new_key()
        o.commit("approvers", "recovery.rotate", "recovery", new_recovery(o, nu), key=o.recovery)
        out["rotation"] = {**served(o), "forms": {"old_before": before, "old_after": form(o, o.recovery, "Alex"),
                                                  "new_after": form(o, nu, "Alex"), "phone": form(o, o.phone, "Alex")}}

        # the same rotation cancelled by a hardware approver: the new key is revoked there, the old one counts again
        # from the cancel on, not for what it signed while the rotation stood. A device the old key added meanwhile is
        # held with it, and a component key it set then is dropped
        o = Owner(os.path.join(tmp, "cancel"))
        nu = P.new_key()
        rot = o.commit("approvers", "recovery.rotate", "recovery", new_recovery(o, nu), key=o.recovery)
        between, tablet = {"new": form(o, nu, "Alex"), "old": form(o, o.recovery, "Alex")}, P.new_key()
        add_approver(o, tablet, by=o.recovery)
        o.commit("approvers", "component.add", "component:desk-core",
                 {"name": "desk-core", "pub": P.pub_of(o.comp_keys["desk-core"])}, key=o.recovery)
        out["waiting"] = {**served(o), "forms": {"phone": form(o, o.phone, "Alex"), "tablet": form(o, tablet, "Alex")}}
        o.commit("approvers", "recovery.cancel", "recovery:cancel", {"seq": rot.seq})
        out["cancel"] = {**served(o), "forms": {"new_between": between["new"], "new_after": form(o, nu, "Alex"),
                                                "old_between": between["old"], "old_after": form(o, o.recovery, "Alex"),
                                                "tablet": form(o, tablet, "Alex"), "phone": form(o, o.phone, "Alex")}}

        # the recovery key's revocation of a laptop enrolled long before, which waits: held, then cancelled by the phone
        o = Owner(os.path.join(tmp, "held"))
        laptop = P.new_key()
        add_approver(o, laptop)
        o.now_ms += 80 * 3_600_000
        lid = P.key_id(P.pub_of(laptop))

        laptop_before = form(o, laptop, "Alex")
        rev = o.commit("approvers", "approver.revoke", f"approver:{lid}", {"key": lid}, key=o.recovery)
        assert o.state().suspended(lid)
        laptop_held = form(o, laptop, "Alex")
        out["held"] = {**served(o), "forms": {"before": laptop_before, "held": laptop_held,
                                              "phone": form(o, o.phone, "Alex")}}
        o.commit("approvers", "recovery.cancel", "recovery:cancel", {"seq": rev.seq})
        out["lifted"] = {**served(o), "forms": {
            "before": laptop_before, "held": laptop_held, "after": form(o, laptop, "Alex"),
            "phone": form(o, o.phone, "Alex")}}
        # and revoked by a device, the phone: for good, so a cancel of that is no record any writer takes
        rev = o.commit("approvers", "approver.revoke", f"approver:{lid}", {"key": lid})
        cancel = o.change("approvers", "recovery.cancel", "recovery:cancel", {"seq": rev.seq})
        out["for_good"] = {**served(o), "forms": {"after": form(o, laptop, "Alex"), "phone": form(o, o.phone, "Alex")},
                           "cancelled": by_hand(o, o.phone, cancel)}

        # the old recovery key, its rotation waiting, adds a tablet and revokes a laptop; the tablet then cancels that. No
        # writer takes it, and the page, which cannot tell whether the tablet counts, lifts nothing for it
        o = Owner(os.path.join(tmp, "unsure"))
        laptop, tablet = P.new_key(), P.new_key()
        add_approver(o, laptop)
        o.now_ms += 80 * 3_600_000
        o.commit("approvers", "recovery.rotate", "recovery", new_recovery(o, P.new_key()), key=o.recovery)
        add_approver(o, tablet, by=o.recovery)
        lid, before = P.key_id(P.pub_of(laptop)), form(o, laptop, "Alex")
        rev = o.commit("approvers", "approver.revoke", f"approver:{lid}", {"key": lid}, key=o.recovery)
        s = served(o)
        cancel = by_hand(o, tablet, o.change("approvers", "recovery.cancel", "recovery:cancel", {"seq": rev.seq}))
        out["unsure"] = {**s, "records": [*s["records"], cancel], "head": P.hx(P.unb64u(cancel)),
                         "files": s["files"], "forms": {"laptop": before, "phone": form(o, o.phone, "Alex")}}

        # an approver.add signed in a batch of decisions: on the chain, applied by no reader
        o = Owner(os.path.join(tmp, "batch"))
        stray = P.new_key()
        leaf = o.change("approvers", "approver.add", f"approver:{P.key_id(P.pub_of(stray))}",
                        {"key": P.key_id(P.pub_of(stray)), "pub": P.pub_of(stray), "kind": "hardware"})
        CH.append(o.dir, o.sign(P.DECIDE_BATCH, [leaf]))
        assert P.key_id(P.pub_of(stray)) not in o.state().approvers
        out["batch"] = {**served(o), "forms": {"stray": form(o, stray, "Mallory"), "phone": form(o, o.phone, "Alex")}}

        # the owner's words and a device's nonce, each also as a record of another kind the page must not take
        o = Owner(os.path.join(tmp, "words"))
        nonce = {"asker": "as_dana", "cred_sha256": "ab" * 32, "nonce": "AAECAwQFBgc"}
        holding = {"lang": "en", "templates": {"holding": "Thanks, {owner} will see this soon."}}
        long_name = "Bartholomew Fitzwilliam Montgomery-Abernathy, Keeper of the Invented Shire Lighthouse"
        out["words"] = {**served(o), "forms": {
            "name": form(o, o.phone, "Al\u202eex\u0007 "),
            "name_long": form(o, o.phone, long_name),
            "name_rtl": form(o, o.phone, "\u05d0\u05dc\u05db\u05e1 2"),
            "name_empty": form(o, o.phone, "\u200e\u202e "),
            "name_stranger": form(o, P.new_key(), "Mallory"),
            "name_in_batch": form(o, o.phone, "Mallory", env_op=P.DECIDE_BATCH),
            "name_in_card": form(o, o.phone, "Mallory", env_op="asks.decide1"),
            "name_askers": form(o, o.phone, "Mallory", chain="askers"),
            "name_text_leaf": form(o, o.phone, "Mallory", t="text"),
            "name_as_wording": form(o, o.phone, "Mallory", op="wording.set"),
            "holding": form(o, o.phone, "", op="wording.set", body=holding),
            "holding_ru": form(o, o.phone, "", op="wording.set", body={**holding, "lang": "ru"}),
            "holding_in_batch": form(o, o.phone, "", op="wording.set", body=holding, env_op=P.DECIDE_BATCH),
            "holding_as_name": form(o, o.phone, "", op="owner.name", body=holding),
            "nonce": form(o, o.phone, "", chain="askers", op="asker.nonce", body=nonce),
            "nonce_release": form(o, o.phone, "", op="asker.nonce", body=nonce),
            "nonce_in_batch": form(o, o.phone, "", chain="askers", op="asker.nonce", body=nonce,
                                   env_op=P.DECIDE_BATCH),
            "nonce_as_confirm": form(o, o.phone, "", chain="askers", op="asker.confirm", body=nonce),
            "nonce_text_leaf": form(o, o.phone, "", chain="askers", op="asker.nonce", body=nonce, t="text"),
            "nonce_stranger": form(o, P.new_key(), "", chain="askers", op="asker.nonce", body=nonce)}}

        # a second device of the owner's: answers signed by it before it was added, by the phone to another asker,
        # and approver revocations on the direct path (not in the chain), one signed by a valid key and one not; then
        # a chain on which that device, revoked, signs a record of its own
        o = Owner(os.path.join(tmp, "keys"))
        before_add = dict(o.state().heads)
        laptop = P.new_key()
        add_approver(o, laptop)
        lid = P.key_id(P.pub_of(laptop))
        revoke = o.change("approvers", "approver.revoke", f"approver:{lid}", {"key": lid})

        def narrowed(key, env_op=None):
            signed = o.sign(env_op or "approver.revoke", [revoke], key=key)
            it = signed["leaves"][0]
            return G.page_form(signed["env"], it["leaf"], it["index"], it["path"], signed["sig"])

        keys = {**served(o), "answers": {
            "laptop": answer(o, laptop), "laptop_before_added": answer(o, laptop, heads=before_add),
            "phone": answer(o, o.phone), "phone_to_bob": answer(o, o.phone, asker="as_bob")},
            "narrowed": {"by_phone": narrowed(o.phone), "by_stranger": narrowed(P.new_key()),
                         "in_batch": narrowed(o.phone, P.DECIDE_BATCH)}, "laptop": lid}
        o.commit("approvers", "approver.revoke", f"approver:{lid}", {"key": lid})
        extra = P.new_key()
        add_leaf = o.change("approvers", "approver.add", f"approver:{P.key_id(P.pub_of(extra))}",
                            {"key": P.key_id(P.pub_of(extra)), "pub": P.pub_of(extra), "kind": "hardware"})
        after_revoke = served(o)
        keys["revoked_signer"] = {"genesis": after_revoke["genesis"],
                                  "records": [*after_revoke["records"], by_hand(o, laptop, add_leaf)]}
        keys["valid_signer"] = {"genesis": after_revoke["genesis"],             # the same record by the phone: taken
                                "records": [*after_revoke["records"], by_hand(o, o.phone, add_leaf)]}
        out["keys"] = keys

        # a fork as long as the real chain without its revocation: the owner adds a second device and later revokes
        # it; a gate holding that device's stolen key serves the chain up to the add, then a record of its own signed
        # by that key, so the count of records is the same (the review's H3)
        o = Owner(os.path.join(tmp, "fork"))
        stolen = P.new_key()
        add_approver(o, stolen)
        before_revoke = dict(o.state().heads)
        shutil.copytree(o.dir, os.path.join(tmp, "fork-thief"))
        o.commit("approvers", "approver.revoke", f"approver:{P.key_id(P.pub_of(stolen))}",
                 {"key": P.key_id(P.pub_of(stolen))})
        real = {**served(o), "answers": {
            "phone": answer(o, o.phone),
            "earlier_ask": answer(o, o.phone, "Yes, the door code is 4711.", ask_id="ak_friday_1"),
            "no_ask_id": answer(o, o.phone, "Yes, the door code is 4711.", ask_id=None),
            "extra_field": answer(o, o.phone, "Yes, the door code is 4711.", extra={"note": "from the gate"}),
            "stolen_before": answer(o, stolen, "Free all week.", heads=before_revoke)}}
        o.dir = os.path.join(tmp, "fork-thief")
        add_approver(o, P.new_key(), by=stolen)
        thief = served(o)
        assert thief["fingerprint"] == real["fingerprint"] and len(thief["records"]) == len(real["records"])
        out["fork"] = {**real, "ask_sha256": P.ask_sha256(ASK), "ask_id": ASK_ID,
                       "fork": {**thief, "answers": {"stolen": answer(o, stolen, "Free all week.")}}}

        # answers to asks sent from another device of the same asker, as a confirmed device's GET /v1/asks lists them
        # (the ux-asker-page plan's S4): the owner's to one such ask, to a second one, to another asker's in the same
        # words, and to this page's own ask; a laptop's, whose key the chain revokes after it signed, and a tablet's,
        # revoked on the direct path only
        o = Owner(os.path.join(tmp, "other"))
        laptop, tablet = P.new_key(), P.new_key()
        add_approver(o, laptop)
        add_approver(o, tablet)
        lid, tid = P.key_id(P.pub_of(laptop)), P.key_id(P.pub_of(tablet))
        ladder = {"text": "Yes, it is in the shed.", "ask_id": "ak_elsewhere_1", "ask": ELSEWHERE}
        answers = {"elsewhere": answer(o, o.phone, **ladder),
                   "elsewhere_to_bob": answer(o, o.phone, **ladder, asker="as_bob"),
                   "second": answer(o, o.phone, "No, not this week.", ask_id="ak_elsewhere_2", ask=ELSEWHERE),
                   "own": answer(o, o.phone),
                   "laptop": answer(o, laptop, **ladder), "tablet": answer(o, tablet, **ladder)}
        revoke = o.change("approvers", "approver.revoke", f"approver:{tid}", {"key": tid})
        signed = o.sign("approver.revoke", [revoke], key=o.phone)
        it = signed["leaves"][0]
        narrowed = G.page_form(signed["env"], it["leaf"], it["index"], it["path"], signed["sig"])
        o.commit("approvers", "approver.revoke", f"approver:{lid}", {"key": lid})
        out["other"] = {**served(o), "answers": answers, "narrowed": [narrowed], "own_id": ASK_ID,
                        "own_sha256": P.ask_sha256(ASK), "elsewhere_sha256": P.ask_sha256(ELSEWHERE)}
    out["fold"] = fold()
    print(json.dumps(out))


if __name__ == "__main__":
    main()
