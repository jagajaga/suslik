# SPDX-License-Identifier: AGPL-3.0-only
"""The circles genesis (frontdesk/genesis.py): the terminal login, suslik-connect's once-only `circles` login for the
app path (and circles-setup's, on an experimental instance), SETUP_ORIGIN from scripts/setup_boot.py and the host-written
CIRCLES_ENROL. Invented keys only."""
from __future__ import annotations

import importlib.util
import json
import os
import threading
import time
import urllib.error
import urllib.request

import pytest

import chains as CH
import genesis as G
import proto as P

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = 1_800_000_000.0


AGREE = {}                       # agree_sha256 -> the key-agreement key a bundle's device has


def agree_pubs(g):
    """What the app posts beside its bundle: each device's key-agreement key."""
    return {a["key"]: AGREE[a["agree_sha256"]] for a in g["approvers"] if a["kind"] == "hardware"}


def bundle_for(comps, secret, ts=None, extra_approver=False):
    """What the app posts: its approver key, the recovery approver, both X-Wing keys, the components it pinned, the
    blob and its hash, the hmac under the enrolment secret."""
    phone, rec = P.new_key(), P.new_key()
    blob = P.dcbor({"v": 1, "salt": P.salt(), "nonce": P.salt(), "ct": P.b64u(os.urandom(48))})
    agree = P.xwing_pub(os.urandom(32))
    AGREE[P.agree_sha256(agree)] = agree
    apps = [{"key": P.key_id(P.pub_of(phone)), "pub": P.pub_of(phone), "kind": "hardware",
             "agree_sha256": P.agree_sha256(agree)},
            {"key": P.key_id(P.pub_of(rec)), "pub": P.pub_of(rec), "kind": "recovery"}]
    if extra_approver:
        r2 = P.new_key()
        apps.append({"key": P.key_id(P.pub_of(r2)), "pub": P.pub_of(r2), "kind": "recovery"})
    g = {"v": 1, "approvers": apps, "audit_pub": P.xwing_pub(os.urandom(32)),
         "recovery_pub": P.xwing_pub(os.urandom(32)), "components": dict(comps), "blob_sha256": P.hx(blob),
         "ts": int(time.time() * 1000) if ts is None else ts, "salt": P.salt(), "hmac": ""}
    g["hmac"] = P.genesis_mac(secret, g)
    return g, P.b64u(blob)


def publish_all(d):
    return G.published(d, make=True)


def test_the_server_says_which_form_of_a_genesis_it_takes(tmp_path):
    """In every state an app can meet, on both paths; the bundle these tests make is of that form."""
    d = str(tmp_path)
    publish_all(d)
    assert CH.GENESIS_FORM == 2
    assert {G.app_get(d, o)["form"] for o in ("linux", "cloud")} == {2}
    g, blob = bundle_for(G.app_get(d, "cloud")["components"], P.unb64u(G.app_get(d, "cloud")["tofu_secret"]))
    assert G.app_post(d, "cloud", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)})["form"] == 2
    assert {G.app_get(d, o)["form"] for o in ("linux", "cloud")} == {2}


# ---------------------------------------------------------------------------------------------- the terminal path

class Terminal:
    """The login on the host, in a thread, with the app's answers fed through suslik-connect's app_post."""

    def __init__(self, d, answer="yes"):
        self.d, self.out, self.answer, self.secret = d, [], answer, os.urandom(16)
        self.rc = None
        self.t = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        self.rc = G.login(self.d, say=self.out.append, ask=lambda q: (self.out.append(q), self.answer)[1],
                          wait_s=30, poll_s=0.01, secret=self.secret)

    def start(self):
        self.t.start()
        for _ in range(500):
            if any("Code:" in line for line in self.out):
                return self
            threading.Event().wait(0.01)
        raise AssertionError("no session")

    def join(self):
        self.t.join(10)
        return self.rc


def test_the_terminal_login_writes_the_anchor_only_after_the_owner_confirms(tmp_path):
    d = str(tmp_path / "circles")
    t = Terminal(d).start()
    st = G.app_get(d, "linux", now=None)
    assert st["state"] == "waiting" and st["path"] == "terminal" and st["tofu_secret"] is None
    comps = st["components"]
    assert set(comps) == set(G.PHASE2)
    # the app pins from the QR (the components hash) or from the typed code (the mac under the secret)
    shown = "".join(t.out)
    assert G.components_hash(comps) == P.dhash(comps)
    assert G.components_mac(t.secret, comps) == st["components_mac"]
    assert P.typed_code(t.secret) in shown.split("Code:")[1].replace(" ", "")
    sym = G.qr_symbol(G.qr_text(t.secret, comps))
    assert len(sym.splitlines()) > 10 and sym in shown
    # the session file has no secret in it
    raw = open(os.path.join(d, "enrol", "session.json")).read()
    assert P.b64u(t.secret) not in raw and P.typed_code(t.secret) not in raw
    g, blob = bundle_for(comps, t.secret)
    got = G.app_post(d, "linux", {"session": st["session"], "bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)})
    assert got["state"] == "received" and got["fingerprint"] == P.fingerprint(P.dcbor(g))
    assert t.join() == 0
    with open(os.path.join(d, "anchor", "genesis.cbor"), "rb") as f:
        assert f.read() == P.dcbor(g)
    assert CH.load_genesis(d)[0] == g
    assert any(P.short_fingerprint(P.fingerprint(P.dcbor(g))) in line for line in t.out)
    done = G.app_get(d, "linux")
    assert done["state"] == "done" and done["fingerprint"] == P.fingerprint(P.dcbor(g))
    assert not os.listdir(os.path.join(d, "enrol-in"))          # the relayed bundle does not stay


def _agree_files(d):
    return sorted(os.listdir(os.path.join(d, "devices"))) if os.path.isdir(os.path.join(d, "devices")) else []


@pytest.mark.parametrize("origin", ["cloud", "linux"])
def test_the_genesis_devices_keys_are_kept_under_the_hashes_it_names(tmp_path, origin):
    """Both paths: the key-agreement key sent beside the bundle is in devices/ once the genesis that names it is in
    anchor/, readable by the installation's user alone; without one key per device, or with another, nothing is
    anchored (PROTOCOL.md §14)."""
    def attempt(d, change):
        publish_all(d)
        t = Terminal(d).start() if origin == "linux" else None
        st = G.app_get(d, origin)
        g, blob = bundle_for(st["components"], t.secret if t else P.unb64u(st["tofu_secret"]))
        body = {"bundle": g, "blob": blob, "agree_pubs": change(agree_pubs(g)), **({"session": st["session"]} if t else {})}
        try:
            G.app_post(d, origin, {k: v for k, v in body.items() if v is not None})
        except G.GenesisError as e:
            assert (e.status, e.code) == (400, "bad_bundle")
        if t:
            assert t.join() == (0 if G.anchored(d) else 1)
        return g
    other, bad = P.xwing_pub(os.urandom(32)), P.b64u(b"\xff" * 1216)
    for i, change in enumerate((lambda a: None, lambda a: {}, lambda a: {k: other for k in a}, lambda a: {k: bad for k in a},
                                lambda a: {**a, "ab" * 16: other}, lambda a: list(a), lambda a: {k: None for k in a})):
        d = str(tmp_path / f"refused{i}")
        attempt(d, change)
        assert not G.anchored(d) and _agree_files(d) == [], i
    d = str(tmp_path / "taken")
    g = attempt(d, lambda a: a)
    (sha,) = [a["agree_sha256"] for a in g["approvers"] if a["kind"] == "hardware"]
    assert G.anchored(d) and _agree_files(d) == [f"{sha}.bin"]
    path = os.path.join(d, "devices", f"{sha}.bin")
    with open(path, "rb") as f:
        assert P.hx(f.read()) == sha
    assert os.stat(path).st_mode & 0o777 == 0o600


def test_a_genesis_names_each_devices_key_agreement_key(tmp_path):
    """Every reader refuses a genesis where a device names none, two name one, or the recovery approver names one."""
    g, _ = bundle_for({}, os.urandom(16))
    phone, rec = g["approvers"]
    CH.check_genesis(g)
    k2 = P.new_key()
    twin = {**phone, "key": P.key_id(P.pub_of(k2)), "pub": P.pub_of(k2)}
    for apps in ([{k: v for k, v in phone.items() if k != "agree_sha256"}, rec], [{**phone, "agree_sha256": ""}, rec],
                 [{**phone, "agree_sha256": phone["agree_sha256"].upper()}, rec], [{**phone, "agree_sha256": None}, rec],
                 [phone, twin, rec], [phone, {**rec, "agree_sha256": "ab" * 32}]):
        with pytest.raises(CH.ChainError):
            CH.check_genesis({**g, "approvers": apps})
    CH.check_genesis({**g, "approvers": [phone, {**twin, "agree_sha256": "cd" * 32}, rec]})


@pytest.mark.parametrize("why", ["no", "other_secret", "other_components", "bad_blob", "two_recovery"])
def test_the_terminal_refuses_and_writes_nothing(tmp_path, why):
    d = str(tmp_path / "circles")
    t = Terminal(d, answer="no" if why == "no" else "yes").start()
    st = G.app_get(d, "linux")
    comps = dict(st["components"])
    secret = os.urandom(16) if why == "other_secret" else t.secret
    if why == "other_components":
        comps["desk-gate"] = P.pub_of(P.new_key())
    g, blob = bundle_for(comps, secret, extra_approver=why == "two_recovery")
    if why == "bad_blob":
        blob = P.b64u(P.dcbor({"v": 1, "salt": "x", "nonce": "y", "ct": "z"}))
    G.app_post(d, "linux", {"session": st["session"], "bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)})
    assert t.join() == 1
    assert not os.path.exists(os.path.join(d, "anchor", "genesis.cbor"))
    assert G.app_get(d, "linux")["state"] == "refused"


def test_the_terminal_path_needs_a_running_login_and_its_session(tmp_path):
    d = str(tmp_path / "circles")
    with pytest.raises(G.GenesisError) as e:
        G.app_post(d, "linux", {"session": "x", "bundle": {}, "blob": ""})
    assert e.value.code == "not_app_path" and e.value.status == 409
    t = Terminal(d).start()
    st = G.app_get(d, "linux")
    with pytest.raises(G.GenesisError) as e:
        G.app_post(d, "linux", {"session": "another", "bundle": {}, "blob": ""})
    assert e.value.code == "no_session"
    g, blob = bundle_for(st["components"], t.secret)
    G.app_post(d, "linux", {"session": st["session"], "bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)})
    assert t.join() == 0


def test_a_second_login_refuses_while_anchored(tmp_path):
    d = str(tmp_path / "circles")
    publish_all(d)
    secret = os.urandom(16)
    g, blob = bundle_for(G.published(d, make=False), secret)
    G.write_anchor(d, P.dcbor(g), P.unb64u(blob), G.agree_rows(d, g, agree_pubs(g)))
    out = []
    assert G.login(d, say=out.append, ask=lambda q: "yes") == 1
    assert "already set up" in out[0]
    with pytest.raises(G.GenesisError) as e:
        G.write_anchor(d, P.dcbor(g), b"another writer's blob", [])
    assert e.value.code == "anchored"
    with open(os.path.join(d, "anchor", "recovery-blob.cbor"), "rb") as f:
        assert f.read() == P.unb64u(blob)                  # the second writer touched nothing
    assert sorted(os.listdir(os.path.join(d, "anchor"))) == ["genesis.cbor", "recovery-blob.cbor"]


def test_reset_approvers_keeps_the_old_anchor_beside_and_asks_first(tmp_path):
    d = str(tmp_path / "circles")
    publish_all(d)
    g, blob = bundle_for(G.published(d, make=False), os.urandom(16))
    G.write_anchor(d, P.dcbor(g), P.unb64u(blob), G.agree_rows(d, g, agree_pubs(g)))
    assert G.login(d, say=lambda s: None, ask=lambda q: "no", reset=True) == 1
    assert G.anchored(d)
    # typed RESET: the old anchor moves aside, a new login starts (and expires here at once)
    assert G.login(d, say=lambda s: None, ask=lambda q: "RESET", reset=True, wait_s=0, poll_s=0.01) == 1
    assert not G.anchored(d)
    assert any(n.startswith("anchor-before-") for n in os.listdir(d))
    assert G.app_get(d, "linux")["state"] == "expired"


def test_after_a_reset_every_reader_takes_the_new_logs_also_one_that_kept_running(tmp_path):
    """The real login twice. Each reader then opens the logs as it does in its run, and desk-core can write the first
    record. One that kept running has the folders themselves mounted, so they must still be the ones in use."""
    import reader as RD
    from frontdesk_kit import Owner
    d, keys = str(tmp_path / "circles"), None
    for c in (*P.CHAINS, "content"):
        os.makedirs(os.path.join(d, "log", c))
    with open(os.path.join(d, "log", "approvers", "old.cbor"), "wb") as f:
        f.write(b"an old record")
    anchor, log = (os.open(os.path.join(d, n), os.O_RDONLY) for n in ("anchor", "log")) if os.path.isdir(
        os.path.join(d, "anchor")) else (None, os.open(os.path.join(d, "log"), os.O_RDONLY))
    for reset in (False, True):
        t = Terminal(d, answer="RESET" if reset else "yes")
        t.t = threading.Thread(target=lambda t=t, reset=reset: setattr(t, "rc", G.login(
            d, say=t.out.append, ask=lambda q: "RESET" if "RESET" in q else "yes", wait_s=30, poll_s=0.01,
            secret=t.secret, reset=reset)), daemon=True)
        t.start()
        st = G.app_get(d, "linux")
        now = int(time.time() * 1000)
        g, blob = bundle_for(st["components"], t.secret, ts=now)
        G.app_post(d, "linux", {"session": st["session"], "bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)})
        assert t.join() == 0, t.out
        if not reset:
            os.unlink(os.path.join(d, "log", "approvers", "old.cbor"))       # stands for records the first genesis had
            anchor = anchor or os.open(os.path.join(d, "anchor"), os.O_RDONLY)
            for r in ("desk-export", "draft-check", "day-signer"):
                RD.open_logs(d, r, now + 1)
            with open(os.path.join(d, "log", "approvers", "old.cbor"), "wb") as f:
                f.write(b"an old record")
    assert sorted(os.listdir(anchor)) == ["genesis.cbor", "recovery-blob.cbor"]          # through the old handle
    assert set(os.listdir(log)) >= {*P.CHAINS, "content", "names"} and not os.listdir(os.path.join(d, "log", "approvers"))
    (kept,) = [n for n in os.listdir(d) if n.startswith("log-before-")]
    assert os.listdir(os.path.join(d, kept, "approvers")) == ["old.cbor"]
    new = CH.verify(d)
    assert new.genesis == g
    for r in ("desk-gate", "desk-export", "draft-check", "day-signer"):
        assert set(CH.check_marks(d, r, new, now_ms=now + 1).values()) == {"ok"}, r
    os.close(anchor)
    os.close(log)


# ---------------------------------------------------------------------------------------------- the app path

def test_the_app_path_hands_out_a_secret_and_writes_the_anchor_once(tmp_path):
    d = str(tmp_path / "circles")
    assert G.app_get(d, "cloud")["state"] == "none"          # nothing published yet
    publish_all(d)
    st = G.app_get(d, "cloud", now=NOW)
    assert st["state"] == "waiting" and st["path"] == "app" and st["components_mac"] is None
    assert st["text"] == G._words()["text.genesis.app"] and st["words"]
    secret = P.unb64u(st["tofu_secret"])
    assert len(secret) == 16
    assert G.app_get(d, "cloud", now=NOW + 1)["tofu_secret"] == st["tofu_secret"]      # the same attempt
    assert G.app_get(d, "cloud", now=NOW + G.SESSION_TTL_S + 1)["tofu_secret"] != st["tofu_secret"]
    st = G.app_get(d, "cloud", now=NOW + G.SESSION_TTL_S + 2)
    # a bundle under any other secret is refused
    g, blob = bundle_for(st["components"], os.urandom(16))
    with pytest.raises(G.GenesisError) as e:
        G.app_post(d, "cloud", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}, now=NOW + G.SESSION_TTL_S + 3)
    assert e.value.code == "bad_bundle" and not G.anchored(d)
    g, blob = bundle_for(st["components"], P.unb64u(st["tofu_secret"]), ts=int((NOW + G.SESSION_TTL_S) * 1000))
    done = G.app_post(d, "cloud", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}, now=NOW + G.SESSION_TTL_S + 3)
    assert done["state"] == "done" and done["tofu_secret"] is None
    assert done["fingerprint"] == P.fingerprint(P.dcbor(g))
    # once only: no second genesis, no secret handed out again
    g2, blob2 = bundle_for(st["components"], P.unb64u(st["tofu_secret"]))
    with pytest.raises(G.GenesisError) as e:
        G.app_post(d, "cloud", {"bundle": g2, "blob": blob2, "agree_pubs": agree_pubs(g2)})
    assert e.value.code == "anchored" and e.value.status == 409
    assert G.app_get(d, "cloud")["tofu_secret"] is None
    with open(os.path.join(d, "anchor", "genesis.cbor"), "rb") as f:
        assert f.read() == P.dcbor(g)


def test_the_app_path_is_refused_on_a_linux_server(tmp_path):
    d = str(tmp_path / "circles")
    publish_all(d)
    st = G.app_get(d, "linux")
    assert st["path"] == "terminal" and st["tofu_secret"] is None and st["state"] == "none"
    g, blob = bundle_for(st.get("components") or G.published(d, make=False), os.urandom(16))
    with pytest.raises(G.GenesisError) as e:
        G.app_post(d, "linux", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)})
    assert e.value.code == "not_app_path" and not G.anchored(d)


@pytest.mark.parametrize("origin", ["cloud", "mac", "linux"])
def test_circles_enrol_terminal_closes_the_app_path_on_every_server(tmp_path, origin):
    """`--reset-approvers` writes CIRCLES_ENROL=terminal (scripts/installer.py close_app_path): a lost phone may still be
    signed in, so not even a cloud or Mac server hands out a secret or takes a bundle until the owner opens it again."""
    d = str(tmp_path / "circles")
    publish_all(d)
    st = G.app_get(d, origin, enrol="terminal")
    assert (st["state"], st["path"], st["tofu_secret"]) == ("none", "terminal", None)
    g, blob = bundle_for(G.published(d, make=False), os.urandom(16))
    with pytest.raises(G.GenesisError) as e:
        G.app_post(d, origin, {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}, enrol="terminal")
    assert (e.value.status, e.value.code) == (409, "not_app_path") and not G.anchored(d)
    assert G.app_path(origin, "") is (origin != "linux") and G.app_path(origin, "app") is True


# ---------------------------------------------------------------------------------------------- one tap, self-hosted

def _app_enrol(d, origin="linux", enrol="app", now=None):
    st = G.app_get(d, origin, now=now, enrol=enrol)
    assert (st["state"], st["path"]) == ("waiting", "app"), st
    return st, P.unb64u(st["tofu_secret"])


@pytest.mark.parametrize("enrol", ["", "terminal", "APP", "app ", "yes", "cloud", "mac"])
def test_a_self_hosted_server_refuses_the_app_path_without_the_setting(tmp_path, enrol):
    """Only CIRCLES_ENROL=app, exactly, opens it: with anything else a linux server hands out no secret and takes no
    bundle, whatever the bundle is under."""
    d = str(tmp_path / "circles")
    publish_all(d)
    st = G.app_get(d, "linux", enrol=enrol)
    assert (st["state"], st["path"], st["tofu_secret"]) == ("none", "terminal", None)
    assert not os.path.exists(os.path.join(d, "enrol-app", "tofu.json"))
    g, blob = bundle_for(G.published(d, make=False), os.urandom(16))
    with pytest.raises(G.GenesisError) as e:
        G.app_post(d, "linux", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}, enrol=enrol)
    assert (e.value.status, e.value.code) == (409, "not_app_path")
    assert not G.anchored(d) and not os.path.exists(os.path.join(d, "devices"))
    assert G.app_path("linux", enrol) is False and G.app_path("linux", "app") is True


def test_with_the_setting_a_self_hosted_server_takes_one_tap_and_the_anchor_once(tmp_path):
    d = str(tmp_path / "circles")
    publish_all(d)
    st, secret = _app_enrol(d)
    assert st["components"] == G.published(d, make=False) and st["components_mac"] is None and st["session"] is None
    assert st["text"] == G._words()["text.genesis.app"] and "terminal" not in st["text"]
    g, blob = bundle_for(st["components"], secret)
    done = G.app_post(d, "linux", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}, enrol="app")
    fp = P.fingerprint(P.dcbor(g))
    assert (done["state"], done["path"], done["tofu_secret"]) == ("done", "app", None)
    assert (done["fingerprint"], done["short_fingerprint"]) == (fp, P.short_fingerprint(fp))
    assert not os.path.exists(os.path.join(d, "enrol-app", "tofu.json"))
    with open(os.path.join(d, "anchor", "genesis.cbor"), "rb") as f:
        assert f.read() == P.dcbor(g)
    with open(os.path.join(d, "anchor", "recovery-blob.cbor"), "rb") as f:
        assert f.read() == P.unb64u(blob)
    # a second POST, the same bundle or another one under the same secret: 409, and nothing in anchor/ changes
    g2, blob2 = bundle_for(st["components"], secret)
    for body in ({"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}, {"bundle": g2, "blob": blob2, "agree_pubs": agree_pubs(g2)}):
        with pytest.raises(G.GenesisError) as e:
            G.app_post(d, "linux", body, enrol="app")
        assert (e.value.status, e.value.code) == (409, "anchored")
    with open(os.path.join(d, "anchor", "genesis.cbor"), "rb") as f:
        assert f.read() == P.dcbor(g)
    with open(os.path.join(d, "anchor", "recovery-blob.cbor"), "rb") as f:
        assert f.read() == P.unb64u(blob)
    again = G.app_get(d, "linux", enrol="app")
    assert (again["state"], again["tofu_secret"], again["fingerprint"]) == ("done", None, fp)
    # a secret left beside a set-up (as a request that lost the race to the anchor used to leave one) is never handed out
    CH.write_atomic(os.path.join(d, "enrol-app", "tofu.json"),
                    json.dumps({"secret": P.b64u(os.urandom(16)), "expires_at": int(time.time()) + 600}).encode())
    again = G.app_get(d, "linux", enrol="app")
    assert (again["state"], again["tofu_secret"], again["fingerprint"]) == ("done", None, fp)
    # the terminal refuses too: no second genesis from either side
    out = []
    assert G.login(d, say=out.append, ask=lambda q: "yes") == 1 and "already set up" in out[0]


def test_whoever_sets_it_up_first_the_others_hear_that_number_and_not_their_own(tmp_path):
    """Trust on first use: someone with the gateway who enrols before the owner gets the anchor. The owner's app then
    hears, on its GET and on its own POST, the fingerprint of the genesis that is there, never one of its own bundle,
    and refuses it (the app's own-fingerprint check, which needs the server's number to be that one)."""
    d = str(tmp_path / "circles")
    publish_all(d)
    st, secret = _app_enrol(d)
    first, first_blob = bundle_for(st["components"], secret)
    mine, my_blob = bundle_for(st["components"], secret)
    G.app_post(d, "linux", {"bundle": first, "blob": first_blob, "agree_pubs": agree_pubs(first)}, enrol="app")
    theirs, own = P.fingerprint(P.dcbor(first)), P.fingerprint(P.dcbor(mine))
    assert theirs != own
    seen = G.app_get(d, "linux", enrol="app")
    assert (seen["state"], seen["fingerprint"], seen["short_fingerprint"]) == ("done", theirs, P.short_fingerprint(theirs))
    with pytest.raises(G.GenesisError) as e:
        G.app_post(d, "linux", {"bundle": mine, "blob": my_blob, "agree_pubs": agree_pubs(mine)}, enrol="app")
    assert (e.value.status, e.value.code) == (409, "anchored")
    assert e.value.extra == {"fingerprint": theirs, "short_fingerprint": P.short_fingerprint(theirs)}
    # also when the two POSTs meet: the slower one's write is refused with the faster one's number
    d2 = str(tmp_path / "race")
    publish_all(d2)
    st2, secret2 = _app_enrol(d2)
    a, a_blob = bundle_for(st2["components"], secret2)
    b, b_blob = bundle_for(st2["components"], secret2)
    real = G.write_anchor

    def first_in(dd, genesis, blob, agree):
        real(dd, P.dcbor(a), P.unb64u(a_blob), G.agree_rows(dd, a, agree_pubs(a)))     # lands between check and write
        return real(dd, genesis, blob, agree)
    G.write_anchor = first_in
    try:
        with pytest.raises(G.GenesisError) as e:
            G.app_post(d2, "linux", {"bundle": b, "blob": b_blob, "agree_pubs": agree_pubs(b)}, enrol="app")
    finally:
        G.write_anchor = real
    fa = P.fingerprint(P.dcbor(a))
    assert (e.value.code, e.value.extra["fingerprint"]) == ("anchored", fa)
    with open(os.path.join(d2, "anchor", "recovery-blob.cbor"), "rb") as f:
        assert f.read() == P.unb64u(a_blob)
    # and when the faster one lands after the slower one's first look but before it reads the state
    d3 = str(tmp_path / "race-state")
    publish_all(d3)
    st3, secret3 = _app_enrol(d3)
    a, a_blob = bundle_for(st3["components"], secret3)
    b, b_blob = bundle_for(st3["components"], secret3)
    real_state = G._state

    def state_after(dd, *args, **kw):
        real(dd, P.dcbor(a), P.unb64u(a_blob), G.agree_rows(dd, a, agree_pubs(a)))
        return real_state(dd, *args, **kw)
    G._state = state_after
    try:
        with pytest.raises(G.GenesisError) as e:
            G.app_post(d3, "linux", {"bundle": b, "blob": b_blob, "agree_pubs": agree_pubs(b)}, enrol="app")
    finally:
        G._state = real_state
    fa = P.fingerprint(P.dcbor(a))
    assert (e.value.status, e.value.code, e.value.extra.get("fingerprint")) == (409, "anchored", fa)


@pytest.mark.parametrize("slower", ["post", "get"])
def test_no_first_use_secret_outlives_the_set_up_when_two_requests_meet(tmp_path, monkeypatch, slower):
    """enrol-app/tofu.json is the first-use secret every app bundle is checked under. The faster phone's POST writes
    anchor/ and removes it in the moment between the slower request's look at anchor/ and its read of the secret (the
    flaky test_front_desk_setup one-tap test): the slower one, POST or GET, finding no secret, must not leave a fresh one
    behind it. circles-enrol ends once set up, so nothing would ever remove it; and its answer hands out no secret."""
    d = str(tmp_path / "circles")
    publish_all(d)
    st, secret = _app_enrol(d)
    a, a_blob = bundle_for(st["components"], secret)
    b, b_blob = bundle_for(st["components"], secret)
    real, fired = G.published, []

    def faster_meanwhile(dd, make):                       # _state reads the keys after its look at anchor/
        if not fired:
            fired.append(None)                            # the faster POST's own _state reads them as they are
            fired[0] = G.app_post(dd, "linux", {"bundle": a, "blob": a_blob, "agree_pubs": agree_pubs(a)},
                                  enrol="app")
        return real(dd, make)
    monkeypatch.setattr(G, "published", faster_meanwhile)
    fa = P.fingerprint(P.dcbor(a))
    if slower == "post":
        with pytest.raises(G.GenesisError) as e:
            G.app_post(d, "linux", {"bundle": b, "blob": b_blob, "agree_pubs": agree_pubs(b)}, enrol="app")
        assert (e.value.status, e.value.code, e.value.extra["fingerprint"]) == (409, "anchored", fa)
    else:
        got = G.app_get(d, "linux", enrol="app")
        assert (got["state"], got["tofu_secret"], got["fingerprint"]) == ("done", None, fa)
    assert fired and fired[0]["fingerprint"] == fa
    assert not os.path.exists(os.path.join(d, "enrol-app", "tofu.json"))


def test_a_terminal_set_up_leaves_no_first_use_secret_an_earlier_look_made(tmp_path):
    """The app looked first (a secret was made), then the owner set it up in the terminal: the secret goes too."""
    d = str(tmp_path / "circles")
    publish_all(d)
    _app_enrol(d)
    assert os.path.exists(os.path.join(d, "enrol-app", "tofu.json"))
    t = Terminal(d).start()
    st = G.app_get(d, "linux", enrol="app")
    g, blob = bundle_for(st["components"], t.secret)
    G.app_post(d, "linux", {"session": st["session"], "bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)},
               enrol="app")
    assert t.join() == 0 and G.anchored(d)
    assert not os.path.exists(os.path.join(d, "enrol-app", "tofu.json"))


def test_a_login_in_the_terminal_is_answered_before_the_app_path(tmp_path):
    """The terminal path stays, for a reset too: while `./install module login circles` waits, the app meets its
    session (scan, compare), not a first-use secret; once it has ended unanswered, the app path is open again."""
    d = str(tmp_path / "circles")
    t = Terminal(d).start()
    st = G.app_get(d, "linux", enrol="app")
    assert (st["state"], st["path"], st["tofu_secret"]) == ("waiting", "terminal", None) and st["session"]
    g, blob = bundle_for(st["components"], os.urandom(16))
    with pytest.raises(G.GenesisError) as e:                  # a first-use bundle with no session: not now
        G.app_post(d, "linux", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}, enrol="app")
    assert e.value.code == "no_session" and not G.anchored(d)
    g, blob = bundle_for(st["components"], t.secret)
    got = G.app_post(d, "linux", {"session": st["session"], "bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)},
                     enrol="app")
    assert got["state"] == "received" and got["path"] == "terminal"
    assert t.join() == 0 and G.anchored(d)
    # a login that ended (expired, refused) or one killed long ago hands the app path back
    d = str(tmp_path / "again")
    publish_all(d)
    for session, now, app in ((None, NOW, True), ({"state": "waiting", "expires_at": NOW + 5}, NOW, False),
                              ({"state": "waiting", "expires_at": NOW - 1}, NOW, True),
                              ({"state": "received", "expires_at": NOW - 60}, NOW, False),
                              ({"state": "confirmed", "expires_at": NOW - G.WRITE_AGE_MS / 1000 - 1}, NOW, True),
                              ({"state": "expired", "expires_at": NOW + 5}, NOW, True),
                              ({"state": "refused", "expires_at": NOW + 5}, NOW, True),
                              ({"state": "waiting"}, NOW, True), ("not json", NOW, True)):
        p = os.path.join(d, "enrol", "session.json")
        if session is None:
            if os.path.exists(p):
                os.unlink(p)
        else:
            CH.write_atomic(p, (json.dumps({"id": "s1", **session}) if isinstance(session, dict) else session).encode())
        assert G.app_get(d, "linux", now=now, enrol="app")["path"] == ("app" if app else "terminal"), session


def test_status_on_the_host_shows_the_set_up_number_the_app_shows(tmp_path):
    d = str(tmp_path / "circles")
    publish_all(d)
    for origin, enrol, words in (("linux", "", "Run ./install module login circles"), ("linux", "app", "Turn it on in the app"),
                                 ("cloud", "", "Turn it on in the app")):
        out = []
        assert G.status(d, origin, enrol, say=out.append) == 3 and words in out[0], (origin, enrol)
    st, secret = _app_enrol(d)
    g, blob = bundle_for(st["components"], secret)
    G.app_post(d, "linux", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}, enrol="app")
    out = []
    assert G.status(d, "linux", "app", say=out.append) == 0
    fp = P.fingerprint(P.dcbor(g))
    assert f"Set-up number: {P.short_fingerprint(fp)}\n" in out[0] and fp in out[0]
    assert P.short_fingerprint(fp) == G.app_get(d, "linux", enrol="app")["short_fingerprint"]
    os.unlink(os.path.join(d, "anchor", "recovery-blob.cbor"))
    out = []
    assert G.status(d, "linux", "app", say=out.append) == 1 and "--reset-approvers" in out[1]


def test_circles_setup_serves_the_app_path_only_with_the_setting(tmp_path):
    """An experimental instance's two services, one code: the routes, with the setting as each service is given it."""
    import circles_setup as S
    d = str(tmp_path / "circles")
    publish_all(d)

    def call(router, method, body=None):
        h, _, _ = router.match(method, S.PATH)
        try:
            return h({"body": body})
        except Exception as e:                                       # fdhttp.HttpError
            return e.status, e.code
    assert call(S.router(d, ""), "GET")[1]["path"] == "terminal"
    g, blob = bundle_for(G.published(d, make=False), os.urandom(16))
    assert call(S.router(d, ""), "POST", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}) == (409, "not_app_path")
    code, st = call(S.router(d, "app"), "GET")
    assert (code, st["path"], st["state"]) == (200, "app", "waiting")
    g, blob = bundle_for(st["components"], P.unb64u(st["tofu_secret"]))
    code, done = call(S.router(d, "app"), "POST", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)})
    assert (code, done["state"]) == (200, "done") and G.anchored(d)
    assert call(S.router(d, "app"), "POST", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}) == (409, "anchored")


def _setup_main(tmp_path, monkeypatch, name, *, app, enrol, anchored, **kw):
    """circles_setup.main in a thread, on its own copy of the circles directory, its address one this test already holds
    (a service that binds it fails, and the failure is kept), or a free one."""
    import socket
    import circles_setup as S
    e = tmp_path / name
    (e / "keys" / "suslik-gateway-circles-setup").mkdir(parents=True)
    (e / "keys" / "suslik-gateway-circles-setup" / "bearer").write_text("x" * 43)
    if anchored:
        (e / "anchor").mkdir()
        (e / "anchor" / "genesis.cbor").write_bytes(b"a genesis")
    held = socket.socket()
    held.bind(("127.0.0.1", 0))
    held.listen()
    monkeypatch.setenv("CIRCLES_DIR", str(e))
    monkeypatch.setenv("CIRCLES_ENROL", enrol)
    monkeypatch.setenv("SETUP_LISTEN", f"127.0.0.1:{held.getsockname()[1] if kw.pop('held', False) else 0}")
    failed = []

    def run():
        try:
            S.main(app=app, look_s=0.05, **kw)
        except BaseException as x:                                   # noqa: BLE001 (kept for the test to see)
            failed.append(x)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, e, failed, held


def test_circles_enrol_serves_nothing_where_it_is_set_up_or_without_the_setting(tmp_path, monkeypatch):
    """Started anyway (a stale front-desk start, `./install set CIRCLES_ENROL=terminal` recreating it), it ends at once
    and never takes the address."""
    for name, enrol, anchored in (("set-up", "app", True), ("terminal", "terminal", False), ("unset", "", False)):
        t, _, failed, held = _setup_main(tmp_path, monkeypatch, name, app=True, enrol=enrol, anchored=anchored, held=True)
        t.join(5)
        held.close()
        assert not t.is_alive() and failed == [], (name, failed)


def test_circles_enrol_lives_until_circles_is_set_up_and_circles_setup_its_login_s_life(tmp_path, monkeypatch):
    # (a shutdown itself takes up to half a second: each one stays well past that)
    t, e, failed, held = _setup_main(tmp_path, monkeypatch, "app", app=True, enrol="app", anchored=False, life_s=0.2)
    time.sleep(1.5)
    assert t.is_alive() and not failed                                  # not set up: it stays, whatever life_s says
    (e / "anchor").mkdir()
    (e / "anchor" / "genesis.cbor").write_bytes(b"a genesis")
    t.join(5)
    assert not t.is_alive() and not failed
    held.close()
    # circles-setup, for a login (a reset, also with the setting and set up): the login's life, the setting not read
    at = time.monotonic()
    t, e, failed, held = _setup_main(tmp_path, monkeypatch, "terminal", app=False, enrol="app", anchored=True, life_s=3)
    time.sleep(1.2)
    assert t.is_alive() and not failed
    t.join(10)
    assert not t.is_alive() and not failed and 3 <= time.monotonic() - at < 8
    held.close()


def test_a_reset_leaves_the_app_path_no_moment_between_the_two_genesis(tmp_path, monkeypatch):
    """--reset-approvers where the app path is open: the login's session is written before the old genesis goes, so an
    app that looks in between meets the terminal path, gets no first-use secret, and its bundle is refused."""
    d = str(tmp_path / "circles")
    publish_all(d)
    st, secret = _app_enrol(d)
    g, blob = bundle_for(st["components"], secret)
    G.app_post(d, "linux", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}, enrol="app")
    seen, real = [], G.start_over

    def with_an_app_in_the_gap(dd):
        stamp = real(dd)
        st = G.app_get(dd, "linux", enrol="app")
        seen.append((st["state"], st["path"], st["tofu_secret"]))
        g2, blob2 = bundle_for(G.published(dd, make=False), P.unb64u(st["tofu_secret"]) if st["tofu_secret"] else os.urandom(16))
        try:
            G.app_post(dd, "linux", {"bundle": g2, "blob": blob2, "agree_pubs": agree_pubs(g2)}, enrol="app")
            seen.append("taken")
        except G.GenesisError as e:
            seen.append(e.code)
        return stamp
    monkeypatch.setattr(G, "start_over", with_an_app_in_the_gap)
    assert G.login(d, say=lambda s: None, ask=lambda q: "RESET", reset=True, wait_s=2, poll_s=0.01) == 1
    assert seen == [("waiting", "terminal", None), "no_session"] and not G.anchored(d)


def test_a_login_says_when_another_genesis_was_written_while_it_waited(tmp_path):
    d = str(tmp_path / "circles")
    t = Terminal(d).start()
    g, blob = bundle_for(G.published(d, make=False), os.urandom(16))
    G.write_anchor(d, P.dcbor(g), P.unb64u(blob), G.agree_rows(d, g, agree_pubs(g)))
    assert t.join() == 1
    said = "\n".join(t.out)
    assert "set up meanwhile by another genesis" in said and P.short_fingerprint(P.fingerprint(P.dcbor(g))) in said
    assert "expired" not in said and G.app_get(d, "linux")["state"] == "done"


@pytest.mark.parametrize("env, words", [({}, "Run ./install module login circles"),
                                        ({"CIRCLES_ENROL": "app"}, "Turn it on in the app"),
                                        ({"SETUP_ORIGIN": "cloud"}, "Turn it on in the app"),
                                        ({"CIRCLES_ENROL": "terminal"}, "Run ./install module login circles")])
def test_genesis_status_reads_how_the_server_is_set_up_from_its_environment(tmp_path, monkeypatch, capsys, env, words):
    """What `./install module status circles` hands it with -e (tests/test_installer.py) is what it goes by."""
    d = tmp_path / "circles"
    publish_all(str(d))
    for k in ("SETUP_ORIGIN", "CIRCLES_ENROL"):
        monkeypatch.delenv(k, raising=False)
    for k, v in {"CIRCLES_DIR": str(d), **env}.items():
        monkeypatch.setenv(k, v)
    assert G.main(["status"]) == 3
    assert words in capsys.readouterr().out


# ---------------------------------------------------------------------------------------------- suslik-connect

def _connector():
    spec = importlib.util.spec_from_file_location("connector_for_genesis", os.path.join(ROOT, "scripts", "connector.py"))
    C = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(C)
    return C


@pytest.mark.parametrize("origin, enrol", [("cloud", None), ("mac", None), ("linux", None), (None, None), ("linux", "app"),
                                           (None, "app"), ("linux", "terminal"), ("linux", "")])
def test_the_connector_circles_login_route(tmp_path, origin, enrol):
    C = _connector()
    data = tmp_path / "data"
    settings = {"DATA_DIR": str(data), **({"SETUP_ORIGIN": origin} if origin else {}),
                **({"CIRCLES_ENROL": enrol} if enrol is not None else {})}

    class Host(C.Host):
        def settings(self):
            return dict(settings)

    conn = C.Connector(Host(ROOT), state_dir=str(tmp_path / "st"), log=lambda *a: None)
    srv = C.ThreadingHTTPServer(("127.0.0.1", 0), C.make_handler(conn, lambda: "t0ken"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(method, body=None):
        req = urllib.request.Request(base + "/v1/logins/circles", method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"authorization": "Bearer t0ken", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    try:
        d = str(data / "circles")
        publish_all(d)
        status, st = call("GET")
        assert status == 200
        if origin in ("cloud", "mac") or enrol == "app":
            assert st["state"] == "waiting" and st["tofu_secret"] and st["path"] == "app"
            g, blob = bundle_for(st["components"], P.unb64u(st["tofu_secret"]))
            status, done = call("POST", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)})
            assert status == 200 and done["state"] == "done" and G.anchored(d)
            fp = P.fingerprint(P.dcbor(g))
            assert done["fingerprint"] == fp
            assert call("POST", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}) == (
                409, {"error": "circles is already set up on this server", "code": "anchored", "fingerprint": fp,
                      "short_fingerprint": P.short_fingerprint(fp)})
        else:
            assert st["state"] == "none" and st["tofu_secret"] is None and st["path"] == "terminal"
            g, blob = bundle_for(G.published(d, make=False), os.urandom(16))
            status, err = call("POST", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)})
            assert status == 409 and err["code"] == "not_app_path" and not G.anchored(d)
        # no reset and no delete through the connector
        assert call("DELETE")[0] == 404 if origin else True
    finally:
        srv.shutdown()


# ---------------------------------------------------------------------------------------------- SETUP_ORIGIN

def test_setup_origin_comes_from_the_machine_never_from_the_answers():
    spec = importlib.util.spec_from_file_location("setup_boot_for_genesis", os.path.join(ROOT, "scripts", "setup_boot.py"))
    B = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(B)
    assert B.setup_origin(True, "Linux") == "cloud"
    assert B.setup_origin(True, "Darwin") == "cloud"
    assert B.setup_origin(False, "Darwin") == "mac"
    assert B.setup_origin(False, "Linux") == "linux"
    src = open(os.path.join(ROOT, "scripts", "setup_boot.py"), encoding="utf-8").read()
    assert 'merged["SETUP_ORIGIN"] = setup_origin(self.cloud_server)' in src
    # nor CIRCLES_ENROL: the page cannot open the app path on a server of the owner's
    given = {"CIRCLES_ENROL": "app", "SETUP_ORIGIN": "cloud", "OWNER_NAME": "Alex Example"}
    merged = B.merge_answers(given, "suslik.example.org", "https://setup.example.org")
    assert "CIRCLES_ENROL" not in merged and merged["OWNER_NAME"] == "Alex Example"
