# SPDX-License-Identifier: AGPL-3.0-only
"""The canonical form of a body (docs/CIRCLES.md §8.2; frontdesk/PROTOCOL.md §11).

The server canonicalises, the app re-hashes and shows exactly that text, and the sender checks it again, so an
owner-written body, a statement or a quote cannot carry anything the owner did not see. canonical(text, langs):

1. refuses lone surrogates and code points unassigned in the pinned Unicode version (14.0, frontdesk/unicode/);
2. normalises to NFC;
3. collapses whitespace: a run of White_Space becomes one space, or one line break if it holds one, or a blank line if
   it holds two; lines are trimmed, and so is the whole;
4. walks the text, taking any standard emoji sequence (Unicode's emoji-sequences, emoji-zwj-sequences and
   emoji-variation-sequences) whole, and refuses, outside them: controls, format characters (bidi controls and tag
   characters named as such), private use, variation selectors, other default-ignorable code points, and regional
   indicators that are not a flag;
5. allows only the scripts of the given languages (each language pack names its scripts), plus Latin always; Common
   and Inherited characters pass (digits, punctuation, symbols, emoji) except Common letters, and a character with
   Script_Extensions passes if one of them is allowed;
6. per word (a run of letters, marks and digits), the UTS #39 mixed-script check over the augmented Script_Extensions,
   digits from one numbering system, and at most four combining marks on a letter, none twice, counting the marks a
   composed letter already carries (its NFD);
7. refuses URLs, looked for in the text folded by NFKC (and the ideographic full stops as "."), so fullwidth and
   other look-alike dots, colons and slashes count: a scheme and "//", "www.", a dot between a letter or digit and two
   letters (a host name), a dotted IPv4 address, `mailto:`, `javascript:` and `vbscript:` anywhere, and any
   registered URI scheme (IANA's registry, frontdesk/unicode/uri-schemes.json) whose colon a non-space follows:
   `tel:+1…`, `sms:…`, `geo:…`, `file:/…`, `data:text/…`;
8. refuses an empty text and one longer than MAX_CHARS code points.

A refusal raises Refused(code, char) and names the offending character ("U+200B ZERO WIDTH SPACE"). Every check is
from Unicode's data, IANA's scheme registry or the text's own structure; no word or character list is typed here.
"""
from __future__ import annotations

import bisect
import functools
import glob
import json
import os
import re
import unicodedata

VERSION = 1
HERE = os.path.dirname(os.path.abspath(__file__))
UNICODE = "14.0.0"
MAX_CHARS = 2000
MAX_MARKS = 4
LATIN = "Latin"
COMMON, INHERITED = "Common", "Inherited"
TAGS = (0xE0000, 0xE007F)                       # the Tags block


class Refused(ValueError):
    """The text is not in canonical form and cannot be made so. `code` is a protocol id; `char` the offending
    character (or "" for empty / too long)."""

    def __init__(self, code: str, char: str = "", word: str = ""):
        self.code, self.char, self.word = code, char, word
        super().__init__(f"{code}: {describe(char)}" if char else code)

    def as_dict(self) -> dict:
        return {"code": self.code, "char": f"U+{ord(self.char):04X}" if self.char else ""}


def describe(ch: str) -> str:
    """'U+200B ZERO WIDTH SPACE': how a refusal names a character."""
    if not ch:
        return ""
    name = unicodedata.name(ch, "") if _gc(ord(ch)) != "Cn" else ""
    return f"U+{ord(ch):04X}" + (f" {name}" if name else "")


# ------------------------------------------------------------------------------------------------ the pinned data

@functools.lru_cache(maxsize=1)
def _data() -> dict:
    with open(os.path.join(HERE, "unicode", f"ucd-{UNICODE}.json"), encoding="utf-8") as f:
        d = json.load(f)
    if d["unicode"] != UNICODE:
        raise RuntimeError("the Unicode data is not the pinned version")
    out = {"unicode": d["unicode"]}
    for k in ("gc", "script", "scx"):
        out[k] = ([r[0] for r in d[k]], d[k])
    for k in ("white_space", "bidi_control", "variation_selector", "default_ignorable", "regional_indicator"):
        out[k] = ([r[0] for r in d[k]], d[k])
    seqs: dict = {}
    for s in d["emoji_sequences"]:
        cps = "".join(chr(int(x, 16)) for x in s.split())
        seqs.setdefault(cps[0], set()).add(cps)
    out["emoji"] = {k: sorted(v, key=len, reverse=True) for k, v in seqs.items()}
    return out


def _lookup(table: str, cp: int):
    starts, rows = _data()[table]
    i = bisect.bisect_right(starts, cp) - 1
    if i >= 0 and rows[i][0] <= cp <= rows[i][1]:
        return rows[i][2] if len(rows[i]) > 2 else True
    return None


def _gc(cp: int) -> str:
    return _lookup("gc", cp) or "Cn"


def _script(cp: int) -> str:
    return _lookup("script", cp) or "Unknown"


def _scx(cp: int) -> frozenset:
    x = _lookup("scx", cp)
    return frozenset(x) if x else frozenset({_script(cp)})


def _is(prop: str, cp: int) -> bool:
    return bool(_lookup(prop, cp))


# UTS #39 §5.1: Han, Hiragana, Katakana, Hangul and Bopomofo are written together; the augmented sets name the
# writing systems that combine them (Han with Bopomofo, Japanese, Korean).
_AUGMENT = {"Han": ("Han_with_Bopomofo", "Japanese", "Korean"), "Hiragana": ("Japanese",),
            "Katakana": ("Japanese",), "Hangul": ("Korean",), "Bopomofo": ("Han_with_Bopomofo",)}


def _augmented(sx: frozenset) -> frozenset:
    out = set(sx)
    for s in sx:
        out.update(_AUGMENT.get(s, ()))
    return frozenset(out)


@functools.lru_cache(maxsize=64)
def scripts_for(langs: tuple) -> frozenset:
    """The scripts a body may use: each language pack's `scripts`, plus Latin. A language without a pack adds none."""
    out = {LATIN}
    for lang in langs:
        if not isinstance(lang, str) or not re.fullmatch(r"[a-z]{2,3}(-[A-Za-z0-9]{1,8})*", lang or ""):
            continue
        for cand in (lang, lang.split("-")[0]):
            path = os.path.join(HERE, "lang", f"{cand}.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    out.update(json.load(f).get("scripts", []))
                break
    return frozenset(out)


@functools.lru_cache(maxsize=1)
def packs() -> tuple:
    """Every language with a pack. For a text only the owner's drafter reads (a part row): his facts are in any of them,
    whatever language his front desk speaks; every other rule of the form holds."""
    return tuple(sorted(os.path.basename(p)[:-5] for p in glob.glob(os.path.join(HERE, "lang", "*.json"))))


# ------------------------------------------------------------------------------------------------ the form

_LINE_BREAKS = frozenset("\n\r\x0b\x0c\x85  ")


def _collapse(text: str) -> str:
    out: list[str] = []
    run: list[str] = []

    def flush():
        if run:
            breaks = sum(1 for i, c in enumerate(run) if c in _LINE_BREAKS
                         and not (c == "\n" and i and run[i - 1] == "\r"))
            out.append("\n\n" if breaks >= 2 else "\n" if breaks == 1 else " ")
            run.clear()

    for ch in text:
        if _is("white_space", ord(ch)):
            run.append(ch)
        else:
            flush()
            out.append(ch)
    flush()
    s = "".join(out)
    return "\n".join(line.strip(" ") for line in s.split("\n")).strip(" \n")


_URL = (
    re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://"),                    # a scheme
    re.compile(r"(?<![^\W_])www\.", re.IGNORECASE),                 # www.
    re.compile(r"(?<=[^\W_])\.(?=[^\W\d_]{2})"),                    # a host name: x.ab
    re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d])"),       # a dotted IPv4 address
    re.compile(r"(?<![^\W_])(?:mailto|javascript|vbscript):", re.IGNORECASE),   # these even before a space
)
_SCHEME_AT = re.compile(r"(?<![^\W_])(?=([A-Za-z][A-Za-z0-9+.\-]*):(\S*))")   # every `name:` and what follows it
_CLOSERS = ".,;:!?)]}>'\"\u00bb\u201d\u2019\u2026"     # sentence punctuation a scheme-specific part never ends with
_LINK_MARK = re.compile(r"[/@+%=?#&~\\]")                     # a path, user, number, escape, query or fragment


@functools.lru_cache(maxsize=1)
def _scheme_data() -> dict:
    with open(os.path.join(HERE, "unicode", "uri-schemes.json"), encoding="utf-8") as f:
        return json.load(f)


def _schemes() -> frozenset:
    """IANA's registered URI schemes and the few unregistered ones apps open (frontdesk/make_uri_schemes.py)."""
    return frozenset(_scheme_data()["schemes"])


def _opens() -> frozenset:
    """The schemes apps open from `name:x` alone, with no `//` (the data file's `opens`, and `opens_source` there)."""
    return frozenset(_scheme_data()["opens"])


def _links(name: str, rest: str, names: frozenset) -> bool:
    """`name:rest` (rest: the non-space run after the colon) is a link: some scheme-specific part is left once the
    sentence punctuation it ends with is set aside, and the scheme is one apps open as it stands (`tel:`, `sms:`,
    `geo:`, `tg:`), or it is registered and the part has a link's marks (`data:text/html`, `info:x/y`, `news:a@b`)."""
    ssp = rest.rstrip(_CLOSERS)
    return bool(ssp) and (name in _opens() or (name in names and _LINK_MARK.search(ssp) is not None))


def _scheme_at(folded: str) -> int | None:
    """Where a scheme that forms a link starts (`sms:+1…`, `geo:0,0`, `tg:…`, `data:text/plain,…`), or None. A word
    and a colon is prose: "Tel: 555 0100", "Info:soon", "Session:2 is fine", "meet at:10", "Info:)"."""
    names = _schemes()
    return next((m.start() for m in _SCHEME_AT.finditer(folded) if _links(m.group(1).lower(), m.group(2), names)),
                None)
_DOTS = str.maketrans({"\u3002": ".", "\uFF61": ".", "\uFE12": "."})     # ideographic full stops NFKC keeps


def _url_folded(s: str) -> tuple[str, list[int]]:
    """`s` with each character folded by NFKC (one dot, colon or slash for each look-alike), and for each folded
    character the index of the one it came from, so a refusal names the character actually written."""
    out, idx = [], []
    for i, ch in enumerate(s):
        f = unicodedata.normalize("NFKC", ch).translate(_DOTS)
        out.append(f)
        idx.extend([i] * len(f))
    return "".join(out), idx


def canonical(text: str, langs=()) -> str:
    """The canonical form of `text` for a body between the owner and an asker of these languages. Raises Refused."""
    if not isinstance(text, str):
        raise Refused("not_text")
    for ch in text:
        cp = ord(ch)
        if 0xD800 <= cp <= 0xDFFF:
            raise Refused("surrogate", ch)
    s = _collapse(unicodedata.normalize("NFC", text))
    if not s:
        raise Refused("empty")
    if len(s) > MAX_CHARS:
        raise Refused("too_long")
    allowed = scripts_for(tuple(langs))
    emoji = _data()["emoji"]
    i, n = 0, len(s)
    word: list[str] = []
    while i < n:
        ch = s[i]
        seq = next((q for q in emoji.get(ch, ()) if s.startswith(q, i)), None)
        if seq:
            _check_word(word)
            word = []
            i += len(seq)
            continue
        _check_char(ch, allowed)
        if _gc(ord(ch))[0] in "LMN":
            word.append(ch)
        else:
            _check_word(word)
            word = []
        i += 1
    _check_word(word)
    folded, idx = _url_folded(s)
    for rx in _URL:
        m = rx.search(folded)
        if m:
            raise Refused("url", s[idx[m.start()]])
    at = _scheme_at(folded)
    if at is not None:
        raise Refused("url", s[idx[at]])
    return s


def _check_char(ch: str, allowed: frozenset) -> None:
    cp = ord(ch)
    if ch in "\n ":
        return
    gc = _gc(cp)
    if gc == "Cc":
        raise Refused("control", ch)
    if _is("bidi_control", cp):
        raise Refused("bidi", ch)
    if TAGS[0] <= cp <= TAGS[1]:
        raise Refused("tag", ch)
    if gc == "Cf":
        raise Refused("format", ch)
    if gc == "Co":
        raise Refused("private_use", ch)
    if gc in ("Cs", "Cn"):
        raise Refused("unassigned", ch)
    if _is("variation_selector", cp):
        raise Refused("variation_selector", ch)
    if _is("default_ignorable", cp):
        raise Refused("default_ignorable", ch)
    if _is("regional_indicator", cp):
        raise Refused("emoji_sequence", ch)
    sx = _scx(cp)
    if sx & allowed:
        return
    if sx & {COMMON, INHERITED} and not gc.startswith("L"):
        return
    raise Refused("script", ch)


def _check_word(word: list[str]) -> None:
    if not word:
        return
    resolved = None
    zero = None
    marks: list[str] = []
    for ch in word:
        cp = ord(ch)
        sx = _scx(cp)
        if not sx & {COMMON, INHERITED}:
            aug = _augmented(sx)
            resolved = aug if resolved is None else resolved & aug
            if not resolved:
                raise Refused("mixed_script", ch, "".join(word))
        gc = _gc(cp)
        if gc == "Nd":
            z = cp - unicodedata.digit(ch)
            if zero is None:
                zero = z
            elif z != zero:
                raise Refused("mixed_digits", ch, "".join(word))
        if gc[0] == "M":
            if ch in marks or len(marks) >= MAX_MARKS:
                raise Refused("marks", ch, "".join(word))
            marks.append(ch)
        else:
            marks = list(unicodedata.normalize("NFD", ch)[1:])     # a composed letter's own marks count too


def is_canonical(text: str, langs=()) -> bool:
    try:
        return canonical(text, langs) == text
    except Refused:
        return False


def body_sha256(text: str) -> str:
    """dhash({"text": T}): what a decision's `body_sha256` and `preview_sha256` bind (PROTOCOL.md §10)."""
    import proto
    return proto.dhash({"text": text})
