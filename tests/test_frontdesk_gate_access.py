# SPDX-License-Identifier: AGPL-3.0-only
"""Who may read what on the asker host: every route desk-gate's router answers (gate.ROUTES), against every caller
state, over HTTP. A route the router gains without a row here fails `test_every_route_has_a_row`.

Each cell's outcome is the spec's, not the code's:

- C §14.2 "Who may read what" (docs/CIRCLES.md, the circles design #94): "A request with no session, an unknown cookie,
  a revoked device, or a device from before a re-invite gets the same 404 as an unknown path, on every route that reads
  the cookie. Each device sees only its own session, nonce and asker. A suspension holds new answers and nothing else:
  the asker's devices stay confirmed, delivered answers stay visible, push keeps working ... Revoking a device deletes
  its push subscription, and a 'code ready' notice goes only to the device whose code it is. 'Send again' issues a new
  token and leaves existing devices working."
- C §14.2 table: GET /v1/asks, "to an unconfirmed device, only the asks it sent itself"; GET /v1/nonce, "null once the
  device is confirmed".
- C §7.1 step 1, "Anyone else gets the same 404 as any unknown path"; C §7.2, "Every ask gets the same holding reply";
  C §7.1 step 2, the gate "records which asker sent it".
- C §9.1: "link used up, expired, or revoked, and passkey sign-in fails" (one answer for all); "The rate limits are
  fixed ... Both show the same line".
- PROTOCOL.md §12: every route but /v1/narrow, POST /v1/nonce and the WebAuthn routes needs the session cookie; the
  narrowing path's whole-asker revoke holds after a later invite for the devices from before it; the askers fold.
- A device confirmed under an old genesis (a reset, C §8.2 "After a reset": new links, new codes) is unconfirmed in
  the new chain by construction, so it reads as one (the coordinator's decision on the matrix).

The callers (asker A is "as_dana", B "as_eli"; every value invented):
"""
import hashlib
import json
import os
import re
import shutil
import socket

import pytest

import gate as G
import proto as P
import webauthn as W
from frontdesk_kit import Owner
from gate_kit import ORIGIN, RP, Server, World

STATES = {
    "none": "no cookie",
    "unknown": "a cookie desk-gate never issued",
    "registered": "a device of A the chain never named (3r)",
    "pending": "a device of A the chain names pending, with its nonce (3p)",
    "confirmed": "a confirmed device of A, after a later 'Send again' for A",
    "confirmed2": "A's second confirmed device",
    "revoked": "a device of A revoked in the askers chain",
    "revoked_direct": "a device of A revoked on the narrowing path",
    "suspended": "a confirmed device of A, A suspended",
    "reinvited": "A's confirmed device from before a whole-asker revoke and a re-invite",
    "old_genesis": "A's device confirmed under the genesis before a reset (C §8.2 'Re-invite everyone')",
    "other": "a confirmed device of asker B",
}
# the same 404 as an unknown path. C §14.2 "Who may read what": "a revoked device, or a device from before a re-invite";
# a reset re-invites everyone, and each asker registers a fresh passkey (C §7.1 step 10)
OUT = {"none", "unknown", "revoked", "revoked_direct", "reinvited", "old_genesis"}
UNCONFIRMED = {"registered", "pending"}                              # only the asks it sent itself
DEVICE = {"registered": "registered", "pending": "pending", "confirmed": "confirmed", "confirmed2": "confirmed",
          "suspended": "confirmed", "other": "confirmed"}


class Caller:
    def __init__(self, w, srv, state):
        self.w, self.srv, self.state = w, srv, state
        self.cookie = self.auth = self.cred = None
        self.asker = "as_eli" if state == "other" else "as_dana"
        self.asks = {}            # ask id -> (asker, cred) of every ask the setup made
        self.answered = set()


def _confirm(w, asker, cred, nonce=True, confirm=True):
    w.owner.commit("askers", "asker.pending", asker, {"asker": asker, "cred_sha256": cred})
    if nonce:
        w.owner.commit("askers", "asker.nonce", asker, {"asker": asker, "cred_sha256": cred,
                                                                   "nonce": P.b64u(os.urandom(8)), "ts": 1})
    if confirm:
        w.owner.commit("askers", "asker.confirm", asker, {"asker": asker, "cred_sha256": cred})


def _device(w, asker, token=None):
    auth = W.SoftAuthenticator(RP, ORIGIN)
    tok = token or w.invite(asker=asker, person="pe_" + asker[3:])
    auth, sess, cookie = w.register(auth=auth, token=tok)
    return auth, sess, cookie


def _answer_all(w, c, asks):
    for ask_id, (ask, to) in asks.items():
        w.gate.accept_answer(w.answer(ask_id, ask, to=to))
        c.answered.add(ask_id)
    w.clock.t = max(w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (a,))[0] for a in asks) + 1
    w.gate.tick()


def _reset(w):
    """`--reset-approvers`: a new genesis and new chains in the same circles directory, re-inviting everyone. The
    gate's own store (its devices, sessions and relayed nonces) is what carries over."""
    for d in os.listdir(w.circles):
        if d != "pub":
            shutil.rmtree(os.path.join(w.circles, d))
    w.owner = Owner(w.circles, components=("desk-core", "day-signer", "desk-llm-proxy"))
    for asker in ("as_dana", "as_eli"):
        w.invite(asker=asker, person="pe_" + asker[3:])
    w.gate.view()                                    # its marks gone with the old chains: released only once accepted
    w.accept_heads()


def build(tmp, state) -> Caller:
    w = World(tmp)
    srv = Server(w.gate)
    c = Caller(w, srv, state)
    # B, confirmed, with an answered ask; A's other confirmed device, with an answered ask
    b_auth, b_sess, b_cookie = _device(w, "as_eli")
    _confirm(w, "as_eli", b_sess["cred"])
    p_auth, p_sess, _ = _device(w, "as_dana", token=w.token)
    _confirm(w, "as_dana", p_sess["cred"])
    w.gate.relay_nonce(w.narrow("asker.nonce", {"asker": "as_dana", "cred_sha256": p_sess["cred"],    # its code, as
                                                "nonce": P.b64u(os.urandom(8)), "ts": 1}, chain="askers"))  # relayed
    (b_doc, b_ask), (p_doc, p_ask) = w.ask(b_auth, b_sess), w.ask(p_auth, p_sess, text="And on Saturday?")
    c.asks = {b_doc["ask"]: ("as_eli", b_sess["cred"]), p_doc["ask"]: ("as_dana", p_sess["cred"])}
    answers = {b_doc["ask"]: (b_ask, {"channel": "link", "asker": "as_eli", "person": "pe_eli"}),
               p_doc["ask"]: (p_ask, None)}
    if state == "other":
        c.auth, c.cookie, c.cred = b_auth, b_cookie, b_sess["cred"]
        _answer_all(w, c, answers)
        return c
    if state in ("none", "unknown"):
        c.cookie = None if state == "none" else P.b64u(os.urandom(32))
        _answer_all(w, c, answers)
        return c
    auth, sess, cookie = _device(w, "as_dana")
    c.auth, c.cookie, c.cred = auth, cookie, sess["cred"]
    if state == "pending":
        _confirm(w, "as_dana", c.cred, confirm=False)
    elif state != "registered":
        _confirm(w, "as_dana", c.cred)
    if state == "old_genesis":                       # its code also relayed on the direct path, as the app sends it
        w.gate.relay_nonce(w.narrow("asker.nonce", {"asker": "as_dana", "cred_sha256": c.cred,
                                                    "nonce": P.b64u(os.urandom(8)), "ts": 1}, chain="askers"))
    doc, ask = w.ask(auth, sess, text="Free on Sunday?")
    c.asks[doc["ask"]] = ("as_dana", c.cred)
    if state not in UNCONFIRMED:
        answers[doc["ask"]] = (ask, None)
    _answer_all(w, c, answers)
    w.invite(asker="as_dana", person="pe_dana")      # "Send again": cuts nothing (C §14.2)
    w.clock.t += 60
    if state == "revoked":
        w.owner.commit("askers", "asker.revoke", "as_dana", {"asker": "as_dana", "cred_sha256": c.cred})
    elif state == "revoked_direct":
        w.gate.narrow(w.narrow("asker.revoke", {"asker": "as_dana", "cred_sha256": c.cred}, chain="askers"))
    elif state == "suspended":
        w.owner.commit("askers", "asker.suspend", "as_dana", {"asker": "as_dana", "on": True})
    elif state == "reinvited":
        w.owner.commit("askers", "asker.revoke", "as_dana", {"asker": "as_dana"})
        w.clock.t += 60
        w.owner.now_ms = int(w.clock.t * 1000)
        w.invite(asker="as_dana", person="pe_dana")
    elif state == "old_genesis":
        _reset(w)
    return c


@pytest.fixture(scope="module")
def callers(tmp_path_factory):
    made = {}

    def get(state):
        if state not in made:
            made[state] = build(tmp_path_factory.mktemp(state), state)
        return made[state]
    yield get
    for c in made.values():
        c.srv.close()


@pytest.fixture(autouse=True)
def no_hold(monkeypatch):
    monkeypatch.setattr(G, "HOLD_S", 0.0)
    monkeypatch.setattr(G, "JITTER_S", 0.0)


def stranger(c, method):
    return c.srv.call(method, "/nothing", {} if method == "POST" else None)


def same_as_stranger(c, method, path, body=None):
    st, _, doc = c.srv.call(method, path, body if method == "POST" else None, cookie=c.cookie)
    s_st, _, s_doc = stranger(c, method)
    assert (st, doc) == (s_st, s_doc) == (404, {"error": "not_found"}), (c.state, method, path, st, doc)


def signed_ask(c, text="Can we meet on Monday?"):
    st, _, opt = c.srv.call("POST", "/v1/asks/options", {"x": 1}, cookie=c.cookie)
    ask = {"text": text, "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}
    if st != 200:                                    # cut off: the passkey still signs, the gate must still refuse
        opt = {"gate_nonce": P.b64u(os.urandom(16)), "ts": int(c.w.clock() * 1000)}
    a = c.auth.assert_(P.webauthn_challenge(opt["gate_nonce"], opt["ts"], P.ask_sha256(ask)))
    return {"ask": ask, "asker": "as_mallory",
            "assertion": {**a, "gate_nonce": opt["gate_nonce"], "ts": opt["ts"]}}


def signed_sub(c):
    sub = {"endpoint": f"https://fcm.push.example.test/send/{os.urandom(4).hex()}", "p256dh": "BPk", "auth": "QQ"}
    st, _, opt = c.srv.call("POST", "/v1/push/options", {"x": 1}, cookie=c.cookie)
    if st != 200:
        opt = {"gate_nonce": P.b64u(os.urandom(16)), "ts": int(c.w.clock() * 1000)}
    a = c.auth.assert_(P.webauthn_challenge(opt["gate_nonce"], opt["ts"], P.dhash(sub)))
    return {"subscription": sub, "assertion": {**a, "gate_nonce": opt["gate_nonce"], "ts": opt["ts"]}}


# ── the cells: one function per route, each asserting what the spec gives every caller state ──

def get_session(c):
    if c.state in OUT:
        return same_as_stranger(c, "GET", "/v1/session")
    st, _, doc = c.srv.call("GET", "/v1/session", cookie=c.cookie)
    # `nonce`: whether GET /v1/nonce has its code now, which only the pending device's has (null once confirmed);
    # `nonce_id` which one it is, a hash of it (tests/test_frontdesk_gate_held.py), and null for none
    pending = c.state == "pending"
    assert st == 200 and doc == {"asker": c.asker, "cred": c.cred, "device": DEVICE[c.state], "nonce": pending,
                                 "nonce_id": doc["nonce_id"] if pending else None}, (c.state, doc)
    assert not pending or G.nonce_id(c.w.gate.nonce_for({"asker": c.asker, "cred": c.cred})) == doc["nonce_id"]


def get_approvers(c):
    if c.state in OUT:
        return same_as_stranger(c, "GET", "/v1/approvers")
    st, _, doc = c.srv.call("GET", "/v1/approvers", cookie=c.cookie)
    owner = c.w.owner.state()
    # the committed genesis (PROTOCOL.md §4): its own hash is the fingerprint the page pins
    assert st == 200 and P.hx(P.unb64u(doc["genesis"])) == owner.fingerprint
    assert len(doc["records"]) == len(owner.records["approvers"])           # the whole chain, to every device


def get_nonce(c):
    if c.state in OUT:
        return same_as_stranger(c, "GET", "/v1/nonce")
    st, _, doc = c.srv.call("GET", "/v1/nonce", cookie=c.cookie)
    assert st == 200
    if c.state == "pending":                         # its own, and only its own
        body = doc["nonce"]["leaf"]["body"]
        assert (body["asker"], body["cred_sha256"]) == (c.asker, c.cred)
    else:                                            # confirmed: null; never named: none
        assert doc == {"nonce": None}, (c.state, doc)


def get_asks(c):
    if c.state in OUT:
        return same_as_stranger(c, "GET", "/v1/asks")
    st, _, doc = c.srv.call("GET", "/v1/asks", cookie=c.cookie)
    assert st == 200
    got = {a["id"]: a for a in doc["asks"]}
    mine = {i for i, (asker, cred) in c.asks.items() if cred == c.cred}
    if c.state in UNCONFIRMED:
        allowed = mine
    else:
        allowed = {i for i, (asker, _) in c.asks.items() if asker == c.asker}
    for i in got:                                    # nothing of another asker, nor (unconfirmed) another device's
        known = c.asks.get(i)
        assert (i in allowed) if known else c.w.gate.store.one(
            "SELECT cred FROM asks WHERE id=?", (i,))[0] == c.cred, (c.state, i)
    assert allowed <= set(got), (c.state, allowed - set(got))
    for i in allowed & c.answered:                   # delivered answers stay, suspended or not
        assert got[i]["state"] == "answered" and got[i]["answer"]["body"]["text"], (c.state, i)
    for i in set(got) - c.answered:
        assert "answer" not in got[i]


def post_options(path):
    def cell(c):
        if c.state in OUT:
            return same_as_stranger(c, "POST", path, {"x": 1})
        st, _, doc = c.srv.call("POST", path, {"x": 1}, cookie=c.cookie)
        assert st == 200 and set(doc) == {"gate_nonce", "ts"}, (c.state, st, doc)
    return cell


def post_asks(c):
    body = signed_ask(c) if c.auth else {"ask": {"text": "Hi?", "owner_only": False, "lang": "en", "tz": "UTC"}}
    if c.state in OUT:
        return same_as_stranger(c, "POST", "/v1/asks", body)
    queued = len(c.w.gate.store.q("SELECT 1 FROM inbound"))
    st, _, doc = c.srv.call("POST", "/v1/asks", body, cookie=c.cookie)
    assert st == 200 and re.fullmatch(r"ak_[A-Z2-7]{16}", doc["ask"]), (c.state, st, doc)
    row = c.w.gate.store.one("SELECT asker, cred FROM asks WHERE id=?", (doc["ask"],))
    assert row == (c.asker, c.cred)                  # the session's asker and device, never the body's
    if c.state == "registered":                      # the chain names no device of it yet: held, not forwarded; desk-core
        kinds = [k for (k,) in c.w.gate.store.q("SELECT kind FROM inbound ORDER BY seq")][queued:]   # hears the count
        assert doc["state"] == "held" and kinds == ["held"]
    else:                                            # forwarded: desk-core decides
        assert doc["state"] == "sent" and len(c.w.gate.store.q("SELECT 1 FROM inbound")) == queued + 1


def post_push(c):
    body = signed_sub(c) if c.auth else {"subscription": {"endpoint": "https://fcm.push.example.test/x",
                                                          "p256dh": "BPk", "auth": "QQ"}}
    if c.state in OUT:
        return same_as_stranger(c, "POST", "/v1/push", body)
    st, _, doc = c.srv.call("POST", "/v1/push", body, cookie=c.cookie)
    assert st == 200, (c.state, st, doc)
    assert c.w.gate.store.one("SELECT asker FROM push WHERE cred=?", (c.cred,)) == (c.asker,)


def delete_session(c):
    """C §14.2: sign out on this device ends this session; the device stays registered, confirmed and subscribed. The
    cell signs in a session of its own to end, so the caller's stays for the other cells."""
    if c.state in OUT:
        return same_as_stranger(c, "DELETE", "/v1/session")
    before = c.srv.call("GET", "/v1/session", cookie=c.cookie)[::2]                  # status and body
    _, _, cookie = login(c, c.auth)
    st, h, doc = c.srv.call("DELETE", "/v1/session", cookie=cookie)
    assert (st, doc) == (200, {"ok": True}), (c.state, st, doc)
    assert h["Set-Cookie"] == f"{G.COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0"
    c.w.gate.view()
    assert c.w.gate.session(cookie) is None
    same_as_stranger(_with(c, cookie), "GET", "/v1/session")
    same_as_stranger(_with(c, cookie), "DELETE", "/v1/session")                         # once only
    assert c.srv.call("GET", "/v1/session", cookie=c.cookie)[::2] == before           # its other session, untouched
    assert c.w.gate.store.one("SELECT asker FROM creds WHERE cred=?", (c.cred,)) == (c.asker,)


def _with(c, cookie):
    other = Caller(c.w, c.srv, c.state)
    other.cookie = cookie
    return other


def cookie_ignored(path, body):
    """A route the cookie does not authorise: the same answer with this caller's cookie as with none."""
    def cell(c):
        with_cookie = c.srv.call("POST", path, body, cookie=c.cookie)
        without = c.srv.call("POST", path, body)
        assert (with_cookie[0], with_cookie[2]) == (without[0], without[2]), (c.state, path)
    return cell


def post_login_options(c):
    st, _, doc = c.srv.call("POST", "/v1/webauthn/login/options", {"x": 1}, cookie=c.cookie)
    assert st == 200 and set(doc) == {"nonce", "rp_id"}


def login(c, auth):
    _, _, opt = c.srv.call("POST", "/v1/webauthn/login/options", {"x": 1})
    x = auth.assert_(P.unb64u(opt["nonce"]))
    st, h, doc = c.srv.call("POST", "/v1/webauthn/login", {"id": x["cred"], "nonce": opt["nonce"], **x})
    cookie = re.search(G.COOKIE + r"=([^;]+)", h.get("Set-Cookie", "")) if st == 200 else None
    return st, doc, cookie.group(1) if cookie else None


def post_login(c):
    cookie_ignored("/v1/webauthn/login", {"id": "x", "nonce": "y"})(c)
    if c.auth is None:                               # no passkey: nothing more to sign in with
        return
    st, doc, cookie = login(c, c.auth)
    if c.state in OUT:                               # the same answer as a passkey desk-gate never saw
        assert (st, doc, cookie) == login(c, W.SoftAuthenticator(RP, ORIGIN))[:2] + (None,), (c.state, st, doc)
        return
    assert st == 200 and doc == {"asker": c.asker}, (c.state, st, doc)
    sess = c.w.gate.session(cookie)
    assert (sess["asker"], sess["cred"]) == (c.asker, c.cred)


ROWS = {
    ("GET", "/v1/session"): get_session,
    ("DELETE", "/v1/session"): delete_session,
    ("GET", "/v1/approvers"): get_approvers,
    ("GET", "/v1/nonce"): get_nonce,
    ("GET", "/v1/asks"): get_asks,
    ("POST", "/v1/asks/options"): post_options("/v1/asks/options"),
    ("POST", "/v1/push/options"): post_options("/v1/push/options"),
    ("POST", "/v1/asks"): post_asks,
    ("POST", "/v1/push"): post_push,
    ("POST", "/v1/webauthn/login/options"): post_login_options,
    ("POST", "/v1/webauthn/login"): post_login,
    ("POST", "/v1/webauthn/register/options"): cookie_ignored("/v1/webauthn/register/options",
                                                              {"invite": P.b64u(os.urandom(16))}),
    ("POST", "/v1/webauthn/register"): cookie_ignored("/v1/webauthn/register",
                                                      {"invite": P.b64u(os.urandom(16)), "nonce": "x"}),
    ("POST", "/v1/narrow"): cookie_ignored("/v1/narrow", {"signed": {"env": {}, "leaves": [], "sig": ""}}),
    ("POST", "/v1/nonce"): cookie_ignored("/v1/nonce", {"signed": {"env": {}, "leaves": [], "sig": ""}}),
}


def test_every_route_has_a_row():
    assert set(ROWS) == set(G.ROUTES)


@pytest.mark.parametrize("state", list(STATES))
@pytest.mark.parametrize("route", list(ROWS), ids=[f"{m} {p}" for m, p in ROWS])
def test_cell(callers, route, state):
    ROWS[route](callers(state))


# ── what the matrix's cells cannot show alone ──

def test_revoking_a_device_deletes_its_push_subscription(tmp_path):
    """C §14.2: on the askers chain and on the narrowing path alike; another device's stays."""
    w = World(tmp_path)
    devices = []
    for i in range(3):                  # each device through its own link: a re-invite cuts off the one before
        auth, sess, _ = w.register(token=w.token if i == 0 else w.invite(asker="as_dana", person="pe_dana"))
        c = w.gate.challenge("push", session=sess["id"])
        sub = {"endpoint": f"https://fcm.push.example.test/{sess['cred'][:8]}", "p256dh": "BPk", "auth": "QQ"}
        a = auth.assert_(P.webauthn_challenge(c["nonce"], c["ts"], P.dhash(sub)))
        w.gate.subscribe(sess, {"subscription": sub, "assertion": {**a, "gate_nonce": c["nonce"], "ts": c["ts"]}})
        devices.append(sess["cred"])
    subs = lambda: {r[0] for r in w.gate.store.q("SELECT cred FROM push")}  # noqa: E731
    assert subs() == set(devices)
    w.owner.commit("askers", "asker.revoke", "as_dana", {"asker": "as_dana", "cred_sha256": devices[0]})
    w.gate.view()
    assert subs() == set(devices[1:])
    w.gate.narrow(w.narrow("asker.revoke", {"asker": "as_dana", "cred_sha256": devices[1]}, chain="askers"))
    assert subs() == {devices[2]}


def test_a_code_ready_notice_goes_only_to_the_device_whose_code_it_is(tmp_path):
    w = World(tmp_path)
    creds = []
    for i in range(2):
        tok = w.token if i == 0 else w.invite(asker="as_dana", person="pe_dana")
        _, sess, _ = w.register(token=tok)
        w.gate.store.q("INSERT INTO push(cred, asker, sub, at) VALUES(?,?,?,?)",
                       (sess["cred"], "as_dana", json.dumps({"endpoint": f"https://a.push.example.test/{tok.hex()}"}),
                        0))
        creds.append((sess["cred"], tok.hex()))
    w.gate.relay_nonce(w.narrow("asker.nonce", {"asker": "as_dana", "cred_sha256": creds[1][0],
                                                "nonce": P.b64u(os.urandom(8)), "ts": 1}, chain="askers"))
    assert [s["endpoint"] for s in w.push.sent] == [f"https://a.push.example.test/{creds[1][1]}"]



def test_an_answer_notice_goes_only_to_the_devices_that_can_read_it(tmp_path):
    """The #131 review's L5: an answer's notice goes to the device that sent the ask, confirmed or not, and to the
    asker's confirmed devices, never to her other unconfirmed ones (which do not see the ask, C §14.2)."""
    w = World(tmp_path)
    devices = {}
    for name in ("sender", "confirmed", "unconfirmed"):
        auth, sess, _ = w.register(token=w.token if name == "sender" else w.invite(asker="as_dana", person="pe_dana"))
        w.gate.store.q("INSERT INTO push(cred, asker, sub, at) VALUES(?,?,?,?)",
                       (sess["cred"], "as_dana", json.dumps({"endpoint": f"https://a.push.example.test/{name}"}), 0))
        devices[name] = (auth, sess)
    _confirm(w, "as_dana", devices["confirmed"][1]["cred"])
    _confirm(w, "as_dana", devices["unconfirmed"][1]["cred"], confirm=False)
    doc, ask = w.ask(*devices["sender"])
    w.gate.accept_answer(w.answer(doc["ask"], ask))
    w.clock.t = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (doc["ask"],))[0] + 1
    w.push.sent.clear()
    w.gate.tick()
    assert sorted(s["endpoint"].rsplit("/", 1)[1] for s in w.push.sent) == ["confirmed", "sender"]

def test_a_stranger_post_leaves_the_connection_in_step(tmp_path):
    """The 404 for a session route comes before the body is used, but the body is read first all the same: the next
    request on the same keep-alive connection is answered as itself."""
    w = World(tmp_path)
    srv = Server(w.gate)
    try:
        body = json.dumps({"ask": {"text": "x" * 500}}).encode()
        req = (b"POST /v1/asks HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: "
               + str(len(body)).encode() + b"\r\n\r\n" + body
               + b"GET /v1/session HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        with socket.create_connection(("127.0.0.1", srv.port), timeout=10) as s:
            s.sendall(req)
            raw = b""
            while chunk := s.recv(65536):
                raw += chunk
        statuses = re.findall(rb"HTTP/1\.1 (\d{3})", raw)
        assert statuses == [b"404", b"404"] and b"Bad request" not in raw, raw[:400]
    finally:
        srv.close()


def _raw(srv, req: bytes) -> bytes:
    """One connection: send `req` whole, read until desk-gate closes it."""
    with socket.create_connection(("127.0.0.1", srv.port), timeout=10) as s:
        s.sendall(req)
        raw = b""
        while chunk := s.recv(65536):
            raw += chunk
    return raw


SMUGGLED = b"GET /v1/smuggled HTTP/1.1\r\nHost: x\r\n\r\n"


def test_a_get_with_a_body_leaves_the_connection_in_step(tmp_path, capsys):
    """The review's H2: a GET's body is read off the connection too, never taken as a request of its own."""
    w = World(tmp_path)
    srv = Server(w.gate)
    try:
        raw = _raw(srv, b"GET /v1/session HTTP/1.1\r\nHost: x\r\nContent-Length: " + str(len(SMUGGLED)).encode()
                   + b"\r\n\r\n" + SMUGGLED + b"GET /nothing HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    finally:
        srv.close()
    assert re.findall(rb"HTTP/1\.1 (\d{3})", raw) == [b"404", b"404"], raw[:400]
    log = capsys.readouterr().err
    assert "/v1/smuggled" not in log and "GET /nothing 404" in log


def _one_answer(raw: bytes) -> bytes:
    """The status of the one answer `raw` holds, asserting nothing follows its body on the connection (a line the
    gate took as another request would be answered, with or without a status line)."""
    head, sep, rest = raw.partition(b"\r\n\r\n")
    n = int(re.search(rb"(?i)\r\ncontent-length: *(\d+)", head).group(1))
    assert sep and len(rest) == n, raw[:600]
    return head[9:12]


@pytest.mark.parametrize("method,route,signed_in,status", [("POST", "/v1/asks", True, b"400"),
                                                           ("GET", "/v1/session", True, b"400"),
                                                           ("POST", "/v1/asks", False, b"404"),
                                                           ("POST", "/nothing", True, b"404")])
def test_a_chunked_body_is_refused_and_the_connection_closed(tmp_path, capsys, method, route, signed_in, status):
    """A body of unknown length (chunked, as an edge may forward one) is never read as requests: one answer, then the
    connection closes, and what the chunks held never reaches a route. Without a session it is the same 404 as ever."""
    w = World(tmp_path)
    cookie = w.register()[2] if signed_in else None
    srv = Server(w.gate)
    chunk = b'{"x": 1}' + SMUGGLED
    try:
        raw = _raw(srv, method.encode() + b" " + route.encode() + b" HTTP/1.1\r\nHost: x\r\n"
                   b"Transfer-Encoding: chunked\r\n" + (f"Cookie: {G.COOKIE}={cookie}\r\n".encode() if cookie else b"")
                   + b"\r\n" + f"{len(chunk):x}".encode() + b"\r\n" + chunk + b"\r\n0\r\n\r\n" + SMUGGLED)
    finally:
        srv.close()
    assert _one_answer(raw) == status
    assert "/v1/smuggled" not in capsys.readouterr().err


def test_a_body_over_the_limit_is_not_read_and_the_connection_closes(tmp_path):
    w = World(tmp_path)
    srv = Server(w.gate)
    try:
        raw = _raw(srv, b"POST /v1/webauthn/login/options HTTP/1.1\r\nHost: x\r\nContent-Length: "
                   + str(G.MAX_BODY + 1).encode() + b"\r\n\r\n" + SMUGGLED)
    finally:
        srv.close()
    assert _one_answer(raw) == b"400"


@pytest.mark.parametrize("method", ["HEAD", "PUT", "PATCH", "OPTIONS", "BREW"])
def test_any_other_method_gets_the_same_404_as_an_unknown_path(tmp_path, method):
    """The review's L8: no 501 page; the same JSON 404 as a path desk-gate does not serve, headers only for HEAD."""
    w = World(tmp_path)
    srv = Server(w.gate)
    try:
        raw = _raw(srv, method.encode() + b" /v1/session HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        delete = _raw(srv, b"DELETE /v1/asks HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        unknown = _raw(srv, b"GET /nothing HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
    finally:
        srv.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 404") and b"application/json" in head and b"text/html" not in raw
    assert body == (b"" if method == "HEAD" else unknown.partition(b"\r\n\r\n")[2])
    assert delete.partition(b"\r\n\r\n")[2] == unknown.partition(b"\r\n\r\n")[2]    # DELETE serves one path


def test_a_post_another_page_sends_gets_the_same_404(tmp_path):
    """The review's L6: a POST whose browser names another origin is answered as a path desk-gate does not serve; one
    from the asker page, or with no Origin (the owner's app, desk-core), is served."""
    w = World(tmp_path)
    srv = Server(w.gate)
    body = b'{"x": 1}'

    def post(origin):
        extra = b"Origin: " + origin.encode() + b"\r\n" if origin else b""
        return _raw(srv, b"POST /v1/webauthn/login/options HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                    + extra + b"Content-Length: " + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
    try:
        assert post("https://elsewhere.example.test").startswith(b"HTTP/1.1 404")
        assert post(ORIGIN + ".example.test").startswith(b"HTTP/1.1 404")
        assert post(ORIGIN).startswith(b"HTTP/1.1 200")
        assert post(None).startswith(b"HTTP/1.1 200")
    finally:
        srv.close()


def test_the_edges_rate_limit_and_desk_gates_answer_alike(tmp_path, monkeypatch):
    """C §9.1: both limits show one line, so both answer the same 429 body (the page reads the status)."""
    with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "stack", "public",
                           "asker-edge.Caddyfile"), encoding="utf-8") as f:
        edge = re.search(r"handle_errors 429 \{.*?respond `([^`]*)` 429", f.read(), re.S).group(1)
    w = World(tmp_path)
    _, _, cookie = w.register()
    monkeypatch.setattr(G, "RATE_MAX", 0)
    srv = Server(w.gate)
    try:
        st, _, doc = srv.call("POST", "/v1/asks/options", {"x": 1}, cookie=cookie)
    finally:
        srv.close()
    assert st == 429 and json.loads(edge) == doc == {"error": "rate"}
    assert hashlib.sha256(json.dumps(doc, separators=(",", ":")).encode()).digest() == \
        hashlib.sha256(edge.encode()).digest()


def test_sign_out_from_another_page_or_with_a_body_ends_nothing(tmp_path):
    """C §14.2's DELETE /v1/session, as the review's L6 holds for a POST: another page's DELETE (its browser names it in
    Origin) gets the same 404 as a path desk-gate does not serve, and a DELETE with a body is a bare 400; the session
    stays live after both. The page's own, with no body, ends it."""
    w = World(tmp_path)
    srv = Server(w.gate)
    _, _, cookie = w.register()

    def delete(origin=None, body=b""):
        extra = (b"Origin: " + origin.encode() + b"\r\n" if origin else b"") + \
            (b"Content-Length: " + str(len(body)).encode() + b"\r\n" if body else b"")
        return _raw(srv, b"DELETE /v1/session HTTP/1.1\r\nHost: x\r\nCookie: " + f"{G.COOKIE}={cookie}".encode()
                    + b"\r\n" + extra + b"Connection: close\r\n\r\n" + body)
    try:
        assert delete("https://elsewhere.example.test").startswith(b"HTTP/1.1 404")
        assert w.gate.session(cookie) is not None
        assert delete(ORIGIN, b'{"all": true}').startswith(b"HTTP/1.1 400")
        assert w.gate.session(cookie) is not None
        assert delete(ORIGIN).startswith(b"HTTP/1.1 200")
        assert w.gate.session(cookie) is None
    finally:
        srv.close()
