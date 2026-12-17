# SPDX-License-Identifier: AGPL-3.0-only
"""A passkey's sign count (frontdesk/PROTOCOL.md §7; WebAuthn L3 §6.1.1 and §7.2): desk-gate keeps the highest count each
credential sent in a verified assertion, and when either that count or the new one is non-zero the new one must be
strictly greater, at a sign-in and at every request's own assertion alike. A passkey that has always sent 0 (a synced
one) is taken every time. A refused count reaches desk-core as the credential's hash and nothing else, once a day at
most. Invented keys only."""
import json
import sqlite3

import pytest

import gate as G
import proto as P
from gate_kit import World


@pytest.fixture
def w(tmp_path):
    return World(tmp_path)


def _sends(auth, n):
    """The authenticator's next assertion carries sign count `n` (SoftAuthenticator counts up before it signs)."""
    auth.count = n - 1


def _login(w, auth, n, forge=False):
    _sends(auth, n)
    c = w.gate.challenge("login", size=32)
    x = auth.assert_(P.unb64u(c["nonce"]))
    if forge:
        x["signature"] = P.b64u(b"\x30\x06\x02\x01\x01\x02\x01\x01")
    return w.gate.login({"id": x["cred"], "nonce": c["nonce"], **x})


def _ask(w, auth, sess, n):
    _sends(auth, n)
    return w.ask(auth, sess)[0]


def _stored(w, sess):
    return w.gate.store.one("SELECT sign_count FROM creds WHERE cred_id=?", (sess["cred_id"],))[0]


def _reports(w):
    return [json.loads(i) for (i,) in w.gate.store.q("SELECT item FROM inbound WHERE kind='cred_count'")]


@pytest.mark.parametrize("before,after,ok", [(5, 6, True), (5, 3, False), (5, 5, False), (0, 0, True),
                                             (0, 4, True), (4, 0, False)],
                         ids=["up", "down", "equal", "zero-zero", "zero-then-n", "n-then-zero"])
@pytest.mark.parametrize("where", ["sign-in", "ask"])
def test_a_count_that_does_not_go_up_is_refused_where_either_is_non_zero(w, before, after, ok, where):
    auth, sess, _ = w.register()                       # its registration's count (0) is not a verified assertion
    _login(w, auth, before)
    assert _stored(w, sess) == before
    if ok:
        _login(w, auth, after) if where == "sign-in" else _ask(w, auth, sess, after)
        assert _stored(w, sess) == after
        assert _reports(w) == []
        return
    with pytest.raises(G.Refuse) as e:
        _login(w, auth, after) if where == "sign-in" else _ask(w, auth, sess, after)
    assert e.value.why == ("link" if where == "sign-in" else "assertion")   # the words of every other failure
    assert _stored(w, sess) == before


def test_a_passkey_that_always_sends_zero_signs_in_every_time(w):
    auth, sess, _ = w.register()
    for _ in range(3):
        _login(w, auth, 0)
        _ask(w, auth, sess, 0)
    assert _stored(w, sess) == 0 and _reports(w) == []


def test_a_count_is_kept_only_from_an_assertion_that_verified(w):
    auth, sess, _ = w.register()
    _login(w, auth, 5)
    with pytest.raises(G.Refuse):
        _login(w, auth, 90, forge=True)
    assert _stored(w, sess) == 5
    _login(w, auth, 6)                                 # 6 is still above what is kept
    assert _stored(w, sess) == 6


def test_a_refused_count_reaches_desk_core_as_the_hash_alone_once_a_day(w):
    auth, sess, _ = w.register()
    _login(w, auth, 5)
    w.gate.push_inbound()
    for _ in range(3):
        with pytest.raises(G.Refuse):
            _login(w, auth, 2)
    assert _reports(w) == [{"type": "cred_count", "cred_sha256": sess["cred"]}]
    w.gate.push_inbound()
    assert w.core.got[-1] == {"type": "cred_count", "cred_sha256": sess["cred"]}
    w.clock.t += G.COUNT_REPORT_S - 1
    with pytest.raises(G.Refuse):
        _login(w, auth, 2)
    assert _reports(w) == []
    w.clock.t += 2
    w.gate.tick()
    with pytest.raises(G.Refuse):
        _login(w, auth, 2)
    assert _reports(w) == [{"type": "cred_count", "cred_sha256": sess["cred"]}]



class _NoDevices:
    """desk-core's store as its count check reads it: no device by that hash, so the check only judges the shape."""
    def one(self, *a):
        return None


def test_what_desk_core_is_told_is_the_shape_its_check_takes(w):
    """The report as it goes over the wire to desk-core is exactly {type: "cred_count", cred_sha256: <64 lowercase
    hex>}, anything else being desk-core's 400 bad_cred_count (PROTOCOL.md §12). Where desk-core's own check is in the
    tree (#140), the very body desk-gate sent goes through it as well."""
    import re
    auth, sess, _ = w.register()
    _login(w, auth, 5)
    with pytest.raises(G.Refuse):
        _login(w, auth, 5)
    w.gate.push_inbound()
    sent = w.core.got[-1]
    assert set(sent) == {"type", "cred_sha256"} and sent["type"] == "cred_count"
    assert isinstance(sent["cred_sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", sent["cred_sha256"])
    try:
        import core_desk
    except ImportError:
        return                                         # desk-core is not on this branch until #140 is in its base
    assert core_desk.Desk._cred_count(type("D", (), {"db": _NoDevices()})(), sent) == {"ok": True}


def test_a_store_from_before_gains_the_count_at_zero(tmp_path):
    path = str(tmp_path / "gate.db")
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE creds (cred_id TEXT PRIMARY KEY, cred TEXT NOT NULL, asker TEXT NOT NULL, "
               "pub TEXT NOT NULL, at REAL NOT NULL)")
    db.execute("INSERT INTO creds VALUES ('cr_one', 'c' , 'as_dana', 'p', 1)")
    db.commit()
    db.close()
    s = G.Store(path)
    assert s.one("SELECT sign_count FROM creds WHERE cred_id='cr_one'") == (0,)
