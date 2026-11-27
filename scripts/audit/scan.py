#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Mechanical scans of an audit corpus (scripts/audit/collect.py), in support of the auditors
(the publish checklist in the maintainers' private repository). Standard library, `git` and gitleaks; `7z` when present.

  scan.py CORPUS --out DIR [--signed-off FILE] [--large-mb 5]

writes DIR/scan.json and DIR/scan.md. Sections, none of which holds a secret value:

  gitleaks     secrets by pattern: `gitleaks git --log-opts=--all` over every mirror (refs/pull/*,
               refs/notes/* and the fetched extra commits included), and `gitleaks dir` over every
               other file of the corpus, archives unpacked recursively (.zip .apk .aab .jar .ipa .tar
               .tar.gz .tgz, and any zip or tar, compressed or not, by its content; .dmg through 7z
               when it is installed) and binaries read as their printable runs (`strings -a -n 6`,
               plus UTF-16).
               Each repository's own .gitleaks.toml (from its default branch) is used for its files,
               and is itself listed for the auditors to read. A hit keeps rule, file, line, commit
               and author only: never the match.
  identities   every distinct (name, email) of authors, committers, taggers and co-author trailers
               per repository, with whether the email is a GitHub noreply address
  media        every image with the metadata blocks it carries (EXIF and its tag names, GPS, XMP,
               PNG text keys), never their values
  large        every file bigger than --large-mb
  binaries     every file read as strings rather than as text
  unscanned    everything that could not be decoded (an unknown or broken archive, a .dmg without
               7z, an archive nested too deep)

Exit 1 on any gitleaks hit, or on an `unscanned` entry that has no human sign-off line in
--signed-off (lines `<path><TAB><who and why>`). The scan never looks for words or names: there
is no list of any vocabulary here. Finding private data is the auditors' reading.
"""
import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ZIPS = (".zip", ".apk", ".aab", ".jar", ".ipa", ".xpi", ".whl")
TARS = (".tar", ".tar.gz", ".tgz", ".tar.xz", ".tar.bz2")
DMG = (".dmg",)
MAX_DEPTH = 6
IMAGE_MAGIC = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpeg"), (b"GIF87a", "gif"), (b"GIF89a", "gif"),
               (b"II*\x00", "tiff"), (b"MM\x00*", "tiff"))
EXIF_TAGS = {0x010F: "Make", 0x0110: "Model", 0x0131: "Software", 0x0132: "DateTime", 0x013B: "Artist",
             0x8298: "Copyright", 0x8769: "ExifIFD", 0x8825: "GPS", 0x010E: "ImageDescription",
             0x9C9B: "XPTitle", 0x9C9C: "XPComment", 0x9C9D: "XPAuthor", 0xA430: "CameraOwnerName",
             0xA431: "BodySerialNumber", 0x927C: "MakerNote", 0x9286: "UserComment"}
NOREPLY = re.compile(r"@users\.noreply\.github\.com$", re.I)


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- tools

def gitleaks_bin():
    found = os.environ.get("GITLEAKS") or shutil.which("gitleaks")
    if found:
        return found
    r = subprocess.run([os.path.join(ROOT, "scripts", "dev"), "gitleaks"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def run_gitleaks(gl, mode, source, config, extra=()):
    with tempfile.TemporaryDirectory() as tmp:
        report = os.path.join(tmp, "report.json")
        cmd = [gl, mode, source, "--no-banner", "--redact", "--exit-code", "0", "--report-format", "json",
               "--report-path", report, "--log-level", "error", *extra]
        if config:
            cmd += ["--config", config]
        r = subprocess.run(cmd, capture_output=True, text=True, cwd=tmp)    # no .gitleaksignore from elsewhere
        if r.returncode != 0 or not os.path.exists(report):
            raise RuntimeError(f"gitleaks {mode} {source} failed ({r.returncode}): {r.stderr.strip()[-400:]}")
        with open(report, encoding="utf-8") as f:
            found = json.load(f) or []
    # keep where and which rule only: the match, the secret and the line never leave this function
    return [{"rule": h.get("RuleID"), "file": h.get("File"), "line": h.get("StartLine"),
             "commit": h.get("Commit") or None, "author": h.get("Author") or None,
             "email": h.get("Email") or None} for h in found]


# ---------------------------------------------------------------- files

def is_text(path):
    with open(path, "rb") as f:
        head = f.read(65536)
    if b"\0" in head:
        return False
    try:
        head.decode("utf-8")
        return True
    except UnicodeDecodeError as e:
        return e.start > len(head) - 4         # a multi-byte character cut by the read


def image_kind(path):
    with open(path, "rb") as f:
        head = f.read(16)
    for magic, kind in IMAGE_MAGIC:
        if head.startswith(magic):
            return kind
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"mif1", b"avif", b"heim", b"heis"):
        return "heif"
    return None


def tiff_tags(data):
    """Names of the IFD0 (and GPS presence) tags of a TIFF/EXIF block, never values."""
    if len(data) < 8 or data[:2] not in (b"II", b"MM"):
        return ["unreadable"]
    e = "<" if data[:2] == b"II" else ">"
    try:
        (off,) = struct.unpack(e + "I", data[4:8])
        (n,) = struct.unpack(e + "H", data[off:off + 2])
        tags = []
        for i in range(min(n, 512)):
            (tag,) = struct.unpack(e + "H", data[off + 2 + 12 * i: off + 4 + 12 * i])
            tags.append(EXIF_TAGS.get(tag, f"0x{tag:04x}"))
        return sorted(set(tags))
    except (struct.error, IndexError):
        return ["unreadable"]


def image_metadata(path, kind):
    with open(path, "rb") as f:
        data = f.read()
    meta = {}
    if b"<x:xmpmeta" in data or b"http://ns.adobe.com/xap/1.0/" in data:
        meta["xmp"] = True
    if kind == "jpeg":
        i = 2
        while i + 4 <= len(data) and data[i] == 0xFF:
            marker = data[i + 1]
            if marker in (0xD9, 0xDA):
                break
            (size,) = struct.unpack(">H", data[i + 2:i + 4])
            seg = data[i + 4:i + 2 + size]
            if marker == 0xE1 and seg.startswith(b"Exif\0\0"):
                meta["exif"] = tiff_tags(seg[6:])
            elif marker == 0xFE:
                meta["comment"] = True
            elif marker == 0xED:
                meta["iptc"] = True
            i += 2 + size
    elif kind == "png":
        i, keys = 8, []
        while i + 8 <= len(data):
            (size,) = struct.unpack(">I", data[i:i + 4])
            ctype = data[i + 4:i + 8]
            body = data[i + 8:i + 8 + size]
            if ctype == b"eXIf":
                meta["exif"] = tiff_tags(body)
            elif ctype in (b"tEXt", b"zTXt", b"iTXt"):
                keys.append(body.split(b"\0", 1)[0].decode("latin-1"))
            if ctype == b"IEND":
                break
            i += 12 + size
        if keys:
            meta["text_keys"] = sorted(set(keys))
    elif kind == "tiff":
        meta["exif"] = tiff_tags(data)
    elif kind == "webp":
        if b"EXIF" in data[12:]:
            meta["exif"] = True
    elif kind == "heif":
        if b"Exif" in data:
            meta["exif"] = True
    if isinstance(meta.get("exif"), list) and "GPS" in meta["exif"]:
        meta["gps"] = True
    return meta


def archive_kind(path):
    low = path.lower()
    if low.endswith(TARS):
        return "tar"
    if low.endswith(DMG):
        return "dmg"
    if low.endswith(ZIPS) or zipfile.is_zipfile(path):
        return "zip"
    # a tar by its content, compressed or not, whatever its name (a .dockerbuild record is a
    # gzipped tar); one with no member at all (zeros) is read as a file, not unpacked to nothing
    try:
        with tarfile.open(path) as t:
            if t.next() is not None:
                return "tar"
    except (OSError, EOFError, tarfile.TarError):
        pass
    return None


def unpack(path, kind, dest):
    os.makedirs(dest)
    base = os.path.realpath(dest)
    if kind == "zip":
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                if info.flag_bits & 0x1:
                    raise ValueError("encrypted zip entry")
                target = os.path.realpath(os.path.join(dest, info.filename))
                if not target.startswith(base + os.sep):
                    raise ValueError("zip entry leaves its directory")
                if info.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with z.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
    elif kind == "tar":
        with tarfile.open(path) as t:
            for m in t.getmembers():
                if not (m.isfile() or m.isdir()):
                    continue                      # links and devices: nothing to read
                target = os.path.realpath(os.path.join(dest, m.name))
                if not target.startswith(base + os.sep) and target != base:
                    raise ValueError("tar entry leaves its directory")
                if m.isdir():
                    os.makedirs(target, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with t.extractfile(m) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
    elif kind == "dmg":
        seven = shutil.which("7z")
        if not seven:
            raise ValueError("a .dmg needs 7z, which is not installed")
        r = subprocess.run([seven, "x", "-y", f"-o{dest}", path], capture_output=True, text=True)
        if r.returncode != 0:
            raise ValueError(f"7z failed: {r.stderr.strip()[-200:]}")


class Walker:
    """Lays every file of the corpus (but the mirrors) out as text in a staging tree for gitleaks."""

    def __init__(self, corpus, stage, large_bytes):
        self.corpus, self.stage, self.large = corpus, stage, large_bytes
        self.repos = set(repo_dirs(corpus))
        self.media, self.large_files, self.binaries, self.unscanned = [], [], [], []
        self.files = 0

    def walk(self, src_root, rel_root, depth=0):
        for d, dirs, files in os.walk(src_root):
            # the mirrors are scanned by `gitleaks git`, not as files
            dirs[:] = sorted(x for x in dirs if depth or not self.is_mirror(os.path.join(d, x)))
            for name in sorted(files):
                path = os.path.join(d, name)
                if not os.path.islink(path):
                    self.file(path, os.path.join(rel_root, os.path.relpath(path, src_root)), depth)

    def staged(self, rel):
        """Each repository's files under stage/<repo>/ (scanned with its own config), the rest under
        stage/_other/."""
        top = rel.split(os.sep, 1)[0]
        return os.path.join(self.stage, top if top in self.repos else os.path.join("_other", top), *rel.split(os.sep)[1:])

    def is_mirror(self, path):
        rel = os.path.relpath(path, self.corpus).split(os.sep)
        return len(rel) == 2 and rel[1] in ("git", "wiki")

    def file(self, path, rel, depth):
        self.files += 1
        size = os.path.getsize(path)
        if size > self.large:
            self.large_files.append({"path": rel, "bytes": size})
        kind = image_kind(path)
        if kind:
            self.media.append({"path": rel, "kind": kind, "metadata": image_metadata(path, kind)})
        ak = None if kind else archive_kind(path)
        if ak:
            if depth >= MAX_DEPTH:
                self.unscanned.append({"path": rel, "why": f"archive nested deeper than {MAX_DEPTH}"})
                return
            with tempfile.TemporaryDirectory() as tmp:
                inner = os.path.join(tmp, "x")
                try:
                    unpack(path, ak, inner)
                except (ValueError, OSError, zipfile.BadZipFile, tarfile.TarError, EOFError) as e:
                    self.unscanned.append({"path": rel, "why": f"{ak}: {e}"})
                    self.binary(path, rel)
                    return
                self.walk(inner, rel + "!", depth + 1)
            return
        dest = self.staged(rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if is_text(path):
            try:
                os.link(path, dest)
            except OSError:
                shutil.copyfile(path, dest)
        else:
            self.binary(path, rel)

    def binary(self, path, rel):
        self.binaries.append(rel)
        dest = self.staged(rel + ".strings")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(path, "rb") as src, open(dest, "wb") as out:
            write_strings(src.read(), out)


ASCII_RUN = re.compile(rb"[\t\x20-\x7e]{6,}")
UTF16_RUN = re.compile(rb"(?:[\t\x20-\x7e]\x00){6,}")


def write_strings(data, out):
    """`strings -a -n 6`, plus UTF-16LE runs (Java and Windows resources), one per line."""
    for m in ASCII_RUN.finditer(data):
        out.write(m.group(0) + b"\n")
    for m in UTF16_RUN.finditer(data):
        out.write(m.group(0).decode("utf-16-le").encode() + b"\n")


# ---------------------------------------------------------------- identities

def identities(mirror):
    fmt = "%an%x00%ae%x00%cn%x00%ce%x00%(trailers:key=Co-authored-by,valueonly,separator=%x01)"
    out = subprocess.run(["git", "log", "--all", "--format=" + fmt + "%x02"], cwd=mirror, capture_output=True,
                         check=True).stdout.decode("utf-8", "replace")
    seen = {}

    def add(role, name, email):
        key = (role, name.strip(), email.strip())
        if key[1] or key[2]:
            seen[key] = seen.get(key, 0) + 1

    for rec in out.split("\x02"):
        rec = rec.strip("\n")
        if not rec:
            continue
        parts = rec.split("\0")
        if len(parts) < 4:
            continue
        add("author", parts[0], parts[1])
        add("committer", parts[2], parts[3])
        for trailer in (parts[4] if len(parts) > 4 else "").split("\x01"):
            m = re.match(r"\s*(.*?)\s*<([^>]*)>", trailer)
            if m:
                add("co-author", m.group(1), m.group(2))
    tags = subprocess.run(["git", "for-each-ref", "refs/tags", "--format=%(taggername)%00%(taggeremail)"],
                          cwd=mirror, capture_output=True, check=True).stdout.decode("utf-8", "replace")
    for line in tags.splitlines():
        name, _, email = line.partition("\0")
        add("tagger", name, email.strip("<>"))
    return [{"role": r, "name": n, "email": e, "commits": c, "noreply": bool(NOREPLY.search(e))}
            for (r, n, e), c in sorted(seen.items())]


# ---------------------------------------------------------------- main

def repo_dirs(corpus):
    return sorted(d for d in os.listdir(corpus) if "__" in d and os.path.isdir(os.path.join(corpus, d, "git")))


def signed_off(path):
    if not path:
        return {}
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            p, _, why = line.rstrip("\n").partition("\t")
            if p and why.strip():
                out[p] = why.strip()
    return out


def scan(corpus, out, signoffs=None, large_mb=5):
    corpus = os.path.abspath(corpus)          # gitleaks runs in a directory of its own
    gl = gitleaks_bin()
    if not gl:
        raise RuntimeError("no gitleaks: put it on PATH, set GITLEAKS, or let `scripts/dev gitleaks` fetch the pinned one")
    os.makedirs(out, exist_ok=True)
    result = {"corpus": os.path.abspath(corpus), "gitleaks_version": subprocess.run(
        [gl, "version"], capture_output=True, text=True).stdout.strip(), "gitleaks": [], "configs": {},
        "identities": {}, "media": [], "large": [], "binaries": [], "unscanned": []}
    with tempfile.TemporaryDirectory(prefix="scan-") as stage:
        walker = Walker(corpus, stage, large_mb * 1024 * 1024)
        for name in sorted(os.listdir(corpus)):
            src = os.path.join(corpus, name)
            if os.path.isdir(src):
                walker.walk(src, name)
            elif os.path.isfile(src):
                walker.file(src, name, 0)
        targets = []
        for repo in repo_dirs(corpus):
            cfg = os.path.join(corpus, repo, "tree", ".gitleaks.toml")
            cfg = cfg if os.path.isfile(cfg) else None
            result["configs"][repo] = f"{repo}/tree/.gitleaks.toml" if cfg else "gitleaks defaults"
            for mirror in ("git", "wiki"):
                m = os.path.join(corpus, repo, mirror)
                if os.path.isdir(m):
                    for h in run_gitleaks(gl, "git", m, cfg, ["--log-opts=--all"]):
                        result["gitleaks"].append({"source": f"{repo}/{mirror}", **h})
            result["identities"][repo] = identities(os.path.join(corpus, repo, "git"))
            targets.append((repo, os.path.join(stage, repo), cfg))
        result["configs"]["other files"] = "gitleaks defaults"
        targets.append(("other files", os.path.join(stage, "_other"), None))
        for source, staged, cfg in targets:
            if not os.path.isdir(staged):
                continue
            prefix = source if source in result["identities"] else ""
            for h in run_gitleaks(gl, "dir", staged, cfg):
                f = h["file"] or ""
                if os.path.isabs(f):
                    f = os.path.relpath(f, staged)
                h["file"] = os.path.join(prefix, f) if prefix else f
                result["gitleaks"].append({"source": source, **h})
    result.update(media=walker.media, large=walker.large_files, binaries=walker.binaries, files=walker.files)
    offs = signed_off(signoffs)
    for u in walker.unscanned:
        u["signed_off"] = offs.get(u["path"])
        result["unscanned"].append(u)
    result["gitleaks"] = sorted({json.dumps(h, sort_keys=True) for h in result["gitleaks"]})
    result["gitleaks"] = [json.loads(h) for h in result["gitleaks"]]
    open_items = [u for u in result["unscanned"] if not u["signed_off"]]
    result["verdict"] = "hits" if result["gitleaks"] or open_items else "clean"
    with open(os.path.join(out, "scan.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")
    with open(os.path.join(out, "scan.md"), "w", encoding="utf-8") as f:
        f.write(markdown(result))
    return result


def md(text):
    return str(text).replace("|", "\\|").replace("\n", " ")


def markdown(r):
    lines = ["# Scan of the audit corpus", "",
             f"{r['files']} files read, {r['gitleaks_version'] and 'gitleaks ' + r['gitleaks_version']}. "
             f"Verdict: **{r['verdict']}**. The scan supports the auditors; it is not the audit.", "",
             "## gitleaks", ""]
    if r["gitleaks"]:
        lines += ["| source | rule | file | line | commit |", "|---|---|---|---|---|"]
        lines += [f"| {md(h['source'])} | {md(h['rule'])} | {md(h['file'])} | {h['line']} | {h['commit'] or ''} |"
                  for h in r["gitleaks"]]
    else:
        lines.append("No hits.")
    lines += ["", "Configurations used (read their allow-lists):", ""]
    lines += [f"- {md(k)}: {md(v)}" for k, v in sorted(r["configs"].items())]
    lines += ["", "## identities", "", "| repo | role | name | email | commits | noreply |", "|---|---|---|---|---|---|"]
    for repo, ids in sorted(r["identities"].items()):
        lines += [f"| {md(repo)} | {i['role']} | {md(i['name'])} | {md(i['email'])} | {i['commits']} | "
                  f"{'yes' if i['noreply'] else 'no'} |" for i in ids]
    lines += ["", "## media", "", "| image | kind | metadata |", "|---|---|---|"]
    lines += [f"| {md(m['path'])} | {m['kind']} | {md(json.dumps(m['metadata'], sort_keys=True)) if m['metadata'] else 'none'} |"
              for m in r["media"]]
    lines += ["", "## large", ""] + ([f"- {md(x['path'])}: {x['bytes']} bytes" for x in r["large"]] or ["None."])
    lines += ["", "## binaries (read as strings)", ""] + ([f"- {md(b)}" for b in r["binaries"]] or ["None."])
    lines += ["", "## unscanned", ""]
    lines += [f"- {md(u['path'])}: {md(u['why'])}; signed off: {md(u['signed_off']) if u['signed_off'] else 'NO'}"
              for u in r["unscanned"]] or ["None."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("corpus")
    ap.add_argument("--out", required=True)
    ap.add_argument("--signed-off", help="lines '<path>\\t<who and why>' for unscanned items opened by hand")
    ap.add_argument("--large-mb", type=int, default=5)
    args = ap.parse_args(argv)
    if not os.path.isdir(args.corpus):
        ap.error(f"{args.corpus} is not a directory")
    r = scan(args.corpus, args.out, args.signed_off, args.large_mb)
    open_items = sum(1 for u in r["unscanned"] if not u["signed_off"])
    print(f"scan: {len(r['gitleaks'])} gitleaks hits, {open_items} unscanned without sign-off, "
          f"{len(r['media'])} images, {sum(len(v) for v in r['identities'].values())} identities -> "
          f"{os.path.join(args.out, 'scan.md')}")
    return 0 if r["verdict"] == "clean" else 1


if __name__ == "__main__":
    sys.exit(main())
