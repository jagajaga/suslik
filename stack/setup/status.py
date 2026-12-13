# SPDX-License-Identifier: AGPL-3.0-only
"""The setup status endpoint (contract §3). Stdlib only: it is mounted alone into its container.

It answers only requests that carry the setup code (X-Setup-Code, compared by SHA-256 in constant
time), serves the progress files that setup_boot.py and setup.sh write, hands out the result (the
owner's password and TOTP URI) on every authorised read until setup is consumed, and then answers
410 forever. Setup is consumed by the first pairing (the gateway writes paired.d/paired) or 24 h
after `done`. It never logs headers or bodies.
"""
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STEP_IDS = ("boot", "docker", "fetch", "certificate", "install", "database", "assistant", "backups", "suslik")
STATES = ("running", "done", "failed")
RESULT_TTL = 86400
LOG_LINES = 40
LOG_BYTES = 65536
MAX_BODY = 8192
NOTICE_CHARS = 300
ANSWER_KEYS = ("OWNER_NAME", "OWNER_TZ", "AI_PROVIDER", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AI_MONTHLY_LIMIT_USD",
               "SETUP_KEYS", "MEMORY_IMPORT_CAP")
# The page's optional "More features" keys (setup/src/keys.js, the gate's FeatureKey.envName; a test keeps
# them equal). They come in their own POST /setup/keys, only while the action is `keys`.
FEATURE_KEYS = ("ELEVENLABS_API_KEY", "DEEPSEEK_API_KEY", "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET",
                "WHATSAPP_DECRYPTION_KEY", "TG_API_ID", "TG_API_HASH", "FIREFLIES_API_KEY", "SERPAPI_KEY",
                "TRAVELPAYOUTS_TOKEN",
                "BACKUP_S3_ENDPOINT", "BACKUP_S3_BUCKET", "BACKUP_S3_ACCESS_KEY", "BACKUP_S3_SECRET_KEY",
                "BACKUP_KIND", "BACKUP_SFTP_HOST", "BACKUP_SFTP_USER",
                "CONNECT_IN_APP")
# Of those, CONNECT_IN_APP is no key: the page's "Connect your services" step (setup/src/services.js) lists the services
# the owner chose to finish in the app, their ids joined with "." (telegram.whatsapp). The setup driver turns it into
# SETUP_CONNECT_IN_APP (one Inbox item each, suslik/src/setup-notices.js); it is never a feature that is "off", and
# never in secrets.env.
CONNECT_KEY = "CONNECT_IN_APP"
CONNECT_ID = re.compile(r"[a-z][a-z0-9-]{0,23}")
CONNECT_MAX = 24
# Of those, where backups go (setup/src/backups.js, scripts/backup_dest.py KEYS): the setup driver checks them from the
# server and writes the backup's own remote; they are never a feature that is "off", and never in secrets.env.
BACKUP_KEYS = ("BACKUP_S3_ENDPOINT", "BACKUP_S3_BUCKET", "BACKUP_S3_ACCESS_KEY", "BACKUP_S3_SECRET_KEY",
               "BACKUP_KIND", "BACKUP_SFTP_HOST", "BACKUP_SFTP_USER")
BACKUP_STATES = ("checking", "off", "failed", "on")
# The gate's featureByte: what a key may hold (1-512 bytes).
FEATURE_VALUE = re.compile(r"[A-Za-z0-9_.:/+=-]{1,512}")
# Copies of scripts/installer.py's FORBIDDEN and parse_env (this file is mounted alone); a test keeps them equal.
FORBIDDEN = set('"$\\`')
SIGNIN_CODE_MAX = 2048
# The page's early Claude sign-in, `<code>#<state>#<verifier>` (copy of scripts/subscription_signin.py SIGNIN_EARLY; a
# test keeps them equal): taken once, any time before the sign-in is done, whatever action shows.
SIGNIN_EARLY = re.compile(r"[A-Za-z0-9_.-]{1,400}#[A-Za-z0-9_-]{16,128}#[A-Za-z0-9_-]{43,128}")
SIGNIN_EARLY_MAX = 512
SIGNIN_EARLY_STATES = ("ok", "failed")
# What a new run of setup starts without (setup.sh and setup_terminal.py start_boot remove them; a test keeps the
# lists in step).
RUN_FILES = ("progress", "fail.message", "fail.log", "fail.retry", "retry", "action.json", "answers.env", "keys.env",
             "signin.code", "signin.early", "signin.early.used", "signin-early", "signin.done")
# Copy of scripts/subscription_signin.py's CHATGPT_STORE_SUPPORTED (a test keeps them equal): while the
# assistant cannot store a ChatGPT sign-in, the answer is refused here instead of after the install.
CHATGPT_SUBSCRIPTION_SUPPORTED = False
CHATGPT_REFUSED = ("bad value for AI_PROVIDER: ChatGPT sign-in is not available in this version; "
                   "choose an API key or a Claude subscription")


def sentence(text: str) -> str:
    """A failure message as the page shows it, on its own line: a sentence, so it starts with a capital.
    Errors are written the Python way, lower-case ("the Anthropic API key was refused ..."); only the first
    letter changes, the rest is kept word for word (a key name, a command, a path)."""
    return text[:1].upper() + text[1:] if text[:1].islower() else text


def connect_ids(value: str) -> list[str]:
    """CONNECT_IN_APP's service ids, in order, each once; anything that is not an id is dropped (the server names only
    the ids it knows: suslik/src/setup-notices.js CONNECT_IN_APP)."""
    out: list[str] = []
    for part in str(value or "").split("."):
        if CONNECT_ID.fullmatch(part) and part not in out:
            out.append(part)
    return out[:CONNECT_MAX]


class BadAnswers(ValueError):
    """The message is the `error` the page gets: it names a key, never a value."""


def parse_env(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if m:
            value = m.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = value[1:-1]
            out[m.group(1)] = value
    return out


class SetupDir:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()

    def _p(self, *parts: str) -> str:
        return os.path.join(self.path, *parts)

    def _read(self, name: str, default=None):
        # O_NOFOLLOW: the setup driver (root) shares this directory with the internet-facing server
        try:
            fd = os.open(self._p(name), os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return default
        except OSError:
            return default      # a symlink planted where a file belongs
        with os.fdopen(fd, encoding="utf-8", errors="replace") as f:
            return f.read()

    def _write_atomic(self, name: str, text: str, mode: int = 0o600) -> None:
        fd, tmp = tempfile.mkstemp(dir=self.path, prefix="." + name + ".")
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, self._p(name))
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise

    # -- the code ---------------------------------------------------------------------------

    def code_ok(self, code: str) -> bool:
        stored = self._read("code.sha256")
        if stored is None or not code:
            return False
        got = hashlib.sha256(code.encode("utf-8", "replace")).hexdigest()
        return hmac.compare_digest(got, stored.strip().lower())

    # -- writers ----------------------------------------------------------------------------

    def mark(self, step: str, state: str, at: int | None = None) -> None:
        if step not in STEP_IDS or state not in STATES:
            raise ValueError(f"bad progress line: {step} {state}")
        line = f"{int(time.time() if at is None else at)} {step} {state}\n"
        fd = os.open(self._p("progress"), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)

    def fail(self, step: str, message: str, log_text: str, asks_answers: bool = False) -> None:
        """`asks_answers`: a retry discards the answers and asks the page for them again (a key the
        provider refused, answers the installer rejected), so the page asks the person first."""
        self._write_atomic("fail.message", sentence(message.splitlines()[0]) if message else "")
        self._write_atomic("fail.log", log_text)
        self._write_atomic("fail.retry", "answers" if asks_answers else "")
        self.mark(step, "failed")

    def set_action(self, action: dict | None) -> None:
        if action is None:
            try:
                os.unlink(self._p("action.json"))
            except FileNotFoundError:
                pass
        else:
            self._write_atomic("action.json", json.dumps(action))

    def set_notice(self, text: str | None) -> None:
        """A line the page shows under the steps while setup runs (`notice` in the status): what makes this
        run slower than usual, said before it happens. None: no notice."""
        if text:
            self._write_atomic("notice", text.splitlines()[0][:NOTICE_CHARS])
        else:
            try:
                os.unlink(self._p("notice"))
            except FileNotFoundError:
                pass

    def note_backup(self, note: dict) -> None:
        """Where backups go and how the check and the first backup went (the page's Backups row and done screen):
        {state: checking|off|failed|on, where, first: running|ok|failed|None, message, media}: media says where photos
        and files from chats are kept (the same bucket, or this server's disk). Nothing secret."""
        if note.get("state") not in BACKUP_STATES:
            raise ValueError(f"bad backup state: {note.get('state')}")
        self._write_atomic("backup.json", json.dumps({k: note.get(k) for k in ("state", "where", "first", "message", "media")}))

    def publish_backup_key(self, key: str) -> None:
        """The server's public key for a Storage Box the page makes (status backup_ssh_key): one OpenSSH ed25519 line."""
        if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{68}( [A-Za-z0-9@._-]{0,64})?", key):
            raise ValueError("not an ed25519 public key")
        self._write_atomic("backup-ssh.pub", key + "\n", 0o644)

    def finish(self, result: dict) -> None:
        self._write_atomic("result.json", json.dumps(result))

    # -- what the page sends ----------------------------------------------------------------

    def save_answers(self, text: str) -> None:
        values = parse_env(text)
        for key, value in values.items():
            if key not in ANSWER_KEYS:
                raise BadAnswers(f"unknown key {key}")
            if FORBIDDEN & set(value) or "\n" in value or "\r" in value or (key == "OWNER_NAME" and ("," in value or "=" in value)):
                raise BadAnswers(f"bad value for {key}")
            if key == "SETUP_KEYS" and value != "yes":
                raise BadAnswers(f"bad value for {key}")
        if values.get("AI_PROVIDER") == "chatgpt-subscription" and not CHATGPT_SUBSCRIPTION_SUPPORTED:
            raise BadAnswers(CHATGPT_REFUSED)
        with self._lock:
            if os.path.exists(self._p("answers.env")) or os.path.exists(self._p("answers.taken")):
                raise FileExistsError("answers already given")
            self._write_atomic("answers.env", "".join(f"{k}={v}\n" for k, v in values.items()))

    def save_keys(self, text: str) -> None:
        """The "More features" keys: only FEATURE_KEYS, each a featureByte value; kept 0600 until taken. An empty
        upload is "nothing now" (the page asks for its services while the install runs: a late round follows)."""
        values = parse_env(text)
        for key, value in values.items():
            if key not in FEATURE_KEYS:
                raise BadAnswers(f"unknown key {key}")
            if not FEATURE_VALUE.fullmatch(value):
                raise BadAnswers(f"bad value for {key}")
        with self._lock:
            if os.path.exists(self._p("keys.env")) or os.path.exists(self._p("keys.taken")):
                raise FileExistsError("keys already given")
            self._write_atomic("keys.env", "".join(f"{k}={v}\n" for k, v in values.items()))

    def take_keys(self) -> dict[str, str] | None:
        with self._lock:
            try:
                os.rename(self._p("keys.env"), self._p("keys.taken"))
            except FileNotFoundError:
                return None
        values = parse_env(self._read("keys.taken", "") or "")
        os.unlink(self._p("keys.taken"))
        return values

    def take_answers(self) -> dict[str, str] | None:
        with self._lock:
            try:
                os.rename(self._p("answers.env"), self._p("answers.taken"))
            except FileNotFoundError:
                return None
        values = parse_env(self._read("answers.taken", "") or "")
        os.unlink(self._p("answers.taken"))
        return values

    def save_signin_code(self, code: str) -> None:
        self._write_atomic("signin.code", code)

    def take_signin_code(self) -> str | None:
        with self._lock:
            text = self._read("signin.code")
            if text is not None:
                os.unlink(self._p("signin.code"))
        return text

    def save_early_signin(self, code: str) -> None:
        """The page's early sign-in code: once per run (FileExistsError after that, or once the sign-in is done)."""
        with self._lock:
            if os.path.exists(self._p("signin.done")):
                raise FileExistsError("signed in already")
            fd = os.open(self._p("signin.early.used"), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            self._write_atomic("signin.early", code)

    def take_early_signin(self) -> str | None:
        with self._lock:
            text = self._read("signin.early")
            if text is not None:
                os.unlink(self._p("signin.early"))
        return text

    def note_signin_early(self, state: str) -> None:
        """How the early code went (status `signin_early`): ok or failed. Never the code or the token."""
        if state not in SIGNIN_EARLY_STATES:
            raise ValueError(f"bad early sign-in state: {state}")
        self._write_atomic("signin-early", state)

    def mark_signin_done(self) -> None:
        self._write_atomic("signin.done", "")

    def request_retry(self) -> None:
        self._write_atomic("retry", "")

    def take_retry(self) -> bool:
        with self._lock:
            try:
                os.unlink(self._p("retry"))
            except FileNotFoundError:
                return False
        return True

    def action(self):
        return self._json("action.json")

    def has_failed_step(self) -> bool:
        return any(s["state"] == "failed" for s in self._steps())

    # -- consumption ------------------------------------------------------------------------

    def consumed(self) -> bool:
        return os.path.exists(self._p("consumed"))

    def _done_at(self) -> int | None:
        try:
            return int(os.stat(self._p("result.json")).st_mtime)
        except FileNotFoundError:
            return None

    def consume_if_due(self, now: int) -> bool:
        with self._lock:
            if self.consumed():
                return True
            done = self._done_at()
            due = os.path.exists(self._p("paired.d", "paired")) or (done is not None and now >= done + RESULT_TTL)
            if not due:
                return False
            # The marker first: a reader that finds the files gone then finds it, and answers 410.
            fd = os.open(self._p("consumed"), os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)
            for name in ("result.json", "code.sha256"):
                try:
                    os.unlink(self._p(name))
                except FileNotFoundError:
                    pass
            return True

    # -- the body ---------------------------------------------------------------------------

    def _steps(self) -> list[dict]:
        seen: dict[str, dict] = {}
        for line in (self._read("progress", "") or "").splitlines():
            parts = line.split()
            if len(parts) != 3 or parts[1] not in STEP_IDS or parts[2] not in STATES:
                continue
            try:
                at = int(parts[0])
            except ValueError:
                continue
            s = seen.setdefault(parts[1], {"state": "pending", "started": None, "finished": None})
            s["state"] = parts[2]
            if parts[2] == "running":
                if s["started"] is None:
                    s["started"] = at
                s["finished"] = None
            else:
                if s["started"] is None:
                    s["started"] = at
                s["finished"] = at
        return [{"id": i, **seen.get(i, {"state": "pending", "started": None, "finished": None})} for i in STEP_IDS]

    def _failed(self, steps: list[dict]) -> dict | None:
        bad = next((s["id"] for s in steps if s["state"] == "failed"), None)
        if bad is None:
            return None
        log = (self._read("fail.log", "") or "")[-LOG_BYTES:]
        message = (self._read("fail.message", "") or "").strip()
        out = {"step": bad, "message": message, "log_tail": "\n".join(log.rstrip("\n").split("\n")[-LOG_LINES:]) if log else ""}
        if (self._read("fail.retry", "") or "").strip() == "answers":
            out["retry"] = "answers"      # a retry asks for the answers again: the page has the person change them
        return out

    def _json(self, name: str):
        text = self._read(name)
        if text is None:
            return None
        try:
            return json.loads(text)
        except ValueError:
            return None

    def status(self, now: int) -> dict:
        steps = self._steps()
        result = self._json("result.json") if not self.consumed() else None
        early = (self._read("signin-early", "") or "").strip()
        return {
            "steps": steps,
            "failed": self._failed(steps),
            "action": self._json("action.json"),
            "done": result is not None,
            "result": result,
            "notice": ((self._read("notice", "") or "").strip()[:NOTICE_CHARS] or None) if result is None else None,
            "backup": self._json("backup.json"),
            "backup_ssh_key": (self._read("backup-ssh.pub") or "").strip() or None,
            "signin_early": early if early in SIGNIN_EARLY_STATES else None,
        }


def make_server(setup: SetupDir, origin: str, host: str = "0.0.0.0", port: int = 8790) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "setup-status"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        def _send(self, status: int, body: bytes = b"", extra: dict | None = None) -> None:
            self.send_response(status)
            req_origin = self.headers.get("Origin")
            self.send_header("Access-Control-Allow-Origin", req_origin if req_origin in (origin, "null") else origin)
            self.send_header("Vary", "Origin")
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _path(self) -> str:
            return self.path.split("?", 1)[0]

        def do_GET(self):
            setup.consume_if_due(int(time.time()))
            if self._path() != "/setup/status":
                return self._send(404)
            if setup.consumed():
                return self._send(410)
            if not setup.code_ok(self.headers.get("X-Setup-Code", "")):
                # consumption may have deleted the code hash since the check above
                return self._send(410 if setup.consumed() else 403)
            body = setup.status(int(time.time()))
            if setup.consumed():
                return self._send(410)
            self._send(200, json.dumps(body).encode(), {"Content-Type": "application/json"})

        def do_OPTIONS(self):
            setup.consume_if_due(int(time.time()))
            if not self._path().startswith("/setup/"):
                return self._send(404)
            self._send(204, b"", {
                "Access-Control-Allow-Methods": "GET, POST",
                "Access-Control-Allow-Headers": "X-Setup-Code, Content-Type",
                "Access-Control-Max-Age": "600",
            })

        def _other(self):
            setup.consume_if_due(int(time.time()))
            self._send(404)

        def do_POST(self):
            setup.consume_if_due(int(time.time()))
            path = self._path()
            if path not in ("/setup/answers", "/setup/keys", "/setup/signin", "/setup/retry"):
                return self._send(404)
            if setup.consumed() or not setup.code_ok(self.headers.get("X-Setup-Code", "")):
                self.close_connection = True
                return self._send(410 if setup.consumed() else 403, extra={"Connection": "close"})
            if "Transfer-Encoding" in self.headers:
                self.close_connection = True
                return self._send(411, extra={"Connection": "close"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                self.close_connection = True
                return self._send(413 if length > MAX_BODY else 400, extra={"Connection": "close"})
            raw = self.rfile.read(length) if length else b""
            action = setup.action()

            def error(status: int, message: str):
                self._send(status, json.dumps({"error": message}).encode(), {"Content-Type": "application/json"})

            if path == "/setup/answers":
                if action != {"kind": "answers"} or os.path.exists(setup._p("answers.env")) \
                        or os.path.exists(setup._p("answers.taken")):
                    return self._send(409)
                try:
                    setup.save_answers(raw.decode("utf-8"))
                except UnicodeDecodeError:
                    return error(400, "bad body")
                except BadAnswers as e:
                    return error(400, str(e))
                except FileExistsError:
                    return self._send(409)
            elif path == "/setup/keys":
                # the first round ({"kind": "keys"}) or the late one ({"kind": "keys", "late": true})
                if not (isinstance(action, dict) and action.get("kind") == "keys") or os.path.exists(setup._p("keys.env")) \
                        or os.path.exists(setup._p("keys.taken")):
                    return self._send(409)
                try:
                    setup.save_keys(raw.decode("utf-8"))
                except UnicodeDecodeError:
                    return error(400, "bad body")
                except BadAnswers as e:
                    return error(400, str(e))
                except FileExistsError:
                    return self._send(409)
            elif path == "/setup/signin":
                try:
                    early = json.loads(raw.decode("utf-8")).get("code")
                except (ValueError, AttributeError):
                    early = None
                if isinstance(early, str) and len(early) <= SIGNIN_EARLY_MAX and SIGNIN_EARLY.fullmatch(early):
                    try:
                        setup.save_early_signin(early)
                    except FileExistsError:
                        return self._send(409)
                    return self._send(204)
                if not (isinstance(action, dict) and action.get("kind") == "sign-in" and action.get("needs_code") is True):
                    return self._send(409)
                try:
                    code = json.loads(raw.decode("utf-8")).get("code")
                except (ValueError, AttributeError):
                    code = None
                if not isinstance(code, str) or not code.strip() or len(code) > SIGNIN_CODE_MAX \
                        or any(ord(c) < 32 or ord(c) == 127 for c in code):
                    return error(400, "bad value for code")
                setup.save_signin_code(code.strip())
            else:
                if not setup.has_failed_step():
                    return self._send(409)
                setup.request_retry()
            self._send(204)

        do_HEAD = do_PUT = do_DELETE = do_PATCH = _other

        def log_request(self, code="-", size="-"):
            sys.stderr.write(f"{self.command} {self._path()} {code}\n")

        def log_message(self, format, *args):
            pass

    return ThreadingHTTPServer((host, port), Handler)


def main() -> None:
    setup = SetupDir(os.environ.get("SETUP_STATE_DIR", "/var/lib/suslik-setup"))
    origin = os.environ.get("SETUP_PAGE_ORIGIN", "")
    if not re.fullmatch(r"https://[a-z0-9.-]+(:\d+)?", origin):
        sys.exit("setup-status: SETUP_PAGE_ORIGIN must look like https://host[:port]")
    make_server(setup, origin).serve_forever()


if __name__ == "__main__":
    main()
