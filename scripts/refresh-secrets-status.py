#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Generate the REDACTED status + schema the web panel renders from.

Runs host-side as the human user (it is the only role allowed to read the real secrets.env). It writes
two files into the panel's sandbox dir:
  * schema.json  — {KEY: {"description": str, "required": bool, "kind": str, "restarts": bool,
                    "format": {"hint", "pattern"}}}               (from secrets.template.env)
  * status.json  — {KEY: {"set": bool, "preview": "ab12"}}        (last-4 ONLY; never a full value)
and makes sure the panel's internal API has its token (internal-api.token), with a copy for the
Suslik gateway, the API's only client (<gateway>/keys/secrets-panel.token).

The full secret value NEVER leaves this process. Run at panel setup and after every apply.
"""
import json
import os
import re
import secrets as pysecrets
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMPLATE = os.path.join(ROOT, "secrets.template.env")
SECRETS = os.path.join(ROOT, "secrets.env")
DATA = os.environ.get("PANEL_DATA", os.path.join(ROOT, "secrets-panel", "data"))

KEY_RE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")


def _domain() -> str:
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config"))
    import instance_settings
    return instance_settings.get("DOMAIN")


def parse_template(path: str) -> dict[str, dict]:
    """Pull {KEY: {description, required}} using each key's preceding comment block."""
    schema, buf = {}, []
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return schema
    for line in lines:
        s = line.strip()
        if s.startswith("#"):
            text = s.lstrip("#").strip()
            if text and not set(text) <= {"=", "-", "*", " "}:   # skip rule/divider lines
                buf.append(text)
        elif (m := KEY_RE.match(s)):
            key = m.group(1)
            desc = " ".join(buf).strip()
            desc = re.sub(r"\s+", " ", desc)[:200]
            # whether a key is required is this installation's (required_keys below), not the template's
            desc = re.sub(r"^(REQUIRED|OPTIONAL)\b[^—:-]*[—:-]\s*", "", desc)
            schema[key] = {"description": desc, "required": False}
            buf = []
        elif not s:
            buf = []          # blank line ends a comment block
    return schema


def read_secret_keys(path: str) -> dict[str, str]:
    """{KEY: value} from secrets.env — used ONLY to compute set/last-4, never persisted."""
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                m = KEY_RE.match(line.strip())
                if m:
                    val = m.group(2).strip()
                    # unquote ONE matched outer pair only (str.strip('"') would eat repeated quotes)
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                        val = val[1:-1]
                    out[m.group(1)] = val
    except FileNotFoundError:
        pass
    return out


def ensure_api_token(data: str, gateway_keys: str) -> None:
    """The bearer token of the panel's internal API (secrets-panel/app.py, port 8001): made once,
    kept in the panel's data dir, copied to the gateway's key dir when there is one. Never printed."""
    path = os.path.join(data, "internal-api.token")
    try:
        with open(path, encoding="ascii") as f:
            token = f.read().strip()
    except OSError:
        token = ""
    if len(token) < 32:
        token = pysecrets.token_urlsafe(32)
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(token + "\n")
        os.replace(path + ".tmp", path)
    if not os.path.isdir(gateway_keys):
        return
    copy = os.path.join(gateway_keys, "secrets-panel.token")
    try:
        with open(copy, encoding="ascii") as f:
            if f.read().strip() == token:
                return
    except OSError:
        pass
    fd = os.open(copy + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as f:
        f.write(token + "\n")
    os.replace(copy + ".tmp", copy)


def whatsapp_numbers() -> str:
    """WHATSAPP_NUMBERS of this installation ("" when the settings cannot be read)."""
    try:
        sys.path.insert(0, os.path.join(ROOT, "config"))
        import instance_settings
        return instance_settings.get("WHATSAPP_NUMBERS")
    except Exception as e:  # noqa: BLE001 — the panel still works without the further phones
        print(f"warn: cannot read WHATSAPP_NUMBERS ({e.__class__.__name__})", file=sys.stderr)
        return ""


def with_whatsapp_phones(schema: dict, numbers: str) -> dict:
    """`schema` with each further phone's backup key (WHATSAPP_DECRYPTION_KEY_<number>) right after the first phone's,
    labelled by the phone's last four digits, so the apps and the panel list one key per phone in WHATSAPP_NUMBERS.
    The apps used to get these from the connector's catalog only, which a server with this panel never asks."""
    from selfadmin import secret_formats as sf
    phones = sf.whatsapp_number_keys(numbers)
    out: dict = {}
    for k, meta in schema.items():
        if k in phones:
            continue
        out[k] = meta
        if k == sf.WA_KEY:
            for extra in phones:
                out[extra] = schema.get(extra) or {"required": False}
    for extra in phones:                              # no first phone's key in the template: at the end
        out.setdefault(extra, schema.get(extra) or {"required": False})
    for k, meta in out.items():
        if sf.is_whatsapp_key(k):
            meta["label"] = sf.whatsapp_label(k)
            if sf.WA_NUMBER_KEY.match(k):
                meta["description"] = (f"The 64-character key that unlocks the WhatsApp backup of the phone ending in "
                                       f"{k[-4:]}")
    return out


def required_keys() -> dict[str, str]:
    """{KEY: why} this installation needs: its AI provider's key and what its switched-on modules need
    (scripts/installer.py required_secrets). {} when the settings cannot be read (nothing is marked)."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("suslik_installer", os.path.join(ROOT, "scripts", "installer.py"))
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        return installer.required_secrets(installer.settings_now())
    except Exception as e:  # noqa: BLE001 — the panel still works without the marks
        print(f"warn: cannot tell which keys are required ({e.__class__.__name__})", file=sys.stderr)
        return {}


def main() -> None:
    os.makedirs(DATA, exist_ok=True)
    schema = parse_template(TEMPLATE)
    for key, why in required_keys().items():
        schema.setdefault(key, {"description": ""})
        schema[key]["required"] = True
        schema[key]["requiredBy"] = why
    values = read_secret_keys(SECRETS)

    # union: template keys (with docs) + any extra keys already in secrets.env (e.g. DEEPSEEK)
    for k in values:
        if k.startswith(("SLACK_CLIENT_ID_", "SLACK_CLIENT_SECRET_")):
            label = k.split("_", 3)[3].lower()
            what = "Client ID" if k.startswith("SLACK_CLIENT_ID_") else "Client Secret"
            schema.setdefault(k, {"description": f"Slack «{label}», only for the sign-in alternative: the app's "
                                  f"{what} (Basic Information). Not needed when SLACK_USER_TOKEN_"
                                  f"{label.upper()} is linked.", "required": False})
        elif k.startswith("GOOGLE_REFRESH_TOKEN_"):
            schema.setdefault(k, {"description": "Auto-managed OAuth refresh token "
                                  "('Connect Google account'; clear = unlink + revoke at Google).",
                                  "required": False})
        else:
            schema.setdefault(k, {"description": "", "required": False})

    # Slack: one paste per workspace. SLACK_USER_TOKEN_<LABEL> is a field, never a line of
    # secrets.env; "set" means the workspace is linked (scripts/slack_mcp.py keeps the token).
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import slack_mcp
    linked = slack_mcp.public_meta()
    slack_labels = sorted(set(slack_mcp.labels_in(values)) | set(linked))
    token_keys = {}
    for label in slack_labels:
        key = slack_mcp.TOKEN_PREFIX + label.upper()
        token_keys[key] = label
        schema[key] = {"description": f"Slack «{label}»: the User OAuth Token (xoxp-…) from your Slack app's "
                       "OAuth & Permissions page, after Install to Workspace. One paste links Slack; the bot is "
                       "not restarted, and the token is kept outside this file.", "required": False}

    # What the panel and the apps show next to each field (selfadmin/secret_formats.py).
    sys.path.insert(0, ROOT)
    from selfadmin import secret_formats
    schema = with_whatsapp_phones(schema, whatsapp_numbers())
    for k, meta in schema.items():
        meta.update(kind=secret_formats.kind(k), restarts=secret_formats.restarts_assistant(k),
                    format=secret_formats.hint(k))

    status = {}
    for k in schema:
        if k in token_keys:
            status[k] = {"set": token_keys[k] in linked, "preview": ""}
            continue
        v = values.get(k, "")
        status[k] = {"set": bool(v), "preview": (v[-4:] if len(v) > 4 else "")}

    # oauth-config: what the PANEL needs to start the Google consent redirect. client_id is a
    # public identifier (it appears in browser URLs); client_secret deliberately NOT included.
    oauth_cfg = {
        "client_id": values.get("GOOGLE_OAUTH_CLIENT_ID", ""),
        "redirect_uri": os.environ.get(
            "PANEL_OAUTH_REDIRECT") or f"https://{_domain()}/secure/secrets/oauth/google/callback",
    }

    # slack-oauth-config: what the panel needs for its Slack card (scripts/slack_mcp.py).
    slack_redirect = oauth_cfg["redirect_uri"].replace("/oauth/google/callback", "/oauth/slack/callback")
    slack_cfg = {
        "redirect_uri": slack_redirect,                     # the same panel as Google's callback
        "scope": ",".join(slack_mcp.SCOPES),
        "workspaces": {k: v for k, v in slack_mcp.labels_in(values).items()
                       if re.match(r"^\d+\.\d+$", v)},     # label -> client_id (public), only real ones
        "labels": slack_labels,
        "create_app_url": slack_mcp.create_app_link(slack_redirect),
    }

    for name, obj in (("schema.json", schema), ("status.json", status),
                      ("oauth-config.json", oauth_cfg), ("slack-oauth-config.json", slack_cfg)):
        tmp = os.path.join(DATA, name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(DATA, name))

    ensure_api_token(DATA, os.environ.get("SUSLIK_GATEWAY_KEYS") or os.path.expanduser("~/suslik-gateway/keys"))
    sys.stderr.write(f"refreshed {len(schema)} keys → {DATA}/(schema|status).json "
                     f"({sum(1 for s in status.values() if s['set'])} set)\n")


if __name__ == "__main__":
    main()
