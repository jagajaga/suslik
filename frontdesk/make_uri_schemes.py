# SPDX-License-Identifier: AGPL-3.0-only
"""Writes frontdesk/unicode/uri-schemes.json, the URI schemes the body canonical form refuses before a non-space
(frontdesk/canonical.py, PROTOCOL.md §11). The names come from IANA's registry of URI schemes, pinned below by the
SHA-256 of the CSV as fetched, plus the few unregistered schemes apps still open (EXTRA). Nothing is typed by hand
but EXTRA, and the file's own `opens` (the schemes apps open from `name:x` alone, with `opens_source` naming where
they come from), which is not IANA's and is carried over from the file as it stands.

    python3 frontdesk/make_uri_schemes.py [--src FILE]   FILE is uri-schemes-1.csv (else it is fetched and checked)

IANA adds schemes over time; moving the pin is a deliberate change: fetch, check the new names, update SHA256.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import urllib.request

URL = "https://www.iana.org/assignments/uri-schemes/uri-schemes-1.csv"
SHA256 = "33bac6c59cdbd462f01f644373dd2110260bb3f501f9cd0c4e582c5fa25e1144"     # fetched 2026-12-14
EXTRA = ("javascript", "vbscript", "tg")       # opened by browsers and apps, never registered
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "unicode", "uri-schemes.json")


def schemes(raw: bytes) -> dict:
    got = hashlib.sha256(raw).hexdigest()
    if got != SHA256:
        raise SystemExit(f"uri-schemes-1.csv: sha256 {got} is not the pinned {SHA256}")
    rows = csv.DictReader(io.StringIO(raw.decode("utf-8")))
    names = {r["URI Scheme"].split(" ")[0].lower() for r in rows} | set(EXTRA)
    bad = [n for n in names if not re.fullmatch(r"[a-z][a-z0-9+.\-]*", n)]
    if bad:
        raise SystemExit(f"not a scheme name: {bad}")
    try:
        with open(OUT, encoding="utf-8") as f:
            kept = {k: v for k, v in json.load(f).items() if k in ("opens", "opens_source")}
    except FileNotFoundError:
        kept = {}
    return {"source": URL, "sha256": SHA256, "extra": list(EXTRA), "schemes": sorted(names), **kept}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src")
    a = ap.parse_args()
    if a.src:
        with open(a.src, "rb") as f:
            raw = f.read()
    else:
        with urllib.request.urlopen(URL, timeout=60) as r:  # noqa: S310 (a pinned https URL)
            raw = r.read()
    out = schemes(raw)                            # checked before the file is opened for writing
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=0, sort_keys=True)
        f.write("\n")
    print("wrote", OUT)


if __name__ == "__main__":
    main()
