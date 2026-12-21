# SPDX-License-Identifier: AGPL-3.0-only
"""The notices to the asker's page wait in a queue of their own (frontdesk/gate.py Pusher): nothing else of desk-gate
waits for a push service that does not answer, the queue has a limit, a restart sends none again, and a failed one
stops neither the next nor says an address. What a push service gets: tests/test_frontdesk_gate_notice_wire.py."""
import json
import os
import re
import socket
import threading
import time

import gate as G
import proto as P
from gate_kit import World

HOST, SECRET = "a.push.example.test", "/send/Zx9-address"


class Silent:
    """A way out that takes every connection and never says a word."""

    def __init__(self):
        self.sock, self.held = socket.create_server(("127.0.0.1", 0)), []
        self.egress = f"127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self._take, daemon=True).start()

    def _take(self):
        while True:
            try:
                self.held.append(self.sock.accept()[0])
            except OSError:
                return

    def close(self):
        self.sock.close()
        for s in self.held:
            s.close()


def until(what, s=10):
    end = time.monotonic() + s
    while not what():
        assert time.monotonic() < end, "it did not come"
        time.sleep(0.02)


class Page(World):
    """A gate that sends its notices through `egress`, by its own threads; `asked` is an ask of Dana's device."""

    def __init__(self, tmp, egress):
        super().__init__(tmp)
        self.gate.cfg.egress = egress
        self.gate.push = self.push = G.Pusher(self.gate.cfg, self.gate.vapid)
        self.auth, self.sess, _ = self.register()
        self.threads = [t for t in G.workers(self.gate) if t.name == "notices"]

    def subscribed(self, *endpoints):
        """Each is another device of Dana's that may read her answers: the first is the one that asks, not confirmed."""
        for i, e in enumerate(endpoints):
            for op in ("asker.pending", "asker.nonce", "asker.confirm") if i else ():
                self.owner.commit("askers", op, "as_dana", {"asker": "as_dana", "cred_sha256": f"{i:064x}", **(
                    {"nonce": P.b64u(os.urandom(8)), "ts": int(time.time() * 1000)} if op == "asker.nonce" else {})})
            self.gate.store.q("INSERT INTO push(cred, asker, sub, at) VALUES(?,?,?,?)",
                              (f"{i:064x}" if i else self.sess["cred"], "as_dana", json.dumps({"endpoint": e}), 0))
        self.accept_heads()

    def start(self):
        for t in self.threads:
            t.start()

    def stop(self, way=None):
        """No thread outlives its test, to write in the next one's log."""
        self.gate.stop.set()
        if way is not None:
            way.close()
        for t in self.threads:
            if t.ident is not None:
                t.join(20)
                assert not t.is_alive()

    def another(self):
        doc, ask = self.ask(self.auth, self.sess)
        return doc["ask"], ask

    def state(self, ask_id):
        return {a["id"]: a["state"] for a in self.gate.asks(self.sess)}[ask_id]

    def to_slot(self, ask_id):
        self.clock.t = self.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0]


def test_nothing_waits_for_push_services_that_do_not_answer(tmp_path):
    """Ten devices whose push service hangs: the answer itself, the next one, what desk-core hands over and the
    gate's clock (its heartbeat follows the tick) all go on, and no more threads are made."""
    way = Silent()
    w = Page(tmp_path, way.egress)
    w.subscribed(*[f"https://{HOST}/{i}" for i in range(10)])
    assert len(w.gate.view().confirmed) == 9
    try:
        w.start()
        before = threading.active_count()
        first, ask = w.another()
        w.gate.accept_answer(w.answer(first, ask))
        w.to_slot(first)
        t0 = time.monotonic()
        w.gate.tick()
        assert w.state(first) == "answered"
        until(lambda: len(way.held) == G.NOTICE_THREADS)            # each thread hangs on one, the others wait
        second, ask = w.another()
        nonce = w.narrow("asker.nonce", {"asker": "as_dana", "cred_sha256": w.sess["cred"], "nonce": P.b64u(os.urandom(8)),
                                         "ts": int(time.time() * 1000)}, chain="askers")
        w.core.items = [{"type": "nonce", "signed": nonce}, w.answer(second, ask)]
        assert w.gate.poll_outbound(0) == 2 and w.gate.nonce_for(w.sess)
        w.to_slot(second)
        w.gate.tick()
        assert w.state(second) == "answered"
        assert time.monotonic() - t0 < 10                            # one hanging push service alone takes 15 s
        assert threading.active_count() == before and w.push.due.qsize() > G.NOTICE_THREADS
    finally:
        w.stop(way)


def test_a_notice_that_fails_stops_no_other_and_its_log_line_names_nothing(tmp_path, capsys):
    """Nothing listens on the way out, and the second address cannot even be written in a request."""
    w = Page(tmp_path, "127.0.0.1:9")
    for e in (f"https://{HOST}{SECRET}", f"https://{HOST}{SECRET}é", f"https://{HOST}{SECRET}"):
        w.push.send({"endpoint": e, "p256dh": "BPk-page-key", "auth": "QQ-page-auth"})
    try:
        w.threads[0].start()                                        # one thread for all three
        err = ""

        def all_three():
            nonlocal err
            err += capsys.readouterr().err
            return err.count("push notice") == 3
        until(all_three)
        assert all(re.fullmatch(r"desk-gate: push notice failed \(\w+\)", x) for x in err.splitlines()), err
    finally:
        w.stop()


def test_the_notices_waiting_have_a_limit(tmp_path, capsys):
    w = Page(tmp_path, "127.0.0.1:9")
    for i in range(G.NOTICES_MAX + 3):
        w.push.send({"endpoint": f"https://{HOST}/{i}"})
    assert w.push.due.qsize() == G.NOTICES_MAX and len(w.threads) == G.NOTICE_THREADS
    err = capsys.readouterr().err
    assert err.count("push notice dropped") == 3 and "example.test" not in err


def test_a_restart_sends_no_notice_again(tmp_path):
    w = Page(tmp_path, "127.0.0.1:9")
    w.subscribed(f"https://{HOST}/1")
    ask_id, ask = w.another()
    w.gate.accept_answer(w.answer(ask_id, ask))
    w.to_slot(ask_id)
    w.gate.tick()
    assert w.push.due.qsize() == 1
    again = G.Gate(w.gate.cfg, clock=w.clock, sender=w.sender, core=w.core)
    again.tick()
    again.tick()
    assert isinstance(again.push, G.Pusher) and again.push.due.empty()
