# SPDX-License-Identifier: AGPL-3.0-only
"""The circles genesis (frontdesk/genesis.py): the terminal login, suslik-connect's once-only `circles` login for the
app path, and SETUP_ORIGIN from scripts/setup_boot.py. Invented keys only."""
from __future__ import annotations

import importlib.util
import json
import os
import re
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


def test_reset_approvers_says_everything_the_chains_held_is_gone(tmp_path):
    """Nothing reads the old chains back, so the prompt names what they hold before he types RESET."""
    d = str(tmp_path / "circles")
    publish_all(d)
    g, blob = bundle_for(G.published(d, make=False), os.urandom(16))
    G.write_anchor(d, P.dcbor(g), P.unb64u(blob), G.agree_rows(d, g, agree_pubs(g)))
    CH.write_atomic(CH.record_path(d, "release", 1), b"a signed record")
    asked = []
    G.login(d, say=lambda s: None, ask=lambda q: (asked.append(q), "RESET")[1], reset=True, wait_s=0, poll_s=0.01)
    assert asked == [G.RESET + "\nType RESET to go on: "]
    for what in ("approving device", "recovery code", "invite", "what each may get", "names of circles, contours and people",
                 "limits", "wording", "automatic answers", "quoting", "calendars", "trips", "home hours"):
        assert what in " ".join(G.RESET.split()), what
    assert not any(names for _, _, names in os.walk(os.path.join(d, "log")))


def test_a_lost_code_gets_only_advice_that_works(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CIRCLES_DIR", str(tmp_path / "circles"))
    monkeypatch.setattr(G, "login", lambda *a, **kw: pytest.fail("a login started"))
    assert G.main(["login", "--new-recovery-code"]) == 2
    assert capsys.readouterr().out == G.LOST_CODE + "\n"
    assert not os.path.exists(tmp_path / "circles")             # it changes nothing


def _core_words():
    with open(os.path.join(os.path.dirname(os.path.abspath(G.__file__)), "core_words.json"), encoding="utf-8") as f:
        return json.load(f)["en"].values()


def _flags(text):
    return set(re.findall(r"--[a-z][a-z-]+", text))


def test_the_help_names_no_command_or_screen_that_does_not_exist():
    """Each command is one ./install takes and does what the text says; each screen goes by the name the apps'
    words give it."""
    said = []
    G.login("/nowhere", say=said.append, ask=lambda q: "no", reset=True)
    texts = [G.LOST_CODE, G.RESET, *said]
    for t in texts:
        assert _flags(t) <= {"--reset-approvers"}, t             # --new-recovery-code makes no code
        for screen in re.findall(r"Settings ▸ ([^)\n]+)", t):
            assert set(screen.split(" ▸ ")) <= set(_core_words()), screen
        for command in re.findall(r"\./install [^\n]+", t):
            assert command == "./install module login circles --reset-approvers", command
    assert len(re.findall("Settings ▸ ", G.LOST_CODE)) == 2 and "./install " in G.LOST_CODE


def test_the_docs_promise_no_new_recovery_code():
    for doc in ("suslik/docs/API.md", "frontdesk/PROTOCOL.md", "docs/modules/circles.md"):
        with open(os.path.join(ROOT, doc), encoding="utf-8") as f:
            text = " ".join(f.read().split())
        for m in re.finditer("--new-recovery-code", text):
            assert "only prints" in text[m.start():m.start() + 60], (doc, text[m.start() - 80:m.end() + 80])


def test_both_apps_say_what_losing_the_code_means():
    with open(os.path.join(os.path.dirname(os.path.abspath(G.__file__)), "vectors", "words.json"), encoding="utf-8") as f:
        langs = json.load(f)["langs"]
    assert "starts from scratch" in langs["en"]["genesis.keepCode"] and "с нуля" in langs["ru"]["genesis.keepCode"]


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


# ---------------------------------------------------------------------------------------------- suslik-connect

def _connector():
    spec = importlib.util.spec_from_file_location("connector_for_genesis", os.path.join(ROOT, "scripts", "connector.py"))
    C = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(C)
    return C


@pytest.mark.parametrize("origin", ["cloud", "mac", "linux", None])
def test_the_connector_circles_login_route(tmp_path, origin):
    C = _connector()
    data = tmp_path / "data"
    settings = {"DATA_DIR": str(data), **({"SETUP_ORIGIN": origin} if origin else {})}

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
        if origin in ("cloud", "mac"):
            assert st["state"] == "waiting" and st["tofu_secret"]
            g, blob = bundle_for(st["components"], P.unb64u(st["tofu_secret"]))
            status, done = call("POST", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)})
            assert status == 200 and done["state"] == "done" and G.anchored(d)
            assert call("POST", {"bundle": g, "blob": blob, "agree_pubs": agree_pubs(g)}) == (
                409, {"error": "circles is already set up on this server", "code": "anchored"})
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
