# SPDX-License-Identifier: AGPL-3.0-only
"""A desk-gate on a temporary circles directory, with an invented owner, an invented asker and stand-ins for desk-core,
the senders' check and Web Push (frontdesk/gate.py). Shared by tests/test_frontdesk_gate*.py. Invented values only."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import threading
import time

import gate as G
import proto as P
import webauthn as W
from frontdesk_kit import Owner

RP = "ask.example.test"
ORIGIN = "https://ask.example.test"


class Clock:
    def __init__(self, t: float | None = None):
        self.t = t if t is not None else time.time()

    def __call__(self) -> float:
        return self.t


class FakeCore:
    def __init__(self):
        self.up = True
        self.got: list[dict] = []
        self.items: list[dict] = []
        self.lock = threading.Lock()

    def inbound(self, item: dict) -> bool:
        if not self.up:
            return False
        with self.lock:
            self.got.append(item)
        return True

    def outbound(self, cursor: str, wait_s: float):
        if not self.up:
            return None
        n = int(cursor or 0)                # desk-core's shape: {items: [{cursor, item}], cursor}, cursors integers
        return [{"cursor": i + 1, "item": it} for i, it in enumerate(self.items) if i >= n], len(self.items)


class FakePush:
    def __init__(self):
        self.sent: list[dict] = []

    def send(self, sub: dict) -> None:
        self.sent.append(sub)

    def run(self, stop) -> None:
        """Nothing waits here: `send` is all there is."""


class Yes:
    """The senders' check as a stand-in: says yes and records what it was given."""

    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    def __call__(self, item, state, ledger, now):
        self.calls.append((item, ledger, now))
        return {"ok": self.ok}


def sha(text: str) -> str:
    """A body's hash as decisions bind it: dhash({"text": T})."""
    return P.dhash({"text": text})


class World:
    """An owner with one invited asker ("Dana", as_dana / pe_dana), and a gate reading his circles directory."""

    def __init__(self, tmp, sender=None, push_hosts=("*.push.example.test",), clock=None,
                 components=("desk-core", "day-signer", "desk-llm-proxy"), set_up_ago_s=2 * 3600):
        self.tmp = str(tmp)
        self.circles = os.path.join(self.tmp, "circles")
        # set up two hours ago unless told: marks lost now are not a first start's (chains.FIRST_MARKS_MS)
        self.owner = Owner(self.circles, components=components, now_ms=int((time.time() - set_up_ago_s) * 1000))
        self.owner.now_ms = int(time.time() * 1000)       # what it signs from now on
        self.token = os.urandom(16)
        self.owner.commit("askers", "asker.invite", "as_dana",
                          {"asker": "as_dana", "person": "pe_dana", "token_sha256": hashlib.sha256(self.token).hexdigest(),
                           "expires_at": int(time.time() * 1000) + 7 * 86400 * 1000, "fingerprint": ""})
        self.clock = clock or Clock()
        self.core, self.push, self.sender = FakeCore(), FakePush(), sender if sender is not None else Yes()
        cfg = G.Config(circles_dir=self.circles, queue_dir=os.path.join(self.tmp, "queue"),
                       key_dir=os.path.join(self.tmp, "keys", "desk-gate"), rp_id=RP, origin=ORIGIN,
                       egress="desk-egress:3128", egress_bearer="b" * 43, push_hosts=list(push_hosts),
                       ask_ttl_s=7 * 86400, listen="127.0.0.1:0")
        self.gate = G.Gate(cfg, clock=self.clock, sender=self.sender, core=self.core, push=self.push)
        self.gate.view()                                  # first start: marks missing until the owner signs heads
        self.accept_heads()

    def accept_heads(self, key=None):
        st = self.owner.state()
        at = 0
        try:
            with open(os.path.join(self.circles, "marks", "desk-gate", "restored.json")) as f:
                at = json.load(f)["at"]
        except FileNotFoundError:
            pass
        self.owner.commit("release", "heads.accept", "heads",
                          {"heads": dict(st.heads), "seqs": {c: st.seq(c) for c in P.CHAINS}},
                          key=key, ts=max(int(time.time() * 1000), at + 1))
        assert self.gate.view().marks_ok

    def invite(self, asker="as_eli", person="pe_eli", **extra) -> bytes:
        tok = os.urandom(16)
        self.owner.commit("askers", "asker.invite", asker,
                          {"asker": asker, "person": person, "token_sha256": hashlib.sha256(tok).hexdigest(),
                           "fingerprint": "", **extra})
        return tok

    def register(self, auth=None, token=None, named=False):
        """A passkey made through the link, and its session: registered, and nothing more, so its asks are held
        (test_frontdesk_gate_held.py). With `named` the owner's app then records the device in the askers chain
        (asker.pending), as it must before desk-gate sends the device's asks to desk-core."""
        auth = auth or W.SoftAuthenticator(RP, ORIGIN)
        inv = P.b64u(token or self.token)
        c = self.gate.challenge("register", size=32,
                                token_sha256=hashlib.sha256(P.unb64u(inv)).hexdigest())
        reg = auth.register(P.unb64u(c["nonce"]))
        cookie, asker = self.gate.register({"invite": inv, "nonce": c["nonce"], **reg})
        sess = self.gate.session(cookie)
        if named and sess is not None:
            self.name(sess)
        return auth, sess, cookie

    def name(self, sess, nonce=False, confirm=False):
        """The owner's app records the session's device in the askers chain (asker.pending), and with `nonce` and
        `confirm` sends its code and confirms it. From the pending record on, desk-gate sends its asks to desk-core."""
        body = {"asker": sess["asker"], "cred_sha256": sess["cred"]}
        self.owner.commit("askers", "asker.pending", sess["asker"], body)
        if nonce or confirm:
            self.owner.commit("askers", "asker.nonce", sess["asker"], {**body, "nonce": P.b64u(os.urandom(8)), "ts": 1})
        if confirm:
            self.owner.commit("askers", "asker.confirm", sess["asker"], body)

    def ask(self, auth, sess, text="Are you free on Friday?", owner_only=False, lang="en", tz="Europe/Lisbon",
            tamper=None):
        ask = {"text": text, "owner_only": owner_only, "lang": lang, "tz": tz}
        c = self.gate.challenge("ask", session=sess["id"])
        signed_ask = dict(ask, **(tamper or {}))
        chal = P.webauthn_challenge(c["nonce"], c["ts"], P.ask_sha256(signed_ask))
        a = auth.assert_(chal)
        return self.gate.ask(sess, {"ask": ask, "assertion": {**a, "gate_nonce": c["nonce"], "ts": c["ts"]}}), ask

    def answer(self, ask_id, ask, text="Mostly free on Friday.", kind="template", key=None, heads=None, to=None,
               rows=None, body_text=None, page_tamper=None, sender_tamper=None, owner_text=True, op="asks.decide",
               page_drop=()):
        st = self.owner.state()
        h = P.ask_sha256(ask)
        to = to or {"channel": "link", "asker": "as_dana", "person": "pe_dana"}
        env = self.owner.envelope(op, key=key, heads=heads or dict(st.heads))
        page = {"t": "decision.page", "salt": P.salt(), "ask": ask_id, "ask_sha256": h, "body_sha256": sha(text),
                "to": to, "heads_approvers": env["heads"]["approvers"], **(page_tamper or {})}
        page = {k: x for k, x in page.items() if k not in page_drop}
        sender = {"t": "decision.sender", "salt": P.salt(), "ask": ask_id, "ask_sha256": h, "do": "send",
                  "kind": kind, "card_sha256": "0" * 64, "to": to, "body_sha256": sha(text),
                  "preview_sha256": sha(text), "page_leaf": P.leaf_hash(page).hex(), **(sender_tamper or {})}
        if kind == "owner" and owner_text:
            sender["body"] = {"text": text}
        signed = P.sign_envelope(key or self.owner.phone, env, [page, sender])
        heads = dict(st.heads)
        rows = rows if rows is not None else [{"obj": {"v": 1, "k": "day", "id": "d:pe_dana:2031-01-10",
                                                       "person": "pe_dana", "date": "2031-01-10", "heads": heads},
                                               "sig": "", "by": "day-signer"}]
        return {"type": "answer", "ask": ask_id,
                "decision": {"C": P.commitment(env).hex(), "env": env, "page": signed["leaves"][0],
                             "sender": signed["leaves"][1], "sig": signed["sig"]},
                "rows": rows, "manifest": {"obj": {"k": "manifest", "heads": heads}, "sig": "", "by": "desk-export"},
                "flag": None, "parse": None, "body": {"text": body_text or text}}

    def narrow(self, op, body, chain="release", obj=None, key=None):
        # an askers leaf names its asker as desk-core writes it (core_ops.OPS: obj = body.asker)
        obj = obj or (body.get("asker") if chain == "askers" else None) or f"narrow:{op}"
        leaf = self.owner.change(chain, op, obj, body)
        return P.sign_envelope(key or self.owner.phone, self.owner.envelope(op, key=key), [leaf])


def json_roundtrip(v):
    return json.loads(json.dumps(v))


class Server:
    """desk-gate's HTTP front (gate.serve) on a free local port, and one request at a time to it."""

    def __init__(self, gate):
        self.srv = G.serve(gate)
        self.port = self.srv.server_address[1]
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()

    def call(self, method, path, body=None, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = f"{G.COOKIE}={cookie}"
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=headers)
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, dict(r.getheaders()), json.loads(raw) if raw else None

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def told(got: list, kind: str, ask: str | None = None) -> list[dict]:
    """desk-gate's notices of one kind to desk-core, each without the decision's commitment it must name."""
    out = [dict(i) for i in got if i.get("type") == kind and ask in (None, i.get("ask"))]
    assert all(re.fullmatch(r"[0-9a-f]{64}", n.pop("C", None) or "") for n in out), out
    return out
