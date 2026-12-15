#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Apply web-panel staged secret changes into secrets.env, then reload only the bot gateway.

This is the ONLY component that touches the real secrets.env, and it runs host-side as the human user
(triggered by the secrets-apply.path systemd unit when the panel drops apply.request). The web container
has no Docker access and never sees this file.

Flow: read staged.json -> validate -> merge into secrets.env (atomic, chmod 600) -> sync-secrets.sh
(recreates ONLY openclaw-gateway; the running backfill feeder is never touched) -> refresh status.json
-> clear staged.json + apply.request. Secret VALUES are never logged.
"""
import base64
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRETS = os.path.join(ROOT, "secrets.env")
DATA = os.environ.get("PANEL_DATA", os.path.join(ROOT, "secrets-panel", "data"))
STAGED = os.path.join(DATA, "staged.json")
APPLY_FLAG = os.path.join(DATA, "apply.request")
AUDIT = os.path.join(DATA, "audit.log")
SYNC = os.path.join(ROOT, "scripts", "sync-secrets.sh")
REFRESH = os.path.join(ROOT, "scripts", "refresh-secrets-status.py")
# Google OAuth: the panel stages {label, code, verifier}; ONLY this host-side script holds
# client_secret and the resulting refresh tokens (web tier stays powerless).
OAUTH_REQ = os.path.join(DATA, "oauth-request.json")
ACCOUNTS = os.path.join(DATA, "google-accounts.json")
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
TOKEN_PREFIX = "GOOGLE_REFRESH_TOKEN_"
# Slack (scripts/slack_mcp.py): the panel stages {label, code, verifier}; the token goes to a file
# only the slack-mcp-proxy reads. Neither it nor the Slack app's client keys are used by the
# gateway, so linking a workspace or setting those keys never restarts the bot.
SLACK_REQ = os.path.join(DATA, "slack-oauth-request.json")
SLACK_WS = os.path.join(DATA, "slack-workspaces.json")
SLACK_RESULT = os.path.join(DATA, "slack-result.json")      # label -> last outcome, for the panel card
SLACK_TOKEN_PREFIX = "SLACK_USER_TOKEN_"                     # never written to secrets.env
# Slack's keys and TEST_DUMMY_* (a key nothing reads, for checking a whole apply cycle end to end)
# need no restart: selfadmin/secret_formats.py GATEWAY_FREE_PREFIXES, kept in step by a test.
GATEWAY_FREE_PREFIXES = ("SLACK_CLIENT_ID_", "SLACK_CLIENT_SECRET_", SLACK_TOKEN_PREFIX, "TEST_DUMMY_")
# For the panel and, through its internal API, the apps: when and by whom each key last changed,
# and how the last apply went. Key names, times and sentences only.
CHANGES_FILE, LAST_FILE = "changes.json", "apply-last.json"

KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
MAX_VALUE_LEN = 8192


def audit(action: str, detail: str = "") -> None:
    try:
        with open(AUDIT, "a", encoding="utf-8") as f:
            f.write(f"{int(time.time())}\thost\t{action}\t{detail}\n")
    except OSError as e:
        # never fail the apply because the audit line couldn't be written — but say so
        print(f"warn: audit write failed: {e}", file=sys.stderr)


def merge_secrets(changes: dict[str, str | None]) -> list[str]:
    """Apply {KEY: value|None} to secrets.env, preserving order/comments. Returns touched keys."""
    try:
        # split("\n") NOT splitlines(): the latter also splits on U+2028/U+2029, which would turn a
        # crafted secret value into injected env lines on re-read. Defense-in-depth behind safe_value.
        with open(SECRETS, encoding="utf-8") as f:
            content = f.read()
        lines = content.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
    except FileNotFoundError:
        lines = []
    touched, seen = [], set()
    out = []
    for line in lines:
        m = re.match(r"^([A-Z][A-Z0-9_]*)=", line)
        if m and m.group(1) in changes:
            key = m.group(1)
            seen.add(key)
            val = changes[key]
            if val is None:
                touched.append(key)
                continue                     # drop the line (clear)
            out.append(f"{key}={val}")
            touched.append(key)
        else:
            out.append(line)
    for key, val in changes.items():         # new keys not already present
        if key not in seen and val is not None:
            out.append(f"{key}={val}")
            touched.append(key)

    tmp = SECRETS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, SECRETS)
    return touched


def main() -> None:
    # systemd already serializes starts of this oneshot unit; the flock is belt-and-braces so a
    # manual invocation can never race a unit-triggered one (both run docker-compose).
    os.makedirs(DATA, exist_ok=True)
    # F-040: this dir is the ONLY authorization boundary for a filesystem-triggered apply — the
    # panel's Authelia/2FA check is upstream and is bypassed by anyone who can drop apply.request
    # here. Refuse if it's group/world-writable so a non-owner process (or an rw-mounting container)
    # can't inject a staged secret change. The panel container runs as the owner (uid 1000).
    _mode = os.stat(DATA).st_mode
    if _mode & 0o022:
        sys.exit(f"apply-staged-secrets: refusing — {DATA} is group/world-writable "
                 f"(mode {oct(_mode & 0o777)}); tighten it with: chmod 700 {DATA}")
    with open(os.path.join(DATA, ".apply.lock"), "w") as lockf:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        _run()
        for _ in range(8):     # requests that arrived while the gateway was reloading
            if not pending():
                break
            _run()


def _read_secrets() -> dict[str, str]:
    """Current {KEY: value} from secrets.env (host-side only; values never leave this process)."""
    out: dict[str, str] = {}
    try:
        with open(SECRETS, encoding="utf-8") as f:
            for line in f.read().split("\n"):
                m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
                if m:
                    out[m.group(1)] = m.group(2)
    except FileNotFoundError:
        pass
    return out


def _update_accounts(label: str, meta: dict | None) -> None:
    """Maintain google-accounts.json (panel-readable display data: email + linked_at, NO tokens)."""
    try:
        with open(ACCOUNTS, encoding="utf-8") as f:
            acc = json.load(f)
    except (OSError, json.JSONDecodeError):
        acc = {}
    if meta is None:
        acc.pop(label, None)
    else:
        acc[label] = meta
    tmp = ACCOUNTS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(acc, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)          # same uid (1000) as the panel container -> readable there
    os.replace(tmp, ACCOUNTS)


def _email_from_id_token(id_token: str) -> str:
    """Best-effort email from Google's id_token JWT payload. No signature check needed: the token
    came straight from Google's token endpoint over TLS in our own request."""
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return str(json.loads(base64.urlsafe_b64decode(payload)).get("email") or "")
    except Exception:
        return ""


def _revoke_google(token: str) -> None:
    """Best-effort revoke at Google when an account is unlinked (so no live token dangles)."""
    if not token:
        return
    try:
        req = urllib.request.Request(REVOKE_URL,
                                     data=urllib.parse.urlencode({"token": token}).encode())
        urllib.request.urlopen(req, timeout=20).close()
        audit("oauth_revoked", "ok")
    except (urllib.error.URLError, OSError) as e:
        audit("oauth_revoke_failed", str(e)[:120])


def _reload_gateway() -> bool:
    """Recreate ONLY openclaw-gateway (sync-secrets.sh) so the bot picks up the new secrets.env.
    Output is captured (it may echo container state); failures are audited. Never touches the feeder.
    True when it came back."""
    try:
        r = subprocess.run(["bash", SYNC], cwd=ROOT, check=False, timeout=180,
                           capture_output=True, text=True)
        if r.returncode != 0:
            audit("reload_failed", f"rc={r.returncode} {(r.stderr or '')[-200:]}")
            return False
        return True
    except (subprocess.TimeoutExpired, OSError) as e:
        audit("reload_error", str(e)[:120])
        return False


def _handle_oauth() -> bool:
    """Exchange a panel-staged auth code for a refresh token; store as GOOGLE_REFRESH_TOKEN_<LABEL>.
    Returns True if an account was linked (caller reloads the gateway so the bot's google-actions skill,
    which reads these tokens from ITS OWN env, sees the new account — else it only sees tokens present at
    the gateway's last restart)."""
    try:
        with open(OAUTH_REQ, encoding="utf-8") as f:
            req = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        audit("oauth_error", f"unreadable oauth-request: {e}")
        return False
    finally:
        try:
            os.remove(OAUTH_REQ)            # single-use: consume before any network I/O
        except FileNotFoundError:
            pass
    label = str(req.get("label") or "")
    if not LABEL_RE.match(label):
        audit("oauth_error", f"bad label: {label[:20]!r}")
        return False
    sec = _read_secrets()
    cid, csec = sec.get("GOOGLE_OAUTH_CLIENT_ID", ""), sec.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
    if not cid or not csec:
        audit("oauth_error", "GOOGLE_OAUTH_CLIENT_ID/SECRET not set")
        return False
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": str(req.get("code") or ""),
        "client_id": cid, "client_secret": csec,
        "redirect_uri": str(req.get("redirect_uri") or ""),
        "code_verifier": str(req.get("verifier") or ""),
    }).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=body), timeout=30) as r:
            tok = json.load(r)
    except urllib.error.HTTPError as e:
        audit("oauth_error", f"token exchange HTTP {e.code}: {e.read()[:120].decode('utf-8', 'replace')}")
        return False
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        audit("oauth_error", f"token exchange failed: {str(e)[:120]}")
        return False
    refresh = tok.get("refresh_token")
    if not refresh:
        audit("oauth_error", "response had no refresh_token (consent not granted?)")
        return False
    merge_secrets({TOKEN_PREFIX + label.upper(): refresh})
    email = _email_from_id_token(str(tok.get("id_token") or ""))
    _update_accounts(label, {"email": email, "linked_at": int(time.time())})
    audit("oauth_linked", f"{label} {email}")     # email is identity info, not a secret
    return True


def _slack():
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import slack_mcp
    return slack_mcp


def _publish_slack_workspaces() -> None:
    """slack-workspaces.json for the panel: label -> team, user, scopes, linked_at. No tokens."""
    tmp = SLACK_WS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_slack().public_meta(), f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)          # same uid (1000) as the panel container -> readable there
    os.replace(tmp, SLACK_WS)


def _handle_slack() -> bool:
    """Exchange a panel-staged Slack code for the workspace's user token (scripts/slack_mcp.py),
    then make the proxy route it and switch the gateway's MCP server on. No gateway restart."""
    try:
        with open(SLACK_REQ, encoding="utf-8") as f:
            req = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        audit("slack_error", f"unreadable request: {type(e).__name__}")
        req = None
    finally:
        try:
            os.remove(SLACK_REQ)            # single-use: consume before any network I/O
        except FileNotFoundError:
            pass
    if not isinstance(req, dict):
        return False
    slack = _slack()
    label = str(req.get("label") or "")
    try:
        meta = slack.link(req, _read_secrets())
    except ValueError as e:
        audit("slack_error", str(e)[:160])
        _slack_result(label, False, f"not linked: {e}")
        return False
    _finish_slack_link(meta)
    return True


def _slack_result(label: str, ok: bool, message: str) -> None:
    """What the panel's Slack card shows under the workspace: the last try and how it went."""
    if not label or not _slack().LABEL_RE.match(label):
        return
    try:
        with open(SLACK_RESULT, encoding="utf-8") as f:
            res = json.load(f)
    except (OSError, json.JSONDecodeError):
        res = {}
    res[label] = {"ok": ok, "message": message[:300], "at": int(time.time())}
    tmp = SLACK_RESULT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SLACK_RESULT)


def _link_slack_token(label: str, token: str | None) -> tuple[bool, str]:
    """SLACK_USER_TOKEN_<LABEL> from the panel or the phone: check it with Slack (auth.test) and
    store it like the consent flow does; None unlinks. The value never reaches secrets.env."""
    slack = _slack()
    if not slack.LABEL_RE.match(label):
        audit("slack_error", f"bad label: {label[:20]!r}")
        return False, "bad workspace name"
    if token is None:
        removed = slack.unlink(label)
        slack.restart_proxy(ROOT)
        slack.set_server(label, False, ROOT)
        audit("slack_unlinked", label if removed else f"{label} (nothing linked)")
        _slack_result(label, True, "unlinked" if removed else "nothing was linked")
        _publish_slack_workspaces()
        return True, "unlinked" if removed else "nothing was linked"
    try:
        meta = slack.link_token(label, token)
    except ValueError as e:
        audit("slack_error", f"{label}: {str(e)[:160]}")
        _slack_result(label, False, f"not linked: {e}")
        return False, f"not linked: {e}"
    return _finish_slack_link(meta)


def _finish_slack_link(meta: dict) -> tuple[bool, str]:
    """After a token is stored (either way): route it, switch the gateway's server on, look at
    the tools Slack serves, and tell the panel. No gateway restart."""
    slack = _slack()
    label = meta["label"]
    audit("slack_linked", f"{label} team={meta['team'] or meta['team_id']} scopes={len(meta['scopes'])}"
          + (" (token expires: rotation is on)" if meta["expires_in"] else ""))
    if not slack.restart_proxy(ROOT):
        audit("slack_error", "slack-mcp-proxy did not start")
    if not slack.set_server(label, True, ROOT):
        audit("slack_error", f"could not switch on mcp server {slack.server_name(label)}")
    tools = slack.check(label, ROOT)          # what the gateway will see, through the proxy
    audit("slack_check", f"{label} " + (f"{len(tools)} tools" if isinstance(tools, list) else str(tools)[:120]))
    line = slack.summary(meta)
    ok = isinstance(tools, list)
    message = f"{line}, {len(tools)} tools" if ok else f"{line}; but Slack's MCP server: {tools}"
    _slack_result(label, ok, message)
    _publish_slack_workspaces()
    return ok, message


def gateway_needs(keys) -> bool:
    """Whether a change to these secrets.env keys needs the gateway recreated."""
    return any(not k.startswith(GATEWAY_FREE_PREFIXES) for k in keys)


# Changes the owner made from his phone (selfadmin/appops.py), proven there by the phone's key:
# a file only this user can write, outside every container's reach.
APP_STAGED = os.path.join(os.environ.get("MYBOT_STATE_DIR") or os.path.expanduser("~/.local/state/suslik"),
                          "selfadmin", "app-staged-secrets.json")


def _take_app() -> tuple[dict | None, list[dict]]:
    """The phone's changes and the requests they came in ({id, keys, device}), consumed."""
    try:
        with open(APP_STAGED, encoding="utf-8") as f:
            payload = json.load(f)
        os.remove(APP_STAGED)
    except FileNotFoundError:
        return None, []
    except (OSError, json.JSONDecodeError) as e:
        audit("error", f"unreadable app changes: {type(e).__name__}")
        try:
            os.remove(APP_STAGED)
        except OSError:
            pass
        return None, []
    changes = payload.get("changes") if isinstance(payload, dict) else None
    requests = payload.get("requests") if isinstance(payload, dict) else None
    requests = [r for r in requests or [] if isinstance(r, dict) and isinstance(r.get("id"), str)]
    return (changes if isinstance(changes, dict) else None), requests


def _appops():
    sys.path.insert(0, ROOT)
    from selfadmin import appops
    return appops


def _report(requests: list[dict], state: str, message: str) -> None:
    """How the apply goes, per app request (selfadmin/appops.py apply_state)."""
    for r in requests:
        try:
            _appops().apply_state(r["id"], state, [k for k in r.get("keys") or [] if isinstance(k, str)], message)
        except (OSError, ValueError) as e:
            audit("error", f"apply state: {type(e).__name__}")


def _write_json(path: str, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)          # same uid (1000) as the panel container -> readable there
    os.replace(tmp, path)


def _record(keys, sources: dict, state: str, message: str) -> None:
    """changes.json (KEY -> last {at, by}) and apply-last.json, for the panel's internal API."""
    now = int(time.time())
    changes_path, last_path = os.path.join(DATA, CHANGES_FILE), os.path.join(DATA, LAST_FILE)
    try:
        with open(changes_path, encoding="utf-8") as f:
            known = json.load(f)
        if not isinstance(known, dict):
            known = {}
    except (OSError, json.JSONDecodeError):
        known = {}
    if state == "applied" or state == "failed":
        for k in keys:
            if KEY_RE.match(k):
                known[k] = {"at": now, "by": sources.get(k, "host")}
        _write_json(changes_path, known)
    froms = sorted({sources.get(k, "host").split(":", 1)[0] for k in keys})
    _write_json(last_path, {"state": state, "at": now, "keys": sorted(keys), "message": message[:300],
                       "source": "+".join(froms) or "host"})


def needs_code(changes: dict) -> bool:
    """Everything but unlinking a Google account (it only takes access away) needs the owner's
    code: the panel is reachable by other containers, so a staged change alone proves nothing."""
    return any(val is not None or not key.startswith(TOKEN_PREFIX) for key, val in changes.items())


def _format_problem(key: str, value: str) -> str:
    sys.path.insert(0, ROOT)
    from selfadmin import secret_formats
    return secret_formats.problem(key, value)


def _host_only(key: str) -> bool:
    sys.path.insert(0, ROOT)
    from selfadmin import secret_formats
    return key in secret_formats.HOST_ONLY


def code_ok(code) -> tuple[bool, str]:
    sys.path.insert(0, ROOT)
    from selfadmin import approval
    return approval.verify(code, time.time())


class _Reject(Exception):
    """The whole batch is refused (fail safe); the message names the key and why, never a value."""


def _run() -> None:
    did_oauth = False
    oauth_linked = False
    if os.path.exists(OAUTH_REQ):
        oauth_linked = _handle_oauth()   # before staged: its sys.exit paths must not starve this
        did_oauth = True
    if os.path.exists(SLACK_REQ):
        _handle_slack()
    app, app_requests = _take_app()
    if not os.path.exists(STAGED) and app is None:
        _clear()                 # remove a stray sentinel so the watcher doesn't keep firing
        if oauth_linked:
            _reload_gateway()    # recreate the gateway so the bot's env gets the new GOOGLE_REFRESH_TOKEN
        if did_oauth:
            _refresh_status()    # token-link applies must surface in status.json…
        return                   # …but a genuinely stray sentinel triggers nothing
    _report(app_requests, "applying", "the host is applying it")
    changes, sources = {}, {}
    if os.path.exists(STAGED):
        try:
            with open(STAGED, encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            audit("error", f"unreadable staged.json: {e}")
            _report(app_requests, "failed", "not applied: the host could not read the staged changes")
            _clear(everything=True)
            sys.exit(1)
        try:
            os.remove(STAGED)      # consumed: a change staged while we work (the reload takes minutes) is a NEW request
        except FileNotFoundError:
            pass
        changes = payload.get("changes") or {}
        if not isinstance(changes, dict):
            changes = {}
        if changes and needs_code(changes):
            ok, how = code_ok(payload.get("code"))
            if not ok:
                audit("reject", f"panel change without a valid code ({how}): {','.join(sorted(changes))[:200]}")
                for key in changes:
                    if key.startswith(SLACK_TOKEN_PREFIX):
                        _slack_result(key[len(SLACK_TOKEN_PREFIX):].lower(), False,
                                      f"not saved: the authenticator code was not accepted ({how})")
                _record(list(changes), {}, "rejected", f"the authenticator code was not accepted ({how})")
                changes = {}
        user = re.sub(r"[^A-Za-z0-9_.@-]", "_", str(payload.get("user") or "?"))[:40]
        sources = {k: f"web:{user}" for k in changes}
    for r in app_requests:
        for k in r.get("keys") or []:
            sources[k] = "app:" + (re.sub(r"[^\w .()'-]", "", str(r.get("device") or ""), flags=re.UNICODE)[:40] or "device")
    changes = {**changes, **(app or {})}      # the phone's change wins over the same key from the panel
    # validate: key names + value sanity. Reject the whole batch on any bad entry (fail safe).
    clean = {}
    try:
        for key, val in changes.items():
            if not KEY_RE.match(key):
                audit("reject", f"bad key name: {key}")
                raise _Reject(f"bad key name {key[:60]}")
            if _host_only(key):                           # never staged, not even cleared (§13 "Secrets")
                audit("reject", f"{key}: host only")
                raise _Reject(f"{key}: set it on the server itself with ./install secret {key}")
            if val is None:
                clean[key] = None
                continue
            if (not isinstance(val, str) or len(val) > MAX_VALUE_LEN
                    or any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in val)):
                audit("reject", f"bad value for {key}")   # control chars + U+2028/U+2029
                raise _Reject(f"{key}: the value has control characters or is too long")
            why = _format_problem(key, val)
            if why:                                       # e.g. a Slack token in a client-ID field
                audit("reject", f"{key}: {why}")          # the reason, never the value
                if key.startswith(SLACK_TOKEN_PREFIX):
                    _slack_result(key[len(SLACK_TOKEN_PREFIX):].lower(), False, f"not saved: {why}")
                raise _Reject(f"{key}: {why}")
            clean[key] = val.strip() if key.startswith("SLACK_") else val
    except _Reject as e:
        _report(app_requests, "failed", f"not applied: {e}")
        _record(list(changes), sources, "rejected", f"not applied: {e}")
        _clear()
        sys.exit(1)
    if not clean:
        _report(app_requests, "applied", "nothing to change")
        _clear()
        return

    # unlinking a Google account: best-effort revoke the cleared token at Google + drop the
    # panel display entry, BEFORE the merge wipes the stored value.
    current = _read_secrets()
    for key, val in clean.items():
        if val is None and key.startswith(TOKEN_PREFIX):
            _revoke_google(current.get(key, ""))
            _update_accounts(key[len(TOKEN_PREFIX):].lower(), None)

    # Slack user tokens go to the Slack proxy's files, never into secrets.env
    slack_out = {}
    for key in [k for k in clean if k.startswith(SLACK_TOKEN_PREFIX)]:
        slack_out[key] = _link_slack_token(key[len(SLACK_TOKEN_PREFIX):].lower(), clean.pop(key))

    touched = merge_secrets(clean) if clean else []
    if touched:
        audit("applied", ",".join(sorted(touched)))     # KEY NAMES only — never values
    reloaded = True
    if gateway_needs(touched) or oauth_linked:
        _report([r for r in app_requests if gateway_needs(r.get("keys") or [])], "applying",
                "restarting the assistant with the new values")
        reloaded = _reload_gateway()                 # recreate openclaw-gateway only (not the feeder)

    _refresh_status()
    _clear()

    for r in app_requests:
        keys = [k for k in r.get("keys") or [] if isinstance(k, str)]
        bad = [slack_out[k][1] for k in keys if k in slack_out and not slack_out[k][0]]
        if bad:
            _report([r], "failed", bad[0])
        elif gateway_needs(keys) and not reloaded:
            _report([r], "failed", "saved, but the assistant did not restart; it uses the new value at its next start")
        elif gateway_needs(keys):
            _report([r], "applied", "applied; the assistant restarted with it")
        else:
            _report([r], "applied", next((slack_out[k][1] for k in keys if k in slack_out), "applied (nothing restarted)"))
    done = touched + [k for k, (ok, _) in slack_out.items() if ok]
    failed = (not reloaded and gateway_needs(touched)) or any(not ok for ok, _ in slack_out.values())
    _record(done, sources, "failed" if failed else "applied",
            "the assistant did not restart" if not reloaded and gateway_needs(touched) else
            next((m for ok, m in slack_out.values() if not ok), "applied"))


def _refresh_status() -> None:
    r = subprocess.run([sys.executable, REFRESH], cwd=ROOT, check=False,
                       env={**os.environ, "PANEL_DATA": DATA})
    if r.returncode != 0:
        audit("refresh_failed", f"rc={r.returncode}")   # panel will show stale status until next apply


def _clear(everything: bool = False) -> None:
    """Drop the trigger file. Requests (staged.json, oauth-request.json) are consumed where they are
    read, so one that arrives while the gateway reloads survives for the next pass - it used to be
    deleted here, which lost a Google account link made during the reload."""
    for p in ((STAGED, OAUTH_REQ, SLACK_REQ, APPLY_FLAG) if everything else (APPLY_FLAG,)):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass


def pending() -> bool:
    return (os.path.exists(OAUTH_REQ) or os.path.exists(SLACK_REQ) or os.path.exists(STAGED)
            or os.path.exists(APP_STAGED))


if __name__ == "__main__":
    main()
