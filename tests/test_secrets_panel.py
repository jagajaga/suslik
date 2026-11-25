# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the web secrets panel and its host-side scripts.

Covers three modules (loaded via importlib — they live in secrets-panel/ or have hyphenated names):
  * secrets-panel/app.py            — the web tier (validation, CSRF, redaction, staging)
  * scripts/apply-staged-secrets.py — host-side merge into secrets.env + reload
  * scripts/refresh-secrets-status.py — redacted schema/status generation

The security invariants under test: a full secret value never appears in render output, status.json,
schema.json, or the audit log; CSRF is enforced; key/value injection (control chars + U+2028/U+2029) is
rejected; the env-file merge preserves format and never splits a value into phantom env vars.
"""
import http.cookiejar
import importlib.util
import json
import os
import re
import stat
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Cookie must round-trip over plain HTTP in tests → load app in its dev-cookie mode BEFORE import.
os.environ["PANEL_INSECURE_COOKIE"] = "1"


def _load(rel_path, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel_path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


app = _load("secrets-panel/app.py", "panel_app")
apply_mod = _load("scripts/apply-staged-secrets.py", "apply_staged")
CODE = "123456"

@pytest.fixture(autouse=True)
def _trusted_and_coded(tmp_path_factory, monkeypatch):
    """The panel trusts only its proxy (here: the test client on 127.0.0.1); a staged secret
    change needs the owner's code (here: 123456); the phone's file is never the host's real one."""
    monkeypatch.setattr(app, "TRUSTED_PROXY", "127.0.0.1")
    monkeypatch.setattr(apply_mod, "code_ok", lambda c: (c == CODE, "totp" if c == CODE else "wrong code"))
    monkeypatch.setattr(apply_mod, "APP_STAGED", str(tmp_path_factory.mktemp("state") / "app-staged-secrets.json"))
refresh_mod = _load("scripts/refresh-secrets-status.py", "refresh_status")


# --------------------------------------------------------------------------- #
#  app.py — pure helpers
# --------------------------------------------------------------------------- #
class TestSafeValue:
    def test_accepts_normal_secret(self):
        assert app.safe_value("sk-ant-abc123_XYZ-.:/")

    def test_accepts_unicode_letters(self):
        assert app.safe_value("Никита-токен")          # Cyrillic letters are fine

    def test_rejects_too_long(self):
        assert not app.safe_value("x" * (app.MAX_VALUE_LEN + 1))

    @pytest.mark.parametrize("bad", ["a\nb", "a\rb", "a\tb", "a\x00b"])
    def test_rejects_control_chars(self, bad):
        assert not app.safe_value(bad)

    @pytest.mark.parametrize("sep", [" ", " "])
    def test_rejects_unicode_line_separators(self, sep):
        # the HIGH finding: these bypass a plain \n/\r check but split lines on env re-read
        assert not app.safe_value(f"sk-legit{sep}EVIL_KEY=pwned")


class TestAuditRedaction:
    def test_logs_key_names_only_and_sanitizes_user(self, tmp_path, monkeypatch):
        # Arrange
        audit_file = tmp_path / "audit.log"
        monkeypatch.setattr(app, "AUDIT_FILE", str(audit_file))
        # Act — a malicious Remote-User trying to forge extra tab-delimited fields
        app.audit("alice\tevil\nrow", ["OPENAI_API_KEY"], "stage")
        # Assert
        line = audit_file.read_text()
        assert "OPENAI_API_KEY" in line
        assert line.count("\n") == 1                    # exactly one record, no injected newline
        assert "\talice_evil_row\t" in line             # tabs/newlines in user collapsed to underscores


# --------------------------------------------------------------------------- #
#  app.py — HTTP integration
# --------------------------------------------------------------------------- #
@pytest.fixture
def panel(tmp_path, monkeypatch):
    """Point the app's sandbox files at tmp_path and seed a redacted schema + status."""
    monkeypatch.setattr(app, "STATUS_FILE", str(tmp_path / "status.json"))
    monkeypatch.setattr(app, "SCHEMA_FILE", str(tmp_path / "schema.json"))
    monkeypatch.setattr(app, "STAGED_FILE", str(tmp_path / "staged.json"))
    monkeypatch.setattr(app, "APPLY_FLAG", str(tmp_path / "apply.request"))
    monkeypatch.setattr(app, "AUDIT_FILE", str(tmp_path / "audit.log"))
    (tmp_path / "schema.json").write_text(json.dumps({
        "ANTHROPIC_API_KEY": {"description": "REQUIRED agent key", "required": True},
        "DEEPSEEK_API_KEY": {"description": "feeder key", "required": False},
    }))
    (tmp_path / "status.json").write_text(json.dumps({
        "ANTHROPIC_API_KEY": {"set": True, "preview": "ZQAA"},
        "DEEPSEEK_API_KEY": {"set": True, "preview": "e954"},
    }))
    return tmp_path


@pytest.fixture
def server(panel):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base, panel
    httpd.shutdown()
    t.join(timeout=2)            # don't leave the serving thread running into the next test


class _Client:
    """urllib client that keeps cookies and does NOT follow redirects (so we can assert 303)."""
    def __init__(self, base):
        self.base = base
        self.cj = http.cookiejar.CookieJar()

        class _NoRedir(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj), _NoRedir)

    def get(self, path="/"):
        try:
            return self.op.open(self.base + path)
        except urllib.error.HTTPError as e:
            return e

    def csrf(self):
        html = self.get("/").read().decode()
        return re.search(r'name="csrf" value="([^"]+)"', html).group(1)

    def post(self, fields, path="/"):
        data = urllib.parse.urlencode(fields).encode()
        try:
            return self.op.open(urllib.request.Request(self.base + path, data=data))
        except urllib.error.HTTPError as e:
            return e


def test_healthz(server):
    base, _ = server
    r = _Client(base).get("/healthz")
    assert r.status == 200 and r.read() == b"ok"


def test_unknown_path_404(server):
    base, _ = server
    assert _Client(base).get("/nope").code == 404


def test_get_renders_form_with_keys_and_csrf_no_full_secret(server):
    base, _ = server
    resp = _Client(base).get("/")
    body = resp.read().decode()
    assert resp.status == 200
    assert "ANTHROPIC_API_KEY" in body and "DEEPSEEK_API_KEY" in body
    assert 'name="csrf"' in body
    assert "Set-Cookie" in resp.headers
    assert resp.headers.get("Content-Security-Policy")          # CSP backstop present
    assert "····e954" in body                                   # last-4 preview shown
    assert "sk-" not in body                                    # no full secret material


def test_post_without_csrf_forbidden(server):
    base, _ = server
    c = _Client(base)
    c.get("/")                                                  # establish cookie
    assert c.post({"val__ANTHROPIC_API_KEY": "x"}).code == 403


def test_post_wrong_csrf_forbidden(server):
    base, _ = server
    c = _Client(base)
    c.csrf()
    assert c.post({"csrf": "WRONG", "val__ANTHROPIC_API_KEY": "x"}).code == 403


def test_valid_post_stages_and_redirects(server):
    base, data = server
    c = _Client(base)
    token = c.csrf()
    r = c.post({"csrf": token, "val__ANTHROPIC_API_KEY": "sk-ant-new"})
    assert r.code == 303 and "applied=1" in r.headers["Location"]
    staged = json.loads((data / "staged.json").read_text())
    assert staged["changes"] == {"ANTHROPIC_API_KEY": "sk-ant-new"}
    assert (data / "apply.request").exists()
    assert "ANTHROPIC_API_KEY" in (data / "audit.log").read_text()


def test_staged_file_is_chmod_600(server):
    base, data = server
    c = _Client(base)
    c.post({"csrf": c.csrf(), "val__DEEPSEEK_API_KEY": "sk-ds"})
    mode = stat.S_IMODE(os.stat(data / "staged.json").st_mode)
    assert mode == 0o600


def test_clear_checkbox_stages_none(server):
    base, data = server
    c = _Client(base)
    c.post({"csrf": c.csrf(), "clr__DEEPSEEK_API_KEY": "1"})
    assert json.loads((data / "staged.json").read_text())["changes"] == {"DEEPSEEK_API_KEY": None}


def test_bad_key_name_rejected(server):
    base, _ = server
    c = _Client(base)
    assert c.post({"csrf": c.csrf(), "val__bad-key": "x"}).code == 400


@pytest.mark.parametrize("payload", ["sk EVIL=1", "sk x", "sk\ttab", "sk\nnl"])
def test_injection_values_rejected(server, payload):
    base, _ = server
    c = _Client(base)
    assert c.post({"csrf": c.csrf(), "val__ANTHROPIC_API_KEY": payload}).code == 400


def test_empty_submit_no_stage(server):
    base, data = server
    c = _Client(base)
    r = c.post({"csrf": c.csrf()})
    assert r.code == 303 and "applied=0" in r.headers["Location"]
    assert not (data / "staged.json").exists()


# --------------------------------------------------------------------------- #
#  apply-staged-secrets.py — merge + apply
# --------------------------------------------------------------------------- #
class TestMergeSecrets:
    @pytest.fixture
    def secrets_file(self, tmp_path, monkeypatch):
        f = tmp_path / "secrets.env"
        f.write_text("# header\nANTHROPIC_API_KEY=old\nOPENAI_API_KEY=keep\nDEEPSEEK_API_KEY=ds\n")
        monkeypatch.setattr(apply_mod, "SECRETS", str(f))
        return f

    def test_rotate_clear_add_preserve(self, secrets_file):
        touched = apply_mod.merge_secrets(
            {"ANTHROPIC_API_KEY": "new", "DEEPSEEK_API_KEY": None, "TELEGRAM_BOT_TOKEN": "123:tok"})
        text = secrets_file.read_text()
        assert "ANTHROPIC_API_KEY=new" in text          # rotated
        assert "OPENAI_API_KEY=keep" in text            # untouched
        assert "DEEPSEEK_API_KEY" not in text           # cleared (line dropped)
        assert "TELEGRAM_BOT_TOKEN=123:tok" in text     # appended
        assert "# header" in text                       # comments preserved
        assert set(touched) == {"ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "TELEGRAM_BOT_TOKEN"}

    def test_mode_600(self, secrets_file):
        apply_mod.merge_secrets({"ANTHROPIC_API_KEY": "new"})
        assert stat.S_IMODE(os.stat(secrets_file).st_mode) == 0o600

    def test_unicode_separator_in_existing_value_not_split(self, secrets_file):
        # defense-in-depth: split("\n") not splitlines() — a stray U+2028 must NOT become a new env line
        secrets_file.write_text("GOOD=a INJECTED=b\nOPENAI_API_KEY=keep\n")
        apply_mod.merge_secrets({"OPENAI_API_KEY": "new"})
        # read back the way the env file is parsed (newline-delimited): the U+2028 line must stay ONE
        # physical line, so INJECTED never became its own env entry.
        lines = secrets_file.read_text().split("\n")
        keys = [l.split("=", 1)[0] for l in lines if "=" in l and not l.startswith("#")]
        assert "INJECTED" not in keys


class TestApplyMain:
    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        data = tmp_path / "data"
        data.mkdir()
        data.chmod(0o700)          # F-040: apply-staged-secrets refuses a group/world-writable data dir
        secrets = tmp_path / "secrets.env"
        secrets.write_text("ANTHROPIC_API_KEY=old\n")
        monkeypatch.setattr(apply_mod, "SECRETS", str(secrets))
        monkeypatch.setattr(apply_mod, "DATA", str(data))
        monkeypatch.setattr(apply_mod, "STAGED", str(data / "staged.json"))
        monkeypatch.setattr(apply_mod, "APPLY_FLAG", str(data / "apply.request"))
        monkeypatch.setattr(apply_mod, "AUDIT", str(data / "audit.log"))
        # never actually recreate the gateway or run scripts in a test; the stub must return a
        # CompletedProcess because main() now checks .returncode (and audits failures)
        calls = []

        def fake_run(*a, **k):
            calls.append(a)
            return subprocess.CompletedProcess(a, 0, stdout="", stderr="")

        monkeypatch.setattr(apply_mod.subprocess, "run", fake_run)
        return data, secrets, calls

    def test_no_staged_clears_sentinel_and_returns(self, env):
        data, secrets, calls = env
        (data / "apply.request").write_text("1")          # sentinel but no staged.json
        apply_mod.main()
        assert not (data / "apply.request").exists()       # stray sentinel cleared
        assert calls == []                                 # nothing applied

    def test_happy_path_merges_and_clears(self, env):
        data, secrets, calls = env
        (data / "staged.json").write_text(json.dumps({"code": CODE, "changes": {"NEWKEY": "v"}, "user": "me"}))
        (data / "apply.request").write_text("1")
        apply_mod.main()
        assert "NEWKEY=v" in secrets.read_text()
        assert not (data / "staged.json").exists()         # staged consumed
        assert not (data / "apply.request").exists()
        assert calls                                       # sync-secrets.sh was invoked (stubbed)

    def test_bad_key_rejected_no_write(self, env):
        data, secrets, calls = env
        (data / "staged.json").write_text(json.dumps({"code": CODE, "changes": {"bad key": "v"}}))
        (data / "apply.request").write_text("1")
        with pytest.raises(SystemExit):
            apply_mod.main()
        assert secrets.read_text() == "ANTHROPIC_API_KEY=old\n"   # untouched
        assert not (data / "staged.json").exists()                # batch discarded
        assert calls == []                                        # never reached reload

    @pytest.mark.parametrize("bad", ["v x", "v\nx", "x" * 9000])
    def test_bad_value_rejected(self, env, bad):
        data, secrets, calls = env
        (data / "staged.json").write_text(json.dumps({"code": CODE, "changes": {"OKKEY": bad}}))
        (data / "apply.request").write_text("1")
        with pytest.raises(SystemExit):
            apply_mod.main()
        assert "OKKEY" not in secrets.read_text()


# --------------------------------------------------------------------------- #
#  refresh-secrets-status.py — redacted schema/status
# --------------------------------------------------------------------------- #
class TestRefreshStatus:
    @pytest.fixture
    def env(self, tmp_path, monkeypatch):
        template = tmp_path / "secrets.template.env"
        template.write_text(
            "# REQUIRED — the agent key\nANTHROPIC_API_KEY=\n\n"
            "# OPTIONAL — rag key\nLIGHTRAG_API_KEY=\n")
        secrets = tmp_path / "secrets.env"
        secrets.write_text("ANTHROPIC_API_KEY=sk-ant-SECRET-tail9999\nDEEPSEEK_API_KEY=dskeyEEEE\n")
        data = tmp_path / "data"
        monkeypatch.setattr(refresh_mod, "TEMPLATE", str(template))
        monkeypatch.setattr(refresh_mod, "SECRETS", str(secrets))
        monkeypatch.setattr(refresh_mod, "DATA", str(data))
        return data

    def test_parse_template_descriptions_without_the_templates_required_mark(self, env):
        schema = refresh_mod.parse_template(refresh_mod.TEMPLATE)
        # the template's REQUIRED / OPTIONAL words decide nothing and are not shown
        assert schema["ANTHROPIC_API_KEY"] == {"description": "the agent key", "required": False}
        assert schema["LIGHTRAG_API_KEY"] == {"description": "rag key", "required": False}

    @pytest.mark.parametrize("settings,required", [
        ({"AI_PROVIDER": "anthropic-key", "MODULES": "suslik"}, {"ANTHROPIC_API_KEY"}),
        ({"AI_PROVIDER": "openai-key", "MODULES": "suslik"}, {"OPENAI_API_KEY"}),
        ({"AI_PROVIDER": "claude-subscription", "MODULES": "suslik"}, set()),
    ])
    def test_main_marks_what_this_installation_requires(self, env, monkeypatch, settings, required):
        import importlib.util
        spec = importlib.util.spec_from_file_location("i", os.path.join(os.path.dirname(refresh_mod.__file__), "installer.py"))
        inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inst)
        monkeypatch.setattr(refresh_mod, "required_keys", lambda: inst.required_secrets(settings))
        refresh_mod.main()
        schema = json.loads((env / "schema.json").read_text())
        assert {k for k, v in schema.items() if v.get("required")} == required
        assert not schema.get("TELEGRAM_BOT_TOKEN", {}).get("required")

    def test_main_writes_redacted_status_and_unions_extra_keys(self, env):
        refresh_mod.main()
        status = json.loads((env / "status.json").read_text())
        schema = json.loads((env / "schema.json").read_text())
        # extra key present in secrets.env but not template is included
        assert "DEEPSEEK_API_KEY" in schema and "DEEPSEEK_API_KEY" in status
        # preview is last-4 ONLY, never the full value
        assert status["ANTHROPIC_API_KEY"] == {"set": True, "preview": "9999"}
        assert status["LIGHTRAG_API_KEY"]["set"] is False
        whole = (env / "status.json").read_text() + (env / "schema.json").read_text()
        assert "SECRET" not in whole and "sk-ant-SECRET-tail9999" not in whole


# ── requests that arrive while the gateway reloads must not be lost ─────────────────────────────
def _wire(tmp_path, monkeypatch):
    for name, f in (("DATA", ""), ("STAGED", "staged.json"), ("OAUTH_REQ", "oauth-request.json"),
                    ("APPLY_FLAG", "apply.request"), ("AUDIT", "audit.log")):
        monkeypatch.setattr(apply_mod, name, str(tmp_path / f) if f else str(tmp_path))
    os.chmod(tmp_path, 0o700)
    monkeypatch.setattr(apply_mod, "_refresh_status", lambda: None)
    monkeypatch.setattr(apply_mod, "merge_secrets", lambda clean: sorted(clean))
    monkeypatch.setattr(apply_mod, "_read_secrets", lambda: {})


def test_account_linked_during_the_reload_is_processed_next(tmp_path, monkeypatch):
    _wire(tmp_path, monkeypatch)
    linked, reloads = [], []

    def handle():
        linked.append(json.load(open(apply_mod.OAUTH_REQ))["label"])
        os.remove(apply_mod.OAUTH_REQ)
        return True

    def reload():
        reloads.append(1)
        if len(reloads) == 1:      # the owner links the next account while the gateway restarts
            (tmp_path / "oauth-request.json").write_text(json.dumps({"label": "second"}))
            (tmp_path / "apply.request").write_text("x")
    monkeypatch.setattr(apply_mod, "_handle_oauth", handle)
    monkeypatch.setattr(apply_mod, "_reload_gateway", reload)
    (tmp_path / "oauth-request.json").write_text(json.dumps({"label": "first"}))
    (tmp_path / "apply.request").write_text("x")
    apply_mod.main()
    assert linked == ["first", "second"] and len(reloads) == 2
    assert not apply_mod.pending() and not os.path.exists(apply_mod.APPLY_FLAG)


def test_change_staged_during_the_reload_is_applied_next(tmp_path, monkeypatch):
    _wire(tmp_path, monkeypatch)
    applied = []
    monkeypatch.setattr(apply_mod, "merge_secrets", lambda clean: applied.append(sorted(clean)) or sorted(clean))

    def reload():
        if len(applied) == 1:
            (tmp_path / "staged.json").write_text(json.dumps({"code": CODE, "changes": {"B_KEY": "2"}}))
    monkeypatch.setattr(apply_mod, "_reload_gateway", reload)
    (tmp_path / "staged.json").write_text(json.dumps({"code": CODE, "changes": {"A_KEY": "1"}}))
    apply_mod.main()
    assert applied == [["A_KEY"], ["B_KEY"]] and not apply_mod.pending()


# ── after a Google link the browser must land on the panel, not on the callback again ────────────
@pytest.mark.parametrize("mount", ["/secure/secrets", "/services/secrets", ""])
def test_post_link_redirect_goes_to_the_panel_root(mount):
    from urllib.parse import urljoin
    callback = f"https://host.example{mount}/oauth/google/callback?state=s&code=c"
    assert urljoin(callback, app.PANEL_ROOT_FROM_CALLBACK + "?linking=work") == f"https://host.example{mount}/?linking=work"
    # the old bare "?linking=…" resolved to the callback itself -> "oauth state invalid or expired"
    assert urljoin(callback, "?linking=work").startswith(f"https://host.example{mount}/oauth/google/callback")


def test_callback_redirects_use_the_panel_root():
    src = open(app.__file__, encoding="utf-8").read()
    body = src[src.index("def oauth_callback"):src.index("def do_POST")]
    assert body.count("PANEL_ROOT_FROM_CALLBACK +") == 2 and '("Location", "?"' not in body


# ---------- the Payment card page

@pytest.fixture
def paypanel(server, monkeypatch):
    base, tmp = server
    sa = tmp / "selfadmin"
    (sa / "decisions").mkdir(parents=True)
    monkeypatch.setattr(app, "SA_DIR", str(sa))
    (sa / "payments.json").write_text(json.dumps({
        "enabled": True, "card": {"brand": "Visa", "last4": "4242", "exp": "12/39", "name": True, "address": True, "updated": 1},
        "limits": {"per_payment": "200.00", "monthly": "500.00", "currency": "EUR"}, "spent": 79.0,
        "log": [{"at": 1, "ref": "PAY-7Q3K", "site": "example.com", "amount": "79.00", "currency": "EUR", "result": "paid"}]}))
    return base, sa


def _decisions(sa):
    return [json.loads(p.read_text()) for p in sorted((sa / "decisions").glob("*.json"))]


def test_payments_page_shows_last4_and_limits_only(paypanel):
    base, _ = paypanel
    page = _Client(base).get("/payments").read().decode()
    assert "Visa •••• 4242" in page and "200.00" in page and "PAY-7Q3K" in page and "Turn payments off now" in page
    assert 'name="number"' in page and 'value="4242' not in page          # the card is never filled back in


def test_payments_off_needs_no_code_and_stages_nothing_else(paypanel):
    base, sa = paypanel
    c = _Client(base)
    c.get("/payments")
    tok = re.search(r'name="csrf" value="([^"]+)"', c.get("/payments").read().decode()).group(1)
    r = c.post({"csrf": tok, "op": "off"}, "/payments")
    assert r.status == 303
    (d,) = _decisions(sa)
    assert d["action"] == "payments" and d["payments"] == {"op": "off"} and "code" not in d


def test_payments_save_needs_a_code_and_never_logs_the_card(paypanel, monkeypatch):
    monkeypatch.setattr(app.time, "time", lambda: 1795545987.0)   # a clock reading that holds "987"
    base, sa = paypanel
    c = _Client(base)
    tok = re.search(r'name="csrf" value="([^"]+)"', c.get("/payments").read().decode()).group(1)
    card = {"number": "5555 5555 5555 4444", "exp": "11/31", "cvc": "987", "name": "A B", "postal": "75099"}
    assert c.post({"csrf": tok, "op": "save", **card}, "/payments").code == 400          # no code
    assert not _decisions(sa)
    assert c.post({"csrf": tok, "op": "save", "code": "123456", **card, "number": "5555x"}, "/payments").code == 400
    r = c.post({"csrf": tok, "op": "save", "code": "123456", "enabled": "1", "per_payment": "150", **card}, "/payments")
    assert r.status == 303
    (d,) = _decisions(sa)
    assert d["code"] == "123456" and d["payments"]["card"]["number"] == "5555 5555 5555 4444"
    assert d["payments"]["per_payment"] == "150" and d["payments"]["enabled"] is True
    assert stat.S_IMODE(os.stat(next((sa / "decisions").glob("*.json"))).st_mode) == 0o600
    # each line starts with a Unix time, which can itself contain "987" or "5555": check the rest
    audit = "".join(line.split("\t", 1)[1] for line in open(app.AUDIT_FILE))
    assert "payments:save" in audit and "5555" not in audit and "987" not in audit


def test_payments_post_needs_csrf(paypanel):
    base, sa = paypanel
    assert _Client(base).post({"op": "off"}, "/payments").code == 403
    assert not _decisions(sa)


# ── the panel is reachable by other containers: a staged change proves nothing by itself ─────────
def test_a_staged_key_change_without_the_owners_code_is_dropped(tmp_path, monkeypatch):
    _wire(tmp_path, monkeypatch)
    applied = []
    monkeypatch.setattr(apply_mod, "merge_secrets", lambda clean: applied.append(dict(clean)) or sorted(clean))
    monkeypatch.setattr(apply_mod, "_reload_gateway", lambda: None)
    for code in (None, "", "000000"):
        payload = {"changes": {"ANTHROPIC_API_KEY": "sk-evil"}}
        if code is not None:
            payload["code"] = code
        (tmp_path / "staged.json").write_text(json.dumps(payload))
        apply_mod.main()
    (tmp_path / "staged.json").write_text(json.dumps({"changes": {"ANTHROPIC_API_KEY": None}}))   # clearing too
    apply_mod.main()
    assert applied == []
    (tmp_path / "staged.json").write_text(json.dumps({"code": CODE, "changes": {"ANTHROPIC_API_KEY": "sk-good"}}))
    apply_mod.main()
    assert applied == [{"ANTHROPIC_API_KEY": "sk-good"}]


def test_unlinking_google_needs_no_code_and_the_phones_change_none_either(tmp_path, monkeypatch):
    _wire(tmp_path, monkeypatch)
    applied = []
    monkeypatch.setattr(apply_mod, "merge_secrets", lambda clean: applied.append(dict(clean)) or sorted(clean))
    monkeypatch.setattr(apply_mod, "_reload_gateway", lambda: None)
    monkeypatch.setattr(apply_mod, "_revoke_google", lambda token: None)
    monkeypatch.setattr(apply_mod, "ACCOUNTS", str(tmp_path / "google-accounts.json"))
    (tmp_path / "staged.json").write_text(json.dumps({"changes": {"GOOGLE_REFRESH_TOKEN_WORK": None}}))
    apply_mod.main()
    with open(apply_mod.APP_STAGED, "w") as f:
        json.dump({"changes": {"OPENAI_API_KEY": "sk-from-phone"}}, f)
    apply_mod.main()
    assert applied == [{"GOOGLE_REFRESH_TOKEN_WORK": None}, {"OPENAI_API_KEY": "sk-from-phone"}]
    assert not os.path.exists(apply_mod.APP_STAGED)


def test_the_panel_answers_only_its_proxy(server, monkeypatch):
    base, _ = server
    monkeypatch.setattr(app, "TRUSTED_PROXY", "192.0.2.1")         # the test client is not the proxy
    for url in (base + "/", base + "/payments", base + "/selfadmin"):
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(url)
        assert e.value.code == 403
    req = urllib.request.Request(base + "/", data=b"csrf=x&val__ANTHROPIC_API_KEY=y", method="POST")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 403
    assert urllib.request.urlopen(base + "/healthz").status == 200
