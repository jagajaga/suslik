# SPDX-License-Identifier: AGPL-3.0-only
"""Writes the release path's shared vectors: frontdesk/vectors/canonical.json (the body canonical form),
render.json (template bodies, byte for byte), sender-checks.json (what a sender accepts and refuses) and
askers-fold.json (the askers chain's fold every reader shares), approvers-fold.json (the approvers chain's
72-hour rules every chain reader applies), hisdays.json (the day signer's his-days statement as the senders check it)
and ticks.json (a circle's ticks and the records they sign, by frontdesk/circle_parts.json).

    python3 frontdesk/make_release_vectors.py [--check]

Every implementation (the apps, the asker page, federation's Rust port) checks itself against these files;
tests/test_frontdesk_release_vectors.py keeps them equal to the Python reference. All names and values are invented.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import canonical as CN  # noqa: E402

VEC = os.path.join(HERE, "vectors")

# (input, langs) that must come out in canonical form, with why
CANONICAL_PASSES = [
    ("  Hello,\tworld!  ", ["en"], "whitespace runs collapse to one space; ends trimmed"),
    ("Line one\r\n\r\nLine two\nthree", ["en"], "two line breaks make a blank line, one a line break"),
    ("Café at 9", ["en"], "NFC composes"),
    ("a b c", ["en"], "every White_Space character is a space"),
    ("Family \U0001F468‍\U0001F469‍\U0001F467 time", ["en"], "a ZWJ emoji sequence passes whole"),
    ("Flag \U0001F1F5\U0001F1F9 and ❤️", ["en"], "a flag and an emoji presentation sequence"),
    ("Keycap 1️⃣ and \U0001F44D\U0001F3FD", ["en"], "a keycap and a skin-tone modifier sequence"),
    ("\U0001F3F4\U000E0067\U000E0062\U000E0073\U000E0063\U000E0074\U000E007F", ["en"],
     "a tag sequence passes whole"),
    ("\u041f\u0440\u0438\u0432\u0435\u0442, Dana", ["ru", "en"], "the asker's script plus Latin"),
    ("e.g. 3.5 km at 09:30, i.e. soon", ["en"], "abbreviations and decimals are not host names"),
    ("The data: see below. Tel: 555 0100", ["en"], "a word and a colon is not a scheme"),
    ("Price €20, ½ off №5", ["en"], "currency, fractions and symbols are Common"),
    ("\U0001FAE0 melting", ["en"], "an emoji of Unicode 14.0"),
    ("Sí, mañana", ["en"], "Latin with diacritics is always allowed"),
    ("The hotel: fine.", ["en"], "a scheme name inside a word is no scheme"),
    ("Ratio 2:1 at 10:30. Note:soon", ["en"], "a word and a colon is no scheme unless it forms a link"),
    ("Info:soon", ["en"], "a registered scheme before a plain word is prose"),
    ("Platform:3", ["en"], "a word, a colon and a number is prose"),
    ("Info:", ["en"], "a colon at the end of the text is prose"),
    ("(Info:)", ["en"], "a colon before a closing bracket is prose"),
    ("Info:.", ["en"], "a colon before a full stop is prose"),
    ("Info:, then", ["en"], "a colon before a comma is prose"),
    ("Go:now", ["en"], "a registered scheme before a plain word is prose"),
    ("Data:none", ["en"], "data: is a link only with a media type"),
    ("News:none", ["en"], "news: is a link only with a group or an address"),
    ("Session:2 is fine", ["en"], "a number after a colon is prose"),
    ("meet at:10", ["en"], "a time after a colon is prose"),
    ("Info:)", ["en"], "a colon before a closing bracket is prose"),
    ("Info:,", ["en"], "a colon before a comma is prose"),
    ("Is it Info:?", ["en"], "a question mark ending the sentence is no query"),
    ("Ask by tel:.", ["en"], "a scheme apps open is no link with nothing after its colon"),
]

# (input, langs, code, the offending character as U+XXXX)
CANONICAL_REFUSALS = [
    ("a​b", ["en"], "format", "U+200B"),
    ("a‮b", ["en"], "bidi", "U+202E"),
    ("a⁦b", ["en"], "bidi", "U+2066"),
    ("a\U000E0041b", ["en"], "tag", "U+E0041"),
    ("a️b", ["en"], "variation_selector", "U+FE0F"),
    ("a\U000E0100b", ["en"], "variation_selector", "U+E0100"),
    ("a", ["en"], "private_use", "U+E000"),
    ("a\u0007b", ["en"], "control", "U+0007"),
    ("aㅤb", ["en"], "default_ignorable", "U+3164"),
    ("a͏b", ["en"], "default_ignorable", "U+034F"),
    ("shaking \U0001FAE8", ["en"], "unassigned", "U+1FAE8"),
    ("a͸b", ["en"], "unassigned", "U+0378"),
    ("\u041f\u0440\u0438\u0432\u0435\u0442", ["en"], "script", "U+041F"),
    ("p\u0430ypal", ["en", "ru"], "mixed_script", "U+0430"),   # a Cyrillic "a"
    ("\U0001D41A bold", ["en"], "script", "U+1D41A"),
    ("1１", ["en"], "mixed_digits", "U+FF11"),
    ("x̀́̂̃̄", ["en"], "marks", "U+0304"),
    ("x́́", ["en"], "marks", "U+0301"),
    ("lone \U0001F1F5 here", ["en"], "emoji_sequence", "U+1F1F5"),
    ("see example.com", ["en"], "url", "U+002E"),
    ("go https://x", ["en"], "url", "U+0068"),
    ("www.x", ["en"], "url", "U+0077"),
    ("at 10.0.0.1", ["en"], "url", "U+0031"),
    ("see example\uff0ecom", ["en"], "url", "U+FF0E"),
    ("see example\u2024com", ["en"], "url", "U+2024"),
    ("go https\uff1a\uff0f\uff0fx", ["en"], "url", "U+0068"),
    ("write to mailto:dana", ["en"], "url", "U+006D"),
    ("call tel:+15550100", ["en"], "url", "U+0074"),
    ("call Tel:5550100", ["en"], "url", "U+0054"),
    ("text sms:+15550100", ["en"], "url", "U+0073"),
    ("ring callto:dana", ["en"], "url", "U+0063"),
    ("face facetime:dana", ["en"], "url", "U+0066"),
    ("at geo:0,0", ["en"], "url", "U+0067"),
    ("ring skype:dana", ["en"], "url", "U+0073"),
    ("chat tg:resolve", ["en"], "url", "U+0074"),
    ("pay bitcoin:abc", ["en"], "url", "U+0062"),
    ("chat ｔｇ：resolve", ["en"], "url", "U+FF54"),
    ("run javascript:alert", ["en"], "url", "U+006A"),
    ("write to mailto: dana", ["en"], "url", "U+006D"),
    ("run javascript: alert", ["en"], "url", "U+006A"),
    ("open file:/etc/hosts", ["en"], "url", "U+0066"),
    ("see data:text/plain,hi", ["en"], "url", "U+0064"),
    ("mail mailto:a@b", ["en"], "url", "U+006D"),
    ("run javascript:alert(1)", ["en"], "url", "U+006A"),
    ("see data:text/html,x", ["en"], "url", "U+0064"),
    ("mail ｍａｉｌｔｏ：ａ＠ｂ", ["en"], "url", "U+FF4D"),
    ("call ｔｅｌ：＋１５５５０１００", ["en"], "url", "U+FF54"),
    ("see ｄａｔａ：ｔｅｘｔ／ｈｔｍｌ,x", ["en"], "url", "U+FF44"),
    ("go ｈｔｔｐｓ：／／x.example", ["en"], "url", "U+FF48"),
    ("read news:a@b", ["en"], "url", "U+006E"),
    ("see info:ddc/x", ["en"], "url", "U+0069"),
    ("go https://x.example", ["en"], "url", "U+0068"),
    ("x\u0301\u0300\u0301", ["en"], "marks", "U+0301"),
    ("\u00e1\u0300\u0301", ["en"], "marks", "U+0301"),
    (" \n\t ", ["en"], "empty", ""),
    ("x" * (CN.MAX_CHARS + 1), ["en"], "too_long", ""),
]


def canonical_vectors() -> dict:
    passes = []
    for text, langs, why in CANONICAL_PASSES:
        out = CN.canonical(text, langs)
        passes.append({"in": text, "langs": langs, "out": out, "body_sha256": CN.body_sha256(out), "why": why})
    refusals = []
    for text, langs, code, char in CANONICAL_REFUSALS:
        try:
            CN.canonical(text, langs)
        except CN.Refused as e:
            got = e.as_dict()
            if (got["code"], got["char"]) != (code, char):
                raise SystemExit(f"canonical refusal of {text[:20]!r}: got {got}, want {code} {char}")
            refusals.append({"in": text, "langs": langs, "code": code, "char": char})
            continue
        raise SystemExit(f"canonical passed {text[:20]!r}, which must be refused")
    return {"about": "frontdesk/canonical.py: in -> out, or refused with a code naming the character. Unicode "
                     f"{CN.UNICODE} (frontdesk/unicode/), form version {CN.VERSION}. body_sha256 = dhash({{text: out}}) (PROTOCOL.md §1, §10). "
                     "The scripts allowed are Latin plus each language pack's `scripts`.",
            "unicode": CN.UNICODE, "version": CN.VERSION, "passes": passes, "refusals": refusals}


def all_vectors() -> dict:
    out = {"canonical.json": canonical_vectors()}
    try:
        import release_vectors
        import ticks
    except ImportError:
        return out
    out.update(release_vectors.vectors())
    out.update(ticks.vectors())
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    bad = []
    for name, v in all_vectors().items():
        data = json.dumps(v, ensure_ascii=True, indent=1, sort_keys=True) + "\n"
        path = os.path.join(VEC, name)
        if a.check:
            with open(path, encoding="utf-8") as f:
                if f.read() != data:
                    bad.append(name)
        else:
            with open(path, "w", encoding="utf-8") as f:
                f.write(data)
    if bad:
        raise SystemExit(f"vectors differ: {bad}")


if __name__ == "__main__":
    main()
