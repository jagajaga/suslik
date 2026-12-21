# SPDX-License-Identifier: AGPL-3.0-only
"""Digest questions (docs/CIRCLES.md §7.4 point 2, §8.1; PROTOCOL.md §9 "digest question"): the questions only the
day signer and desk-export can ask, signed by them and sealed to the owner's audit key, so desk-core relays them
without reading them and cannot seal a question of its own. Neither asks any today (KINDS, below): each run publishes
an empty list, which drops what an older run asked.

    obj       = {v, k: "digest", id, kind, seq, sealed_sha256}          signed, kind "digest"
    plaintext = {v, kind, text, detail, answers: [{id, label, change: {chain, op, obj, body}}]}, and for "seen"
                entries: [{item, kind, label, date, time, title}], one per signed item, in the same order;
                for "calendar" name: the calendar's own
    sealed    = seal(newest effective audit_pub, "digest", dCBOR(plaintext))
    file      = digest/<horizon | export>/<id>.cbor = dCBOR({obj, sig, by, sealed}), and head.cbor beside them

Every word is from the owner-language pack, inside the sealed payload. Each answer is the exact change the app signs
when the owner taps it ("Seen all" signs the very list of (event id, updated, hash) it showed). `id` is a hash of the
plaintext, so an unchanged question keeps its file and is not sealed again; `seq` goes up per signer.
"""
from __future__ import annotations

import os

import chains as CH
import compkey
import proto as P
import reader as RD

# no builder makes any question now, by the owner's decisions: Suslik finds his trips itself and never asks "Is this a
# trip?" (daysign.found_trips), decides whose each calendar is and reads it as it is now (daysign.calendar_class:
# no "Is this your calendar?", no "Seen all"), and leaves a quote mark whose fact changed out without asking
# (export.compute). The day signer and desk-export publish none, which clears what an older run left; the kinds stay
# for the apps' words and for any question an older digest still holds
KINDS = ("calendar", "trip", "event", "seen", "lapsed")


def question(kind: str, text: str, detail: str, answers: list, **more) -> dict:
    if kind not in KINDS:
        raise ValueError("unknown digest kind")
    return {"v": P.VERSION, "kind": kind, "text": text, "detail": detail, "answers": answers, **more}


def answer(aid: str, label: str, chain: str, op: str, obj: str, body: dict) -> dict:
    return {"id": aid, "label": label, "change": {"chain": chain, "op": op, "obj": obj, "body": body}}


def audit_pub(st: CH.State, now: int) -> str:
    """The audit key in force: chains.State.effective_audit_pub."""
    return st.effective_audit_pub(now)


def publish(circles_dir: str, signer: str, sub: str, priv, st: CH.State, questions: list, state_dir: str,
            now: int) -> int:
    """Write each question under digest/<sub>/, drop answered ones, and sign the head. Returns how many there are."""
    d = os.path.join(circles_dir, "digest", sub)
    keep = set()
    counter = RD.Counter(os.path.join(state_dir, "digest_seq.json"))
    pub = audit_pub(st, now)
    for q in questions:
        qid = P.dhash(q)[:32]
        path = os.path.join(d, f"{qid}.cbor")
        keep.add(path)
        if os.path.exists(path):
            continue
        sealed = P.seal(pub, "digest", P.dcbor(q))
        obj = {"v": P.VERSION, "k": "digest", "id": qid, "kind": q["kind"], "seq": counter.next(),
               "sealed_sha256": P.hx(sealed.encode("ascii"))}
        signed = compkey.sign_obj(priv, signer, "digest", obj)
        CH.write_atomic(path, P.dcbor({**signed, "sealed": sealed}))
    head = os.path.join(d, "head.cbor")
    RD.prune(d, keep | {head})
    obj = {"v": P.VERSION, "k": "head", "signer": signer, "export_seq": counter.next(), "heads": dict(st.heads),
           "at": now, "not_after": now + 2 * 3600 * 1000, "ids": sorted(os.path.basename(p)[:-5] for p in keep)}
    CH.write_atomic(head, P.dcbor(compkey.sign_obj(priv, signer, "head", obj)))
    return len(keep)
