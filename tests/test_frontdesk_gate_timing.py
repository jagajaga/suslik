# SPDX-License-Identifier: AGPL-3.0-only
"""Timing (the circles design, jagajaga/suslik#94, §16.3): the holding reply's latency and the page's states are the
same for allowed, refused, over-budget, held, unconfirmed and unverified asks. desk-gate knows none of these; what
differs is what desk-core and the chains do around it, so each category is made of that: desk-core slow to take the
ask, down, closing it at once, the device pending or unknown. A two-sample (Kolmogorov-Smirnov) test compares each
category's latencies with the allowed asks'.

In CI the delay is scaled down (the holding reply's shape is what is measured, not its size), 150 asks each, with the
categories interleaved. GATE_TIMING_FULL=1 runs 1,000 each at the real 2 s + up to 1 s (about three minutes)."""
import http.client
import json
import os
import random
import threading
import time

import pytest

import gate as G
import proto as P
import webauthn as W
from gate_kit import ORIGIN, RP, World

FULL = os.environ.get("GATE_TIMING_FULL") == "1"
CATEGORIES = ("allowed", "refused", "over_budget", "held", "unconfirmed", "unverified")


def ks(a: list[float], b: list[float]) -> float:
    """The two-sample Kolmogorov-Smirnov statistic D."""
    a, b = sorted(a), sorted(b)
    i = j = 0
    d = 0.0
    while i < len(a) and j < len(b):
        x = min(a[i], b[j])
        while i < len(a) and a[i] <= x:
            i += 1
        while j < len(b) and b[j] <= x:
            j += 1
        d = max(d, abs(i / len(a) - j / len(b)))
    return d


def ks_critical(n: int, m: int, alpha_c: float = 1.95) -> float:
    """D above this rejects "same distribution" at α = 0.001."""
    return alpha_c * ((n + m) / (n * m)) ** 0.5


class CategoryCore:
    """desk-core as each category sees it: slow, down, or closing the ask, keyed by a marker in the question."""

    def __init__(self, gate):
        self.gate, self.got, self.items, self.lock = gate, [], [], threading.Lock()

    def inbound(self, item):
        text = (item.get("ask") or {}).get("text", "")
        if "[over_budget]" in text:
            time.sleep(0.05)
        if "[held]" in text and random.random() < 0.7:
            return False                                       # down: the gate keeps it and tries again
        if "[refused]" in text:
            with self.lock:
                self.items.append({"type": "close", "ask": item["ask_id"]})
        with self.lock:
            self.got.append(item)
        return True

    def outbound(self, cursor, wait_s):
        n = int(cursor or 0)
        with self.lock:
            return self.items[n:], str(len(self.items))


def test_ks_statistic_sanity():
    assert ks([1, 2, 3], [1, 2, 3]) == 0
    assert ks([1, 2, 3], [4, 5, 6]) == 1
    assert ks_critical(150, 150) < 0.23


def test_the_holding_reply_and_the_states_do_not_depend_on_what_happens_to_the_ask(tmp_path, monkeypatch):
    n = 1000 if FULL else 150
    if not FULL:
        monkeypatch.setattr(G, "HOLD_S", 0.08)
        monkeypatch.setattr(G, "JITTER_S", 0.04)
    monkeypatch.setattr(G, "RATE_MAX", 10 ** 6)
    monkeypatch.setattr(G, "QUEUE_CAP", 10 ** 6)
    w = World(tmp_path)
    w.gate.core = CategoryCore(w.gate)
    w.gate.stop.clear()
    workers = G.workers(w.gate)
    for t in workers:
        t.start()
    srv = G.serve(w.gate)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    # one device per category: unconfirmed has a pending record, unverified none, the rest confirmed
    sessions = {}
    for cat in CATEGORIES:
        tok = w.invite(f"as_{cat}", f"pe_{cat}")
        auth, sess, cookie = w.register(auth=W.SoftAuthenticator(RP, ORIGIN), token=tok)
        if cat != "unverified":
            w.owner.commit("askers", "asker.pending", f"asker:as_{cat}",
                           {"asker": f"as_{cat}", "cred_sha256": sess["cred"]})
        if cat not in ("unverified", "unconfirmed"):
            w.owner.commit("askers", "asker.confirm", f"asker:as_{cat}",
                           {"asker": f"as_{cat}", "cred_sha256": sess["cred"]})
        sessions[cat] = (auth, cookie)

    lat = {c: [] for c in CATEGORIES}
    codes = {c: [] for c in CATEGORIES}
    lock = threading.Lock()

    def one(cat, i):
        auth, cookie = sessions[cat]
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        h = {"Content-Type": "application/json", "Cookie": f"{G.COOKIE}={cookie}"}
        c.request("POST", "/v1/asks/options", body=b'{"x":1}', headers=h)
        opt = json.loads(c.getresponse().read())
        ask = {"text": f"[{cat}] Free on day {i}?", "owner_only": False, "lang": "en", "tz": "UTC"}
        with lock:
            a = auth.assert_(P.webauthn_challenge(opt["gate_nonce"], opt["ts"], P.ask_sha256(ask)))
        body = json.dumps({"ask": ask, "assertion": {**a, "gate_nonce": opt["gate_nonce"], "ts": opt["ts"]}})
        t0 = time.monotonic()
        c.request("POST", "/v1/asks", body=body.encode(), headers=h)
        r = c.getresponse()
        doc = json.loads(r.read())
        dt = time.monotonic() - t0
        c.close()
        with lock:
            lat[cat].append(dt)
            codes[cat].append((r.status, tuple(sorted(doc))))

    jobs = [(c, i) for c in CATEGORIES for i in range(n)]
    random.shuffle(jobs)
    sem = threading.Semaphore(48)

    def run(job):
        with sem:
            one(*job)
    threads = [threading.Thread(target=run, args=(j,)) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    srv.shutdown()
    srv.server_close()
    w.gate.stop.set()

    for cat in CATEGORIES:
        assert len(lat[cat]) == n and set(codes[cat]) == {(200, ("ask", "state"))}, cat
        assert min(lat[cat]) >= G.HOLD_S, cat
    crit = ks_critical(n, n)
    for cat in CATEGORIES[1:]:
        d = ks(lat["allowed"], lat[cat])
        assert d < crit, f"{cat}: D={d:.3f} >= {crit:.3f}"

    # the states the page sees: on the gate's clock alone, the same sequence for every category
    def states(at):
        w.clock.t = at
        out = {}
        for cat in CATEGORIES:
            sess = {"asker": f"as_{cat}"}
            out[cat] = sorted({a["state"] for a in w.gate.asks(sess)})
        return out
    t0 = w.clock.t
    for at, want in ((t0, ["sent"]), (t0 + G.SENT_FOR_S + 1, ["waiting"]),
                     (t0 + 7 * 86400 + G.SLOT_S + 1, ["closed"])):
        got = states(at)
        assert all(v == want for v in got.values()), (at - t0, got)
