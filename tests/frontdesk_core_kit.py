# SPDX-License-Identifier: AGPL-3.0-only
"""A desk-core under test: the kit's owner with every phase-2 component key, a Desk on a temporary circles directory,
a stand-in parser signed with desk-llm-proxy's key, a stand-in template renderer, an asker with a passkey, and the
release store written as the day signer would. Invented names, ids and keys only."""
from __future__ import annotations

import datetime as dt
import json
import os

import assertion as AS
import chains as CH
import compkey
import core_routes as R
import proto as P
from core_desk import Desk
from fdhttp import HttpError
from frontdesk_kit import Owner

HOST = "ask.example.test"
COMPONENTS = ("desk-core", "desk-gate", "desk-export", "day-signer", "desk-llm-proxy", "draft-check")
NOW = 1_800_000_000_000                       # 2027-01-15, an invented now


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def _write_key(d, component, priv):
    scalar = priv.private_numbers().private_value.to_bytes(32, "big").hex()
    CH.write_atomic(os.path.join(d, "keys", component, "key"), scalar.encode(), mode=0o600)


class Kit:
    def __init__(self, tmp, parse=None):
        self.dir = str(tmp / "circles")
        self.clock = Clock()
        self.owner = Owner(self.dir, components=COMPONENTS, now_ms=NOW - 86400_000)
        _write_key(self.dir, "desk-core", self.owner.comp_keys["desk-core"])
        self.parse = parse or {"asks": [{"intent": "availability", "range": {"from": "2027-01-20", "to": "2027-01-22"},
                                         "slot": None, "topic": None}], "about": "owner", "lang": "en"}
        self.llm_calls = []
        self.desk = Desk(self.dir, host=HOST, llm=self.llm, clock=self.clock)
        self.router = R.owner_router(self.desk)
        self.gate = R.gate_router(self.desk)
        self.export_seq = 1

    # -- the parser stand-in: what desk-llm-proxy returns
    def llm(self, ask, signature):
        self.llm_calls.append((ask, signature))
        h = P.dhash(signature["frame"]) if signature.get("kind") == "peer" else P.ask_sha256(ask)
        obj = {"v": 1, "k": "parse", "ask_sha256": h, "parse": self.parse, "translations": [],
               "model": "stand-in", "at": self.clock()}
        return compkey.sign_obj(self.owner.comp_keys["desk-llm-proxy"], "desk-llm-proxy", "parse", obj)

    # -- routes as the gateway calls them
    def call(self, method, path, body=None, query=None, router=None, headers=None):
        h, params, _ = (router or self.router).match(method, path)
        try:
            return h({"method": method, "path": path, "params": params, "query": query or {}, "body": body,
                      "headers": headers or {}})
        except HttpError as e:
            return e.status, e.body()

    def signed(self, op_leaves, content=None, key=None, **kw):
        st = self.owner.state()
        leaves = [self.owner.change(chain, op, obj, body, st=st) for chain, op, obj, body in op_leaves]
        s = self.owner.sign(op_leaves[0][1], leaves, key=key, **kw)
        if content:
            s["content"] = content
        return s

    def text_signed(self, op, sha, key=None):
        leaf = {"t": "text", "salt": P.salt(), "sha256": sha}
        return self.owner.sign(op, [leaf], key=key)

    # -- a circle, a person, an invited and confirmed asker with a passkey
    def setup_person(self, person="pe_AAAAAAAA", circle="tc_AAAAAAAA", intents=None, asker="as_AAAAAAAA",
                     confirm=True):
        intents = intents if intents is not None else {"availability": "free_busy_day"}
        if self.owner.state().versions.get(("release", "owner.name"), 0) == 0:
            s, out = self.call("POST", "/v1/circles/changes", self.signed([
                ("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})]))
            assert s == 200, out
        h, row = CH.content_row("Inner circle")
        s, out = self.call("POST", "/v1/trust-circles", self.signed([
            ("changes", "circle.name", f"circle:{circle}", {"circle": circle, "name_sha": h, "urgent": False}),
            ("release", "policy.set", f"policy:{circle}", {"circle": circle, "contours": [], "intents": intents,
                                                           "trip_lead_days": 3, "quotes_auto": False}),
        ], content={h: P.dcbor_decode(row)}))
        assert s == 200, out
        h, row = CH.content_row("Dana Example")
        s, out = self.call("POST", "/v1/circles/people", self.signed([
            ("changes", "person.name", f"person:{person}", {"person": person, "name_sha": h}),
            ("release", "circle.members", f"members:{circle}", {"circle": circle, "people": [person]}),
        ], content={h: P.dcbor_decode(row)}))
        assert s == 200, out
        token = os.urandom(16)
        s, out = self.call("POST", "/v1/askers/invites", self.signed([
            ("askers", "asker.invite", asker, {"asker": asker, "person": person,
                                               "token_sha256": P.hx(token), "expires_at": NOW + 7 * 86400_000,
                                               "fingerprint": self.owner.state().fingerprint})]))
        assert s == 200, out
        self.cred = P.new_key()
        self.cred_pub = P.pub_of(self.cred)
        s, out = self.call("POST", "/v1/inbound", {"type": "register", "asker": asker, "cred": "Y3JlZA",
                                                   "cred_pub": self.cred_pub}, router=self.gate)
        assert s == 200, out
        sha = AS.cred_sha256(self.cred_pub)
        nonce = P.b64u(os.urandom(8))
        s, out = self.call("POST", f"/v1/askers/{asker}/nonce", self.signed([
            ("askers", "asker.pending", asker, {"asker": asker, "cred_sha256": sha})]))
        assert s == 200, out
        s, out = self.call("POST", f"/v1/askers/{asker}/nonce", self.signed([
            ("askers", "asker.nonce", asker, {"asker": asker, "cred_sha256": sha, "nonce": nonce,
                                              "ts": self.clock()})]))
        assert s == 200, out
        if confirm:
            s, out = self.call("POST", f"/v1/askers/{asker}/confirm", self.signed([
                ("askers", "asker.confirm", asker, {"asker": asker, "cred_sha256": sha})]))
            assert s == 200, out
        self.person, self.asker, self.circle = person, asker, circle
        return person

    def ask(self, text="Is Alex free on the 21st?", owner_only=False, ts=None, ask_id=None, tamper=None):
        ask = {"text": text, "owner_only": owner_only, "lang": "en", "tz": "Europe/Lisbon"}
        a = AS.make(self.cred, ask, HOST, P.b64u(os.urandom(16)), ts or self.clock())
        sent = dict(ask)
        if tamper:
            sent.update(tamper)
        ask_id = ask_id or ("ak_" + "".join(P.B32[b % 32] for b in os.urandom(16)))
        s, out = self.call("POST", "/v1/inbound", {"type": "ask", "ask_id": ask_id, "asker": self.asker,
                                                   "ask": sent, "assertion": a, "received_at": self.clock()},
                           router=self.gate)
        return ask_id, s, out

    # -- the release store, as the day signer writes it
    def days(self, person, start, n, state="busy", precision="free_busy_day", not_after=None):
        """The day signer's rows from today (its manifest's `from` is always today) to start + n - 1."""
        k = self.owner.comp_keys["day-signer"]
        st = self.owner.state()
        na = not_after or self.clock() + 2 * 3600_000
        today = dt.datetime.fromtimestamp(self.clock() / 1000, dt.timezone.utc).date()
        d0 = dt.date.fromisoformat(start)
        assert d0 >= today, "the day signer never writes a day before today"
        for i in range((d0 - today).days + n):
            d = (today + dt.timedelta(days=i)).isoformat()
            obj = {"v": 1, "k": "day", "id": f"d:{person}:{d}", "person": person, "precision": precision,
                   "date": d, "state": state, "segs": None, "export_seq": self.export_seq, "heads": dict(st.heads),
                   "not_after": na}
            CH.write_atomic(os.path.join(self.dir, "days", person, f"{d}.json"),
                            json.dumps(compkey.sign_obj(k, "day-signer", "row", obj)).encode())
        last = (d0 + dt.timedelta(days=n - 1)).isoformat()
        man = {"v": 1, "k": "manifest", "person": person, "export_seq": self.export_seq, "heads": dict(st.heads),
               "not_after": na, "from": today.isoformat(), "to": last, "trips": [], "quotes": [],
               "quote_stats": {}}
        CH.write_atomic(os.path.join(self.dir, "days", person, "manifest.json"),
                        json.dumps(compkey.sign_obj(k, "day-signer", "manifest", man)).encode())
        head = {"v": 1, "k": "head", "signer": "day-signer", "export_seq": self.export_seq, "heads": dict(st.heads),
                "at": self.clock(), "not_after": na}
        CH.write_atomic(os.path.join(self.dir, "days", "head.json"),
                        json.dumps(compkey.sign_obj(k, "day-signer", "head", head)).encode())

    def flag(self, person, rng, flag=False):
        k = self.owner.comp_keys["day-signer"]
        obj = {"v": 1, "k": "flags", "person": person, "from": rng["from"], "to": rng["to"], "flag": flag,
               "export_seq": self.export_seq, "heads": dict(self.owner.state().heads),
               "not_after": self.clock() + 2 * 3600_000}
        CH.write_atomic(os.path.join(self.dir, "days", "flags", f"{person}_{rng['from']}_{rng['to']}.json"),
                        json.dumps(compkey.sign_obj(k, "day-signer", "flags", obj)).encode())

    def card(self, ask_id):
        card, _, sha = self.desk.load_card(ask_id)
        return card, sha

    def decision_leaves(self, ask_id, kind="template", body_text=None, preview_text=None, extra=None):
        card, sha = self.card(ask_id)
        to = {"channel": "link", "asker": card["asker"], "person": card["person"]}
        body_text = body_text if body_text is not None else card["body"]["text"]
        preview_text = preview_text if preview_text is not None else card["body"]["preview"]
        bsha = P.dhash({"text": body_text})
        page = {"t": "decision.page", "salt": P.salt(), "ask_sha256": card["question"]["ask_sha256"],
                "body_sha256": bsha, "to": to, "heads_approvers": self.owner.state().heads["approvers"]}
        sender = {"t": "decision.sender", "salt": P.salt(), "ask": ask_id,
                  "ask_sha256": card["question"]["ask_sha256"], "do": "send", "kind": kind, "card_sha256": sha,
                  "to": to, "body_sha256": bsha, "preview_sha256": P.dhash({"text": preview_text}),
                  "page_leaf": P.leaf_hash(page).hex()}
        sender.update(extra or {})
        return [page, sender]

    def decide(self, leaves, key=None, **kw):
        s = self.owner.sign("asks.decide", leaves, key=key, **kw)
        return self.call("POST", "/v1/asks/decisions", s), s
