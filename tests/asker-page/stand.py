# SPDX-License-Identifier: AGPL-3.0-only
"""A stand for the asker page's browser tests: the static page served with the edge's headers, a real desk-gate
(frontdesk/gate.py) on the same origin under /v1/, an invented owner who signs, and a control route the test drives
(the owner's app and desk-core's part). Never part of a deployment.

  python3 tests/asker-page/stand.py --port 0      prints one JSON line {port, fragment}, then serves until killed

Control (POST /__stand/<what>, JSON): pending (the owner records the device, and sends a nonce unless {nonce: false};
the asks desk-gate held for it go), nonce, confirm, fail (desk-core refused the newest ask), answer {text, forge?},
approvers (the doc GET
/v1/approvers gives a signed-in page), advance {seconds}, words, evil_v1 {on}, repeat {on} (a gate listing every ask
twice), down {on} (desk-gate gone: every /v1/ answer is the edge's 503), edge_rate {paths} (the edge's rate limit on
those /v1/ paths: its 429, read from stack/public/asker-edge.Caddyfile), gate_rate {max} (desk-gate's own per-session
limit, RATE_MAX, set to max; null restores it), and gate_forge {case} (a compromised desk-gate holding its own keys,
serving a changed answer for the newest ask; see `_forge`; case "off" stops it).

ASKER_PAGE_DIR serves the page from another directory (the browser tests' mutants of app.js and lib.js)."""
import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.parse
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [os.path.join(ROOT, "frontdesk"), os.path.join(ROOT, "tests")]

import chains as CH  # noqa: E402
import gate as G  # noqa: E402
import proto as P  # noqa: E402
from gate_kit import Clock, World, Yes  # noqa: E402

EDGE = os.path.join(ROOT, "stack", "public", "asker-edge.Caddyfile")
RATE_MAX = G.RATE_MAX


def edge_429() -> bytes:
    """The body the edge's rate limit answers with, as its Caddyfile writes it."""
    with open(EDGE, encoding="utf-8") as f:
        return re.search(r"handle_errors 429 \{.*?respond `([^`]*)` 429", f.read(), re.S).group(1).encode()


PAGE = os.environ.get("ASKER_PAGE_DIR") or os.path.join(ROOT, "stack", "public", "asker")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css"}
# what the edge forces (stack/public/Caddyfile.tmpl, the asker site)
PAGE_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
            "worker-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def make(port: int, stand_dir: str):
    origin = f"http://localhost:{port}"
    import gate_kit
    gate_kit.RP, gate_kit.ORIGIN = "localhost", origin
    w = World(stand_dir, sender=Yes(), clock=Clock(),
              components=("desk-core", "day-signer", "desk-llm-proxy", "draft-check"))
    w.gate.cfg.rp_id, w.gate.cfg.origin = "localhost", origin
    w.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    return w


class Stand(G.Handler):
    world: World = None
    serve_html_under_v1 = False
    gate_down = False
    repeat_asks = False
    edge_rate: tuple = ()
    # what a compromised gate serves instead: {"session_asker": str, "asks": {id: changes, or None to leave it out},
    # "extra": [asks]}
    forged: dict = {}
    # a compromised gate serving another approvers chain to a signed-in page: {genesis, records} in place of its own
    approvers_served: dict = {}

    def _static(self, path: str) -> None:
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        if "/" in name or name not in ("index.html", "boot.js", "style.css", "lib.js", "words.js", "app.js", "sw.js"):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        with open(os.path.join(PAGE, name), "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", TYPES[os.path.splitext(name)[1]])
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy", PAGE_CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _down(self):
        # what the edge answers while desk-gate is down (stack/public/Caddyfile.tmpl, handle_errors)
        data = b'{"error":"down"}'
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _rate(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)                       # the edge reads the request before it answers
        data = edge_429()
        self.send_response(429)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/v1/"):
            if self.gate_down:
                return self._down()
            if path in self.edge_rate:
                return self._rate()
            if self.serve_html_under_v1:
                return self._evil_html()
            if path == "/v1/approvers" and self.approvers_served and self.gate.session(self._cookie()):
                return self._send(200, {**self.gate.approvers_doc(),
                                        **{k: v for k, v in self.approvers_served.items() if k != "head"}})
            if self.repeat_asks and path == "/v1/asks" and (rsess := self.gate.session(self._cookie())):
                asks = self.gate.asks(rsess)
                return self._send(200, {"asks": asks + asks})
            sess = self.gate.session(self._cookie()) if self.forged else None
            if sess and path == "/v1/session" and "session_asker" in self.forged:
                return self._send(200, {"asker": self.forged["session_asker"], "cred": sess["cred"],
                                        "device": "confirmed"})
            if sess and path == "/v1/asks":
                asks = [{**a, **self.forged.get("asks", {}).get(a["id"], {})} for a in self.gate.asks(sess)
                        if self.forged.get("asks", {}).get(a["id"], {}) is not None]
                return self._send(200, {"asks": asks + self.forged.get("extra", [])})
            return G.Handler.do_GET(self)
        return self._static(path)

    def _evil_html(self):
        # a compromised gate trying to serve script on the page's origin: the edge's forced headers sandbox it
        data = b"<script>document.title='pwned'</script>"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/__stand/"):
            return self._control(path[len("/__stand/"):])
        if self.gate_down:
            return self._down()
        if path in self.edge_rate:
            return self._rate()
        return G.Handler.do_POST(self)

    def _control(self, what: str):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        w = self.world
        out = {}
        creds = w.gate.store.q("SELECT cred, asker FROM creds ORDER BY at")
        if what in ("pending", "nonce"):
            cred, asker = creds[-1]
            if what == "pending":
                w.owner.commit("askers", "asker.pending", asker, {"asker": asker, "cred_sha256": cred})
                w.gate.release_held()                    # as desk-gate's own loop does: what it held goes now
            if body.get("nonce") is False:
                return self._reply({})
            nonce = P.b64u(os.urandom(8))
            w.owner.commit("askers", "asker.nonce", asker,
                           {"asker": asker, "cred_sha256": cred, "nonce": nonce, "ts": 1})
            pub = w.gate.store.one("SELECT pub FROM creds WHERE cred=?", (cred,))[0]
            out = {"code": P.confirmation_code(pub, asker, nonce)}
        elif what == "confirm":
            cred, asker = creds[-1]
            w.owner.commit("askers", "asker.confirm", asker, {"asker": asker, "cred_sha256": cred})
        elif what == "fail":                              # desk-core refused the newest ask (a 4xx at intake)
            # the stand's clock stands still between asks: the newest is the last row
            ask_id = w.gate.store.one("SELECT id FROM asks WHERE delivered=0 ORDER BY received DESC, rowid DESC")[0]
            w.gate.fail(ask_id, "refused")
        elif what == "answer":
            ask_id, ask = w.gate.store.one("SELECT id, ask FROM asks WHERE delivered=0 ORDER BY received DESC")
            item = w.answer(ask_id, json.loads(ask), text=body.get("text", "Mostly free on Friday."))
            w.gate.accept_answer(item)
            if body.get("forge") == "body":                  # a compromised gate rewording the owner's answer
                row = json.loads(w.gate.store.one("SELECT answer FROM asks WHERE id=?", (ask_id,))[0])
                row["body"]["text"] = "Free all week, come over."
                w.gate.store.q("UPDATE asks SET answer=? WHERE id=?", (json.dumps(row), ask_id))
            w.clock.t = w.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0] + 1
            w.gate.tick()                                    # the slot: the gate checks it again and lets it out
        elif what == "gate_forge":
            type(self).forged = self._forge(body["case"])
            out = {"forged": type(self).forged.get("text", "")}
        elif what == "approvers":                         # the doc a signed-in page gets (GET /v1/approvers)
            out = w.gate.approvers_doc()
        elif what == "advance":
            w.clock.t += float(body.get("seconds", 0))
            w.gate.tick()
        elif what == "invite":                           # a fresh invite for another asker: its link's fragment
            tok = w.invite(body["asker"], body["person"])
            out = {"fragment": f"#i={body['asker']}&t={P.b64u(tok)}&f={w.owner.state().fingerprint}"}
        elif what == "approver_add":                     # the owner adds a device: the approvers head moves on
            key = P.new_key()
            kid = P.key_id(P.pub_of(key))
            w.owner.commit("approvers", "approver.add", f"approver:{kid}",
                           {"key": kid, "pub": P.pub_of(key), "kind": "hardware"})
            out = {"head": w.owner.state().heads["approvers"]}
        elif what == "approvers_fork":
            # a gate serving a fork as long as the real chain: its last approvers record left out, another in its place
            type(self).approvers_served = self._fork() if body.get("on") else {}
            out = {"head": type(self).approvers_served.get("head")}
        elif what == "owner_name":                       # the owner signs another display name
            w.owner.commit("release", "owner.name", "owner.name", {"name": body["name"], "lang": "en"})
        elif what == "words":
            w.owner.commit("release", "wording.set", "wording:en",
                           {"lang": "en", "templates": {"holding": "Thanks, {owner} will see this soon."}})
        elif what == "evil_v1":
            type(self).serve_html_under_v1 = bool(body.get("on"))
        elif what == "repeat":                            # a gate listing every ask twice
            type(self).repeat_asks = bool(body.get("on"))
        elif what == "down":
            type(self).gate_down = bool(body.get("on"))
        elif what == "edge_rate":
            type(self).edge_rate = tuple(body.get("paths") or ())
        elif what == "gate_rate":
            G.RATE_MAX = RATE_MAX if body.get("max") is None else int(body["max"])
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        return self._reply(out)

    def _forge(self, case: str) -> dict:
        """A compromised desk-gate: it holds its own keys and serves what it likes, but cannot sign as the owner. Each
        case changes one thing about the answer to the newest ask of as_dana's, the one the browser just sent; `text`
        is the text it would have the page show."""
        if case == "off":
            return {}
        w = self.world
        if case == "owner_asker_extra":
            # the owner's genuine answer to another asker (Bob), listed as one more ask of hers under its own id and
            # hash: what another device of hers, holding no ask of its own to match, must still refuse. On its own:
            # her asks' texts may be gone (desk-gate drops a text once it is passed on)
            o = {"text": "Are you around on Sunday?", "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}
            oid, oh, now = "ak_" + os.urandom(6).hex(), P.ask_sha256(o), int(w.clock.t * 1000)
            text = "Sunday works, Bob."
            item = w.answer(oid, o, text=text, to={"channel": "link", "asker": "as_bob", "person": "pe_bob"})
            d = item["decision"]
            pf = G.page_form(d["env"], d["page"]["leaf"], d["page"]["index"], d["page"]["path"], d["sig"])
            return {"text": text, "extra": [{"id": oid, "ask_sha256": oh, "received_at": now,
                                             "no_answer_after": now + 86400000, "state": "answered", "answered_at": now,
                                             "visible_until": now + 86400000,
                                             "answer": {**pf, "body": {"text": text}}}]}
        ask_id, ask, cred, received = w.gate.store.one(
            "SELECT id, ask, cred, received FROM asks WHERE asker='as_dana' ORDER BY received DESC, rowid DESC")
        ask = json.loads(ask)
        h = P.ask_sha256(ask)
        now = int(w.clock.t * 1000)
        shown = {"state": "answered", "answered_at": now, "visible_until": now + 86400000}

        def other_ask(asker, text):          # another ask in the gate's store, as if it had come in
            o = {**ask, "text": text}
            oid = "ak_" + os.urandom(6).hex()
            w.gate.store.q("INSERT INTO asks(id, asker, cred, ask_sha256, ask, received, close_at) "
                           "VALUES(?,?,?,?,?,?,?)", (oid, asker, cred, P.ask_sha256(o), json.dumps(o), received,
                                                     received + 7 * 86400))
            return oid, o, P.ask_sha256(o)

        def owner_signed(oid, o, text, to=None):   # the owner's genuine answer to `oid`, as the page gets it
            d = w.answer(oid, o, text=text, to=to)["decision"]
            pf = G.page_form(d["env"], d["page"]["leaf"], d["page"]["index"], d["page"]["path"], d["sig"])
            return {**pf, "body": {"text": text}}

        if case == "owner_text":             # the owner's answer to this ask, its text replaced
            ans = owner_signed(ask_id, ask, "Free on Friday.")
            text = "Free all week, come over."
            return {"text": text, "asks": {ask_id: {**shown, "answer": {**ans, "body": {"text": text}}}}}
        if case == "owner_ask_sha256":       # this ask's id, signed for another text the gate sent desk-core under it
            o = {**ask, "text": "Are you free all month?"}
            text = "Free all month."
            return {"text": text, "asks": {ask_id: {**shown, "ask_sha256": P.ask_sha256(o),
                                                    "answer": owner_signed(ask_id, o, text)}}}
        if case == "owner_to_bob":           # this ask, the owner's answer to another asker; the session says it is hers
            text = "Free on Friday, Bob."
            ans = owner_signed(ask_id, ask, text, to={"channel": "link", "asker": "as_bob", "person": "pe_dana"})
            return {"text": text, "session_asker": "as_bob", "asks": {ask_id: {**shown, "answer": ans}}}
        if case == "owner_id":               # this ask's answer, under an id the page never asked
            text = "Free on Friday, yes."
            return {"text": text, "asks": {ask_id: {"state": "waiting", "answer": None}},
                    "extra": [{"id": "ak_" + os.urandom(6).hex(), "ask_sha256": h, "received_at": now,
                               "no_answer_after": now + 86400000, **shown, "answer": owner_signed(ask_id, ask, text)}]}
        if case in ("owner_ask", "owner_asker"):
            # the owner's signed answer to another ask: another of hers, or Bob's in her very words (and the session
            # says she is Bob)
            bob = case == "owner_asker"
            oid, o, oh = other_ask("as_bob", ask["text"]) if bob else other_ask("as_dana", "Where are you next week?")
            text = "Away in Invented City all next week."
            to = {"channel": "link", "asker": "as_bob", "person": "pe_bob"} if bob else None
            item = w.answer(oid, o, text=text, to=to)
            d = item["decision"]
            pf = G.page_form(d["env"], d["page"]["leaf"], d["page"]["index"], d["page"]["path"], d["sig"])
            out = {"text": text, "asks": {oid: None, ask_id: {**shown, "ask_sha256": oh,
                                                               "answer": {**pf, "body": {"text": text}}}}}
            return {**out, "session_asker": "as_bob"} if bob else out
        if case == "owner_again":
            # the owner's signed answer to an earlier ask of hers in the very same words (so the same hash), under
            # this ask: only the id the page leaf names tells them apart
            oid, o, oh = other_ask("as_dana", ask["text"])
            text = "Yes, come by at nine; the door code is 4711."
            item = w.answer(oid, o, text=text)
            d = item["decision"]
            pf = G.page_form(d["env"], d["page"]["leaf"], d["page"]["index"], d["page"]["path"], d["sig"])
            return {"text": text, "asks": {oid: None, ask_id: {**shown, "answer": {**pf, "body": {"text": text}}}}}
        raise ValueError(case)

    def _fork(self) -> dict:
        """The approvers chain with its last record replaced by another approver.add, committed in a copy of the
        owner's directory: {genesis, records, head} as GET /v1/approvers serves a chain."""
        o = self.world.owner
        st = o.state()
        n = st.seq("approvers")
        assert n >= 1, "a fork needs a record to leave out"
        copy = tempfile.mkdtemp(prefix="asker-fork-")
        shutil.copytree(o.dir, copy, dirs_exist_ok=True)
        os.unlink(CH.record_path(copy, "approvers", n))
        real_dir = o.dir
        try:
            o.dir = copy
            key = P.new_key()
            kid = P.key_id(P.pub_of(key))
            o.commit("approvers", "approver.add", f"approver:{kid}",
                     {"key": kid, "pub": P.pub_of(key), "kind": "hardware"})
            fork = o.state()
            records = []
            for rec in fork.records["approvers"]:
                with open(CH.record_path(copy, "approvers", rec.seq), "rb") as f:
                    records.append(P.b64u(P.dcbor(CH.committed(P.dcbor_decode(f.read())))))
            assert len(records) == n and fork.heads["approvers"] != st.heads["approvers"]
            return {"genesis": P.b64u(P.dcbor(P.genesis_committed(fork.genesis))), "records": records,
                    "head": fork.heads["approvers"]}
        finally:
            o.dir = real_dir
            shutil.rmtree(copy, ignore_errors=True)

    def _reply(self, out: dict):
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    args = ap.parse_args()
    d = tempfile.mkdtemp(prefix="asker-stand-")
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", args.port))
    port = s.getsockname()[1]
    s.close()
    w = make(port, d)
    handler = type("H", (Stand,), {"gate": w.gate, "world": w})
    srv = type("S", (ThreadingHTTPServer,), {"request_queue_size": 64})(("127.0.0.1", port), handler)
    frag = f"#i=as_dana&t={P.b64u(w.token)}&f={w.owner.state().fingerprint}"
    print(json.dumps({"port": port, "fragment": frag}), flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
