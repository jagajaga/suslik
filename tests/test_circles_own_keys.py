# SPDX-License-Identifier: AGPL-3.0-only
"""Each part of circles has one key of its own, and the set-up pins exactly that one (frontdesk/compkey.py): whether
the part starts first, the set-up comes first or both come at once, after a restart, and when the set-up is done again.
Every key here is made by the real start-up code and the real set-up; no test puts one in place by hand."""
import os
import random
import threading

import pytest

import chains as CH
import compkey
import core_desk
import core_readers as RDS
import daysign as DS
import draftcheck as DC
import export as EX
import gate as G
import genesis
import llmproxy as LP
import proto as P
import reader as RD
from frontdesk_kit import Owner

HOST = "ask.example.test"


def gate(d):
    return G.Gate(G.Config(circles_dir=d, queue_dir=os.path.join(d, "queue"),
                           key_dir=os.path.join(d, "keys", "desk-gate"), rp_id=HOST, origin=f"https://{HOST}",
                           egress="desk-egress:3128", egress_bearer="b" * 43, push_hosts=[], ask_ttl_s=7 * 86400,
                           listen="127.0.0.1:0"), core=object(), rand=random.Random(7))


def start_proxy(d):
    return LP.Proxy(d, HOST, None, os.path.join(d, "proxy-state")).priv


def start_job(module):
    """A job that runs and ends: the key it signs with is the one it loads. Without calendar, graph or set-up it stops
    after that, and it must not be because its key isn't the pinned one."""
    def start(d):
        loaded = []
        real = compkey.load_or_make
        with pytest.MonkeyPatch.context() as m:
            m.setattr(module.compkey, "load_or_make", lambda *a: loaded.append(real(*a)) or loaded[-1])
            try:
                module.run(d)
            except (RD.NotReady, CH.ChainError) as e:
                assert "not enrolled" not in str(e)
        (key,) = loaded
        return key
    return start


STARTS = {"desk-core": lambda d: core_desk.Desk(d, host=HOST).priv, "desk-gate": lambda d: gate(d).key,
          "desk-export": start_job(EX), "day-signer": start_job(DS), "desk-llm-proxy": start_proxy,
          "draft-check": start_job(DC)}


def set_up(d):
    """The owner's set-up at the host terminal: it pins what the server has, as his app then signs it."""
    Owner(d, pubs=genesis.published(d, make=True))
    return CH.verify(d).components


def test_every_part_the_set_up_pins_is_started_here():
    assert set(STARTS) == set(genesis.PHASE2)


@pytest.mark.parametrize("first", ["the part", "the set-up"])
@pytest.mark.parametrize("part", STARTS)
def test_the_set_up_pins_the_key_the_part_signs_with(tmp_path, part, first):
    d, start = str(tmp_path / "circles"), STARTS[part]
    running = start(d) if first == "the part" else None       # it goes on with this one after the set-up
    pinned = set_up(d)
    for key in filter(None, (running, start(d), start(d))):   # ... and loads it again at each restart
        assert P.pub_of(key) == pinned[part]
    assert CH.published_pub(d, part) == pinned[part]
    assert set_up(d) == pinned                                # the set-up done again
    assert P.pub_of(start(d)) == pinned[part]


def test_a_start_and_a_set_up_at_once_have_one_key(tmp_path, monkeypatch):
    """Both find no key and both make one; only one of them is ever there."""
    d, both = str(tmp_path / "circles"), threading.Barrier(2)
    real, got = P.new_key, []

    def new_key():
        both.wait(10)                                         # neither has written when the other looks
        return real()

    monkeypatch.setattr(compkey.P, "new_key", new_key)
    ts = [threading.Thread(target=lambda: got.append(compkey.load_or_make(d, "desk-gate"))) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert len({P.pub_of(k) for k in got}) == 1 and len(got) == 2
    assert CH.published_pub(d, "desk-gate") == P.pub_of(got[0])
    assert os.listdir(os.path.join(d, "keys", "desk-gate")) == ["key"]        # nothing left beside it
    assert os.stat(os.path.join(d, "keys", "desk-gate", "key")).st_mode & 0o777 == 0o600


def test_a_key_that_is_there_is_never_replaced(tmp_path):
    d = str(tmp_path / "circles")
    key = compkey.load_or_make(d, "desk-gate")
    compkey._make(compkey.key_paths(d, "desk-gate")[0])       # the other one looked before this one was there
    assert P.pub_of(compkey.load_or_make(d, "desk-gate")) == P.pub_of(key)


def test_the_asker_page_s_mark_verifies_with_the_pinned_key(tmp_path):
    """What the owner's app checks: before this, every circles page warned of a rollback from the set-up on."""
    d = str(tmp_path / "circles")
    gate(d)
    pinned = set_up(d)
    gate(d)                                                   # a restart publishes no other key
    assert gate(d).view().marks_ok
    with open(os.path.join(d, "marks", "desk-gate", "mark.cbor"), "rb") as f:
        mark = P.dcbor_decode(f.read())
    assert compkey.verify_obj(mark, "desk-gate", "mark", pinned["desk-gate"])


def test_the_doctor_names_a_part_that_signs_with_another_key(tmp_path, monkeypatch, capsys):
    d = str(tmp_path / "circles")
    pinned = set_up(d)
    gate(d).view()
    st = CH.verify(d)
    assert RDS.other_keys(d, st) == []
    monkeypatch.setenv("CIRCLES_DIR", d)
    monkeypatch.setattr(RDS, "readers", lambda *a: [])        # the marks are fine: only a key can be the fault here
    assert RDS.main() == 0
    mark = os.path.join(d, "marks", "desk-gate", "mark.cbor")
    with open(mark, "rb") as f:
        obj = P.dcbor_decode(f.read())["obj"]
    CH.write_atomic(mark, P.dcbor(compkey.sign_obj(P.new_key(), "desk-gate", "mark", obj)))
    assert RDS.other_keys(d, st) == ["desk-gate"]             # what it published is still the pinned one
    CH.write_atomic(compkey.key_paths(d, "draft-check")[1], P.pub_of(P.new_key()).encode())
    assert RDS.other_keys(d, st) == [c for c in pinned if c in ("desk-gate", "draft-check")]
    assert RDS.main() == 1
    assert "desk-gate: signs with another key than your set-up pinned" in capsys.readouterr().out
