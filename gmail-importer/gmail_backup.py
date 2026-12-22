#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Gmail backup -> Obsidian vault, sorted by thread, attachments encrypted to S3 via the media proxy.

  Gmail/<account>/<YYYY>/<MM>/<Counterparty Full Name> - <Thread>.md   (one note per thread)

- Reuses the gateway OAuth tokens (gmail.modify scope; no re-consent) from secrets.env.
- Threads pulled via the Gmail API (excludes Spam & Trash). Messages chronological in each note.
- Smart thread name: "<the person you talk to>: <subject>" (Re:/Fwd: stripped). Year/month bucket =
  the thread's most recent message. Filename uses " - " (sync-safe); the H1 keeps the ":".
- Bodies: HTML->Markdown, quoted-reply history trimmed.
- Attachments + inline images -> mediacrypt:Gmail/<account>/<thread_id>/<hash>_<file> (encrypted),
  linked via the decrypting proxy with an HMAC token. Dedupe by content hash.
- Resumable: per-account checkpoint (processed thread-ids + historyId) on the volume.

STDLIB only (no pip deps), so it runs clean as a systemd --user service.
"""
import argparse
import base64
import hashlib
import hmac
import json
import os
import quopri
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRETS = os.path.join(ROOT, "secrets.env")
sys.path.insert(0, os.path.join(ROOT, "config"))
import instance_settings as settings  # noqa: E402  (docs/PACKAGING.md)

S3ENV = settings.get("MEDIA_S3_ENV")
RCLONE = settings.get("RCLONE_BIN", "rclone")
MEDIA_REMOTE = settings.get("MEDIA_REMOTE", "mediacrypt:")
VAULT_DEFAULT = settings.get("VAULT_HOST_DIR")
CKPT_DIR = os.path.join(settings.get("DATA_DIR"), "gmail")

# label -> (env-token-suffix, email address), from GMAIL_ACCOUNTS="label=address,..."
ACCOUNTS = {label: (label.upper(), addr) for label, addr in settings.get_map("GMAIL_ACCOUNTS").items()}
ME_NAMES = set(settings.get_list("OWNER_EMAIL_NAMES"))
IMG_EXT = {"jpg", "jpeg", "png", "gif", "webp", "avif"}  # inline-rendered (svg intentionally excluded)


def parse_env_file(path):
    env = {}
    if not os.path.exists(path):
        return env
    for line in open(path, encoding="utf-8"):
        line = line.rstrip("\n")
        if not line or line.lstrip().startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


SECRET_ENV = parse_env_file(SECRETS)
S3_ENV = parse_env_file(S3ENV)
PROXY_BASE = S3_ENV.get("MEDIA_PROXY_BASE", f"https://{settings.get('DOMAIN')}/secure/media").rstrip("/")
_secf = S3_ENV.get("MEDIA_HMAC_SECRET_FILE", "")
HMAC_SECRET = open(_secf, "rb").read().strip() if _secf and os.path.exists(_secf) else b""


# ---------- OAuth ----------
_tokcache = {}

def access_token(label):
    if label in _tokcache and _tokcache[label][1] > time.time() + 60:
        return _tokcache[label][0]
    suf, _ = ACCOUNTS[label]
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": SECRET_ENV["GOOGLE_REFRESH_TOKEN_" + suf],
        "client_id": SECRET_ENV["GOOGLE_OAUTH_CLIENT_ID"],
        "client_secret": SECRET_ENV["GOOGLE_OAUTH_CLIENT_SECRET"],
    }).encode()
    d = json.load(urllib.request.urlopen(
        urllib.request.Request("https://oauth2.googleapis.com/token", data=body), timeout=30))
    _tokcache[label] = (d["access_token"], time.time() + d.get("expires_in", 3000))
    return d["access_token"]


def api(label, path):
    """GET the Gmail API with one 401-refresh retry and 429/5xx backoff."""
    url = "https://gmail.googleapis.com/gmail/v1/users/me" + path
    for attempt in range(6):
        tok = access_token(label)
        try:
            req = urllib.request.Request(url, headers={"Authorization": "Bearer " + tok})
            return json.load(urllib.request.urlopen(req, timeout=60))
        except urllib.error.HTTPError as e:
            if e.code == 401:
                _tokcache.pop(label, None); continue
            if e.code in (403, 429, 500, 503):
                time.sleep(min(2 ** attempt, 30)); continue
            raise
    raise RuntimeError(f"gmail api failed: {path}")


# ---------- HTML -> Markdown (+ quote trim) ----------
class _Html2Md(HTMLParser):
    SKIP = {"style", "script", "head", "title", "meta"}
    BLOCK = {"p", "div", "br", "tr", "table", "ul", "ol", "h1", "h2", "h3", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []; self.skip = 0; self.quote = 0; self.href = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.SKIP:
            self.skip += 1
        # Gmail wraps quoted history in <blockquote ...> or <div class="gmail_quote">
        if tag == "blockquote" or (tag == "div" and "gmail_quote" in (a.get("class") or "")):
            self.quote += 1
        if self.skip or self.quote:
            return
        if tag == "a" and a.get("href"):
            self.href = a["href"]
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if (tag == "blockquote" or tag == "div") and self.quote:
            # only decrement for the div that opened a quote; cheap heuristic: any closing div/bq
            self.quote = max(0, self.quote - 1) if tag == "blockquote" else self.quote
        if tag == "a" and self.href and not (self.skip or self.quote):
            self.href = None

    def handle_data(self, data):
        if self.skip or self.quote:
            return
        if self.href:
            txt = data.strip()
            if txt:
                self.out.append(f"[{txt}]({self.href})")
        else:
            self.out.append(data)

    def text(self):
        t = "".join(self.out)
        t = re.sub(r"[ \t]+", " ", t)
        t = re.sub(r"\n[ \t]+", "\n", t)
        t = re.sub(r"\n{3,}", "\n\n", t)
        return t.strip()


def html_to_md(html):
    p = _Html2Md()
    try:
        p.feed(html)
    except Exception:
        pass
    return p.text()


# Quoted history in plain text, found by its layout (not by "wrote:" / "forwarded message" phrases,
# which differ in every language and client):
#   - the attribution ("On … <a@b> wrote:", "пн, 9 сент. … <a@b>:", "Le … a écrit :") is a line
#     ending in ':' that names an address, itself or with the line before it (clients wrap it):
#     everything from there on is the quoted message;
#   - '>'-prefixed lines are quotes, and a ':'-ended line right before them introduces them;
#   - a forwarded-message banner (a text framed by runs of dashes: "---- … ----") is NOT history: what
#     follows is what the owner chose to pass on, so the banner goes and the forwarded message (its
#     own From/Date/Subject block included) stays;
#   - a quoted header block is 3+ consecutive "Label: value" lines carrying a time (hh:mm) and an
#     address, or 4+ of them with a time (Outlook's From/Sent/To/Subject) — a signature's
#     Phone:/Email:/Web: lines carry no time and stay;
#   - a rule of underscores (Outlook's separator).
_BANNER_RE = re.compile(r"^-{2,}\s*[^-\s](?:.*[^-\s])?\s*-{2,}$")
_RULE_RE = re.compile(r"^_{8,}$")
_FIELD_RE = re.compile(r"^[^\W\d_][^:]{0,30}:\s+\S")
_ADDR_IN_RE = re.compile(r"[\w.+%-]+@[\w-]+\.[\w.-]+")
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}\b")


def _header_block_len(lines, i):
    """Length of the quoted header block starting at line i (0 if there is none)."""
    j = i
    while j < len(lines) and _FIELD_RE.match(lines[j].strip()):
        j += 1
    n, block = j - i, lines[i:j]
    if not any(_TIME_RE.search(ln) for ln in block):
        return 0
    return n if n >= 4 or (n >= 3 and any(_ADDR_IN_RE.search(ln) for ln in block)) else 0


def trim_quoted(text):
    """Cut plain-text quoted history: stop at a quote attribution, a quoted header block or a
    separator rule; drop '>' lines and forwarded-message banners (keeping what was forwarded)."""
    lines = text.split("\n"); keep = []
    skip_to = -1                                      # inside a forwarded message's own header block
    for i, ln in enumerate(lines):
        st = ln.strip()
        if i < skip_to:
            keep.append(ln)
            continue
        if _BANNER_RE.match(st):
            nxt = next((k for k in range(i + 1, len(lines)) if lines[k].strip()), len(lines))
            skip_to = nxt + _header_block_len(lines, nxt) if nxt < len(lines) else -1
            continue
        if _RULE_RE.match(st) or (st and _header_block_len(lines, i)):
            break
        if st.endswith(":") and len(st) < 200:
            if _ADDR_IN_RE.search(st):                # an attribution naming its author's address
                break
            prev = keep[-1].strip() if keep else ""
            if prev and _ADDR_IN_RE.search(prev) and not prev.endswith((".", "!", "?")):
                keep.pop()                            # the same attribution, wrapped onto two lines
                break
        if ln.lstrip().startswith(">"):
            continue
        if st.endswith(":"):                          # a line introducing a '>' quote
            nxt = next((x for x in lines[i + 1:] if x.strip()), "")
            if nxt.lstrip().startswith(">"):
                continue
        keep.append(ln)
    return "\n".join(keep).strip() or text.strip()


# ---------- message parsing ----------
def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)) if s else b""


def headers(msg):
    return {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}


def msg_dt(msg):
    try:
        return datetime.fromtimestamp(int(msg["internalDate"]) / 1000, timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def is_me(email, account_email):
    e = (email or "").lower()
    return e == account_email.lower() or e in {a[1].lower() for a in ACCOUNTS.values()}


def disp_name(value, contacts):
    name, addr = parseaddr(value or "")
    name = (name or "").strip().strip('"')
    if name and not name.lower().startswith(addr.lower()):
        return name
    # enrich via Google Contacts (email -> name), else local-part
    c = contacts.get("by_email", {}).get(addr.lower()) if contacts else None
    if c:
        return c
    return addr.split("@", 1)[0] if addr else (name or "Unknown")


def _decode_body(body, hdr):
    """base64url-decode the part, then undo quoted-printable (Gmail leaves QP encoded -> '=0A', '=3D')
    and decode the declared charset. Without this, QP bodies render as raw '=0A=0A' garbage."""
    raw = b64d(body.get("data", ""))
    cte = (hdr.get("content-transfer-encoding") or "").lower()
    # Gmail often omits the CTE header on QP parts, so also sniff the raw bytes for QP escapes.
    if "quoted-printable" in cte or b"=0A" in raw or b"=0D" in raw or b"=3D" in raw \
       or re.search(rb"=\r?\n", raw):
        try:
            raw = quopri.decodestring(raw)
        except Exception:
            pass
    cs = "utf-8"
    m = re.search(r'charset="?([\w.\-]+)"?', hdr.get("content-type", ""), re.I)
    if m:
        cs = m.group(1)
    try:
        return raw.decode(cs, "replace")
    except (LookupError, TypeError):
        return raw.decode("utf-8", "replace")


def body_and_parts(payload, label, msg_id):
    """Return (markdown_body, attachments[list of (filename, mime, attachmentId, cid)])."""
    plain = html = None
    atts = []

    def walk(p):
        nonlocal plain, html
        mt = p.get("mimeType", ""); fn = p.get("filename") or ""; body = p.get("body", {})
        hdr = {h["name"].lower(): h["value"] for h in p.get("headers", [])}
        cid = (hdr.get("content-id") or "").strip("<>")
        if fn and ("attachmentId" in body or body.get("size")):
            atts.append({"filename": fn, "mime": mt, "attachmentId": body.get("attachmentId"), "cid": cid})
        elif mt == "text/plain" and body.get("data") and plain is None:
            plain = _decode_body(body, hdr)
        elif mt == "text/html" and body.get("data") and html is None:
            html = _decode_body(body, hdr)
        for sp in p.get("parts", []) or []:
            walk(sp)

    walk(payload)
    if plain:
        md = trim_quoted(plain)
    elif html:
        md = trim_quoted(html_to_md(html))
    else:
        md = ""
    return md, atts


# ---------- attachments -> encrypted proxy links ----------
def token_for(key):
    mac = hmac.new(HMAC_SECRET, key.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


def proxy_link(key):
    key = unicodedata.normalize("NFC", key)
    return f"{PROXY_BASE}/m/{urllib.parse.quote(key)}?t={token_for(key)}"


SIG_EXT = {"asc", "p7s", "p7m", "sig", "pgp"}   # PGP / S-MIME signature attachments — never content

def skip_attachment(att):
    """Drop junk: signatures, calendar, and decorative inline images (logos/signatures/tracking pixels)."""
    fn = (att.get("filename") or "").strip()
    ext = fn.rsplit(".", 1)[-1].lower() if "." in fn else ""
    if ext in SIG_EXT or ext == "ics":
        return True
    if att.get("cid"):                              # inline (cid-referenced) image embedded in the HTML body
        return True
    base = (fn.rsplit(".", 1)[0] if "." in fn else fn).lower()
    if base == "" or \
       re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", base):
        return True                                 # unnamed / UUID-named inline junk
    return False


_uploaded = set()  # keys already pushed this run (dedupe)
_UPLOAD_TIMEOUT = int(os.environ.get("GMAIL_UPLOAD_TIMEOUT", "600"))  # was 120 — too short for large attachments

def _record_upload_failure(key, reason):
    """A failed/slow attachment upload must NOT abort the account run. Log it (stderr + a
    retryable failures file under CKPT_DIR) and move on; the message is still backed up with
    its proxy link, and the encrypted blob can be re-pushed later from this list."""
    print(f"  upload failed {key}: {reason}", file=sys.stderr, flush=True)
    try:
        path = os.path.join(CKPT_DIR, "upload-failures.jsonl")
        os.makedirs(CKPT_DIR, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"key": key, "reason": str(reason)[:200]}, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — logging the failure must itself never raise
        pass

def upload_attachment(label, thread_id, att, data, dry):
    h = hashlib.sha256(data).hexdigest()[:12]
    safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", att["filename"]).strip() or "file"
    key = f"Gmail/{label}/{thread_id}/{h}_{safe}"
    if not dry and key not in _uploaded:
        # Write to a temp file + `rclone copyto` (multipart + built-in retry/backoff) rather than
        # `rcat` (a single streaming PutObject with no real retry). Robust to transient S3 throttling
        # under upload bursts (the cause of one account's failures — confirmed: rcat handles 100MB fine,
        # but bursts hit S3 rate limits) AND to large attachments. tmpfile is always cleaned up.
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(prefix="gmail-att-", delete=False) as tf:
                tf.write(data)
                tmp = tf.name
            p = subprocess.run(
                [RCLONE, "copyto", tmp, MEDIA_REMOTE + key,
                 "--low-level-retries", "20", "--retries", "3", "--retries-sleep", "5s"],
                capture_output=True, timeout=_UPLOAD_TIMEOUT)
            if p.returncode != 0:
                _record_upload_failure(key, f"rc={p.returncode} {p.stderr[-200:]!r}")
            else:
                _uploaded.add(key)   # only mark done on success — failures stay retryable
        except subprocess.TimeoutExpired:
            _record_upload_failure(key, f"rclone copyto timeout >{_UPLOAD_TIMEOUT}s")
        except Exception as e:  # noqa: BLE001 — one bad attachment can't kill the account run
            _record_upload_failure(key, f"{type(e).__name__}: {e}")
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    return key, proxy_link(key)


# ---------- naming ----------
# A reply/forward prefix ("Re:", "Fwd:", "AW:", "Ответ:", "Re[2]:" …) is LEARNED from the mailbox, not
# listed: a short leading "token:" is a prefix once it has been seen, in enough threads, on a message
# that is a reply (In-Reply-To/References) or that turns a sibling message's subject into its own.
# Learned tokens are kept in subject-prefixes.json ({token: number of threads}).
_PREFIX_RE = re.compile(r"^\s*([^\W\d_]{1,6})\s*(?:\[\d+\])?\s*:\s*")
_PREFIX_MIN_THREADS = 3
_PREFIX_FILE = os.path.join(CKPT_DIR, "subject-prefixes.json")
try:
    _prefixes = json.load(open(_PREFIX_FILE, encoding="utf-8")) if os.path.exists(_PREFIX_FILE) else {}
except Exception:  # noqa: BLE001 — an unreadable file only means learning again
    _prefixes = {}


def _split_prefixes(s):
    """(["re", "fwd"], rest) — every leading short "token:" of the subject, lower-cased."""
    toks = []
    s = (s or "").strip()
    while True:
        m = _PREFIX_RE.match(s)
        if not m:
            return toks, s
        toks.append(m.group(1).lower())
        s = s[m.end():]


def learn_prefixes(messages):
    """Count, once per thread, the prefix tokens this thread proves to be reply/forward prefixes."""
    subs = [(headers(m).get("subject") or "").strip() for m in messages]
    seen = set()
    for m, sub in zip(messages, subs):
        toks, _rest = _split_prefixes(sub)
        if not toks:
            continue
        # a sibling's whole subject follows some of the tokens: exactly those are the prefixes
        for other in subs:
            if other and other != sub and sub.endswith(other):
                head, tail = _split_prefixes(sub[:len(sub) - len(other)])
                if not tail.strip():
                    seen.update(head)
        h = headers(m)
        if h.get("in-reply-to") or h.get("references"):
            seen.add(toks[0])                          # a reply: its first token is the reply mark
    for t in seen:
        _prefixes[t] = _prefixes.get(t, 0) + 1


def save_prefixes():
    try:
        os.makedirs(os.path.dirname(_PREFIX_FILE), exist_ok=True)
        tmp = _PREFIX_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_prefixes, f, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, _PREFIX_FILE)
    except OSError as e:
        print(f"  could not save subject prefixes: {e}", file=sys.stderr)


def clean_subject(s):
    """The subject without its leading learned reply/forward prefixes."""
    s = (s or "").strip()
    while True:
        m = _PREFIX_RE.match(s)
        if not m or _prefixes.get(m.group(1).lower(), 0) < _PREFIX_MIN_THREADS:
            break
        s = s[m.end():]
    s = re.sub(r"\s+", " ", s).strip()
    return s or "(no subject)"


def thread_subject(messages):
    """The thread's subject: its first message's, reply/forward prefixes stripped."""
    return clean_subject(headers(messages[0]).get("subject", "") if messages else "")


def slug(s, n=80):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:n].strip() or "untitled"


def counterparty(messages, account_email, contacts):
    """The person you talk to: most frequent non-me participant; name via header/contacts."""
    from collections import Counter
    names = Counter(); chosen = {}
    for m in messages:
        h = headers(m)
        for field in ("from", "to", "cc"):
            for part in (h.get(field) or "").split(","):
                nm, addr = parseaddr(part)
                if not addr or is_me(addr, account_email):
                    continue
                names[addr.lower()] += 1
                chosen[addr.lower()] = disp_name(part, contacts)
    if not names:
        return "(self)", 0
    top, cnt = names.most_common(1)[0]
    extra = len(names) - 1
    nm = chosen[top]
    return (nm + (f" +{extra}" if extra else "")), len(names)


def participant_emails(messages, account_email):
    """Ordered distinct non-me addresses across From/To/Cc — the people on the thread."""
    seen = []
    for m in messages:
        h = headers(m)
        for field in ("from", "to", "cc"):
            for part in (h.get(field) or "").split(","):
                addr = parseaddr(part)[1].lower()
                if addr and not is_me(addr, account_email) and addr not in seen:
                    seen.append(addr)
    return seen


def primary_email(messages, account_email):
    """The counterparty's address: most-frequent non-me participant (matches counterparty()'s name)."""
    from collections import Counter
    c = Counter()
    for m in messages:
        h = headers(m)
        for field in ("from", "to", "cc"):
            for part in (h.get(field) or "").split(","):
                addr = parseaddr(part)[1].lower()
                if addr and not is_me(addr, account_email):
                    c[addr] += 1
    return c.most_common(1)[0][0] if c else ""


def thread_emails(messages, account_email, kind):
    """(primary_email, [emails]) for a note's properties. Person -> the counterparty's address
    (its inbound sender, else the main To/Cc party for threads you only sent into); group -> all
    non-me participants. Mirrors thread_target's person/group routing."""
    senders = []
    for m in messages:
        addr = parseaddr(headers(m).get("from", ""))[1].lower()
        if addr and not is_me(addr, account_email) and addr not in senders:
            senders.append(addr)
    if kind == "person":
        primary = senders[0] if senders else primary_email(messages, account_email)
        return primary, ([primary] if primary else [])
    return "", participant_emails(messages, account_email)


# ---------- the filter: what may enter the archive ----------
# The owner's rule: "Gmail must be for real interactions with real people, or descriptions of my
# life." So the archive, and the graph built from it, keeps
#   - correspondence with real people, and every thread the owner took part in;
#   - mail that records the owner's life: bookings, trips, tickets, appointments, orders of real
#     things, official and personal-admin matters (housing, health, government, school);
# and drops everything else: marketing, newsletters, notifications, billing, receipts, statements,
# account and security alerts, social-network notifications, service updates, spam.
# One bias stays: a real person's message is worth more than a hundred junk ones, so whatever a human
# may have written personally is kept when in doubt.
#
# No word lists. Every decision comes from structure the mail already carries, or from cached LLM
# verdicts:
#   - headers: List-Unsubscribe / List-Id / Precedence / Auto-Submitted / an empty Return-Path;
#   - Gmail's own labels: CATEGORY_*, and SPAM / TRASH (such messages never enter);
#   - text/calendar parts and .ics attachments, read for their iCalendar METHOD;
#   - who wrote: the owner, an address the owner writes to (keep-senders.txt), a saved contact;
#   - for every other address, ONE LLM verdict per sender (SENDER_KINDS), asked in batches and cached
#     in sender-kinds.json, so each address costs one line of one request, ever;
#   - an "organisation" sender (a company, office or school address where people write but which
#     also sends bills and notices) cannot decide alone: each of its threads gets ONE verdict
#     (THREAD_KINDS: an interaction, a life record, billing or a notice), batched and cached in
#     thread-kinds.json.
# A sender or thread the LLM could not judge leaves its thread UNDECIDED: the sync does not
# checkpoint it and retries it next run, so a provider outage never silently drops or keeps.

SENDER_KINDS = ("person", "organisation", "automated", "bookings")
# 2: "bookings" covers every record of the owner's life, "automated" every bill, receipt, statement
# and alert. Verdicts cached under an older prompt are asked again (the old file is kept as a backup).
_KINDS_VERSION = 2
_KINDS_FILE = os.path.join(CKPT_DIR, "sender-kinds.json")

THREAD_KINDS = ("conversation", "life", "billing", "notice")
# a thread verdict -> (keep, the reason the drop log and the apps show)
THREAD_VERDICTS = {"conversation": (True, "conversation with an organisation"),
                   "life": (True, "life record"),
                   "billing": (False, "billing or receipt"),
                   "notice": (False, "notification or newsletter")}
_THREADS_FILE = os.path.join(CKPT_DIR, "thread-kinds.json")
_THREADS_VERSION = 1


def _load_verdicts(path, version):
    """{key: verdict} from a cache file written with this version; {} for a missing, unreadable or
    older one (an older prompt's verdicts are asked again)."""
    try:
        d = json.load(open(path, encoding="utf-8"))
    except Exception:  # noqa: BLE001 — a missing or unreadable cache only costs re-asking
        return {}
    if not isinstance(d, dict) or d.get("#version") != version:
        return {}
    return {k: v for k, v in d.items() if not k.startswith("#")}


def _save_verdicts(path, version, verdicts):
    """Write the cache atomically. A file from an older version is kept once, as <name>.v<N>.json."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            old = json.load(open(path, encoding="utf-8"))
            old_v = old.get("#version", 1) if isinstance(old, dict) else 1
            bak = f"{path[:-5]}.v{old_v}.json"
            if old_v != version and not os.path.exists(bak):
                os.replace(path, bak)
        except (OSError, ValueError):
            pass
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"#version": version, **verdicts}, f, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, path)
    except OSError as e:
        print(f"  could not save {os.path.basename(path)}: {e}", file=sys.stderr)


_kinds = _load_verdicts(_KINDS_FILE, _KINDS_VERSION)
_threads = _load_verdicts(_THREADS_FILE, _THREADS_VERSION)


def bulk_headers(m):
    """The message declares itself list/bulk/automatic mail (RFC 2369, RFC 2919, RFC 3834)."""
    h = headers(m)
    if "list-unsubscribe" in h or "list-id" in h:
        return True
    if h.get("precedence", "").strip().lower() in ("bulk", "list", "junk"):
        return True
    auto = h.get("auto-submitted", "").strip().lower()
    if auto and not auto.startswith("no"):
        return True
    return h.get("return-path", "").strip() == "<>"          # bounces / delivery reports


looks_automated = bulk_headers                                 # the old name, used by scripts


def _calendar_parts(payload):
    """Decoded iCalendar texts of the message ("" for a calendar part whose data is an attachment)."""
    out = []
    mt = (payload.get("mimeType") or "").lower()
    fn = (payload.get("filename") or "").lower()
    if mt in ("text/calendar", "application/ics") or fn.endswith(".ics"):
        out.append(b64d((payload.get("body") or {}).get("data", "")).decode("utf-8", "replace"))
    for p in payload.get("parts", []) or []:
        out += _calendar_parts(p)
    return out


def _has_calendar_part(payload):
    return bool(_calendar_parts(payload))


def calendar_method(m):
    """The iCalendar METHOD of the message's calendar part (REQUEST, REPLY, CANCEL, PUBLISH…), "" if
    the part carries no METHOD or its data is not inline, None if there is no calendar part."""
    parts = _calendar_parts(m.get("payload", {}))
    if not parts:
        return None
    for ics in parts:
        mm = re.search(r"(?im)^METHOD:\s*([A-Z-]+)", ics)
        if mm:
            return mm.group(1).upper()
    return ""


def is_calendar(m):
    """An invitation / RSVP / update: the message carries a calendar part."""
    return calendar_method(m) is not None


def is_personal_domain(addr):
    """Kept for callers: True when the sender is judged a person (the cached sender verdict)."""
    return sender_kind(addr) == "person"


def is_saved_or_correspondent(addr, contacts):
    a = (addr or "").lower()
    return a in KEEP_CONTACTS or a in (contacts or {}).get("by_email", {})


def sender_kind(addr, contacts=None):
    """person | organisation | automated | bookings | None (not judged yet)."""
    a = (addr or "").lower()
    if not a:
        return None
    if is_saved_or_correspondent(a, contacts):
        return "person"
    k = _kinds.get(a)
    return k if k in SENDER_KINDS else None


def _from_addr(m):
    return parseaddr(headers(m).get("from", ""))[1].lower()


def _senders(messages, account_email):
    out = []
    for m in messages:
        a = parseaddr(headers(m).get("from", ""))[1].lower()
        if a and not is_me(a, account_email) and a not in out:
            out.append(a)
    return out


def addresses_to_judge(messages, account_email, contacts):
    """The senders whose verdict classify_thread needs and does not have yet. Only senders: an
    address the owner merely wrote to is never judged from the owner's own subjects."""
    return [a for a in _senders(messages, account_email) if sender_kind(a, contacts) is None]


# opaque machine ids (reservation/tracking/relay/unsubscribe addresses) — never a person
_OPAQUE_RE = re.compile(r"[a-z0-9]{22,}$")


def is_opaque_id(lp):
    lp = (lp or "").lower()
    # a long generated token mixes letters and digits; a long run of letters is a name run together
    return ((bool(_OPAQUE_RE.fullmatch(lp)) and _hashlike(lp))
            or bool(re.match(r"\d{6,}-[a-z0-9]", lp))                       # booking-style numeric id
            or bool(re.fullmatch(r"[0-9a-f]{8}-[0-9a-f-]{4,}", lp))         # uuid
            or bool(re.match(r"[0-9a-f]{1,4}\.[0-9a-f]{1,4}\.[0-9a-f]{6,}", lp))  # mta hash a.b.hex
            or any(_hashlike(t) for t in re.split(r"[+=._-]", lp)[1:]))          # VERP / unsubscribe tag


def _hashlike(tok):
    """A generated token: long, and letters and digits interleave (k3x9q2m7p4z8w), unlike a name
    with a year (petrov1985)."""
    if len(tok) < 10 or not tok.isalnum():
        return False
    flips = sum(1 for a, b in zip(tok, tok[1:]) if a.isdigit() != b.isdigit())
    return flips >= 4


def _owner_recipients(messages, account_email):
    """Addresses the owner wrote to in this thread (To/Cc of the owner's own messages)."""
    out = set()
    for m in messages:
        h = headers(m)
        if is_me(parseaddr(h.get("from", ""))[1], account_email):
            for _nm, a in getaddresses([h.get("to") or "", h.get("cc") or ""]):
                if a and not is_me(a, account_email):
                    out.add(a.lower())
    return out


def _thread_id(messages):
    return next((m.get("threadId") for m in messages if m.get("threadId")), "")


def thread_kind(messages):
    """conversation | life | billing | notice | None (not judged yet) — the thread's own verdict."""
    k = _threads.get(_thread_id(messages))
    return k if k in THREAD_KINDS else None


NOT_JUDGED = "thread not judged yet"     # classify_thread's reason when only a thread verdict is missing
SPAM_LABELS = ("SPAM", "TRASH")


def without_spam_trash(thread):
    """The thread without the messages Gmail files as spam or trash (they never enter). An emptied
    thread keeps the count in "spam_or_trash", so decide() can say why it drops."""
    msgs = thread.get("messages", [])
    kept = [m for m in msgs if not set(m.get("labelIds", [])) & set(SPAM_LABELS)]
    if len(kept) == len(msgs):
        return thread
    return {**thread, "messages": kept, "spam_or_trash": len(msgs) - len(kept)}


def classify_thread(messages, account_email, contacts):
    """Returns (True keep / False drop / None undecided, reason). A drop needs a structural signal or
    a verdict: an "automated" one on every sender, or an organisation thread's own verdict. None
    means a sender (reason "unknown sender") or an organisation's thread (reason NOT_JUDGED) has no
    verdict yet: decide() asks the LLM, or keeps when none is configured."""
    if not messages:
        return False, "empty"
    if _thread_id(messages).lower() in KEEP_THREADS:
        return True, "kept by you"
    senders = _senders(messages, account_email)
    parts = participant_emails(messages, account_email)              # non-me from/to/cc addresses
    wrote_to = _owner_recipients(messages, account_email)
    cats = {l for m in messages for l in m.get("labelIds", []) if l.startswith("CATEGORY_")}
    kinds = {a: sender_kind(a, contacts) for a in set(parts) | set(senders) | wrote_to}
    # a calendar FILE the owner passed on (a forwarded ticket's .ics, no inline METHOD) is a record he
    # shared, not an invitation
    calendar = all(is_calendar(m) and not (calendar_method(m) == "" and is_me(_from_addr(m), account_email))
                   for m in messages)

    # Invites/RSVPs drop: thousands of threads of accept/decline churn, mostly recurring meetings.
    # The event itself is what matters, not each participant's RSVP. An RSVP (METHOD:REPLY) or an
    # invitation from a person is churn whatever else is true.
    if calendar and (any(calendar_method(m) == "REPLY" for m in messages)
                     or not any(kinds.get(a) == "bookings" for a in senders)):
        return False, "calendar"
    # --- a record of the owner's life (a booking, appointment, ticket, itinerary, an order, a
    #     reminder of the owner's own calendar event) is kept even though a machine sent it; its
    #     sender's marketing is not. ---
    if "CATEGORY_PROMOTIONS" not in cats and any(kinds.get(a) == "bookings" for a in senders):
        return True, "booking or life record"
    if all(bulk_headers(m) for m in messages):
        return False, "automated / bulk"
    # --- the owner wrote in this thread to someone who is not a machine: their correspondence ---
    #     (a reply to whoever wrote, or anyone not known to be a machine: a forward to a colleague)
    if any(a in senders or (kinds.get(a) != "automated" and not is_opaque_id(a.split("@", 1)[0]))
           for a in wrote_to):
        return True, "you participated" if senders else "you wrote"
    if senders and all(kinds[a] == "automated" for a in senders):
        return False, "automated sender"
    if not senders:                                  # only the owner wrote: a note, a request, a reply
        if parts and all(is_opaque_id(a.split("@", 1)[0]) or kinds[a] == "automated" for a in parts):
            return False, "written to an automated address"   # unsubscribe requests, no-reply replies
        return True, "you wrote"
    if any(a in KEEP_CONTACTS for a in parts):
        return True, "allowlisted contact"
    if any(a in (contacts or {}).get("by_email", {}) for a in parts):
        return True, "saved contact"
    if any(kinds[a] == "person" for a in senders):
        return True, "personal sender"
    # --- only organisation / unjudged senders reach here: drop Google's commercial/social buckets ---
    if cats & {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL"}:   # keep Forums/Updates — Gmail mis-files CVs/intros there
        return False, "promotions/social"
    if any(kinds[a] is None for a in senders):
        return None, "unknown sender"
    # --- an organisation writes: the sender cannot say whether this is an interaction, a record of
    #     the owner's life, a bill or a notice; the thread's own verdict does ---
    tk = thread_kind(messages)
    if tk is None:
        return None, NOT_JUDGED
    return THREAD_VERDICTS[tk]


# ---------- the LLM: sender verdicts (and the opt-in cold-outreach pass) ----------
# Provider: whichever the importer is configured for. GMAIL_LLM_PROVIDER=anthropic|openai (default:
# anthropic when ANTHROPIC_API_KEY is set, else openai when OPENAI_API_KEY is), GMAIL_LLM_MODEL,
# GMAIL_LLM_BASE_URL (any OpenAI-compatible endpoint) with GMAIL_LLM_API_KEY.
ANTHROPIC_KEY = SECRET_ENV.get("ANTHROPIC_API_KEY", "")


def _llm_config():
    if settings.get("GLOBAL_AI_MODE"):
        return {"provider": "gateway", "key": "", "model": settings.get("BOT_MODEL")}
    env = {**SECRET_ENV, **os.environ}
    prov = (env.get("GMAIL_LLM_PROVIDER") or ("anthropic" if env.get("ANTHROPIC_API_KEY") else
                                              "openai" if (env.get("OPENAI_API_KEY") or env.get("GMAIL_LLM_API_KEY"))
                                              else "")).strip().lower()
    if prov == "anthropic":
        return {"provider": prov, "key": env.get("ANTHROPIC_API_KEY", ""),
                "model": env.get("GMAIL_LLM_MODEL") or "claude-haiku-4-5-20251001"}
    if prov == "openai":
        return {"provider": prov, "key": env.get("GMAIL_LLM_API_KEY") or env.get("OPENAI_API_KEY", ""),
                "model": env.get("GMAIL_LLM_MODEL") or "gpt-5-mini",
                "base": (env.get("GMAIL_LLM_BASE_URL") or "https://api.openai.com/v1").rstrip("/")}
    return {"provider": "", "key": ""}


LLM_CFG = _llm_config()
LLM_MODEL = LLM_CFG.get("model", "")
LLM_AVAILABLE = (LLM_CFG["provider"] == "gateway" or bool(LLM_CFG["key"])) and os.environ.get("GMAIL_SENDER_LLM", "1") != "0"


def _llm(prompt, max_tokens=24, json_out=False):
    """One completion from the configured provider. Raises on any failure (callers fail safe)."""
    c = LLM_CFG
    if c["provider"] == "gateway":
        sys.path.insert(0, os.path.join(ROOT, "graphiti-feeder"))
        import ai_route
        state = os.path.join(settings.openclaw_home(ROOT), "state")
        return ai_route.complete(state, prompt, "", {"type": "object"} if json_out else None)["text"].strip()
    if c["provider"] == "anthropic":
        body = {"model": c["model"], "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]}
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(),
                                     headers={"x-api-key": c["key"], "anthropic-version": "2023-06-01",
                                              "content-type": "application/json"})
        return json.load(urllib.request.urlopen(req, timeout=120))["content"][0]["text"].strip()
    body = {"model": c["model"], "messages": [{"role": "user", "content": prompt}]}
    if json_out:
        body["response_format"] = {"type": "json_object"}
    req = urllib.request.Request(c["base"] + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Authorization": "Bearer " + c["key"], "Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=180))["choices"][0]["message"]["content"].strip()


_anthropic = _llm                                     # the old name

_PURPOSE = ("The archive is for real interactions with real people and for records of the owner's "
            "life; everything else is left out.\n")

_KINDS_PROMPT = (
    "You sort the senders of a personal email archive. " + _PURPOSE +
    "For each numbered sender you get the display name, the address, subjects of their mail, and "
    "facts from the headers. Answer one kind each:\n"
    "person - an individual human writing personally (friend, family, colleague, client, a named "
    "person at a company).\n"
    "organisation - an address that sends a MIX: a company, shop, school, office, landlord, clinic or "
    "authority where humans write to the owner (support replies, a recruiter, a club secretary, an "
    "accountant), or a system whose mail mixes records of the owner's life with bills or notices. "
    "Its threads are judged one by one.\n"
    "bookings - a SYSTEM (not a human) whose mail records the owner's own life: appointments, "
    "reservations, flight/train/bus tickets, itineraries, hotel stays, event tickets, orders and "
    "deliveries of real things the owner bought, contracts and documents the owner signed, "
    "registrations for events the owner attends, reminders of the owner's own calendar events, notes "
    "or summaries of the owner's own meetings, official and personal-admin records addressed to the "
    "owner (tax, health insurance, housing, school, government).\n"
    "automated - every other machine sender: bills, invoices, receipts, payment and subscription "
    "notices, bank, card and account statements, account and security alerts, notifications, "
    "service updates, newsletters, marketing, digests, social-network mail, cron/server output, "
    "bounces, mailing lists.\n"
    "A human's own address is a person even when their mail is calendar invitations or replies to "
    "them. When unsure between person and organisation, answer person; when unsure whether a "
    "machine or a human wrote it, or whether a system's mail records the owner's life, answer "
    "organisation.\n"
    'Reply with JSON only, e.g. {"1": "person", "2": "automated"}.\n\n')

_THREADS_PROMPT = (
    "You sort email threads for a personal archive. " + _PURPOSE +
    "Each numbered thread was sent by an organisation (a company, shop, school, office or "
    "authority). You get the sender, the subject, the number of messages and the start of the "
    "messages. Answer one kind each:\n"
    "conversation - a human wrote to the owner about something of the owner's (a question, an "
    "answer, a document, a job, a meeting, a support case).\n"
    "life - a record of the owner's life: a booking, appointment, ticket, trip, an order or delivery "
    "of a real thing, an official or personal-admin matter (housing, health, government, taxes, "
    "school, a contract), notes of the owner's own meeting.\n"
    "billing - a bill, invoice, receipt, payment confirmation or failure, subscription renewal, a "
    "bank, card or account statement.\n"
    "notice - anything else a machine sends or a company sends to many: notifications, account and "
    "security alerts, service updates, newsletters, marketing, announcements.\n"
    "When unsure whether a human wrote to the owner personally, answer conversation.\n"
    'Reply with JSON only, e.g. {"1": "conversation", "2": "billing"}.\n\n')


def _sender_profiles(threads, account_email, contacts, need):
    """addr -> {name, subjects, n, bulk, cats, owner_wrote_to} gathered from the given threads."""
    prof = {}
    for th in threads:
        msgs = th.get("messages", [])
        for m in msgs:
            h = headers(m)
            for field in ("from", "to", "cc"):
                for nm, addr in getaddresses([h.get(field) or ""]):
                    a = addr.lower()
                    if a not in need:
                        continue
                    p = prof.setdefault(a, {"name": "", "subjects": [], "n": 0, "bulk": 0, "cats": set(),
                                            "owner_wrote_to": False})
                    if nm and not p["name"]:
                        p["name"] = nm
                    if field == "from":
                        p["n"] += 1
                        p["bulk"] += bool(bulk_headers(m))
                        p["cats"] |= {l[9:].lower() for l in m.get("labelIds", []) if l.startswith("CATEGORY_")}
                    elif is_me(parseaddr(h.get("from", ""))[1], account_email):
                        p["owner_wrote_to"] = True
                    s = (h.get("subject") or "").strip()
                    if s and s not in p["subjects"] and len(p["subjects"]) < 4:
                        p["subjects"].append(s[:120])
    return prof


def _with_deadline(fn, seconds):
    """fn() but give up after `seconds` in total (a provider can keep the socket alive without ever
    answering). Raises TimeoutError."""
    ex = ThreadPoolExecutor(max_workers=1)
    try:
        return ex.submit(fn).result(timeout=seconds)    # concurrent.futures' TimeoutError is TimeoutError
    finally:
        ex.shutdown(wait=False)


def judge_senders(threads, account_email, contacts, batch=40, ask=None):
    """Fill the sender-kind cache for every address these threads need. Returns the number judged."""
    need = set()
    for th in threads:
        need |= set(addresses_to_judge(th.get("messages", []), account_email, contacts))
    if not need or not LLM_AVAILABLE:
        return 0
    return judge_addresses(_sender_profiles(threads, account_email, contacts, need), batch=batch, ask=ask,
                           need=need)


def judge_addresses(prof, batch=40, ask=None, need=None):
    """Ask the LLM for the kind of each address (prof: addr -> {name, subjects, n, bulk, cats,
    owner_wrote_to}, any of them optional), in batches, and cache the answers. Returns the number
    judged. A failed or off-schema batch judges nobody: its addresses stay without a verdict."""
    if not LLM_AVAILABLE and ask is None:
        return 0
    ask = ask or (lambda prompt: _with_deadline(lambda: _llm(prompt, max_tokens=4000, json_out=True), 300))
    addrs = sorted(need if need is not None else prof)
    got = 0
    for i in range(0, len(addrs), batch):
        chunk = addrs[i:i + batch]
        lines = []
        for n, a in enumerate(chunk, 1):
            p = prof.get(a) or {}
            facts = []
            if "n" in p:
                facts += [f"messages from them: {p['n']}", f"with list/bulk headers: {p.get('bulk', 0)}",
                          "gmail tabs: " + (",".join(sorted(p.get("cats") or ())) or "-")]
            if "owner_wrote_to" in p:
                facts.append(f"owner wrote to them: {p['owner_wrote_to']}")
            if "sent" in p:
                facts.append(f"messages the owner sent them: {p['sent']}")
            lines.append(f"{n}. {(p.get('name') or '')[:80]!r} <{a}> subjects: "
                         f"{' | '.join(p.get('subjects') or [])[:400]!r} [{', '.join(facts)}]")
        try:
            raw = ask(_KINDS_PROMPT + "\n".join(lines))
            mm = re.search(r"\{.*\}", raw or "", re.S)
            ans = json.loads(mm.group(0)) if mm else {}
        except Exception as e:  # noqa: BLE001 — provider refused/errored: these stay undecided
            print(f"  sender-kind LLM batch failed ({type(e).__name__}): {str(e)[:160]}", file=sys.stderr)
            continue
        for n, a in enumerate(chunk, 1):
            k = str(ans.get(str(n), "")).strip().lower()
            if k in SENDER_KINDS:
                _kinds[a] = k
                got += 1
    if got:
        save_kinds()
    return got


def threads_to_judge(threads, account_email, contacts):
    """The threads whose decision waits only for their own verdict (an organisation wrote)."""
    return [th for th in threads
            if classify_thread(th.get("messages", []), account_email, contacts) == (None, NOT_JUDGED)]


def judge_threads(threads, account_email, contacts, batch=25, ask=None):
    """Ask the LLM, in batches, for the kind of every thread that needs one (see threads_to_judge)
    and cache the answers by thread id. Returns the number judged. A failed or off-schema batch
    judges nobody: its threads stay undecided and are retried."""
    need = threads_to_judge(threads, account_email, contacts)
    if not need or (not LLM_AVAILABLE and ask is None):
        return 0
    ask = ask or (lambda prompt: _with_deadline(lambda: _llm(prompt, max_tokens=4000, json_out=True), 300))
    got = 0
    for i in range(0, len(need), batch):
        chunk = need[i:i + batch]
        lines = []
        for n, th in enumerate(chunk, 1):
            msgs = sorted(th.get("messages", []), key=msg_dt)
            h0 = headers(msgs[0])
            frm = next((headers(m).get("from", "") for m in msgs
                        if not is_me(parseaddr(headers(m).get("from", ""))[1], account_email)), h0.get("from", ""))
            start = " / ".join((m.get("snippet") or "")[:200] for m in msgs[:2])
            lines.append(f"{n}. from {frm[:100]!r} subject {(h0.get('subject') or '')[:150]!r} "
                         f"messages: {len(msgs)} start: {start[:400]!r}")
        try:
            raw = ask(_THREADS_PROMPT + "\n".join(lines))
            mm = re.search(r"\{.*\}", raw or "", re.S)
            ans = json.loads(mm.group(0)) if mm else {}
        except Exception as e:  # noqa: BLE001 — provider refused/errored: these stay undecided
            print(f"  thread-kind LLM batch failed ({type(e).__name__}): {str(e)[:160]}", file=sys.stderr)
            continue
        for n, th in enumerate(chunk, 1):
            k = str(ans.get(str(n), "")).strip().lower()
            tid = _thread_id(th.get("messages", []))
            if k in THREAD_KINDS and tid:
                _threads[tid] = k
                got += 1
    if got:
        save_thread_kinds()
    return got


def save_kinds():
    _save_verdicts(_KINDS_FILE, _KINDS_VERSION, _kinds)


def save_thread_kinds():
    _save_verdicts(_THREADS_FILE, _THREADS_VERSION, _threads)


# The opt-in cold-outreach pass (GMAIL_LLM_FILTER=1) on still-unknown senders. OFF by default: it
# repeatedly dropped REAL mail (personal short notes, founder business intros, colleague threads).
LLM_ON = bool(LLM_CFG["key"]) and os.environ.get("GMAIL_LLM_FILTER", "0") == "1"
_LLM_CACHE_FILE = os.path.join(CKPT_DIR, "llm-cache.json")   # persist verdicts across runs (no re-pay)
try:
    _llm_cache = json.load(open(_LLM_CACHE_FILE)) if os.path.exists(_LLM_CACHE_FILE) else {}
except Exception:
    _llm_cache = {}

_KEEP_FILE = os.path.join(CKPT_DIR, "keep-senders.txt")   # always-keep contacts, one address per line


# One-off threads the owner chose to keep whatever the filter says (a registration, a support ticket),
# one Gmail thread id per line. For a sender that is always worth keeping, keep-senders.txt (through
# keep-senders.manual.txt, which its rebuild keeps) is the place.
_KEEP_THREADS_FILE = os.path.join(CKPT_DIR, "keep-threads.txt")


def _load_keep(path=None):
    path = path or _KEEP_FILE
    s = set()
    if os.path.exists(path):
        for ln in open(path, encoding="utf-8"):
            ln = ln.split("#", 1)[0].strip().lower()
            if ln:
                s.add(ln)
    return s


KEEP_CONTACTS = _load_keep()   # addresses the owner writes to (build-keep-senders.py) + saved contacts
KEEP_THREADS = _load_keep(_KEEP_THREADS_FILE)
_LLM_PROMPT = (
    "You are the gate on a PERSONAL email archive. This message is from an unknown company/organization "
    "(not a saved contact, not someone the owner replied to).\n"
    "KEEP if a human wrote it specifically to this one person with real substance — a genuine first-contact "
    "business intro, partnership/deal inquiry, or an individual message that matters.\n"
    "DROP if it is machine or mass mail: sales pitch, recruiting, investor/PR blast, marketing, newsletter, "
    "promotion, app/service notification (comments, mentions, doc shares, 'X via <app>'), receipt, invoice, "
    "order/shipping/payment notice, social-network notification, event invite/registration sent to many, "
    "or any automated alert.\n"
    "Heuristic: would a person reread this years later as correspondence, or is it a transaction/notice? "
    "When genuinely unsure whether a HUMAN wrote it personally, KEEP.\n"
    "Reply EXACTLY: KEEP or DROP, a space, then a <=5-word reason.\n\n"
    "From: {frm}\nSubject: {subj}\nMessages in thread: {n}\nPreview: {prev}")


def llm_keep(thread):
    """Verdict on a borderline inbound thread. Cached per sender; fail-open (keep on error)."""
    msgs = sorted(thread.get("messages", []), key=msg_dt)
    h0 = headers(msgs[0]) if msgs else {}
    sender = parseaddr(h0.get("from", ""))[1].lower()
    if sender in _llm_cache:
        return _llm_cache[sender]
    prompt = _LLM_PROMPT.format(frm=h0.get("from", "")[:120], subj=(h0.get("subject", "") or "")[:200],
                                n=len(msgs), prev=" ".join(m.get("snippet", "") for m in msgs[:2])[:600])
    try:
        ans = _llm(prompt)
        keep = ans.upper().startswith("KEEP")
        res = (keep, "llm-keep" if keep else "llm-drop: " + ans[4:].strip(": ")[:48])
    except Exception as e:
        res = (True, "llm-error-keep")              # never lose mail to an API hiccup
        print(f"  llm error ({sender}): {e}", file=sys.stderr)
    _llm_cache[sender] = res
    return res


def decide(thread, account_email, contacts, judge=True):
    """(keep, reason) for one thread, or (None, reason) when a sender or an organisation's thread
    still has no verdict because the LLM failed: the caller must leave such a thread un-checkpointed
    so the next run retries it. With no LLM configured at all, what cannot be judged is kept (the
    keep-biased default)."""
    msgs = thread.get("messages", [])
    if not msgs and thread.get("spam_or_trash"):
        return False, "spam or trash"
    if LLM_AVAILABLE and addresses_to_judge(msgs, account_email, contacts):
        if judge:
            judge_senders([thread], account_email, contacts)
        if addresses_to_judge(msgs, account_email, contacts):   # the LLM failed: decide nothing now
            return None, "undecided (sender not judged yet)"
    keep, reason = classify_thread(msgs, account_email, contacts)
    if keep is None and reason == NOT_JUDGED and LLM_AVAILABLE:
        if judge:
            judge_threads([thread], account_email, contacts)
        keep, reason = classify_thread(msgs, account_email, contacts)
        if keep is None:                              # the LLM failed: decide nothing now
            return None, "undecided (thread not judged yet)"
    if keep is not None:
        return keep, reason
    if reason == NOT_JUDGED:                          # no LLM configured: keep the organisation's mail
        return True, "organisation sender"
    if LLM_ON:
        return llm_keep(thread)
    return True, reason                               # no verdict possible -> keep the unknown sender


# ---------- hybrid layout: 1:1 -> per-person note, group -> per-thread note ----------
def thread_target(messages, account_email, contacts, label):
    """Where a thread lands. 1:1 (one counterparty) -> the person's per-year note; multi-person ->
    its own thread note under Threads/<YYYY>/. Mirrors the chat vault (DM=per-person, group=per-chat)."""
    msgs = sorted(messages, key=msg_dt)
    last_dt = msg_dt(msgs[-1])
    subj = thread_subject(msgs)
    # Route by distinct non-me SENDERS (robust to your own aliases, unlike counting all recipients):
    # 1 sender -> consolidate under that person/sender (e.g. all GitHub notices -> one "GitHub" note);
    # 2+ senders -> a real multi-person thread -> its own group note.
    senders = {}
    for m in msgs:
        addr = parseaddr(headers(m).get("from", ""))[1]
        if addr and not is_me(addr, account_email):
            senders[addr.lower()] = disp_name(headers(m).get("from", ""), contacts)
    if len(senders) >= 2:
        return {"kind": "group", "path": f"Gmail/{label}/Threads/{last_dt:%Y}/{slug(subj)}.md",
                "title": subj, "subject": subj, "people": counterparty(msgs, account_email, contacts)[0],
                "email": "", "emails": participant_emails(msgs, account_email),
                "ts": int(last_dt.timestamp())}
    person = next(iter(senders.values())) if senders else counterparty(msgs, account_email, contacts)[0]
    pemail = next(iter(senders.keys())) if senders else primary_email(msgs, account_email)  # counterparty addr
    pslug = slug(person, 60)
    return {"kind": "person", "path": f"Gmail/{label}/{pslug}/{pslug} ({last_dt:%Y}).md",
            "title": person, "subject": subj, "people": person,
            "email": pemail, "emails": ([pemail] if pemail else []),
            "ts": int(last_dt.timestamp())}


def render_messages(label, account_email, thread, contacts, dry):
    """The chronological message blocks of one thread (uploads attachments unless dry)."""
    tid = thread["id"]
    out = []
    for m in sorted(thread.get("messages", []), key=msg_dt):   # oldest message first (chronological)
        h = headers(m)
        frm = disp_name(h.get("from", ""), contacts)
        when = msg_dt(m).strftime("%Y-%m-%d %H:%M")
        md, atts = body_and_parts(m.get("payload", {}), label, m["id"])
        att_lines = []
        for at in atts:
            if skip_attachment(at):                  # signatures / .ics / decorative inline images
                continue
            data = b""
            if at["attachmentId"] and not dry:
                try:
                    ad = api(label, f"/messages/{m['id']}/attachments/{at['attachmentId']}")
                    data = b64d(ad.get("data", ""))
                except Exception as e:
                    print(f"  attach fetch failed: {e}", file=sys.stderr)
            elif at["attachmentId"] and dry:
                data = b"dryrun"
            _, url = upload_attachment(label, tid, at, data, dry)
            ext = at["filename"].rsplit(".", 1)[-1].lower() if "." in at["filename"] else ""
            att_lines.append(f"![{at['filename']}]({url})" if ext in IMG_EXT else f"📎 [{at['filename']}]({url})")
        body = (md or "").strip()
        # drop empty / "Begin forwarded message:"-only stubs carrying no real content or attachment
        # a stub: empty, or a lone short banner line ending in ':' ("Begin forwarded message:" in any
        # language) whose forwarded content was cut as quoted history
        is_stub = (not body) or bool(re.fullmatch(r"[^\n]{1,60}:", body))
        if is_stub and not att_lines:
            continue
        out.append(f"**{when} · {frm}**  ")
        if body and not is_stub:
            out.append("\n" + body + "\n")
        if att_lines:
            out.append("\n".join(att_lines) + "\n")
    return "\n".join(out).strip()


def render_section(label, account_email, thread, contacts):
    """One thread -> a journal record (the unit assemble() concatenates). Uploads attachments."""
    tgt = thread_target(thread["messages"], account_email, contacts, label)
    return {"path": tgt["path"], "kind": tgt["kind"], "title": tgt["title"], "subject": tgt["subject"],
            "people": tgt["people"], "email": tgt.get("email", ""), "emails": tgt.get("emails", []),
            "account": account_email, "ts": tgt["ts"], "tid": thread["id"],
            "n": len(thread.get("messages", [])),
            "md": render_messages(label, account_email, thread, contacts, dry=False)}


def assemble(label, vault, jsonl_path):
    """Build the vault notes from the sections journal: per-person notes (threads as ## sections,
    newest first) and per-thread group notes. Idempotent (skip-if-same). Dedupes by thread id."""
    from collections import defaultdict
    groups = defaultdict(dict); meta = {}
    if not os.path.exists(jsonl_path):
        return 0
    for line in open(jsonl_path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        groups[r["path"]][r["tid"]] = r        # dedupe by thread id (last wins)
        meta[r["path"]] = r
    written = 0
    for path, recs in groups.items():
        m = meta[path]
        secs = sorted(recs.values(), key=lambda r: r["ts"])   # oldest thread first (chronological)
        if m["kind"] == "person":
            alias = m["title"].replace('"', "'")
            em = []                                  # the counterparty's address(es) across their threads
            for r in secs:
                for e in (([r["email"]] if r.get("email") else []) + (r.get("emails") or [])):
                    if e and e not in em:
                        em.append(e)
            fm = ["---", "tags: [gmail]", f"account: {m['account']}"]
            if em:
                fm.append(f"email: {em[0]}")
            if len(em) > 1:
                fm.append("emails: [" + ", ".join(em) + "]")
            fm.append("aliases: [" + ", ".join(f'"{x}"' for x in ([alias] + em)) + "]")
            fm.append("---")
            out = fm + ["", f"# {m['title']}", f"\n> Gmail · {label} · {len(secs)} conversations\n"]
            for r in secs:
                out.append(f"## {r['subject']}")
                out.append(f"_{datetime.fromtimestamp(r['ts'], timezone.utc):%Y-%m-%d} · {r['n']} msgs_\n")
                out.append(r["md"] + "\n")
        else:
            r = secs[0]
            ppl = r["people"].replace('"', "'")
            em = r.get("emails") or ([r["email"]] if r.get("email") else [])
            fm = ["---", "tags: [gmail, group]", f"account: {m['account']}", f"thread_id: {r['tid']}",
                  f'participants: "{ppl}"']
            if em:
                fm.append("participant_emails: [" + ", ".join(em) + "]")
            fm.append("---")
            out = fm + ["", f"# {m['title']}",
                        f"\n> Gmail · {label} · group · {r['people']} · {r['n']} messages\n", r["md"], ""]
        content = "\n".join(out).rstrip() + "\n"
        full = os.path.join(vault, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        try:
            if open(full, encoding="utf-8").read() == content:
                continue
        except FileNotFoundError:
            pass
        open(full, "w", encoding="utf-8").write(content); written += 1
    return written


# ---------- main ----------
def load_contacts():
    for p in (os.path.join(ROOT, "whatsapp-importer", "data", "google-contacts.json"),):
        if os.path.exists(p):
            try:
                return json.load(open(p, encoding="utf-8"))
            except Exception:
                pass
    return {}


def iter_thread_ids(label, query):
    """Thread ids matching the Gmail search `query`, never from Spam or Trash: whatever the query says
    (even in:anywhere or in:spam), the search excludes both and the API is told not to include them."""
    q = f"({query}) -in:spam -in:trash" if query.strip() else "-in:spam -in:trash"
    page = None
    while True:
        path = "/threads?maxResults=100&includeSpamTrash=false&q=" + urllib.parse.quote(q)
        if page:
            path += "&pageToken=" + page
        d = api(label, path)
        for t in d.get("threads", []):
            yield t["id"]
        page = d.get("nextPageToken")
        if not page:
            break


def drop_record(th, reason):
    """Metadata of a SKIPPED thread for the audit manifest (no body — just who/what/when/why)."""
    msgs = sorted(th.get("messages", []), key=msg_dt)
    h0 = headers(msgs[0]) if msgs else {}
    last = msg_dt(msgs[-1]) if msgs else msg_dt({})
    return {"tid": th.get("id", ""), "ts": int(last.timestamp()),
            "from": (h0.get("from", "") or "")[:140], "subject": (h0.get("subject", "") or "")[:180],
            "reason": reason}


def assemble_dropped(label, vault, jsonl_path):
    """Browsable manifest of everything the filter SKIPPED, so no drop is silent or unrecoverable.
    Surfaces dropped PERSONAL-PROVIDER senders first (the likeliest mistakes to review), then a full
    per-sender table. Nothing here was deleted from Gmail — it's the audit/recovery list."""
    from collections import Counter, defaultdict
    if not os.path.exists(jsonl_path):
        return 0
    rows = {}
    for line in open(jsonl_path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        rows[r["tid"]] = r
    by_sender = defaultdict(list)
    for r in rows.values():
        addr = parseaddr(r.get("from", ""))[1].lower() or "(unknown)"
        by_sender[addr].append(r)

    def fmt(addr, rs):
        rs.sort(key=lambda r: r.get("ts", 0), reverse=True)
        latest = datetime.fromtimestamp(rs[0].get("ts", 0), timezone.utc).strftime("%Y-%m-%d")
        reason = Counter(r.get("reason", "") for r in rs).most_common(1)[0][0]
        subj = (rs[0].get("subject", "") or "").replace("|", "\\|")[:64]
        return f"| {len(rs)} | {addr.replace('|', '')} | {latest} | {subj} | {reason} |"

    personal = sorted([(a, rs) for a, rs in by_sender.items() if is_personal_domain(a)],
                      key=lambda kv: len(kv[1]), reverse=True)
    everyone = sorted(by_sender.items(), key=lambda kv: len(kv[1]), reverse=True)
    out = ["---", "tags: [gmail, filtered]", f"account: {ACCOUNTS[label][1]}", "---", "",
           f"# Filtered out — {label}",
           f"\n> {len(rows)} threads skipped (machine / bulk / transactional) from {len(by_sender)} "
           f"senders. **Nothing was deleted from Gmail.** Search for any sender you expected to keep; tell "
           f"me and I'll allowlist + recover them.\n"]
    if personal:
        out += [f"\n## ⚠️ Personal-provider senders that were filtered ({len(personal)}) — review these",
                "| Count | Sender | Latest | Example subject | Why |", "|--:|---|---|---|---|"]
        out += [fmt(a, rs) for a, rs in personal]
    out += [f"\n## All filtered senders ({len(everyone)})",
            "| Count | Sender | Latest | Example subject | Why |", "|--:|---|---|---|---|"]
    out += [fmt(a, rs) for a, rs in everyone]
    path = f"Gmail/_filtered/{label} — filtered out.md"
    full = os.path.join(vault, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    content = "\n".join(out).rstrip() + "\n"
    try:
        if open(full, encoding="utf-8").read() == content:
            return len(rows)
    except FileNotFoundError:
        pass
    open(full, "w", encoding="utf-8").write(content)
    return len(rows)


def backup_enabled(label):
    """Both scheduled sync and backfill enter here before opening Gmail."""
    sys.path.insert(0, ROOT)
    from scripts.sources import sources_dir
    try:
        with (sources_dir() / "settings.json").open(encoding="utf-8") as f:
            disabled = json.load(f).get("sources", {}).get("gmail", {}).get("backupDisabled", [])
    except FileNotFoundError:
        return True
    if not isinstance(disabled, list):
        raise ValueError("Invalid Gmail backup selection")
    return label not in disabled


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", required=True, choices=list(ACCOUNTS))
    ap.add_argument("--vault", default=VAULT_DEFAULT)
    ap.add_argument("--limit", type=int, default=0, help="stop after N threads (0=all)")
    ap.add_argument("--dry-run", action="store_true", help="render to stdout, no writes/uploads")
    ap.add_argument("--classify", action="store_true", help="demo the keep/skip filter, no writes")
    ap.add_argument("--learn-prefixes", type=int, default=0, metavar="N",
                    help="learn reply/forward subject prefixes from N recent threads (headers only), then exit")
    ap.add_argument("--query", default="-in:spam -in:trash -category:promotions -category:social -category:forums -category:updates")
    a = ap.parse_args()
    label = a.account; account_email = ACCOUNTS[label][1]
    if not backup_enabled(label):
        print(f"Skipping {label}: backup disabled")
        return
    contacts = load_contacts()

    if a.learn_prefixes:   # bootstrap subject-prefixes.json before the first sync (cheap: headers only)
        meta = "?format=metadata&metadataHeaders=Subject&metadataHeaders=In-Reply-To&metadataHeaders=References"
        for n, tid in enumerate(iter_thread_ids(label, "-in:spam -in:trash")):
            if n >= a.learn_prefixes:
                break
            try:
                learn_prefixes(api(label, f"/threads/{tid}{meta}").get("messages", []))
            except Exception as e:  # noqa: BLE001
                print(f"  {tid}: {e}", file=sys.stderr)
        save_prefixes()
        print(f"learned: {sorted(t for t, c in _prefixes.items() if c >= _PREFIX_MIN_THREADS)}")
        return

    if a.classify:   # demo: show KEEP/SKIP + reason on the FULL mix (broad query, incl. what we skip)
        n = kept = skipped = 0
        print(f"{'DECIDE':6} {'REASON':46} {'CATEGORIES':22} FROM · SUBJECT")
        print("-" * 116)
        for tid in iter_thread_ids(label, "-in:spam -in:trash"):
            th = without_spam_trash(api(label, f"/threads/{tid}?format=full"))
            msgs = th.get("messages", [])
            keep, reason = decide(th, account_email, contacts)
            h0 = headers(msgs[0]) if msgs else {}
            cats = ",".join(sorted({l[9:] for m in msgs for l in m.get("labelIds", []) if l.startswith("CATEGORY_")})) or "-"
            nm, addr = parseaddr(h0.get("from", ""))
            print(f"{'KEEP' if keep else ('skip' if keep is False else '?'):6} {reason:46} {cats:22} {(nm or addr)[:24]} · {(h0.get('subject','') or '(no subj)')[:42]}")
            n += 1; kept += bool(keep); skipped += (keep is False)
            if a.limit and n >= a.limit:
                break
        print("-" * 116)
        print(f"[classify] {label}: {n} sampled → {kept} KEEP, {skipped} SKIP")
        return

    if a.dry_run:   # show where each thread lands (no attachment fetch, no writes)
        n = 0
        for tid in iter_thread_ids(label, a.query):
            th = without_spam_trash(api(label, f"/threads/{tid}?format=full"))
            keep, reason = decide(th, account_email, contacts)
            if not th.get("messages"):
                print(f"skip  [{reason:30}]")
                continue
            tgt = thread_target(th["messages"], account_email, contacts, label)
            print(f"{'KEEP' if keep else ('skip' if keep is False else '?'):5} [{reason:30}] {tgt['kind']:6} -> {tgt['path']}")
            n += 1
            if a.limit and n >= a.limit:
                break
        print(f"[dry-run] {n} threads")
        return

    os.makedirs(CKPT_DIR, exist_ok=True)
    ckpt_path = os.path.join(CKPT_DIR, f"{label}.json")
    sec_path = os.path.join(CKPT_DIR, f"sections.{label}.jsonl")   # resumable journal of rendered sections
    ck = json.load(open(ckpt_path)) if os.path.exists(ckpt_path) else {"done": []}
    done = set(ck.get("done", []))
    secf = open(sec_path, "a", encoding="utf-8")
    drop_path = os.path.join(CKPT_DIR, f"dropped.{label}.jsonl")   # audit manifest of skipped threads
    dropf = open(drop_path, "a", encoding="utf-8")
    # Union: the human-mail query + every thread you SENT in (any category), so a reply is never missed.
    seen = set(); tids = []
    for q in (a.query, "from:me -in:spam -in:trash"):
        for tid in iter_thread_ids(label, q):
            if tid not in seen:
                seen.add(tid); tids.append(tid)
    # Threads left undecided last time (a sender the LLM could not judge) are retried even when they
    # have aged out of a windowed --query.
    undecided_path = os.path.join(CKPT_DIR, f"undecided.{label}.json")
    try:
        retry = set(json.load(open(undecided_path)))
    except (OSError, ValueError):
        retry = set()
    for tid in sorted(retry - seen):
        seen.add(tid); tids.append(tid)
    still_undecided = set()
    print(f"  {label}: {len(tids)} candidate threads to scan", flush=True)
    n = kept = skipped = undecided = 0
    # Parallelize the per-thread FETCH (the dominant cost — a blocking Gmail API round-trip each). The
    # GET is read-only and api() is already used concurrently in build-keep-senders.py, so it's safe.
    # Processing (decide/render/checkpoint) stays SERIAL + ordered for checkpoint safety; ex.map yields
    # in submission order so the journal/checkpoint semantics are unchanged. A failed fetch leaves the
    # tid un-done so the next run retries it.
    pending = [t for t in tids if t not in done]
    workers = int(os.environ.get("GMAIL_FETCH_WORKERS", "10"))

    def _fetch(tid):
        try:
            return tid, without_spam_trash(api(label, f"/threads/{tid}?format=full"))
        except Exception as e:  # noqa: BLE001 — one bad fetch can't kill the run; retried next time
            print(f"  fetch failed {tid}: {e}", file=sys.stderr, flush=True)
            return tid, None

    stop = False
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for i in range(0, len(pending), 400):              # batch so memory + checkpoints stay bounded
            if stop:
                break
            fetched = [(tid, th) for tid, th in ex.map(_fetch, pending[i:i + 400]) if th is not None]
            # one batched LLM pass over every sender of this batch that has no verdict yet
            judge_senders([th for _, th in fetched], account_email, contacts)
            # then one batched pass over the organisations' threads that need their own verdict
            judge_threads([th for _, th in fetched], account_email, contacts)
            for _, th in fetched:                           # learn reply/forward prefixes first
                learn_prefixes(sorted(th.get("messages", []), key=msg_dt))
            for tid, th in fetched:                         # a fetch error left its tid un-done (retried)
                keep, reason = decide(th, account_email, contacts, judge=False)
                if keep is None:
                    undecided += 1                          # sender not judged (LLM down): retried next run
                    still_undecided.add(tid)
                    continue
                if keep:
                    secf.write(json.dumps(render_section(label, account_email, th, contacts), ensure_ascii=False) + "\n")
                    secf.flush(); kept += 1
                else:
                    dropf.write(json.dumps(drop_record(th, reason), ensure_ascii=False) + "\n")
                    dropf.flush(); skipped += 1             # not backed up, but LOGGED to the audit manifest
                done.add(tid); n += 1
                if n % 200 == 0:
                    ck["done"] = list(done); json.dump(ck, open(ckpt_path, "w"))
                    json.dump(_llm_cache, open(_LLM_CACHE_FILE, "w"))   # persist LLM verdicts (reused on re-run)
                    save_prefixes()
                    print(f"  {label}: {n} seen ({kept} kept, {skipped} skipped)", flush=True)
                if n % 4000 == 0:                          # periodic assemble so notes appear mid-run
                    print(f"  {label}: assembled {assemble(label, a.vault, sec_path)} notes, "
                          f"{assemble_dropped(label, a.vault, drop_path)} filtered", flush=True)
                if a.limit and n >= a.limit:
                    stop = True
                    break
    secf.flush(); secf.close(); dropf.flush(); dropf.close()
    ck["done"] = list(done); json.dump(ck, open(ckpt_path, "w"))
    save_prefixes()
    # what was decided leaves the list; what is still undecided, or was not reached, stays on it
    json.dump(sorted((retry | still_undecided) - done), open(undecided_path, "w"))
    wrote = assemble(label, a.vault, sec_path)
    dropped = assemble_dropped(label, a.vault, drop_path)
    print(f"{label}: DONE — {n} threads ({kept} kept, {skipped} skipped → {dropped} logged, {undecided} "
          f"undecided → retried next run) → {wrote} notes", flush=True)


if __name__ == "__main__":
    main()
