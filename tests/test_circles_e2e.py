# SPDX-License-Identifier: AGPL-3.0-only
"""The front desk end to end (docs/CIRCLES.md §7.1, §7.2, §16.1 "Release"): an asker's passkey and question through a
real desk-gate on HTTP, desk-core behind its own bearer listener, the owner's signed decision (and phase 3's switch)
through desk-core's owner routes, the senders' real check (frontdesk/sender.py) at the gate, and the answer as the
asker page gets it and checks it (stack/public/asker/lib.js, under node when there is one).

  1. a template answer the owner approves reaches the page, verified against the approver chain;
  2. with the owner's switch on, an automatic answer leaves at the digest's release moment, never at a slot, and the
     page verifies its envelope and labels it;
  3. the same automatic answer after the owner switches it off on the direct path is refused, and the page sees what
     it sees for a "no": the same states at the same times;
  4. a day signer run that changes nothing, before the owner approves or before the gate fetches the approval (a
     restart), loses nothing: desk-core reads the flag at decision time, and on the gate's refusal notice sends the
     same signed decision again with fresh rows;
  5. at the slot everything is checked again: a slot past home midnight finds the rows stale, and the decision goes
     again with the new day's; Stop all after the fetch keeps the answer from leaving.

The release store is written by the real day signer and desk-export (frontdesk/daysign.py, frontdesk/export.py), and
each round runs desk-core's own clock. Needs desk-core, the senders' check and the two writers; skipped without any of
them. The clock is the test's: desk-core and desk-gate read the same invented time. Invented names, ids and keys
only."""
from __future__ import annotations

import datetime as dt
import http.client
import json
import os
import random
import re
import shutil
import subprocess
import threading

import pytest

core_desk = pytest.importorskip("core_desk", reason="desk-core (frontdesk/core_desk.py) is not in this tree")
SND = pytest.importorskip("sender", reason="the senders' check (frontdesk/sender.py) is not in this tree")
DS = pytest.importorskip("daysign", reason="the day signer (frontdesk/daysign.py) is not in this tree")
EX = pytest.importorskip("export", reason="desk-export (frontdesk/export.py) is not in this tree")

import compkey  # noqa: E402
import core_routes as R  # noqa: E402
import core_sched as S  # noqa: E402
import fdhttp as H  # noqa: E402
import gate as G  # noqa: E402
import proto as P  # noqa: E402
import reader as RD  # noqa: E402
import webauthn as W  # noqa: E402
from frontdesk_core_kit import HOST, NOW, Kit, _write_key  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORIGIN = f"https://{HOST}"
CIRCLE, PERSON, ASKER = "tc_AAAAAAAA", "pe_AAAAAAAA", "as_AAAAAAAA"
RANGE = {"from": "2027-01-20", "to": "2027-01-22"}
CALENDAR = "cal-mine@example.test"


class NoGraph:
    """desk-export's graph with nothing marked in it: no quotes, so it signs only its manifests and head."""

    def session(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, q, **kw):
        return []


class Front:
    """desk-core and desk-gate on one invented owner's circles directory, on loopback HTTP, with one clock."""

    def __init__(self, tmp):
        self.kit = Kit(tmp, genesis_ms=NOW)       # the set-up starts now: what the first marks need
        self.desk = self.kit.desk
        self.desk.llm = self._parse
        bearer = P.b64u(os.urandom(32))
        self.core_srv = H.serve(R.gate_router(self.desk), "127.0.0.1", 0, bearer, "desk-core")
        key_dir = os.path.join(self.kit.dir, "keys", "desk-gate")          # each path as compose gives it
        _write_key(self.kit.dir, "desk-gate", self.kit.owner.comp_keys["desk-gate"])       # as the set-up pinned it
        cfg = G.Config(circles_dir=self.kit.dir, queue_dir=os.path.join(self.kit.dir, "queue"), key_dir=key_dir,
                       rp_id=HOST, origin=ORIGIN, egress="desk-egress:3128", egress_bearer="b" * 43, push_hosts=[],
                       ask_ttl_s=7 * 86400, listen="127.0.0.1:0")
        core = G.CoreClient(f"http://127.0.0.1:{self.core_srv.server_address[1]}", bearer)
        self.gate = G.Gate(cfg, clock=lambda: self.kit.clock.t / 1000, core=core, rand=random.Random(7))
        assert self.gate.sender == self.gate.module_sender                # the real senders' check, not a stand-in
        self.gate_srv = G.serve(self.gate)
        threading.Thread(target=self.gate_srv.serve_forever, daemon=True).start()
        self.port = self.gate_srv.server_address[1]
        self.state = self.kit.dir                                         # day-signer/ and desk-export/ in it
        self.kit.ds_state = os.path.join(self.state, "day-signer")       # one day signer, also for his-days at once
        self.events = []                                                  # his calendar, as the horizon fetch finds it
        for c in ("day-signer", "desk-export"):                          # their keys, as the genesis enrolled them
            _write_key(self.kit.dir, c, self.kit.owner.comp_keys[c])

    def close(self):
        self.gate_srv.shutdown()
        self.core_srv.shutdown()

    # -- the clock both read
    @property
    def now_ms(self) -> int:
        return self.kit.clock.t

    def at(self, ms: int) -> None:
        self.kit.clock.t = ms

    # -- the owner's app, through desk-core's owner routes (as the gateway passes them)
    def change(self, *leaves, ts=None, content=None):
        s, out = self.kit.call("POST", "/v1/circles/changes", self.kit.signed(list(leaves), content=content,
                                                                               ts=ts or self.now_ms))
        assert s == 200, out
        return out

    def owner_setup(self):
        k = self.kit
        self.change(("release", "owner.name", "owner.name", {"name": "Alex", "lang": "en"}))
        import chains as CH
        h, row = CH.content_row("Inner circle")
        s, out = k.call("POST", "/v1/trust-circles", k.signed([
            ("changes", "circle.name", f"circle:{CIRCLE}", {"circle": CIRCLE, "name_sha": h, "urgent": False}),
            ("release", "policy.set", f"policy:{CIRCLE}", {"circle": CIRCLE, "contours": [],
                                                            "intents": {"availability": "free_busy_day"},
                                                            "trip_lead_days": 3, "quotes_auto": False}),
        ], content={h: P.dcbor_decode(row)}, ts=self.now_ms))
        assert s == 200, out
        h, row = CH.content_row("Dana Example")
        s, out = k.call("POST", "/v1/circles/people", k.signed([
            ("changes", "person.name", f"person:{PERSON}", {"person": PERSON, "name_sha": h}),
            ("release", "circle.members", f"members:{CIRCLE}", {"circle": CIRCLE, "people": [PERSON]}),
        ], content={h: P.dcbor_decode(row)}, ts=self.now_ms))
        assert s == 200, out
        self.token = os.urandom(16)
        s, out = k.call("POST", "/v1/askers/invites", k.signed([
            ("askers", "asker.invite", ASKER, {"asker": ASKER, "person": PERSON, "token_sha256": P.hx(self.token),
                                               "expires_at": NOW + 7 * 86400_000,
                                               "fingerprint": k.owner.state().fingerprint})], ts=self.now_ms))
        assert s == 200, out
        # a first set-up as an app does it: nothing more is signed, and each reader takes the chains by itself
        self.gate.tick()
        self.calendar_setup()
        self.release_store()
        assert not [r for r in k.owner.state().records["release"] if r.op == "heads.accept"]
        assert {x["reader"]: x["state"] for x in self.readers()} == {
            "desk-gate": "ok", "day-signer": "ok", "desk-export": "ok"}

    def readers(self) -> list:
        s, out = self.kit.call("GET", "/v1/circles/state")
        assert s == 200, out
        return out["readers"]

    def accept_heads(self):
        # the clock itself moves on: desk-core refuses a later change dated before its newest heads.accept
        self.at(self.now_ms + 1)
        st = self.kit.owner.state()
        self.change(("release", "heads.accept", "heads.accept", {"heads": dict(st.heads),
                                                          "seqs": {c: st.seq(c) for c in P.CHAINS}}))
        self.gate._view.sig = ()
        assert self.gate.view().marks_ok

    def confirm_device(self, cred_pub: str):
        k, sha = self.kit, P.hx(P.unb64u(cred_pub))
        for op in ("asker.pending", "asker.nonce", "asker.confirm"):
            body = {"asker": ASKER, "cred_sha256": sha}
            if op == "asker.nonce":
                body.update(nonce=P.b64u(os.urandom(8)), ts=self.now_ms)
            path = f"/v1/askers/{ASKER}/" + ("confirm" if op == "asker.confirm" else "nonce")
            s, out = k.call("POST", path, k.signed([("askers", op, ASKER, body)], ts=self.now_ms))
            assert s == 200, (op, out)

    def release_store(self):
        """The release store as the real writers make it: one run of the day signer (frontdesk/daysign.py: rows,
        manifests, the flag statements desk-core asked for, its head) and one of desk-export (frontdesk/export.py:
        its manifests and head), on the shared clock. Nothing here writes a signed object itself, so a place a
        writer leaves out (desk-gate reads the day signer's head from days-head/) fails this test."""
        import chains as CH
        import reader as RD
        now = self.now_ms
        until = (dt.date.fromisoformat(RANGE["to"]) + dt.timedelta(days=30)).isoformat()
        RD.write_json(os.path.join(self.kit.dir, "calendar", "calendars.json"),     # the scheduler's horizon fetch
                      {"calendars": [{"account": "personal", "id": CALENDAR, "name": "Mine", "access_role": "owner",
                                      "primary": True}],                 # his own: no one asks whose it is
                       "fetched_at": now, "until": until})
        CH.write_atomic(os.path.join(self.kit.dir, "calendar", "events.jsonl"),
                        "".join(json.dumps(e) + "\n" for e in self.events).encode())
        RD.write_json(os.path.join(self.kit.dir, "registry", "names.json"),         # the registry snapshot
                      {"v": 1, "at": now, "owner": ["alex"], "others": [], "merged": {}})
        DS.run(self.kit.dir, now, state_dir=os.path.join(self.state, "day-signer"))
        EX.run(self.kit.dir, NoGraph(), now, os.path.join(self.state, "desk-export"))

    def digest_tick(self, release: int) -> None:
        """desk-core's tick at the digest's own moment (`release` less the delay), as its 30-second loop has it: the
        digest goes on time, and only an on-time digest's release sends anything by itself."""
        self.at(release - S.RELEASE_DELAY_MS + 30_000)
        S.tick(self.desk)

    def release_tick(self):
        """The release moment in the three loops: desk-core binds its automatic answers, the day signer co-signs each
        at its next poll, and desk-core's next tick hands them on."""
        S.tick(self.desk)
        assert DS.cosign(self.kit.dir, self.now_ms, state_dir=os.path.join(self.state, "day-signer")) == {
            "signed": 1, "refused": {}, "expired": 0}
        S.tick(self.desk)

    def calendar_setup(self):
        """What the day signer needs from the owner before it writes a row: his home zone (whose each calendar is,
        it decides itself, and it reads the calendar as it is now)."""
        import chains as CH
        h, row = CH.content_row(json.dumps({"tz": "UTC", "days": {}}))
        CH.write_atomic(os.path.join(self.kit.dir, "log", "content", f"{h}.cbor"), row)
        self.kit.owner.commit("changes", "home.set", "home", {"sha": h})

    def switch(self, on: bool, direct=False):
        body = {"circle": CIRCLE, "intent": "availability", "on": on}
        if not direct:
            s, out = self.kit.call("PUT", f"/v1/trust-circles/{CIRCLE}/auto", self.kit.signed(
                [("release", "auto_switch.set", f"auto:{CIRCLE}:availability", body)], ts=self.now_ms))
            assert s == 200, out
            return out
        # the direct narrowing path (§8.2): the owner's app posts it to the gate itself
        leaf = self.kit.owner.change("release", "auto_switch.set", f"auto:{CIRCLE}:availability", body)
        signed = self.kit.owner.sign("auto_switch.set", [leaf], ts=self.now_ms)
        status, doc, _ = self.http("POST", "/v1/narrow", {"signed": signed})
        assert status == 202 and doc["applied"] == 1, doc

    # -- desk-gate's own work, as its worker threads do it
    def gate_round(self):
        self.gate.push_inbound()
        self.desk.process_pending()
        self.gate.poll_outbound(wait_s=0)                  # a long poll: an item reaches the gate as it is composed
        self.gate.tick()
        self.release_store()                               # the day signer's next run answers desk-core's flags
        S.tick(self.desk)                                  # desk-core's clock (every 5 s): a card whose flag came redrafts

    # -- the asker's browser, on the gate's HTTP
    def http(self, method, path, body=None, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"Content-Type": "application/json", "Origin": ORIGIN}
        if cookie:
            headers["Cookie"] = cookie
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        r = c.getresponse()
        raw = r.read()
        set_cookie = r.getheader("Set-Cookie")
        c.close()
        return r.status, json.loads(raw or b"{}"), set_cookie

    def register(self):
        self.auth = W.SoftAuthenticator(HOST, ORIGIN)
        inv = P.b64u(self.token)
        s, opts, _ = self.http("POST", "/v1/webauthn/register/options", {"invite": inv})
        assert s == 200, opts
        reg = self.auth.register(P.unb64u(opts["nonce"]))
        s, doc, set_cookie = self.http("POST", "/v1/webauthn/register", {"invite": inv, "nonce": opts["nonce"], **reg})
        assert s == 200 and doc["asker"] == ASKER, doc
        self.cookie = set_cookie.split(";", 1)[0]
        (pub,) = self.gate.store.q("SELECT pub FROM creds")[0]
        return pub

    def _parse(self, ask, signature):
        """The parser stand-in, reading the day an ask names ("the 21st" is 20 to 21 January): asks about different
        days are different ranges, so desk-core's repeat window (§7.6) does not hold one back as asked twice."""
        m = re.search(r"the (\d+)(?:st|nd|rd|th)\b", (ask or {}).get("text") or "")
        to = f"2027-01-{int(m.group(1)):02d}" if m else RANGE["to"]
        self.kit.parse = {**self.kit.parse, "asks": [{**self.kit.parse["asks"][0], "range": {**RANGE, "to": to}}]}
        return self.kit.llm(ask, signature)

    def ask(self, text):
        ask = {"text": text, "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}
        s, c, _ = self.http("POST", "/v1/asks/options", {}, self.cookie)
        assert s == 200, c
        a = self.auth.assert_(P.webauthn_challenge(c["gate_nonce"], c["ts"], P.ask_sha256(ask)))
        s, doc, _ = self.http("POST", "/v1/asks", {"ask": ask, "assertion": {**a, "gate_nonce": c["gate_nonce"],
                                                                            "ts": c["ts"]}}, self.cookie)
        assert s == 200 and doc["state"] == "sent", doc
        return doc["ask"], ask

    def page_asks(self) -> dict:
        s, doc, _ = self.http("GET", "/v1/asks", None, self.cookie)
        assert s == 200
        return {a["id"]: a for a in doc["asks"]}

    def approvers(self) -> dict:
        s, doc, _ = self.http("GET", "/v1/approvers", None, self.cookie)
        assert s == 200
        return doc


def page_verdict(front: Front, item: dict, ask: dict, tmp) -> str | None:
    """The asker page's own check (lib.js) of a delivered answer, under node: "" when it verifies. None without node."""
    node = shutil.which("node")
    if not node:
        return None
    data = tmp / "page-check.json"
    data.write_text(json.dumps({"approvers": front.approvers(), "item": item, "ask": ask, "asker": ASKER}))
    lib = os.path.join(ROOT, "stack", "public", "asker", "lib.js")
    script = (f"import * as L from {json.dumps('file://' + lib)};"
              "import {readFileSync} from 'node:fs';"
              f"const d = JSON.parse(readFileSync({json.dumps(str(data))}, 'utf8'));"
              "const chain = await L.replayApprovers(L.unb64u(d.approvers.genesis), d.approvers.records || []);"
              "const a = d.item.answer, o = {chain, askId: d.item.id, askSha256: d.item.ask_sha256, ask: d.ask, asker: d.asker};"
              "const why = a.auto === true ? await L.verifyAuto(a, o) : await L.verifyAnswer(a, o);"
              "process.stdout.write(JSON.stringify(why));")
    r = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout)


@pytest.fixture
def front(tmp_path):
    f = Front(tmp_path)
    yield f
    f.close()


def _registered(front: Front):
    front.owner_setup()
    pub = front.register()
    front.gate_round()                                     # the registration reaches desk-core
    front.confirm_device(pub)
    front.release_store()


def test_a_device_confirmed_from_one_envelope_shows_its_code_before_the_gate_reads_the_chain(front):
    """Both apps sign asker.pending and asker.nonce together. desk-core appends both and sends desk-gate the nonce's
    leaf, which it stores and serves the new device at once, not only when it next reads the askers chain."""
    front.owner_setup()
    pub = front.register()
    front.gate_round()
    k, sha = front.kit, P.hx(P.unb64u(pub))
    n = k.owner.state().versions[("askers", ASKER)]
    body, nonce = {"asker": ASKER, "cred_sha256": sha}, P.b64u(os.urandom(8))
    signed = k.owner.sign("asker.pending", [
        k.owner.change("askers", "asker.pending", ASKER, body, base_version=n),
        k.owner.change("askers", "asker.nonce", ASKER, {**body, "nonce": nonce, "ts": front.now_ms - 10},
                       base_version=n + 1)], ts=front.now_ms)
    s, out = k.call("POST", f"/v1/askers/{ASKER}/nonce", signed)
    assert s == 200, out
    front.gate.poll_outbound(wait_s=0)
    assert front.gate.store.one("SELECT asker FROM nonces WHERE cred=?", (sha,)) == (ASKER,), "not relayed"
    s, doc, _ = front.http("GET", "/v1/nonce", cookie=front.cookie)
    assert s == 200 and nonce in json.dumps(doc), doc
    s, out = k.call("POST", f"/v1/askers/{ASKER}/confirm", k.signed([("askers", "asker.confirm", ASKER, body)],
                                                                    ts=front.now_ms))
    assert s == 200 and front.desk.view().device_state(ASKER, sha) == "confirmed", out


def _approved_and_fetched(front: Front, text: str):
    ask_id, _ = front.ask(text)
    front.gate_round()
    (s, out), _ = front.kit.decide(front.kit.decision_leaves(ask_id), ts=front.now_ms)
    assert s == 200 and out["results"][0]["state"] == "queued", out
    front.gate.push_inbound()
    front.gate.poll_outbound(wait_s=0)
    row = front.gate.store.one("SELECT delivered, deliver_at FROM asks WHERE id=?", (ask_id,))
    assert row[0] == 1, "the gate refused the approved answer at its fetch"
    return ask_id, row[1]


def _released_once(front: Front):
    """A first ask the owner approves: the person's first answer is never automatic (§19 phase 3)."""
    ask_id, _ = front.ask("Is Alex free on the 20th?")
    front.gate_round()
    front.kit.decide(front.kit.decision_leaves(ask_id), ts=front.now_ms)
    front.gate_round()
    deliver_at = front.gate.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0]
    assert deliver_at, "the first, approved answer did not leave"
    front.at(int(deliver_at * 1000) + 1000)
    front.gate.tick()
    assert front.gate.store.one("SELECT 1 FROM ledger WHERE ask=?", (ask_id,)), "it was held back at its slot"


def _next_release_moment(front: Front) -> int:
    """The next digest's release moment on desk-core's own reckoning (digest time plus the fixed delay), of a digest
    still to come, so desk-core's tick can send it on time (Front.digest_tick)."""
    import core_decide as D
    today = front.desk.today(front.desk.home_tz())
    moments = D.digest_moments(front.desk, today, front.desk.view()) + \
        D.digest_moments(front.desk, today + dt.timedelta(days=1), front.desk.view())
    return min(m + S.RELEASE_DELAY_MS for m in moments if m > front.now_ms)
