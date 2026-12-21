# SPDX-License-Identifier: AGPL-3.0-only
"""A device removed on the direct narrowing path, while the approvers chain does not have the removal yet: desk-core
may be slow, or may withhold it. Until then the chains still take what that device signs, so whatever it signs after
its removal makes desk-gate let nothing out, and refuse nothing (PROTOCOL.md §12). Invented owner, askers and keys."""
import sqlite3

import pytest

import chains as CH
import gate as G
import proto as P
from gate_kit import AutoYes, World, told


def _kid(key) -> str:
    return P.key_id(P.pub_of(key))


def _hash(signed) -> str:
    return P.leaf_hash(signed["leaves"][0]["leaf"]).hex()


class Desk(World):
    """The owner's phone (stolen later), his tablet, and one open ask from Dana."""

    def __init__(self, tmp):
        super().__init__(tmp)
        self.auth, self.sess, self.cookie = self.register()
        self.tablet = self.device()
        self.ask_id, self.asked = self.another()

    def device(self, by=None):
        key = P.new_key()
        self.owner.commit("approvers", "approver.add", f"approver:{_kid(key)}",
                          {"key": _kid(key), "pub": P.pub_of(key), "kind": "hardware"}, key=by)
        return key

    def another(self):
        doc, ask = self.ask(self.auth, self.sess)
        return doc["ask"], ask

    def restart(self):
        g = self.gate
        g.store.db.close()
        self.gate = G.Gate(g.cfg, clock=self.clock, sender=self.sender, core=self.core, push=self.push)

    def removal(self, target=None, key=None, **kw):
        kid = _kid(target or self.owner.phone)
        return self.narrow("approver.revoke", {"key": kid}, chain="approvers", obj=f"revoke:{kid}",
                           key=key or self.tablet, **kw)

    def to_slot(self):
        self.clock.t += 3 * G.SLOT_S

    def waits(self) -> bool:
        """The same after a restart, whatever else is asked."""
        first = self.gate.waits(self.gate.view())
        self.restart()
        assert self.gate.waits(self.gate.view()) is first
        return first

    def refused(self, item) -> str:
        with pytest.raises(G.Refuse) as e:
            self.gate.accept_answer(item)
        return e.value.why


@pytest.fixture
def w(tmp_path):
    return Desk(tmp_path)


def test_removing_an_old_device_that_signs_nothing_more_holds_nothing(w):
    """He removes his old phone, which signed much long ago. What the tablet signs goes, before and after the removal
    is in the chain, and so does what was stored when it arrived."""
    w.invite()
    w.switch()
    w.owner.commit("release", "owner.name", "owner", {"name": "Alex"})
    w.gate.accept_answer(w.answer(w.ask_id, w.asked, key=w.tablet))
    removal = w.removal()
    assert w.gate.narrow(removal) == 1
    assert not w.waits()
    assert w.gate.session(w.cookie)
    assert w.refused(w.answer(*w.another())) == "key"                              # the phone's own
    w.to_slot()
    assert w.gate.release_due() == 1
    w.gate.accept_answer(w.answer(*w.another(), key=w.tablet))
    CH.append(w.circles, removal)
    assert not w.waits()
    w.gate.accept_answer(w.answer(*w.another(), key=w.tablet))
    w.to_slot()
    assert w.gate.release_due() == 2


def _adds(w):
    w.device(by=w.owner.phone)


def _switches(w):
    w.switch()


def _names(w):
    w.owner.commit("release", "owner.name", "owner", {"name": "Eli"})


def _stops(w):
    w.owner.commit("release", "stop.all", "stop", {"on": True})


def _lifts_the_removal(w):
    w.owner.commit("release", "lift.stop", "stop", {"stop": w.removed})


@pytest.mark.parametrize("signs", [_adds, lambda w: w.invite(), _switches, _names, _stops, _lifts_the_removal],
                         ids=["a device", "an invite", "a switch", "a name", "a stop", "a lift"])
def test_whatever_a_removed_device_signs_holds_everything_until_the_chain_has_its_removal(w, signs, monkeypatch):
    stored = w.answer(w.ask_id, w.asked, key=w.tablet)
    w.gate.accept_answer(stored)
    removal = w.removal()
    w.removed = _hash(removal)
    w.gate.narrow(removal)
    signs(w)                                                                       # desk-core appends it, not the removal
    assert w.waits() and w.gate.narrow_revoked_keys() == {_kid(w.owner.phone)}
    assert len(w.gate.approvers_doc()["narrowed"]) == 1
    item = w.answer(*w.another(), key=w.tablet)
    w.core.items = [item]
    with monkeypatch.context() as m:
        m.setattr(w.core, "outbound", lambda *_: pytest.fail("fetched"))
        assert w.gate.poll_outbound(0) == 0
    assert w.refused(item) == "chains"
    w.to_slot()
    assert w.gate.release_due() == 0
    w.gate.push_inbound()
    assert not told(w.core.got, "refused") and not told(w.core.got, "sent")        # it waits, and voids nothing
    assert w.gate.store.one("SELECT COUNT(*) FROM pending")[0] == 1
    CH.append(w.circles, removal)
    if signs is _stops:
        assert not w.gate.narrowings("stop.all")                                   # it is in the chain only
    assert not w.gate.waits(w.gate.view())                                         # no restart needed
    assert not w.waits()
    assert w.gate.release_due() == 1
    assert w.gate.poll_outbound(0) == 1
    w.to_slot()
    assert w.gate.release_due() == 1
    assert w.refused(w.answer(*w.another())) == "key"


def test_a_device_the_removed_one_added_signs_no_answer_and_lifts_nothing(w):
    removal = w.removal()
    w.gate.narrow(removal)
    x = w.device(by=w.owner.phone)
    assert w.refused(w.answer(w.ask_id, w.asked, key=x)) == "chains"
    w.owner.commit("release", "lift.stop", "stop", {"stop": _hash(removal)}, key=x)
    y = w.device(by=x)
    w.owner.commit("release", "lift.stop", "stop", {"stop": _hash(removal)}, key=y)
    assert w.waits() and w.gate.narrow_revoked_keys() == {_kid(w.owner.phone)}
    assert w.refused(w.answer(w.ask_id, w.asked)) == "chains"


def test_a_removed_device_lifts_no_stop(w):
    w.gate.narrow(w.removal())
    stop = w.narrow("stop.all", {"on": True}, key=w.tablet)
    w.gate.narrow(stop)
    w.owner.commit("release", "lift.stop", "stop", {"stop": _hash(stop)})
    assert w.gate.narrowings("stop.all")
    w.restart()
    assert w.gate.narrowings("stop.all")


def test_a_lift_from_before_the_removal_still_counts(w):
    """Otherwise every stop the old phone ever lifted would come back with its removal."""
    stop = w.narrow("stop.all", {"on": True})
    w.gate.narrow(stop)
    w.owner.commit("release", "lift.stop", "stop", {"stop": _hash(stop)})
    w.gate.narrow(w.removal())
    assert not w.waits() and not w.gate.narrowings("stop.all")
    w.gate.accept_answer(w.answer(w.ask_id, w.asked, key=w.tablet))


def test_another_device_lifts_a_stop_and_a_removal(w):
    stop, removal = w.narrow("stop.all", {"on": True}), w.removal()
    w.gate.narrow(stop)
    w.gate.narrow(removal)
    w.owner.commit("release", "lift.stop", "stop", {"stop": _hash(stop)}, key=w.tablet)
    assert not w.gate.narrowings("stop.all") and not w.waits()
    w.owner.commit("release", "lift.stop", "stop", {"stop": _hash(removal)}, key=w.tablet)
    assert w.gate.narrow_revoked_keys() == set() and w.gate.approvers_doc()["narrowed"] == []
    w.owner.commit("release", "owner.name", "owner", {"name": "Alex"})              # and the phone signs again
    assert not w.waits()
    stop = w.narrow("stop.all", {"on": True}, key=w.tablet)
    w.gate.narrow(stop)
    w.owner.commit("release", "lift.stop", "stop", {"stop": _hash(stop)})
    assert not w.gate.narrowings("stop.all")
    w.gate.accept_answer(w.answer(w.ask_id, w.asked))


def test_two_removed_devices_do_not_bring_each_other_back(w):
    mac = w.device()
    of_phone, of_mac = w.removal(), w.removal(target=mac)
    w.gate.narrow(of_phone)
    w.gate.narrow(of_mac)
    w.owner.commit("release", "lift.stop", "stop", {"stop": _hash(of_mac)})
    w.owner.commit("release", "lift.stop", "stop", {"stop": _hash(of_phone)}, key=mac)
    assert w.waits() and w.gate.narrow_revoked_keys() == {_kid(w.owner.phone), _kid(mac)}
    # the tablet takes the phone's back: what the phone signed while it was out still lifts nothing
    w.owner.commit("release", "lift.stop", "stop", {"stop": _hash(of_phone)}, key=w.tablet)
    assert w.gate.narrow_revoked_keys() == {_kid(mac)} and w.waits()
    CH.append(w.circles, of_mac)
    assert not w.waits()


def test_of_two_devices_removing_each_other_the_first_one_here_stands(w):
    by_tablet, by_phone = w.removal(), w.removal(target=w.tablet, key=w.owner.phone)
    w.gate.narrow(by_tablet)
    with pytest.raises(G.Refuse) as e:
        w.gate.narrow(by_phone)
    assert e.value.why == "key"
    # desk-core has the other one: the tablet is out in the chain, the phone here, and nothing it signs since counts
    CH.append(w.circles, by_phone)
    assert w.waits() and w.gate.narrow_revoked_keys() == {_kid(w.owner.phone)}


@pytest.mark.parametrize("first", ["the removal", "the record"])
def test_which_of_the_two_arrives_first_changes_nothing(w, first):
    removal = w.removal()
    if first == "the removal":
        w.gate.narrow(removal)
        assert not w.waits()
    w.invite()
    if first == "the record":
        assert not w.waits()
        w.gate.narrow(removal)
    assert w.waits()


def test_a_removal_signed_by_a_device_that_was_behind_holds_until_the_chain_has_it(w):
    """The phone signed something the tablet had not seen: it may be from before, and cannot be told from after."""
    seen = dict(w.owner.state().heads)
    w.switch()
    leaf = w.owner.change("approvers", "approver.revoke", "approver:phone", {"key": _kid(w.owner.phone)})
    removal = P.sign_envelope(w.tablet, w.owner.envelope("approver.revoke", key=w.tablet, heads=seen), [leaf])
    w.gate.narrow(removal)
    assert w.waits()
    CH.append(w.circles, removal)
    assert not w.waits()


def test_a_removal_at_a_head_this_chain_does_not_have_holds(w):
    leaf = w.owner.change("approvers", "approver.revoke", "approver:phone", {"key": _kid(w.owner.phone)})
    heads = {**w.owner.state().heads, "askers": "0" * 64}
    w.gate.narrow(P.sign_envelope(w.tablet, w.owner.envelope("approver.revoke", key=w.tablet, heads=heads), [leaf]))
    assert w.waits()


def test_such_a_removal_holds_also_when_its_device_signed_nothing_here(w):
    """What this chain lacks may be the very record by which the removed device let another one in."""
    quiet = w.device()
    leaf = w.owner.change("approvers", "approver.revoke", "approver:quiet", {"key": _kid(quiet)})
    heads = {**w.owner.state().heads, "askers": "0" * 64}
    w.gate.narrow(P.sign_envelope(w.tablet, w.owner.envelope("approver.revoke", key=w.tablet, heads=heads), [leaf]))
    assert w.waits()


def test_an_invite_of_the_removed_device_opens_nothing_while_it_holds(w):
    """Nor does a device that came in by it before the removal reached desk-gate. Nothing of it is voided."""
    removal = w.removal()
    auth, sess, cookie = w.register(token=w.invite("as_mal", "pe_mal"))
    assert sess["asker"] == "as_mal"
    w.gate.store.q("INSERT INTO push(cred, asker, sub, at) VALUES(?,?,'{}',0)", (sess["cred"], "as_mal"))
    w.gate.narrow(removal)

    def login():
        c = w.gate.challenge("login", size=32)
        x = auth.assert_(P.unb64u(c["nonce"]))
        return w.gate.login({"id": x["cred"], "nonce": c["nonce"], **x})
    assert w.gate.session(cookie) is None
    with pytest.raises(G.Refuse):
        login()
    eli = w.invite()
    assert w.gate.invite(P.b64u(eli)) is None
    with pytest.raises(G.Refuse):
        w.register(token=eli)
    assert w.gate.session(w.cookie)                                                # Dana was invited long before
    assert w.gate.store.one("SELECT COUNT(*) FROM push")[0] == 1
    CH.append(w.circles, removal)
    assert w.gate.session(cookie) and login() and w.register(token=eli)


def test_a_waiting_removal_lets_its_device_narrow_and_holds_for_the_rest(w):
    """A recovery-key revocation waits 72 hours and suspends the phone, which may still stop things."""
    for _ in range(73):
        w.clock.t += 3600
    w.owner.now_ms = int(w.clock.t * 1000)
    w.accept_heads(key=w.tablet)
    removal = w.removal(key=w.owner.recovery)
    w.gate.narrow(removal)
    assert w.gate.narrow_suspended_keys() == {_kid(w.owner.phone)}
    w.owner.commit("askers", "asker.suspend", "as_dana", {"asker": "as_dana", "on": True})
    assert not w.waits() and w.gate.session(w.cookie)
    w.owner.commit("askers", "asker.suspend", "as_dana", {"asker": "as_dana", "on": False})
    assert w.waits()
    CH.append(w.circles, removal)                                                  # the chain has it, waiting there too
    assert not w.waits()


def test_a_removal_kept_without_its_heads_holds(w):
    """A store from before they were kept."""
    w.gate.narrow(w.removal())
    assert not w.waits()
    cfg = w.gate.cfg
    w.gate.store.db.close()
    db = sqlite3.connect(f"{cfg.queue_dir}/gate.db")
    db.execute("ALTER TABLE narrow DROP COLUMN heads")
    db.commit()
    db.close()
    w.gate = G.Gate(cfg, clock=w.clock, sender=w.sender, core=w.core, push=w.push)
    assert w.waits()


def test_no_automatic_answer_goes_by_a_switch_of_the_removed_device(tmp_path):
    w = World(tmp_path, sender=AutoYes())
    auth, sess, _ = w.register()
    ask_id = w.ask(auth, sess)[0]["ask"]
    w.clock.t += G.MIN_AFTER_ASK_S + 60
    w.owner.now_ms = int(w.clock.t * 1000)
    tablet = P.new_key()
    w.owner.commit("approvers", "approver.add", "approver:tablet",
                   {"key": _kid(tablet), "pub": P.pub_of(tablet), "kind": "hardware"})
    w.gate.narrow(w.narrow("approver.revoke", {"key": _kid(w.owner.phone)}, chain="approvers", key=tablet))
    item = w.auto(ask_id, [w.switch()], w.moment())
    with pytest.raises(G.Refuse) as e:
        w.gate.accept_auto(item)
    assert e.value.why == "chains"
