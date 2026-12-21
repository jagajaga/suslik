# SPDX-License-Identifier: AGPL-3.0-only
"""A notice to the asker's page (frontdesk/gate.py Pusher) as a push service gets it, by the real desk-egress proxy over
real TLS: no body, no name, text or id of the question, and to no host that is not on the list. Invented hosts; nothing
leaves this machine: the proxy's resolver and connector are swapped as in tests/test_desk_egress.py."""
import asyncio
import importlib.util
import json
import os
import ssl
import sys
import threading

import proto as P
from test_frontdesk_gate_notices import HOST, SECRET, Page, until

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests", "e2e"))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cx = _load("cxegress_notices", "stack/cxegress/proxy.py")
run = _load("circles_run_notices", "tests/e2e/circles_run.py")
OTHER, PUBLIC = "b.push.example.test", "93.184.216.34"


class PushService:
    """A push service at HOST behind the real proxy: what it was sent, byte for byte, and what the proxy dialled."""

    def __init__(self, tmp, bearer):
        run.make_ca(str(tmp), HOST)
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(str(tmp / "cert.pem"), str(tmp / "key.pem"))
        self.ca, self.bearer = str(tmp / "ca.pem"), bearer
        self.got, self.dialled = [], []
        self.loop, self.up = asyncio.new_event_loop(), threading.Event()
        self.thread = threading.Thread(target=self.loop.run_until_complete, args=(self._run(),), daemon=True)
        self.thread.start()
        assert self.up.wait(10)

    async def _run(self):
        self.done = asyncio.Event()

        async def serve(r, w):
            try:
                head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 10)
                w.write(b"HTTP/1.1 201 Created\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await w.drain()
                self.got.append(head + await asyncio.wait_for(r.read(), 10))
            except (asyncio.IncompleteReadError, ConnectionError):
                pass                                     # a connection on which nothing was asked
            finally:
                w.close()

        async def resolve(host):
            return [PUBLIC] if host == HOST else []

        async def connect(addr, port):
            self.dialled.append((addr, port))
            return await asyncio.open_connection("127.0.0.1", service.sockets[0].getsockname()[1])
        service = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=self.tls)
        proxy = cx.StaticProxy({"desk-gate": (self.bearer, [HOST])}, "10.213.7", resolve=resolve, connect=connect,
                               psl=cx.psl_list.Suffixes("// test list\ntest\n"))
        await proxy.start("127.0.0.1", 0)
        self.egress = f"127.0.0.1:{proxy.port}"
        self.up.set()
        await self.done.wait()
        await proxy.close(grace=0.1)
        service.close()

    def close(self):
        self.loop.call_soon_threadsafe(self.done.set)
        self.thread.join(10)


def _subscription(w, endpoint):
    s = {"endpoint": endpoint, "p256dh": "BPk-page-key", "auth": "QQ-page-auth"}
    c = w.gate.challenge("push", session=w.sess["id"])
    a = w.auth.assert_(P.webauthn_challenge(c["nonce"], c["ts"], P.dhash(s)))
    return {"subscription": s, "assertion": {**a, "gate_nonce": c["nonce"], "ts": c["ts"]}}


def test_a_push_service_gets_the_bare_notice_and_nothing_of_the_question(tmp_path, monkeypatch, capsys):
    """The page's own subscription, an answer at its slot, and what arrives at the push service."""
    (tmp_path / "ca").mkdir()
    far = PushService(tmp_path / "ca", "b" * 43)
    monkeypatch.setenv("SSL_CERT_FILE", far.ca)
    w = Page(tmp_path, far.egress)
    try:
        w.gate.subscribe(w.sess, _subscription(w, f"https://{HOST}{SECRET}?v=2"))
        ask_id, ask = w.another()
        w.gate.accept_answer(w.answer(ask_id, ask, text="Mostly free on Friday."))
        w.start()
        w.gate.tick()
        w.to_slot(ask_id)
        w.gate.tick()
        # each read takes what was printed since the last: kept, or a line read while the service had not yet got the
        # request is gone, and the wait runs out (gate run 50286725500)
        err = []
        until(lambda: err.append(capsys.readouterr().err) or ("push notice sent" in "".join(err) and far.got))
        (raw,) = far.got
        head, _, body = raw.partition(b"\r\n\r\n")
        line, *rest = head.decode("ascii").split("\r\n")
        h = dict(x.split(": ", 1) for x in rest)
        assert line == f"POST {SECRET}?v=2 HTTP/1.1" and body == b"" and h["Content-Length"] == "0"
        assert set(h) == {"Host", "Accept-Encoding", "TTL", "Urgency", "Authorization", "Content-Length"}
        token = h["Authorization"].removeprefix("vapid t=").split(",")[0]
        claims = json.loads(P.unb64u(token.split(".")[1]))
        assert set(claims) == {"aud", "exp", "sub"} and claims["aud"] == f"https://{HOST}"
        seen = (raw + json.dumps(claims).encode()).lower()
        for word in (ask_id, ask["text"], "Mostly free", "Friday", "as_dana", "pe_dana", "Dana", w.sess["cred"]):
            assert word.lower().encode() not in seen, word
        assert far.dialled == [(PUBLIC, 443)]
    finally:
        w.stop(far)


def test_the_way_out_refuses_a_host_that_is_not_on_its_list_and_the_next_notice_still_goes(tmp_path, monkeypatch, capsys):
    """desk-gate's own list has the other host here, and the second address cannot be sent at all. Nothing of an
    address, a key or a bearer is logged."""
    (tmp_path / "ca").mkdir()
    far = PushService(tmp_path / "ca", "b" * 43)
    monkeypatch.setenv("SSL_CERT_FILE", far.ca)
    w = Page(tmp_path, far.egress)
    try:
        for e in (f"https://{OTHER}{SECRET}", f"https://{HOST}{SECRET}é", f"https://{HOST}{SECRET}"):
            w.push.send({"endpoint": e, "p256dh": "BPk-page-key", "auth": "QQ-page-auth"})
        w.threads[0].start()                                        # one thread: it outlives both failures
        err = ""

        def sent():
            nonlocal err
            err += capsys.readouterr().err
            return "push notice sent" in err
        until(sent)
        until(lambda: far.got)
        assert err.count("push notice failed") == 2 and "403 not approved" in err and len(far.got) == 1
        assert far.got[0].startswith(b"POST " + SECRET.encode() + b" ")
        err = "".join(x for x in err.splitlines(True) if x.startswith("desk-gate: "))     # the proxy names the host
        for word in ("example.test", "Zx9", "BPk", "QQ-page", "b" * 43, P.pub_of(w.gate.vapid), "vapid"):
            assert word not in err, word
    finally:
        w.stop(far)
