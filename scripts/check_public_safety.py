#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Fail when tracked files contain private terms (people, ids, emails, hosts).

The deny list holds keyed hashes, HMAC-SHA256 under a secret key, so the committed list reveals
nothing: without the key nobody can test a guess against it.
  .public-safety/deny.hmac   "key-id HEX" line, then one lowercase hex HMAC per line (# comments)
  .public-safety/allow       path globs that may contain listed terms (LICENSE, NOTICE...)

The key is 32 random bytes written as hex, read from the environment variable PUBLIC_SAFETY_KEY,
else from the file named by --key-file or by PUBLIC_SAFETY_KEY_FILE. CI passes it from the
repository secret PUBLIC_SAFETY_KEY. Without a key (a fork's pull request, an outsider's clone)
the check prints a notice and exits 0, unless PUBLIC_SAFETY_REQUIRE_KEY=1 (the owner's pushes).
A key that is not the one the list was built with is an error, never a silent pass.

Each file is lowercased and split into words (Unicode letters/digits/_) and into
dotted tokens (emails, hostnames, paths pieces). Every word, every run of up to
four consecutive words joined by one space, and every dotted token is hashed and
looked up. So a term like "jane doe" or "jane@example.com" or "100000001" matches.

Usage:
  check_public_safety.py [--root DIR]               scan git-tracked files, exit 1 on hits
  check_public_safety.py add TERM [TERM...]         add terms (stored only as keyed hashes)
  check_public_safety.py add --from FILE            add the terms of FILE, one per line ("-": stdin)
  check_public_safety.py hash TERM                  print the keyed hash of one term
"""
import argparse
import fnmatch
import hashlib
import hmac
import os
import re
import subprocess
import sys

MAX_WORDS = 4
MAX_BYTES = 8 * 1024 * 1024
WORD = re.compile(r"\w+", re.UNICODE)
DOTTED = re.compile(r"[\w+-]+(?:[.@/][\w+-]+)+", re.UNICODE)
LIST = "deny.hmac"
KEY_CHECK = b"public-safety key check"


class BadKey(Exception):
    pass


def norm(term: str) -> str:
    return " ".join(WORD.findall(term.lower())) if not DOTTED.fullmatch(term.strip().lower()) else term.strip().lower()


def read_key(key_file=None):
    """The key as bytes, or None when none is configured. A configured but malformed key raises."""
    raw = os.environ.get("PUBLIC_SAFETY_KEY", "").strip()
    src = "PUBLIC_SAFETY_KEY"
    path = key_file or os.environ.get("PUBLIC_SAFETY_KEY_FILE", "").strip()
    if not raw and path:
        src = path
        try:
            with open(path, encoding="ascii") as f:
                raw = f.read().strip()
        except OSError as e:
            raise BadKey(f"cannot read the key file {path}: {e.strerror}")
    if not raw:
        return None
    try:
        key = bytes.fromhex(raw)
    except ValueError:
        raise BadKey(f"the key in {src} is not hex")
    if len(key) < 32:
        raise BadKey(f"the key in {src} is {len(key)} bytes; it must be at least 32")
    return key


def key_id(key: bytes) -> str:
    return hmac.new(key, KEY_CHECK, hashlib.sha256).hexdigest()[:16]


class Hasher:
    def __init__(self, key: bytes):
        self.base = hmac.new(key, digestmod=hashlib.sha256)

    def __call__(self, cand: str) -> str:
        m = self.base.copy()
        m.update(cand.encode())
        return m.hexdigest()


def load(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [l.strip() for l in f if l.strip() and not l.lstrip().startswith("#")]


def load_list(path):
    """(key id or None, set of hashes)."""
    kid, hashes = None, set()
    for line in load(path):
        if line.startswith("key-id "):
            kid = line.split(None, 1)[1].strip()
        else:
            hashes.add(line)
    return kid, hashes


def candidates(line: str):
    low = line.lower()
    for m in DOTTED.finditer(low):
        tok = m.group(0)
        yield tok, tok
        # sub-pieces of a dotted token: "a.b.c" -> "a.b.c", "b.c" (domains), local part of emails
        parts = re.split(r"([.@/])", tok)
        for i in range(2, len(parts), 2):
            sub = "".join(parts[i:])
            if sub.count(".") or sub.count("@"):
                yield sub, sub
    words = WORD.findall(low)
    for i in range(len(words)):
        for n in range(1, MAX_WORDS + 1):
            if i + n > len(words):
                break
            g = " ".join(words[i:i + n])
            yield g, g


def tracked(root):
    out = subprocess.run(["git", "-C", root, "ls-files", "-z"], capture_output=True, check=True).stdout
    return [p for p in out.decode().split("\0") if p]


def no_key_notice():
    print("public-safety: no key (PUBLIC_SAFETY_KEY or PUBLIC_SAFETY_KEY_FILE), so the private-term check "
          "did NOT run. It needs the owner's key; the owner's CI runs it on every push.", file=sys.stderr)


def scan(root, key):
    sd = os.path.join(root, ".public-safety")
    kid, deny = load_list(os.path.join(sd, LIST))
    allow = load(os.path.join(sd, "allow"))
    if not deny:
        print("public-safety: empty deny list", file=sys.stderr)
        return 0
    if kid != key_id(key):
        print(f"public-safety: the key does not match .public-safety/{LIST} (key-id {kid}); "
              "it was built with another key", file=sys.stderr)
        return 2
    h = Hasher(key)
    hits = 0
    files = tracked(root)
    for rel in files:
        if rel.startswith(".public-safety/") or any(fnmatch.fnmatch(rel, g) for g in allow):
            continue
        path = os.path.join(root, rel)
        if os.path.islink(path) or not os.path.isfile(path) or os.path.getsize(path) > MAX_BYTES:
            continue
        with open(path, "rb") as f:
            data = f.read()
        if b"\0" in data[:8192]:
            continue  # binary; images are reviewed by hand
        for no, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            for shown, cand in candidates(line):
                if h(cand) in deny:
                    print(f"{rel}:{no}: private term {shown!r}")
                    hits += 1
                    break
    # file names too
    for rel in files:
        for shown, cand in candidates(rel.replace("/", " ").replace("_", " ").replace("-", " ")):
            if h(cand) in deny and not any(fnmatch.fnmatch(rel, g) for g in allow):
                print(f"{rel}: private term in path {shown!r}")
                hits += 1
                break
    if hits:
        print(f"public-safety: {hits} hit(s). Replace with invented data, or (only if truly public) "
              f"allow the path in .public-safety/allow.", file=sys.stderr)
    else:
        print(f"public-safety: clean ({len(files)} files, {len(deny)} terms)", file=sys.stderr)
    return 1 if hits else 0


def add(root, key, terms):
    p = os.path.join(root, ".public-safety", LIST)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    kid, cur = load_list(p)
    if cur and kid != key_id(key):
        print(f"public-safety: .public-safety/{LIST} was built with another key (key-id {kid})", file=sys.stderr)
        return 2
    h = Hasher(key)
    cur |= {h(norm(t)) for t in terms if norm(t)}
    with open(p, "w", encoding="utf-8") as f:
        f.write("# HMAC-SHA256 of normalised private terms under the owner's key (scripts/check_public_safety.py).\n"
                "# Add with: check_public_safety.py add TERM\n")
        f.write(f"key-id {key_id(key)}\n")
        f.writelines(x + "\n" for x in sorted(cur))
    print(f"{len(cur)} terms")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="check", choices=["check", "add", "hash"])
    ap.add_argument("terms", nargs="*")
    ap.add_argument("--root", default=".")
    ap.add_argument("--key-file", help="file holding the key as hex (else env PUBLIC_SAFETY_KEY[_FILE])")
    ap.add_argument("--from", dest="from_file", help="add: read the terms from this file, one per line")
    a = ap.parse_args()
    try:
        key = read_key(a.key_file)
    except BadKey as e:
        print(f"public-safety: {e}", file=sys.stderr)
        return 2
    if key is None:
        no_key_notice()
        if a.cmd != "check" or os.environ.get("PUBLIC_SAFETY_REQUIRE_KEY") == "1":
            print("public-safety: a key is required here", file=sys.stderr)
            return 2
        return 0
    if a.cmd == "hash":
        h = Hasher(key)
        for t in a.terms:
            print(h(norm(t)))
        return 0
    if a.cmd == "add":
        terms = list(a.terms)
        if a.from_file:
            f = sys.stdin if a.from_file == "-" else open(a.from_file, encoding="utf-8")
            with f:
                terms += [l.strip() for l in f if l.strip() and not l.lstrip().startswith("#")]
        return add(os.path.abspath(a.root), key, terms)
    return scan(os.path.abspath(a.root), key)


if __name__ == "__main__":
    sys.exit(main())
