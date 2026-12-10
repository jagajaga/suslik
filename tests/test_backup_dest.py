# SPDX-License-Identifier: AGPL-3.0-only
"""Where backups go (scripts/backup_dest.py): the four values' shapes, the check from the server (bucket made or
found, no other backup in it, a test object written, read back, deleted and gone), the rclone remote and what the
apps show. Every host, bucket and key here is invented; S3 is an in-memory fake that checks each request's
signature with the secret it was given."""
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import stat
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import backup_dest as bd  # noqa: E402

ACCESS = "INVENTEDACCESS01"
SECRET = "invented/secret+0123456789abcdef"
PUBLIC = lambda host: ["203.0.113.7"]           # noqa: E731  (TEST-NET-3 is not global; patched below)
NOW = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.timezone.utc)


@pytest.fixture(autouse=True)
def public_testnet(monkeypatch):
    """The invented hosts resolve to a documentation address; treat that one as public, nothing else."""
    real = bd.ipaddress.ip_address

    class Addr:
        def __init__(self, a):
            self.ip = real(a)
            self.is_global = self.ip.is_global or a == "203.0.113.7"
    monkeypatch.setattr(bd.ipaddress, "ip_address", Addr)


class FakeS3:
    """Buckets of objects; refuses a request whose SigV4 signature is not the secret's. `region` is the one the service
    signs in; a request signed for another answers AuthorizationHeaderMalformed with the right one."""

    def __init__(self, secret=SECRET, region="fsn1", buckets=None, **quirks):
        self.secret, self.region = secret, region
        self.buckets = {} if buckets is None else buckets
        self.quirks = quirks
        self.log = []

    def __call__(self, method, url, headers, body):
        m = re.fullmatch(r"https://([^/]+)/([^/]+)(?:/(.*))?", url)
        host, bucket, key = m.group(1), m.group(2), m.group(3) or ""
        self.log.append((method, bucket, key))
        if self.quirks.get("down"):
            raise OSError("Connection refused")
        auth = headers["Authorization"]
        cred = re.search(r"Credential=([^/]+)/(\d{8})/([^/]+)/s3/aws4_request", auth)
        if cred.group(1) != ACCESS:
            return 403, {}, b"" if method == "HEAD" else b"<Error><Code>InvalidAccessKeyId</Code></Error>"
        if cred.group(3) != self.region:
            return 400, {}, f"<Error><Code>AuthorizationHeaderMalformed</Code><Region>{self.region}</Region></Error>".encode()
        when = dt.datetime.strptime(headers["x-amz-date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)
        signed = bd.sign_v4(method, host, "/" + bucket + ("/" + key if key else ""), cred.group(3), ACCESS,
                            self.secret, body, when)
        if not hmac.compare_digest(signed["Authorization"], auth) or headers["x-amz-content-sha256"] != hashlib.sha256(body).hexdigest():
            return 403, {}, b"" if method == "HEAD" else b"<Error><Code>SignatureDoesNotMatch</Code></Error>"
        if self.quirks.get("readonly") and method in ("PUT", "DELETE"):
            return 403, {}, b"<Error><Code>AccessDenied</Code></Error>"
        if not key:
            if method == "PUT":
                if bucket in self.quirks.get("taken", ()):
                    return 409, {}, b"<Error><Code>BucketAlreadyExists</Code></Error>"
                if self.quirks.get("no_create"):
                    return 403, {}, b"<Error><Code>AccessDenied</Code></Error>"
                self.buckets.setdefault(bucket, {})
                self.made_with = body
                return 200, {}, b""
            return (200, {}, b"") if bucket in self.buckets else (404, {}, b"")
        if bucket not in self.buckets:
            return 404, {}, b"" if method == "HEAD" else b"<Error><Code>NoSuchBucket</Code></Error>"
        objs = self.buckets[bucket]
        if method == "PUT":
            objs[key] = b"" if self.quirks.get("eats") else body
            return 200, {}, b""
        if method == "DELETE":
            if not self.quirks.get("sticky"):
                objs.pop(key, None)
            return 204, {}, b""
        if key not in objs:
            return 404, {}, b"" if method == "HEAD" else b"<Error><Code>NoSuchKey</Code></Error>"
        return 200, {}, b"" if method == "HEAD" else objs[key]


def dest(bucket="", host="fsn1.your-objectstorage.com", secret=SECRET):
    return bd.parse("https://" + host + "/", bucket, " " + ACCESS + " ", secret)


def run(d, s3, **kw):
    return bd.check(d, s3, resolve=PUBLIC, clock=lambda: NOW, **kw)


# -- shapes ---------------------------------------------------------------------------------------------------------

def test_parse_strips_scheme_slash_and_spaces_and_reads_the_region():
    d = dest()
    assert (d.host, d.bucket, d.access_key, d.region, d.provider) == (
        "fsn1.your-objectstorage.com", "", ACCESS, "fsn1", "hetzner")
    assert bd.parse("ams3.digitaloceanspaces.com", "", ACCESS, SECRET).region == "ams3"
    assert bd.parse("s3.eu-central-1.amazonaws.com", "b-1", ACCESS, SECRET).region == "eu-central-1"
    assert bd.parse("s3.us-west-004.backblazeb2.com", "b-1", ACCESS, SECRET).region == "us-west-004"
    assert bd.parse("acct.r2.cloudflarestorage.com", "b-1", ACCESS, SECRET).region == "auto"
    assert bd.parse("storage.example.net", "b-1", ACCESS, SECRET).region == "us-east-1"


@pytest.mark.parametrize("endpoint", ["http://fsn1.your-objectstorage.com", "fsn1.your-objectstorage.com:9000",
                                      "https://fsn1.your-objectstorage.com/path", "localhost", "", "a b.example.com",
                                      "user@example.com"])
def test_parse_refuses_what_is_not_an_https_host(endpoint):
    with pytest.raises(bd.Problem) as e:
        bd.parse(endpoint, "", ACCESS, SECRET)
    assert e.value.code == "bad_endpoint"


@pytest.mark.parametrize("bucket", ["ab", "-bucket", "Bucket", "bucket_one", "a..b", "x" * 64])
def test_parse_refuses_a_bad_bucket_name(bucket):
    with pytest.raises(bd.Problem) as e:
        bd.parse("fsn1.your-objectstorage.com", bucket, ACCESS, SECRET)
    assert e.value.code == "bad_bucket"


@pytest.mark.parametrize("access,secret", [("", SECRET), (ACCESS, ""), (ACCESS, "short"), ("has space", SECRET),
                                           (ACCESS, 'quote"d-secret-1234')])
def test_parse_refuses_bad_keys_and_never_says_them(access, secret):
    with pytest.raises(bd.Problem) as e:
        bd.parse("fsn1.your-objectstorage.com", "", access, secret)
    assert e.value.code == "bad_keys" and (not secret or secret not in str(e.value))


def test_a_destination_never_shows_its_secret():
    assert SECRET not in repr(dest()) and SECRET not in str(dest())


def test_from_settings_none_when_nothing_is_given():
    assert bd.from_settings({"BACKUP": "skip"}) is None
    d = bd.from_settings({"BACKUP_S3_ENDPOINT": "nbg1.your-objectstorage.com", "BACKUP_S3_ACCESS_KEY": ACCESS,
                          "BACKUP_S3_SECRET_KEY": SECRET})
    assert d.host == "nbg1.your-objectstorage.com" and d.bucket == ""
    with pytest.raises(bd.Problem):
        bd.from_settings({"BACKUP_S3_ENDPOINT": "nbg1.your-objectstorage.com"})


# -- the signature ----------------------------------------------------------------------------------------------------

def test_signing_key_matches_the_published_example():
    # AWS's documented derivation example (Signature Version 4, "deriving the signing key"), an invented secret
    k = bd.signing_key("wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "20120215", "us-east-1", "iam")
    assert k.hex() == "f4780e2d9f65fa895f9c67b32ce1baf0b0d8a43505a000a1a9e090d414db404d"


def test_signature_covers_method_path_body_and_region():
    base = bd.sign_v4("PUT", "h.example.com", "/b/k", "r1", ACCESS, SECRET, b"x", NOW)["Authorization"]
    for changed in (("GET", "h.example.com", "/b/k", "r1", b"x"), ("PUT", "h.example.com", "/b/j", "r1", b"x"),
                    ("PUT", "h.example.com", "/b/k", "r2", b"x"), ("PUT", "h.example.com", "/b/k", "r1", b"y"),
                    ("PUT", "g.example.com", "/b/k", "r1", b"x")):
        m, h, p, r, body = changed
        assert bd.sign_v4(m, h, p, r, ACCESS, SECRET, body, NOW)["Authorization"] != base
    assert SECRET not in base


# -- the check --------------------------------------------------------------------------------------------------------

def test_check_makes_a_bucket_in_the_hosts_location_and_leaves_nothing_behind():
    s3 = FakeS3()
    d = run(dest(), s3)
    assert re.fullmatch(r"suslik-backup-[a-z0-9]{10}", d.bucket)
    assert s3.buckets == {d.bucket: {}}                         # the test object is gone again
    assert b"<LocationConstraint>fsn1</LocationConstraint>" in s3.made_with
    assert [m for m, _, k in s3.log] == ["PUT", "HEAD", "PUT", "GET", "DELETE", "HEAD"]


def test_check_uses_a_named_bucket_and_does_not_make_one():
    s3 = FakeS3(buckets={"my-backups": {"other/file": b"kept"}})
    d = run(dest("my-backups"), s3)
    assert d.bucket == "my-backups" and s3.buckets == {"my-backups": {"other/file": b"kept"}}
    assert ("PUT", "my-backups", "") not in s3.log


def test_check_tries_another_name_when_one_is_taken(monkeypatch):
    names = iter(["suslik-backup-aaaaaaaaaa", "suslik-backup-bbbbbbbbbb"])
    monkeypatch.setattr(bd, "new_bucket_name", lambda: next(names))
    d = run(dest(), FakeS3(taken={"suslik-backup-aaaaaaaaaa"}))
    assert d.bucket == "suslik-backup-bbbbbbbbbb"


def test_digitalocean_bucket_is_made_without_a_location_body():
    s3 = FakeS3(region="ams3")
    run(dest(host="ams3.digitaloceanspaces.com"), s3)
    assert s3.made_with == b""


def test_a_wrong_signing_region_is_corrected_from_the_answer():
    s3 = FakeS3(region="eu-west-9", buckets={"b-1": {}})
    d = run(dest("b-1", host="storage.example.net"), s3)
    assert d.region == "eu-west-9"


@pytest.mark.parametrize("fake,bucket,code", [
    (FakeS3(secret="another-secret-key-000"), "", "refused"),
    (FakeS3(secret="another-secret-key-000", buckets={"b-1": {}}), "b-1", "refused"),
    (FakeS3(), "not-there", "no_bucket"),
    (FakeS3(no_create=True), "", "refused"),
    (FakeS3(readonly=True, buckets={"b-1": {}}), "b-1", "refused"),
    (FakeS3(down=True), "", "unreachable"),
    (FakeS3(eats=True, buckets={"b-1": {}}), "b-1", "check_failed"),
    (FakeS3(sticky=True, buckets={"b-1": {}}), "b-1", "check_failed"),
    (FakeS3(buckets={"b-1": {"restic/config": b"x"}}), "b-1", "other_backup"),
])
def test_check_refuses_with_a_code_and_never_with_the_secret(fake, bucket, code):
    with pytest.raises(bd.Problem) as e:
        run(dest(bucket), fake)
    assert e.value.code == code and str(e.value) and SECRET not in str(e.value)
    assert str(e.value)[0].isupper() and str(e.value).endswith(".")


def test_the_destination_in_use_may_hold_its_own_backup():
    s3 = FakeS3(buckets={"b-1": {"restic/config": b"x"}})
    assert run(dest("b-1"), s3, allow_repo=True).bucket == "b-1"


@pytest.mark.parametrize("addrs", [["10.0.0.5"], ["127.0.0.1"], ["169.254.169.254"], ["203.0.113.7", "192.168.1.2"],
                                   ["::1"], []])
def test_a_host_on_a_private_network_is_never_contacted(addrs):
    s3 = FakeS3()
    with pytest.raises(bd.Problem) as e:
        bd.check(dest(), s3, resolve=lambda h: addrs, clock=lambda: NOW)
    assert e.value.code in ("bad_endpoint", "unreachable") and s3.log == []


def test_a_redirect_is_never_followed(monkeypatch):
    seen = []

    class Opener:
        def open(self, req, timeout):
            seen.append(req.full_url)
            raise bd.urllib.error.HTTPError(req.full_url, 301, "moved", {"location": "https://elsewhere.example/"}, None)
    monkeypatch.setattr(bd.urllib.request, "build_opener", lambda *h: Opener())
    status, headers, _ = bd.https_transport("GET", "https://h.example.com/b/k", {}, b"")
    assert status == 301 and seen == ["https://h.example.com/b/k"]


# -- the remote and the row -------------------------------------------------------------------------------------------

def test_write_remote_keeps_other_remotes_and_hides_the_files(tmp_path):
    conf = tmp_path / "config"
    conf.mkdir()
    (conf / "rclone.conf").write_text("[mine]\ntype = local\n\n[suslik-s3]\ntype = s3\nsecret_access_key = old\n")
    d = dest("b-1")
    remote = bd.write_remote(str(conf), d, 1_700_000_000)
    text = (conf / "rclone.conf").read_text()
    assert remote == "suslik-s3:b-1"
    assert text.startswith("[mine]\ntype = local\n") and "old" not in text and text.count("[suslik-s3]") == 1
    assert f"secret_access_key = {SECRET}" in text and "endpoint = https://fsn1.your-objectstorage.com" in text
    assert "no_check_bucket = true" in text and "acl = private" in text
    for name in ("rclone.conf", "destination.json"):
        assert stat.S_IMODE(os.stat(conf / name).st_mode) == 0o600
    shown = json.loads((conf / "destination.json").read_text())
    assert shown == {"kind": "s3", "provider": "hetzner", "host": "fsn1.your-objectstorage.com", "bucket": "b-1",
                     "setAt": 1_700_000_000} and SECRET not in (conf / "destination.json").read_text()


def test_amazon_needs_no_endpoint_line():
    text = bd.rclone_section(bd.parse("s3.eu-central-1.amazonaws.com", "b-1", ACCESS, SECRET))
    assert "provider = AWS" in text and "endpoint" not in text and "region = eu-central-1" in text


def test_describe(tmp_path):
    data = tmp_path / "data"
    settings = {"DATA_DIR": str(data)}
    assert bd.describe(settings) is None
    assert bd.describe({**settings, "BACKUP_REMOTE": str(data / "backups" / "repo")}) == {"kind": "disk"}
    assert bd.describe({**settings, "BACKUP_REMOTE": "b2:my-bucket"}) == {"kind": "remote"}
    assert bd.describe({**settings, "BACKUP_REMOTE": "suslik-s3:b-1"}) == {"kind": "remote"}   # no destination.json
    (data / "backups" / "config").mkdir(parents=True)
    bd.write_remote(str(data / "backups" / "config"), dest("b-1"), 1)
    assert bd.describe({**settings, "BACKUP_REMOTE": "suslik-s3:b-1"}) == {
        "kind": "s3", "provider": "hetzner", "host": "fsn1.your-objectstorage.com", "bucket": "b-1"}
    # another bucket by hand, on the same remote: described from the remote's own section
    assert bd.describe({**settings, "BACKUP_REMOTE": "suslik-s3:b-2"}) == {
        "kind": "s3", "provider": "hetzner", "host": "fsn1.your-objectstorage.com", "bucket": "b-2"}


def test_shown_name():
    assert bd.shown_name({"kind": "s3", "provider": "digitalocean", "host": "x", "bucket": "b-1"}) == \
        "DigitalOcean Spaces, bucket b-1"
    assert bd.shown_name({"kind": "s3", "provider": "other", "host": "s.example.net", "bucket": "b-1"}) == \
        "s.example.net, bucket b-1"


# -- the encrypted media store in the same bucket (chat photos and files; stack-init.py makes its [mediacrypt]) ------

CRYPT = "[mediacrypt]\ntype = crypt\nremote = {remote}\npassword = OBSCURED1\npassword2 = OBSCURED2\n"


def test_media_goes_to_the_bucket_before_any_store_exists(tmp_path):
    moved, words = bd.write_media_remote(str(tmp_path / "media"), dest("b-1"))
    text = (tmp_path / "media" / "config" / "rclone.conf").read_text()
    assert moved and "same bucket" in words
    assert text.startswith("[suslik-media-s3]\n") and f"secret_access_key = {SECRET}" in text and "[mediacrypt]" not in text
    assert bd.media_place(dest("b-1")) == "suslik-media-s3:b-1/media"
    assert stat.S_IMODE(os.stat(tmp_path / "media" / "config" / "rclone.conf").st_mode) == 0o600


def test_an_empty_store_on_disk_moves_to_the_bucket_with_the_same_keys(tmp_path):
    store = tmp_path / "media" / "store"
    store.mkdir(parents=True)
    (tmp_path / "media" / "config").mkdir()
    (tmp_path / "media" / "config" / "rclone.conf").write_text(CRYPT.format(remote=store))
    moved, _ = bd.write_media_remote(str(tmp_path / "media"), dest("b-1"))
    text = (tmp_path / "media" / "config" / "rclone.conf").read_text()
    assert moved and "remote = suslik-media-s3:b-1/media\n" in text and str(store) not in text
    assert "password = OBSCURED1" in text and "password2 = OBSCURED2" in text and "[suslik-media-s3]" in text


def test_a_store_that_holds_files_stays_where_it_is(tmp_path):
    store = tmp_path / "media" / "store"
    (store / "Telegram").mkdir(parents=True)
    (store / "Telegram" / "x.bin").write_bytes(b"ciphertext")
    (tmp_path / "media" / "config").mkdir()
    before = CRYPT.format(remote=store)
    (tmp_path / "media" / "config" / "rclone.conf").write_text(before)
    moved, words = bd.write_media_remote(str(tmp_path / "media"), dest("b-1"))
    assert not moved and "this server's disk" in words and "links" in words
    assert (tmp_path / "media" / "config" / "rclone.conf").read_text() == before


def test_a_store_in_another_bucket_stays_but_the_same_place_is_fine(tmp_path):
    (tmp_path / "media" / "config").mkdir(parents=True)
    conf = tmp_path / "media" / "config" / "rclone.conf"
    conf.write_text(CRYPT.format(remote="suslik-media-s3:b-old/media"))
    moved, words = bd.write_media_remote(str(tmp_path / "media"), dest("b-1"))
    assert not moved and "bucket they are in now" in words
    conf.write_text(CRYPT.format(remote="suslik-media-s3:b-1/media"))
    assert bd.write_media_remote(str(tmp_path / "media"), dest("b-1"))[0]
    conf.write_text(CRYPT.format(remote="mine:somewhere"))
    assert not bd.write_media_remote(str(tmp_path / "media"), dest("b-1"))[0]


def test_describe_a_storage_box(tmp_path):
    data = tmp_path / "data"
    (data / "backups" / "config").mkdir(parents=True)
    key = tmp_path / "id"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nx\n-----END OPENSSH PRIVATE KEY-----\n")
    box = bd.Box("u123456.your-storagebox.de", "u123456", str(key))
    remote = bd.write_box_remote(str(data / "backups" / "config"), box, 1)
    assert remote == "suslik-box:suslik"
    assert bd.describe({"DATA_DIR": str(data), "BACKUP_REMOTE": remote}) == {"kind": "storagebox", "host": "u123456.your-storagebox.de"}
    assert bd.shown_name({"kind": "storagebox", "host": "u123456.your-storagebox.de"}) == "a Hetzner Storage Box"
    with pytest.raises(bd.Problem):
        bd.box_from_settings({"BACKUP_KIND": "storagebox", "BACKUP_SFTP_HOST": "evil.example.com", "BACKUP_SFTP_USER": "u1"}, str(key))
    with pytest.raises(bd.Problem):
        bd.box_from_settings({"BACKUP_KIND": "storagebox", "BACKUP_SFTP_HOST": "u123456.your-storagebox.de", "BACKUP_SFTP_USER": "u999"}, str(key))
    assert bd.box_from_settings({"BACKUP_KIND": "s3"}, str(key)) is None


def test_a_remote_made_by_hand_is_described_from_its_section_and_never_its_keys(tmp_path):
    data = tmp_path / "data"
    conf = data / "backups" / "config"
    conf.mkdir(parents=True)
    (conf / "rclone.conf").write_text(
        "[hand]\ntype = s3\nprovider = Other\naccess_key_id = INVENTEDACCESS01\nsecret_access_key = " + SECRET + "\n"
        "endpoint = https://nbg1.your-objectstorage.com\nregion = nbg1\n\n"
        "[aws]\ntype = s3\nprovider = AWS\nregion = eu-central-1\nsecret_access_key = " + SECRET + "\n\n"
        "[box]\ntype = sftp\nhost = u123456.your-storagebox.de\nuser = u123456\npass = invented-pass-0001\n\n"
        "[mine]\ntype = sftp\nhost = backup.example.net\n\n"
        "[db]\ntype = dropbox\ntoken = {\"access_token\":\"invented-token-0001\"}\n\n"
        "[gd]\ntype = drive\n\n[sealed]\ntype = crypt\nremote = hand:sealed-bucket/x\npassword = invented-0001\n\n"
        "[odd]\ntype = something-new\n")
    s = {"DATA_DIR": str(data)}
    d = lambda remote: bd.describe({**s, "BACKUP_REMOTE": remote})   # noqa: E731
    assert d("hand:example-backup") == {"kind": "s3", "provider": "hetzner", "host": "nbg1.your-objectstorage.com",
                                             "bucket": "example-backup"}
    assert d("aws:b-1/restic") == {"kind": "s3", "provider": "aws", "host": "s3.eu-central-1.amazonaws.com", "bucket": "b-1"}
    assert d("box:suslik") == {"kind": "storagebox", "host": "u123456.your-storagebox.de"}
    assert d("mine:backups") == {"kind": "remote", "label": "An SFTP server (backup.example.net)"}
    assert d("db:Suslik") == {"kind": "remote", "label": "Dropbox"}
    assert d("gd:Suslik") == {"kind": "remote", "label": "Google Drive"}
    assert d("sealed:") == {"kind": "s3", "provider": "hetzner", "host": "nbg1.your-objectstorage.com", "bucket": "sealed-bucket"}
    assert d("odd:x") == {"kind": "remote"} and d("missing:x") == {"kind": "remote"}
    everything = json.dumps([d(r) for r in ("hand:b-1", "aws:b-1", "box:x", "mine:x", "db:x", "gd:x", "sealed:", "odd:x")])
    for secret in (SECRET, "INVENTEDACCESS01", "invented-pass-0001", "invented-token-0001", "invented-0001"):
        assert secret not in everything


def test_a_host_name_that_does_not_exist_is_said_in_words():
    def unknown(host):
        raise __import__("socket").gaierror(-2, "Name or service not known")
    with pytest.raises(bd.Problem) as e:
        bd.public_only("s3.example.invalid", resolve=unknown)
    assert str(e.value) == ("Suslik could not find s3.example.invalid: no server has that name. Check the endpoint "
                            "for typos.")
    assert "Errno" not in str(e.value)

    def down(host):
        raise OSError("Network is unreachable")
    with pytest.raises(bd.Problem) as e:
        bd.public_only("s3.example.com", resolve=down)
    assert "Network is unreachable" in str(e.value)
