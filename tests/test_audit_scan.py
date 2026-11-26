# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/audit/scan.py: secrets by pattern (gitleaks) over a corpus laid out as collect.py
writes it, and the structural inventories (identities, image metadata, unscanned). The planted
secret is made up at run time, so no file of this repository holds one."""
import importlib.util
import gzip
import io
import json
import os
import random
import shutil
import string
import struct
import subprocess
import sys
import tarfile
import zipfile
import zlib

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCAN = os.path.join(ROOT, "scripts", "audit", "scan.py")
_rng = random.Random()
SECRET = "ghp_" + "".join(_rng.choice(string.ascii_letters + string.digits) for _ in range(36))
REPO = "example__demo"


def _gitleaks():
    found = os.environ.get("GITLEAKS") or shutil.which("gitleaks")
    cached = os.path.expanduser("~/.cache/suslik/gitleaks-8.30.1/gitleaks")
    return found or (cached if os.path.exists(cached) else None)


GITLEAKS = _gitleaks()
needs_gitleaks = pytest.mark.skipif(
    not GITLEAKS and os.environ.get("PUBLISH_REQUIRE_GITLEAKS") != "1",
    reason="no gitleaks here; `scripts/dev guard` runs these with the pinned one")


def load_scan():
    spec = importlib.util.spec_from_file_location("audit_scan", SCAN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git(*args, cwd, name="Ada Example", email="ada@example.invalid"):
    env = {**os.environ, "GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
           "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout


def zip_bytes(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def png_with_exif_gps():
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    # a TIFF block with one IFD0 entry: the GPS IFD pointer (tag 0x8825)
    tiff = b"II*\x00" + struct.pack("<I", 8) + struct.pack("<H", 1) + struct.pack("<HHII", 0x8825, 4, 1, 26) + b"\0\0\0\0"
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00")
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"eXIf", tiff) + chunk(b"tEXt", b"Author\0someone")
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def make_corpus(tmp_path, *, secret_in=(), dmg=False, dockerbuild=False):
    corpus = tmp_path / "corpus"
    repo = corpus / REPO
    work = tmp_path / "work"
    work.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=work)
    (work / "README.md").write_text("demo\n")
    git("add", ".", cwd=work)
    git("commit", "-q", "-m", "first\n\nCo-authored-by: Bea Example <bea@example.invalid>", cwd=work)
    if "history" in secret_in:
        (work / "conf.txt").write_text(f"token = {SECRET}\n")
        git("add", ".", cwd=work)
        git("commit", "-q", "-m", "add conf", cwd=work, name="Cy Example", email="cy@example.invalid")
        (work / "conf.txt").unlink()
        git("add", "-A", cwd=work)
        git("commit", "-q", "-m", "drop conf", cwd=work)
    git("tag", "-a", "v1", "-m", "v1", cwd=work, name="Di Example", email="di@users.noreply.github.com")
    repo.mkdir(parents=True)
    git("clone", "-q", "--mirror", str(work), str(repo / "git"), cwd=tmp_path)
    if "pull-ref" in secret_in:      # a commit no branch holds: only a pull request's ref
        git("checkout", "-q", "-b", "pr", cwd=work)
        (work / "pr.txt").write_text(f"token = {SECRET}\n")
        git("add", ".", cwd=work)
        git("commit", "-q", "-m", "pr", cwd=work)
        git("push", "-q", str(repo / "git"), "HEAD:refs/pull/1/head", cwd=work)
    (repo / "tree").mkdir()
    (repo / "tree" / "README.md").write_text("demo\n")
    rel = repo / "releases" / "1" / "assets"
    rel.mkdir(parents=True)
    strings_xml = f'<string name="k">{SECRET}</string>' if "apk" in secret_in else "<string name='k'>v</string>"
    (rel / "suslik.apk").write_bytes(zip_bytes({"res/values/strings.xml": strings_xml, "classes.dex": b"\0\1binary"}))
    if dmg:
        (rel / "Suslik.dmg").write_bytes(b"koly" + bytes(range(256)) * 4)
    logs = repo / "runs" / "7" / "logs" / "attempt-1"
    logs.mkdir(parents=True)
    (logs / "1_build.txt").write_text(f"step\nexport T={SECRET}\n" if "log" in secret_in else "step\n")
    if dockerbuild:      # an unzipped artifact: a gzipped tar with no tar name, as collect.py keeps it
        art = repo / "runs" / "7" / "artifacts" / "demo_X1.dockerbuild"
        art.mkdir(parents=True)
        body = f"export T={SECRET}\n".encode() if "dockerbuild" in secret_in else b"record\n"
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            info = tarfile.TarInfo("blobs/sha256/0")
            info.size = len(body)
            t.addfile(info, io.BytesIO(body))
        (art / "demo_X1.dockerbuild").write_bytes(gzip.compress(buf.getvalue()))
        (art / "zeros.bin").write_bytes(b"\0" * 1024)       # a "tar" with no member: read as a file
    comment = f"try this token {SECRET}" if "comment" in secret_in else "thanks"
    (repo / "issue-comments.json").write_text(json.dumps([{"id": 5, "body": comment}]))
    (repo / "meta.json").write_text("{}")
    (corpus / "page").mkdir()
    (corpus / "page" / "suslik-setup.html").write_text("<html></html>")
    (corpus / "page" / "shot.png").write_bytes(png_with_exif_gps())
    (corpus / "STATE.json").write_text("{}")
    return corpus


def scan(tmp_path, corpus, *extra, env=None):
    out = tmp_path / "out"
    e = {**os.environ, **({"GITLEAKS": GITLEAKS} if GITLEAKS else {}), **(env or {})}
    # relative paths, as a person types them
    r = subprocess.run([sys.executable, SCAN, os.path.relpath(corpus, tmp_path), "--out", "out", *extra],
                       capture_output=True, text=True, env=e, cwd=tmp_path)
    result = json.loads((out / "scan.json").read_text()) if (out / "scan.json").exists() else None
    return r, result, out


def hit_files(result):
    return {h["file"] for h in result["gitleaks"]}


@needs_gitleaks
def test_a_clean_corpus_passes(tmp_path):
    r, result, _ = scan(tmp_path, make_corpus(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    assert result["verdict"] == "clean" and result["gitleaks"] == []


@needs_gitleaks
def test_scan_finds_a_secret_in_an_apk_inside_a_release(tmp_path):
    r, result, _ = scan(tmp_path, make_corpus(tmp_path, secret_in={"apk"}))
    assert r.returncode == 1
    assert any(f.startswith(f"{REPO}/releases/1/assets/suslik.apk!") and f.endswith("strings.xml") for f in hit_files(result)), result


@needs_gitleaks
def test_scan_finds_a_secret_in_a_run_log(tmp_path):
    r, result, _ = scan(tmp_path, make_corpus(tmp_path, secret_in={"log"}))
    assert r.returncode == 1
    assert f"{REPO}/runs/7/logs/attempt-1/1_build.txt" in hit_files(result)


@needs_gitleaks
def test_scan_finds_a_secret_in_an_issue_comment(tmp_path):
    r, result, _ = scan(tmp_path, make_corpus(tmp_path, secret_in={"comment"}))
    assert r.returncode == 1
    assert f"{REPO}/issue-comments.json" in hit_files(result)


@needs_gitleaks
def test_scan_finds_a_secret_removed_from_history(tmp_path):
    r, result, _ = scan(tmp_path, make_corpus(tmp_path, secret_in={"history"}))
    assert r.returncode == 1
    assert any(h["source"] == f"{REPO}/git" and h["commit"] for h in result["gitleaks"]), result


@needs_gitleaks
def test_scan_finds_a_secret_only_on_a_pull_ref(tmp_path):
    r, result, _ = scan(tmp_path, make_corpus(tmp_path, secret_in={"pull-ref"}))
    assert r.returncode == 1
    assert [h["file"] for h in result["gitleaks"] if h["source"] == f"{REPO}/git"] == ["pr.txt"]


@needs_gitleaks
def test_scan_output_never_contains_the_secret(tmp_path):
    r, _, out = scan(tmp_path, make_corpus(tmp_path, secret_in={"apk", "log", "comment", "history"}))
    assert r.returncode == 1
    for text in ((out / "scan.json").read_text(), (out / "scan.md").read_text(), r.stdout, r.stderr):
        assert SECRET not in text
        assert SECRET[4:20] not in text          # nor a part of it


@needs_gitleaks
def test_scan_finds_a_secret_in_a_gzipped_tar_named_by_no_extension(tmp_path):
    r, result, _ = scan(tmp_path, make_corpus(tmp_path, secret_in={"dockerbuild"}, dockerbuild=True))
    assert r.returncode == 1
    art = f"{REPO}/runs/7/artifacts/demo_X1.dockerbuild"
    assert f"{art}/demo_X1.dockerbuild!/blobs/sha256/0" in hit_files(result), result
    assert f"{art}/zeros.bin" in result["binaries"] and result["unscanned"] == []


@needs_gitleaks
def test_an_undecodable_dmg_is_listed_not_skipped(tmp_path):
    r, result, _ = scan(tmp_path, make_corpus(tmp_path, dmg=True))
    assert r.returncode == 1
    assert [u["path"] for u in result["unscanned"]] == [f"{REPO}/releases/1/assets/Suslik.dmg"]
    assert f"{REPO}/releases/1/assets/Suslik.dmg" in result["binaries"]     # still read as strings


@needs_gitleaks
def test_a_signed_off_unscanned_item_passes(tmp_path):
    signoff = tmp_path / "signoff.txt"
    signoff.write_text(f"{REPO}/releases/1/assets/Suslik.dmg\topened by hand on a Mac, read in full\n")
    r, result, _ = scan(tmp_path, make_corpus(tmp_path, dmg=True), "--signed-off", str(signoff))
    assert r.returncode == 0, r.stdout + r.stderr
    assert result["unscanned"][0]["signed_off"].startswith("opened by hand")


def test_a_missing_gitleaks_fails_closed(tmp_path):
    r, result, _ = scan(tmp_path, make_corpus(tmp_path), env={"GITLEAKS": str(tmp_path / "no-gitleaks")})
    assert r.returncode != 0 and result is None


def test_identities_lists_every_author_email(tmp_path):
    corpus = make_corpus(tmp_path, secret_in={"history"})
    ids = load_scan().identities(str(corpus / REPO / "git"))
    got = {(i["role"], i["email"]) for i in ids}
    assert {("author", "ada@example.invalid"), ("committer", "ada@example.invalid"),
            ("author", "cy@example.invalid"), ("co-author", "bea@example.invalid"),
            ("tagger", "di@users.noreply.github.com")} <= got
    assert {i["email"]: i["noreply"] for i in ids}["di@users.noreply.github.com"] is True


def test_media_reports_exif_gps_and_text_keys_without_values(tmp_path):
    p = tmp_path / "x.png"
    p.write_bytes(png_with_exif_gps())
    mod = load_scan()
    meta = mod.image_metadata(str(p), mod.image_kind(str(p)))
    assert meta == {"exif": ["GPS"], "gps": True, "text_keys": ["Author"]}
    assert "someone" not in json.dumps(meta)

