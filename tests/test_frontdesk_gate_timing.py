# SPDX-License-Identifier: AGPL-3.0-only
"""Timing (the circles design, jagajaga/suslik#94, §16.3): the holding reply's latency and the page's states are the
same for allowed, refused, over-budget, held, unconfirmed and unverified asks, and for an ask whose approved answer the
senders' check refused and desk-core sent again (the refusal notice of PROTOCOL.md §12 goes to desk-core only), and for
one whose answer passed at the fetch and was refused at its slot (taken back, the notice, sent again, refused again).
desk-gate knows none of these; what differs is what desk-core and the chains do around it, so each category is made of that: desk-core slow to take the
ask, down, closing it at once, the device pending or unknown. The holding reply's latency is the same for all of them;
the states are too, but for a device the askers chain never named, whose asks desk-gate holds (its own state, which
GET /v1/session tells its asker anyway). A two-sample (Kolmogorov-Smirnov) test compares each
category's latencies with the allowed asks'.

In CI the delay is scaled down (the holding reply's shape is what is measured, not its size), 150 asks each, with the
categories interleaved. GATE_TIMING_FULL=1 runs 1,000 each at the real 2 s + up to 1 s (about three minutes)."""
import http.client
import json
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import gate as G
import proto as P
import webauthn as W
from gate_kit import ORIGIN, RP, World

FULL = os.environ.get("GATE_TIMING_FULL") == "1"
CATEGORIES = ("allowed", "refused", "over_budget", "held", "unconfirmed", "unverified", "reissued", "slot")


def shown(unnamed: bool, state: str) -> str:
    """The state the page sees for an ask that reads as `state` from a device the chain names."""
    return {"closed": "failed"}.get(state, "held") if unnamed else state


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


class Synced(W.SoftAuthenticator):
    """A synced passkey, whose sign count is always 0 (PROTOCOL.md §7). Here 48 threads sign for one device at once and
    their requests reach desk-gate in another order than they were signed in, which a counting passkey's could not
    (one page sends its asks one after another): with counts, the gate would refuse the late ones for their count."""
    def assert_(self, *a, **k):
        self.count = -1
        return super().assert_(*a, **k)


class CategoryCore:
    """desk-core as each category sees it: slow, down, closing the ask, or sending an approved answer that the senders'
    check refuses and sending it again once told (the refusal notice), keyed by a marker in the question."""

    def __init__(self, w):
        self.w, self.got, self.items, self.lock = w, [], [], threading.Lock()
        self.answers, self.notices, self.back_up, self.slot = {}, [], False, set()

    def inbound(self, item):
        if item.get("type") in ("slot", "sent"):
            return True
        if item.get("type") == "refused":
            with self.lock:
                self.notices.append(item)
                if sum(n["ask"] == item["ask"] for n in self.notices) == 1:
                    self.items.append(self.answers[item["ask"]])          # sent again, once, with "fresh rows"
            return True
        text = (item.get("ask") or {}).get("text", "")
        if "[reissued]" in text or "[slot]" in text:
            to = {"channel": "link", "asker": item["asker"], "person": "pe_" + item["asker"][3:]}
            answer = self.w.answer(item["ask_id"], item["ask"], to=to)
            with self.lock:
                if "[slot]" in text:
                    self.slot.add(item["ask_id"])
                self.answers[item["ask_id"]] = answer
                self.items.append(answer)
        if "[over_budget]" in text:
            time.sleep(0.05)
        if "[held]" in text and not self.back_up and random.random() < 0.7:
            return False                                       # down: the gate keeps it and tries again
        if "[refused]" in text:
            with self.lock:
                self.items.append({"type": "close", "ask": item["ask_id"]})
        with self.lock:
            self.got.append(item)
        return True

    def outbound(self, cursor, wait_s):
        n = int(cursor or 0)                # desk-core's shape: {items: [{cursor, item}], cursor}, cursors integers
        with self.lock:
            return [{"cursor": i + 1, "item": it} for i, it in enumerate(self.items) if i >= n], len(self.items)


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
    monkeypatch.setattr(G, "HELD_PER_ASKER", 10 ** 6)
    # the senders' check refuses every approved answer: older than the newest head, as after a day signer's run; the
    # slot category's pass at the fetch and are stale at their slot (as past home midnight)
    def sender(item, state, ledger, now):
        if item.get("ask") not in core.slot:
            return {"ok": False, "code": "older_than_head"}
        return {"ok": True} if getattr(w.gate._snd, "recheck", None) is None else {"ok": False, "code": "stale"}
    w = World(tmp_path, sender=sender)
    w.gate.core = core = CategoryCore(w)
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
        auth, sess, cookie = w.register(auth=Synced(RP, ORIGIN), token=tok)
        if cat != "unverified":
            w.owner.commit("askers", "asker.pending", f"as_{cat}",
                           {"asker": f"as_{cat}", "cred_sha256": sess["cred"]})
        if cat not in ("unverified", "unconfirmed"):
            w.owner.commit("askers", "asker.confirm", f"as_{cat}",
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
    with ThreadPoolExecutor(48) as pool:
        for f in [pool.submit(one, *j) for j in jobs]:
            f.result()
    core.back_up = True                                    # desk-core steady again: the queue drains
    t0 = w.clock.t

    def notices(code):
        return sum(x["code"] == code for x in core.notices)

    def fetched():
        return w.gate.store.one("SELECT COUNT(*) FROM pending")[0]
    deadline = time.monotonic() + 120
    while (notices("older_than_head") < 2 * n or fetched() < n) and time.monotonic() < deadline:
        time.sleep(0.05)                                   # each answer refused, sent again, refused; the slot's held
    assert fetched() == n, "the slot category's answers did not pass at the fetch"
    w.clock.t = t0 + G.SENT_FOR_S + 1                      # before their slots: to the page, like every other category
    def seen(c):                                           # as the category's device sees its asks
        return {a["state"] for cred, in w.gate.store.q("SELECT DISTINCT cred FROM asks WHERE asker=?", (f"as_{c}",))
                for a in w.gate.asks({"asker": f"as_{c}", "cred": cred})}
    assert all(sorted(seen(c)) == [shown("unverified" == c, "waiting")] for c in CATEGORIES)
    while notices("stale") < 2 * n and time.monotonic() < deadline:
        w.clock.t = max(w.clock.t, (w.gate.store.one("SELECT MAX(deliver_at) FROM asks")[0] or 0) + 1)
        w.gate.tick()                                      # the slots: refused, taken back, the notice, sent again
        time.sleep(0.05)
    srv.shutdown()
    srv.server_close()
    w.gate.stop.set()
    assert notices("older_than_head") == 2 * n and notices("stale") == 2 * n
    assert len(core.notices) == 4 * n
    assert {x["ask"] for x in core.notices} == set(core.answers)
    assert w.gate.store.q("SELECT * FROM ledger") == [] and w.gate.store.q("SELECT * FROM pending") == []
    assert w.gate.store.q("SELECT id FROM asks WHERE delivered=1") == []

    for cat in CATEGORIES:
        assert len(lat[cat]) == n and set(codes[cat]) == {(200, ("ask", "state"))}, cat
        assert min(lat[cat]) >= G.HOLD_S, cat
    crit = ks_critical(n, n)
    for cat in CATEGORIES[1:]:
        d = ks(lat["allowed"], lat[cat])
        assert d < crit, f"{cat}: D={d:.3f} >= {crit:.3f}"

    # the states the page sees: on the gate's clock alone, the same sequence for every category, but for a device the
    # askers chain never named. That is the asker's own device's state, which GET /v1/session tells her anyway: its
    # asks are held, never sent, and fail once too late (test_frontdesk_gate_held.py), whatever desk-core would do
    def states(at):
        w.clock.t = at
        out = {}
        for cat in CATEGORIES:
            out[cat] = sorted(seen(cat))
        return out
    for at, want in ((t0, ["sent"]), (t0 + G.SENT_FOR_S + 1, ["waiting"]),
                     (t0 + 7 * 86400 + G.SLOT_S + 1, ["closed"])):
        got = states(at)
        assert all(v == [shown(c == "unverified", *want)] for c, v in got.items()), (at - t0, got)
