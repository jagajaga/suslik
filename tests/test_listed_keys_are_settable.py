# SPDX-License-Identifier: AGPL-3.0-only
"""Every key the apps list can be set and cleared through the same API, and nothing else can (2026-12-07: a further
WhatsApp phone's key was listed, and saving it answered "no such secret").

The apps open a key's page from many lists: Settings ▸ Secrets (the web panel's /internal/v1/secrets, or the
connector's catalog on a server without the panel), a Google account's missing client, a Slack workspace's three keys,
a connection's or an extension's missing keys, and each WhatsApp phone's own backup key. This guard builds a rich
invented installation (every module on, three WhatsApp phones, two Google accounts, two Slack workspaces), gathers
every key name any of those lists can carry, and checks that

  * secret.set (signed, through the panel: selfadmin/appops.py) takes each with a value of its format, and
    secret.clear takes each; a Google account's token only says to sign in with Google (by design);
  * the connector's set_keys (a server without the web panel) takes each key its own lists carry;
  * keys of no list are refused by both;
  * no list says "Slack" or "workspace" about a key that is not a Slack workspace's.
"""
import glob
import json
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from test_app_secrets_api import _load, applier, apply_state, panel_send  # noqa: E402,F401
from test_appops import Key, Phone, app  # noqa: E402,F401
from test_payments import pay  # noqa: E402,F401
from test_selfadmin import env  # noqa: E402,F401
import connector as C  # noqa: E402
import installer  # noqa: E402
from selfadmin import secret_formats  # noqa: E402

PHONES = ["4915100000001", "4915100000042", "4915100000077"]     # invented; the first uses the shared key
GOOGLE = ["work", "home"]
SLACK = ["acme", "side_gig"]
SETTINGS = {"MODULES": ",".join(installer.MODULES), "WHATSAPP_NUMBERS": " ".join(PHONES)}

WA_REAL = "9E1F 04ab 7c3d-5e6f 8a9b 0c1d 2e3f 4a5b\n6c7d 8e9f 0a1b 2c3d 4e5f 6a7b 8c9d 0e1f"
WA_SAVED = "9e1f04ab7c3d5e6f8a9b0c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5f6a7b8c9d0e1f"

# A value of each key's format (secret_formats.problem / connector.PATTERNS); anything else takes "a-key-…".
SAMPLES = [
    # as WhatsApp shows it: 64 hex characters in groups (2026-12-07: a key with letters was refused everywhere)
    (re.compile(r"^WHATSAPP_DECRYPTION_KEY(_[0-9]+)?$"), WA_REAL),
    (re.compile(r"^SLACK_USER_TOKEN_"), "xoxp-" + "1234567890-" * 3 + "abcdef"),
    (re.compile(r"^SLACK_CLIENT_ID_"), "1234567890.1234567890"),
    (re.compile(r"^SLACK_CLIENT_SECRET_"), "0123456789abcdef" * 2),
    (re.compile(r"^GOOGLE_OAUTH_CLIENT_ID$"), "1234-abc.apps.googleusercontent.com"),
    (re.compile(r"^TG_API_ID$"), "31337"),
    (re.compile(r"^TG_API_HASH$"), "0123456789abcdef" * 2),
    (re.compile(r"^TELEGRAM_BOT_TOKEN$"), "123456789:" + "A" * 35),
]


def sample(key: str) -> str:
    return next((v for rx, v in SAMPLES if rx.search(key)), "a-key-0123456789abcdef")


def is_slack(key: str) -> bool:
    return bool(re.match(r"^SLACK_(USER_TOKEN|CLIENT_ID|CLIENT_SECRET)_", key))


def connection_needs() -> set[str]:
    """The keys a connection of the gateway (suslik/src/connect.js SPEC) asks for before it starts."""
    src = open(os.path.join(ROOT, "suslik", "src", "connect.js"), encoding="utf-8").read()
    found = {k for group in re.findall(r"\bneeds: \[([^\]]*)\]", src) for k in re.findall(r"'([A-Z][A-Z0-9_]+)'", group)}
    assert {"GOOGLE_OAUTH_CLIENT_ID", "WHATSAPP_DECRYPTION_KEY"} <= found, found     # the reader still reads it
    return found


def catalog_keys() -> set[str]:
    """The keys the catalog's connectors and extensions ask for: their own keys and their OAuth clients'."""
    out = set()
    for path in glob.glob(os.path.join(ROOT, "connectors", "catalog", "*", "connector.json")):
        d = json.load(open(path, encoding="utf-8"))
        out |= set(d.get("keys") or [])
        for a in d.get("auth") or []:
            out |= set((a.get("clientKeys") or {}).values())
    shown = json.load(open(os.path.join(ROOT, "connectors", "catalog.json"), encoding="utf-8"))
    for e in shown.get("extensions") or []:
        out |= {n["key"] for n in e.get("needs") or [] if isinstance(n, dict) and n.get("key")}
    assert {"OURA_CLIENT_ID", "FIREFLIES_API_KEY"} <= out, out
    return out


@pytest.fixture
def rich(app, applier, tmp_path, monkeypatch):
    """The panel's lists for the rich installation, as scripts/refresh-secrets-status.py writes them (before the last
    WhatsApp phone was added)."""
    monkeypatch.delenv("WHATSAPP_NUMBERS", raising=False)
    with open(tmp_path / "instance.env", "a") as f:
        f.write(f"\nWHATSAPP_NUMBERS={SETTINGS['WHATSAPP_NUMBERS']}\n")
    refresh = _load("scripts/refresh-secrets-status.py", "refresh_rich")
    lines = [f"GOOGLE_REFRESH_TOKEN_{g.upper()}=1//invented-{g}" for g in GOOGLE]
    lines += [f"SLACK_CLIENT_ID_{s.upper()}=1234567890.1234567890" for s in SLACK]
    (tmp_path / "secrets.env").write_text("\n".join(lines) + "\n")
    for name, value in (("TEMPLATE", os.path.join(ROOT, "secrets.template.env")),
                        ("SECRETS", str(tmp_path / "secrets.env")), ("DATA", str(tmp_path / "panel"))):
        monkeypatch.setattr(refresh, name, value)
    monkeypatch.setattr(refresh, "required_keys", lambda: installer.required_secrets(SETTINGS))
    # the last phone was added from the app since the panel's list was made: only the connector lists its key yet
    monkeypatch.setattr(refresh, "whatsapp_numbers", lambda: " ".join(PHONES[:-1]))
    monkeypatch.setattr(refresh, "ensure_api_token", lambda *a: None)
    refresh.main()
    data = tmp_path / "panel"
    (data / "google-accounts.json").write_text(json.dumps({g: {"email": f"{g}@example.com"} for g in GOOGLE}))
    (data / "slack-oauth-config.json").write_text(json.dumps({"labels": SLACK}))
    monkeypatch.setenv("PANEL_DATA", str(data))
    panel = _load("secrets-panel/app.py", "panel_rich")
    return panel.api_secrets()


def listed_by_the_panel(overview: dict) -> set[str]:
    keys = {s["key"] for s in overview["secrets"]}
    keys |= set(overview["google"]["needs"]) | {a["tokenKey"] for a in overview["google"]["accounts"]}
    keys |= {k for w in overview["slack"]["workspaces"] for k in w["keys"].values()}
    return keys


def listed_by_the_connector() -> set[str]:
    return ({k["key"] for k in C.catalog(SETTINGS)} | set(C.wa_number_keys(SETTINGS)) | {C.WA_KEY}
            | connection_needs() | catalog_keys())


def test_every_key_any_list_carries_is_set_and_cleared_through_the_panel(app, rich):
    listed = listed_by_the_panel(rich) | listed_by_the_connector()
    for phone in PHONES[1:]:
        assert f"WHATSAPP_DECRYPTION_KEY_{phone}" in listed
    assert {"GOOGLE_REFRESH_TOKEN_WORK", "SLACK_USER_TOKEN_SIDE_GIG", "SLACK_CLIENT_SECRET_ACME"} <= listed
    wrong = {}
    for key in sorted(listed):
        rid, res = panel_send(app, "secret.set", {"key": key, "value": sample(key)})
        if key.startswith("GOOGLE_REFRESH_TOKEN_"):      # made by signing in with Google, never pasted
            if res["ok"] or "signing in with Google" not in res["message"]:
                wrong[key] = f"set: {res['message']}"
        elif not res["ok"]:
            wrong[key] = f"set: {res['message']}"
        elif not is_slack(key) and re.search(r"(?i)slack|workspace", res["message"]):
            wrong[key] = f"set says: {res['message']}"
        rid, res = panel_send(app, "secret.clear", {"key": key})
        if not res["ok"]:
            wrong[key] = wrong.get(key, "") + f" clear: {res['message']}"
    assert not wrong, wrong


def test_keys_of_no_list_are_refused_by_the_panel(app, rich):
    listed = listed_by_the_panel(rich) | listed_by_the_connector()
    for key in ("NOT_A_KEY_HERE", f"WHATSAPP_DECRYPTION_KEY_{PHONES[0]}", "WHATSAPP_DECRYPTION_KEY_4915100000099",
                "WHATSAPP_DECRYPTION_KEY_X", "SLACK_BOT_TOKEN_ACME", "openai_api_key"):
        assert key not in listed
        rid, res = panel_send(app, "secret.set", {"key": key, "value": sample(key)})
        assert not res["ok"] and res["message"] == "no such secret", (key, res)


def test_no_list_talks_of_slack_about_a_key_that_is_not_slacks(rich):
    for s in rich["secrets"]:
        if not is_slack(s["key"]):
            text = " ".join(str(s.get(f) or "") for f in ("label", "description")) + " " + s["format"]["hint"]
            assert not re.search(r"(?i)slack|workspace", text), (s["key"], text)
            assert not s["kind"].startswith("slack"), s
    for k in C.catalog(SETTINGS):
        if not is_slack(k["key"]):
            assert not re.search(r"(?i)slack|workspace", k["label"] + " " + k["description"] + " " + k["hint"]), k


class Host(C.Host):
    """Only what set_keys reads and writes: the settings, the secrets, and an apply that is never waited for."""
    def __init__(self):
        super().__init__("/srv/suslik")
        self._secrets = {}

    def settings(self):
        return dict(SETTINGS)

    def secrets(self):
        return dict(self._secrets)

    def set_secrets(self, changes):
        for k, v in changes.items():
            if v is None:
                self._secrets.pop(k, None)
            else:
                self._secrets[k] = v


def test_every_key_the_connector_lists_is_set_and_cleared_by_its_set_keys(tmp_path, monkeypatch):
    """A server without the web panel: the apps list the connector's catalog and its connections' missing keys."""
    conn = C.Connector(Host(), state_dir=str(tmp_path), log=lambda *_: None)
    monkeypatch.setattr(conn, "apply_async", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(conn, "_apply", lambda *a, **k: None, raising=False)
    wrong = {}
    for i, key in enumerate(sorted(listed_by_the_connector())):
        for n, value in enumerate((sample(key), None)):
            try:
                conn.set_keys(f"{i:04x}{n:04x}" + "0" * 8, {key: value})
            except C.Refused as e:
                wrong[key] = f"{'clear' if value is None else 'set'}: {e}"
    assert not wrong, wrong
    for key in ("NOT_A_KEY_HERE", f"WHATSAPP_DECRYPTION_KEY_{PHONES[0]}", "WHATSAPP_DECRYPTION_KEY_4915100000099"):
        with pytest.raises(C.Refused) as e:
            conn.set_keys("f" * 16, {key: sample(key)})
        assert e.value.code == "unknown_key", key


def test_a_real_format_value_passes_every_check_of_each_listed_key(app, rich):
    """Each listed key's sample, in the format its service really gives it (a WhatsApp key with letters, grouped), passes
    every check the server and the apps make: the pattern the apps get (the panel's list and the connector's catalog),
    the panel's and the connector's own checks; and is saved as the server keeps it."""
    patterns = {s["key"]: s["format"]["pattern"] for s in rich["secrets"]}
    catalog = {k["key"]: k["pattern"] for k in C.catalog(SETTINGS)}
    wrong = {}
    for key in sorted(listed_by_the_panel(rich) | listed_by_the_connector()):
        if key.startswith("GOOGLE_REFRESH_TOKEN_"):          # made by signing in, never pasted
            continue
        value = sample(key)
        for where, pattern in (("panel list", patterns.get(key)), ("hint", secret_formats.hint(key).get("pattern")),
                               ("connector catalog", catalog.get(key))):
            if pattern and not re.search(pattern, value):
                wrong.setdefault(key, []).append(f"{where} pattern")
        if secret_formats.problem(key, secret_formats.normalise(key, value)):
            wrong.setdefault(key, []).append("secret_formats.problem")
        if key in C.KEY_NAMES or C.WA_NUMBER_KEY_RE.match(key):
            kept = re.sub(r"[\s-]", "", value).lower() if key.startswith("WHATSAPP_DECRYPTION_KEY") else value
            if C.problem(key, kept):
                wrong.setdefault(key, []).append("connector.problem")
    assert not wrong, wrong
    for phone in PHONES[1:]:
        assert secret_formats.normalise(f"WHATSAPP_DECRYPTION_KEY_{phone}", WA_REAL) == WA_SAVED
