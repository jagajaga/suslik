#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Fail when tracked files contain private terms (people, ids, emails, hosts).

The deny list is stored as SHA-256 hashes so the list itself leaks nothing:
  .public-safety/deny.sha256   one lowercase hex hash per line (comments with #)
  .public-safety/allow         path globs that may contain listed terms (LICENSE, NOTICE...)

Each file is lowercased and split into words (Unicode letters/digits/_) and into
dotted tokens (emails, hostnames, paths pieces). Every word, every run of up to
four consecutive words joined by one space, and every dotted token is hashed and
looked up. So a term like "jane doe" or "jane@example.com" or "100000001" matches.

Usage:
  check_public_safety.py [--root DIR]           scan git-tracked files, exit 1 on hits
  check_public_safety.py add TERM [TERM...]     add terms (stored only as hashes)
  check_public_safety.py hash TERM              print the hash of one term
"""
import argparse
import fnmatch
import hashlib
import os
import re
import subprocess
import sys

MAX_WORDS = 4
MAX_BYTES = 8 * 1024 * 1024
WORD = re.compile(r"\w+", re.UNICODE)
DOTTED = re.compile(r"[\w+-]+(?:[.@/][\w+-]+)+", re.UNICODE)


def norm(term: str) -> str:
    return " ".join(WORD.findall(term.lower())) if not DOTTED.fullmatch(term.strip().lower()) else term.strip().lower()


def h(term: str) -> str:
    return hashlib.sha256(norm(term).encode()).hexdigest()


def load(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [l.strip() for l in f if l.strip() and not l.lstrip().startswith("#")]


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


def scan(root):
    sd = os.path.join(root, ".public-safety")
    deny = set(load(os.path.join(sd, "deny.sha256")))
    allow = load(os.path.join(sd, "allow"))
    if not deny:
        print("public-safety: empty deny list", file=sys.stderr)
        return 0
    hits = 0
    for rel in tracked(root):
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
                if hashlib.sha256(cand.encode()).hexdigest() in deny:
                    print(f"{rel}:{no}: private term {shown!r}")
                    hits += 1
                    break
    # file names too
    for rel in tracked(root):
        for shown, cand in candidates(rel.replace("/", " ").replace("_", " ").replace("-", " ")):
            if hashlib.sha256(cand.encode()).hexdigest() in deny and not any(fnmatch.fnmatch(rel, g) for g in allow):
                print(f"{rel}: private term in path {shown!r}")
                hits += 1
                break
    if hits:
        print(f"public-safety: {hits} hit(s). Replace with invented data, or (only if truly public) "
              f"allow the path in .public-safety/allow.", file=sys.stderr)
    return 1 if hits else 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="check", choices=["check", "add", "hash"])
    ap.add_argument("terms", nargs="*")
    ap.add_argument("--root", default=".")
    a = ap.parse_args()
    if a.cmd == "hash":
        for t in a.terms:
            print(h(t))
        return 0
    if a.cmd == "add":
        p = os.path.join(a.root, ".public-safety", "deny.sha256")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        cur = set(load(p)) | {h(t) for t in a.terms if norm(t)}
        with open(p, "w", encoding="utf-8") as f:
            f.write("# sha256 of lowercased private terms; add with: check_public_safety.py add TERM\n")
            f.writelines(x + "\n" for x in sorted(cur))
        print(f"{len(cur)} terms")
        return 0
    return scan(os.path.abspath(a.root))


if __name__ == "__main__":
    sys.exit(main())
