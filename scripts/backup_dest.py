# SPDX-License-Identifier: AGPL-3.0-only
"""Where backups go: an S3-compatible bucket, checked from this server before anything uses it.

Setup (scripts/setup_boot.py, the setup page's "Backups" step) and the apps' "Change where backups go"
(scripts/backup_page.py, the signed change `backup.destination`) both come here:

- `parse(...)`: the four values as given (endpoint host, bucket or empty, access key, secret key), checked for
  shape. Nothing here ever logs, returns or raises with the secret key in it.
- `check(dest)`: from this server, make the bucket when none was named (`suslik-backup-<10 random>`), see that
  no other backup lives in it, then write a test object, read it back, delete it and see it gone. Only then is a
  destination good; every refusal is a code and a plain sentence for the owner (`Problem`).
- `write_remote(...)`: the rclone remote `suslik-s3` in the backup's rclone.conf (mode 600; other remotes in the
  file are kept), and the non-secret `destination.json` beside it that the apps' "Where backups go" reads.
- `describe(settings)`: that row's {kind, provider, host, bucket}.

Stdlib only (it runs in the connector, the scheduler image and on the bare host during setup). S3 requests are
signed with AWS Signature Version 4, path-style (https://host/bucket/key), which Hetzner Object Storage,
DigitalOcean Spaces, Amazon S3 and the other S3 services accept."""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Mapping

REMOTE = "suslik-s3"                       # the rclone remote's name; BACKUP_REMOTE is REMOTE:<bucket>
DESTINATION_FILE = "destination.json"      # beside rclone.conf: what the apps show, nothing secret
CHECK_PREFIX = "suslik-check/"
REPO_MARK = "restic/config"                 # a restic repository's first object (scripts/backup.py: <bucket>/restic)
HOST_RE = re.compile(r"(?=.{3,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
BUCKET_RE = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
ACCESS_RE = re.compile(r"[A-Za-z0-9_.:/+=-]{4,256}")
SECRET_RE = re.compile(r"[A-Za-z0-9_.:/+=-]{8,512}")
TIMEOUT = 20
# The answers file and the setup page's keys carry these names (setup/src/backups.js, stack/setup/status.py).
KEYS = ("BACKUP_S3_ENDPOINT", "BACKUP_S3_BUCKET", "BACKUP_S3_ACCESS_KEY", "BACKUP_S3_SECRET_KEY")
# A Hetzner Storage Box the setup page made with the cloud token (sftp, the server's own key; no password ever reaches
# the server): BACKUP_KIND=storagebox with its host and user (setup/src/backups.js).
BOX_KEYS = ("BACKUP_KIND", "BACKUP_SFTP_HOST", "BACKUP_SFTP_USER")
BOX_REMOTE = "suslik-box"                   # BACKUP_REMOTE = suslik-box:suslik
BOX_MEDIA_REMOTE = "suslik-media-box"       # MEDIA_STORE_REMOTE = suslik-media-box:suslik/media
BOX_DIR = "suslik"
BOX_HOST_RE = re.compile(r"(u[0-9]{1,12})\.your-storagebox\.de")
BOX_USER_RE = re.compile(r"u[0-9]{1,12}(-sub[0-9]{1,4})?")
BOX_PORT = 23
SKIP = "BACKUP"                             # BACKUP=skip: the owner chose no backups

PROVIDERS = (                               # host pattern -> (provider, how the region is read from the host)
    (re.compile(r"([a-z]+[0-9]+)\.your-objectstorage\.com"), "hetzner"),
    (re.compile(r"([a-z]+[0-9]+)\.digitaloceanspaces\.com"), "digitalocean"),
    (re.compile(r"s3[.-]([a-z]{2}(?:-gov)?-[a-z]+-[0-9])\.amazonaws\.com"), "aws"),
    (re.compile(r"s3\.amazonaws\.com"), "aws"),
)
NAMES = {"hetzner": "Hetzner Object Storage", "digitalocean": "DigitalOcean Spaces", "aws": "Amazon S3"}


class Problem(Exception):
    """A destination that can't be used: `code` for the apps, the message is a sentence for the owner."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Dest:
    """A place for backups: host, bucket ("" until check() made one), the two keys and the signing region. A plain
    class, not a dataclass: setup_boot loads this file without registering it as a module."""

    def __init__(self, host: str, bucket: str, access_key: str, secret_key: str, region: str):
        self.host, self.bucket, self.access_key, self.secret_key, self.region = host, bucket, access_key, secret_key, region

    @property
    def provider(self) -> str:
        return provider_of(self.host)

    def __repr__(self) -> str:          # never the secret, in a traceback or a log line
        return f"Dest(host={self.host!r}, bucket={self.bucket!r}, access_key={self.access_key[:4]!r}…)"


def provider_of(host: str) -> str:
    for pattern, name in PROVIDERS:
        if pattern.fullmatch(host):
            return name
    return "other"


def region_of(host: str) -> str:
    """The signing region the host implies; us-east-1 where it says none (the S3 default, which most S3-compatible
    services accept). A wrong guess is corrected from the service's own answer (S3._region_hint)."""
    for pattern, _ in PROVIDERS:
        m = pattern.fullmatch(host)
        if m:
            return m.group(1) if m.groups() else "us-east-1"
    m = re.fullmatch(r"s3\.([a-z0-9-]+)\.backblazeb2\.com", host)
    if m:
        return m.group(1)
    if host.endswith(".r2.cloudflarestorage.com"):
        return "auto"
    return "us-east-1"


def clean_host(text: str) -> str:
    t = (text or "").strip().lower()
    if t.startswith("https://"):
        t = t[len("https://"):]
    return t[:-1] if t.endswith("/") else t


def parse(endpoint: str, bucket: str, access_key: str, secret_key: str) -> Dest:
    host = clean_host(endpoint)
    if not isinstance(endpoint, str) or (endpoint or "").strip().lower().startswith("http://") or not HOST_RE.fullmatch(host):
        raise Problem("bad_endpoint", "The address is a host name such as fsn1.your-objectstorage.com, "
                                      "or https:// and that name.")
    b = (bucket or "").strip()
    if b and (not BUCKET_RE.fullmatch(b) or ".." in b):
        raise Problem("bad_bucket", "A bucket name has 3 to 63 lower-case letters, digits, dots and dashes, "
                                    "and starts and ends with a letter or digit.")
    a, s = (access_key or "").strip(), (secret_key or "").strip()
    if not ACCESS_RE.fullmatch(a) or not SECRET_RE.fullmatch(s):
        raise Problem("bad_keys", "The access key and the secret key have only letters, digits and _ . : / + = -")
    return Dest(host, b, a, s, region_of(host))


def from_settings(values: Mapping[str, str]) -> Dest | None:
    """The destination in an answers file or the setup page's keys, None when none is given."""
    if not any(values.get(k) for k in KEYS):
        return None
    return parse(values.get("BACKUP_S3_ENDPOINT", ""), values.get("BACKUP_S3_BUCKET", ""),
                 values.get("BACKUP_S3_ACCESS_KEY", ""), values.get("BACKUP_S3_SECRET_KEY", ""))


def new_bucket_name() -> str:
    return "suslik-backup-" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(10))


# -- the S3 calls -------------------------------------------------------------------------------------------------

def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def signing_key(secret_key: str, day: str, region: str, service: str = "s3") -> bytes:
    return _sign(_sign(_sign(_sign(("AWS4" + secret_key).encode(), day), region), service), "aws4_request")


def _quote(path: str) -> str:
    return urllib.parse.quote(path, safe="/-_.~")


def sign_v4(method: str, host: str, path: str, region: str, access_key: str, secret_key: str, body: bytes,
            now: dt.datetime) -> dict[str, str]:
    """The headers of an AWS Signature Version 4 request (service s3, no query string)."""
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = amz_date[:8]
    payload = hashlib.sha256(body).hexdigest()
    headers = {"host": host, "x-amz-content-sha256": payload, "x-amz-date": amz_date}
    signed = ";".join(sorted(headers))
    canonical = "\n".join([method, _quote(path), "", *(f"{k}:{headers[k]}" for k in sorted(headers)), "", signed, payload])
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = signing_key(secret_key, day, region)
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    return {"x-amz-date": amz_date, "x-amz-content-sha256": payload,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed}, "
                             f"Signature={signature}"}


Transport = Callable[[str, str, dict, bytes], tuple[int, dict, bytes]]


def https_transport(method: str, url: str, headers: dict, body: bytes) -> tuple[int, dict, bytes]:
    """(status, headers, body); a redirect is an answer of its own, never followed (it would carry the signature to
    another host). Raises OSError when the host can't be reached."""
    class Keep(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    req = urllib.request.Request(url, data=body if method in ("PUT", "POST") else None, method=method, headers=headers)
    try:
        with urllib.request.build_opener(Keep).open(req, timeout=TIMEOUT) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(1 << 20)
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read(1 << 16) if e.fp else b""
    except urllib.error.URLError as e:
        raise OSError(str(e.reason)) from None


def public_only(host: str, resolve: Callable[[str], list[str]] | None = None) -> None:
    """Refuse a host that is, or resolves to, a private, loopback or link-local address: the check must not become a
    way to reach this server's own network."""
    try:
        addrs = (resolve or _resolve)(host)
    except socket.gaierror:
        # "[Errno -2] Name or service not known" said nothing to the owner (the terminal setup's end-to-end run)
        raise Problem("unreachable", f"Suslik could not find {host}: no server has that name. Check the "
                                     "endpoint for typos.") from None
    except OSError as e:
        raise Problem("unreachable", f"Suslik could not find {host}: {_reason(e)}.") from None
    if not addrs:
        raise Problem("unreachable", f"Suslik could not find {host}.")
    for a in addrs:
        ip = ipaddress.ip_address(a)
        if not ip.is_global:
            raise Problem("bad_endpoint", f"{host} is not on the public internet.")


def _resolve(host: str) -> list[str]:
    return sorted({ai[4][0] for ai in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})


def _reason(e: BaseException) -> str:
    text = str(e).strip() or type(e).__name__
    return text[:120]


def _xml(body: bytes, tag: str) -> str:
    m = re.search(rf"<{tag}>([^<]{{0,200}})</{tag}>".encode(), body or b"")
    return m.group(1).decode("utf-8", "replace") if m else ""


class S3:
    def __init__(self, dest: Dest, transport: Transport | None = None, clock: Callable[[], dt.datetime] | None = None):
        self.dest = dest
        self.transport = transport or https_transport
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))

    def call(self, method: str, key: str = "", body: bytes = b"") -> tuple[int, dict, bytes]:
        """One signed request to the bucket (key '' is the bucket itself). A wrong signing region is corrected once
        from the service's answer."""
        for attempt in range(2):
            path = "/" + self.dest.bucket + ("/" + key if key else "")
            headers = sign_v4(method, self.dest.host, path, self.dest.region, self.dest.access_key,
                              self.dest.secret_key, body, self.clock())
            try:
                status, hdrs, data = self.transport(method, f"https://{self.dest.host}{_quote(path)}", headers, body)
            except OSError as e:
                raise Problem("unreachable", f"Suslik could not reach {self.dest.host}: {_reason(e)}.") from None
            hint = self._region_hint(status, hdrs, data)
            if attempt == 0 and hint and hint != self.dest.region:
                self.dest.region = hint
                continue
            return status, hdrs, data
        return status, hdrs, data

    @staticmethod
    def _region_hint(status: int, hdrs: dict, data: bytes) -> str:
        if status not in (301, 400, 403):
            return ""
        code = _xml(data, "Code")
        hint = _xml(data, "Region") or (hdrs.get("x-amz-bucket-region", "") if status == 301 else "")
        if code in ("AuthorizationHeaderMalformed", "PermanentRedirect", "IllegalLocationConstraintException") or \
                (status == 301 and hint):
            return hint if re.fullmatch(r"[a-z0-9-]{2,30}", hint or "") else ""
        return ""


def _refusal(status: int, data: bytes, what: str) -> Problem:
    code = _xml(data, "Code")
    if code in ("InvalidAccessKeyId", "SignatureDoesNotMatch", "InvalidSecurity", "InvalidToken") or status == 401:
        return Problem("refused", f"The storage did not accept these keys ({code or status}). Copy the access key "
                                  "and the secret key again.")
    if status == 403 and not code:          # a HEAD's answer has no body to say which
        return Problem("refused", f"The storage refused to {what} with these keys. Check that you copied both keys, "
                                  "and that they may read and write this bucket.")
    if status == 403:
        return Problem("refused", f"The storage refused to {what} with these keys ({code}). "
                                  "Give keys with read and write access to this bucket.")
    if code == "NoSuchBucket" or status == 404:
        return Problem("no_bucket", "There is no such bucket with these keys. Check the bucket's name and its "
                                    "location.")
    return Problem("check_failed", f"The storage answered {status}{' ' + code if code else ''} when Suslik tried to "
                                   f"{what}.")


def _make_bucket(s3: S3, name: str) -> None:
    dest = s3.dest
    dest.bucket = name
    body = b""
    if dest.provider not in ("digitalocean",) and dest.region not in ("us-east-1", "auto"):
        body = ("<CreateBucketConfiguration xmlns=\"http://s3.amazonaws.com/doc/2006-03-01/\"><LocationConstraint>"
                f"{dest.region}</LocationConstraint></CreateBucketConfiguration>").encode()
    status, _, data = s3.call("PUT", body=body)
    if 200 <= status < 300:
        return
    code = _xml(data, "Code")
    if code in ("BucketAlreadyExists",):
        raise Problem("taken", "")
    if code == "BucketAlreadyOwnedByYou":
        return
    if code == "TooManyBuckets":
        raise Problem("no_bucket", "Your storage has as many buckets as it allows. Delete one, or give the name of a "
                                   "bucket you have.")
    if status == 403 and code not in ("InvalidAccessKeyId", "SignatureDoesNotMatch"):
        raise Problem("refused", "These keys may not make a bucket. Make one in your storage's console and give its "
                                 "name.")
    raise _refusal(status, data, "make a bucket")


def check(dest: Dest, transport: Transport | None = None, *, resolve=None, allow_repo: bool = False,
          clock=None, token: Callable[[], str] | None = None) -> Dest:
    """Make sure backups can go to `dest`: the bucket (made when none is named), no other backup in it (unless
    `allow_repo`: the destination in use now), and a test object written, read back, deleted and gone. Returns dest
    with its bucket and region as they turned out; raises Problem."""
    public_only(dest.host, resolve)
    s3 = S3(dest, transport, clock)
    if not dest.bucket:
        for _ in range(3):
            try:
                _make_bucket(s3, new_bucket_name())
                break
            except Problem as p:
                if p.code != "taken":
                    raise
        else:
            raise Problem("no_bucket", "Suslik could not find a free bucket name. Make a bucket yourself and give its "
                                       "name.")
    else:
        status, _, data = s3.call("HEAD")
        if not 200 <= status < 300:
            raise _refusal(status, data, "open the bucket")
    status, _, data = s3.call("HEAD", REPO_MARK)
    if 200 <= status < 300 and not allow_repo:
        raise Problem("other_backup", f"The bucket {dest.bucket} already holds a backup. Choose an empty bucket, or "
                                      "leave the name empty and Suslik makes a new one.")
    if status != 404 and not 200 <= status < 300:
        raise _refusal(status, data, "look into the bucket")
    name = CHECK_PREFIX + (token or (lambda: secrets.token_hex(8)))()
    payload = secrets.token_bytes(48)
    status, _, data = s3.call("PUT", name, payload)
    if not 200 <= status < 300:
        raise _refusal(status, data, "write a test file")
    status, _, data = s3.call("GET", name)
    if not 200 <= status < 300 or data != payload:
        s3.call("DELETE", name)
        raise _refusal(status, data, "read the test file back") if not 200 <= status < 300 else Problem(
            "check_failed", "The test file came back different from what Suslik wrote.")
    status, _, data = s3.call("DELETE", name)
    if not 200 <= status < 300:
        raise _refusal(status, data, "delete the test file")
    status, _, data = s3.call("HEAD", name)
    if status != 404:
        raise Problem("check_failed", "The test file was still there after Suslik deleted it.")
    return dest


# -- the rclone remote and what the apps show --------------------------------------------------------------------

def rclone_section(dest: Dest) -> str:
    provider = {"hetzner": "Other", "digitalocean": "DigitalOcean", "aws": "AWS"}.get(dest.provider, "Other")
    lines = [f"[{REMOTE}]", "type = s3", f"provider = {provider}", f"access_key_id = {dest.access_key}",
             f"secret_access_key = {dest.secret_key}", f"region = {dest.region}"]
    if dest.provider != "aws":
        lines.append(f"endpoint = https://{dest.host}")
    lines += ["acl = private", "no_check_bucket = true"]
    return "\n".join(lines) + "\n"


def _without_section(text: str, name: str) -> str:
    out, skip = [], False
    for line in text.splitlines(keepends=True):
        m = re.match(r"\s*\[([^\]]*)\]\s*$", line)
        if m:
            skip = m.group(1).strip() == name
        if not skip:
            out.append(line)
    kept = "".join(out).rstrip("\n")
    return kept + "\n\n" if kept else ""


def _write(path: str, text: str, mode: int, owner: tuple[int, int] | None) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix="." + os.path.basename(path) + ".")
    try:
        os.fchmod(fd, mode)
        if owner is not None:
            os.fchown(fd, *owner)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def config_dir(settings: Mapping[str, str]) -> str:
    return os.path.join(settings.get("DATA_DIR", ""), "backups", "config")


def write_remote(conf_dir: str, dest: Dest, now: int, owner: tuple[int, int] | None = None) -> str:
    """Write the remote into conf_dir/rclone.conf (other remotes kept) and destination.json; the BACKUP_REMOTE value."""
    os.makedirs(conf_dir, mode=0o700, exist_ok=True)
    if owner is not None and os.geteuid() != 0:
        owner = None                    # only root (the setup driver) hands the files to the installation's user
    if owner is not None:
        os.chown(conf_dir, *owner)
    conf = os.path.join(conf_dir, "rclone.conf")
    try:
        with open(conf, encoding="utf-8") as f:
            old = f.read()
    except FileNotFoundError:
        old = ""
    _write(conf, _without_section(old, REMOTE) + rclone_section(dest), 0o600, owner)
    shown = {"kind": "s3", "provider": dest.provider, "host": dest.host, "bucket": dest.bucket, "setAt": now}
    _write(os.path.join(conf_dir, DESTINATION_FILE), json.dumps(shown) + "\n", 0o600, owner)
    return f"{REMOTE}:{dest.bucket}"


MEDIA_REMOTE_NAME = "suslik-media-s3"     # the media store's S3 remote, in DATA_DIR/media/config/rclone.conf
MEDIA_PREFIX = "media"                      # inside the same bucket as the backup (restic/), never mixed with it


def media_place(dest: Dest) -> str:
    """MEDIA_STORE_REMOTE: where the encrypted media store lives in the bucket."""
    return f"{MEDIA_REMOTE_NAME}:{dest.bucket}/{MEDIA_PREFIX}"


def _crypt_remote(text: str) -> str | None:
    """The `remote =` of [mediacrypt] in a media rclone.conf, None when there is no such section."""
    inside = False
    for line in text.splitlines():
        m = re.match(r"\s*\[([^\]]*)\]\s*$", line)
        if m:
            inside = m.group(1).strip() == "mediacrypt"
            continue
        r = re.match(r"\s*remote\s*=\s*(.*?)\s*$", line)
        if inside and r:
            return r.group(1)
    return None if "[mediacrypt]" not in text else ""


def _store_used(store: str) -> bool:
    for _, _, files in os.walk(store):
        if files:
            return True
    return False


def write_media_remote(media_dir: str, dest, owner: tuple[int, int] | None = None) -> tuple[bool, str]:
    """Put the encrypted media store (Telegram, WhatsApp and Gmail attachments) in the bucket, beside the backup:
    the S3 remote in DATA_DIR/media/config/rclone.conf, and [mediacrypt] pointed at it when it exists. (True, words)
    when media now goes there or will once the store is made (stack-init.py reads MEDIA_STORE_REMOTE); (False, why)
    when a store already holds files elsewhere: moving them would break the links in notes, so it stays put."""
    conf_dir = os.path.join(media_dir, "config")
    conf = os.path.join(conf_dir, "rclone.conf")
    try:
        with open(conf, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        text = ""
    current = _crypt_remote(text)
    box = isinstance(dest, Box)
    place = box_media_place(dest) if box else media_place(dest)
    own_remotes = (MEDIA_REMOTE_NAME + ":", BOX_MEDIA_REMOTE + ":")
    if current not in (None, "", place):
        local = current.startswith("/")
        if (local and _store_used(current)) or (not local and not current.startswith(own_remotes)):
            return False, ("Photos and files from your chats stay where they are now "
                           + ("(this server's disk)" if local else "(a place set up by hand)")
                           + ": the store already holds files, and moving them would break the links in your notes.")
        if not local:
            return False, ("Photos and files from your chats stay in the bucket they are in now: moving them would break "
                           "the links in your notes.")
    os.makedirs(conf_dir, mode=0o700, exist_ok=True)
    if owner is not None and os.geteuid() != 0:
        owner = None
    if owner is not None:
        os.chown(conf_dir, *owner)
    name = BOX_MEDIA_REMOTE if box else MEDIA_REMOTE_NAME
    section = box_section(dest, name) if box else rclone_section(dest).replace(f"[{REMOTE}]", f"[{MEDIA_REMOTE_NAME}]", 1)
    body = _without_section(text, name)
    if current is not None:
        out, inside = [], False
        for line in body.splitlines(keepends=True):
            m = re.match(r"\s*\[([^\]]*)\]\s*$", line)
            if m:
                inside = m.group(1).strip() == "mediacrypt"
            elif inside and re.match(r"\s*remote\s*=", line):
                line = f"remote = {place}\n"
            out.append(line)
        body = "".join(out)
        body = body.rstrip("\n") + "\n\n" if body.strip() else ""
    _write(conf, body + section, 0o600, owner)
    return True, ("Photos and files from your chats are kept in the same Storage Box, encrypted." if box else
                  "Photos and files from your chats are kept in the same bucket, encrypted.")


class Box:
    """A Hetzner Storage Box reached over sftp (port 23) with the server's own ed25519 key (`key_file`)."""

    def __init__(self, host: str, user: str, key_file: str):
        self.host, self.user, self.key_file = host, user, key_file
        self.bucket = BOX_DIR             # the folder in the box: backups in suslik/restic, media in suslik/media

    def __repr__(self) -> str:
        return f"Box(host={self.host!r}, user={self.user!r})"


def box_from_settings(values: Mapping[str, str], key_file: str) -> Box | None:
    """The Storage Box in the page's keys, None when the page chose another place. Raises Problem when the page
    chose a Storage Box but could not make it (no host)."""
    if values.get("BACKUP_KIND") != "storagebox":
        return None
    host, user = values.get("BACKUP_SFTP_HOST", ""), values.get("BACKUP_SFTP_USER", "")
    if not host and not user:
        raise Problem("no_box", "The setup page could not make the Storage Box at Hetzner.")
    if not BOX_HOST_RE.fullmatch(host) or not BOX_USER_RE.fullmatch(user) or not user.startswith(BOX_HOST_RE.fullmatch(host).group(1)):
        raise Problem("bad_box", "The Storage Box's address is not one Hetzner gives.")
    return Box(host, user, key_file)


def sftp_argv(box: Box, known_hosts: str, batch: str) -> list[str]:
    return ["sftp", "-q", "-b", batch, "-P", str(BOX_PORT), "-i", box.key_file, "-o", "BatchMode=yes",
            "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", f"UserKnownHostsFile={known_hosts}",
            "-o", "ConnectTimeout=20", f"{box.user}@{box.host}"]


def check_box(box: Box, run: Callable, workdir: str, known_hosts: str, token: Callable[[], str] | None = None) -> Box:
    """From this server, over sftp with its own key: make the folder, write a test file, read it back, delete it, see it
    gone. `run(argv) -> (rc, output)`. Raises Problem."""
    name = (token or (lambda: secrets.token_hex(8)))()
    sent, got = os.path.join(workdir, "box-check.out"), os.path.join(workdir, "box-check.in")
    payload = secrets.token_bytes(48)
    with open(sent, "wb") as f:
        f.write(payload)
    batch = os.path.join(workdir, "box-check.batch")
    remote = f"{BOX_DIR}/.suslik-check-{name}"
    try:
        with open(batch, "w", encoding="utf-8") as f:
            f.write(f"-mkdir {BOX_DIR}\nput {sent} {remote}\nget {remote} {got}\nrm {remote}\n")
        rc, out = run(sftp_argv(box, known_hosts, batch))
        if rc != 0:
            text = " ".join((out or "").split())[-160:]
            if "Permission denied" in (out or ""):
                raise Problem("refused", f"The Storage Box did not accept this server's key yet ({text}).")
            raise Problem("unreachable", f"Suslik could not write to the Storage Box {box.host} ({text or f'exit {rc}'}).")
        try:
            with open(got, "rb") as f:
                back = f.read()
        except OSError:
            back = None
        if back != payload:
            raise Problem("check_failed", "The test file came back different from what Suslik wrote to the Storage Box.")
        with open(batch, "w", encoding="utf-8") as f:
            f.write(f"ls {remote}\n")
        rc, _ = run(sftp_argv(box, known_hosts, batch))
        if rc == 0:
            raise Problem("check_failed", "The test file was still in the Storage Box after Suslik deleted it.")
        return box
    finally:
        for p in (sent, got, batch):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass


def box_section(box: Box, name: str = BOX_REMOTE) -> str:
    """The rclone sftp remote, with the private key inline (key_pem): the same file works in every container whatever
    path it mounts the folder at."""
    with open(box.key_file, encoding="utf-8") as f:
        pem = f.read().strip().replace("\n", "\\n")
    return (f"[{name}]\ntype = sftp\nhost = {box.host}\nuser = {box.user}\nport = {BOX_PORT}\n"
            f"key_pem = {pem}\nshell_type = none\nmd5sum_command = none\nsha1sum_command = none\n")


def write_box_remote(conf_dir: str, box: Box, now: int, owner: tuple[int, int] | None = None) -> str:
    """As write_remote, for a Storage Box: BACKUP_REMOTE's value."""
    os.makedirs(conf_dir, mode=0o700, exist_ok=True)
    if owner is not None and os.geteuid() != 0:
        owner = None
    if owner is not None:
        os.chown(conf_dir, *owner)
    conf = os.path.join(conf_dir, "rclone.conf")
    try:
        with open(conf, encoding="utf-8") as f:
            old = f.read()
    except FileNotFoundError:
        old = ""
    _write(conf, _without_section(old, BOX_REMOTE) + box_section(box), 0o600, owner)
    _write(os.path.join(conf_dir, DESTINATION_FILE),
           json.dumps({"kind": "storagebox", "host": box.host, "setAt": now}) + "\n", 0o600, owner)
    return f"{BOX_REMOTE}:{BOX_DIR}"


def box_media_place(box: Box) -> str:
    return f"{BOX_MEDIA_REMOTE}:{BOX_DIR}/{MEDIA_PREFIX}"


def describe(settings: Mapping[str, str]) -> dict | None:
    """"Where backups go" for the apps: None when BACKUP_REMOTE is not set; {kind: disk} for a folder; s3 with what
    destination.json says when BACKUP_REMOTE is this remote's; a remote made by hand as its rclone section describes it
    (describe_hand_made)."""
    remote = settings.get("BACKUP_REMOTE", "")
    if not remote:
        return None
    if remote.startswith("/"):
        return {"kind": "disk"}
    if remote.startswith(BOX_REMOTE + ":"):
        try:
            with open(os.path.join(config_dir(settings), DESTINATION_FILE), encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = None
        if isinstance(d, dict) and d.get("kind") == "storagebox" and BOX_HOST_RE.fullmatch(str(d.get("host", ""))):
            return {"kind": "storagebox", "host": d["host"]}
        return {"kind": "remote"}
    if not remote.startswith(REMOTE + ":"):
        return describe_hand_made(remote, os.path.join(config_dir(settings), "rclone.conf"))
    if remote.startswith(REMOTE + ":"):
        try:
            with open(os.path.join(config_dir(settings), DESTINATION_FILE), encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = None
        bucket = remote[len(REMOTE) + 1:].split("/", 1)[0]
        if isinstance(d, dict) and d.get("bucket") == bucket and HOST_RE.fullmatch(str(d.get("host", ""))):
            return {"kind": "s3", "provider": provider_of(d["host"]), "host": d["host"], "bucket": bucket}
    return describe_hand_made(remote, os.path.join(config_dir(settings), "rclone.conf"))


# What a remote's own section may tell the apps: never a key, a password or a token.
SHOWN_FIELDS = ("type", "provider", "endpoint", "region", "host", "remote")
LABELS = {"dropbox": "Dropbox", "drive": "Google Drive", "onedrive": "OneDrive", "b2": "Backblaze B2", "box": "Box",
          "pcloud": "pCloud", "mega": "MEGA", "swift": "OpenStack Swift", "azureblob": "Azure Blob Storage",
          "gcs": "Google Cloud Storage", "webdav": "a WebDAV server", "local": "a folder on this server"}


def read_sections(path: str) -> dict[str, dict[str, str]]:
    """The remotes in an rclone.conf, each with only the fields in SHOWN_FIELDS."""
    out: dict[str, dict[str, str]] = {}
    name = None
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                m = re.match(r"\s*\[([^\]]+)\]\s*$", line)
                if m:
                    name = m.group(1).strip()
                    out[name] = {}
                    continue
                kv = re.match(r"\s*([a-z_]+)\s*=\s*(.*?)\s*$", line)
                if name and kv and kv.group(1) in SHOWN_FIELDS:
                    out[name][kv.group(1)] = kv.group(2)
    except OSError:
        return {}
    return out


def describe_hand_made(remote: str, conf: str, depth: int = 0) -> dict:
    """A remote made by hand (./install module login backup): what its section says, in the apps' shapes; {kind:
    remote} only when it cannot be described. An S3 remote with an endpoint and a bucket is an s3 place, an sftp one on
    a Storage Box is a storagebox; Dropbox, Drive and the others are a remote with a label."""
    name, _, path = remote.partition(":")
    sec = read_sections(conf).get(name)
    if not sec or depth > 2:
        return {"kind": "remote"}
    kind = sec.get("type", "")
    bucket = path.strip("/").split("/", 1)[0]
    if kind == "crypt" and sec.get("remote"):
        return describe_hand_made(sec["remote"], conf, depth + 1)
    if kind == "s3":
        host = clean_host(sec.get("endpoint", ""))
        if not host and sec.get("provider") == "AWS" and re.fullmatch(r"[a-z0-9-]{2,30}", sec.get("region", "")):
            host = f"s3.{sec['region']}.amazonaws.com"
        if HOST_RE.fullmatch(host) and BUCKET_RE.fullmatch(bucket):
            return {"kind": "s3", "provider": "aws" if sec.get("provider") == "AWS" else provider_of(host), "host": host,
                    "bucket": bucket}
        return {"kind": "remote", "label": "An S3 bucket"}
    if kind == "sftp":
        host = sec.get("host", "").lower()
        if BOX_HOST_RE.fullmatch(host):
            return {"kind": "storagebox", "host": host}
        return {"kind": "remote", "label": f"An SFTP server ({host})" if HOST_RE.fullmatch(host) else "An SFTP server"}
    if kind in LABELS:
        label = LABELS[kind]
        return {"kind": "remote", "label": label[0].upper() + label[1:]}
    return {"kind": "remote"}


def shown_name(d: Mapping) -> str:
    """The destination in words, for messages and the setup's done screen."""
    if d.get("kind") == "storagebox":
        return "a Hetzner Storage Box"      # its host is in the apps; in a sentence it breaks at its hyphen
    if d.get("kind") != "s3":
        return {"disk": "this server's own disk"}.get(d.get("kind"), "a place set up by hand")
    return f"{NAMES.get(d.get('provider'), d.get('host'))}, bucket {d.get('bucket')}"
