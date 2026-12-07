#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Slack for the assistant, read and write, through Slack's own MCP server (https://mcp.slack.com/mcp).

Slack's MCP server takes a user token from an OAuth flow of a Slack app registered for the
purpose (no dynamic client registration), and only internal or Marketplace apps may use it. So
each workspace gets its own small internal app, made from the manifest this module prints. The
OpenClaw gateway cannot hold such a pre-registered client (2026.11.4 has no client_id/secret in
`mcp.servers.*.oauth`), so the flow is the same one the secrets panel already does for Google:

  panel (behind the login)  — state + PKCE, redirect to Slack, the callback stages {label, code, verifier}
  host (this module, called by scripts/apply-staged-secrets.py) — exchanges the code with the app's
       client secret from secrets.env, writes the user token to <state>/slack/<label>.token (0600)
  slack-mcp-proxy (Caddy)   — http://slack-mcp-proxy:8000/<label>/mcp → https://mcp.slack.com/mcp,
       adding "Authorization: Bearer <token>" read from that file on every request

The token never enters the assistant's container: the gateway sees an MCP server without
credentials. (On the older layout the client secret sits in secrets.env, which the gateway reads
like every other secret there; without the owner's consent in his browser it yields nothing.)

Read and write (owner, 2026-11-18: "slack must be r/w"): the app asks for every user scope Slack's
MCP server lists, and the gateway exposes all its tools: search and read, and also send,
schedule and draft messages, reactions, canvases, lists, file uploads, opening conversations.
What the assistant may do with them is its rule, not a scope: anything other people will see
goes out only after the owner approves the exact text and destination
(openclaw/skills/slack/SKILL.md).

CLI (host):  slack_mcp.py manifest | server-config LABEL | status | check LABEL | unlink LABEL
"""
import argparse
import base64
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUTHORIZE_URL = "https://slack.com/oauth/v2_user/authorize"
TOKEN_URL = "https://slack.com/api/oauth.v2.user.access"
REVOKE_URL = "https://slack.com/api/auth.revoke"
MCP_URL = "https://mcp.slack.com/mcp"
PROXY_SERVICE = "slack-mcp-proxy"
GATEWAY_SERVICE = "openclaw-gateway"

LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
ID_PREFIX, SECRET_PREFIX = "SLACK_CLIENT_ID_", "SLACK_CLIENT_SECRET_"
# The one-paste way: the app's "User OAuth Token" (OAuth & Permissions, after "Install to
# Workspace"). Entered like a secret, but never written to secrets.env: the host checks it with
# auth.test and stores it like a token from the consent flow (link_token).
TOKEN_PREFIX = "SLACK_USER_TOKEN_"
USER_TOKEN_RE = re.compile(r"^xoxp-[A-Za-z0-9-]{20,250}$")
AUTH_TEST_URL = "https://slack.com/api/auth.test"

# User-token scopes per tool of Slack's MCP server (https://docs.slack.dev/ai/mcp-server/#oauth-scopes);
# together they are exactly the server's scopes_supported
# (https://mcp.slack.com/.well-known/oauth-protected-resource, 2026-11-18).
READ_SCOPES = (
    "search:read.public", "search:read.private", "search:read.mpim", "search:read.im",  # search messages
    "search:read.files", "search:read.users",                                          # search files, users
    "channels:history", "groups:history", "mpim:history", "im:history",                # read channel/thread
    "channels:read", "groups:read", "mpim:read", "im:read",                            # list channels/members
    "users:read", "users:read.email",                                                  # user profiles
    "files:read", "canvases:read", "lists:read", "reactions:read", "emoji:read",
)
WRITE_SCOPES = (
    "chat:write",                                                    # send, schedule, draft messages
    "reactions:write",                                               # add reactions
    "canvases:write",                                                # create/update canvases
    "lists:write",                                                   # create/update lists and records
    "files:write",                                                   # upload files
    "channels:write", "groups:write", "im:write", "mpim:write",      # create channels, open DMs
)
SCOPES = READ_SCOPES + WRITE_SCOPES
WRITE_SCOPE_RE = re.compile(r":write\b")

# The gateway's tool filter for a workspace: every tool Slack serves (owner: read and write).
TOOL_INCLUDE = ("slack_*",)



def state_dir() -> str:
    base = os.environ.get("MYBOT_STATE_DIR") or os.path.expanduser("~/.local/state/suslik")
    return os.path.join(base, "slack")


def server_name(label: str) -> str:
    return f"slack-{label}"


def redirect_uri(domain: str) -> str:
    return f"https://{domain}/secure/secrets/oauth/slack/callback"


def manifest(redirect: str, name: str = "Assistant") -> dict:
    """The Slack app: user scopes only (it acts as the owner), no bot user, MCP on, no token
    rotation (a user token that does not expire, so nothing has to refresh it). Without a
    redirect (the apps' token paste: Settings ▸ Connections ▸ Slack) the app has no OAuth
    callback; "Install to Workspace" still gives the User OAuth Token."""
    return {
        "display_information": {
            "name": name,
            "description": "Lets my personal assistant search, read and (with my OK) write in Slack for me.",
            "background_color": "#2c2d30",
        },
        "oauth_config": {**({"redirect_urls": [redirect]} if redirect else {}), "scopes": {"user": list(SCOPES)}},
        "settings": {
            "is_mcp_enabled": True,
            "org_deploy_enabled": False,
            "socket_mode_enabled": False,
            "token_rotation_enabled": False,
        },
    }


def create_app_link(redirect: str, name: str = "Assistant") -> str:
    """Slack's documented share link for a manifest (docs.slack.dev/app-manifests)."""
    body = json.dumps(manifest(redirect, name), separators=(",", ":"))
    return "https://api.slack.com/apps?new_app=1&manifest_json=" + urllib.parse.quote(body, safe="")


def server_config(label: str, enabled: bool = False) -> dict:
    """mcp.servers.slack-<label> for openclaw.json (`openclaw config set ... --strict-json`)."""
    return {"url": f"http://{PROXY_SERVICE}:8000/{label}/mcp", "transport": "streamable-http",
            "enabled": enabled, "requestTimeoutMs": 60000, "toolFilter": {"include": list(TOOL_INCLUDE)}}


def labels_in(secrets: dict) -> dict:
    """{label: client_id} for every SLACK_CLIENT_ID_<LABEL> line in secrets.env (empty = not yet)."""
    out = {}
    for key, val in secrets.items():
        if key.startswith(ID_PREFIX):
            label = key[len(ID_PREFIX):].lower()
            if LABEL_RE.match(label):
                out[label] = val.strip()
    return out


def _post(url: str, form: dict, basic: tuple[str, str] | None = None, bearer: str = "") -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode())
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    if basic:
        cred = base64.b64encode(f"{basic[0]}:{basic[1]}".encode()).decode()
        req.add_header("Authorization", f"Basic {cred}")
    if bearer:
        req.add_header("Authorization", f"Bearer {bearer}")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def exchange(code: str, verifier: str, redirect: str, client_id: str, client_secret: str) -> dict:
    """Code → user token (oauth.v2.user.access, client credentials by HTTP Basic, PKCE verifier)."""
    tok = _post(TOKEN_URL, {"grant_type": "authorization_code", "code": code,
                            "redirect_uri": redirect, "code_verifier": verifier},
                basic=(client_id, client_secret))
    if not tok.get("ok"):
        raise ValueError(f"slack refused the code: {str(tok.get('error') or 'unknown')[:60]}")
    return tok


def token_of(tok: dict) -> str:
    """oauth.v2.user.access puts the user token at the top; oauth.v2.access under authed_user."""
    access = tok.get("access_token") or (tok.get("authed_user") or {}).get("access_token") or ""
    return access if isinstance(access, str) and access.startswith("xox") else ""


def _write_private(path: str, data: str) -> None:
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(data)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def save(label: str, tok: dict, directory: str | None = None) -> dict:
    """Store the token for the proxy, the route that uses it, and what may be shown (no token)."""
    if not LABEL_RE.match(label):
        raise ValueError("bad label")
    access = token_of(tok)
    if not access:
        raise ValueError("slack answered without a user token")
    d = directory or state_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)
    granted = str(tok.get("scope") or (tok.get("authed_user") or {}).get("scope") or "")
    team = tok.get("team") or {}
    meta = {
        "label": label,
        "team_id": str(team.get("id") or ""),
        "team": str(team.get("name") or ""),
        "user_id": str((tok.get("authed_user") or {}).get("id") or tok.get("user_id") or ""),
        "user": str(tok.get("user_name") or ""),
        "scopes": sorted(s for s in granted.split(",") if s),
        "write_scopes": sorted(s for s in granted.split(",") if s and WRITE_SCOPE_RE.search(s)),
        "linked_at": int(time.time()),
        # with token rotation off Slack sends neither; kept so a rotating app is noticed
        "expires_in": tok.get("expires_in"),
        "has_refresh_token": bool(tok.get("refresh_token")),
    }
    _write_private(os.path.join(d, f"{label}.token"), access)   # no newline: sent as is
    secret_meta = {**meta, "refresh_token": tok.get("refresh_token") or ""}
    _write_private(os.path.join(d, f"{label}.json"), json.dumps(secret_meta, indent=2))
    _write_private(os.path.join(d, f"{label}.caddy"), f"import slack_workspace {label}\n")
    return meta


def auth_test(token: str) -> tuple[dict, list[str]]:
    """Slack's auth.test for a token: (answer, granted scopes from the X-OAuth-Scopes header)."""
    req = urllib.request.Request(AUTH_TEST_URL, data=b"", method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req, timeout=30) as r:
        scopes = [x.strip() for x in (r.headers.get("X-OAuth-Scopes") or "").split(",") if x.strip()]
        return json.load(r), scopes


def link_token(label: str, token: str, directory: str | None = None) -> dict:
    """The owner pasted his app's User OAuth Token: check it with Slack, then store it exactly as
    the consent flow would. Raises ValueError with a short reason that never contains the token."""
    if not LABEL_RE.match(label):
        raise ValueError(f"bad label: {label[:20]!r}")
    token = token.strip()
    if not USER_TOKEN_RE.match(token):
        raise ValueError("not a Slack User OAuth Token (it starts with xoxp-)")
    try:
        who, scopes = auth_test(token)
    except urllib.error.HTTPError as e:
        raise ValueError(f"auth.test HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        raise ValueError(f"auth.test failed: {type(e).__name__}") from None
    if not who.get("ok"):
        raise ValueError(f"slack refused the token: {str(who.get('error') or 'unknown')[:60]}")
    return save(label, {"access_token": token, "scope": ",".join(scopes),
                        "team": {"id": who.get("team_id"), "name": who.get("team")},
                        "user_id": who.get("user_id"), "user_name": who.get("user")}, directory)


def summary(meta: dict) -> str:
    """One line for the owner: what got linked and whether the assistant can write there."""
    team = meta.get("team") or meta.get("team_id") or "?"
    user = meta.get("user") or meta.get("user_id") or "?"
    return (f"Slack «{meta.get('label')}» linked: {team}/{user}, {len(meta.get('scopes') or [])} scopes, "
            f"write: {'yes' if 'chat:write' in (meta.get('scopes') or []) else 'no'}")


def public_meta(directory: str | None = None) -> dict:
    """{label: meta without secrets} for every linked workspace (for the panel)."""
    d = directory or state_dir()
    out = {}
    try:
        names = sorted(os.listdir(d))
    except FileNotFoundError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        label = name[:-5]
        if not LABEL_RE.match(label) or not os.path.exists(os.path.join(d, f"{label}.token")):
            continue
        try:
            with open(os.path.join(d, name), encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        meta.pop("refresh_token", None)
        out[label] = meta
    return out


def forget(label: str, directory: str | None = None) -> str:
    """Remove a workspace's files; returns the token that was there (for revoking)."""
    d = directory or state_dir()
    token = ""
    try:
        with open(os.path.join(d, f"{label}.token"), encoding="utf-8") as f:
            token = f.read().strip()
    except FileNotFoundError:
        pass
    for ext in ("token", "json", "caddy"):
        try:
            os.remove(os.path.join(d, f"{label}.{ext}"))
        except FileNotFoundError:
            pass
    return token


def _compose(args: list[str], root: str = ROOT, stdin: str | None = None) -> subprocess.CompletedProcess:
    """docker-compose in this checkout with the instance's project name (as sync-secrets.sh does)."""
    cmd = ". config/instance_settings.sh && docker-compose " + " ".join(args)
    return subprocess.run(["bash", "-c", cmd], cwd=root, check=False, timeout=180,
                          capture_output=True, text=True, input=stdin)


# Runs inside the gateway container (it reaches the proxy; the host does not): initialize, then
# tools/list, as the gateway would. Prints the tool names as JSON, or "ERROR <what>".
_PROBE = r"""
import json, sys, urllib.error, urllib.request
URL = sys.argv[1]
def post(body, sid=None):
    h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if sid:
        h["Mcp-Session-Id"] = sid
    r = urllib.request.urlopen(urllib.request.Request(URL, data=json.dumps(body).encode(), headers=h), timeout=30)
    sid = r.headers.get("Mcp-Session-Id") or sid
    raw = r.read().decode()
    for line in raw.splitlines():
        if line.startswith("data:"):
            raw = line[5:]
    return (json.loads(raw) if raw.strip() else {}), sid
try:
    _, sid = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "slack-mcp-check", "version": "1"}}})
    post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    tools, _ = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sid)
    print(json.dumps(sorted(t["name"] for t in tools["result"]["tools"])))
except urllib.error.HTTPError as e:
    print("ERROR HTTP", e.code, e.read()[:200].decode("utf-8", "replace"))
except Exception as e:
    print("ERROR", type(e).__name__, str(e)[:200])
"""


def check(label: str, root: str = ROOT) -> list[str] | str:
    """The tools Slack's MCP server lists for this workspace through the proxy, or the error."""
    url = f"http://{PROXY_SERVICE}:8000/{label}/mcp"
    r = _compose(["exec", "-T", GATEWAY_SERVICE, "python3", "-", url], root, stdin=_PROBE)
    out = (r.stdout or "").strip().splitlines()
    last = out[-1] if out else f"ERROR rc={r.returncode}"
    try:
        return json.loads(last)
    except json.JSONDecodeError:
        return last


def restart_proxy(root: str = ROOT) -> bool:
    """The proxy reads tokens per request, but a NEW workspace is a new route: restart it.
    Restarting it touches nothing else (the gateway keeps running)."""
    os.makedirs(state_dir(), mode=0o700, exist_ok=True)
    up = _compose(["up", "-d", "--no-deps", PROXY_SERVICE], root)
    rs = _compose(["restart", PROXY_SERVICE], root)
    return up.returncode == 0 and rs.returncode == 0


def set_server(label: str, enabled: bool, root: str = ROOT) -> bool:
    """Switch the gateway's `slack-<label>` MCP server on or off (hot reload; no restart)."""
    # `openclaw mcp configure` needs an admin connection the container CLI does not have
    # (trusted-proxy auth: loopback is read-only); `config set` is what selfadmin uses too.
    # On: the whole entry (a workspace linked for the first time has none yet). Off: just the flag.
    path, value = ((f"mcp.servers.{server_name(label)}", json.dumps(server_config(label, True)))
                   if enabled else (f"mcp.servers.{server_name(label)}.enabled", "false"))
    r = _compose(["exec", "-T", GATEWAY_SERVICE, "openclaw", "config", "set", path,
                  shlex.quote(value), "--strict-json"], root)
    return r.returncode == 0


def link(req: dict, secrets: dict, directory: str | None = None) -> dict:
    """A staged panel request {label, code, verifier, redirect_uri} → token stored. Raises
    ValueError with a short reason (never containing a secret) when it cannot."""
    label = str(req.get("label") or "")
    if not LABEL_RE.match(label):
        raise ValueError(f"bad label: {label[:20]!r}")
    cid = secrets.get(ID_PREFIX + label.upper(), "").strip()
    csec = secrets.get(SECRET_PREFIX + label.upper(), "").strip()
    if not cid or not csec:
        raise ValueError(f"{ID_PREFIX}{label.upper()} / {SECRET_PREFIX}{label.upper()} not set")
    code = str(req.get("code") or "")
    if not code or len(code) > 512:
        raise ValueError("missing code")
    try:
        tok = exchange(code, str(req.get("verifier") or ""), str(req.get("redirect_uri") or ""), cid, csec)
    except urllib.error.HTTPError as e:
        raise ValueError(f"token exchange HTTP {e.code}") from None
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        raise ValueError(f"token exchange failed: {type(e).__name__}") from None
    return save(label, tok, directory)


def unlink(label: str, directory: str | None = None) -> bool:
    """Revoke the token at Slack (best effort) and remove it."""
    token = forget(label, directory)
    if not token:
        return False
    try:
        _post(REVOKE_URL, {}, bearer=token)
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        pass
    return True


def _domain() -> str:
    sys.path.insert(0, os.path.join(ROOT, "config"))
    import instance_settings
    return instance_settings.get("DOMAIN")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("manifest", help="print the app manifest and its 'create app' link")
    m.add_argument("--name", default="Assistant")
    sc = sub.add_parser("server-config", help="the gateway's mcp.servers entry for a workspace (JSON)")
    sc.add_argument("label")
    sub.add_parser("status", help="linked workspaces (no tokens)")
    c = sub.add_parser("check", help="list the tools Slack serves for a workspace, through the proxy")
    c.add_argument("label")
    u = sub.add_parser("unlink", help="revoke and remove one workspace's token")
    u.add_argument("label")
    a = p.parse_args(argv)
    if a.cmd == "manifest":
        redirect = redirect_uri(_domain())
        print(json.dumps(manifest(redirect, a.name), indent=2))
        print(create_app_link(redirect, a.name))
    elif a.cmd == "server-config":
        if not LABEL_RE.match(a.label):
            p.error("bad label")
        print(json.dumps(server_config(a.label)))
    elif a.cmd == "status":
        print(json.dumps(public_meta(), indent=2, ensure_ascii=False))
    elif a.cmd == "check":
        if not LABEL_RE.match(a.label):
            p.error("bad label")
        res = check(a.label)
        print(json.dumps(res) if isinstance(res, list) else res)
        return 0 if isinstance(res, list) else 1
    elif a.cmd == "unlink":
        if not LABEL_RE.match(a.label):
            p.error("bad label")
        print("revoked and removed" if unlink(a.label) else "nothing linked under that label")
        restart_proxy()
        set_server(a.label, False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
