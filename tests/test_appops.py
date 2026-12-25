# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's phone (selfadmin/appops.py): secrets, card, limits and approvals from the app.

The invariants:
  * a change is made only when signed by a phone key enrolled with the owner's code; the
    gateway, or anything that can reach it, cannot make one by writing a request file;
  * a signed request is used once and only while fresh, and covers every byte of what it asks;
  * turning payments off and denying a request need no signature;
  * no card number, CVC or secret value is in any result, audit line, view or log.
"""
import base64
import json
import os
import secrets as pysecrets
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import subprocess  # noqa: E402
import tempfile  # noqa: E402

from test_selfadmin import code_at, env, everything_written, send  # noqa: E402,F401
from test_payments import CVC, NUMBER, pay  # noqa: E402,F401
from selfadmin import appops, approval, payments, store  # noqa: E402

OTHER = "5555555555554444"
SECRET_VALUE = "sk-test-SUPERSECRETVALUE-1234"


class Key:
    """A P-256 key made and used with openssl (the keystore's, behind the fingerprint, on a phone)."""

    def __init__(self):
        self.dir = tempfile.mkdtemp()
        subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", "k.pem"], cwd=self.dir, check=True)
        der = subprocess.run(["openssl", "pkey", "-in", "k.pem", "-pubout", "-outform", "DER"], cwd=self.dir, check=True,
                             capture_output=True).stdout
        self.pub = base64.b64encode(der).decode()

    def sign(self, data: bytes) -> bytes:
        with open(os.path.join(self.dir, "p.bin"), "wb") as f:
            f.write(data)
        return subprocess.run(["openssl", "dgst", "-sha256", "-sign", "k.pem", "p.bin"], cwd=self.dir, check=True,
                              capture_output=True).stdout


class Phone:
    """The app."""

    def __init__(self, o):
        self.o, self.key = o, Key()
        self.pub = self.key.pub

    def request(self, op, args=None, signed=True, ts=None, nonce=None, tamper=None, key=None):
        rid = pysecrets.token_hex(10)
        payload = json.dumps({"id": rid, "op": op, "args": args or {}, "ts": ts if ts is not None else int(self.o.now() * 1000),
                              "nonce": nonce or pysecrets.token_urlsafe(18)})
        sig = base64.b64encode((key or self.key).sign(payload.encode())).decode()
        if tamper:
            payload = tamper(payload)
        req = {"payload": payload, "key": self.pub, "device": 7}
        if signed:
            req["sig"] = sig
        return rid, req

    def send(self, op, args=None, **kw):
        rid, req = self.request(op, args, **kw)
        return deliver(self.o, rid, req)

    def enroll(self, code=None):
        return self.send("device.enroll", {"name": "Pixel 9", "code": code_at(self.o.clock[0]) if code is None else code})


def deliver(o, rid, req):
    """What the gateway does: leave the request as a file, then read the result."""
    with open(os.path.join(appops.secure_dir(), "requests", f"{rid}.json"), "w") as f:
        json.dump(req, f)
    o.process()
    o.clock[0] += 31
    with open(os.path.join(appops.secure_dir(), "results", f"{rid}.json")) as f:
        return json.load(f)


@pytest.fixture
def app(pay, tmp_path, monkeypatch):
    (tmp_path / "gw").mkdir()
    monkeypatch.setenv("SUSLIK_SECURE_DIR", str(tmp_path / "gw" / "secure"))
    store.settings.reload()
    panel = tmp_path / "panel"
    (panel / "schema.json").write_text(json.dumps({"ANTHROPIC_API_KEY": {"description": "agent key", "required": True},
                                                   "OPENAI_API_KEY": {"description": "optional", "required": False}}))
    (panel / "status.json").write_text(json.dumps({"ANTHROPIC_API_KEY": {"set": True, "preview": "ZQAA"}}))
    appops.ensure_dirs()
    phone = Phone(pay)
    assert phone.enroll()["ok"]
    return phone


def view():
    with open(os.path.join(appops.secure_dir(), "view.json")) as f:
        return json.load(f)


# ----------------------------------------------------------------------------- setting up a phone

def test_a_phone_is_set_up_only_with_the_owners_code(pay, tmp_path, monkeypatch):
    (tmp_path / "gw").mkdir()
    monkeypatch.setenv("SUSLIK_SECURE_DIR", str(tmp_path / "gw" / "secure"))
    store.settings.reload()
    appops.ensure_dirs()
    phone = Phone(pay)
    assert not phone.enroll(code="000000")["ok"]
    assert appops.devices() == []
    res = phone.enroll()
    assert res["ok"] and appops.devices()[0]["key"] == phone.pub
    assert [d["name"] for d in view()["devices"]] == ["Pixel 9"] and "key" not in view()["devices"][0]


def test_enrolling_needs_the_key_it_brings(pay, tmp_path, monkeypatch):
    (tmp_path / "gw").mkdir()
    monkeypatch.setenv("SUSLIK_SECURE_DIR", str(tmp_path / "gw" / "secure"))
    store.settings.reload()
    appops.ensure_dirs()
    phone, thief = Phone(pay), Phone(pay)
    res = phone.send("device.enroll", {"name": "x", "code": code_at(pay.clock[0])}, key=thief.key)
    assert not res["ok"] and appops.devices() == []


# ----------------------------------------------------------------------------- what needs the phone

def test_the_phone_saves_a_card_and_nobody_else_can(app):
    card = {"number": "5555 5555 5555 4444", "exp": "11/31", "cvc": "987", "name": "A B", "address": {"postal": "75099"}}
    assert not app.send("card.save", {"card": card}, signed=False)["ok"]                 # the gateway alone
    assert payments.card_public()["last4"] == "4242"
    stranger = Phone(app.o)                                                              # a key never enrolled
    assert not stranger.send("card.save", {"card": card})["ok"]
    assert payments.card_public()["last4"] == "4242"
    res = app.send("card.save", {"card": card})
    assert res["ok"], res
    assert payments.card_public()["last4"] == "4444" and payments.load_card().fill()["number"] == OTHER
    assert view()["payments"]["card"]["last4"] == "4444"
    written = everything_written(app.o.tmp)
    assert OTHER not in written and "5555 5555 5555 4444" not in written and '"987"' not in written


def test_a_changed_byte_breaks_the_signature(app):
    before = payments.settings()["per_payment"]
    res = app.send("pay.limits", {"per_payment": "50"}, tamper=lambda p: p.replace('"50"', '"5000"'))
    assert not res["ok"] and payments.settings()["per_payment"] == before


def test_a_request_is_used_once_and_only_while_fresh(app):
    nonce = pysecrets.token_urlsafe(18)
    assert app.send("pay.limits", {"monthly": "700"}, nonce=nonce)["ok"]
    assert payments.settings()["monthly"] == "700.00"
    assert not app.send("pay.limits", {"monthly": "900"}, nonce=nonce)["ok"]             # replayed
    old = int((app.o.now() - 6 * 60) * 1000)
    assert not app.send("pay.limits", {"monthly": "900"}, ts=old)["ok"]                  # stale
    assert payments.settings()["monthly"] == "700.00"


def test_limits_and_switch(app):
    assert app.send("pay.off", signed=False)["ok"]                                       # off needs nothing
    assert payments.settings()["enabled"] is False
    assert not app.send("pay.on", signed=False)["ok"]
    assert payments.settings()["enabled"] is False
    assert app.send("pay.on")["ok"] and payments.settings()["enabled"] is True
    assert app.send("pay.limits", {"per_payment": "200", "monthly": "400"})["ok"]
    assert view()["payments"]["limits"] == {"per_payment": "200.00", "monthly": "400.00", "currency": "EUR"}
    assert not app.send("pay.limits", {"monthly": "abc"})["ok"]
    assert app.send("card.delete")["ok"] and payments.card_public() is None
    assert payments.settings()["enabled"] is False
    assert not app.send("pay.on")["ok"]                                                  # no card


def test_a_forgotten_phone_can_change_nothing(app):
    fp = appops.devices()[0]["id"]
    assert app.send("device.forget", {"device": fp})["ok"]
    assert not app.send("pay.limits", {"monthly": "999"})["ok"]


# ----------------------------------------------------------------------------- secrets

def test_a_secret_is_set_from_the_phone_and_never_written_back(app):
    assert not app.send("secret.set", {"key": "OPENAI_API_KEY", "value": SECRET_VALUE}, signed=False)["ok"]
    assert not os.path.exists(store.spath("app-staged-secrets.json"))
    assert not app.send("secret.set", {"key": "NOT_IN_SCHEMA", "value": "x"})["ok"]
    res = app.send("secret.set", {"key": "OPENAI_API_KEY", "value": SECRET_VALUE})
    assert res["ok"], res
    staged = json.load(open(store.spath("app-staged-secrets.json")))
    assert staged["changes"] == {"OPENAI_API_KEY": SECRET_VALUE}
    os.remove(store.spath("app-staged-secrets.json"))                    # what apply-staged-secrets does
    assert SECRET_VALUE not in everything_written(app.o.tmp)
    keys = {s["key"]: s for s in view()["secrets"]}
    assert keys["ANTHROPIC_API_KEY"]["set"] and not keys["OPENAI_API_KEY"]["set"]
    assert "preview" not in json.dumps(view()) and "ZQAA" not in json.dumps(view())


def test_a_value_with_control_characters_is_refused(app):
    assert not app.send("secret.set", {"key": "OPENAI_API_KEY", "value": "a\nb"})["ok"]


# ----------------------------------------------------------------------------- approvals

def test_the_phone_approves_a_waiting_request_with_its_diff_shown(app):
    rid, res = send(app.o, "job.run", {"name": "health-summary"})
    assert res["state"] == "pending"
    waiting = view()["selfadmin"]["pending"]
    assert [w["id"] for w in waiting] == [rid] and waiting[0]["sentence"]
    digest = waiting[0]["digest"]
    assert not app.send("approval.approve", {"id": rid, "digest": digest}, signed=False)["ok"]
    assert store.load_record(rid)["state"] == "pending"
    assert not app.send("approval.approve", {"id": rid, "digest": "0" * len(digest)})["ok"]
    res = app.send("approval.approve", {"id": rid, "digest": digest})
    assert res["ok"] and store.load_record(rid)["state"] == "done", res
    assert app.send("approval.approve", {"id": rid, "digest": digest})["ok"] is False      # once
    assert "owner:phone:" in open(store.spath("audit.log")).read()


def test_denying_needs_no_signature(app):
    rid, _ = send(app.o, "restart", {"service": "graph-tools"})
    digest = view()["selfadmin"]["pending"][0]["digest"]
    assert app.send("approval.deny", {"id": rid, "digest": digest}, signed=False)["ok"]
    assert store.load_record(rid)["state"] == "denied"


def test_five_wrong_codes_lock_enrolling(pay, tmp_path, monkeypatch):
    (tmp_path / "gw").mkdir()
    monkeypatch.setenv("SUSLIK_SECURE_DIR", str(tmp_path / "gw" / "secure"))
    store.settings.reload()
    appops.ensure_dirs()
    phone = Phone(pay)
    for _ in range(5):
        phone.enroll(code="000000")
    assert approval.blocked()
    assert not phone.enroll()["ok"] and appops.devices() == []


# ----------------------------------------------------------------------------- connectors (the host path of the web panel)

PROPOSAL = "p" + "ab12cd34" * 2
DIGEST = "d" * 64
CONNECTOR_SECRET = "oura-PERSONALTOKEN-77aa"


def test_the_phone_confirms_connector_changes_and_the_host_answers_an_instruction_without_the_secret(app):
    import hashlib
    sealed = hashlib.sha256(CONNECTOR_SECRET.encode()).hexdigest()
    res = app.send("connector.approve", {"id": PROPOSAL, "digest": DIGEST, "secretHash": sealed})
    assert res["ok"], res
    assert res["connector"] == {"op": "connector.approve", "id": PROPOSAL, "digestHead": DIGEST[:12]}
    res = app.send("connector.on", {"id": "my-oura", "digest": DIGEST})
    assert res["ok"] and res["connector"] == {"op": "connector.on", "id": "my-oura", "digestHead": DIGEST[:12]}
    res = app.send("connector.delete", {"id": "my-oura", "data": "forget"})
    assert res["ok"] and res["connector"] == {"op": "connector.delete", "id": "my-oura", "data": "forget"}
    assert not app.send("connector.delete", {"id": "my-oura", "data": "everything"})["ok"]
    assert CONNECTOR_SECRET not in everything_written(app.o.tmp)
    assert "connector_approve" in open(store.spath("audit.log")).read()


def test_a_connector_change_needs_the_phones_signature(app):
    for op, args in (("connector.approve", {"id": PROPOSAL, "digest": DIGEST}), ("connector.on", {"id": "my-oura", "digest": DIGEST}),
                     ("connector.delete", {"id": "my-oura", "data": "keep"})):
        assert not app.send(op, args, signed=False)["ok"]
        res = app.send(op, args, tamper=lambda p: p.replace("my-oura", "my-other").replace(PROPOSAL, "p" + "0" * 16))
        assert not res["ok"] and "connector" not in res


def test_connector_changes_refuse_odd_arguments(app):
    for op, args in (("connector.approve", {"id": "../x", "digest": DIGEST}), ("connector.approve", {"id": PROPOSAL, "digest": "short"}),
                     ("connector.on", {"id": "My Oura", "digest": DIGEST}), ("connector.on", {"id": "my-oura"}),
                     ("connector.delete", {"id": "my-oura"}), ("connector.approve", {"id": PROPOSAL, "digest": DIGEST, "secret": CONNECTOR_SECRET}),
                     ("connector.approve", {"id": PROPOSAL, "digest": DIGEST, "secretHash": "nothex"})):
        res = app.send(op, args)
        assert not res["ok"] and "connector" not in res, (op, args)


def test_a_tap_in_the_inbox_approves_only_what_the_list_allows_and_only_over_the_panel(env):  # noqa: F811
    app = Phone(env)
    rid, res = send(env, "job.run", {"name": "health-summary"})
    assert res["state"] == "pending"
    digest = store.load_record(rid)["digest"]

    def tap(channel, args, op="approval.tap"):
        name, req = app.request(op, args, signed=False)
        payload = json.loads(req["payload"])
        req["payload"] = json.dumps({**payload, "device": 7})
        return appops.handle(env, name + ".json", json.dumps(req).encode(), channel)

    good = {"id": rid, "digest": digest}
    assert not tap("gateway", good)["ok"], "a file in the gateway's own directory is not enough"
    assert not tap("panel", {"id": rid, "digest": "0" * len(digest)})["ok"], "not the request he was shown"
    assert not tap("panel", good, op="approval.approve")["ok"] and not tap("panel", good, op="approval.always")["ok"]
    assert store.load_record(rid)["state"] == "pending"
    rec = store.load_record(rid)
    store.save_record({**rec, "verb": "purchase.confirm"})
    assert "fingerprint" in tap("panel", good)["message"]
    store.save_record(rec)
    assert tap("panel", good)["ok"] and store.load_record(rid)["state"] == "done"
    assert not appops.TAP & {"purchase.confirm", "pay.fill", "pay.summary", "pay.settings", "login", "policy.set"}
