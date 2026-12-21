# SPDX-License-Identifier: AGPL-3.0-only
"""The asker page's words and SRI pins (the circles design, §9.1): `scripts/asker_page.py --check` fails whenever any pinned
file (the style and every script) differs from the hash index.html pins for it, or index.html or SHA256SUMS is out of
date. A browser refuses a file whose pin is stale, and the page then never starts, so this check is the guard. Each
case below changes one file in a copy of the page and expects the check to fail.

Its words come from one source, frontdesk/core_words.json: every language there is in words.js, every `asker.` key in
every language, each text byte for byte. The service worker's notice (sw.js) is `asker.notify_title` and
`asker.notify_body` from the same file, in every language."""
import json
import os
import re
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PINNED = ("boot.js", "style.css", "lib.js", "words.js", "app.js")
SERVED = {"index.html", "sw.js", *PINNED}                # every file of the page the edge may answer with, by name


def _copy(tmp_path):
    shutil.copytree(os.path.join(ROOT, "stack", "public", "asker"), tmp_path / "stack" / "public" / "asker")
    (tmp_path / "scripts").mkdir()
    shutil.copy(os.path.join(ROOT, "scripts", "asker_page.py"), tmp_path / "scripts" / "asker_page.py")
    (tmp_path / "frontdesk").mkdir()
    shutil.copy(os.path.join(ROOT, "frontdesk", "core_words.json"), tmp_path / "frontdesk" / "core_words.json")
    return tmp_path


def _page_words(root) -> dict:
    """WORDS as words.js ships it (the generated object is JSON)."""
    js = (root / "stack" / "public" / "asker" / "words.js").read_text(encoding="utf-8")
    start = js.index("export const WORDS = ") + len("export const WORDS = ")
    return json.loads(js[start:js.index(";\n", start)])


def _sw_text(root) -> dict:
    """TEXT as sw.js ships it (the generated object is JSON)."""
    js = (root / "stack" / "public" / "asker" / "sw.js").read_text(encoding="utf-8")
    start = js.index("const TEXT = ") + len("const TEXT = ")
    return json.loads(js[start:js.index(";\n", start)])


def _set_sw_text(root, text: dict) -> None:
    path = root / "stack" / "public" / "asker" / "sw.js"
    js = path.read_text(encoding="utf-8")
    start = js.index("const TEXT = ") + len("const TEXT = ")
    path.write_text(js[:start] + json.dumps(text, ensure_ascii=False, indent=2) + js[js.index(";\n", start):],
                    encoding="utf-8")


def _core(root) -> dict:
    return json.loads((root / "frontdesk" / "core_words.json").read_text(encoding="utf-8"))


def _matches(root) -> list[str]:
    """Why words.js and core_words.json differ, or []."""
    page, core, why = _page_words(root), _core(root), []
    for lang, words in core.items():
        mine = {k[len("asker."):]: v for k, v in words.items() if k.startswith("asker.")}
        if "lang" in words:
            mine["lang"] = words["lang"]
        if lang not in page:
            why.append(f"{lang} missing")
            continue
        why += [f"{lang}.{k}" for k in sorted(set(mine) | set(page[lang])) if page[lang].get(k) != mine.get(k)]
    why += [f"{lang} not in core_words" for lang in page if lang not in core]
    sw = _sw_text(root)
    for lang, words in core.items():
        if sw.get(lang) != [words.get("asker.notify_title"), words.get("asker.notify_body")]:
            why.append(f"sw.js {lang}")
    why += [f"sw.js {lang} not in core_words" for lang in sw if lang not in core]
    return why


def test_the_pages_words_are_core_words_in_every_language(tmp_path):
    root = _copy(tmp_path)
    assert _matches(root) == []
    core = _core(root)
    assert set(_page_words(root)) == set(core) and len(core) >= 2              # English and Russian at least
    keys = [{k.split("#")[0] for k in w if k.startswith("asker.")} for w in core.values()]
    assert all(k == keys[0] for k in keys) and keys[0]          # every key in every language (plural forms differ)


FORMS = {"en": {"one", "other"}, "ru": {"one", "few", "many", "other"}}      # CLDR cardinal categories


def _counting(root) -> list[str]:
    """Why a word that counts ({n}) is not in plural forms: each language names itself in `lang`, and such a word
    comes only as "<key>#<form>", every form of that language's and no other, never as a bare key."""
    why = []
    for lang, words in _core(root).items():
        if words.get("lang") != lang:
            why.append(f"{lang}: lang")
        mine = {k: v for k, v in words.items() if k.startswith("asker.")}
        for k, v in mine.items():
            if "{n}" in v and "#" not in k:
                why.append(f"{lang}.{k}: bare")
        for base in {k.split("#")[0] for k in mine if "#" in k}:
            if {k.split("#")[1] for k in mine if "#" in k and k.split("#")[0] == base} != FORMS[lang]:
                why.append(f"{lang}.{base}: forms")
    return why


def test_words_that_count_come_in_plural_forms(tmp_path):
    root = _copy(tmp_path)
    assert _counting(root) == []
    assert _page_words(root)["ru"]["counter#few"] and _page_words(root)["en"]["lang"] == "en"


@pytest.mark.parametrize("change", ["bare key", "form missing", "form of another language", "no lang"])
def test_a_word_that_counts_without_its_forms_is_caught(tmp_path, change):
    root = _copy(tmp_path)
    p = root / "frontdesk" / "core_words.json"
    core = json.loads(p.read_text(encoding="utf-8"))
    if change == "bare key":
        core["ru"]["asker.counter"] = core["ru"]["asker.counter#other"]
    elif change == "form missing":
        core["ru"].pop("asker.counter#few")
    elif change == "form of another language":
        core["en"]["asker.counter#few"] = core["en"]["asker.counter#other"]
    else:
        core["en"].pop("lang")
    p.write_text(json.dumps(core, ensure_ascii=False), encoding="utf-8")
    assert _counting(root) != []


@pytest.mark.parametrize("change", ["dropped language", "missing key", "edited value", "edited source",
                                    "sw.js edited title", "sw.js dropped language", "sw.js source"])
def test_words_that_drift_from_core_words_are_caught(tmp_path, change):
    """The mutants: a hand edit of words.js (a language dropped, a key removed, a text changed) or a source changed
    without regenerating. The match and the --check both fail."""
    root = _copy(tmp_path)
    js_path = root / "stack" / "public" / "asker" / "words.js"
    if change.startswith("sw.js"):
        text = _sw_text(root)
        if change == "sw.js edited title":
            text["ru"][0] = text["ru"][0] + "!"
            _set_sw_text(root, text)
        elif change == "sw.js dropped language":
            text.pop("ru")
            _set_sw_text(root, text)
        else:
            p = root / "frontdesk" / "core_words.json"
            core = json.loads(p.read_text(encoding="utf-8"))
            core["ru"]["asker.notify_body"] = "Есть новости."
            p.write_text(json.dumps(core, ensure_ascii=False), encoding="utf-8")
    elif change == "edited source":
        p = root / "frontdesk" / "core_words.json"
        core = json.loads(p.read_text(encoding="utf-8"))
        core["en"]["asker.send"] = "Send it"
        p.write_text(json.dumps(core, ensure_ascii=False), encoding="utf-8")
    else:
        words = _page_words(root)
        if change == "dropped language":
            words.pop("ru")
        elif change == "missing key":
            words["ru"].pop("send")
        else:
            words["ru"]["send"] = words["ru"]["send"] + "!"
        js = js_path.read_text(encoding="utf-8")
        start = js.index("export const WORDS = ") + len("export const WORDS = ")
        js_path.write_text(js[:start] + json.dumps(words, ensure_ascii=False, indent=2) + js[js.index(";\n", start):],
                           encoding="utf-8")
    assert _matches(root) != []
    assert _check(root).returncode == 1


def test_the_generator_takes_every_language(tmp_path):
    """The mutant on the generator: English only would leave Russian askers with the old words."""
    root = _copy(tmp_path)
    script = root / "scripts" / "asker_page.py"
    src = script.read_text(encoding="utf-8")
    assert src.count("for lang, words in core.items()}") == 1
    script.write_text(src.replace("for lang, words in core.items()}",
                                  'for lang, words in core.items() if lang == "en"}'), encoding="utf-8")
    subprocess.run([sys.executable, str(script)], check=True)
    assert _matches(root) == ["ru missing", "sw.js ru"]


def _check(root):
    return subprocess.run([sys.executable, str(root / "scripts" / "asker_page.py"), "--check"], capture_output=True,
                          text=True)


def test_the_page_as_committed_matches_its_pins(tmp_path):
    r = _check(_copy(tmp_path))
    assert r.returncode == 0, r.stderr
    html = (tmp_path / "stack" / "public" / "asker" / "index.html").read_text(encoding="utf-8")
    for name in PINNED:                                    # every script and the style carry a pin
        assert f'src="/{name}" integrity="sha256-' in html or f'href="/{name}" integrity="sha256-' in html, name


@pytest.mark.parametrize("name", PINNED + ("sw.js", "words.js.in", "sw.js.in"))
def test_a_changed_file_fails_the_check(tmp_path, name):
    root = _copy(tmp_path)
    path = root / "stack" / "public" / "asker" / name
    path.write_bytes(path.read_bytes() + b"\n")
    r = _check(root)
    assert r.returncode == 1 and "out of date" in r.stderr, (name, r.stderr)


def test_a_pin_edited_by_hand_fails_the_check(tmp_path):
    root = _copy(tmp_path)
    page = root / "stack" / "public" / "asker" / "index.html"
    html = page.read_text(encoding="utf-8")
    i = html.index('integrity="sha256-') + len('integrity="sha256-')
    page.write_text(html[:i] + ("A" if html[i] != "A" else "B") + html[i + 1:], encoding="utf-8")
    assert _check(root).returncode == 1


def test_the_check_itself_can_fail(tmp_path):
    """The mutant: a check that compares nothing passes a stale page, and the cases above would then fail."""
    root = _copy(tmp_path)
    script = root / "scripts" / "asker_page.py"
    src = script.read_text(encoding="utf-8")
    assert src.count("same = f.read() == data") == 1
    script.write_text(src.replace("same = f.read() == data", "same = True"), encoding="utf-8")
    lib = root / "stack" / "public" / "asker" / "lib.js"
    lib.write_bytes(lib.read_bytes() + b"\n")
    assert _check(root).returncode == 0                    # the mutant lets the stale pin through


def _edge_lists(root) -> dict:
    """The page files each edge serves, by the file that names them: its one `@page path` line, "/" aside."""
    out = {}
    for name in ("Caddyfile.tmpl", "asker-edge.Caddyfile"):
        with open(os.path.join(root, "stack", "public", name), encoding="utf-8") as f:
            lines = re.findall(r"^\s*@page path (.+)$", f.read(), re.M)
        assert len(lines) == 1, name
        out[name] = sorted(p.lstrip("/") for p in lines[0].split() if p != "/")
    return out


def test_the_edges_serve_the_pages_files_and_no_other():
    """Both edges, SHA256SUMS and the generator name the same files: one too few leaves the page without a script, one
    too many serves a file nobody pinned."""
    for name, files in _edge_lists(ROOT).items():
        assert files == sorted(SERVED), name
    with open(os.path.join(ROOT, "stack", "public", "asker", "SHA256SUMS"), encoding="utf-8") as f:
        assert sorted(line.split()[1] for line in f) == sorted(SERVED)


def test_every_script_and_style_the_page_loads_is_pinned():
    with open(os.path.join(ROOT, "stack", "public", "asker", "index.html"), encoding="utf-8") as f:
        tags = re.findall(r"<(?:script|link)\b[^>]*>", f.read())
    loaded = {}
    for tag in tags:
        src = re.search(r'(?:src|href)="/([^"]+)"', tag)
        if src:
            loaded[src[1]] = 'integrity="sha256-' in tag
    assert loaded == dict.fromkeys(PINNED, True)


def test_the_line_without_scripts_is_in_every_language(tmp_path):
    """index.html itself says to reload, in every language, for a load that lost its scripts; a language without the
    words stops the generator."""
    root = _copy(tmp_path)
    html = (root / "stack" / "public" / "asker" / "index.html").read_text(encoding="utf-8")
    core = _core(root)
    for lang, words in core.items():
        assert f'<p lang="{lang}">{words["asker.stuck"]}</p>' in html, lang
    core["ru"].pop("asker.stuck")
    (root / "frontdesk" / "core_words.json").write_text(json.dumps(core, ensure_ascii=False), encoding="utf-8")
    r = _check(root)
    assert r.returncode == 1 and "asker.stuck in ru" in r.stderr
