# SPDX-License-Identifier: AGPL-3.0-only
"""Sign in with a Claude (Pro/Max) or ChatGPT (Plus/Pro) subscription from the setup page.

Stdlib only; every external effect (HTTP, the assistant's CLI, sleeping, the clock) is injected, so
the flows are tested without a network. Tokens travel only in HTTP bodies and on the stdin of the
command that stores them; they are never put in argv, a log line or stdout.

Sources of the constants (read from the published packages and source, spike of 2026-11-24):
  Claude:  @anthropic-ai/claude-code 2.1.331 (linux-x64 binary), the `setup-token` flow: the
           claude.ai authorize endpoint, PKCE S256, scope user:inference, `code=true` (the page shows
           the code#state to paste), JSON token exchange with expires_in = 31536000.
  ChatGPT: @openai/codex 0.172.0 and github.com/openai/codex codex-rs/login (device_code_auth.rs,
           server.rs): `codex login --device-auth`, issuer https://auth.openai.com.
Storing, in the pinned OpenClaw image 2026.10.2: `openclaw models auth paste-token` reads the token
from piped stdin (non-interactive) and `models auth order set` picks the profile. There is no
non-interactive way to save a ChatGPT OAuth login there (`models auth login` needs a TTY and
onboarding no longer imports ~/.codex), so ChatGPT is refused with a plain message.
"""
import base64
import hashlib
import json as _json
import re
import secrets
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request

CLAUDE = {
    "client_id": "9d1c250a-e61b-44d9-88ed-5944d1962f5e",
    "authorize": "https://claude.com/cai/oauth/authorize",
    "token": "https://platform.claude.com/v1/oauth/token",
    "redirect": "https://platform.claude.com/oauth/code/callback",
    "scope": "user:inference",
    "expires_in": 31536000,
}
CHATGPT = {
    "client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
    "usercode": "https://auth.openai.com/api/accounts/deviceauth/usercode",
    "poll": "https://auth.openai.com/api/accounts/deviceauth/token",
    "token": "https://auth.openai.com/oauth/token",
    "verify_url": "https://auth.openai.com/codex/device",
    "redirect": "https://auth.openai.com/deviceauth/callback",
}

CLAUDE_PROFILE = "anthropic:manual"
CLAUDE_WAIT_S = 1800
CHATGPT_WAIT_S = 900
CLAUDE_POLL_S = 2
# False while the pinned assistant has no non-interactive way to save a ChatGPT OAuth login.
CHATGPT_STORE_SUPPORTED = False
CHATGPT_UNAVAILABLE = ("ChatGPT sign-in is not available in this version of the assistant; "
                       "choose an API key instead")


# The page's own sign-in (setup/src): it makes the PKCE pair itself before Create and sends what Claude shows with
# its verifier, `<code>#<state>#<verifier>`, as soon as the server answers. A copy is in stack/setup/status.py
# SIGNIN_EARLY (a test keeps them equal).
SIGNIN_EARLY = re.compile(r"[A-Za-z0-9_.-]{1,400}#[A-Za-z0-9_-]{16,128}#[A-Za-z0-9_-]{43,128}")
SIGNIN_EARLY_MAX = 512
# The fallback action's `expires` is kept at least this far ahead while setup still waits for the code.
CLAUDE_REFRESH_S = 300


class SigninError(Exception):
    """The message is shown to the person setting up, so it never carries a token or raw output."""


class SigninRefused(SigninError):
    """The chosen provider cannot be used at all in this version: trying again needs other answers."""


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def claude_authorize_url(verifier: str, state: str) -> str:
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    query = urllib.parse.urlencode({
        "code": "true",
        "client_id": CLAUDE["client_id"],
        "response_type": "code",
        "redirect_uri": CLAUDE["redirect"],
        "scope": CLAUDE["scope"],
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    })
    return f"{CLAUDE['authorize']}?{query}"


def claude_exchange(pasted: str, verifier: str, state: str, post) -> str:
    code, _, got_state = pasted.strip().partition("#")
    if not code or not secrets.compare_digest(got_state.encode(), state.encode()):
        raise SigninError("the pasted code is from another sign-in")
    status, body = post(CLAUDE["token"], json={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": CLAUDE["redirect"],
        "client_id": CLAUDE["client_id"],
        "code_verifier": verifier,
        "state": state,
        "expires_in": CLAUDE["expires_in"],
    })
    token = body.get("access_token") if isinstance(body, dict) else None
    # Never include the response body. The endpoint may return a proxy error page.
    if status in (403, 451):
        raise SigninRefused(f"Claude blocked subscription sign-in from this server (HTTP {status}). "
                            "Change your answers to use an API key or another provider")
    if not status:
        raise SigninError("this server could not reach Claude. Open the sign-in page again and send a fresh code")
    if status == 429 or status >= 500:
        raise SigninError(f"Claude sign-in is temporarily unavailable (HTTP {status}). Try again later with a fresh code")
    if status != 200 or not isinstance(token, str) or not token:
        raise SigninError("Claude refused the code. Open the sign-in page again and send a fresh code")
    return token


def is_early_code(pasted: str) -> bool:
    return isinstance(pasted, str) and len(pasted) <= SIGNIN_EARLY_MAX and bool(SIGNIN_EARLY.fullmatch(pasted))


def claude_redeem_early(pasted: str, post) -> str:
    """The page's `<code>#<state>#<verifier>`: exchanged with the page's own verifier and state (split on the last #)."""
    pasted = pasted.strip()
    if not is_early_code(pasted):
        raise SigninError("the sign-in code from the setup page is not in the expected form")
    head, _, verifier = pasted.rpartition("#")
    state = head.partition("#")[2]
    return claude_exchange(head, verifier, state, post)


class ClaudeSignin:
    """One Claude subscription sign-in across a whole setup run, redeemed the moment its code arrives (an authorization
    code lives only about ten minutes): the page's early code (SetupDir.take_early_signin), else the code for the
    `sign-in` action started as soon as setup knows the provider (want()). tick() never blocks on the person and is
    called from a background thread and from the driver's wait loops; the assistant step only stores the token
    (wait()). The token stays in memory: never in a file, a log line or the status. `on_secret` gets it (redaction)."""

    def __init__(self, setup, post, clock, on_secret=None, log=None):
        self.setup, self.post, self.clock = setup, post, clock
        self.on_secret = on_secret or (lambda s: None)
        self.log = log or (lambda s: None)
        self.lock = threading.RLock()
        self.token: str | None = None
        self.pending: dict | None = None       # the fallback's PKCE pair and its action
        self.wanted = False                    # the answers chose a Claude subscription
        self.paused = False                    # another action (answers, keys) is showing
        self.error = ""                        # why the last pasted code was refused (said in the next action)
        self.refusal = ""                      # a provider denial to hand to the foreground installer

    def _blocked(self, reason: str) -> None:
        # tick can run on the watch thread or even during the certificate step. A sign-in
        # refusal must never look like a certificate failure (which powers off the server).
        self.refusal = reason
        self.pending = None
        self.error = ""
        self.finish()

    def check_allowed(self) -> None:
        """Only the installer consumes the denial, once, so a change of answers starts fresh."""
        with self.lock:
            if self.refusal:
                reason, self.refusal = self.refusal, ""
                self.wanted = False
                raise SigninRefused(reason)

    def _got(self, token: str, how: str) -> None:
        self.token = token
        self.on_secret(token)
        self.setup.mark_signin_done()
        self.log(f"Claude sign-in: redeemed ({how})")
        if self.pending is not None and not self.paused:
            self.setup.set_action(None)
        self.pending = None

    def _action(self) -> dict:
        p = self.pending
        action = {"kind": "sign-in", "provider": "claude-subscription", "url": p["url"], "user_code": None,
                  "needs_code": True, "expires": p["expires"]}
        if self.error:
            action["error"] = self.error
        return action

    def _publish(self) -> None:
        if self.pending is None:
            verifier = _b64url(secrets.token_bytes(48))
            state = _b64url(secrets.token_bytes(24))
            self.pending = {"verifier": verifier, "state": state, "url": claude_authorize_url(verifier, state),
                            "expires": int(self.clock()) + CLAUDE_WAIT_S}
            self.log("Claude sign-in: asking the page for a code")
        elif self.pending["expires"] - self.clock() < CLAUDE_REFRESH_S:
            self.pending["expires"] = int(self.clock()) + CLAUDE_WAIT_S
        self.setup.set_action(self._action())

    def tick(self) -> None:
        with self.lock:
            if self.token or self.refusal:
                return
            early = self.setup.take_early_signin()
            if early:
                try:
                    token = claude_redeem_early(early, self.post)
                except SigninError as e:
                    self.setup.note_signin_early("failed")
                    self.log(f"Claude sign-in: the page's early code failed: {e}")
                    if isinstance(e, SigninRefused):
                        self._blocked(str(e))
                        return
                    self.error = str(e)[:1].upper() + str(e)[1:] + "."
                    if self.pending is not None and not self.paused:
                        self.setup.set_action(self._action())
                else:
                    self.setup.note_signin_early("ok")
                    self._got(token, "the page's early code")
                    return
            if self.pending is not None and not self.paused:
                pasted = self.setup.take_signin_code()
                if pasted:
                    p = self.pending
                    try:
                        token = claude_exchange(pasted, p["verifier"], p["state"], self.post)
                    except SigninError as e:
                        self.log(f"Claude sign-in: {e}")
                        if isinstance(e, SigninRefused):
                            self._blocked(str(e))
                            return
                        self.error = str(e)[:1].upper() + str(e)[1:] + "."
                        if "another sign-in" not in str(e):
                            self.pending = None          # refused: a new sign-in, with a new link
                        else:
                            self.setup.set_action(self._action())     # the same link, and why the code failed
                    else:
                        self.error = ""
                        self._got(token, "the sign-in action")
                        return
            if self.wanted and not self.paused:
                if self.pending is None or self.pending["expires"] - self.clock() < CLAUDE_REFRESH_S \
                        or (self.setup.action() or {}).get("kind") != "sign-in":
                    self._publish()

    def want(self) -> None:
        """The answers chose a Claude subscription: start the sign-in action now, unless the token is already here."""
        with self.lock:
            self.wanted, self.paused = True, False
        self.tick()

    def pause(self) -> None:
        """Another action is about to show (answers, keys): the sign-in action is shown again by want()."""
        with self.lock:
            self.paused = True

    def wait(self, sleep, timeout_s: int = CLAUDE_WAIT_S) -> str:
        """The token, at once when it is here; else the action stays up until it arrives (at most timeout_s)."""
        self.want()
        deadline = self.clock() + timeout_s
        while True:
            self.tick()
            self.check_allowed()
            if self.token:
                return self.token
            if self.clock() >= deadline:
                raise SigninError("no sign-in arrived within 30 minutes; start again")
            sleep(CLAUDE_POLL_S)

    def finish(self) -> None:
        """Stored: nothing more to ask for."""
        with self.lock:
            self.wanted = False
            if (self.setup.action() or {}).get("kind") == "sign-in":
                self.setup.set_action(None)


def chatgpt_start(post) -> dict:
    status, body = post(CHATGPT["usercode"], json={"client_id": CHATGPT["client_id"]})
    if status == 404:
        raise SigninRefused(CHATGPT_UNAVAILABLE)
    code = body.get("user_code") or body.get("usercode") if isinstance(body, dict) else None
    if status != 200 or not code or not body.get("device_auth_id"):
        raise SigninError("could not start the ChatGPT sign-in; try again")
    try:
        interval = max(1, int(str(body.get("interval", "5")).strip()))
    except ValueError:
        interval = 5
    return {"device_auth_id": body["device_auth_id"], "user_code": code, "interval": interval}


def _jwt_expiry_ms(token: str):
    try:
        part = token.split(".")[1]
        claims = _json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return int(claims["exp"]) * 1000
    except (IndexError, ValueError, KeyError, TypeError):
        return None


def chatgpt_poll(start: dict, post, sleep, clock, timeout_s: int = CHATGPT_WAIT_S) -> dict:
    deadline = clock() + timeout_s
    while True:
        status, body = post(CHATGPT["poll"], json={
            "device_auth_id": start["device_auth_id"], "user_code": start["user_code"]})
        if status == 200:
            break
        if status not in (403, 404):
            raise SigninError("ChatGPT sign-in failed; try again")
        if clock() >= deadline:
            raise SigninError("no sign-in arrived within 15 minutes; start again")
        sleep(start["interval"])
    status, tok = post(CHATGPT["token"], form={
        "grant_type": "authorization_code",
        "code": body.get("authorization_code", ""),
        "redirect_uri": CHATGPT["redirect"],
        "client_id": CHATGPT["client_id"],
        "code_verifier": body.get("code_verifier", ""),
    })
    access, refresh = (tok.get("access_token"), tok.get("refresh_token")) if isinstance(tok, dict) else (None, None)
    if status != 200 or not access or not refresh:
        raise SigninError("ChatGPT refused the sign-in; try again")
    expires = _jwt_expiry_ms(access) or int((clock() + 3600) * 1000)
    return {"access": access, "refresh": refresh, "expires": expires}


def store_in_openclaw(provider: str, credential, run) -> None:
    """Save the credential in the assistant, with the secret on stdin only."""
    if provider == "chatgpt":
        raise SigninRefused(CHATGPT_UNAVAILABLE)
    if provider != "claude":
        raise SigninError("unknown sign-in provider")
    rc, _ = run(["openclaw", "models", "auth", "paste-token", "--provider", "anthropic",
                 "--profile-id", CLAUDE_PROFILE, "--expires-in", "365d"], input=credential)
    if rc != 0:
        raise SigninError("the assistant could not save the Claude sign-in; try again")
    rc, _ = run(["openclaw", "models", "auth", "order", "set", "--provider", "anthropic",
                 CLAUDE_PROFILE])
    if rc != 0:
        raise SigninError("the assistant could not switch to the Claude sign-in; try again")


def _run_claude(setup, run, post, sleep, clock) -> None:
    verifier = _b64url(secrets.token_bytes(48))
    state = _b64url(secrets.token_bytes(24))
    now = int(clock())
    setup.set_action({"kind": "sign-in", "provider": "claude-subscription",
                      "url": claude_authorize_url(verifier, state), "user_code": None,
                      "needs_code": True, "expires": now + CLAUDE_WAIT_S})
    deadline = clock() + CLAUDE_WAIT_S
    while clock() < deadline:
        pasted = setup.take_signin_code()
        if pasted:
            try:
                token = claude_exchange(pasted, verifier, state, post)
            except SigninError as e:
                if "another sign-in" not in str(e):
                    raise
                # the action stays, so the person can paste the right code
            else:
                store_in_openclaw("claude", token, run)
                return
        sleep(CLAUDE_POLL_S)
    raise SigninError("no sign-in arrived within 30 minutes; start again")


def _run_chatgpt(setup, run, post, sleep, clock) -> None:
    if not CHATGPT_STORE_SUPPORTED:
        raise SigninRefused(CHATGPT_UNAVAILABLE)
    start = chatgpt_start(post)
    setup.set_action({"kind": "sign-in", "provider": "chatgpt-subscription",
                      "url": CHATGPT["verify_url"], "user_code": start["user_code"],
                      "needs_code": False, "expires": int(clock()) + CHATGPT_WAIT_S})
    store_in_openclaw("chatgpt", chatgpt_poll(start, post, sleep, clock), run)


def run_signin(provider: str, setup, run, post, sleep, clock) -> None:
    flows = {"claude": _run_claude, "chatgpt": _run_chatgpt}
    if provider not in flows:
        raise SigninError("unknown sign-in provider")
    try:
        flows[provider](setup, run, post, sleep, clock)
    finally:
        setup.set_action(None)


def real_post(url, *, json=None, form=None):
    """POST JSON or a form; returns (status, parsed JSON object or {})."""
    if json is not None:
        data, ctype = _json.dumps(json).encode(), "application/json"
    else:
        data, ctype = urllib.parse.urlencode(form or {}).encode(), "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": ctype, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, OSError):
        return 0, {}
    try:
        body = _json.loads(raw)
    except ValueError:
        body = {}
    return status, body if isinstance(body, dict) else {}


def make_run(prefix):
    """A `run(argv, *, input=None)` that executes prefix + argv (e.g. inside the gateway container);
    returns (returncode, output). The secret goes on stdin."""
    def run(argv, *, input=None):
        p = subprocess.run(list(prefix) + list(argv), input=input, capture_output=True,
                           text=True, timeout=120)
        return p.returncode, p.stdout
    return run
