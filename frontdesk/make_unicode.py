# SPDX-License-Identifier: AGPL-3.0-only
"""Writes frontdesk/unicode/ucd-<version>.json, the Unicode data the body canonical form reads (frontdesk/canonical.py,
docs/CIRCLES.md §8.2). Nothing in it is typed by hand: every range and sequence comes from Unicode's own files, pinned
below by version and SHA-256, and the output records both.

    python3 frontdesk/make_unicode.py [--src DIR]     DIR holds the files below (else they are fetched and checked)

Unicode 14.0 is pinned because it is the oldest version the supported Pythons carry (3.11's unicodedata), so NFC
gives the same bytes on every runtime for every character the form lets through: Unicode's normalisation stability
policy fixes the NFC of an assigned character for all later versions, and characters assigned after 14.0 are refused
as unassigned. Moving the pin means moving the Python floor and regenerating the vectors.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import urllib.request

VERSION = "14.0.0"
EMOJI_VERSION = "14.0"
BASE = "https://www.unicode.org/Public/"
# file name -> (path under BASE, sha256 of the file as published)
SOURCES = {
    "DerivedGeneralCategory.txt": (f"{VERSION}/ucd/extracted/DerivedGeneralCategory.txt",
                                   "cde679c8461976ed40d7edf61ae98cbb947540831f06f5bc7da7decbf91a1420"),
    "Scripts.txt": (f"{VERSION}/ucd/Scripts.txt", "52db475c4ec445e73b0b16915448c357614946ad7062843c563e00d7535c6510"),
    "ScriptExtensions.txt": (f"{VERSION}/ucd/ScriptExtensions.txt",
                             "d37eedf63ff9c48bac863d5f76862373d6cf5269fd21253d499e2430d638c01d"),
    "PropertyValueAliases.txt": (f"{VERSION}/ucd/PropertyValueAliases.txt",
                                 "eb755757e20b72b330b2948df3cf2ff7adb0e31bb060140dc09dafb132ace2cd"),
    "PropList.txt": (f"{VERSION}/ucd/PropList.txt", "6bddfdb850417a5bee6deff19290fd1b138589909afb50f5a049f343bf2c6722"),
    "DerivedCoreProperties.txt": (f"{VERSION}/ucd/DerivedCoreProperties.txt",
                                  "e3eddd7d469cd1b0feed7528defad1a1cc7c6a9ceb0ae4446a6d10921ed2e7bc"),
    "emoji-sequences.txt": (f"emoji/{EMOJI_VERSION}/emoji-sequences.txt",
                            "5432b76b57de3f6458ce0ffb91256c7427b3985ab3bc2398a5ae8c2a8bbc9d26"),
    "emoji-zwj-sequences.txt": (f"emoji/{EMOJI_VERSION}/emoji-zwj-sequences.txt",
                                "bd2a7bd4ad4d50104054923ed406c5904fe587177295a84c67ec665d80921a68"),
    "emoji-variation-sequences.txt": (f"{VERSION}/ucd/emoji/emoji-variation-sequences.txt",
                                      "91046b7412183c092440667d9392baa9b53ae9488a185cacddfd80370c461e4a"),
}
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "unicode", f"ucd-{VERSION}.json")


def _fetch(name: str, src: str | None) -> str:
    path, want = SOURCES[name]
    if src:
        with open(os.path.join(src, name), "rb") as f:
            raw = f.read()
    else:
        with urllib.request.urlopen(BASE + path, timeout=60) as r:  # noqa: S310 (a pinned https URL)
            raw = r.read()
    got = hashlib.sha256(raw).hexdigest()
    if got != want:
        raise SystemExit(f"{name}: sha256 {got} is not the pinned {want}")
    return raw.decode("utf-8")


def _rows(text: str):
    """(first, last, [fields]) per data line of a UCD file."""
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        fields = [f.strip() for f in line.split(";")]
        cps = fields[0]
        if ".." in cps:
            a, b = cps.split("..")
            yield int(a, 16), int(b, 16), fields[1:]
        else:
            yield int(cps, 16), int(cps, 16), fields[1:]


def _merge(rows):
    """Sorted [first, last, value] with adjacent equal values joined."""
    out = []
    for a, b, v in sorted(rows):
        if out and out[-1][1] + 1 == a and out[-1][2] == v:
            out[-1][1] = b
        else:
            out.append([a, b, v])
    return out


def _ranges(rows):
    out = []
    for a, b in sorted(rows):
        if out and out[-1][1] + 1 >= a:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def build(src: str | None) -> dict:
    t = {n: _fetch(n, src) for n in SOURCES}
    if f"{VERSION}" not in t["DerivedGeneralCategory.txt"].splitlines()[0]:
        raise SystemExit("DerivedGeneralCategory.txt is not the pinned version")
    gc = _merge((a, b, f[0]) for a, b, f in _rows(t["DerivedGeneralCategory.txt"]) if f[0] != "Cn")
    short = {}
    for line in t["PropertyValueAliases.txt"].splitlines():
        m = re.match(r"^sc\s*;\s*(\w+)\s*;\s*(\w+)", line)
        if m:
            short[m.group(1)] = m.group(2)
    sc = _merge((a, b, f[0]) for a, b, f in _rows(t["Scripts.txt"]))
    scx = _merge((a, b, " ".join(sorted(short[s] for s in f[0].split())))
                 for a, b, f in _rows(t["ScriptExtensions.txt"]))
    props = {}
    for name in ("PropList.txt", "DerivedCoreProperties.txt"):
        for a, b, f in _rows(t[name]):
            props.setdefault(f[0], []).append((a, b))
    seqs = set()
    for name in ("emoji-sequences.txt", "emoji-zwj-sequences.txt", "emoji-variation-sequences.txt"):
        for line in t[name].splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            cps = line.split(";")[0].strip()
            if ".." in cps:
                continue                                  # ranges of single code points: judged one by one
            seq = tuple(int(x, 16) for x in cps.split())
            if len(seq) > 1:
                seqs.add(seq)
    return {
        "unicode": VERSION, "emoji": EMOJI_VERSION,
        "sources": {n: {"url": BASE + p, "sha256": h} for n, (p, h) in SOURCES.items()},
        "gc": gc,
        "script": sc,
        "scx": [[a, b, v.split()] for a, b, v in scx],
        "white_space": _ranges(props["White_Space"]),
        "bidi_control": _ranges(props["Bidi_Control"]),
        "variation_selector": _ranges(props["Variation_Selector"]),
        "default_ignorable": _ranges(props["Default_Ignorable_Code_Point"]),
        "regional_indicator": _ranges(props["Regional_Indicator"]),
        "emoji_sequences": sorted(" ".join(f"{c:04X}" for c in s) for s in seqs),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", help="a directory holding the pinned files (else they are fetched)")
    ap.add_argument("--check", action="store_true", help="exit 1 if the checked-in file differs")
    a = ap.parse_args()
    data = json.dumps(build(a.src), ensure_ascii=True, separators=(",", ":"), sort_keys=True) + "\n"
    if a.check:
        with open(OUT, encoding="utf-8") as f:
            raise SystemExit(0 if f.read() == data else 1)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(data)
    print(OUT, len(data))


if __name__ == "__main__":
    main()
