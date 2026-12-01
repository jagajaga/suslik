# SPDX-License-Identifier: AGPL-3.0-only
"""Google OAuth (multi-account) + calendar export tests.

Covers: the panel's redirect dance (state+PKCE, staged hand-off, accounts rendering), the
host-side code→token exchange (stubbed Google endpoints — no network), revoke-on-unlink,
and the calendar export's normalization/rendering core.
"""
import base64
import importlib.util
import json
import os
import re
import stat
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

os.environ["PANEL_INSECURE_COOKIE"] = "1"          # http test server -> non-__Host- cookie

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


app = _load("secrets-panel/app.py", "panel_app_oauth")
apply_mod = _load("scripts/apply-staged-secrets.py", "apply_mod_oauth")
cal = _load("scripts/calendar-export.py", "calendar_export_mod")
gact = _load("openclaw/skills/google-actions/gactions.py", "gactions_mod")
CODE = "123456"

@pytest.fixture(autouse=True)
def _trusted_and_coded(tmp_path_factory, monkeypatch):
    """The panel trusts only its proxy (here: the test client on 127.0.0.1); a staged secret
    change needs the owner's code (here: 123456); the phone's file is never the host's real one."""
    monkeypatch.setattr(app, "TRUSTED_PROXY", "127.0.0.1")
    monkeypatch.setattr(apply_mod, "code_ok", lambda c: (c == CODE, "totp" if c == CODE else "wrong code"))
    monkeypatch.setattr(apply_mod, "APP_STAGED", str(tmp_path_factory.mktemp("state") / "app-staged-secrets.json"))


# ---------------------------------------------------------------- panel fixtures
@pytest.fixture
def panel(tmp_path, monkeypatch):
    for attr, fn in [("STATUS_FILE", "status.json"), ("SCHEMA_FILE", "schema.json"),
                     ("STAGED_FILE", "staged.json"), ("APPLY_FLAG", "apply.request"),
                     ("AUDIT_FILE", "audit.log"), ("OAUTH_CONFIG_FILE", "oauth-config.json"),
                     ("ACCOUNTS_FILE", "google-accounts.json"),
                     ("OAUTH_REQ_FILE", "oauth-request.json"),
                     ("OAUTH_PENDING_FILE", "oauth-pending.json"), ("HANDOFF_FILE", "google-handoff.json")]:
        monkeypatch.setattr(app, attr, str(tmp_path / fn))
    (tmp_path / "status.json").write_text("{}")
    (tmp_path / "schema.json").write_text("{}")
    return tmp_path


@pytest.fixture
def server(panel):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", panel
    httpd.shutdown()
    t.join(timeout=2)


def _get(base, path):
    """GET without following redirects; returns the response (any status)."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        return opener.open(base + path, timeout=5)
    except urllib.error.HTTPError as e:
        return e


def _write_cfg(data_dir, client_id="cid-123"):
    (data_dir / "oauth-config.json").write_text(json.dumps(
        {"client_id": client_id,
         "redirect_uri": "https://bot.example.com/secure/secrets/oauth/google/callback"}))


# ---------------------------------------------------------------- panel: start
def test_start_without_config_400(server):
    base, _ = server
    assert _get(base, "/?oauth=start&label=personal").code == 400


def test_start_bad_label_400(server):
    base, data = server
    _write_cfg(data)
    assert _get(base, "/?oauth=start&label=BAD..label").code == 400


def test_start_redirects_to_google_with_pkce(server):
    base, data = server
    _write_cfg(data)
    r = _get(base, "/?oauth=start&label=personal")
    assert r.code == 303
    loc = r.headers["Location"]
    assert loc.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)
    assert q["client_id"] == ["cid-123"]
    assert q["code_challenge_method"] == ["S256"]
    assert q["access_type"] == ["offline"]
    assert "calendar.readonly" in q["scope"][0]
    state = q["state"][0]
    assert app._pending_load()[state]["label"] == "personal"   # file-backed: survives redeploys


# ---------------------------------------------------------------- panel: callback
def test_callback_bad_state_403(server):
    base, _ = server
    assert _get(base, "/oauth/google/callback?code=x&state=nope").code == 403


def test_an_apps_sign_in_answered_here_goes_on_to_the_suslik_server(server):
    """The owner's client knows only this callback: the connector names the state it issued (HANDOFF_FILE), and the
    panel sends Google's answer on, unchanged, to the server's own callback on this origin, once. The panel's own
    flow is untouched; other states, stale entries and other targets stay refused."""
    import time as _t
    base, data = server
    to = "/secure/suslik-app/api/v1/connect/google/callback"
    (data / "google-handoff.json").write_text(json.dumps({
        "s" * 32: {"to": to, "at": _t.time()}, "o" * 32: {"to": to, "at": _t.time() - 3600},
        "e" * 32: {"to": "https://evil.example/api/v1/connect/google/callback", "at": _t.time()},
        "p" * 32: {"to": "//evil.example/api/v1/connect/google/callback", "at": _t.time()}}))
    r = _get(base, f"/oauth/google/callback?state={'s' * 32}&code=4/abc&scope=openid+email&authuser=0")
    assert r.code == 303
    loc = urllib.parse.urlsplit(r.headers["Location"])
    assert loc.path == to and not loc.netloc
    assert urllib.parse.parse_qs(loc.query) == {"state": ["s" * 32], "code": ["4/abc"]}
    assert _get(base, f"/oauth/google/callback?state={'s' * 32}&code=4/abc").code == 403, "once"
    for st in ("o" * 32, "e" * 32, "p" * 32, "z" * 32):
        assert _get(base, f"/oauth/google/callback?state={st}&code=4/abc").code == 403
    assert not (data / "oauth-request.json").exists(), "the panel's own link flow staged nothing"
    r = _get(base, f"/oauth/google/callback?state={'s' * 31}x&error=access_denied")
    assert r.code == 403


def test_a_cancelled_apps_sign_in_goes_on_too(server):
    import time as _t
    base, data = server
    (data / "google-handoff.json").write_text(json.dumps({"c" * 32: {"to": "/api/v1/connect/google/callback", "at": _t.time()}}))
    r = _get(base, f"/oauth/google/callback?state={'c' * 32}&error=access_denied")
    assert r.code == 303 and r.headers["Location"] == f"/api/v1/connect/google/callback?state={'c' * 32}&error=access_denied"


def test_full_dance_stages_request_for_host(server):
    base, data = server
    _write_cfg(data)
    loc = _get(base, "/?oauth=start&label=work").headers["Location"]
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)["state"][0]
    r = _get(base, f"/oauth/google/callback?code=auth-code-42&state={state}")
    assert r.code == 303 and "linking=work" in r.headers["Location"]
    req = json.loads((data / "oauth-request.json").read_text())
    assert req["label"] == "work" and req["code"] == "auth-code-42"
    assert req["verifier"] and req["redirect_uri"].endswith("/oauth/google/callback")
    mode = stat.S_IMODE(os.stat(data / "oauth-request.json").st_mode)
    assert mode == 0o600
    assert (data / "apply.request").exists()
    assert state not in app._pending_load()         # single-use


def test_callback_consent_denied_redirects_with_error(server):
    base, data = server
    _write_cfg(data)
    loc = _get(base, "/?oauth=start&label=p2").headers["Location"]
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)["state"][0]
    r = _get(base, f"/oauth/google/callback?error=access_denied&state={state}")
    assert r.code == 303 and "oauth_error=access_denied" in r.headers["Location"]
    assert not (data / "oauth-request.json").exists()


def test_accounts_listed_on_page(server):
    base, data = server
    _write_cfg(data)
    (data / "google-accounts.json").write_text(json.dumps(
        {"personal": {"email": "alex@example.com", "linked_at": 1750000000}}))
    (data / "status.json").write_text(json.dumps(
        {"GOOGLE_REFRESH_TOKEN_PERSONAL": {"set": True, "preview": "ab12"}}))
    html_body = _get(base, "/").read().decode()
    assert "alex@example.com" in html_body
    assert "linked" in html_body
    assert "Connect Google account" in html_body


def test_unlink_button_stages_clear(server):
    base, data = server
    _write_cfg(data)
    (data / "google-accounts.json").write_text(json.dumps(
        {"personal": {"email": "alex@example.com", "linked_at": 1}}))
    # fetch the page to get a CSRF cookie+token pair
    import http.cookiejar
    jar = http.cookiejar.CookieJar()
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar), NoRedirect)
    page = opener.open(base + "/", timeout=5).read().decode()
    assert "Unlink" in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    body = urllib.parse.urlencode({"csrf": csrf, "unlink__personal": "1"}).encode()
    try:
        r = opener.open(urllib.request.Request(base + "/", data=body), timeout=5)
    except urllib.error.HTTPError as e:
        r = e
    assert r.code == 303
    staged = json.loads((data / "staged.json").read_text())
    assert staged["changes"] == {"GOOGLE_REFRESH_TOKEN_PERSONAL": None}
    assert (data / "apply.request").exists()


# ---------------------------------------------------------------- host: exchange
def _fake_jwt(payload: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"eyJhbGciOiJSUzI1NiJ9.{body}.sig"


class _FakeResp:
    def __init__(self, payload):
        self._data = json.dumps(payload).encode()

    def read(self, *a):
        return self._data

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TestHostExchange:
    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        data = tmp_path / "data"
        data.mkdir()
        data.chmod(0o700)          # F-040: apply-staged-secrets refuses a group/world-writable data dir
        secrets = tmp_path / "secrets.env"
        secrets.write_text("GOOGLE_OAUTH_CLIENT_ID=cid\nGOOGLE_OAUTH_CLIENT_SECRET=csec\n")
        for attr, val in [("SECRETS", secrets), ("DATA", data),
                          ("STAGED", data / "staged.json"), ("APPLY_FLAG", data / "apply.request"),
                          ("AUDIT", data / "audit.log"), ("OAUTH_REQ", data / "oauth-request.json"),
                          ("ACCOUNTS", data / "google-accounts.json")]:
            monkeypatch.setattr(apply_mod, attr, str(val))
        calls = []
        monkeypatch.setattr(apply_mod.subprocess, "run",
                            lambda *a, **k: calls.append(a) or
                            apply_mod.subprocess.CompletedProcess(a, 0, stdout="", stderr=""))
        return data, secrets, calls

    def _stage(self, data):
        (data / "oauth-request.json").write_text(json.dumps(
            {"label": "personal", "code": "c42", "verifier": "v",
             "redirect_uri": "https://bot.example.com/secure/secrets/oauth/google/callback",
             "ts": 1}))
        (data / "apply.request").write_text("1")

    def test_exchange_links_account_and_reloads_gateway(self, env, monkeypatch):
        data, secrets, calls = env
        self._stage(data)
        seen = []

        def fake_urlopen(req, timeout=0):
            seen.append(req.full_url)
            return _FakeResp({"refresh_token": "rtok-99", "access_token": "a",
                              "id_token": _fake_jwt({"email": "alex@mail.example"})})

        monkeypatch.setattr(apply_mod.urllib.request, "urlopen", fake_urlopen)
        apply_mod.main()
        env_text = secrets.read_text()
        assert "GOOGLE_REFRESH_TOKEN_PERSONAL=rtok-99" in env_text
        acc = json.loads((data / "google-accounts.json").read_text())
        assert acc["personal"]["email"] == "alex@mail.example"
        assert not (data / "oauth-request.json").exists()       # consumed
        assert not (data / "apply.request").exists()            # sentinel cleared
        assert seen == [apply_mod.TOKEN_URL]
        # linking now RECREATES the gateway so the bot's env sees the new GOOGLE_REFRESH_TOKEN
        assert any("bash" in str(c) and "sync" in str(c).lower() for c in calls)
        audit = (data / "audit.log").read_text()
        assert "oauth_linked" in audit and "rtok-99" not in audit  # token value never logged

    def test_no_refresh_token_means_no_write(self, env, monkeypatch):
        data, secrets, _ = env
        self._stage(data)
        monkeypatch.setattr(apply_mod.urllib.request, "urlopen",
                            lambda req, timeout=0: _FakeResp({"access_token": "a"}))
        apply_mod.main()
        assert "GOOGLE_REFRESH_TOKEN" not in secrets.read_text()
        assert "oauth_error" in (data / "audit.log").read_text()

    def test_clear_revokes_and_unlists(self, env, monkeypatch):
        data, secrets, _ = env
        secrets.write_text(secrets.read_text() + "GOOGLE_REFRESH_TOKEN_WORK=oldtok\n")
        (data / "google-accounts.json").write_text(json.dumps(
            {"work": {"email": "w@x.y", "linked_at": 1}}))
        (data / "staged.json").write_text(json.dumps({"code": CODE, "changes": {"GOOGLE_REFRESH_TOKEN_WORK": None}}))
        (data / "apply.request").write_text("1")
        revoked = []

        def fake_urlopen(req, timeout=0):
            revoked.append((req.full_url, req.data.decode()))
            return _FakeResp({})

        monkeypatch.setattr(apply_mod.urllib.request, "urlopen", fake_urlopen)
        apply_mod.main()
        assert "GOOGLE_REFRESH_TOKEN_WORK" not in secrets.read_text()
        assert json.loads((data / "google-accounts.json").read_text()) == {}
        assert revoked and revoked[0][0] == apply_mod.REVOKE_URL
        assert "token=oldtok" in revoked[0][1]

    def test_email_from_id_token(self):
        assert apply_mod._email_from_id_token(_fake_jwt({"email": "a@b.c"})) == "a@b.c"
        assert apply_mod._email_from_id_token("garbage") == ""


# ---------------------------------------------------------------- calendar export core
def test_event_record_normalizes():
    ev = {"id": "e1", "summary": "  Standup ", "status": "confirmed",
          "start": {"dateTime": "2021-03-14T10:00:00+01:00"},
          "end": {"dateTime": "2021-03-14T10:30:00+01:00"},
          "location": " Office ",
          "organizer": {"email": "boss@x.y"},
          "attendees": [{"email": "b@x.y"}, {"email": "a@x.y"},
                        {"email": "room@x.y", "resource": True}],
          "description": "x" * 1000}
    r = cal.event_record("personal", "Work", ev)
    assert r["summary"] == "Standup" and r["all_day"] is False
    assert r["attendees"] == ["a@x.y", "b@x.y"]                 # sorted, resources dropped
    assert len(r["description"]) == cal.MAX_DESC
    assert cal.day_key(r) == "2021-03-14"


def test_event_record_all_day():
    r = cal.event_record("p", "C", {"id": "e", "start": {"date": "2020-01-02"},
                                    "end": {"date": "2020-01-03"}})
    assert r["all_day"] is True and cal.day_key(r) == "2020-01-02"


# ---------------------------------------------------------------- google-actions skill core
def _ns(**kw):
    import argparse
    base = dict(title="T", start="2026-06-12T15:00:00", end="2026-06-12T16:00:00",
                description="", location="", attendees="", tz="Europe/Berlin")
    base.update(kw)
    return argparse.Namespace(**base)


def test_event_body_timed_uses_tz():
    b = gact.build_event_body(_ns())
    assert b["start"] == {"dateTime": "2026-06-12T15:00:00", "timeZone": "Europe/Berlin"}
    assert b["summary"] == "T" and "attendees" not in b


def test_event_body_all_day_and_attendees():
    b = gact.build_event_body(_ns(start="2026-06-12", end="2026-06-13",
                                  attendees="a@b.c, d@e.f"))
    assert b["start"] == {"date": "2026-06-12"}
    assert b["attendees"] == [{"email": "a@b.c"}, {"email": "d@e.f"}]


def test_draft_raw_roundtrip_never_padded():
    raw = gact.build_draft_raw("to@x.y", "Тема", "Привет!\nBody line.", cc="cc@x.y")
    assert "=" not in raw                                # base64url, padding stripped
    decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace")
    assert "To: to@x.y" in decoded and "Cc: cc@x.y" in decoded
    assert "Body line." in decoded


def test_linked_accounts_from_env(monkeypatch):
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN_PERSONAL", "t1")
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN_WORK", "t2")
    accs = gact.linked_accounts()
    assert accs["personal"] == "t1" and accs["work"] == "t2"


def test_render_day_contains_events_sorted():
    recs = [cal.event_record("p", "C", {"id": "2", "summary": "Later",
                                        "start": {"dateTime": "2021-03-14T15:00:00Z"},
                                        "end": {"dateTime": "2021-03-14T16:00:00Z"}}),
            cal.event_record("p", "C", {"id": "1", "summary": "Earlier",
                                        "start": {"dateTime": "2021-03-14T09:00:00Z"},
                                        "end": {"dateTime": "2021-03-14T10:00:00Z"}})]
    md = cal.render_day("2021-03-14", recs)
    assert md.startswith("# 2021-03-14 — Calendar")
    assert md.index("Earlier") < md.index("Later")
    assert "09:00–10:00" in md


def test_calendar_export_skips_googles_generated_calendars_by_id_not_name():
    assert cal.generated_calendar({"id": "en.usa#holiday@group.v.calendar.google.com", "summary": "Jours fériés"})
    assert cal.generated_calendar({"id": "addressbook#contacts@group.v.calendar.google.com"})
    assert not cal.generated_calendar({"id": "owner@example.com", "summary": "Holidays"})
    assert not cal.generated_calendar({"id": "abc123@group.calendar.google.com"})   # a calendar someone made
    assert not cal.generated_calendar({})


def test_dedupe_keeps_one_record_per_event_across_calendars_and_accounts():
    inv = {"id": "e1", "iCalUID": "u1@google.com", "start": {"dateTime": "2026-11-28T10:00:00Z"}, "end": {}}
    recs = [cal.event_record("studio", "B", inv), cal.event_record("office", "S", {**inv, "id": "other-id"}),
            cal.event_record("office", "S", {**inv, "start": {"dateTime": "2026-12-05T10:00:00Z"}}),
            cal.event_record("home", "P", {"id": "e2", "start": {"date": "2026-11-28"}, "end": {}})]
    out = cal.dedupe(recs)
    assert [(r["account"], r["start"]) for r in out] == [
        ("studio", "2026-11-28T10:00:00Z"), ("office", "2026-12-05T10:00:00Z"), ("home", "2026-11-28")]
    assert out[0]["also_in"] == ["office/S"] and "also_in" not in out[1]
