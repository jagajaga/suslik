# SPDX-License-Identifier: AGPL-3.0-only
"""Slack, read-only, through Slack's MCP server: the app manifest, the panel's consent dance,
the host's code exchange and token files, the proxy route, and that linking never restarts
the gateway. No network: Slack's endpoints and docker-compose are stubbed."""
import base64
import hashlib
import http.cookiejar
import importlib.util
import json
import os
import re
import stat
import sys
import threading
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
import yaml

os.environ["PANEL_INSECURE_COOKIE"] = "1"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import slack_mcp  # noqa: E402
sys.path.insert(0, ROOT)
from selfadmin import appops, secret_formats  # noqa: E402


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


app = _load("secrets-panel/app.py", "panel_app_slack")
apply_mod = _load("scripts/apply-staged-secrets.py", "apply_mod_slack")
refresh_mod = _load("scripts/refresh-secrets-status.py", "refresh_mod_slack")

REDIRECT = "https://panel.example/secure/secrets/oauth/slack/callback"
TOKEN = "xoxp-1111-2222-3333-abcdefabcdef"
SECRET = "s3cr3t-client-secret-value"


# ------------------------------------------------------------------ manifest / scopes
# https://mcp.slack.com/.well-known/oauth-protected-resource, scopes_supported, 2026-11-18
SLACK_MCP_SCOPES = {
    "canvases:read", "canvases:write", "channels:history", "channels:read", "channels:write", "chat:write",
    "emoji:read", "files:read", "files:write", "groups:history", "groups:read", "groups:write", "im:history",
    "im:read", "im:write", "lists:read", "lists:write", "mpim:history", "mpim:read", "mpim:write",
    "reactions:read", "reactions:write", "search:read.files", "search:read.im", "search:read.mpim",
    "search:read.private", "search:read.public", "search:read.users", "users:read", "users:read.email"}


def test_manifest_asks_for_every_mcp_user_scope_read_and_write_with_mcp_on_and_no_rotation():
    m = slack_mcp.manifest(REDIRECT)
    assert m["oauth_config"]["redirect_urls"] == [REDIRECT]
    user = m["oauth_config"]["scopes"]["user"]
    assert "bot" not in m["oauth_config"]["scopes"] and "features" not in m
    assert set(user) == SLACK_MCP_SCOPES and len(user) == len(set(user))
    # owner: "slack must be r/w" — send/reply/DM, react, canvases, uploads, schedule
    for write in ("chat:write", "reactions:write", "files:write", "canvases:write", "lists:write",
                  "im:write", "mpim:write", "channels:write", "groups:write"):
        assert write in user and write in slack_mcp.WRITE_SCOPES
    assert not set(slack_mcp.READ_SCOPES) & set(slack_mcp.WRITE_SCOPES)
    assert m["settings"]["is_mcp_enabled"] is True
    assert m["settings"]["token_rotation_enabled"] is False


def test_create_app_link_carries_exactly_the_manifest():
    link = slack_mcp.create_app_link(REDIRECT)
    assert link.startswith("https://api.slack.com/apps?new_app=1&manifest_json=")
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)
    assert json.loads(q["manifest_json"][0]) == slack_mcp.manifest(REDIRECT)


def test_the_gateway_filter_exposes_the_write_tools_too():
    import fnmatch
    tools = ["slack_send_message", "slack_send_message_draft", "slack_schedule_message",
             "slack_add_reaction", "slack_create_canvas", "slack_update_canvas", "slack_create_conversation",
             "slack_get_file_upload_url", "slack_complete_file_upload", "slack_add_list_record",
             "slack_create_list", "slack_update_list", "slack_update_list_record",
             "slack_search_public_and_private", "slack_read_thread", "slack_read_channel",
             "slack_list_user_channels", "slack_read_user_profile", "slack_search_users"]
    cfg = slack_mcp.server_config("work")
    assert cfg["url"] == "http://slack-mcp-proxy:8000/work/mcp" and cfg["transport"] == "streamable-http"
    assert cfg["enabled"] is False and "headers" not in cfg and "auth" not in cfg   # no credential here
    shown = {t for t in tools if any(fnmatch.fnmatch(t, g) for g in cfg["toolFilter"]["include"])}
    assert shown == set(tools)


def test_the_skill_says_sending_needs_his_approval_and_reactions_do_not():
    skill = open(os.path.join(ROOT, "openclaw", "skills", "slack", "SKILL.md"), encoding="utf-8").read()
    assert skill.startswith("---\nname: slack\n")
    writing = skill[skill.index("## Writing"):skill.index("## When it does not work")]
    assert "suslik_card" in writing and "**Send**" in writing and "**Edit**" in writing
    assert "exact text" in writing and "destination" in writing
    assert "his own latest message" in writing                  # the only way around the card
    assert "Reactions" in writing and "no card needed" in writing
    assert "Never on your own initiative" in writing
    for tool in ("slack_send_message", "slack_schedule_message", "slack_create_conversation"):
        assert tool in writing


def test_labels_come_from_client_id_keys():
    sec = {"SLACK_CLIENT_ID_WORK": " 123.456 ", "SLACK_CLIENT_SECRET_WORK": SECRET,
           "SLACK_CLIENT_ID_BAD-ONE": "x", "OTHER": "y", "SLACK_CLIENT_ID_HOME": ""}
    assert slack_mcp.labels_in(sec) == {"work": "123.456", "home": ""}


# ------------------------------------------------------------------ host: exchange and files
@pytest.fixture
def slack_post(monkeypatch):
    calls = []

    def fake(url, form, basic=None, bearer=""):
        calls.append({"url": url, "form": form, "basic": basic, "bearer": bearer})
        if url == slack_mcp.TOKEN_URL:
            if form.get("code") == "bad":
                return {"ok": False, "error": "invalid_code"}
            return {"ok": True, "access_token": TOKEN, "token_type": "user", "scope": ",".join(slack_mcp.SCOPES),
                    "authed_user": {"id": "U1"}, "team": {"id": "T1", "name": "Work"}}
        return {"ok": True}
    monkeypatch.setattr(slack_mcp, "_post", fake)
    return calls


SECRETS = {"SLACK_CLIENT_ID_WORK": "123.456", "SLACK_CLIENT_SECRET_WORK": SECRET}
REQ = {"label": "work", "code": "c0de", "verifier": "v" * 60, "redirect_uri": REDIRECT}


def test_link_exchanges_with_basic_auth_and_pkce_and_stores_private_files(tmp_path, slack_post):
    d = str(tmp_path / "slack")
    meta = slack_mcp.link(dict(REQ), SECRETS, d)
    call = slack_post[0]
    assert call["url"] == slack_mcp.TOKEN_URL
    assert call["basic"] == ("123.456", SECRET)
    assert call["form"]["code_verifier"] == REQ["verifier"]
    assert call["form"]["redirect_uri"] == REDIRECT
    assert SECRET not in json.dumps(call["form"])                # never in the body
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700
    for ext in ("token", "json", "caddy"):
        assert stat.S_IMODE(os.stat(os.path.join(d, f"work.{ext}")).st_mode) == 0o600
    assert open(os.path.join(d, "work.token")).read() == TOKEN    # no newline
    assert open(os.path.join(d, "work.caddy")).read() == "import slack_workspace work\n"
    assert meta["team"] == "Work" and TOKEN not in json.dumps(meta)
    assert set(meta["write_scopes"]) == set(slack_mcp.WRITE_SCOPES)
    pub = slack_mcp.public_meta(d)
    assert set(pub) == {"work"} and TOKEN not in json.dumps(pub) and "refresh_token" not in pub["work"]


def test_link_refuses_without_keys_or_a_good_code_and_never_says_the_secret(tmp_path, slack_post):
    d = str(tmp_path / "slack")
    with pytest.raises(ValueError) as e:
        slack_mcp.link(dict(REQ), {"SLACK_CLIENT_ID_WORK": "123.456"}, d)
    assert "SLACK_CLIENT_SECRET_WORK" in str(e.value)
    with pytest.raises(ValueError) as e:
        slack_mcp.link({**REQ, "code": "bad"}, SECRETS, d)
    assert "invalid_code" in str(e.value) and SECRET not in str(e.value)
    with pytest.raises(ValueError):
        slack_mcp.link({**REQ, "label": "../x"}, SECRETS, d)
    assert not os.path.exists(os.path.join(d, "work.token"))


def test_a_token_that_is_not_a_slack_user_token_is_not_stored(tmp_path):
    with pytest.raises(ValueError):
        slack_mcp.save("work", {"ok": True, "access_token": "Bearer evil\nimport x"}, str(tmp_path))
    assert not os.listdir(tmp_path)


def test_unlink_revokes_and_removes(tmp_path, slack_post):
    d = str(tmp_path / "slack")
    slack_mcp.link(dict(REQ), SECRETS, d)
    assert slack_mcp.unlink("work", d)
    assert slack_post[-1]["url"] == slack_mcp.REVOKE_URL and slack_post[-1]["bearer"] == TOKEN
    assert os.listdir(d) == []
    assert not slack_mcp.unlink("work", d)


# ------------------------------------------------------------------ host: the applier
@pytest.fixture
def host(tmp_path, monkeypatch, slack_post):
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    state = tmp_path / "state"
    monkeypatch.setenv("MYBOT_STATE_DIR", str(state))
    secrets = tmp_path / "secrets.env"
    secrets.write_text("SLACK_CLIENT_ID_WORK=123.456\nSLACK_CLIENT_SECRET_WORK=" + SECRET + "\nOTHER=1\n")
    for attr, val in [("DATA", str(data)), ("SECRETS", str(secrets)), ("STAGED", str(data / "staged.json")),
                      ("APPLY_FLAG", str(data / "apply.request")), ("AUDIT", str(data / "audit.log")),
                      ("OAUTH_REQ", str(data / "oauth-request.json")), ("SLACK_REQ", str(data / "slack-oauth-request.json")),
                      ("SLACK_WS", str(data / "slack-workspaces.json")),
                      ("SLACK_RESULT", str(data / "slack-result.json")),
                      ("APP_STAGED", str(tmp_path / "app-staged.json"))]:
        monkeypatch.setattr(apply_mod, attr, val)
    events = []
    monkeypatch.setattr(apply_mod, "_reload_gateway", lambda: events.append("gateway"))
    monkeypatch.setattr(apply_mod, "_refresh_status", lambda: events.append("status"))
    monkeypatch.setattr(apply_mod, "code_ok", lambda c: (c == "123456", "totp"))
    monkeypatch.setattr(slack_mcp, "restart_proxy", lambda root=None: events.append("proxy") or True)
    monkeypatch.setattr(slack_mcp, "set_server", lambda label, on, root=None: events.append(f"mcp:{label}:{on}") or True)
    monkeypatch.setattr(slack_mcp, "check", lambda label, root=None: ["slack_search_public", "slack_read_thread"])
    return data, state, events


def test_a_staged_slack_consent_links_without_restarting_the_gateway(host):
    data, state, events = host
    (data / "slack-oauth-request.json").write_text(json.dumps(REQ))
    (data / "apply.request").write_text("1")
    apply_mod._run()
    assert events == ["proxy", "mcp:work:True"]
    assert not (data / "slack-oauth-request.json").exists()
    assert (state / "slack" / "work.token").read_text() == TOKEN
    ws = json.loads((data / "slack-workspaces.json").read_text())
    assert ws["work"]["team"] == "Work" and TOKEN not in json.dumps(ws)
    log = (data / "audit.log").read_text()
    assert "slack_linked" in log and "work 2 tools" in log and TOKEN not in log and SECRET not in log


def test_a_failed_slack_exchange_is_audited_and_consumed(host):
    data, state, events = host
    (data / "slack-oauth-request.json").write_text(json.dumps({**REQ, "code": "bad"}))
    apply_mod._run()
    assert events == [] and not (data / "slack-oauth-request.json").exists()
    assert "slack_error" in (data / "audit.log").read_text()
    assert not (state / "slack" / "work.token").exists()


def test_setting_only_slack_app_keys_does_not_restart_the_gateway(host):
    data, _, events = host
    (data / "staged.json").write_text(json.dumps({"changes": {"SLACK_CLIENT_SECRET_WORK": "f" * 32}, "code": "123456"}))
    apply_mod._run()
    assert "gateway" not in events and "status" in events
    events.clear()
    (data / "staged.json").write_text(json.dumps({"changes": {"SLACK_CLIENT_ID_WORK": "9.9", "OTHER": "2"},
                                                  "code": "123456"}))
    apply_mod._run()
    assert "gateway" in events


def test_pending_sees_a_slack_request(host):
    data, _, _ = host
    assert not apply_mod.pending()
    (data / "slack-oauth-request.json").write_text("{}")
    assert apply_mod.pending()


def test_status_publishes_slack_labels_client_ids_and_scope_but_no_secret(tmp_path, monkeypatch):
    data = tmp_path / "data"
    secrets = tmp_path / "secrets.env"
    secrets.write_text(f"SLACK_CLIENT_ID_WORK=123.456\nSLACK_CLIENT_SECRET_WORK={SECRET}\n")
    template = tmp_path / "t.env"
    template.write_text("# x\nA=\n")
    monkeypatch.setattr(refresh_mod, "DATA", str(data))
    monkeypatch.setattr(refresh_mod, "SECRETS", str(secrets))
    monkeypatch.setattr(refresh_mod, "TEMPLATE", str(template))
    monkeypatch.setenv("PANEL_OAUTH_REDIRECT", "https://panel.example/secure/secrets/oauth/google/callback")
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path / "state"))
    refresh_mod.main()
    cfg = json.loads((data / "slack-oauth-config.json").read_text())
    assert cfg["redirect_uri"] == REDIRECT and cfg["scope"] == ",".join(slack_mcp.SCOPES)
    assert cfg["workspaces"] == {"work": "123.456"} and cfg["labels"] == ["work"]
    assert cfg["create_app_url"] == slack_mcp.create_app_link(REDIRECT)
    schema = json.loads((data / "schema.json").read_text())
    status = json.loads((data / "status.json").read_text())
    assert "Client Secret" in schema["SLACK_CLIENT_SECRET_WORK"]["description"]
    assert "User OAuth Token" in schema["SLACK_USER_TOKEN_WORK"]["description"]
    assert status["SLACK_USER_TOKEN_WORK"] == {"set": False, "preview": ""}
    for f in data.iterdir():
        assert SECRET not in f.read_text()


# ------------------------------------------------------------------ panel
@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "TRUSTED_PROXY", "127.0.0.1")
    for attr, fn in [("STATUS_FILE", "status.json"), ("SCHEMA_FILE", "schema.json"),
                     ("STAGED_FILE", "staged.json"), ("APPLY_FLAG", "apply.request"),
                     ("AUDIT_FILE", "audit.log"), ("OAUTH_CONFIG_FILE", "oauth-config.json"),
                     ("ACCOUNTS_FILE", "google-accounts.json"), ("OAUTH_REQ_FILE", "oauth-request.json"),
                     ("OAUTH_PENDING_FILE", "oauth-pending.json"), ("SLACK_CONFIG_FILE", "slack-oauth-config.json"),
                     ("SLACK_WS_FILE", "slack-workspaces.json"), ("SLACK_REQ_FILE", "slack-oauth-request.json"),
                     ("SLACK_RESULT_FILE", "slack-result.json")]:
        monkeypatch.setattr(app, attr, str(tmp_path / fn))
    (tmp_path / "status.json").write_text(json.dumps({"SLACK_CLIENT_SECRET_WORK": {"set": True, "preview": "alue"}}))
    (tmp_path / "schema.json").write_text("{}")
    (tmp_path / "oauth-config.json").write_text(json.dumps({"client_id": "g", "redirect_uri": "https://x/g"}))
    (tmp_path / "slack-oauth-config.json").write_text(json.dumps(
        {"redirect_uri": REDIRECT, "scope": ",".join(slack_mcp.SCOPES), "workspaces": {"work": "123.456"}}))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", tmp_path
    httpd.shutdown()
    t.join(timeout=2)


def _get(base, path):
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    try:
        return urllib.request.build_opener(NoRedirect).open(base + path)
    except urllib.error.HTTPError as e:
        return e


def _start(base):
    r = _get(base, "/?oauth=start&provider=slack&label=work")
    assert r.status == 303
    loc = urllib.parse.urlsplit(r.headers["Location"])
    return loc, {k: v[0] for k, v in urllib.parse.parse_qs(loc.query).items()}


def test_connect_redirects_to_slack_user_consent_with_pkce(server):
    base, d = server
    loc, q = _start(base)
    assert f"{loc.scheme}://{loc.netloc}{loc.path}" == slack_mcp.AUTHORIZE_URL
    assert q["client_id"] == "123.456" and q["redirect_uri"] == REDIRECT
    assert q["scope"] == ",".join(slack_mcp.SCOPES) and q["code_challenge_method"] == "S256"
    pend = json.loads((d / "oauth-pending.json").read_text())[q["state"]]
    assert pend["provider"] == "slack" and pend["label"] == "work"
    want = base64.urlsafe_b64encode(hashlib.sha256(pend["verifier"].encode()).digest()).rstrip(b"=").decode()
    assert q["code_challenge"] == want


def test_connect_for_an_unknown_label_is_refused(server):
    base, _ = server
    assert _get(base, "/?oauth=start&provider=slack&label=nope").status == 400


def test_callback_stages_the_code_for_the_host_once(server):
    base, d = server
    _, q = _start(base)
    r = _get(base, f"/oauth/slack/callback?code=abc&state={q['state']}")
    assert r.status == 303 and "slack_linking=work" in r.headers["Location"]
    staged = json.loads((d / "slack-oauth-request.json").read_text())
    assert staged["label"] == "work" and staged["code"] == "abc" and staged["redirect_uri"] == REDIRECT
    assert len(staged["verifier"]) >= 43
    assert stat.S_IMODE(os.stat(d / "slack-oauth-request.json").st_mode) == 0o600
    assert (d / "apply.request").exists()
    assert _get(base, f"/oauth/slack/callback?code=abc&state={q['state']}").status == 403   # replay


def test_a_slack_state_is_not_accepted_by_the_google_callback_or_the_reverse(server):
    base, d = server
    _, q = _start(base)
    assert _get(base, f"/oauth/google/callback?code=abc&state={q['state']}").status == 403
    assert not (d / "oauth-request.json").exists()
    r = _get(base, "/?oauth=start&label=home")                       # a Google start
    gstate = urllib.parse.parse_qs(urllib.parse.urlsplit(r.headers["Location"]).query)["state"][0]
    assert _get(base, f"/oauth/slack/callback?code=abc&state={gstate}").status == 403
    assert not (d / "slack-oauth-request.json").exists()


def test_a_refused_consent_stages_nothing(server):
    base, d = server
    _, q = _start(base)
    r = _get(base, f"/oauth/slack/callback?error=access_denied&state={q['state']}")
    assert r.status == 303 and "slack_error=access_denied" in r.headers["Location"]
    assert not (d / "slack-oauth-request.json").exists()


def test_the_slack_page_shows_its_card_and_two_keys_and_no_secret(server):
    base, d = server
    page = _get(base, "/?slack=work").read().decode()
    assert "Connect through Slack sign-in" in page and "SLACK_CLIENT_ID_WORK" in page
    assert "SLACK_CLIENT_SECRET_WORK" in page and "SLACK_USER_TOKEN_WORK" in page
    assert "GOOGLE" not in page
    (d / "slack-workspaces.json").write_text(json.dumps({"work": {"team": "Work", "linked_at": 1, "scopes": ["a"]}}))
    page = _get(base, "/").read().decode()
    assert "linked" in page and "Re-link" in page and SECRET not in page


def test_the_panel_answers_slack_only_through_its_proxy(server, monkeypatch):
    base, _ = server
    monkeypatch.setattr(app, "TRUSTED_PROXY", "proxy.invalid")
    assert _get(base, "/oauth/slack/callback?code=a&state=b").status == 403


# ------------------------------------------------------------------ proxy and compose
def test_proxy_routes_only_linked_workspaces_with_the_token_file():
    caddy = open(os.path.join(ROOT, "slack", "proxy.Caddyfile")).read()
    assert "(slack_workspace)" in caddy and "import /run/slack/*.caddy" in caddy
    assert 'Authorization "Bearer {file./run/slack/{args[0]}.token}"' in caddy
    assert "reverse_proxy https://mcp.slack.com" in caddy and "flush_interval -1" in caddy
    assert "admin off" in caddy


def test_proxy_service_reads_only_the_token_dir_and_no_secrets_file():
    path = os.path.join(ROOT, "docker-compose.stack.yml")
    if not os.path.exists(path):
        pytest.skip("the older layout's compose file, the only one with the Slack proxy, is not in this tree")
    stack = yaml.safe_load(open(path))
    svc = stack["services"]["slack-mcp-proxy"]
    assert "env_file" not in svc and "ports" not in svc
    assert "no-new-privileges:true" in svc["security_opt"]
    assert all(v.endswith(":ro") for v in svc["volumes"])
    assert any(v.split(":")[1] == "/run/slack" for v in svc["volumes"])
    gw = stack["services"]["openclaw-gateway"]
    assert not any("slack" in str(v) for v in gw.get("volumes", []))


# ------------------------------------------------------------------ which value goes in which field
XOXP = "xoxp-1234567890-1234567890-1234567890123-" + "a" * 32          # 74 characters, like his
XAPP = "xapp-1-A0123456789-1234567890123-" + "b" * 64                  # an app-level token
FORMAT_CASES = [
    # key, value, ok, words the reason must contain
    ("SLACK_CLIENT_ID_WORK", "123.456", True, ()),
    ("SLACK_CLIENT_ID_WORK", XOXP, False, ("user token", "SLACK_USER_TOKEN_")),
    ("SLACK_CLIENT_ID_WORK", "abc", False, ("Client ID looks like",)),
    ("SLACK_CLIENT_SECRET_WORK", "0123456789abcdef0123456789abcdef", True, ()),
    ("SLACK_CLIENT_SECRET_WORK", XAPP, False, ("app-level token", "revoked", "SLACK_USER_TOKEN_")),
    ("SLACK_CLIENT_SECRET_WORK", "xoxb-1-2-abc", False, ("bot token",)),
    ("SLACK_CLIENT_SECRET_WORK", "0123", False, ("32 characters",)),
    ("SLACK_USER_TOKEN_WORK", XOXP, True, ()),
    ("SLACK_USER_TOKEN_WORK", XAPP, False, ("app-level token", "xoxp-")),
    ("SLACK_USER_TOKEN_WORK", "xoxp-short", False, ("not a whole",)),
    ("SLACK_USER_TOKEN_WORK", "123.456", False, ("starts with xoxp-",)),
    ("OPENAI_API_KEY", "sk-abc", True, ()),
    ("OPENAI_API_KEY", XOXP, False, ("user token",)),
    ("GOOGLE_OAUTH_CLIENT_ID", "1-abc.apps.googleusercontent.com", True, ()),
    ("GOOGLE_OAUTH_CLIENT_ID", "GOCSPX-abc", False, ("ends with .apps.googleusercontent.com",)),
    ("GOOGLE_OAUTH_CLIENT_SECRET", "GOCSPX-abc", True, ()),
    ("GOOGLE_OAUTH_CLIENT_SECRET", "1-abc.apps.googleusercontent.com", False, ("Client ID",)),
    ("GOOGLE_OAUTH_CLIENT_SECRET", "1//0abc", False, ("refresh token",)),
    ("DESK_LLM_API_KEY", "sk-ant-invented-0000", False, ("./install secret DESK_LLM_API_KEY",)),     # server only
]


@pytest.mark.parametrize("key,value,ok,words", FORMAT_CASES)
def test_values_are_checked_for_their_field_the_same_on_panel_and_host(key, value, ok, words):
    host, panel = secret_formats.problem(key, value), app.format_problem(key, value)
    assert host == panel
    assert (host == "") == ok
    for w in words:
        assert w in host
    assert value not in host                                     # never echoes the value


def _client(base):
    cj = http.cookiejar.CookieJar()

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj), NoRedirect)
    page = op.open(base + "/?slack=work").read().decode()
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)

    def post(fields):
        try:
            return op.open(urllib.request.Request(base + "/", data=urllib.parse.urlencode(
                {"csrf": csrf, "code": "123456", **fields}).encode()))
        except urllib.error.HTTPError as e:
            return e
    return page, post


def test_panel_refuses_a_token_in_the_client_id_field_and_says_where_it_goes(server):
    base, d = server
    _, post = _client(base)
    r = post({"val__SLACK_CLIENT_ID_WORK": XOXP})
    body = r.read().decode()
    assert r.status == 400 and "user token" in body and "SLACK_USER_TOKEN_" in body and XOXP not in body
    assert not (d / "staged.json").exists()


def test_panel_slack_page_leads_with_the_user_token_steps_and_stages_one_paste(server):
    base, d = server
    (d / "slack-oauth-config.json").write_text(json.dumps(
        {"redirect_uri": REDIRECT, "scope": "x", "workspaces": {}, "labels": ["work"],
         "create_app_url": "https://api.slack.com/apps?new_app=1&manifest_json=%7B%7D"}))
    page, post = _client(base)
    assert "Install to Workspace" in page and "User OAuth Token" in page and "xapp-" in page
    assert page.index("SLACK_USER_TOKEN_WORK") < page.index("SLACK_CLIENT_ID_WORK")
    assert "api.slack.com/apps?new_app=1" in page
    r = post({"val__SLACK_USER_TOKEN_WORK": " " + XOXP + " "})
    assert r.status == 303 and "slack=work" in r.headers["Location"] and "slack_saved=1" in r.headers["Location"]
    staged = json.loads((d / "staged.json").read_text())
    assert staged["changes"] == {"SLACK_USER_TOKEN_WORK": XOXP}
    assert XOXP not in (d / "audit.log").read_text()


def test_the_card_shows_the_hosts_outcome(server):
    base, d = server
    (d / "slack-result.json").write_text(json.dumps({"work": {"ok": False, "at": 1,
                                                              "message": "not linked: slack refused the token: invalid_auth"}}))
    page = _get(base, "/?slack=work").read().decode()
    assert "invalid_auth" in page


@pytest.fixture
def auth_test(monkeypatch):
    seen = []

    def fake(token):
        seen.append(token)
        if token.endswith("bad"):
            return {"ok": False, "error": "invalid_auth"}, []
        return ({"ok": True, "team": "Work", "user": "someone", "team_id": "T1", "user_id": "U1"},
                list(slack_mcp.SCOPES) + ["identify"])
    monkeypatch.setattr(slack_mcp, "auth_test", fake)
    return seen


def test_link_token_checks_with_slack_and_stores_like_the_consent_flow(tmp_path, auth_test):
    meta = slack_mcp.link_token("work", " " + XOXP + "\n", str(tmp_path))
    assert auth_test == [XOXP]
    assert (tmp_path / "work.token").read_text() == XOXP
    assert (tmp_path / "work.caddy").read_text() == "import slack_workspace work\n"
    assert meta["team"] == "Work" and meta["user"] == "someone" and len(meta["scopes"]) == 31
    assert slack_mcp.summary(meta) == "Slack «work» linked: Work/someone, 31 scopes, write: yes"
    assert slack_mcp.summary({"label": "r", "scopes": ["search:read.public"]}).endswith("1 scopes, write: no")
    with pytest.raises(ValueError) as e:
        slack_mcp.link_token("work", XOXP[:-3] + "bad", str(tmp_path / "x"))
    assert "invalid_auth" in str(e.value) and "xoxp" not in str(e.value)
    with pytest.raises(ValueError):
        slack_mcp.link_token("work", XAPP, str(tmp_path / "y"))
    assert len(auth_test) == 2                                  # the xapp never went to Slack


def test_host_links_a_pasted_user_token_without_secrets_env_or_a_restart(host, auth_test):
    data, state, events = host
    before = open(apply_mod.SECRETS).read()
    (data / "staged.json").write_text(json.dumps({"changes": {"SLACK_USER_TOKEN_WORK": XOXP}, "code": "123456"}))
    apply_mod._run()
    assert open(apply_mod.SECRETS).read() == before              # the token is not a secrets.env line
    assert (state / "slack" / "work.token").read_text() == XOXP
    assert "gateway" not in events and events[:2] == ["proxy", "mcp:work:True"]
    res = json.loads((data / "slack-result.json").read_text())["work"]
    assert res["ok"] and res["message"].startswith("Slack «work» linked: Work/someone, 31 scopes, write: yes")
    log = (data / "audit.log").read_text()
    assert "slack_linked" in log and XOXP not in log


def test_host_refuses_a_token_in_a_client_field_and_says_why_without_it(host):
    data, _, events = host
    before = open(apply_mod.SECRETS).read()
    (data / "staged.json").write_text(json.dumps({"changes": {"SLACK_CLIENT_ID_WORK": XOXP}, "code": "123456"}))
    with pytest.raises(SystemExit):
        apply_mod._run()
    assert open(apply_mod.SECRETS).read() == before and events == []
    log = (data / "audit.log").read_text()
    assert "SLACK_CLIENT_ID_WORK: this is a Slack user token" in log and XOXP not in log


def test_host_reports_a_wrong_code_on_the_slack_card(host, auth_test):
    data, state, _ = host
    (data / "staged.json").write_text(json.dumps({"changes": {"SLACK_USER_TOKEN_WORK": XOXP}, "code": "000000"}))
    apply_mod._run()
    assert not (state / "slack" / "work.token").exists() and auth_test == []
    assert "code was not accepted" in json.loads((data / "slack-result.json").read_text())["work"]["message"]


def test_the_phone_gets_the_reason_at_once(monkeypatch):
    staged = []
    monkeypatch.setattr(appops, "_schema_keys", lambda: {"SLACK_CLIENT_ID_WORK"})
    # never the real hand-off: a regression here must not reach this host's live applier
    monkeypatch.setattr(appops, "stage_secrets", staged.append)
    with pytest.raises(ValueError) as e:
        appops._run(None, "secret.set", {"key": "SLACK_CLIENT_ID_WORK", "value": XOXP}, "phone", "r1")
    assert "user token" in str(e.value) and XOXP not in str(e.value) and staged == []
