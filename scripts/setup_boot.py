#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The unattended boot driver: certificate -> install -> database -> assistant -> backups -> suslik.

    setup_boot.py --state DIR --code-file F [--public-name NAME] [--report-address https://NAME]

--public-name: the name a machine behind NAT is reached by (setup.sh --public-ip / --public-name). --report-address:
the address setup.sh printed, sent to the page through ntfy.sh once the status endpoint answers (report()).

Run by setup.sh (and by the Mac app) after the machine has Docker and the checkout. It serves the
setup status endpoint (contract §3) from two boot containers until the stack takes over, installs the
stack from the answers, waits for the services, signs in to a subscription when one was chosen, makes
the owner and a pairing code, and writes the result the page shows.

Stdlib only. Every external effect is injected (run, connect, sleep, clock, signin), so the tests start
nothing. Secrets: the setup code is read from a file that is deleted at once and never goes in argv, a
config file or a log; answers files are deleted afterwards; every log line and failure tail goes
through redact().
"""
import hashlib
import hmac
import importlib.util
import ipaddress
import json
import os
import platform
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CHECKOUT = "/opt/suslik"
DATA_ROOT = "/opt/suslik-data"
CLOUD_ANSWERS = "/etc/suslik/answers.env"
# The server's own key for a Storage Box the setup page makes (scripts/backup_dest.py Box): made at the first step, its
# public half shown in the status (backup_ssh_key) for the page to put in the box; the private half never leaves.
BACKUP_KEY_DIR = "/etc/suslik/backup-ssh"
BOX_WAIT = 15 * 60                 # a new box's name takes a minute or two to resolve, and may refuse the key at first
# The install's name prefix (contract §1 SUSLIK_NAME_PREFIX), kept across runs of setup on this machine:
# setup.sh writes it before it prints the address.
NAME_PREFIX_FILE = "/etc/suslik/name-prefix"
NAME_PREFIX = re.compile(r"[a-z0-9]{4,16}")
BOOT_EDGE = "suslik-setup-edge"
BOOT_STATUS = "suslik-setup-status"
BOOT_NET = "suslik-setup"
# The official setup page; setup.sh carries the origin its release was built for (release-draft.yml),
# which wins.
DEFAULT_PAGE_URL = "https://jagajaga.me/suslik/setup"
DEFAULT_PAGE_ORIGIN = "https://" + urllib.parse.urlsplit(DEFAULT_PAGE_URL).netloc
STATUS_PORT = 8790
CERTIFICATE_WAIT = 10 * 60
ANSWERS_WAIT = 60 * 60
# The "More features" keys (SETUP_KEYS=yes): the page sends them once it sees the `keys` action, a few
# seconds; a page closed by then leaves them out (the done screen and the Inbox say which are off).
KEYS_WAIT = 15 * 60
# The late round of those keys: the page asks for its services ("Connect your services") while the install runs and
# sends them once setup asks again, after the suslik step's services are up. Waited for at most this long, never fatal.
LATE_KEYS_WAIT = 20 * 60
# Not a key: the services the person chose to connect in the app later (the page's CONNECT_IN_APP, e.g.
# telegram.whatsapp.google). Never in secrets.env and never "off"; passed on as result["connect_in_app"].
CONNECT_IN_APP = "CONNECT_IN_APP"
NOT_SECRET_KEYS = ("BACKUP_S3_ENDPOINT", "BACKUP_S3_BUCKET", "BACKUP_KIND", "BACKUP_SFTP_HOST", "BACKUP_SFTP_USER",
                   CONNECT_IN_APP)
HEALTH_WAIT = 20 * 60
# A one-time setup link's token (suslik/src/setup-links.js): 43 url-safe characters.
SETUP_LINK_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
RETRY_WAIT = 24 * 60 * 60
POLL = 5
STEPS = ("certificate", "install", "database", "assistant", "backups", "suslik")
# The first backup and its restore test, at the end of setup (a new server's data is small: minutes).
FIRST_BACKUP_WAIT = 45 * 60
# What the page says (status `notice`) when this server builds images instead of pulling them: a release
# pins them (images.lock: pulled in a few minutes); a pre-release or a git build has none, and an image whose
# pull fails is built too. Building the stack on a 4 GB server took 27 minutes (cloud e2e, 2026-12-07).
NOTICE_NO_LOCK = ("This release has no prebuilt images, so your server builds them itself: "
                  "setup takes about 30 minutes instead of 10.")
NOTICE_FALLBACK = ("Some of this release's prebuilt images could not be downloaded, so your server builds them "
                   "itself: setup takes longer than usual.")
# The compose profiles a set-up server runs (scripts/stack: MODULES suslik, its public name, the
# graph's embedder); services without a profile always run.
SETUP_PROFILES = ("suslik", "public", "embedder")
PREFETCH_WAIT = 15 * 60
TAIL_LINES = 40
# The Linux command tells the page its address by itself (the person still sees it printed, to paste if this fails):
# one message through ntfy.sh on a topic and with a MAC only the setup code makes. Nothing else is in it.
RELAY_URL = "https://ntfy.sh/"
RELAY_TRIES = 4
RELAY_PROBES = 24                  # the status endpoint answers on its name: tried every RELAY_WAIT seconds
RELAY_WAIT = 5
SIGNIN_TICK = 2                    # how often the background sign-in watch looks for a code
NOT_PUBLIC = [ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16")]


def features_off(have: set[str]) -> list[str]:
    """The setup page's optional keys that have no value: never where backups go, never CONNECT_IN_APP."""
    return [k for k in status_mod.FEATURE_KEYS
            if k not in have and k not in status_mod.BACKUP_KEYS and k != CONNECT_IN_APP]


def relay_topic(code: str) -> str:
    """The ntfy topic for one setup code: the first 32 hex characters of SHA-256("suslik-relay-topic\n" + code)."""
    return hashlib.sha256(("suslik-relay-topic\n" + code).encode("ascii")).hexdigest()[:32]


def relay_mac(code: str, address: str) -> str:
    """Hex HMAC-SHA256, keyed with the setup code, of "suslik-relay\n" + the address."""
    return hmac.new(code.encode("ascii"), ("suslik-relay\n" + address).encode("utf-8"), hashlib.sha256).hexdigest()


def relay_body(code: str, address: str) -> str:
    return json.dumps({"v": 1, "address": address, "mac": relay_mac(code, address)}, separators=(",", ":"))


def real_relay_post(url: str, body: str) -> int:
    """POST the message; its HTTP status (0: no answer). Never raises, never logs the body."""
    req = urllib.request.Request(url, data=body.encode("utf-8"), method="POST",
                                 headers={"Content-Type": "text/plain", "Cache": "no"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, ValueError):
        return 0


def real_status_probe(name: str, code: str, port: int | None = None) -> int:
    """GET /setup/status from this machine, as the page asks it: over HTTPS on 127.0.0.1:443 with the name's
    certificate (no hairpin through a router), or plain HTTP on 127.0.0.1:port (SUSLIK_TLS=external). The status code;
    0 when nothing answers."""
    request = (f"GET /setup/status HTTP/1.1\r\nHost: {name}\r\nX-Setup-Code: {code}\r\n"
               "Connection: close\r\n\r\n").encode()
    try:
        with socket.create_connection(("127.0.0.1", port or 443), timeout=10) as raw:
            if port:
                raw.sendall(request)
                head = raw.recv(64)
            else:
                with ssl.create_default_context().wrap_socket(raw, server_hostname=name) as s:
                    s.sendall(request)
                    head = s.recv(64)
        m = re.match(rb"HTTP/1\.[01] (\d{3})", head)
        return int(m.group(1)) if m else 0
    except (OSError, ssl.SSLError, ValueError):
        return 0


def default_origin() -> str:
    """The page origin setup.sh was built for (its environment), else the public page."""
    return os.environ.get("SETUP_PAGE_ORIGIN") or DEFAULT_PAGE_ORIGIN


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


installer = _load("suslik_installer", "scripts/installer.py")
stack_init = _load("suslik_stack_init", "scripts/stack-init.py")
signin_mod = _load("suslik_subscription_signin", "scripts/subscription_signin.py")
status_mod = _load("suslik_setup_status", "stack/setup/status.py")
pins = _load("suslik_pins", "scripts/pins.py")
backup_dest = _load("suslik_backup_dest", "scripts/backup_dest.py")
auto_update_mod = _load("suslik_auto_update", "scripts/auto_update.py")
backup_key_mod = _load("suslik_backup_key", "scripts/backup_key.py")
images_lock = installer.images_lock
SetupDir = status_mod.SetupDir
run_signin = signin_mod.run_signin
SigninRefused = signin_mod.SigninRefused


class BootError(Exception):
    """The first line is shown to the person setting up, so it never carries a secret."""


class KeyRefused(BootError):
    """The AI provider refused the key: a retry asks the page for the answers again (like SigninRefused)."""


# An API key the assistant will think with is tried once before setup says it is done: a refused key
# fails the assistant step instead of a server that never answers (the setup e2e's cloud-failure).
# Listing the models costs nothing and needs only a valid key. (env name, shown name, URL, headers)
KEY_CHECKS = {
    "anthropic-key": ("ANTHROPIC_API_KEY", "Anthropic", "https://api.anthropic.com/v1/models",
                      lambda k: {"x-api-key": k, "anthropic-version": "2023-06-01"}),
    "openai-key": ("OPENAI_API_KEY", "OpenAI", "https://api.openai.com/v1/models",
                   lambda k: {"Authorization": "Bearer " + k}),
}
KEY_TRIES = 6


def key_refused(name: str) -> str:
    """What the page (and the terminal) says for a key the provider refused: in words, with what to do; the HTTP
    status stays in the log ("checking the ... API key: HTTP 401")."""
    return f"{name} did not accept this API key. Copy it again, all of it, or make a new one, and enter it again."
KEY_RETRY = 10


def real_key_check(url: str, headers: dict[str, str]) -> int:
    """The HTTP status of a GET (0: no answer). Never raises, never logs."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers, method="GET"), timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, ValueError):
        return 0


# -- pure helpers ------------------------------------------------------------------------------

def sslip_name(ip: str, prefix: str = "") -> str:
    """<prefix>-a-b-c-d.sslip.io: sslip.io and nip.io resolve any name that ends in the dashed address,
    and both are public suffixes, so the prefix gives each install a name (and a Let's Encrypt
    certificate) of its own even on an address an earlier server had (run 45667015926: "too many
    certificates (5) already issued for this exact set of identifiers")."""
    dashed = ip.replace(".", "-")
    return f"{prefix}-{dashed}.sslip.io" if prefix else dashed + ".sslip.io"


def new_name_prefix() -> str:
    """Six lower-case base32 characters."""
    return "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz234567") for _ in range(6))


def name_prefix(given: dict[str, str], path: str) -> str:
    """The install's name prefix: the answers' SUSLIK_NAME_PREFIX (the page made it, and polls the name
    it makes), else the one an earlier run on this machine kept, else a new one. Kept in `path`."""
    prefix = given.get("SUSLIK_NAME_PREFIX", "")
    if not NAME_PREFIX.fullmatch(prefix):
        try:
            with open(path, encoding="utf-8") as f:
                prefix = f.read().strip()
        except (FileNotFoundError, UnicodeDecodeError):
            prefix = ""
    if not NAME_PREFIX.fullmatch(prefix):
        prefix = new_name_prefix()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _remove(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(prefix + "\n")
    return prefix


def public_ipv4(run) -> str:
    rc, out = run(["ip", "-4", "route", "get", "1.1.1.1"])
    m = re.search(r"\bsrc\s+(\d+\.\d+\.\d+\.\d+)", out or "")
    if rc != 0 or not m:
        raise BootError("could not find this machine's IPv4 address (no public IPv4 address, so no HTTPS certificate)")
    ip = ipaddress.ip_address(m.group(1))
    if any(ip in net for net in NOT_PUBLIC):
        raise BootError("this machine has no public IPv4 address, so it cannot get an HTTPS certificate; "
                        "use a server with a public address, or forward ports 80 and 443 to this one and give it a "
                        "public name, as the install guide says")
    return str(ip)


# What the page and the done screen say when backups are off, and where to change that later (no command line).
BACKUP_LATER = "Backups are off until you set them up in the Suslik app: Settings ▸ Backups."
# Where photos and files from chats go without a bucket (stack-init.py: the encrypted store on this server's disk).
MEDIA_LOCAL = ("Photos and files from your chats are kept on this server's disk, encrypted, once you turn an import on; "
               "a long chat history can fill it. Choose a bucket in the Suslik app (Settings ▸ Backups) before you turn "
               "an import on, and they are kept there instead.")
BACKUP_OFF = {"state": "off", "where": None, "first": None, "media": MEDIA_LOCAL,
              "message": "You chose no backups. Set them up any time in the Suslik app: Settings ▸ Backups."}
BACKUP_RETRY = "Try again in the Suslik app: Settings ▸ Backups ▸ Back up now."


def sentence_of(text: str) -> str:
    t = text.strip().rstrip(".")
    return (t[:1].upper() + t[1:] + ".") if t else ""


def setup_origin(cloud_server: bool, system: str | None = None) -> str:
    """Where this server was set up (SETUP_ORIGIN in config/instance.env): "cloud" (a server the setup page made),
    "mac" (the Mac app, on the Mac itself) or "linux" (setup.sh on a machine of the owner's). Circles reads it: only
    cloud and mac servers, which have no terminal the owner uses, may take the circles genesis from the app (trust on
    first use, frontdesk/genesis.py), as can a server whose installer wrote CIRCLES_ENROL=app on the host. Never from
    the answers: the page cannot choose either (merge_answers)."""
    if cloud_server:
        return "cloud"
    return "mac" if (system or platform.system()) == "Darwin" else "linux"


# Never taken from the page's answers: CIRCLES_ENROL=app lets the app write the circles genesis on first use
# (frontdesk/genesis.py app_path), and only the installer on the host writes it (scripts/installer.py, circles).
HOST_ONLY = ("CIRCLES_ENROL",)


def merge_answers(given: dict[str, str], public_name: str, page_origin: str) -> dict[str, str]:
    # SUSLIK_NAME_PREFIX is already in the public name; it is not a setting of its own.
    out = {k: v for k, v in given.items()
           if k not in ("SETUP_CODE", "SUSLIK_FETCH_TOKEN", "SETUP_KEYS", "SUSLIK_NAME_PREFIX", *HOST_ONLY)}
    out["DATA_ROOT"] = DATA_ROOT
    out["START"] = "yes"
    out["WAIT_SECONDS"] = "0"
    out.setdefault("SUSLIK_PUBLIC_NAME", public_name)
    out.setdefault("SETUP_PAGE_ORIGIN", page_origin)
    out["MODULES"] = "suslik,proactive" if out.get("AI_PROVIDER") == "anthropic-key" else "suslik"
    return out


def redact(text: str, secrets: list[str]) -> str:
    for value in sorted({s for s in secrets if s and len(s) >= 8}, key=len, reverse=True):
        text = text.replace(value, "[hidden]")
    def line(m: re.Match) -> str:
        return f"{m.group(1)}=[hidden]" if installer.SECRET_NAME.search(m.group(2)) else m.group(0)
    return re.sub(r"^(\s*(?:export\s+)?([A-Z][A-Z0-9_]*))=.*$", line, text, flags=re.M)


def read_lock(root: str = ROOT):
    """The release's images.lock (scripts/images_lock.py), or None: none, or one that does not parse
    (then the stack is built, as without one)."""
    try:
        return images_lock.read(root)
    except (OSError, ValueError):
        return None


def prefetch_refs(root: str = ROOT) -> list[str]:
    """The pinned images the install step needs: what the services of a set-up server run, and the
    stack's own images, by digest when the release pins them (images.lock), else what they are built
    from. Pulled while the certificate step waits, so the install starts with them on disk (the
    assistant's base image alone is about 1.2 GB compressed)."""
    refs: list[str] = []
    lock = read_lock(root)
    mine = images_lock.own_images(root)
    later = set() if lock else set(app_build_targets(root)[1])     # built at setup too (_build_app_images)
    for service, svc in pins.compose_services(root).items():
        if svc["profiles"] and not set(svc["profiles"]) & set(SETUP_PROFILES) and service not in later:
            continue
        build = svc.get("build")
        if lock and mine.get(service) in lock.images:
            refs.append(lock.ref(mine[service]))
        elif build is None:
            refs.append(pins.defaults(svc.get("image", "")))
        elif "$" not in build["context"]:
            refs += [ref for ref, _ in pins.dockerfile_images(root, os.path.join(build["context"], build["dockerfile"]))
                     if not ref.startswith(COMPILE_ONLY)]
    pinned = [r for r in refs if re.fullmatch(r"[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}", r)]
    return list(dict.fromkeys(pinned))


# What only the fallback of telegram-backup's image starts from: compiling its Go tools (gotd's `tg` package)
# holds about 3 GB of memory, more than a 4 GB server has beside the system (measured on the CI server under a 3 GB cap,
# GOGC=25 and GOMAXPROCS=1 included). A release ships them prebuilt and setup.sh fetches them (contract §6), so
# the image installs them; the toolchain is pulled only when they are missing.
COMPILE_ONLY = ("golang:",)


def _go_programs(tools: str) -> tuple[str, ...]:
    """The Go programs telegram-backup/tools builds (tools/build.sh): each directory there with a go.mod."""
    try:
        return tuple(sorted(n for n in os.listdir(tools) if os.path.isfile(os.path.join(tools, n, "go.mod"))))
    except OSError:
        return ()


TELEGRAM_TOOLS = _go_programs(os.path.join(ROOT, "telegram-backup", "tools"))


def telegram_tools_arch(root: str = ROOT, machine: str | None = None) -> str:
    """The architecture whose prebuilt Telegram tools are all in telegram-backup/prebuilt (scripts/stack then
    builds the image from them, stage tools-prebuilt), or "" (the image compiles them)."""
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(machine or platform.machine(), "")
    d = os.path.join(root, "telegram-backup", "prebuilt")
    try:
        listed = os.path.getsize(os.path.join(d, "SHA256SUMS")) > 0
    except OSError:
        listed = False
    ok = arch and listed and TELEGRAM_TOOLS and all(os.path.isfile(os.path.join(d, f"{t}-linux-{arch}")) for t in TELEGRAM_TOOLS)
    return arch if ok else ""


def app_build_targets(root: str = ROOT) -> tuple[list[str], list[str]]:
    """(profiles, services): the stack's own images (built, not pulled) of every module Settings ▸ Connections can
    switch on (scripts/connector.py MODULES, with what each requires and what each runs on demand), and the compose
    profiles that name them."""
    connector = _load("suslik_connector", "scripts/connector.py")
    # and the backup module, which setup and Settings ▸ Backups switch on (scripts/backup_dest.py)
    modules = installer.with_requirements(sorted({m for ms in connector.MODULES.values() for m in ms} | {"backup"}))
    profiles = {"google" if m in ("gmail", "calendar") else m for m in modules}
    on_demand = {s for m in modules for s in installer.ON_DEMAND.get(m, ())}
    services, used = [], set()
    for name, svc in pins.compose_services(root).items():
        if not svc.get("build"):
            continue
        hit = set(svc["profiles"]) & profiles
        if hit or name in on_demand:
            services.append(name)
            used |= hit | (set(svc["profiles"]) if name in on_demand else set())
    return sorted(used), services


def _spawn(fn) -> None:
    threading.Thread(target=fn, daemon=True).start()


def certificate_ready(name: str, connect) -> bool:
    try:
        connect("127.0.0.1", 443, server_hostname=name)
        return True
    except (OSError, ssl.SSLError, ValueError):
        return False


def real_connect(host: str, port: int, server_hostname: str) -> None:
    ctx = ssl.create_default_context()
    with socket.create_connection((host, port), timeout=10) as s:
        with ctx.wrap_socket(s, server_hostname=server_hostname):
            pass


def real_run(argv, input=None):
    p = subprocess.run(list(argv), input=input, capture_output=True, text=True, cwd=ROOT, errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def _read_env(path: str) -> dict[str, str]:
    try:
        with open(path, encoding="utf-8") as f:
            return installer.parse_env(f.read())
    except FileNotFoundError:
        return {}


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _write_private(path: str, text: str) -> None:
    """Root-only file in a root-only directory; never through a symlink."""
    _remove(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def _default_chown(path: str, uid: int, gid: int) -> None:
    if os.getuid() == 0:
        os.lchown(path, uid, gid)


class Owned:
    """A SetupDir whose files follow the state directory's owner after every write. The driver runs as
    root; the status container runs as an unprivileged user and must read and replace these files."""
    WRITERS = ("mark", "fail", "set_action", "set_notice", "finish", "save_answers", "take_answers", "take_keys",
               "take_retry", "take_signin_code", "consume_if_due", "note_backup", "publish_backup_key",
               "take_early_signin", "note_signin_early", "mark_signin_done")

    def __init__(self, setup, own):
        self._setup, self._own = setup, own

    def __getattr__(self, name):
        attr = getattr(self._setup, name)
        if name not in self.WRITERS:
            return attr
        def call(*a, **k):
            self._own()
            try:
                return attr(*a, **k)
            finally:
                self._own()
        return call


# -- the driver --------------------------------------------------------------------------------

class Boot:
    def __init__(self, setup, code: str, run, connect, sleep, clock, signin=run_signin, *,
                 root: str = ROOT, data_root: str = DATA_ROOT, cloud_answers: str = CLOUD_ANSWERS,
                 prefix_file: str = NAME_PREFIX_FILE,
                 post=None, chown=None, uid: int | None = None, gid: int | None = None, key_check=None,
                 spawn=None, model_http=None, cloud_server: bool | None = None, s3=None, resolve=None,
                 backup_key_dir: str = BACKUP_KEY_DIR, systemd_dir: str | None = None,
                 public_name: str = "", report_address: str = "", relay_post=None, status_probe=None):
        self.uid = int(os.environ.get("PUID") or 1000) if uid is None else uid
        self.gid = int(os.environ.get("PGID") or 1000) if gid is None else gid
        self.chown = chown or _default_chown
        self.boot_up = False       # are the boot containers believed to be running
        self._origin, self._port = "", ""
        self._raw_setup = setup
        # What only root may touch (logs, the merged answers, the boot proxy's config) lives beside the
        # state directory, not in it: the status container can write there.
        self.private = setup.path.rstrip("/") + ".private"
        if os.path.islink(self.private):
            raise BootError("the private directory is a symlink")
        os.makedirs(self.private, mode=0o700, exist_ok=True)
        os.chmod(self.private, 0o700)
        self.setup = Owned(setup, self.own_state)
        self.code, self.run, self.connect = code, run, connect
        self.sleep, self.clock, self.signin = sleep, clock, signin
        self.root, self.data_root, self.cloud_answers = root, data_root, cloud_answers
        self.prefix_file = prefix_file
        self.post = post or signin_mod.real_post
        self.key_check = key_check or real_key_check
        self.model_http = model_http or installer.ai_models.real_http
        self.no_model: str = ""                       # why the key can use no model (the assistant step says it)
        self.key_unchecked: str = ""                  # the provider never answered the key check (the done screens say it)
        self.spawn = spawn or _spawn
        self.systemd_dir = systemd_dir or auto_update_mod.SYSTEMD
        self.prefetching: list[threading.Event] | None = None   # one per image being pulled ahead
        self.public_name = ""
        self.server_name = ""
        self.external = False
        self.secrets: list[str] = [code]
        self.given: dict[str, str] | None = None     # kept so a retried install does not ask again
        self.answers_rejected = False                 # ... unless the answers themselves were the problem
        self.kept: dict[str, str] = {}                # then what the page cannot resend is kept (memory only)
        self.keys: dict[str, str] | None = None      # the "More features" keys, once asked for (memory only)
        self.owner: dict | None = None
        self.late_keys_done = False                   # the late round of keys is asked once per run
        self.connect_in_app = ""                      # CONNECT_IN_APP, passed on in the result
        self.late_keys_missed = False                 # the late round timed out: result["late_keys"] = "missed"
        self.locked = False                           # the images came from the release's images.lock
        self.settings_path = None                     # config/instance.env under root; a test points it elsewhere
        # Where backups go: decided once at the install (backup_plan), the first backup at the end (backups)
        self.s3, self.resolve = s3, resolve           # the S3 calls and the name lookup (tests fake them)
        self.backup_key_dir = backup_key_dir
        self.backup: dict | None = None               # the page's note: {state, where, first, message}
        self.backup_dest = None                       # a checked backup_dest.Dest, when backups go somewhere
        self.step = ""
        # A server the setup page made (setup.sh passes SUSLIK_CLOUD_SERVER=1 from its cloud-init): until its
        # status server has a certificate, nothing can tell the page that setup stopped, so a failure then
        # switches it off and the page reads that from the provider (the cloud-init does the same for setup.sh).
        self.cloud_server = os.environ.get("SUSLIK_CLOUD_SERVER") == "1" if cloud_server is None else cloud_server
        self.stack = os.path.join(root, "scripts", "stack")
        # setup.sh's --public-ip / --public-name: the name a machine behind NAT is reached by (the answers' too)
        self.given_public_name = public_name
        # the address setup.sh printed, told to the page once the status endpoint answers ('' : not reported)
        self.report_address = report_address
        self.relay_post = relay_post or real_relay_post
        self.status_probe = status_probe or real_status_probe
        self.reported = False
        # the Claude subscription sign-in, redeemed the moment its code arrives (subscription_signin.ClaudeSignin)
        self.claude = signin_mod.ClaudeSignin(self.setup, self.post, clock, on_secret=self.secrets.append,
                                              log=lambda m: self._log_to("signin", m))
        self.watching = False
        self.own_state()

    # -- plumbing ---------------------------------------------------------------------------

    def own_state(self) -> None:
        """Hand the state directory and the files in it to the status container's user (mode 700 on the
        directory)."""
        top = self.setup.path
        os.chmod(top, 0o700)
        self.chown(top, self.uid, self.gid)
        # Top level only, never through a symlink: the status container (uid 1000) can write here.
        # (paired.d belongs to the gateway; the driver's own files live in self.private.)
        for name in os.listdir(top):
            path = os.path.join(top, name)
            if os.path.islink(path):
                os.unlink(path)      # nothing of ours is a link; the link itself goes, not what it points at
            else:
                self.chown(path, self.uid, self.gid)

    def _log_path(self, step: str) -> str:
        d = os.path.join(self.private, "logs")
        os.makedirs(d, mode=0o700, exist_ok=True)
        return os.path.join(d, step + ".log")

    def _log(self, text: str) -> None:
        self._log_to(self.step, text)

    def _log_to(self, name: str, text: str) -> None:
        fd = os.open(self._log_path(name), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(redact(text, self.secrets).rstrip("\n") + "\n")

    def command(self, argv: list[str], what: str, check: bool = True, input: str | None = None) -> tuple[int, str]:
        started = self.clock()
        rc, out = self.run(argv, input=input) if input is not None else self.run(argv)
        self._log("$ " + " ".join(argv))
        self._log(out or "")
        self._log(f"exit {rc} after {int(self.clock() - started)} s")
        if check and rc != 0:
            raise BootError(f"{what} failed (exit {rc})")
        return rc, out or ""

    def pin(self, prefix: str) -> str:
        with open(os.path.join(self.root, "stack", "compose.yml"), encoding="utf-8") as f:
            m = re.search(r"^\s*image:\s*(" + re.escape(prefix) + r"\S*@sha256:[0-9a-f]{64})\s*$", f.read(), re.M)
        if not m:
            raise BootError(f"no pinned {prefix} image in stack/compose.yml")
        return m.group(1)

    def services(self) -> dict[str, tuple[str, str]]:
        rc, text = self.run([self.stack, "ps", "-a", "--format", "json"])
        text = (text or "").strip()
        try:
            rows = json.loads(text) if text.startswith("[") else [json.loads(l) for l in text.splitlines() if l.startswith("{")]
        except ValueError:
            rows = []
        return {r.get("Service", "?"): (r.get("State", ""), r.get("Health", "")) for r in rows}

    def signin_tick(self) -> None:
        """Redeem a code. The install or assistant step handles a blocked sign-in."""
        try:
            self.claude.tick()
        except Exception as e:      # noqa: BLE001 - the assistant step says it if the sign-in never comes
            self._log_to("signin", f"Claude sign-in: {type(e).__name__}")

    def watch_signin(self, sleep=time.sleep) -> None:
        """A background thread that redeems a sign-in code within seconds of its arrival, whatever step runs (a long
        build included): an authorization code lives only about ten minutes."""
        if self.watching:
            return
        self.watching = True
        def loop() -> None:
            while self.watching:
                self.signin_tick()
                sleep(SIGNIN_TICK)
        threading.Thread(target=loop, daemon=True).start()

    def _want_signin(self, given: dict[str, str]) -> None:
        if given.get("AI_PROVIDER") == "claude-subscription":
            self.claude.want()

    def wait_for(self, what: str, ok, timeout: int) -> None:
        deadline = self.clock() + timeout
        while True:
            self.signin_tick()
            if ok():
                return
            if self.clock() >= deadline:
                raise BootError(f"{what} did not come up within {timeout // 60} minutes")
            self.sleep(POLL)

    def wait_service(self, name: str, healthy: bool) -> None:
        def ok() -> bool:
            state, health = self.services().get(name, ("", ""))
            return state == "running" and (health == "healthy" if healthy else health in ("", "healthy"))
        self.wait_for(name, ok, HEALTH_WAIT)

    def cloud(self) -> dict[str, str]:
        return _read_env(self.cloud_answers)

    # -- steps ------------------------------------------------------------------------------

    def certificate(self) -> None:
        self.backup_key()
        cloud = self.cloud()
        origin = cloud.get("SETUP_PAGE_ORIGIN") or default_origin()
        self.external = cloud.get("SUSLIK_TLS") == "external"
        self._origin = origin
        if self.external:
            self.public_name = cloud.get("SUSLIK_PUBLIC_NAME", "")
            self._port = cloud.get("SUSLIK_HTTP_PORT", "")
            if not self.public_name or not self._port.isdigit():
                raise BootError("SUSLIK_TLS=external needs SUSLIK_PUBLIC_NAME and SUSLIK_HTTP_PORT")
            self._start_boot()
            self.prefetch()
            self.server_name = self.public_name
            self._ready(cloud)
            return
        self.public_name = self.given_public_name or cloud.get("SUSLIK_PUBLIC_NAME") or sslip_name(
            public_ipv4(self.run), name_prefix(cloud, self.prefix_file))
        self._start_boot()
        self.prefetch()
        names = [n for n in (self.public_name, installer.fallback_name(self.public_name)) if n]
        found: list[str] = []
        def ok() -> bool:
            found[:] = [n for n in names if certificate_ready(n, self.connect)][:1]
            return bool(found)
        self.wait_for("the HTTPS certificate", ok, CERTIFICATE_WAIT)
        self.server_name = found[0]
        self._ready(cloud)

    def _ready(self, cloud: dict[str, str]) -> None:
        """The status endpoint is up: tell the page where it is (setup.sh's address), and, when the answers are
        already here (a cloud-init's or the terminal's), start the Claude sign-in now rather than after the install."""
        self.report()
        self._want_signin(cloud)

    def report(self) -> None:
        """Send setup.sh's printed address to the page through ntfy.sh (relay_body), once the status endpoint answers
        on its name. In the background, a few tries, short timeouts; never fatal and never logged with the code."""
        if self.reported or not self.report_address:
            return
        self.reported = True
        address, name = self.report_address, self.server_name or self.public_name
        port = int(self._port) if self.external and self._port.isdigit() else None
        def send() -> None:
            try:
                for _ in range(RELAY_PROBES):
                    if self.status_probe(name, self.code, port) == 200:
                        break
                    self.sleep(RELAY_WAIT)
                else:
                    self._log_to("report", "the status endpoint did not answer on its name: the address was not sent")
                    return
                url = RELAY_URL + relay_topic(self.code)
                for attempt in range(RELAY_TRIES):
                    status = self.relay_post(url, relay_body(self.code, address))
                    self._log_to("report", f"sent the address to the page: {f'HTTP {status}' if status else 'no answer'}")
                    if 200 <= status < 300:
                        return
                    if attempt + 1 < RELAY_TRIES:
                        self.sleep(RELAY_WAIT)
            except Exception as e:      # noqa: BLE001 - the person can still paste the address
                self._log_to("report", f"the address was not sent: {type(e).__name__}")
        self.spawn(send)

    def prefetch(self) -> None:
        """Start pulling the images the install step needs, each in the background, once per run.
        Best effort: a pull that fails here is only logged, and the install step fetches the image
        itself."""
        if self.prefetching is not None:
            return
        self.prefetching = []
        try:
            refs = prefetch_refs(self.root)
        except (OSError, ValueError, KeyError) as e:
            self._log_to("prefetch", f"nothing pulled ahead: {type(e).__name__}")
            return
        for ref in refs:
            done = threading.Event()
            self.prefetching.append(done)
            def pull(ref=ref, done=done) -> None:
                try:
                    started = self.clock()
                    ref, rc, out = images_lock.pull(ref, self.run)
                    self._log_to("prefetch", f"$ docker pull -q {ref}\n{(out or '').strip()}\nexit {rc} after {int(self.clock() - started)} s")
                except Exception as e:      # a background pull never stops setup
                    self._log_to("prefetch", f"docker pull {ref}: {type(e).__name__}")
                finally:
                    done.set()
            self.spawn(pull)

    def _prefetched(self) -> None:
        """Wait (a bounded time) for the pulls started ahead: an image the build starts from while it
        is still being pulled would be downloaded a second time."""
        deadline = self.clock() + PREFETCH_WAIT
        while any(not e.is_set() for e in self.prefetching or []) and self.clock() < deadline:
            self.signin_tick()
            self.sleep(1)

    def _start_boot(self) -> None:
        """The boot status container (and, with our own certificate, the boot proxy)."""
        self._stop_boot(check=False)
        status_run = ["docker", "run", "-d", "--name", BOOT_STATUS, "--read-only", "--user", f"{self.uid}:{self.gid}",
                      "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                      "-e", "SETUP_STATE_DIR=/setup", "-e", f"SETUP_PAGE_ORIGIN={self._origin}", "-e", "PYTHONUNBUFFERED=1",
                      "-v", f"{os.path.join(self.root, 'stack', 'setup', 'status.py')}:/status.py:ro",
                      "-v", f"{self.setup.path}:/setup"]
        image = self.pin("python:")
        if self.external:
            self.command(status_run + ["-p", f"127.0.0.1:{self._port}:{STATUS_PORT}", image, "python3", "/status.py"],
                         "starting the setup status server")
            self.boot_up = True
            return
        values = {"SUSLIK_PUBLIC_NAME": self.public_name, "PUBLIC_EDGE_MODE": "setup",
                  "SUSLIK_FALLBACK_NAME": installer.fallback_name(self.public_name)}
        edge_dir = os.path.join(self.private, "edge")
        os.makedirs(edge_dir, mode=0o700, exist_ok=True)
        _write_private(os.path.join(edge_dir, "Caddyfile"), stack_init.public_caddyfile(values))
        os.chmod(os.path.join(edge_dir, "Caddyfile"), 0o644)      # caddy in its container reads it
        os.makedirs(os.path.join(self.data_root, "data", "public-edge"), exist_ok=True)
        if self.services().get("public-edge", ("", ""))[0] == "running":
            # setup run again on a machine whose stack is up (the page's "run the command again" after a failed
            # step): its proxy holds ports 80 and 443 until the install starts it again
            self.command([self.stack, "stop", "public-edge"], "stopping the stack's HTTPS proxy")
        self.command(["docker", "network", "create", BOOT_NET], "creating the boot network")
        self.command(status_run + ["--network", BOOT_NET, "--network-alias", "setup-status", image,
                                   "python3", "/status.py"], "starting the setup status server")
        self.command(["docker", "run", "-d", "--name", BOOT_EDGE, "--network", BOOT_NET,
                      "-p", "80:80", "-p", "443:443", "--read-only", "--tmpfs", "/config", "-e", "XDG_CONFIG_HOME=/config",
                      "--cap-drop", "ALL", "--cap-add", "NET_BIND_SERVICE", "--security-opt", "no-new-privileges",
                      "-v", f"{os.path.join(edge_dir, 'Caddyfile')}:/etc/caddy/Caddyfile:ro",
                      "-v", f"{os.path.join(self.data_root, 'data', 'public-edge')}:/data",
                      self.pin("caddy:")], "starting the HTTPS proxy")
        self.boot_up = True

    def _stop_boot(self, check: bool = True) -> None:
        for name in (BOOT_STATUS,) if self.external else (BOOT_EDGE, BOOT_STATUS):
            self.command(["docker", "rm", "-f", name], "removing a boot container", check=check)
        if not self.external:
            self.command(["docker", "network", "rm", BOOT_NET], "removing the boot network", check=False)
        self.boot_up = False

    def _hand_back(self) -> None:
        """Retrying a step after the install while the boot containers stand in for the stack: remove them
        and bring the stack up again, so its own setup-status and proxy serve the page."""
        self._stop_boot()
        self.command([self.stack, "up", "-d"], "starting the stack")

    def _keep_serving(self) -> None:
        """After the hand-over, a failure must still reach the page: when the stack's own status server is
        not running, bring the boot containers back (they are removed again before the next install)."""
        if self.boot_up or not self._origin:
            return
        if self.services().get("setup-status", ("", ""))[0] == "running":
            return
        self.step = "boot"
        self._start_boot()

    def _answers(self) -> dict[str, str]:
        if self.given is not None:
            return self.given
        cloud = self.cloud()
        if cloud.get("AI_PROVIDER") or cloud.get("OWNER_NAME"):
            self.given = cloud
        else:
            self.claude.pause()
            self.setup.set_action({"kind": "answers"})
            box: list = []
            def got() -> bool:
                box[:] = [self.setup.take_answers()]
                return box[0] is not None
            try:
                self.wait_for("the answers", got, ANSWERS_WAIT)
            finally:
                self.setup.set_action(None)
            self.given = {**self.kept, **box[0]}
        self.secrets += [v for k, v in self.given.items() if len(v) >= 8 and installer.SECRET_NAME.search(k)]
        return self.given

    def _keys(self, given: dict[str, str]) -> dict[str, str]:
        """The "More features" keys, when the answers say some will come (SETUP_KEYS=yes): asked for with
        the `keys` action and taken once. None arriving in KEYS_WAIT is not a failure: setup goes on without
        them, and their features stay off."""
        if self.keys is not None:
            return self.keys
        if given.get("SETUP_KEYS") != "yes":
            self.keys = {}
            return self.keys
        self.claude.pause()
        self.setup.set_action({"kind": "keys"})
        box: list = [None]
        def got() -> bool:
            box[0] = self.setup.take_keys()
            return box[0] is not None
        try:
            self.wait_for("the extra keys", got, KEYS_WAIT)
        except BootError:
            self._log("the extra keys did not arrive; going on without them")
        finally:
            self.setup.set_action(None)
        self.keys = {k: v for k, v in (box[0] or {}).items() if k in status_mod.FEATURE_KEYS and v}
        if CONNECT_IN_APP in self.keys:
            self.connect_in_app = self.keys.pop(CONNECT_IN_APP)
        self.secrets += [v for k, v in self.keys.items() if v and k not in NOT_SECRET_KEYS]
        self._log("extra keys: " + (", ".join(sorted(self.keys)) or "none"))
        return self.keys

    def install(self) -> None:
        answers_path = os.path.join(self.private, "answers.env")
        try:
            given = {**self._answers()}
            given.update(self._keys(given))
            self._want_signin(given)            # the sign-in action shows during the install, not after it
            if given.get("AI_PROVIDER") == "claude-subscription":
                self.claude.check_allowed()
            self.backup_plan(given)
            if not self.public_name:
                self.public_name = given.get("SUSLIK_PUBLIC_NAME") or self.server_name
            merged = merge_answers(given, self.public_name,
                                   given.get("SETUP_PAGE_ORIGIN") or default_origin())
            merged["SETUP_ORIGIN"] = setup_origin(self.cloud_server)
            if self.server_name and merged.get("SUSLIK_TLS") != "external":
                # The certificate step decided the served name (R18): the gateway's origin, its /pair
                # links and server_url must all be the name that has a certificate, and the installer
                # serves its twin as SUSLIK_FALLBACK_NAME.
                self.public_name = merged["SUSLIK_PUBLIC_NAME"] = self.server_name
            self.external = merged.get("SUSLIK_TLS") == "external"
            merged.update(self.choose_models(merged))
            if self.no_model:
                # a key the provider refused, or one that may use none of the models: the same answer after a
                # 15-minute build, so the page asks for another key at once (KeyRefused: from the install again)
                self._log(self.no_model)
                raise KeyRefused(self.no_model)
            lock = read_lock(self.root)
            if lock and not given.get("IMAGE_SOURCE"):
                merged.update(images_lock.settings(lock))     # the release's own images, by digest
            # what setup leaves off, for the app's one-time Inbox notice (suslik/src/setup-notices.js)
            merged["SETUP_FEATURES_OFF"] = ",".join(features_off(set(k for k, v in merged.items() if v)))
            # the services the owner chose to finish in the app (the page's "Connect your services" step): one Inbox
            # item each, "Finish connecting X", that opens its page in the app (suslik/src/setup-notices.js). A
            # setting, never a secret: CONNECT_IN_APP itself goes nowhere. Usually it comes in the late round
            # (late_keys writes it then).
            merged["SETUP_CONNECT_IN_APP"] = ",".join(status_mod.connect_ids(merged.pop(CONNECT_IN_APP, "") or self.connect_in_app))
            # where backups go is the backup's own remote (written below), never a setting or a secret
            for k in (*backup_dest.KEYS, *backup_dest.BOX_KEYS, backup_dest.SKIP):
                merged.pop(k, None)
            box = isinstance(self.backup_dest, backup_dest.Box)
            if self.backup_dest is not None:
                merged["MODULES"] = ",".join(installer.with_requirements(installer.csv(merged.get("MODULES", "")) + ["backup"]))
                merged["BACKUP_REMOTE"] = (f"{backup_dest.BOX_REMOTE}:{backup_dest.BOX_DIR}" if box
                                           else f"{backup_dest.REMOTE}:{self.backup_dest.bucket}")
                # the encrypted media store (chat photos and files) goes to the same place, under media/
                merged["MEDIA_STORE_REMOTE"] = (backup_dest.box_media_place(self.backup_dest) if box
                                                else backup_dest.media_place(self.backup_dest))
            install = os.path.join(self.root, "install")
            def write(start: str) -> None:
                _write_private(answers_path, "".join(f"{k}={v}\n" for k, v in {**merged, "START": start}.items()))
            write("no")
            try:
                self.command([install, "--answers", answers_path], "writing the configuration")
            except BootError:
                self.answers_rejected = True      # the installer validates the answers here (R17)
                raise
            # The START=no install stops before apply(): render .env (the bootstrap passwords compose
            # interpolates for build and pull too) and the rest of the generated config now.
            self.command([sys.executable, os.path.join(self.root, "scripts", "stack-init.py")],
                         "preparing the stack")
            settings = _read_env(os.path.join(self.root, "config", "instance.env"))
            if self.backup_dest is not None:
                owner = (int(settings.get("PUID") or self.uid), int(settings.get("PGID") or self.gid))
                if isinstance(self.backup_dest, backup_dest.Box):
                    backup_dest.write_box_remote(backup_dest.config_dir(settings), self.backup_dest, int(self.clock()), owner)
                else:
                    backup_dest.write_remote(backup_dest.config_dir(settings), self.backup_dest, int(self.clock()), owner)
                moved, words = backup_dest.write_media_remote(os.path.join(settings.get("DATA_DIR", ""), "media"),
                                                              self.backup_dest, owner)
                self._log(f"media store: {words}")
                self._note_backup(**{k: v for k, v in (self.backup or {}).items() if k != "media"}, media=words)
            self._prefetched()
            if images_lock.applies(lock, settings):
                self.locked = True
                self._fetch_locked(lock)
            else:
                building = settings.get("IMAGE_SOURCE", "build") == "build"
                if building:
                    self._log("images: no images.lock for these settings: building every image on this server")
                    self.setup.set_notice(NOTICE_NO_LOCK)
                self.command([self.stack, "pull" if not building else "build"], "getting the images")
                if building:
                    self._build_app_images()
            self.setup.set_notice(None)
            self._stop_boot()
            write("yes")
            self.command([install, "--answers", answers_path], "starting the stack")
        finally:
            _remove(answers_path)
            _remove(self.cloud_answers)

    def _build_app_images(self) -> None:
        """On a server that builds its own images, also the images of the modules the apps switch on later: the
        connector (scripts/connector.py) only pulls through the Docker proxy, it cannot build. One at a time (all at
        once filled a 4 GB server's memory and swap and it stopped answering: setup-e2e run 45765310482).
        telegram-backup installs the release's prebuilt Go tools when setup.sh fetched them, else it compiles them
        (about 3 GB of memory), and the log says which. Not fatal: a module whose image is missing says so when it is
        switched on."""
        profiles, services = app_build_targets(self.root)
        flags = [w for p in profiles for w in ("--profile", p)]
        missing = []
        for service in services:
            if service == "telegram-backup":
                arch = telegram_tools_arch(self.root)
                self._log(f"telegram-backup: the release's prebuilt Go tools for linux/{arch}" if arch else
                          "telegram-backup: no prebuilt Go tools here: compiling them (about 3 GB of memory)")
            rc, _ = self.command([self.stack, *flags, "build", service], f"building {service}", check=False)
            if rc != 0:
                missing.append(service)
        if missing:
            self._log(f"not built here: {', '.join(missing)}: switching their modules on from the apps will say so")

    def _fetch_locked(self, lock) -> None:
        """The release's own images by digest; one that will not pull is built, and the install log says
        so on a line of its own (the page shows that log's tail when the step fails)."""
        started = self.clock()
        self._log(f"images: pulling the release's images from {lock.prefix} by digest (images.lock)")
        def log(text: str) -> None:
            self._log(text)
            if "FALLBACK" in text:
                print(f"setup: {text}", flush=True)      # the journal too: a server that built is slower
                self.setup.set_notice(NOTICE_FALLBACK)  # and the page, before the build starts
        try:
            built = images_lock.fetch(lock, self.root, self.stack, self.run, log, clock=self.clock)
        except RuntimeError as e:
            raise BootError(f"getting the images failed: {e}") from None
        self._log(f"images: {'pulled every image' if not built else 'built ' + ', '.join(built) + ', pulled the rest'}"
                  f" after {int(self.clock() - started)} s")

    def choose_models(self, answers: dict[str, str]) -> dict[str, str]:
        """The models the API key can use (ai_models.choose), as settings for the installer, so the
        assistant is configured with a model it may call and a fallback. An owner's BOT_MODEL wins.
        A key that can use none is remembered: the assistant step fails with it."""
        self.no_model = ""
        provider = answers.get("AI_PROVIDER", "")
        check = KEY_CHECKS.get(provider)
        if check is None or answers.get("BOT_MODEL") or not answers.get(check[0]):
            return {}
        listing: list[int] = []
        def http(method, url, headers, body):
            status, data = self.model_http(method, url, headers, body)
            if method == "GET":
                listing.append(status)
            return status, data
        try:
            chosen = installer.ai_models.choose(provider, answers[check[0]], installer.MODEL_PREFERENCES,
                                                http, self._log)
        except installer.ai_models.NoModel as e:
            self.no_model = str(e)
            return {}
        if listing[:1] in ([401], [403]):
            # the provider already refused the key: say so now, not after the images are built
            self._log(f"the {check[1]} model listing: HTTP {listing[0]}")
            self.no_model = key_refused(check[1])
        return chosen or {}

    def database(self) -> None:
        self.wait_service("memgraph", True)

    def assistant(self) -> None:
        if (self.given or {}).get("AI_PROVIDER") == "claude-subscription":
            self.claude.check_allowed()
        self.wait_service("openclaw-gateway", True)
        self.check_key()
        provider = {"claude-subscription": "claude", "chatgpt-subscription": "chatgpt"}.get(
            (self.given or {}).get("AI_PROVIDER", ""))
        def in_assistant(argv, *, input=None):
            return self.run([self.stack, "exec", "-T", "openclaw-gateway"] + list(argv), input=input)
        if provider == "claude":
            # redeemed already (the page's early code, or the action shown since the answers), or waited for here
            token = self.claude.wait(self.sleep)
            signin_mod.store_in_openclaw("claude", token, in_assistant)
            self.claude.finish()
            self._log_to("signin", "Claude sign-in: stored in the assistant")
        elif provider:
            self.signin(provider, self.setup, in_assistant, self.post, self.sleep, self.clock)

    def check_key(self) -> None:
        """The provider must accept the API key the assistant uses. Refused (401/403), or accepted but
        allowed none of the assistant's models (choose_models at the install): the step fails.
        No answer, or any other answer, after a few tries: setup goes on (a provider outage is not the
        key's fault) and the log says so."""
        known = {**_read_env(os.path.join(self.root, "config", "instance.env")),
                 **_read_env(os.path.join(self.root, "secrets.env")), **(self.given or {})}
        check = KEY_CHECKS.get(known.get("AI_PROVIDER", ""))
        self.key_unchecked = ""
        if check is None:
            return
        env, name, url, headers = check
        key = known.get(env, "")
        if not key:
            raise BootError(f"no {name} API key in the answers")
        status = 0
        for attempt in range(KEY_TRIES):
            status = self.key_check(url, headers(key))
            self._log(f"checking the {name} API key: {f'HTTP {status}' if status else 'no answer'}")
            if 200 <= status < 300:
                if self.no_model:
                    self._log(self.no_model)
                    raise KeyRefused(self.no_model)
                return
            if status in (401, 403):
                raise KeyRefused(key_refused(name))
            if attempt + 1 < KEY_TRIES:
                self.sleep(KEY_RETRY)
        self._log(f"could not check the {name} API key ({f'HTTP {status}' if status else 'no answer'}); going on")
        self.key_unchecked = name             # the done screens say so (result["key_unchecked"])

    def _admin(self, sub: str, *args: str) -> tuple[int, dict]:
        rc, out = self.run([self.stack, "exec", "-T", "suslik-gateway", "suslik-admin", sub, *args])
        try:
            return rc, json.loads((out or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            return rc, {}

    def _gateway_link(self) -> str:
        """What the Suslik gateway says of its OpenClaw connection (its /healthz `openclaw`): "ready",
        "connecting", "pairing required: run \"openclaw devices approve <id>\" ...", "connect failed: ..."."""
        rc, out = self.run([self.stack, "exec", "-T", "suslik-gateway", "wget", "-qO-", "http://127.0.0.1:8000/healthz"])
        try:
            return str(json.loads((out or "").strip().splitlines()[-1]).get("openclaw", "")) if rc == 0 else ""
        except (ValueError, IndexError, AttributeError):
            return ""

    def pair_gateway(self) -> None:
        """Approve the Suslik gateway's device in OpenClaw, then wait until it is connected.

        The gateway is an OpenClaw operator device; its first connect makes a pairing request that, on a
        server set up by hand, the owner approves with `openclaw devices approve`. Nobody is there to do that
        here, and until it is done every chat message waits in the outbox and the bot never answers. Only the
        request the gateway itself reports is approved (OpenClaw gives a request id to the connecting device
        alone), and only while OpenClaw lists it as the pending request of the device named suslik-gateway."""
        approved: set[str] = set()

        def ok() -> bool:
            link = self._gateway_link()
            if link == "ready":
                return True
            m = re.search(r"openclaw devices approve ([0-9A-Za-z-]{8,64})", link)
            if m and m.group(1) not in approved:
                rid = m.group(1)
                rc, out = self.run([self.stack, "exec", "-T", "openclaw-gateway", "openclaw", "devices", "list", "--json"])
                try:
                    start = (out or "").index("{")
                    pending = json.loads(out[start:]).get("pending", []) if rc == 0 else []
                except (ValueError, AttributeError):
                    pending = []
                if any(p.get("requestId") == rid and p.get("displayName") == "suslik-gateway" for p in pending):
                    self.command([self.stack, "exec", "-T", "openclaw-gateway", "openclaw", "devices", "approve", rid],
                                 "approving the Suslik gateway in the assistant")
                    approved.add(rid)
            return False
        self.wait_for("the Suslik gateway's connection to the assistant", ok, HEALTH_WAIT)

    def late_keys(self) -> None:
        """The late round of the "More features" keys (SETUP_KEYS=yes: the page's "Connect your services", typed while
        the install ran): asked for with {"kind": "keys", "late": true} once the services are up, waited for at most
        LATE_KEYS_WAIT, never fatal. A key that is new or changed is saved as `./install secret` saves it (on stdin,
        never in argv), stack-init renders each service's key files again, and the stack is brought up again so the
        services that read them restart with them.
        CONNECT_IN_APP is passed on in the result, never saved."""
        if self.late_keys_done or (self.given or {}).get("SETUP_KEYS") != "yes":
            return
        self.setup.set_action({"kind": "keys", "late": True})
        box: list = [None]
        def got() -> bool:
            box[0] = self.setup.take_keys()
            return box[0] is not None
        try:
            self.wait_for("the late keys", got, LATE_KEYS_WAIT)
        except BootError:
            self._log("the late keys did not arrive; finishing without them")
            self.late_keys_missed = True                # the done screen lists what did not arrive
        finally:
            self.setup.set_action(None)
        self.late_keys_done = True
        late = {k: v for k, v in (box[0] or {}).items() if k in status_mod.FEATURE_KEYS and v}
        if late.get(CONNECT_IN_APP):
            self.connect_in_app = late[CONNECT_IN_APP]
        keys = self.keys if self.keys is not None else {}
        changed = {k: v for k, v in late.items()
                   if k not in status_mod.BACKUP_KEYS and k != CONNECT_IN_APP and keys.get(k) != v}
        self.secrets += [v for v in changed.values()]
        self._log("late keys: " + (", ".join(sorted(changed)) or "none new"))
        # the services to finish in the app, chosen while the install ran: the setting the Inbox items come from
        connect = self.set_connect_in_app(self.connect_in_app)
        self.meetings_image()
        if not changed and not connect:
            return
        install = os.path.join(self.root, "install")
        for k in sorted(changed):
            self.command([install, "secret", k, "--no-start"], f"saving {k}", input=changed[k] + "\n")
            keys[k] = changed[k]
        self.keys = keys
        # each service reads its keys from the files stack-init renders from secrets.env (its scoped key files)
        self.command([sys.executable, os.path.join(self.root, "scripts", "stack-init.py")], "preparing the new keys")
        self.command([self.stack, "up", "-d"], "restarting the services with the new keys")
        self.wait_service("suslik-gateway", True)
        self.pair_gateway()

    def meetings_image(self) -> None:
        """Fireflies chosen on the page: the meetings module's image, which a release does not pin, built here so the apps
        can switch meeting notes on (their switch pulls nothing and builds nothing: scripts/connector.py). A server that
        built every image has it already (_build_app_images). Not fatal: switching it on says so when it is missing."""
        if not self.locked or "fireflies" not in status_mod.connect_ids(self.connect_in_app):
            return
        rc, _ = self.command([self.stack, "--profile", "meetings", "build", "meeting-sync"],
                             "building meeting-sync (meeting notes, for Fireflies)", check=False)
        if rc != 0:
            self._log("meeting-sync was not built: switching meeting notes on from the apps will say so")

    def set_connect_in_app(self, value: str) -> bool:
        """SETUP_CONNECT_IN_APP in config/instance.env set to the services in `value` (their ids, comma-separated);
        True when that changed the file. The stack is brought up again by the caller."""
        ids = ",".join(status_mod.connect_ids(value))
        path = self.settings_path or os.path.join(self.root, "config", "instance.env")
        if not ids or not os.path.exists(path) or _read_env(path).get("SETUP_CONNECT_IN_APP", "") == ids:
            return False
        with open(path, encoding="utf-8") as f:
            lines = [l for l in f.read().splitlines() if not l.startswith("SETUP_CONNECT_IN_APP=")]
        st = os.stat(path)
        _write_private(path, "\n".join(lines + [f"SETUP_CONNECT_IN_APP={ids}"]) + "\n")
        os.chmod(path, st.st_mode & 0o777)
        if os.getuid() == 0:
            os.chown(path, st.st_uid, st.st_gid)
        return True

    def suslik(self) -> None:
        self.wait_service("suslik-gateway", True)
        self.pair_gateway()
        self.late_keys()
        self.wait_service("public-edge", False)
        self.wait_service("setup-status", False)
        if not self.external:
            self.wait_for("the HTTPS certificate", lambda: certificate_ready(self.server_name, self.connect),
                          HEALTH_WAIT)
        if self.owner is None:
            rc, owner = self._admin("setup-owner")
            if rc == 3:
                raise BootError("the owner already exists, but this setup run never saw the password")
            if rc != 0 or not all(owner.get(k) for k in ("username", "password", "totp_uri")):
                raise BootError("the Suslik server could not make the owner account")
            self.owner = {k: owner[k] for k in ("username", "password", "totp_uri")}
            self.secrets += [self.owner["password"], self.owner["totp_uri"]]
        # the setup page's code: it lasts until the first device pairs (a day at most), so the done screen never runs out
        rc, pair = self._admin("pair-code", "--setup")
        if rc != 0 or not pair.get("pair_code") or not isinstance(pair.get("pair_expires"), int):
            raise BootError("the Suslik server could not make a pairing code")
        have = {k for k, v in _read_env(os.path.join(self.root, "secrets.env")).items() if v}
        settings = _read_env(os.path.join(self.root, "config", "instance.env"))
        result = {
            "server_url": "https://" + self.server_name,
            "pair_code": pair["pair_code"], "pair_expires": pair["pair_expires"],
            "owner": self.owner, "graph": installer.graph_state(have, settings, installer.machine_facts()["ram_mb"]),
            "features_off": features_off(have),
            "backup": dict(self.backup or BACKUP_OFF),
        }
        links = self.connect_links(have)
        if links:
            result["connect_links"] = links
        if self.key_unchecked:
            result["key_unchecked"] = self.key_unchecked
        if self.connect_in_app:
            result["connect_in_app"] = self.connect_in_app
        if self.late_keys_missed:
            result["late_keys"] = "missed"
        key = self.backup_key_text(settings)
        if key:
            result["backup_key"] = key
        updates = self.auto_update(settings)
        if updates:
            result["auto_update"] = updates
        self.setup.finish(result)

    def connect_links(self, have: set[str]) -> dict[str, str]:
        """One-time links the page opens in a new tab to connect a service through this server (status
        result["connect_links"]). Google: with the owner's OAuth client in secrets.env, a link that starts Google's
        consent with this server's own callback (suslik/src/connect.js registerGoogleSetupLink), good once and for
        an hour. Its token travels only in the status, which only the setup code reads; the code itself is never
        in a URL. Never fails setup: without one, the Inbox item "Finish connecting Gmail" stays the way."""
        if not ({"GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"} <= have):
            return {}
        rc, link = self._admin("setup-link")
        token = str(link.get("token") or "") if isinstance(link, dict) else ""
        if rc != 0 or not SETUP_LINK_TOKEN.fullmatch(token):
            self._log("the one-time Google link could not be made; Gmail is connected in the app")
            return {}
        self.secrets.append(token)
        return {"google": f"https://{self.server_name}/api/v1/connect/google/from-setup?t={token}"}

    def auto_update(self, settings: dict[str, str]) -> str:
        """The nightly update timer (scripts/auto_update.py), when the answers asked for it (AUTO_UPDATE=on; the
        terminal setup asks, the page does not): 'on', or 'unavailable' when this server cannot have it (a git
        checkout) or it could not be installed. Never fails setup. '' when not asked for."""
        if settings.get("AUTO_UPDATE") != "on":
            return ""
        try:
            auto_update_mod.enable(self.root, settings.get("OWNER_TZ", ""), self.run, self.systemd_dir)
        except (auto_update_mod.NotHere, RuntimeError, OSError) as e:
            self._log(f"automatic updates: not turned on: {e}")
            return "unavailable"
        self._log("automatic updates: on")
        return "on"

    # -- backups ------------------------------------------------------------------------------

    def backup_key_text(self, settings: dict[str, str]) -> str:
        """With backups on: the backup key as the apps show it (scripts/backup_key.py saved_text in its groups of 8),
        for the done screen to show once. A secret like the owner's password: redacted from every log. '' when
        backups are off or the key cannot be shown (the apps' Backups page then shows it)."""
        if self.backup_dest is None:
            return ""
        try:
            path = backup_key_mod.password_file(settings)
            if not path:
                return ""
            text = backup_key_mod.saved_text(backup_key_mod.read(path)[0])
        except (OSError, backup_key_mod.NotText) as e:
            self._log(f"backups: the backup key is not shown on the done screen ({type(e).__name__})")
            return ""
        grouped = " ".join(backup_key_mod.groups(text))
        self.secrets += [text, grouped]
        return grouped

    def _note_backup(self, **note) -> None:
        self.backup = {"where": None, "first": None, "message": None, "media": (self.backup or {}).get("media") or MEDIA_LOCAL,
                       **note}
        self.setup.note_backup(self.backup)

    def backup_key(self) -> None:
        """The server's own ed25519 key for a Storage Box, made once; its public half goes in the status. Never fatal."""
        key = os.path.join(self.backup_key_dir, "id_ed25519")
        try:
            if not os.path.exists(key):
                os.makedirs(self.backup_key_dir, mode=0o700, exist_ok=True)
                self.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "suslik-backup", "-f", key])
            with open(key + ".pub", encoding="utf-8") as f:
                self.setup.publish_backup_key(f.read().strip())
        except (OSError, ValueError) as e:
            self._log_to("certificate", f"backups: no key for a Storage Box ({type(e).__name__})")

    def _check_box(self, box):
        """check_box, tried again for a few minutes: a box just made may not take the key at once."""
        work = os.path.join(self.private, "box")
        os.makedirs(work, mode=0o700, exist_ok=True)
        deadline = self.clock() + BOX_WAIT
        while True:
            self.signin_tick()
            try:
                return backup_dest.check_box(box, self.run, work, os.path.join(self.backup_key_dir, "known_hosts"))
            except backup_dest.Problem as p:
                if p.code not in ("refused", "unreachable") or self.clock() >= deadline:
                    raise
                self._log(f"backups: the Storage Box is not ready yet ({p.code}); trying again")
                self.sleep(15)

    def backup_plan(self, given: dict[str, str]) -> None:
        """Where backups go, from the page's Backups keys or the answers file (BACKUP_S3_*, BACKUP=skip): checked from
        this server now, before the long install, by writing, reading back and deleting a test object
        (scripts/backup_dest.py). Never fatal: a place that fails the check, or none, leaves backups off, and the page
        and the done screen say so and where to set them up later (the apps' Settings ▸ Backups). Decided once: a
        retried install keeps it."""
        if self.backup is not None and self.backup.get("state") != "checking":
            return
        try:
            box = backup_dest.box_from_settings(given, os.path.join(self.backup_key_dir, "id_ed25519"))
        except backup_dest.Problem as p:
            self._log(f"backups: no Storage Box ({p.code})")
            self._note_backup(state="failed", message=f"{p} {BACKUP_LATER}")
            return
        if box is not None:
            self._note_backup(state="checking", where=box.host)
            try:
                box = self._check_box(box)
            except backup_dest.Problem as p:
                self._log(f"backups: {box.host} failed the check ({p.code}): {p}")
                self._note_backup(state="failed", where=box.host, message=f"{p} {BACKUP_LATER}")
                return
            self.backup_dest = box
            where = backup_dest.shown_name({"kind": "storagebox", "host": box.host})
            self._log(f"backups: {where} passed the check (write, read back, delete)")
            self._note_backup(state="on", where=where)
            return
        try:
            dest = backup_dest.from_settings(given)
        except backup_dest.Problem as p:
            self._log(f"backups: the place given is not usable ({p.code})")
            self._note_backup(state="failed", message=f"{p} {BACKUP_LATER}")
            return
        if dest is None:
            self._log("backups: none chosen" + (" (skipped)" if given.get(backup_dest.SKIP) == "skip" else ""))
            self._note_backup(**BACKUP_OFF)
            return
        self.secrets.append(dest.secret_key)
        self._note_backup(state="checking", where=dest.host)
        try:
            dest = backup_dest.check(dest, self.s3, resolve=self.resolve)
        except backup_dest.Problem as p:
            self._log(f"backups: {dest.host} failed the check ({p.code}): {p}")
            self._note_backup(state="failed", where=dest.host, message=f"{p} {BACKUP_LATER}")
            return
        self.backup_dest = dest
        where = backup_dest.shown_name({"kind": "s3", "provider": dest.provider, "host": dest.host, "bucket": dest.bucket})
        self._log(f"backups: {where} at {dest.host} passed the check (write, read back, delete)")
        self._note_backup(state="on", where=where)

    def _backup_image(self) -> None:
        lock = read_lock(self.root)
        settings = _read_env(os.path.join(self.root, "config", "instance.env"))
        if images_lock.applies(lock, settings):
            try:
                images_lock.fetch(lock, self.root, self.stack, self.run, self._log, services=("backup",), clock=self.clock)
            except RuntimeError as e:
                raise BootError(f"getting the backup's image failed: {e}") from None
        else:
            self.command([self.stack, "--profile", "jobs", "pull" if settings.get("IMAGE_SOURCE") == "pull" else "build",
                          "backup"], "getting the backup's image")

    def backups(self) -> None:
        """The first backup and its restore test, as the nightly job runs them (the scheduler's bot-backup, once).
        Its outcome goes on the done screen; a failure never stops setup (the apps show it and can retry)."""
        if self.backup_dest is None:
            return
        where = (self.backup or {}).get("where")
        if (self.backup or {}).get("first") == "ok":
            return
        self._note_backup(state="on", where=where, first="running")
        settings = _read_env(os.path.join(self.root, "config", "instance.env"))
        project = settings.get("COMPOSE_PROJECT_NAME") or "suslik"
        try:
            self._backup_image()
            self.command(["docker", "exec", f"{project}-scheduler-1", "python3", "scripts/backup.py", "init"],
                         "creating the backup's repository")
            self.command(["docker", "exec", f"{project}-scheduler-1", "python3", "stack/scheduler/scheduler.py",
                          "--once", "bot-backup"], "the first backup", check=False)
        except Exception as e:      # noqa: BLE001 - never fatal: setup goes on, the done screen says what happened
            text = redact(str(e).splitlines()[0] if str(e) else type(e).__name__, self.secrets)
            self._log(f"backups: the first backup could not run: {text}")
            self._note_backup(state="on", where=where, first="failed", message=f"{sentence_of(text)} {BACKUP_RETRY}")
            return
        st = {}
        try:
            with open(os.path.join(settings.get("DATA_DIR", ""), "home", ".local", "state", "suslik",
                                   "backup-status.json"), encoding="utf-8") as f:
                st = json.load(f)
        except (OSError, ValueError):
            pass
        if st.get("last_backup_result") == "ok" and st.get("last_restore_result") == "ok":
            self._note_backup(state="on", where=where, first="ok")
        elif st.get("last_backup_result") == "ok":
            self._note_backup(state="on", where=where, first="failed",
                              message="The first backup was made, but restoring it as a test did not work. " + BACKUP_RETRY)
        else:
            why = redact(str(st.get("last_backup_error") or "it did not finish"), self.secrets).splitlines()[0][:200]
            self._note_backup(state="on", where=where, first="failed",
                              message=f"The first backup failed: {why}. {BACKUP_RETRY}")

    # -- the run ----------------------------------------------------------------------------

    def _fail(self, step: str, error: Exception, asks_answers: bool = False) -> None:
        message = redact(str(error).splitlines()[0] if str(error) else type(error).__name__, self.secrets)
        try:
            with open(self._log_path(step), encoding="utf-8", errors="replace") as f:
                tail = f.read().splitlines()[-TAIL_LINES:]
        except FileNotFoundError:
            tail = []
        self.setup.fail(step, message, redact("\n".join(tail), self.secrets), asks_answers)
        try:
            self._keep_serving()
        except Exception as e:
            self._log(f"could not bring the setup status server back: {e}")

    def run_from(self, step: str) -> None:
        i = STEPS.index(step)
        while i < len(STEPS):
            name = STEPS[i]
            self.step = name
            self.setup.mark(name, "running")
            try:
                if self.boot_up and name in ("database", "assistant", "suslik"):
                    self._hand_back()
                getattr(self, name)()
            except Exception as e:      # any step failure becomes a message on the page
                # Answers the installer rejected, a provider the sign-in refuses outright, or an API key the
                # provider refuses, fail the same way on every retry: the retry discards them and asks the
                # page again, from the install (R17). The status says so, and the page asks for new ones.
                ask_again = self.answers_rejected or isinstance(e, (SigninRefused, KeyRefused))
                self._fail(name, e, ask_again)
                if name == "certificate" and self.cloud_server and not self.external:
                    self._switch_off()
                    return
                if not self._wait_for_retry():
                    return
                if ask_again:
                    # the page resends only its own keys (status.ANSWER_KEYS); keep the rest (R20)
                    self.kept = {k: v for k, v in (self.given or {}).items() if k not in status_mod.ANSWER_KEYS}
                    self.given, self.answers_rejected = None, False
                    i = STEPS.index("install")
                continue
            self.setup.mark(name, "done")
            i += 1

    def _switch_off(self) -> None:
        """A cloud server whose certificate step failed: the page cannot reach its status (no certificate), and
        is told by the provider that the server is off. The failure stays in the state directory and the journal."""
        print("setup: the secure address failed before the setup page could be told; switching this server off "
              "(the page shows it). Log: journalctl -u suslik-setup", flush=True)
        self._log("certificate failed on a cloud server: switching it off so the page can say so")
        self.run(["systemctl", "poweroff"])

    def _wait_for_retry(self) -> bool:
        deadline = self.clock() + RETRY_WAIT
        while self.clock() < deadline:
            self.signin_tick()
            if self.setup.take_retry():
                return True
            self.sleep(POLL)
        return False


def main(argv: list[str], run=real_run, connect=real_connect, sleep=time.sleep, clock=time.time, **kw) -> int:
    args = {}
    it = iter(argv)
    for a in it:
        if a in ("--state", "--code-file", "--public-name", "--report-address"):
            args[a] = next(it, "")
        else:
            print(f"setup_boot: unknown argument {a}", file=sys.stderr)
            return 2
    if "--state" not in args or "--code-file" not in args:
        print("usage: setup_boot.py --state DIR --code-file F [--public-name NAME] [--report-address https://NAME]",
              file=sys.stderr)
        return 2
    try:
        with open(args["--code-file"], encoding="utf-8") as f:
            code = f.read().strip()
    finally:
        _remove(args["--code-file"])
    state = args["--state"]
    os.makedirs(state, exist_ok=True)
    setup = SetupDir(state)
    if setup.consumed() or os.path.exists(os.path.join(state, "result.json")):
        print("setup already finished")
        return 0
    if not re.fullmatch(r"[A-Z2-7]{52}", code):
        print("setup_boot: the setup code is not 52 characters of A-Z and 2-7", file=sys.stderr)
        return 2
    if not os.path.exists(os.path.join(state, "code.sha256")):
        import hashlib
        setup._write_atomic("code.sha256", hashlib.sha256(code.encode()).hexdigest() + "\n")
    name = args.get("--public-name", "")
    if name and not re.fullmatch(r"(?=.{3,253}$)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+", name):
        print("setup_boot: --public-name is not a host name", file=sys.stderr)
        return 2
    address = args.get("--report-address", "")
    if address and not re.fullmatch(r"https://[a-z0-9.-]{3,253}", address):
        print("setup_boot: --report-address is not https://<name>", file=sys.stderr)
        return 2
    boot = Boot(setup, code, run, connect, sleep, clock, public_name=name, report_address=address, **kw)
    if kw.get("spawn") is None:
        boot.watch_signin()          # the real run: a thread redeems a sign-in code the moment it arrives
    boot.run_from("certificate")
    boot.watching = False
    return 1 if setup.has_failed_step() else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
