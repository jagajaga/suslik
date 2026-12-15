# SPDX-License-Identifier: AGPL-3.0-only
"""Is this value the kind of thing that belongs in this secret? Checked where the owner types it
(the panel keeps its own copy, secrets-panel/app.py `format_problem`, because its container has
only that file; tests/test_slack_mcp.py holds both to the same cases), in the app's request
handler (selfadmin/appops.py) and again by the host applier.

2026-11-18: a Slack user token (xoxp-) and an app-level token (xapp-) were pasted into the Slack
app's Client ID / Client Secret fields, and Slack answered "Invalid client_id". Every message
here names the right field; none repeats the value.
"""
import re

_SLACK_TOKEN = re.compile(r"^(xox[pbaers]|xapp)-")
_SLACK_KIND = {
    "xoxp": "this is a Slack user token (xoxp-…): paste it in SLACK_USER_TOKEN_<workspace> "
            "(the Slack card's User OAuth Token field)",
    "xapp": "this is a Slack app-level token (xapp-…): it is not needed here and can be revoked; "
            "paste the User OAuth Token (xoxp-…) in SLACK_USER_TOKEN_<workspace>",
    "xoxb": "this is a Slack bot token (xoxb-…): not used here; paste the User OAuth Token (xoxp-…) "
            "in SLACK_USER_TOKEN_<workspace>",
}
_SLACK_OTHER = ("this is a Slack token: paste the User OAuth Token (xoxp-…) "
                "in SLACK_USER_TOKEN_<workspace>")


def _slack_token_kind(value: str) -> str:
    m = _SLACK_TOKEN.match(value)
    return _SLACK_KIND.get(m.group(1), _SLACK_OTHER) if m else ""


# WhatsApp: the first phone's backup key, and each further phone's in WHATSAPP_NUMBERS by its number
# (whatsapp-importer/import.sh reads WHATSAPP_DECRYPTION_KEY_<number>). 64 hex characters (0-9, a-f), which WhatsApp shows in
# groups of four: the spaces are dropped where the key is saved (normalise).
WA_KEY = "WHATSAPP_DECRYPTION_KEY"
WA_NUMBER_KEY = re.compile(r"^WHATSAPP_DECRYPTION_KEY_([0-9]{7,15})$")
WA_LABEL = "WhatsApp backup key"


def is_whatsapp_key(key: str) -> bool:
    return key == WA_KEY or bool(WA_NUMBER_KEY.match(key))


def whatsapp_number_keys(numbers: str) -> dict[str, str]:
    """{WHATSAPP_DECRYPTION_KEY_<number>: label} for each phone after the first in WHATSAPP_NUMBERS (space-separated),
    in its order. The label names the phone by its last four digits only (scripts/connector.py wa_number_keys)."""
    nums = str(numbers or "").split()
    first = nums[0] if nums else ""
    return {f"{WA_KEY}_{n}": whatsapp_label(f"{WA_KEY}_{n}") for n in nums[1:]
            if n != first and re.fullmatch(r"[0-9]{7,15}", n)}


def whatsapp_label(key: str) -> str:
    m = WA_NUMBER_KEY.match(key)
    return f"{WA_LABEL} (+{m.group(1)[-4:]})" if m else WA_LABEL


def normalise(key: str, value):
    """The value as it is saved: a WhatsApp key without the spaces of WhatsApp's groups of four."""
    if isinstance(value, str) and is_whatsapp_key(key) and re.fullmatch(r"[0-9A-Fa-f\s-]+", value.strip()):
        return re.sub(r"[\s-]", "", value).lower()
    return value


# Keys set only on the server (`./install secret KEY`), never through the app, the web panel or a staged change: circles'
# parser key, which only desk-llm-proxy reads (the circles design, jagajaga/suslik#94, §13 "Secrets").
HOST_ONLY = frozenset({"DESK_LLM_API_KEY"})
HOST_ONLY_WHY = "set it on the server itself: ./install secret {key} (it never goes through the app or a web page)"


def problem(key: str, value: str) -> str:
    """'' when the value may go in; otherwise why not, without the value."""
    if key in HOST_ONLY:
        return HOST_ONLY_WHY.format(key=key)
    v = value.strip()
    if is_whatsapp_key(key):
        return "" if re.fullmatch(r"[0-9a-fA-F]{64}", re.sub(r"[\s-]", "", v)) else \
            f"the {whatsapp_label(key)} is 64 characters, 0-9 and a-f (WhatsApp ▸ Chats ▸ Chat backup ▸ End-to-end encrypted backup)"
    if key.startswith("SLACK_USER_TOKEN_"):
        where = "a User OAuth Token starts with xoxp- (Slack app → OAuth & Permissions)"
        if re.match(r"^xoxp-[A-Za-z0-9-]{20,250}$", v):
            return ""
        if v.startswith("xoxp-"):
            return "that is not a whole Slack user token: copy the User OAuth Token again"
        if v.startswith("xapp-"):
            return f"this is an app-level token (xapp-…): not needed here and can be revoked; {where}"
        if v.startswith("xoxb-"):
            return f"this is a bot token (xoxb-…): not used here; {where}"
        return where
    if key.startswith("SLACK_CLIENT_ID_"):
        return _slack_token_kind(v) or ("" if re.match(r"^\d+\.\d+$", v)
                                        else "a Slack Client ID looks like 1234567890.1234567890")
    if key.startswith("SLACK_CLIENT_SECRET_"):
        return _slack_token_kind(v) or ("" if re.match(r"^[0-9a-f]{32}$", v)
                                        else "a Slack Client Secret is 32 characters 0-9 a-f")
    if key == "GOOGLE_OAUTH_CLIENT_ID":
        return "" if v.endswith(".apps.googleusercontent.com") else \
            "a Google Client ID ends with .apps.googleusercontent.com"
    if key == "GOOGLE_OAUTH_CLIENT_SECRET":
        if v.endswith(".apps.googleusercontent.com"):
            return "this is the Google Client ID: paste it in GOOGLE_OAUTH_CLIENT_ID"
        if v.startswith(("ya29.", "1//")):
            return "this is a Google access or refresh token, not the client secret"
        return ""
    kind = _slack_token_kind(v)
    return kind


# What an app or a page may show next to a field, before anything is typed: a sentence and, when
# the kind is strict, a pattern to check as the owner types. problem() stays the authority.
_HINTS = (
    ("SLACK_USER_TOKEN_", True, r"^xoxp-[A-Za-z0-9-]{20,250}$",
     "the User OAuth Token: starts with xoxp- (Slack app → OAuth & Permissions, after Install to Workspace)"),
    ("SLACK_CLIENT_ID_", True, r"^\d+\.\d+$", "the Slack app's Client ID, like 1234567890.1234567890 (Basic Information)"),
    ("SLACK_CLIENT_SECRET_", True, r"^[0-9a-f]{32}$", "the Slack app's Client Secret: 32 characters 0-9 a-f"),
    ("GOOGLE_OAUTH_CLIENT_ID", False, r"^.+\.apps\.googleusercontent\.com$",
     "the OAuth client's Client ID: ends with .apps.googleusercontent.com"),
    ("GOOGLE_OAUTH_CLIENT_SECRET", False, "",
     "the OAuth client's Client secret (not the Client ID, not an access or refresh token)"),
    (WA_KEY, True, r"^[\s-]*(?:[0-9A-Fa-f][\s-]*){64}$", "64 characters, 0-9 and a-f"),
)


def hint(key: str) -> dict:
    """{"hint": sentence, "pattern": regex or ""} for a key; {} when anything goes (any value that
    is not a Slack token)."""
    for name, prefix, pattern, text in _HINTS:
        if key.startswith(name) if prefix else key == name:
            return {"hint": text, "pattern": pattern}
    return {}


# Keys whose change needs no restart of the assistant: the Slack app's keys and user tokens (the
# Slack proxy reads them), and TEST_DUMMY_* (nothing reads them; for checking an apply end to end).
GATEWAY_FREE_PREFIXES = ("SLACK_CLIENT_ID_", "SLACK_CLIENT_SECRET_", "SLACK_USER_TOKEN_", "TEST_DUMMY_")


def restarts_assistant(key: str) -> bool:
    return not key.startswith(GATEWAY_FREE_PREFIXES)


def kind(key: str) -> str:
    """Which part of the panel a key belongs to: a Google account, a Slack workspace, or a plain secret."""
    for prefix, name in (("GOOGLE_REFRESH_TOKEN_", "google_token"), ("SLACK_USER_TOKEN_", "slack_user_token"),
                         ("SLACK_CLIENT_ID_", "slack_client_id"), ("SLACK_CLIENT_SECRET_", "slack_client_secret")):
        if key.startswith(prefix):
            return name
    return "secret"
