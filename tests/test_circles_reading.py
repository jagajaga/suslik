# SPDX-License-Identifier: AGPL-3.0-only
"""A question that the model could not read when it came: the card says so, desk-core asks again by itself, and the card
is drafted once it was read. desk-core, desk-llm-proxy and the calls between them are real; only the provider is a
stand-in. Invented names only."""
import http.client
import json
import os
import ssl
import threading

import pytest

import assertion as AS
import compkey
import core as CORE
import core_decide as D
import core_sched as S
import daysign as DS
import fdhttp as H
import llmproxy as LP
import proto as P
import reader as RD
from core_desk import DAY_MS, Desk, NoReading
from frontdesk_core_kit import HOST, NOW, Kit, _write_key
from test_circles_open_list import front  # noqa: F401  (the fixture)
from test_frontdesk_core_peers import GROUP, PEER_ASKER, Peer, PeerCtx, bind
from test_frontdesk_llm import GOOD

MIN, TTL = 60_000, 7 * DAY_MS
TRIES = [0, 1, 6, 21, 81, 141, 201]                     # minutes after it came


class Provider:
    def __init__(self):
        self.down, self.calls = None, 0

    def __call__(self, body):
        self.calls += 1
        if self.down:
            raise self.down
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": json.dumps(GOOD)}]}


@pytest.fixture
def kit(tmp_path):
    k = Kit(tmp_path)
    k.setup_person()
    _write_key(k.dir, "desk-llm-proxy", k.owner.comp_keys["desk-llm-proxy"])
    k.provider = Provider()
    k.proxy = LP.Proxy(k.dir, HOST, k.provider, str(tmp_path / "proxy-state"), clock=k.clock)
    srv = H.serve(LP.router(k.proxy), "127.0.0.1", 0, "p" * 40, "desk-llm-proxy")
    k.desk.llm = k.client = CORE.llm_client(f"http://127.0.0.1:{srv.server_address[1]}", "p" * 40)
    k.days(k.person, "2027-01-20", 3)
    yield k
    srv.shutdown()


def arrive(kit, text="Is Alex free on the 21st?", **kw) -> str:
    a, s, out = kit.ask(text=text, **kw)
    assert s == 200, out
    kit.desk.process_pending()
    return a


def unstamped(kit, signed: dict) -> dict:
    """The same reading as desk-llm-proxy signed it before the update: without the time of the ask it was made for."""
    obj = {k: x for k, x in signed["obj"].items() if k != "asked_at"}
    return compkey.sign_obj(kit.owner.comp_keys["desk-llm-proxy"], "desk-llm-proxy", "parse", obj)


def reason(kit, a) -> str:
    return kit.card(a)[0]["ready_reason"]


def audited(kit, kind) -> int:
    return kit.desk.db.one("SELECT count(*) AS n FROM audit WHERE kind=?", kind)["n"]


DOWN = {"too slow": TimeoutError("too slow"), "unreachable": ConnectionRefusedError(), "busy": LP.Refused("provider"),
        "cut off": http.client.RemoteDisconnected(), "certificate": ssl.SSLCertVerificationError("certificate has expired")}


@pytest.mark.parametrize("down", DOWN.values(), ids=list(DOWN))
def test_a_question_the_model_missed_is_read_later_and_its_card_renewed(kit, down):
    kit.provider.down = down
    a = arrive(kit)
    old, _, sha = kit.desk.load_card(a)
    assert (old["parse"], old["parts"], old["body"], old["ready_reason"]) == (None, [], None, "unread")
    assert "no_ai" not in [x["code"] for x in old["risk"]], "nobody asked for that"
    assert audited(kit, "ask.parsed") == 0
    kit.provider.down = None
    kit.clock.t = NOW + 2 * MIN
    assert kit.desk.read_again() and not kit.desk.read_again()
    S.tick(kit.desk)
    new, _, now_sha = kit.desk.load_card(a)
    assert new["parse"]["obj"]["parse"] == GOOD and new["body"] is not None and now_sha != sha
    assert audited(kit, "ask.parsed") == 1
    sig = {"kind": "assertion", "asker": kit.asker, "assertion": new["question"]["assertion"], "cred_pub": kit.cred_pub}
    with pytest.raises(LP.Refused, match="served"):
        kit.proxy.parse({"text_obj": new["question"]["ask"], "signature": sig})      # one parse of an ask, as ever


def test_the_tries_are_spaced_out_until_the_ask_ends_and_a_restart_changes_nothing(kit):
    kit.provider.down = LP.Refused("provider")
    a = arrive(kit)
    at = [0]
    for minute in range(1, 205):
        kit.clock.t = NOW + minute * (MIN + 1000)
        if minute % 10 == 0:                                                  # desk-core starts anew
            kit.desk = Desk(kit.dir, host=HOST, llm=kit.client, clock=kit.clock)
        before = kit.provider.calls
        while kit.desk.read_again():
            at.append(minute)
            assert kit.provider.calls - before <= 1                           # (in the loop: else it may never end)
    assert at == TRIES
    S.tick(kit.desk)
    assert reason(kit, a) == "unread"
    kit.clock.t = NOW + 8 * DAY_MS
    S.tick(kit.desk)
    assert not kit.desk.read_again()


@pytest.mark.parametrize("why", ["two answers fail the check", "refused: served", "no model at all"])
def test_a_question_that_will_not_be_read_says_so_and_is_asked_no_more(kit, why):
    calls = []

    def llm(ask, sig):
        calls.append(1)
        if why.startswith("two"):
            return {"obj": {"k": "parse"}, "sig": "AA", "by": "desk-llm-proxy"}
        kit.client(ask, sig)                                        # its one parse went out, and never arrived
        return kit.client(ask, sig)
    kit.desk.llm = None if why == "no model at all" else llm
    a, s, _ = kit.ask()
    kit.desk.process_pending()
    for minute in (1, 6, 21, 81, 141):
        kit.clock.t = NOW + minute * MIN
        kit.desk.read_again()
        S.tick(kit.desk)
    assert reason(kit, a) == "unreadable"
    assert len(calls) == {"two": 2, "ref": 1, "no ": 0}[why[:3]]


@pytest.mark.parametrize("channel", ["link", "peer"])
def test_the_same_words_asked_again_are_read_again_and_an_older_reading_is_refused(kit, channel):
    """Monday's "tomorrow" is not Thursday's. The hash, the asker and the credential of two such asks are the same, so
    only the time tells their readings apart: desk-core refuses one made before the ask, whoever hands it over."""
    peer, when = Peer(), {"t": NOW}
    ours = bind(kit, peer) if channel == "peer" else None

    def ask():
        kit.clock.t = when["t"]
        if channel == "link":
            return arrive(kit)
        f = peer.frame(ours, at=when["t"] // MIN + 1)           # its own minute, not over when the proxy began
        PeerCtx(kit.desk).inbound_peer(f["id"], peer.fp, GROUP, f, when["t"], peer.pub)
        kit.desk.process_pending()
        return f["id"]
    monday = ask()
    old = kit.desk.read_open(monday)["parse"]
    assert old["obj"]["parse"] == GOOD and kit.provider.calls == 1
    when["t"] = NOW + 3 * DAY_MS
    thursday = ask()
    new = kit.desk.read_open(thursday)["parse"]
    assert kit.provider.calls == 2 and new["obj"]["at"] == when["t"]
    assert new["obj"]["asker"] == old["obj"]["asker"]
    # a third time; desk-llm hands over what it kept, then the model is back and the ask is read for itself
    when["t"] += 60 * MIN
    kit.desk.llm = lambda *_: new
    third = ask()
    assert kit.desk.read_open(third)["parse"] is None and reason(kit, third) == "unread"
    kit.desk.llm = kit.client
    kit.clock.t += 2 * MIN
    assert kit.desk.read_again() and kit.desk.read_open(third)["parse"]["obj"]["at"] == kit.clock()


@pytest.mark.parametrize("age,taken", [(TTL, True), (TTL + 1, False),
                                       (-AS.MAX_SKEW_MS, True), (-AS.MAX_SKEW_MS - 1, False)])
@pytest.mark.parametrize("kind", ["peer", "preview"])
def test_an_ask_older_than_the_record_is_refused_whoever_signed_it(kit, kind, age, taken):
    """The record forgets an ask once its signature is too old: were it still taken then, it would be read twice."""
    at = (NOW // MIN + 1) * MIN                     # a frame's time is in whole minutes, and not before the proxy began
    ask = {"text": "Is Alex free on the 21st?", "owner_only": False, "lang": "en", "tz": "UTC"}
    if kind == "peer":
        peer = Peer()
        sig = {"kind": "peer", "asker": PEER_ASKER, "frame": peer.frame(bind(kit, peer), at=at // MIN), "group": GROUP,
               "root_pub": peer.pub}
    else:
        kit.clock.t = at
        sig = {"kind": "preview", "signed": kit.text_signed("preview", P.ask_sha256(ask))}
    kit.clock.t = at + age
    if taken:
        assert kit.proxy.parse({"text_obj": ask, "signature": sig})["obj"]["parse"] == GOOD
    else:
        with pytest.raises(LP.Refused, match="old"):
            kit.proxy.parse({"text_obj": ask, "signature": sig})
    assert kit.provider.calls == taken


@pytest.mark.parametrize("early,taken", [(AS.MAX_SKEW_MS, True), (AS.MAX_SKEW_MS + 1, False)])
def test_a_phone_whose_clock_runs_ahead_is_still_read(kit, early, taken):
    """The time in an ask is the gate's own, checked to 5 minutes. A reading names that time and is taken for it alone;
    one made before the update named none, and may be that much older than the ask, and no more."""
    a, s, _ = kit.ask()
    o, r = kit.desk.read_open(a), kit.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    signed = kit.client(o["ask"], {"kind": "assertion", "asker": kit.asker, "assertion": o["assertion"], "cred_pub": kit.cred_pub})
    who = {"asker": kit.asker, "cred_sha256": AS.cred_sha256(kit.cred_pub)}
    assert kit.desk._parse_ok(signed, r["ask_sha256"], o["ask"], who, o["assertion"]["ts"])
    assert not kit.desk._parse_ok(signed, r["ask_sha256"], o["ask"], who, o["assertion"]["ts"] + 1)
    old = unstamped(kit, signed)
    assert kit.desk._parse_ok(old, r["ask_sha256"], o["ask"], who, old["obj"]["at"] + early) is taken


@pytest.mark.parametrize("behind,taken", [(4, True), (6, False)])
def test_a_peers_question_takes_no_reading_from_before_it(kit, behind, taken):
    """The proxy's own reading of this very frame as it signed it before the update (no time of the frame in it), all of
    it right but its time, as from a clock that is behind: more than 5 minutes before the frame's time (whole minutes,
    not ms) it is refused, and the ask is read again."""
    peer = Peer()
    f = peer.frame(bind(kit, peer), at=NOW // MIN + 1)
    kit.clock.t, given = f["at"] * MIN, []

    def early(ask, signature):
        obj = {**kit.client(ask, signature)["obj"], "at": f["at"] * MIN - behind * MIN}
        given.append(unstamped(kit, {"obj": obj}))                  # a reading part of before the update
        return given[-1]
    kit.desk.llm = early
    PeerCtx(kit.desk).inbound_peer(f["id"], peer.fp, GROUP, f, kit.clock(), peer.pub)
    kit.desk.process_pending()
    assert len(given) == 1 and given[0]["obj"]["ask_sha256"] == P.dhash(f)
    if taken:
        assert kit.desk.read_open(f["id"])["parse"] == given[0]
        return
    assert kit.desk.read_open(f["id"])["parse"] is None and reason(kit, f["id"]) == "unread"
    later = {**given[0]["obj"], "at": f["at"] * MIN + 2 * MIN}
    kit.desk.llm = lambda *_: compkey.sign_obj(kit.owner.comp_keys["desk-llm-proxy"], "desk-llm-proxy", "parse", later)
    kit.clock.t += 2 * MIN
    assert kit.desk.read_again() and kit.desk.read_open(f["id"])["parse"]["obj"] == later


def test_a_preview_takes_no_reading_from_before_it(kit):
    ask = {"text": "Is Alex free on the 21st?", "owner_only": False, "lang": "en", "tz": "UTC"}

    def preview():
        s, out = kit.call("POST", f"/v1/circles/people/{kit.person}/preview",
                          {**kit.text_signed("preview", P.ask_sha256(ask)), "ask": ask})
        assert s == 200, out
        return out["card"]["obj"]["parse"]
    first = preview()
    kit.clock.t += 10 * MIN
    assert first["obj"]["at"] < preview()["obj"]["at"] and kit.provider.calls == 2       # the same words, read again
    kit.desk.llm = lambda *_: first
    assert preview() is None


@pytest.mark.parametrize("status,code,final", [(409, "served", True), (403, "assertion", True), (403, "asker", False),
                                               (403, "chains", False), (401, "bearer", False), (503, "provider", False),
                                               (502, "worker", False), (429, "busy", False)])
def test_which_answers_of_the_parser_end_the_tries(monkeypatch, status, code, final):
    monkeypatch.setattr(H, "call", lambda *a, **kw: (status, {"code": code}))
    with pytest.raises(NoReading) as e:
        CORE.llm_client("http://127.0.0.1:1", "x")({}, {})
    assert e.value.final is final


def test_a_card_he_is_writing_on_stays_and_is_renewed_afterwards(kit):
    kit.provider.down = TimeoutError()
    a = arrive(kit)
    sha = kit.desk.load_card(a)[2]
    kit.ask_check(a, "I will be around that day.")
    kit.provider.down = None
    kit.clock.t = NOW + 2 * MIN
    assert kit.desk.read_again()
    S.tick(kit.desk)
    assert kit.desk.load_card(a)[2] == sha, "the card under his hands changed"
    kit.desk.db.x("DELETE FROM checks")                                       # he gave it up
    S.tick(kit.desk)
    assert kit.desk.load_card(a)[0]["body"] is not None


def test_a_decision_on_the_card_before_it_was_read_is_answered_changed(kit):
    kit.provider.down = TimeoutError()
    a = arrive(kit)
    r = kit.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    no = kit.desk.refusal_body(r)
    leaves = kit.decision_leaves(a, kind="refusal", body_text=no["text"], preview_text=no["preview"])
    kit.provider.down = None
    kit.clock.t = NOW + 2 * MIN
    kit.desk.read_again()
    S.tick(kit.desk)
    (s, out), _ = kit.decide(leaves, ts=kit.clock())
    assert out["results"][0]["state"] == "changed", out


def test_only_open_questions_meant_for_the_model_are_read_again(kit):
    kit.provider.down = TimeoutError()
    a = arrive(kit)
    r = kit.desk.db.one("SELECT * FROM asks WHERE id=?", a)
    no = kit.desk.refusal_body(r)
    leaves = kit.decision_leaves(a, kind="refusal", body_text=no["text"], preview_text=no["preview"])
    (s, out), _ = kit.decide(leaves, ts=kit.clock())
    assert out["results"][0]["state"] == "queued", out
    mine = arrive(kit, "Just for you: are you around?", owner_only=True)
    assert reason(kit, mine) == "owner_only"
    held = arrive(kit, "Is Alex free on the 22nd?")
    calls = kit.provider.calls
    kit.clock.t = NOW + 2 * MIN
    kit.desk.db.x("INSERT INTO holds(person, since, reason) VALUES(?, 1, 'rate')", kit.person)
    assert not kit.desk.read_again() and kit.provider.calls == calls
    kit.desk.db.x("DELETE FROM holds")
    kit.desk.db.x("UPDATE asks SET collapsed=1 WHERE person=?", kit.person)   # an old build's over-budget mark: read
    assert kit.desk.read_again() and not kit.desk.read_again() and kit.provider.calls == calls + 1
    assert kit.desk.read_open(held)["reading"]["tries"] == 2


def test_questions_are_read_one_at_a_time_and_waiting_holds_up_nothing(kit):
    kit.provider.down = TimeoutError()
    a, b = arrive(kit), arrive(kit, "Is Alex free on the 22nd?")
    kit.clock.t = NOW + 2 * MIN
    asked, go = threading.Event(), threading.Event()

    def slow(ask, sig):
        asked.set()
        assert go.wait(20)
        return kit.client(ask, sig)
    kit.provider.down, kit.desk.llm = None, slow
    t = threading.Thread(target=kit.desk.read_again)
    t.start()
    assert asked.wait(10)
    done = []

    def others():
        with kit.desk.person_lock(kit.person):
            S.tick(kit.desk)
            done.append(1)
    o = threading.Thread(target=others)
    o.start()
    o.join(10)
    ok = bool(done)
    go.set()
    t.join(20)
    o.join(20)
    assert ok, "the clock waited for the model"
    assert sum(kit.desk.read_open(x).get("parse") is not None for x in (a, b)) == 1


def test_an_answer_that_comes_after_the_ask_has_gone_writes_nothing(kit):
    kit.provider.down = TimeoutError()
    a = arrive(kit)
    kit.provider.down = None
    kit.clock.t = NOW + 2 * MIN

    def late(ask, sig):
        kit.desk.drop_open(a)
        return kit.client(ask, sig)
    kit.desk.llm = late
    kit.desk.read_again()
    assert kit.desk.read_open(a) is None and audited(kit, "ask.parsed") == 0


def test_an_ask_closed_while_the_model_is_asked_stays_closed(kit):
    def closing(ask, sig):
        kit.desk.db.x("UPDATE asks SET state='closed'")                       # as a revoked asker's are
        kit.desk.drop_open(a)
        return kit.client(ask, sig)
    kit.desk.llm = closing
    a, s, _ = kit.ask()
    kit.desk.process_pending()
    assert kit.desk.db.one("SELECT state FROM asks WHERE id=?", a)["state"] == "closed" and kit.desk.load_card(a) is None


def test_the_preview_says_that_it_could_not_be_read(kit):
    kit.provider.down = LP.Refused("provider")
    ask = {"text": "Is Alex free on the 21st?", "owner_only": False, "lang": "en", "tz": "Europe/Lisbon"}
    out = D.preview(kit.desk, kit.person, kit.text_signed("preview", P.ask_sha256(ask)), ask)
    assert out["card"]["obj"]["ready_reason"] == "unreadable", "nobody reads a preview again"


def test_the_proxys_log_names_the_fault_and_nothing_else(kit, monkeypatch, capsys):
    class Conn:
        def __init__(self, *a, **kw):
            assert 3 * kw["timeout"] < 60                     # all of a text's calls, before desk-core stops waiting

        def request(self, *a, **kw):
            pass

        def getresponse(self):
            return type("R", (), {"status": 401, "read": lambda s: json.dumps(
                {"error": {"type": "authentication_error", "message": "key CANARY-KEY for CANARY-TEXT"}}).encode()})()
    monkeypatch.setattr(http.client, "HTTPSConnection", Conn)
    with pytest.raises(LP.Refused, match="provider"):
        LP.Provider("CANARY-KEY", None, None)({"messages": "CANARY-TEXT"})
    log = capsys.readouterr().err
    assert "the provider answered 401 authentication_error" in log and "CANARY" not in log
    assert LP.error_kind(b'{"error": {"type": "Some text of a person"}}') == LP.error_kind(b"<html>") == ""


def test_the_day_signer_answers_a_new_question_at_its_next_look_and_then_rests(front, monkeypatch):
    """desk-core's request for a flag statement is a change the day signer sees, like a new record: one run for all the
    requests there are, and none while nothing changes. A new question's flag comes in the run that states his days for
    it; a flag asked for alone (a card renewing its own) gets a run of its own."""
    runs, real = [], DS.run
    monkeypatch.setattr(RD, "now_ms", lambda: front.now_ms)
    monkeypatch.setattr(DS, "run", lambda d, *a, **kw: runs.append(front.now_ms) or real(d, *a, **kw))
    front.kit.his_days_waits = True        # only the serving day signer answers: his days and their flag, one run
    start, asks = front.now_ms, []

    def sleep(s):
        front.at(front.now_ms + int(s * 1000))
        if front.now_ms == start + 60_000:
            asks.extend(front.ask(t)[0] for t in ("Is Alex free on the 21st?", "Is Alex free on the 22nd?"))
            front.gate.push_inbound()
            front.desk.process_pending()
            assert {front.kit.card(a)[0]["ready_reason"] for a in asks} == {"checking"}
        if front.now_ms == start + 120_000:
            os.makedirs(os.path.join(front.kit.dir, "check-in", "flags"), exist_ok=True)
            with open(os.path.join(front.kit.dir, "check-in", "flags", f"{person()}_2027-01-24_2027-01-24"), "wb"):
                pass

    def person():
        return front.kit.card(asks[0])[0]["person"]
    DS.serve(front.kit.dir, stop=lambda: front.now_ms >= start + 5 * MIN, sleep=sleep, clock=lambda: front.now_ms / 1000)
    assert runs == [start, start + 60_000, start + 120_000], "the first run, one for both questions, one for the flag"
    assert os.path.exists(os.path.join(front.kit.dir, "days", "flags", f"{person()}_2027-01-24_2027-01-24.json"))
    S.tick(front.desk)
    for a in asks:
        card = front.kit.card(a)[0]
        assert card["flag"] is not None and card["body"] is not None and card["ready_reason"] != "checking"


@pytest.fixture(autouse=True)
def _calendar_answers(monkeypatch):
    """desk-core's calendar answers (templates, day rows, his days) are off in production while circles share only
    ticked facts (core_desk.CALENDAR); this file drives that path, as it was until it is removed."""
    import core_desk
    monkeypatch.setattr(core_desk, "CALENDAR", True)
