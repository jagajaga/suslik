# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/canonical.py, the body canonical form (docs/CIRCLES.md §8.2; §16.3 "Hidden data"): owner-written bodies,
statements and quotes may carry nothing the owner did not see. Every case is in frontdesk/vectors/canonical.json, which
the apps check themselves against. Invented text only."""
import json
import os
import random
import subprocess
import sys

import pytest

import canonical as CN

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VEC = json.load(open(os.path.join(ROOT, "frontdesk", "vectors", "canonical.json"), encoding="utf-8"))


@pytest.mark.parametrize("case", VEC["passes"], ids=[c["why"] for c in VEC["passes"]])
def test_passes(case):
    out = CN.canonical(case["in"], case["langs"])
    assert out == case["out"]
    assert CN.body_sha256(out) == case["body_sha256"]
    assert CN.canonical(out, case["langs"]) == out          # the form is a fixed point
    assert CN.is_canonical(out, case["langs"])


@pytest.mark.parametrize("case", VEC["refusals"], ids=[f"{c['code']} {c['char']}" for c in VEC["refusals"]])
def test_refusals_name_the_character(case):
    with pytest.raises(CN.Refused) as e:
        CN.canonical(case["in"], case["langs"])
    assert e.value.as_dict() == {"code": case["code"], "char": case["char"]}
    if case["char"]:
        assert case["char"] in str(e.value)                 # "U+200B ZERO WIDTH SPACE"


PROSE = ("Info:soon", "Platform:3", "Info:", "Info:)", "Info:.", "Info:,", "Go:now", "Data:none", "News:none",
         "Session:2 is fine", "meet at:10")
LINKS = ("https://x.example", "mailto:a@b.example", "tel:+15550100", "javascript:alert(1)", "data:text/html,x",
         "\uff48\uff54\uff54\uff50\uff53\uff1a\uff0f\uff0fx", "\uff54\uff45\uff4c\uff1a\uff0b\uff11\uff15\uff15\uff15",
         "\uff4d\uff41\uff49\uff4c\uff54\uff4f\uff1a\uff41\uff20\uff42", "\uff44\uff41\uff54\uff41\uff1a\uff54\uff45\uff58\uff54\uff0f\uff48\uff54\uff4d\uff4c,x")


@pytest.mark.parametrize("text", PROSE)
def test_a_word_and_a_colon_is_prose(text):
    """A registered scheme's name, a colon and an ordinary word, number, end of text or closing punctuation is not a
    link: only a scheme apps open as it stands, or one whose part has a link's marks, is."""
    assert CN.canonical(text, ("en",)) == text


@pytest.mark.parametrize("text", LINKS)
def test_a_real_link_is_refused(text):
    with pytest.raises(CN.Refused) as e:
        CN.canonical(text, ("en",))
    assert e.value.code == "url"


def test_every_scheme_apps_open_is_a_link_before_a_plain_word():
    """`opens` in the pinned scheme data is what the rule reads: each of its schemes before a plain word is a link,
    while a registered scheme outside it before the same word is prose."""
    with open(os.path.join(ROOT, "frontdesk", "unicode", "uri-schemes.json"), encoding="utf-8") as f:
        data = json.load(f)
    assert {"tel", "sms", "geo", "tg"} <= set(data["opens"]) and data["opens_source"]
    for name in data["opens"]:
        with pytest.raises(CN.Refused):
            CN.canonical(f"see {name}:dana", ("en",))
    assert CN.canonical("see info:dana", ("en",)) == "see info:dana"


def test_the_vectors_are_what_the_code_makes():
    r = subprocess.run([sys.executable, os.path.join(ROOT, "frontdesk", "make_release_vectors.py"), "--check"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_unicode_table_is_what_the_pinned_files_make():
    """The table records each source file's pinned hash, and the generator refuses any other file."""
    d = json.load(open(os.path.join(ROOT, "frontdesk", "unicode", f"ucd-{CN.UNICODE}.json"), encoding="utf-8"))
    sys.path.insert(0, os.path.join(ROOT, "frontdesk"))
    import make_unicode
    assert d["unicode"] == make_unicode.VERSION == CN.UNICODE
    assert {n: s["sha256"] for n, s in d["sources"].items()} == {n: h for n, (_, h) in make_unicode.SOURCES.items()}


def test_every_hidden_character_class_is_refused_outside_emoji():
    """§16.3 Hidden data: zero-width, tag, bidi and variation-selector characters, anywhere in a word."""
    for ch in ("​", "‌", "‍", "⁠", "﻿", "؜", "‎", "‏", "‪", "⁩",
               "\U000E0020", "\U000E007F", "︀", "︎", "\U000E01EF", "᠋", "ᅟ", "ﾠ"):
        for text in (f"a{ch}b", f"{ch}ab", f"ab{ch}"):
            with pytest.raises(CN.Refused):
                CN.canonical(text, ["en"])


def test_a_zwj_outside_a_standard_sequence_is_refused():
    with pytest.raises(CN.Refused) as e:
        CN.canonical("\U0001F468‍\U0001F4BB‍x", ["en"])     # a real sequence, then a ZWJ joining a letter
    assert e.value.code == "format"
    with pytest.raises(CN.Refused):
        CN.canonical("\U0001F600‍\U0001F600", ["en"])            # not a sequence Unicode defines


def test_lone_surrogates_are_refused():
    with pytest.raises(CN.Refused) as e:
        CN.canonical("a\ud800b", ["en"])
    assert e.value.code == "surrogate"


def test_scripts_come_from_the_language_packs():
    assert CN.canonical("Привет", ["ru"]) == "Привет"
    assert CN.canonical("Привет", ["en", "ru-RU"]) == "Привет"
    with pytest.raises(CN.Refused):
        CN.canonical("Привет", ["en", "xx"])                       # no pack: no extra script


def _random_text(rng: random.Random) -> str:
    pool = ["a", "Z", " ", "\n", "\t", "1", ".", ",", "é", "é", "П", "​", "‮", "️", "\U0001F600",
            "\U0001F1F5", "\U0001F1F9", "‍", "\U0001F468", "\U000E0041", "", "/", ":", "w", "c", "o", "m"]
    return "".join(rng.choice(pool) for _ in range(rng.randint(0, 24)))


def test_property_idempotent_and_fail_closed():
    """Whatever passes is a fixed point and holds no character of a refused class outside a standard sequence."""
    rng = random.Random(7)
    hidden = {"​", "‮", "\U000E0041", ""}
    for _ in range(4000):
        t = _random_text(rng)
        try:
            out = CN.canonical(t, ["en", "ru"])
        except CN.Refused:
            continue
        assert CN.canonical(out, ["en", "ru"]) == out
        assert not hidden & set(out)
        assert "  " not in out and not out.startswith(" ") and "\t" not in out
