# SPDX-License-Identifier: AGPL-3.0-only
"""The apps' Settings → Secrets through the web panel (2026-11-19): the panel's internal JSON API
(secrets-panel/app.py InternalHandler), the panel's way in for signed app requests
(selfadmin/appops.py, channel "panel"), how an apply is reported (scripts/apply-staged-secrets.py)
and what refresh-secrets-status.py publishes for it.

The invariants:
  * the internal API answers only the gateway's container, and only with the host-made token;
  * no secret value, card number or CVC is in any answer, audit line or published file;
  * a change from an app is only staged by the panel: the host applies it only when it is signed
    by an enrolled device key, and on this way in only for the device that signed it;
  * an app request's apply is reported staged → applying → applied | failed, with who changed which key.
"""
import base64
import importlib.util
import json
import os
import secrets as pysecrets
import re
import stat
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from test_appops import Key, Phone, app  # noqa: E402,F401
from test_payments import CVC, NUMBER, pay  # noqa: E402,F401
from test_selfadmin import code_at, env, everything_written, send  # noqa: E402,F401
from selfadmin import appops, approval, payments, secret_formats, store  # noqa: E402

TOKEN = "t" * 43
VALUE = "sk-test-PANELAPIVALUE-9f3c"
SLACK = "xoxp-" + "1234567890-" * 4 + "abcdef"


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ----------------------------------------------------------------------------- the panel's internal API

@pytest.fixture
def api(tmp_path, monkeypatch):
    """The panel with its data in tmp_path/panel, an internal listener for 127.0.0.1 and a token."""
    data = tmp_path / "panel"
    data.mkdir(exist_ok=True)
    monkeypatch.setenv("PANEL_DATA", str(data))
    monkeypatch.setenv("PANEL_INTERNAL_CLIENT", "127.0.0.1")
    panel = _load("secrets-panel/app.py", f"panel_api_{pysecrets.token_hex(3)}")
    (data / "internal-api.token").write_text(TOKEN + "\n")
    (data / "schema.json").write_text(json.dumps({
        "ANTHROPIC_API_KEY": {"description": "REQUIRED agent key", "required": True, "kind": "secret", "restarts": True,
                              "format": {}},
        "SLACK_USER_TOKEN_WORK": {"description": "Slack «work»", "required": False, "kind": "slack_user_token",
                                  "restarts": False, "format": secret_formats.hint("SLACK_USER_TOKEN_WORK")},
        "GOOGLE_REFRESH_TOKEN_PERSONAL": {"description": "auto", "required": False}}))
    (data / "status.json").write_text(json.dumps({
        "ANTHROPIC_API_KEY": {"set": True, "preview": "ZQAA"}, "SLACK_USER_TOKEN_WORK": {"set": True, "preview": ""},
        "GOOGLE_REFRESH_TOKEN_PERSONAL": {"set": True, "preview": "9xYz"}, "SLACK_CLIENT_SECRET_WORK": {"set": True}}))
    (data / "oauth-config.json").write_text(json.dumps({
        "client_id": "123.apps.googleusercontent.com",
        "redirect_uri": "https://example.org/secure/secrets/oauth/google/callback"}))
    (data / "google-accounts.json").write_text(json.dumps({"personal": {"email": "a@example.org", "linked_at": 1700000000}}))
    (data / "slack-oauth-config.json").write_text(json.dumps({"labels": ["work"], "workspaces": {"work": "111.222"},
                                                              "create_app_url": "https://api.slack.com/apps?new_app=1"}))
    (data / "slack-workspaces.json").write_text(json.dumps({"work": {"team": "Acme", "user": "ars", "linked_at": 1700000001,
                                                                     "scopes": ["chat:write", "search:read"]}}))
    (data / "slack-result.json").write_text(json.dumps({"work": {"ok": True, "message": "Acme as ars", "at": 1700000002}}))
    (data / "changes.json").write_text(json.dumps({"ANTHROPIC_API_KEY": {"at": 1700000003, "by": "app:Pixel 9"}}))
    (data / "staged.json").write_text(json.dumps({"changes": {"ANTHROPIC_API_KEY": VALUE}, "code": "123456"}))
    (data / "audit.log").write_text("1700000004\thost\toauth_linked\tpersonal a@example.org\n")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), panel.InternalHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield panel, base, data
    httpd.shutdown()


def call(base, path, body=None, token=TOKEN):
    req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {token}"} if token else {},
                                 method="GET" if body is None else "POST")
    try:
        with urllib.request.urlopen(req) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if r.headers.get("Content-Type", "").startswith("application/json") else raw)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_only_the_gateway_with_the_token_is_answered(api, monkeypatch):
    panel, base, data = api
    assert call(base, "/internal/v1/secrets")[0] == 200
    assert call(base, "/internal/v1/secrets", token="")[0] == 401
    assert call(base, "/internal/v1/secrets", token="u" * 43)[0] == 401
    assert call(base, "/internal/v1/requests", body={"payload": "{}"}, token="")[0] == 401
    monkeypatch.setattr(panel, "INTERNAL_CLIENT", "192.0.2.7")           # the caller is not the gateway
    assert call(base, "/internal/v1/secrets")[0] == 401
    monkeypatch.setattr(panel, "INTERNAL_CLIENT", "127.0.0.1")
    os.remove(data / "internal-api.token")                                 # no token made yet: closed
    assert call(base, "/internal/v1/secrets", token="")[0] == 401
    assert call(base, "/healthz", token="")[0] == 200


def test_the_secrets_view_has_names_last4_and_hints_never_a_value(api):
    _, base, data = api
    code, v = call(base, "/internal/v1/secrets")
    assert code == 200
    keys = {s["key"]: s for s in v["secrets"]}
    a = keys["ANTHROPIC_API_KEY"]
    assert a["set"] and a["last4"] == "ZQAA" and a["required"] and a["kind"] == "secret" and a["restartsAssistant"]
    assert a["changed"] == {"at": 1700000003, "by": "app:Pixel 9"}
    s = keys["SLACK_USER_TOKEN_WORK"]
    assert s["kind"] == "slack_user_token" and not s["restartsAssistant"] and s["format"]["pattern"].startswith("^xoxp-")
    assert keys["GOOGLE_REFRESH_TOKEN_PERSONAL"]["kind"] == "google_token"
    g = v["google"]
    assert g["configured"] and g["connectUrl"] == "https://example.org/secure/secrets/?oauth=start&label={label}"
    assert g["accounts"] == [{"label": "personal", "email": "a@example.org", "linked": True, "linkedAt": 1700000000,
                              "tokenKey": "GOOGLE_REFRESH_TOKEN_PERSONAL",
                              "reloginUrl": "https://example.org/secure/secrets/?oauth=start&label=personal"}]
    assert g["lastResult"]["ok"] is True
    w = v["slack"]["workspaces"][0]
    assert w["label"] == "work" and w["linked"] and w["canWrite"] and w["team"] == "Acme" and w["scopes"] == 2
    assert w["connectUrl"] == "https://example.org/secure/secrets/?oauth=start&provider=slack&label=work"
    assert w["lastResult"]["message"] == "Acme as ars"
    assert v["panelUrl"] == "https://example.org/secure/secrets/"
    assert VALUE not in json.dumps(v) and "123456" not in json.dumps(v)


def test_payments_show_brand_and_last4_only(api):
    _, base, data = api
    sa = data / "selfadmin"
    sa.mkdir()
    (sa / "payments.json").write_text(json.dumps({
        "enabled": True, "card": {"brand": "Visa", "last4": "4242", "exp": "12/39", "name": True, "address": False,
                                  "updated": 1700000000},
        "limits": {"per_payment": "", "monthly": "300.00", "currency": "EUR"}, "spent": "12.50",
        "log": [{"at": 1, "ref": "PAY-AAAA", "site": "shop.example", "amount": "9.00", "currency": "EUR", "result": "refused",
                 "why": "total_over"}], "last_change": {"ok": True, "message": "Saved.", "at": 2}}))
    code, v = call(base, "/internal/v1/payments")
    assert code == 200 and v["card"] == {"brand": "Visa", "last4": "4242", "exp": "12/39", "hasName": True,
                                         "hasAddress": False, "updatedAt": 1700000000}
    assert v["limits"] == {"perPayment": None, "monthly": "300.00", "currency": "EUR"}
    assert v["attempts"][0]["whyText"] == "the total was higher than approved"
    assert v["lastChange"]["message"] == "Saved."


def test_selfadmin_view_and_its_diff_and_shot_only_while_waiting(api):
    _, base, data = api
    sa = data / "selfadmin"
    (sa / "diffs").mkdir(parents=True)
    (sa / "shots").mkdir()
    rid, did = "a" * 16, "b" * 16
    (sa / "diffs" / f"{did}.diff").write_text("--- a\n+++ b\n")
    (sa / "shots" / f"{rid}.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 10)
    (sa / "shots" / f"{'c' * 16}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (sa / "view.json").write_text(json.dumps({
        "enabled": True, "locked": False, "mode": "totp", "enrolled": True, "grants": [{"id": "abcd1234", "kind": "k", "uses": 2}],
        "audit": ["line"], "pending": [{"id": rid, "verb": "code.apply", "args": {"proposal": did}, "sentence": "change code",
                                        "tier": "high", "expires": 9, "digest": "d" * 16, "can_always": False, "diff": did,
                                        "summary": {"title": "T", "files": {"x.py": "+1"}},
                                        "purchase": {"site": "s", "shot": True, "amounts": ["9"]}}]}))
    code, v = call(base, "/internal/v1/selfadmin")
    p = v["pending"][0]
    assert code == 200 and p["hasDiff"] and p["purchase"]["hasShot"] and p["risk"].startswith("HIGH")
    assert p["summary"]["files"] == {"x.py": "+1"} and v["grants"][0]["uses"] == 2
    assert call(base, f"/internal/v1/selfadmin/{rid}/diff") == (200, b"--- a\n+++ b\n")
    assert call(base, f"/internal/v1/selfadmin/{rid}/shot")[0] == 200
    assert call(base, f"/internal/v1/selfadmin/{'c' * 16}/shot")[0] == 404     # not a waiting request
    assert call(base, "/internal/v1/selfadmin/..%2f..%2fstatus/diff")[0] == 404


def _envelope(device=7, op="secret.set", args=None, key=None):
    rid = pysecrets.token_hex(10)
    payload = json.dumps({"id": rid, "op": op, "args": args or {"key": "ANTHROPIC_API_KEY", "value": VALUE},
                          "ts": 1, "nonce": pysecrets.token_urlsafe(18), "device": device})
    k = key or Key()
    return rid, {"payload": payload, "key": k.pub, "sig": base64.b64encode(k.sign(payload.encode())).decode(),
                 "device": device, "device_name": "Pixel 9"}


def test_a_request_is_staged_once_never_logged_and_reported(api):
    _, base, data = api
    rid, body = _envelope()
    assert call(base, "/internal/v1/requests", body) == (202, {"id": rid, "state": "waiting"})
    f = data / "app" / "requests" / f"{rid}.json"
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600 and json.loads(f.read_text())["device_name"] == "Pixel 9"
    assert call(base, "/internal/v1/requests", body)[0] == 409
    assert call(base, f"/internal/v1/requests/{rid}") == (200, {"id": rid, "state": "waiting"})
    log = (data / "audit.log").read_text()
    assert "app_stage" in log and "secret.set" in log and VALUE not in log
    (data / "app" / "results").mkdir()
    (data / "app" / "apply").mkdir()
    (data / "app" / "results" / f"{rid}.json").write_text(json.dumps({"ok": True, "message": "Saved.", "at": 5, "apply": "staged"}))
    (data / "app" / "apply" / f"{rid}.json").write_text(json.dumps({"id": rid, "state": "applied", "keys": ["ANTHROPIC_API_KEY"],
                                                                    "at": 6, "message": "applied"}))
    code, r = call(base, f"/internal/v1/requests/{rid}")
    assert r == {"id": rid, "state": "done", "ok": True, "message": "Saved.", "at": 5,
                 "apply": {"state": "applied", "keys": ["ANTHROPIC_API_KEY"], "at": 6, "message": "applied"}}


@pytest.mark.parametrize("bad", [
    {"payload": "not json"}, {"payload": json.dumps({"id": "../../x", "op": "secret.set"})},
    {"device": 0}, {"device": "7"}, {"key": "not base64 !"}, {"sig": "x"}, {"payload": "x" * 30_000}])
def test_a_misshapen_request_is_refused(api, bad):
    _, base, data = api
    _, body = _envelope()
    body.update(bad)
    assert call(base, "/internal/v1/requests", body)[0] == 400
    assert not os.listdir(data / "app" / "requests") if (data / "app" / "requests").exists() else True


# ----------------------------------------------------------------------------- the host: the panel's way in

def deliver_panel(o, rid, req):
    appops.ensure_panel_dirs()
    with open(os.path.join(appops.panel_data(), "app", "requests", f"{rid}.json"), "w") as f:
        json.dump(req, f)
    o.process()
    o.clock[0] += 31
    with open(os.path.join(appops.panel_data(), "app", "results", f"{rid}.json")) as f:
        return json.load(f)


def panel_send(phone, op, args=None, device=7, sent_by=7, signed=True, key=None):
    rid = pysecrets.token_hex(10)
    payload = json.dumps({"id": rid, "op": op, "args": args or {}, "ts": int(phone.o.now() * 1000),
                          "nonce": pysecrets.token_urlsafe(18), "device": device})
    req = {"payload": payload, "key": phone.pub, "device": sent_by, "device_name": "Owner's Mac"}
    if signed:
        req["sig"] = base64.b64encode((key or phone.key).sign(payload.encode())).decode()
    return rid, deliver_panel(phone.o, rid, req)


def apply_state(rid):
    with open(os.path.join(appops.panel_data(), "app", "apply", f"{rid}.json")) as f:
        return json.load(f)


def test_a_signed_secret_change_through_the_panel_is_staged_and_reported(app):
    rid, res = panel_send(app, "secret.set", {"key": "OPENAI_API_KEY", "value": VALUE})
    assert res["ok"] and res["apply"] == "staged", res
    assert apply_state(rid)["state"] == "staged" and apply_state(rid)["keys"] == ["OPENAI_API_KEY"]
    staged = store.load_json(store.spath("app-staged-secrets.json"), {})
    assert staged["changes"] == {"OPENAI_API_KEY": VALUE}
    assert staged["requests"][-1]["id"] == rid and staged["requests"][-1]["device"] == "Pixel 9"
    assert "Pixel 9 via app:7 Owner's Mac" in open(store.spath("audit.log")).read()
    os.remove(store.spath("app-staged-secrets.json"))                 # the staged value is the applier's to read
    written = everything_written(app.o.tmp)
    assert VALUE not in written


def test_a_request_signed_for_another_device_is_refused(app):
    _, res = panel_send(app, "secret.set", {"key": "OPENAI_API_KEY", "value": VALUE}, device=7, sent_by=8)
    assert not res["ok"] and "another device" in res["message"]
    _, res = panel_send(app, "pay.limits", {"monthly": "100"}, device=None)       # no device named at all
    assert not res["ok"]
    assert not os.path.exists(store.spath("app-staged-secrets.json"))


def test_unsigned_or_unenrolled_changes_are_refused_on_the_panel_way_too(app):
    _, res = panel_send(app, "secret.set", {"key": "OPENAI_API_KEY", "value": VALUE}, signed=False)
    assert not res["ok"] and "not set up" in res["message"]
    stranger = Phone(app.o)
    _, res = panel_send(stranger, "secret.set", {"key": "OPENAI_API_KEY", "value": VALUE})
    assert not res["ok"]
    assert not os.path.exists(store.spath("app-staged-secrets.json"))


def test_slack_workspaces_are_linked_and_unlinked_from_the_app(app):
    rid, res = panel_send(app, "secret.set", {"key": "SLACK_USER_TOKEN_NEWWS", "value": SLACK})   # a new workspace
    assert res["ok"], res
    _, res = panel_send(app, "secret.set", {"key": "SLACK_USER_TOKEN_NEWWS", "value": "xoxb-not-a-user-token-xxxxxxxx"})
    assert not res["ok"] and "bot token" in res["message"]
    _, res = panel_send(app, "slack.unlink", {"label": "newws"})
    assert res["ok"]
    assert store.load_json(store.spath("app-staged-secrets.json"), {})["changes"]["SLACK_USER_TOKEN_NEWWS"] is None
    _, res = panel_send(app, "secret.set", {"key": "GOOGLE_REFRESH_TOKEN_WORK", "value": "1//x"})
    assert not res["ok"] and "signing in with Google" in res["message"]
    _, res = panel_send(app, "secret.set", {"key": "NOT_IN_SCHEMA", "value": "x"})
    assert not res["ok"] and res["message"] == "no such secret"


def test_the_payments_form_at_once(app):
    card = {"number": "5555 5555 5555 4444", "exp": "11/31", "cvc": "987", "name": "A B", "address": {"postal": "75099"}}
    _, res = panel_send(app, "pay.save", {"card": card, "monthly": "250", "enabled": True})
    assert res["ok"], res
    assert payments.card_public()["last4"] == "4444" and payments.settings()["monthly"] == "250.00"
    _, res = panel_send(app, "pay.save", {"enabled": "yes"})
    assert not res["ok"]
    _, res = panel_send(app, "pay.off", signed=False)                    # takes power away: no signature
    assert res["ok"] and not payments.settings()["enabled"]
    written = everything_written(app.o.tmp)
    assert "5555555555554444" not in written and '"987"' not in written


def test_lock_needs_nothing_unlock_needs_the_phone_and_not_after_wrong_codes(app):
    from selfadmin import execute
    _, res = panel_send(app, "selfadmin.lock", signed=False)
    assert res["ok"] and execute.locked()
    _, res = panel_send(app, "selfadmin.unlock", signed=False)
    assert not res["ok"] and execute.locked()
    _, res = panel_send(app, "selfadmin.unlock")
    assert res["ok"] and not execute.locked()
    st = store.load_json(store.spath("approval-state.json"), {})
    store.save_json(store.spath("approval-state.json"), {**st, "fails": approval.MAX_FAILS})
    panel_send(app, "selfadmin.lock", signed=False)
    _, res = panel_send(app, "selfadmin.unlock")
    assert not res["ok"] and "scripts/selfadmin unlock" in res["message"] and execute.locked()


def test_always_allow_from_the_app_follows_the_panels_rules(app):
    rid, res = send(app.o, "job.run", {"name": "health-summary"})
    assert res["state"] == "pending"
    digest = store.load_record(rid)["digest"]
    _, res = panel_send(app, "approval.always", {"id": rid, "digest": digest}, signed=False)
    assert not res["ok"] and store.load_record(rid)["state"] == "pending"           # needs the phone
    _, res = panel_send(app, "approval.always", {"id": rid, "digest": digest})
    assert res["ok"] and approval.grants()[0]["kind"] == "job.run:health-summary", res
    rid2, _ = send(app.o, "policy.set", {"key": "max_pending", "value": "3"})
    _, res = panel_send(app, "approval.always", {"id": rid2, "digest": store.load_record(rid2)["digest"]})
    assert not res["ok"] and store.load_record(rid2)["state"] == "pending"          # not offered for this kind


def test_enrolled_devices_are_published_for_the_gateway(app):
    app.o.publish()
    with open(os.path.join(appops.panel_data(), "app", "devices.json")) as f:
        items = json.load(f)
    assert items == [{"id": appops.fingerprint(app.pub), "name": "Pixel 9", "enrolled": items[0]["enrolled"], "key": app.pub}]


def test_the_hosts_shell_enrolls_a_device(app):
    k = Key()
    fp = appops.add_device("e2e Mac", k.pub, "owner:host-shell")
    assert fp == appops.fingerprint(k.pub) and any(d["id"] == fp for d in appops.devices())
    with pytest.raises(ValueError):
        appops.add_device("x", base64.b64encode(b"\x30" * 60).decode(), "owner:host-shell")


# ----------------------------------------------------------------------------- the applier reports

@pytest.fixture
def applier(app, tmp_path, monkeypatch):
    data = tmp_path / "panel"
    os.chmod(data, 0o700)
    mod = _load("scripts/apply-staged-secrets.py", f"apply_{pysecrets.token_hex(3)}")
    monkeypatch.setattr(mod, "DATA", str(data))
    for name in ("STAGED", "OAUTH_REQ", "SLACK_REQ", "APPLY_FLAG", "AUDIT"):
        monkeypatch.setattr(mod, name, str(data / os.path.basename(getattr(mod, name))))
    monkeypatch.setattr(mod, "SECRETS", str(tmp_path / "secrets.env"))
    monkeypatch.setattr(mod, "APP_STAGED", store.spath("app-staged-secrets.json"))
    monkeypatch.setattr(mod, "_refresh_status", lambda: None)
    mod.reloads = []
    monkeypatch.setattr(mod, "_reload_gateway", lambda: mod.reloads.append(1) or True)
    return mod


def test_an_app_change_goes_staged_applying_applied_with_who_and_when(app, applier, tmp_path):
    rid, res = panel_send(app, "secret.set", {"key": "OPENAI_API_KEY", "value": VALUE})
    assert res["ok"]
    seen = []
    real = applier._report
    applier._report = lambda reqs, state, msg: seen.append(state) or real(reqs, state, msg)
    applier.main()
    assert seen[0] == "applying" and apply_state(rid)["state"] == "applied" and applier.reloads == [1]
    assert f"OPENAI_API_KEY={VALUE}" in (tmp_path / "secrets.env").read_text()
    changed = json.loads((tmp_path / "panel" / "changes.json").read_text())
    assert changed["OPENAI_API_KEY"]["by"] == "app:Pixel 9"
    last = json.loads((tmp_path / "panel" / "apply-last.json").read_text())
    assert last["state"] == "applied" and last["keys"] == ["OPENAI_API_KEY"] and last["source"] == "app"
    for name in ("changes.json", "apply-last.json", "audit.log"):
        assert VALUE not in (tmp_path / "panel" / name).read_text()
    assert VALUE not in json.dumps(apply_state(rid))


def test_a_test_dummy_key_restarts_nothing(app, applier, tmp_path):
    (tmp_path / "panel" / "schema.json").write_text(json.dumps({"TEST_DUMMY_KEY": {"description": "e2e"}}))
    rid, res = panel_send(app, "secret.set", {"key": "TEST_DUMMY_KEY", "value": "harmless-1234"})
    assert res["ok"] and res["message"] == "Saved (the assistant is not restarted).", res
    applier.main()
    assert applier.reloads == [] and apply_state(rid)["state"] == "applied"
    rid, res = panel_send(app, "secret.clear", {"key": "TEST_DUMMY_KEY"})
    applier.main()
    assert applier.reloads == [] and apply_state(rid)["state"] == "applied"
    assert "TEST_DUMMY_KEY" not in (tmp_path / "secrets.env").read_text()


def test_a_failed_restart_or_a_refused_batch_is_reported_failed(app, applier, tmp_path, monkeypatch):
    monkeypatch.setattr(applier, "_reload_gateway", lambda: False)
    rid, _ = panel_send(app, "secret.set", {"key": "OPENAI_API_KEY", "value": VALUE})
    applier.main()
    assert apply_state(rid)["state"] == "failed" and "did not restart" in apply_state(rid)["message"]
    rid, _ = panel_send(app, "secret.set", {"key": "ANTHROPIC_API_KEY", "value": VALUE})
    (tmp_path / "panel" / "staged.json").write_text(json.dumps({"code": "x", "changes": {"bad key": "1"}}))
    monkeypatch.setattr(applier, "code_ok", lambda c: (True, "totp"))
    with pytest.raises(SystemExit):
        applier.main()
    assert apply_state(rid)["state"] == "failed" and VALUE not in json.dumps(apply_state(rid))


def test_circles_parser_key_is_never_staged_from_the_app_or_the_panel(app, applier, tmp_path, monkeypatch):
    """DESK_LLM_API_KEY is set on the server only (the circles design, §13 "Secrets"): the app's path refuses it before
    staging, and the applier refuses a batch that names it, set or cleared, writing nothing."""
    for op, args in (("secret.set", {"key": "DESK_LLM_API_KEY", "value": VALUE}),
                     ("secret.clear", {"key": "DESK_LLM_API_KEY"})):
        _, res = panel_send(app, op, args)
        assert not res["ok"] and "./install secret DESK_LLM_API_KEY" in json.dumps(res)
    assert not os.path.exists(store.spath("app-staged-secrets.json"))
    monkeypatch.setattr(applier, "code_ok", lambda c: (True, "totp"))
    for value in (VALUE, None):
        (tmp_path / "panel" / "staged.json").write_text(json.dumps({"code": "x", "changes": {"DESK_LLM_API_KEY": value}}))
        with pytest.raises(SystemExit):
            applier.main()
        assert not (tmp_path / "secrets.env").exists() or "DESK_LLM_API_KEY" not in (tmp_path / "secrets.env").read_text()
    assert VALUE not in (tmp_path / "panel" / "audit.log").read_text()


def test_the_applier_and_the_formats_agree_on_what_restarts_nothing(applier):
    assert set(applier.GATEWAY_FREE_PREFIXES) == set(secret_formats.GATEWAY_FREE_PREFIXES)


# ----------------------------------------------------------------------------- what refresh publishes

def test_refresh_adds_hints_and_makes_the_api_token_once(tmp_path, monkeypatch):
    data, keys = tmp_path / "panel", tmp_path / "gwkeys"
    data.mkdir()
    keys.mkdir()
    refresh = _load("scripts/refresh-secrets-status.py", "refresh_api")
    refresh.ensure_api_token(str(data), str(keys))
    token = (data / "internal-api.token").read_text().strip()
    assert len(token) >= 32 and (keys / "secrets-panel.token").read_text().strip() == token
    assert stat.S_IMODE(os.stat(data / "internal-api.token").st_mode) == 0o600
    assert stat.S_IMODE(os.stat(keys / "secrets-panel.token").st_mode) == 0o600
    refresh.ensure_api_token(str(data), str(keys))
    assert (data / "internal-api.token").read_text().strip() == token
    refresh.ensure_api_token(str(data), str(tmp_path / "no-gateway"))            # no gateway here: nothing else
    assert secret_formats.kind("SLACK_CLIENT_ID_X") == "slack_client_id" and not secret_formats.restarts_assistant("TEST_DUMMY_A")


# ----------------------------------------------------------------------------- each WhatsApp phone's own key

WA_NUMBERS = "4915100000001 4915100000042 4915100000077"
WA_KEY = "1234 " * 16


def test_refresh_lists_each_further_whatsapp_phone_after_the_first_with_its_label(tmp_path, monkeypatch):
    """On a server with the web panel the apps list what refresh writes, never the connector's catalog: each phone after
    the first in WHATSAPP_NUMBERS has its own key there, named by its last four digits only (2026-12-03: missing)."""
    refresh = _load("scripts/refresh-secrets-status.py", "refresh_wa")
    (tmp_path / "secrets.template.env").write_text("# the agent key\nANTHROPIC_API_KEY=\n\n# MODULE whatsapp — the key\n"
                                                   "WHATSAPP_DECRYPTION_KEY=\n\n# bot\nTELEGRAM_BOT_TOKEN=\n")
    (tmp_path / "secrets.env").write_text("WHATSAPP_DECRYPTION_KEY_4915100000077=" + "7" * 64 + "\n")
    for name, value in (("TEMPLATE", "secrets.template.env"), ("SECRETS", "secrets.env"), ("DATA", "panel")):
        monkeypatch.setattr(refresh, name, str(tmp_path / value))
    monkeypatch.setattr(refresh, "required_keys", lambda: {})
    monkeypatch.setattr(refresh, "whatsapp_numbers", lambda: WA_NUMBERS)
    monkeypatch.setattr(refresh, "ensure_api_token", lambda *a: None)
    refresh.main()
    schema = json.loads((tmp_path / "panel" / "schema.json").read_text())
    status = json.loads((tmp_path / "panel" / "status.json").read_text())
    assert list(schema) == ["ANTHROPIC_API_KEY", "WHATSAPP_DECRYPTION_KEY", "WHATSAPP_DECRYPTION_KEY_4915100000042",
                            "WHATSAPP_DECRYPTION_KEY_4915100000077", "TELEGRAM_BOT_TOKEN"]
    assert schema["WHATSAPP_DECRYPTION_KEY"]["label"] == "WhatsApp backup key"
    for last4 in ("0042", "0077"):
        meta = schema[f"WHATSAPP_DECRYPTION_KEY_491510000{last4}"]
        assert meta["label"] == f"WhatsApp backup key (+{last4})" and meta["kind"] == "secret"
        assert meta["format"]["pattern"] and re.match(meta["format"]["pattern"], WA_KEY)
        assert "4915100" not in meta["label"] + meta["description"]          # never the whole number
    assert status["WHATSAPP_DECRYPTION_KEY_4915100000077"] == {"set": True, "preview": "7777"}
    assert status["WHATSAPP_DECRYPTION_KEY_4915100000042"]["set"] is False
    monkeypatch.setattr(refresh, "whatsapp_numbers", lambda: "")               # one phone: no further key
    refresh.main()
    assert "WHATSAPP_DECRYPTION_KEY_4915100000042" not in json.loads((tmp_path / "panel" / "schema.json").read_text())


def test_the_panel_hands_the_label_to_the_gateway(api):
    _, base, data = api
    schema = json.loads((data / "schema.json").read_text())
    schema["WHATSAPP_DECRYPTION_KEY_4915100000042"] = {"label": "WhatsApp backup key (+0042)", "description": "d"}
    (data / "schema.json").write_text(json.dumps(schema))
    keys = {s["key"]: s for s in call(base, "/internal/v1/secrets")[1]["secrets"]}
    assert keys["WHATSAPP_DECRYPTION_KEY_4915100000042"]["label"] == "WhatsApp backup key (+0042)"
    assert keys["ANTHROPIC_API_KEY"]["label"] == ""


def test_a_further_phones_key_is_set_from_the_app_in_whatsapps_groups_of_four(app, applier, tmp_path):
    key = "WHATSAPP_DECRYPTION_KEY_4915100000042"
    (tmp_path / "panel" / "schema.json").write_text(json.dumps({key: {"label": "WhatsApp backup key (+0042)"}}))
    rid, res = panel_send(app, "secret.set", {"key": key, "value": "1234 5678"})
    assert not res["ok"] and "64 characters" in res["message"] and "(+0042)" in res["message"], res
    rid, res = panel_send(app, "secret.set", {"key": key, "value": WA_KEY})
    assert res["ok"], res
    applier.main()
    assert apply_state(rid)["state"] == "applied"
    assert f"{key}={'1234' * 16}" in (tmp_path / "secrets.env").read_text()


def test_a_phone_added_since_the_last_refresh_has_its_key_set_from_the_app(app, applier, tmp_path, monkeypatch):
    """The apps list each further phone's key from the connector's phones at once, while schema.json has it only after
    the next refresh: secret.set takes the key of any phone after the first in WHATSAPP_NUMBERS as instance.env says
    now, checked as a WhatsApp key (2026-12-07: a phone added from the app answered "no such secret")."""
    monkeypatch.delenv("WHATSAPP_NUMBERS", raising=False)
    (tmp_path / "panel" / "schema.json").write_text(json.dumps({"WHATSAPP_DECRYPTION_KEY": {}}))
    key = "WHATSAPP_DECRYPTION_KEY_4915100000042"
    rid, res = panel_send(app, "secret.set", {"key": key, "value": WA_KEY})
    assert not res["ok"] and "no such secret" in res["message"], res            # not one of his phones yet
    with open(tmp_path / "instance.env", "a") as f:                             # added after the server started
        f.write(f"\nWHATSAPP_NUMBERS={WA_NUMBERS}\n")
    rid, res = panel_send(app, "secret.set", {"key": key, "value": "12345678"})
    assert not res["ok"] and "64 characters" in res["message"], res                 # its format, not "no such secret"
    rid, res = panel_send(app, "secret.set", {"key": key, "value": WA_KEY})
    assert res["ok"] and "restarts" in res["message"], res                      # like the first phone's key
    applier.main()
    assert apply_state(rid)["state"] == "applied"
    assert f"{key}={'1234' * 16}" in (tmp_path / "secrets.env").read_text()
    rid, res = panel_send(app, "secret.clear", {"key": key})
    assert res["ok"], res
    for other in ("WHATSAPP_DECRYPTION_KEY_4915100000001",                       # the first phone uses the shared key
                  "WHATSAPP_DECRYPTION_KEY_4915100000099"):                      # not in WHATSAPP_NUMBERS
        rid, res = panel_send(app, "secret.set", {"key": other, "value": WA_KEY})
        assert not res["ok"] and "no such secret" in res["message"], (other, res)


def test_whatsapp_keys_are_64_hex_characters():
    assert secret_formats.problem("WHATSAPP_DECRYPTION_KEY", "1" * 64) == ""
    assert secret_formats.problem("WHATSAPP_DECRYPTION_KEY_4915100000042", WA_KEY) == ""
    assert "64 characters" in secret_formats.problem("WHATSAPP_DECRYPTION_KEY", "1" * 63)
    assert "64 characters" in secret_formats.problem("WHATSAPP_DECRYPTION_KEY_4915100000042", "g" * 64)
    hexkey = "fab7 06ee 8a00 6054 " * 4                                   # WhatsApp's key is hex: 0-9 and a-f (2026-12-07)
    assert secret_formats.problem("WHATSAPP_DECRYPTION_KEY_4915100000042", hexkey.upper()) == ""
    assert secret_formats.normalise("WHATSAPP_DECRYPTION_KEY_4915100000042", hexkey.upper() + "\n") == \
        "fab706ee8a006054" * 4
    assert secret_formats.normalise("WHATSAPP_DECRYPTION_KEY_4915100000042", WA_KEY) == "1234" * 16
    assert secret_formats.normalise("OPENAI_API_KEY", "a b") == "a b"
    assert secret_formats.whatsapp_number_keys("4915100000001 4915100000001 12 4915100000042") == {
        "WHATSAPP_DECRYPTION_KEY_4915100000042": "WhatsApp backup key (+0042)"}


def test_every_install_refreshes_the_panels_list_only_where_the_panel_is_set_up(tmp_path):
    init = _load("scripts/stack-init.py", "stack_init_wa")
    runs = []

    class Done:
        returncode = 0
    run = lambda argv, **kw: runs.append((argv, kw["env"]["PANEL_DATA"])) or Done()   # noqa: E731
    assert init.refresh_panel(str(tmp_path), run=run) is False and runs == []          # no panel here
    (tmp_path / "internal-api.token").write_text("t" * 43)
    assert init.refresh_panel(str(tmp_path), run=run) is True
    assert runs[0][0][-1].endswith("scripts/refresh-secrets-status.py") and runs[0][1] == str(tmp_path)
    Done.returncode = 1
    assert init.refresh_panel(str(tmp_path), run=run) is False


def test_private_proton_pass_from_signed_phone(app, monkeypatch):
    from selfadmin import logins, passvault
    from selfadmin.execute import Refused
    from selfadmin.vaults.protonpass import ProtonPass

    token = "pst_mock::private-key"
    key = {"key": "PROTON_PASS_TOKEN"}
    change = {**key, "value": token}
    calls = []

    def cli(self, *args, extra_env=None):
        calls.append(args)
        assert extra_env["PROTON_PASS_SESSION_DIR"] != self.session_dir()
        assert token not in str(args)
        if args == ("login",):
            return (0 if extra_env["PROTON_PASS_PERSONAL_ACCESS_TOKEN"] == token else 1), token
        assert "PROTON_PASS_PERSONAL_ACCESS_TOKEN" not in extra_env
        if args == ("logout",):
            return 0, ""
        assert args[:3] == ("item", "list", "Bot")
        return 0, '{"items": []}'

    monkeypatch.setattr(ProtonPass, "cli", cli)
    assert logins.proton_field() is None
    assert not panel_send(app, "secret.set", change)[1]["ok"]
    for k, v in {"LOGINS": "on", "LOGINS_PROVIDER": "protonpass", "SUSLIK_PROTON_HOME": os.path.join(app.o.tmp, "proton"),
                 "STACK_LAYOUT": "hardened", "DOCKER_HOST": "tcp://docker-proxy:2375"}.items():
        monkeypatch.setenv(k, v)
    store.settings.reload()
    assert not panel_send(app, "secret.set", change, signed=False)[1]["ok"]
    assert not calls
    with pytest.raises(Refused, match="Connect Proton Pass"):
        logins._gate()
    rid, result = panel_send(app, "secret.set", change)
    assert result["ok"] and result["apply"] == "applied", result
    assert apply_state(rid)["state"] == "applied"
    assert not os.path.exists(store.spath("app-staged-secrets.json"))
    p = passvault.provider()
    assert os.stat(p.pat_path()).st_mode & 0o777 == 0o600
    assert logins.proton_field()["set"]
    logins._gate()
    with pytest.raises(Refused, match="only handles logins"):
        logins._gate(purchase=True)
    monkeypatch.delenv("DOCKER_HOST")
    with pytest.raises(Refused):
        logins._gate()
    denied = panel_send(app, "secret.set", {**key, "value": "pst_invalid::bad"})[1]
    assert not denied["ok"] and token not in str(denied)
    assert open(p.pat_path()).read() == token
    assert not panel_send(app, "secret.clear", key, signed=False)[1]["ok"]
    approval.add_grant("login:example.org", "owner", "old")
    approval.add_grant("job.run:example", "owner", "keep")
    store.save_json(passvault._index_path(), {"items": []})
    assert panel_send(app, "secret.clear", key)[1]["ok"]
    assert not approval.find_grant("login:example.org") and approval.find_grant("job.run:example")
    assert not os.path.exists(passvault._index_path())
    assert not logins.proton_field()["set"]
    assert token not in everything_written(app.o.tmp)


def test_proton_pass_only_in_app_when_host_opts_in(api):
    panel, base, data = api
    assert not any(k["key"] == "PROTON_PASS_TOKEN" for k in call(base, "/internal/v1/secrets")[1]["secrets"])
    field = {"key": "PROTON_PASS_TOKEN", "label": "Proton Pass", "set": False, "restartsAssistant": False}
    (data / "selfadmin").mkdir(exist_ok=True)
    (data / "selfadmin" / "view.json").write_text(json.dumps({"proton_pass": field}))
    assert call(base, "/internal/v1/secrets")[1]["secrets"][-1] == field
    assert "PROTON_PASS_TOKEN" not in panel.load_schema()
