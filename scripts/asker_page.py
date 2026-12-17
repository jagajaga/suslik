#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""The asker page's hash pins (the circles design, §9.1: a static, hash-pinned page), and its words.

stack/public/asker/words.js is written from words.js.in and frontdesk/core_words.json, the one source of every
word the apps and the page show: its `asker.<key>` entries, in every language that file has, become the page's
WORDS (the key without `asker.`), so the page never keeps a copy of its own. A word that counts ({n}) comes as
`<key>#<form>`, one per plural form of its language (CLDR cardinal: en one/other, ru one/few/many/other), never as a
bare key; each language's own `lang` entry goes with it, and lib.js's plural() picks the form. sw.js, the service worker, is written
from sw.js.in the same way: its notice's title and text are `asker.notify_title` and `asker.notify_body`.

stack/public/asker/index.html is written from index.html.in with each script's and the style's sha-256 as its
`integrity`, so the browser refuses a changed file, and with `asker.stuck` in every language: the line it shows by
itself when its scripts never come. SHA256SUMS beside it lists every file the edge serves, which the
tests and an operator can check against the served copy.

  scripts/asker_page.py           write words.js, sw.js, index.html and SHA256SUMS
  scripts/asker_page.py --check   exit 1 when either is out of date
"""
import base64
import hashlib
import json
import os
import re
import sys
from html import escape as html_escape

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(ROOT, "stack", "public", "asker")
PINNED = ("boot.js", "style.css", "lib.js", "words.js", "app.js")
SERVED = ("index.html", "boot.js", "style.css", "lib.js", "words.js", "app.js", "sw.js")


CORE_WORDS = os.path.join(ROOT, "frontdesk", "core_words.json")
PREFIX = "asker."


def page_words() -> dict[str, dict[str, str]]:
    """{lang: {key: text}}: every `asker.` entry of core_words.json, in every language it has, keys sorted."""
    with open(CORE_WORDS, encoding="utf-8") as f:
        core = json.load(f)
    out = {lang: {**{k[len(PREFIX):]: v for k, v in sorted(words.items()) if k.startswith(PREFIX)},
                  **({"lang": words["lang"]} if "lang" in words else {})}
           for lang, words in core.items()}
    if not out.get("en"):
        raise SystemExit("asker_page: core_words.json has no English asker words")
    return out


def words_js() -> bytes:
    with open(os.path.join(PAGE, "words.js.in"), encoding="utf-8") as f:
        tmpl = f.read()
    if tmpl.count("@WORDS@") != 1:
        raise SystemExit("asker_page: words.js.in needs exactly one @WORDS@")
    return tmpl.replace("@WORDS@", json.dumps(page_words(), ensure_ascii=False, indent=2)).encode()


def sw_js() -> bytes:
    with open(os.path.join(PAGE, "sw.js.in"), encoding="utf-8") as f:
        tmpl = f.read()
    if tmpl.count("@TEXT@") != 1:
        raise SystemExit("asker_page: sw.js.in needs exactly one @TEXT@")
    text = {}
    for lang, words in page_words().items():
        if not isinstance(words.get("notify_title"), str) or not isinstance(words.get("notify_body"), str):
            raise SystemExit(f"asker_page: core_words.json has no asker.notify_title or asker.notify_body in {lang}")
        text[lang] = [words["notify_title"], words["notify_body"]]
    return tmpl.replace("@TEXT@", json.dumps(text, ensure_ascii=False, indent=2)).encode()


def stuck_html() -> str:
    """The line index.html shows by itself when no script came: in every language, for nothing has picked one yet."""
    out = []
    for lang, words in page_words().items():
        if not isinstance(words.get("stuck"), str):
            raise SystemExit(f"asker_page: core_words.json has no asker.stuck in {lang}")
        out.append(f'<p lang="{html_escape(lang)}">{html_escape(words["stuck"])}</p>')
    return "".join(out)


def sri_of(data: bytes) -> str:
    return "sha256-" + base64.b64encode(hashlib.sha256(data).digest()).decode()


def sri(name: str) -> str:
    with open(os.path.join(PAGE, name), "rb") as f:
        return sri_of(f.read())


def render() -> dict[str, bytes]:
    out = {"words.js": words_js(), "sw.js": sw_js()}
    with open(os.path.join(PAGE, "index.html.in"), encoding="utf-8") as f:
        html = f.read()
    for name in PINNED:
        html = html.replace(f'integrity="@{name}@"', f'integrity="{sri_of(out[name]) if name in out else sri(name)}"')
    html = html.replace("@stuck@", stuck_html())
    if re.search(r"@[a-z.]+@", html):
        raise SystemExit("asker_page: a pin in index.html.in names no pinned file")
    out["index.html"] = html.encode()
    sums = []
    for name in SERVED:
        data = out.get(name)
        if data is None:
            with open(os.path.join(PAGE, name), "rb") as f:
                data = f.read()
        sums.append(f"{hashlib.sha256(data).hexdigest()}  {name}\n")
    out["SHA256SUMS"] = "".join(sums).encode()
    return out


def main(argv: list[str]) -> int:
    want = render()
    stale = []
    for name, data in want.items():
        path = os.path.join(PAGE, name)
        try:
            with open(path, "rb") as f:
                same = f.read() == data
        except FileNotFoundError:
            same = False
        if not same:
            stale.append(name)
            if "--check" not in argv:
                with open(path, "wb") as f:
                    f.write(data)
    if stale and "--check" in argv:
        print(f"asker_page: out of date: {', '.join(stale)} (run scripts/asker_page.py)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
