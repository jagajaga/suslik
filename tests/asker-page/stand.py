# SPDX-License-Identifier: AGPL-3.0-only
"""A stand for the asker page's browser tests: the static page served with the edge's headers, a real desk-gate
(frontdesk/gate.py) on the same origin under /v1/, an invented owner who signs, and a control route the test drives
(the owner's app and desk-core's part). Never part of a deployment.

  python3 tests/asker-page/stand.py --port 0      prints one JSON line {port, fragment}, then serves until killed

Control (POST /__stand/<what>, JSON): pending (the owner records the device, and sends a nonce unless {nonce: false}),
nonce, confirm, answer {text, forge?}, auto {text} (phase 3: the owner's switch on, and an automatic answer at a
release moment), auto_vector {variant} (an automatic answer the gate passed, for an invented ask, for the page's own
checks), advance {seconds}, words, evil_v1 {on}, down {on} (desk-gate gone: every /v1/ answer is the edge's 503)."""
import argparse
import json
import os
import sys
import tempfile
import urllib.parse
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path[:0] = [os.path.join(ROOT, "frontdesk"), os.path.join(ROOT, "tests")]

import gate as G  # noqa: E402
import proto as P  # noqa: E402
from gate_kit import AutoYes, Clock, World, Yes  # noqa: E402

PAGE = os.path.join(ROOT, "stack", "public", "asker")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css"}
# what the edge forces (stack/public/Caddyfile.tmpl, the asker site)
PAGE_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
            "worker-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def make(port: int, stand_dir: str):
    origin = f"http://localhost:{port}"
    import gate_kit
    gate_kit.RP, gate_kit.ORIGIN = "localhost", origin
    w = World(stand_dir, sender=Yes(), clock=Clock(), components=("desk-core", "day-signer", "desk-llm-proxy"))
    w.gate.cfg.rp_id, w.gate.cfg.origin = "localhost", origin
    w.owner.commit("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"})
    return w


class Stand(G.Handler):
    world: World = None
    serve_html_under_v1 = False
    gate_down = False

    def _static(self, path: str) -> None:
        name = "index.html" if path in ("/", "") else path.lstrip("/")
        if "/" in name or name not in ("index.html", "style.css", "lib.js", "words.js", "app.js", "sw.js"):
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

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/v1/"):
            if self.gate_down:
                return self._down()
            if self.serve_html_under_v1:
                return self._evil_html()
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
                w.owner.commit("askers", "asker.pending", f"asker:{asker}", {"asker": asker, "cred_sha256": cred})
            if body.get("nonce") is False:
                return self._reply({})
            nonce = P.b64u(os.urandom(8))
            w.owner.commit("askers", "asker.nonce", f"asker:{asker}",
                           {"asker": asker, "cred_sha256": cred, "nonce": nonce, "ts": 1})
            pub = w.gate.store.one("SELECT pub FROM creds WHERE cred=?", (cred,))[0]
            out = {"code": P.confirmation_code(pub, asker, nonce)}
        elif what == "confirm":
            cred, asker = creds[-1]
            w.owner.commit("askers", "asker.confirm", f"asker:{asker}", {"asker": asker, "cred_sha256": cred})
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
        elif what == "auto":
            ask_id, ask, received = w.gate.store.one("SELECT id, ask, received FROM asks WHERE delivered=0 "
                                                     "ORDER BY received DESC")
            self._auto(ask_id, P.ask_sha256(json.loads(ask)), received, body.get("text", "Free on Friday."))
        elif what == "auto_vector":
            # an invented ask straight into the gate's store (no passkey), answered automatically: a vector the page's
            # node tests verify, and variants signed correctly that the page must still refuse
            ask = {"text": "Free on the 10th?", "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}
            h = P.ask_sha256(ask)
            ask_id = "ak_vec_" + os.urandom(4).hex()
            w.gate.store.q("INSERT INTO asks(id, asker, cred, ask_sha256, ask, received, close_at) "
                           "VALUES(?,?,?,?,?,?,?)", (ask_id, "as_dana", "cr_vec", h, json.dumps(ask),
                                                     w.clock.t - G.MIN_AFTER_ASK_S - 60, w.clock.t + 7 * 86400))
            v = body.get("variant", "")
            extra = {"flag": True, "flag_auto": True} if v == "flag" else {"flag_auto": False} if v == "noauto" else \
                {"row_person": "pe_other"} if v == "row" else \
                {"intents": ("availability", "quote")} if v == "intent" else \
                {"intents": ("availability", "plans")} if v == "uncovered" else \
                {"parse_for": "0" * 64} if v == "parse" else {}
            answer = self._auto(ask_id, h, w.clock.t - G.MIN_AFTER_ASK_S - 60, "Free on the 10th.", **extra)
            if v == "two_circles":                         # a gate adding another circle's switch on the way
                w.switch(circle="ci_work")
                rec = w.owner.state().records["release"][-1]
                answer["switches"].append(G.page_form(rec.env, rec.leaf, rec.index, rec.path, rec.sig))
            out = {"answer": answer, "ask_sha256": h}
        elif what == "advance":
            w.clock.t += float(body.get("seconds", 0))
            w.gate.tick()
        elif what == "words":
            w.owner.commit("release", "wording.set", "wording:en",
                           {"lang": "en", "templates": {"holding": "Thanks, {owner} will see this soon."}})
        elif what == "evil_v1":
            type(self).serve_html_under_v1 = bool(body.get("on"))
        elif what == "down":
            type(self).gate_down = bool(body.get("on"))
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        return self._reply(out)

    def _auto(self, ask_id, h, received, text, parse_for=None, **extra):
        w = self.world
        if not hasattr(type(self), "switch"):
            type(self).switch = w.switch()
        w.clock.t = max(w.clock.t, received + G.MIN_AFTER_ASK_S + 60)
        # one release moment for as long as the gate takes it, as a digest's is (the gate keeps a few a day)
        at = getattr(type(self), "at", 0)
        if not -G.RELEASE_AHEAD_S + 60 < w.clock.t - at / 1000 < G.RELEASE_LATE_S - 60:
            at = type(self).at = w.moment()
        sender, w.gate.sender = w.gate.sender, AutoYes(body=text)
        try:
            w.gate.accept_auto(w.auto(ask_id, [type(self).switch], at, ask_sha256=parse_for or h, **extra))
            w.clock.t = at / 1000 + 1
            w.gate.tick()                                    # the release moment: checked again, then out
        finally:
            w.gate.sender = sender
        return json.loads(w.gate.store.one("SELECT answer FROM asks WHERE id=?", (ask_id,))[0])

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
