# SPDX-License-Identifier: AGPL-3.0-only
"""An invented owner's circles directory for the release path's tests and vectors: the genesis, his phone, the
components' keys, signed release and askers records, signed rows, heads, flag statements, verdicts and decisions.

Deterministic: every key, salt, nonce and signature (RFC 6979) comes from a label, so the vectors it makes are byte for
byte the same on every run. Only for tests and vectors; nothing in a running component imports it.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

import canonical as CN
import chains as CH
import proto as P

COMPONENTS = ("desk-core", "desk-gate", "desk-export", "day-signer", "desk-llm-proxy", "draft-check")
NOW = 1_799_658_000_000                 # 2027-01-11 09:00 UTC, a Monday
HOUR = 3_600_000


def det(label: str, n: int = 32) -> bytes:
    return hashlib.sha256(b"suslik-release-vectors:" + label.encode()).digest()[:n]


def key(label: str) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(det("key:" + label), "big") % (2 ** 255) + 1, ec.SECP256R1())


def sign_det(priv, msg: bytes) -> str:
    r, s = decode_dss_signature(priv.sign(msg, ec.ECDSA(hashes.SHA256(), deterministic_signing=True)))
    return P.b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


class World:
    def __init__(self, circles_dir: str, label: str = "w", now: int = NOW):
        self.dir, self.label, self.now = circles_dir, label, now
        self.n = 0
        self.phone = key(f"{label}:phone")
        self.recovery = key(f"{label}:recovery")
        self.comp = {c: key(f"{label}:{c}") for c in COMPONENTS}
        self.ctr = 0
        g = {"v": 1,
             "approvers": [{"key": P.key_id(P.pub_of(self.phone)), "pub": P.pub_of(self.phone), "kind": "hardware",
                            "agree_sha256": self.agree(P.key_id(P.pub_of(self.phone)))},
                           {"key": P.key_id(P.pub_of(self.recovery)), "pub": P.pub_of(self.recovery),
                            "kind": "recovery"}],
             "audit_pub": P.xwing_pub(det(f"{label}:audit")), "recovery_pub": P.xwing_pub(det(f"{label}:rseed")),
             "components": {c: P.pub_of(k) for c, k in self.comp.items()},
             "blob_sha256": "e5" * 32, "ts": now - 30 * 24 * HOUR, "salt": P.b64u(det(f"{label}:gsalt", 16)), "hmac": ""}
        g["hmac"] = P.genesis_mac(det(f"{label}:enrol", 16), g)
        self.genesis_raw = P.dcbor(g)
        for c in P.CHAINS:                              # as scripts/stack-init.py makes them
            os.makedirs(os.path.join(circles_dir, "log", c), exist_ok=True)
        os.makedirs(os.path.join(circles_dir, "calendar"), exist_ok=True)
        CH.write_atomic(os.path.join(circles_dir, "defs", "defs.json"), b'{"v":1,"contours":[]}')    # the gateway's
        CH.write_atomic(os.path.join(circles_dir, "anchor", "genesis.cbor"), self.genesis_raw)
        for c, k in self.comp.items():
            CH.write_atomic(os.path.join(circles_dir, "pub", c, "key.pub"), P.pub_of(k).encode())
            CH.write_atomic(os.path.join(circles_dir, "keys", c, "key"),
                            k.private_numbers().private_value.to_bytes(32, "big").hex().encode(), mode=0o600)

    # ------------------------------------------------------------------------------------------------ owner signing

    def b64(self, what: str, n: int = 16) -> str:
        self.n += 1
        return P.b64u(det(f"{self.label}:{what}:{self.n}", n))

    def agree(self, key_id) -> str:
        """The hash of a device's key-agreement key, the same for the same device on every run."""
        return P.agree_sha256(P.xwing_pub(det(f"{self.label}:agree:{key_id}")))

    def approver_body(self, op: str, body: dict, st: CH.State) -> dict:
        """What an approvers change names by hash, for what `body` leaves out. A chain reader never sees a wrap, so
        wraps_sha256 is a fixed stand-in here: vectors/devices.json has real ones."""
        fill = {"approver.add": ("agree_sha256", "wraps_sha256"), "approver.revoke": ("audit_pub", "wraps_sha256"),
                "recovery.rotate": ("audit_pub", "wraps_sha256", "blob_sha256")}.get(op, ())
        if op == "recovery.cancel":
            revocation = any(r["seq"] == body.get("seq") for r in st.pending_revocations)
            fill = ("wraps_sha256",) if revocation else ("audit_pub", "wraps_sha256")
        n = f"{self.label}:{op}:{st.seq('approvers')}"
        made = {"agree_sha256": lambda: self.agree(body.get("key")), "audit_pub": lambda: P.xwing_pub(det(f"{n}:audit")),
                "wraps_sha256": lambda: P.hx(det(f"{n}:wraps")), "blob_sha256": lambda: P.hx(det(f"{n}:blob"))}
        return {**{k: made[k]() for k in fill}, **body}

    def state(self) -> CH.State:
        return CH.verify(self.dir)

    def envelope(self, op: str, signer=None, ts: int | None = None, heads: dict | None = None) -> dict:
        self.ctr += 1
        signer = signer or self.phone
        return {"salt": self.b64("salt"), "id": det(f"{self.label}:id:{self.ctr}", 10).hex(), "op": op,
                "ts": self.now - HOUR if ts is None else ts, "nonce": self.b64("nonce"),
                "key": P.key_id(P.pub_of(signer)), "ctr": self.ctr, "heads": heads or dict(self.state().heads)}

    def sign_leaves(self, env: dict, leaves: list, signer=None) -> dict:
        hs = [P.leaf_hash(x) for x in leaves]
        root, paths = P.merkle(hs, lambda k: [det(f"{self.label}:pad:{env['id']}:{i}") for i in range(k)])
        sig = sign_det(signer or self.phone, P.envelope_message(env, root))
        return {"env": env, "leaves": [{"leaf": x, "index": i, "path": p} for i, (x, p) in
                                       enumerate(zip(leaves, paths))], "sig": sig}

    def change(self, chain: str, op: str, obj: str, body: dict, st=None) -> dict:
        st = st or self.state()
        if chain == "approvers":
            body = self.approver_body(op, body, st)
        return {"t": "change", "salt": self.b64("leaf"), "chain": chain, "op": op, "obj": obj,
                "base_version": st.versions.get((chain, obj), 0), "body": body}

    def commit(self, chain: str, op: str, obj: str, body: dict, signer=None):
        st = self.state()
        signed = self.sign_leaves(self.envelope(op, signer, heads=dict(st.heads)),
                                  [self.change(chain, op, obj, body, st)], signer)
        return CH.append(self.dir, signed, st)[0]

    def confirm_device(self, asker: str, cred_sha256: str):
        """A device's three askers records, in order: pending, the nonce sent, confirmed (vectors/askers-fold.json)."""
        dev = {"asker": asker, "cred_sha256": cred_sha256}
        self.commit("askers", "asker.pending", asker, dev)
        self.commit("askers", "asker.nonce", asker, {**dev, "nonce": self.b64("nonce"), "ts": self.now - HOUR})
        return self.commit("askers", "asker.confirm", asker, dev)

    def commit_in_batch(self, chain: str, op: str, obj: str, body: dict):
        """A change leaf signed inside a batch of two decisions (`asks.decide`) and appended to its chain, where no
        reader applies it (PROTOCOL.md §2): its record."""
        st = self.state()
        env = self.envelope(P.DECIDE_BATCH, heads=dict(st.heads))
        to = {"channel": "link", "asker": "as_batch", "person": "pe_batch"}
        leaves = []
        for n in range(2):
            page = {"t": "decision.page", "salt": self.b64("pg"), "ask": f"ak_x{n}", "ask_sha256": "ab" * 32,
                    "body_sha256": "ab" * 32, "to": to, "heads_approvers": st.heads["approvers"]}
            leaves += [page, {"t": "decision.sender", "salt": self.b64("sd"), "ask": f"ak_x{n}",
                              "ask_sha256": "ab" * 32, "do": "send", "kind": "template", "card_sha256": "cc" * 32,
                              "to": to, "body_sha256": "ab" * 32, "preview_sha256": "ab" * 32,
                              "page_leaf": P.leaf_hash(page).hex()}]
        leaves.insert(2, self.change(chain, op, obj, body, st))
        return CH.append(self.dir, self.sign_leaves(env, leaves), st)[0]

    def content(self, text: str) -> str:
        """A salted content row in log/content/ (desk-core's writer job): its hash."""
        raw = P.dcbor({"salt": self.b64("content"), "text": text})
        h = P.hx(raw)
        CH.write_atomic(os.path.join(self.dir, "log", "content", f"{h}.cbor"), raw)
        return h

    # ------------------------------------------------------------------------------------------------ components

    def signed(self, component: str, kind: str, obj: dict) -> dict:
        return {"obj": obj, "sig": sign_det(self.comp[component], P.component_message(component, kind, obj)),
                "by": component}

    def fresh(self, export_seq: int = 1, heads: dict | None = None) -> dict:
        return {"export_seq": export_seq, "heads": heads or dict(self.state().heads),
                "not_after": self.now + 2 * HOUR}

    def day_row(self, person, date, state, segs=None, precision="segments", times=None, local=None, place=..., **kw):
        """`place` ({"country": ...} or None) only when given: rows of before A2 have no such field."""
        return self.signed("day-signer", "row", {
            "v": 1, "k": "day", "id": f"d:{person}:{date}", "person": person, "precision": precision, "date": date,
            "state": state, "segs": segs, "times": times, "local": local,
            **({} if place is ... else {"place": place}), **self.fresh(**kw)})

    def trip_row(self, person, trip, frm, to, country, city, record, precision="country", **kw):
        return self.signed("day-signer", "row", {
            "v": 1, "k": "trip", "id": f"t:{person}:{trip}", "person": person, "precision": precision, "trip": trip,
            "from": frm, "to": to, "country": country, "city": city, "record": record, "sources": [],
            **self.fresh(**kw)})

    def quote_row(self, person, sid, kind, text, sha256, mark, salt=None, **kw):
        return self.signed("desk-export", "row", {
            "v": 1, "k": "quote", "id": f"q:{person}:{sid}", "person": person, "kind": kind, "text": text,
            "sha256": sha256, "salt": salt, "mark": mark, **self.fresh(**kw)})

    def manifest(self, person, frm, to, trips=(), **kw):
        return self.signed("day-signer", "manifest", {
            "v": 1, "k": "manifest", "person": person, "from": frm, "to": to, "trips": list(trips), "quotes": [],
            "quote_stats": {}, **self.fresh(**kw)})

    def flags(self, person, frm, to, flag=False, auto=None, **kw):
        return self.signed("day-signer", "flags", {"v": 1, "k": "flags", "person": person, "from": frm, "to": to,
                                                    "flag": flag, "auto": (not flag) if auto is None else auto,
                                                    **self.fresh(**kw)})

    def hisdays(self, person, ask, ask_sha256, asked_at, asker_tz, reading, parts, **kw):
        """The day signer's his-days statement (PROTOCOL.md §9) for one question and person."""
        return self.signed("day-signer", "hisdays", {
            "v": 1, "k": "hisdays", "id": f"h:{person}:{ask}", "ask": ask, "ask_sha256": ask_sha256,
            "asked_at": asked_at, "asker_tz": asker_tz, "reading": reading, "person": person, "parts": parts,
            "at": self.now, **self.fresh(**kw)})

    def plain_hisdays(self, person, ask, ask_sha256, asked_at, asker_tz, parse, today, reading=None, **kw):
        """The statement for a question asked in his own zone: each part that tells days answers the asker's dates
        from `today` on, none needs naming, and a part wholly before `today` is "past". `parse` is the signed parse
        (the reading it names) or, with `reading`, the bare parse of the owner's substitute."""
        p = parse if reading is not None else parse["obj"]["parse"]
        parts = []
        for n, a in enumerate(p["asks"]):
            if a["intent"] not in ("availability", "plans", "meeting_request", "whereabouts"):
                continue
            rng = a["range"] or {"from": a["slot"]["start"][:10], "to": a["slot"]["start"][:10]}
            first, last = dt.date.fromisoformat(rng["from"]), dt.date.fromisoformat(rng["to"])
            dates = [(first + dt.timedelta(days=i)).isoformat() for i in range((last - first).days + 1)]
            dates = [d for d in dates if d >= today]
            parts.append({"n": n, "dates": dates, "cut": {}, "dropped": [], "name_place": False, "whole": False,
                          "reason": None if dates else "past"})
        reading = reading or {"kind": "proxy", "sha256": P.dhash(parse["obj"])}
        return self.hisdays(person, ask, ask_sha256, asked_at, asker_tz, reading, parts, **kw)

    def head(self, signer, export_seq=1, heads=None):
        f = self.fresh(export_seq, heads)
        return self.signed(signer, "head", {"v": 1, "k": "head", "signer": signer, "export_seq": export_seq,
                                            "heads": f["heads"], "at": self.now, "not_after": f["not_after"]})

    def parse(self, ask_sha256, asks, lang="en", about="owner", asker=None, cred_sha256=None, ask_lang=None,
              ask_tz=None, asked_at=None):
        """desk-llm-proxy's parse; `asker`, `cred_sha256`, `ask_lang`, `ask_tz` and `asked_at` (two hours ago, as the
        scenes' ask) name the ask it read (§9)."""
        return self.signed("desk-llm-proxy", "parse", {
            "v": 1, "k": "parse", "ask_sha256": ask_sha256, "asker": asker, "cred_sha256": cred_sha256,
            "ask_lang": ask_lang, "ask_tz": ask_tz,
            "asked_at": self.now - 2 * 3600_000 if asked_at is None else asked_at, "parse": {"asks": asks, "about": about, "lang": lang},
            "translations": [], "model": "stand-in", "at": self.now})

    def bind(self, obj: dict) -> tuple[dict, dict]:
        """desk-core's bind and the day signer's co-signature over one bound obj (PROTOCOL.md §10): (bind, cosig)."""
        return self.signed("desk-core", "bind", obj), {"sig": self.signed("day-signer", "bind", obj)["sig"],
                                                      "by": "day-signer"}

    def approved(self, to: dict, kind: str = "template", **kw) -> dict:
        """The owner's proof that he approved an answer to `to.person`: one decision's sender leaf (§10)."""
        d = self.decision("ak_0", "ab" * 32, to, kind, "Yes, Tuesday works.", "Yes, Tuesday works.", **kw)
        return {"C": d["C"], "env": d["env"], "sender": d["sender"], "sig": d["sig"]}

    def verdict(self, body_sha256, cls="proceed"):
        return self.signed("draft-check", "verdict", {"v": 1, "k": "verdict", "body_sha256": body_sha256,
                                                      "class": cls, "detail": "c2VhbGVk", "at": self.now})

    # ------------------------------------------------------------------------------------------------ decisions

    def decision(self, ask, ask_sha256, to, kind, body_text, preview_text, card="cc" * 32, extra_leaves=(), signer=None,
                 ts=None, first=True, op=None, heads=None, page_fields=None, **sender_fields):
        """One card's decision (`asks.decide1`: page leaf at 0, sender leaf at 1), optionally with change leaves
        after them; or, with first=False, a decision placed later in a batch (`asks.decide`, two filler leaves
        first). `op` overrides the op, `heads` the chain heads the owner signed against, and
        `page_fields` overrides fields of the page leaf."""
        heads = heads or dict(self.state().heads)
        page = {"t": "decision.page", "salt": self.b64("page"), "ask": ask, "ask_sha256": ask_sha256,
                "body_sha256": CN.body_sha256(body_text), "to": to, "heads_approvers": heads["approvers"],
                **(page_fields or {})}
        snd = {"t": "decision.sender", "salt": self.b64("sender"), "ask": ask, "ask_sha256": ask_sha256, "do": "send",
               "kind": kind, "card_sha256": card, "to": to, "body_sha256": CN.body_sha256(body_text),
               "preview_sha256": CN.body_sha256(preview_text), "page_leaf": P.leaf_hash(page).hex(), **sender_fields}
        env = self.envelope(op or (P.DECIDE_ONE if first else P.DECIDE_BATCH), signer, ts=ts, heads=heads)
        filler = [] if first else [
            {"t": "decision.page", "salt": self.b64("fp"), "ask": "ak_fp", "ask_sha256": "ab" * 32, "body_sha256": "ab" * 32,
             "to": to, "heads_approvers": env["heads"]["approvers"]},
            {"t": "decision.page", "salt": self.b64("fp2"), "ask": "ak_fp2", "ask_sha256": "ac" * 32, "body_sha256": "ac" * 32,
             "to": to, "heads_approvers": env["heads"]["approvers"]}]
        signed = self.sign_leaves(env, filler + [page, snd] + list(extra_leaves), signer)
        ls = signed["leaves"][len(filler):]
        return {"C": P.commitment(env).hex(), "env": env, "page": ls[0], "sender": ls[1], "sig": signed["sig"],
                "_extra": ls[2:], "_signed": signed}
