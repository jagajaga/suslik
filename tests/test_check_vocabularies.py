# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/check_vocabularies.py: no hand-written word lists anywhere in the code, found by structure.

The mutation checks put small vocabularies back, of every shape one has had in this tree (a stopword
set, a split string, an intent map, an ending table, a regex alternation, an f-string pattern, a JS
array, a JS regex, JS embedded in a Python string), and the guard must fail on each. The control
cases are the shapes that are legitimately full of words (a JSON payload, an argv list, a message)."""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# The normal import, so this is the one module object every other importer holds (scripts/connectors_registry.py
# scans proposals with it, and it is imported through scripts/backup.py before this file is collected).
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
import check_vocabularies as CV  # noqa: E402

pytest.importorskip("tree_sitter_javascript")


def py(src):
    return CV.scan_python("x.py", src, CV._js_parser())


def js(src):
    return CV.scan_js("x.js", src, CV._js_parser())


@pytest.mark.parametrize("src", [
    'STOP = {"the", "and", "of", "to", "a"}',                                   # a small stopword set
    'STOP = set("""и в на не что the and of""".split())',                       # a split string
    'INTENT = {"fly": "Flight", "flew": "Flight", "stay": "Stay at"}',          # an intent map
    '_ENDINGS = (("ским", "ский"), ("ову", "ов"), ("ой", "а"))',                # an ending table
    'JUNK = re.compile(r"(backup|newsletter|no-?reply|support)", re.I)',         # a regex alternation
    'def f(x):\n    return x.lower() in ("bot", "бот", "channel", "канал")',     # an inline membership test
    'G = re.compile(rf"(?:привет|hi|hey|hello)\\s+({NAME})")',                   # an f-string pattern
    'MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr"])}',       # a list inside a comprehension
    'JS = r"""function() { return /(?:pay now|place order|purchase|checkout)/i.test(x); }"""',  # JS in Python
    'SWAP = str.maketrans("qwertyuiop[]asdfghjkl;", "йцукенгшщзхъфывапролдж")',  # a keyboard-layout table
    'CYR = "абвгдежзийклмнопрстуфхцчшщ"',                                         # an alphabet to map letter by letter
])
def test_a_vocabulary_put_back_into_python_fails(src):
    assert py(src), src


@pytest.mark.parametrize("src", [
    "const STOP = new Set(['the', 'and', 'of', 'to']);",
    "const TYPES = { meeting: 'meeting', call: 'meeting', встреча: 'meeting', созвон: 'meeting' };",
    "if (/(?:lunch|dinner|breakfast|coffee)/i.test(title)) {}",
    "const KEYS = 'one two three four'.split(' ');",
    "const re = new RegExp('quota|credit|limit|payment');",
    "const KEY_POSITIONS = { en: \"`qwertyuiop[]asdfghjkl;'zxcvbnm,.\", ru: 'ёйцукенгшщзхъфывапролджэячсмитьбю' };",
    # a word table hidden behind a menu path (setup/src/paths.js menu()) is still a word table
    "const KIND = { a: `x ${menu('Settings', 'A')}`, b: 'two', c: 'three', d: 'four' };",
])
def test_a_vocabulary_put_back_into_javascript_fails(src):
    assert js(src), src


@pytest.mark.parametrize("src", [
    'send({"error": {"message": "the model is still loading", "type": "server_error"}})',   # a payload
    'subprocess.run(["docker", "exec", "graph-tools", "python", "server.py"])',            # an argv list
    'print(f"usage: add|remove|list|show NAME")',                                           # a message
    'X = re.compile(r"^\\*\\*(\\d{4}-\\d\\d-\\d\\d) · ([^*]+)\\*\\*")',                     # a pattern, no words
    'def f():\n    """Modes: person|connection|circles|meeting."""',                        # a docstring
    'T = "| Count | Sender | Latest | Why |"',                                               # a Markdown table row
    'B32 = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"',                                              # an encoding's digits
    'P = "anthropic-key"',                                                                  # an identifier
])
def test_shapes_full_of_words_that_are_not_vocabularies_pass(src):
    assert not py(src), src


def test_every_allowance_names_a_reason_and_something_still_there():
    assert all(isinstance(r, str) and len(r) > 10 for r in CV.ALLOWED.values())
    found = {(f.path, f.symbol) for f in CV.scan(CV.tracked_files())}
    stale = [k for k in CV.ALLOWED if k not in found]
    assert not stale, f"allowed but gone, drop them from ALLOWED: {stale}"


def test_the_tree_has_no_vocabulary():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_vocabularies.py")], cwd=ROOT,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]


def test_a_vocabulary_put_back_into_a_real_file_fails(tmp_path):
    """The mutation on the tree itself: graph-tools/ask.py with a five-word stopword set added back."""
    src = (ROOT / "graph-tools" / "ask.py").read_text(encoding="utf-8")
    assert not [f for f in CV.scan_python("graph-tools/ask.py", src, CV._js_parser())
                if ("graph-tools/ask.py", f.symbol) not in CV.ALLOWED]
    mutated = src + '\n\nSTOP = {"the", "a", "and", "of", "to"}\n'
    found = CV.scan_python("graph-tools/ask.py", mutated, CV._js_parser())
    assert [f.symbol for f in found if ("graph-tools/ask.py", f.symbol) not in CV.ALLOWED] == ["STOP"]


def test_a_symlink_is_judged_at_its_target(tmp_path, monkeypatch):
    """connectors/catalog/garmin/garmin_monitor.py links to the skill's file: one file, one finding, one allowance."""
    target = tmp_path / "real.py"
    target.write_text('WORDS = ["apple", "pear", "plum", "fig"]\n')
    (tmp_path / "link.py").symlink_to(target)
    monkeypatch.setattr(CV, "ROOT", tmp_path)
    assert [f.path for f in CV.scan(["real.py", "link.py"])] == ["real.py"]


# ── connector definitions ────────────────────────────────────────────────────────────────────────
def definition(extra):
    import json
    return json.dumps({"id": "my-x", "version": 1, "title": "X", "blurb": "Something.", **extra})


def test_a_definition_with_a_list_of_four_words_fails():
    found = CV.scan_definition("connectors/examples/x/connector.json",
                               definition({"memory": {"kinds": ["sunny", "cloudy", "rainy", "windy"]}}))
    assert found and found[0].kind == "word list"


def test_a_list_of_words_nested_in_a_fetch_entry_fails():
    found = CV.scan_definition("connectors/examples/x/connector.json",
                               definition({"fetch": [{"id": "a", "labels": ["one", "two", "three", "four"]}]}))
    assert found and "fetch[0].labels" in found[0].symbol


def test_identifier_arrays_the_schema_marks_are_not_word_lists():
    assert not CV.scan_definition("connectors/examples/x/connector.json",
                                  definition({"domains": ["alpha", "beta", "gamma", "delta"]}))


def test_few_words_or_sentences_are_not_a_vocabulary():
    assert not CV.scan_definition("connectors/examples/x/connector.json", definition({"steps": ["one", "two", "three"]}))
    assert not CV.scan_definition("connectors/examples/x/connector.json", definition(
        {"steps": ["Open the app and sign in.", "Copy the token it shows.", "Paste it here.", "Press Save."]}))


def test_the_real_catalog_and_examples_pass():
    files = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "connectors").glob("*/*/connector.json"))
    assert any("oura" in f for f in files)
    assert CV.scan(files) == []


def test_the_tree_scan_reads_definitions(tmp_path, monkeypatch):
    d = tmp_path / "connectors" / "catalog" / "x"
    d.mkdir(parents=True)
    (d / "connector.json").write_text(definition({"memory": {"kinds": ["sunny", "cloudy", "rainy", "windy"]}}))
    (tmp_path / "connectors" / "schema.json").write_text((ROOT / "connectors" / "schema.json").read_text())
    monkeypatch.setattr(CV, "ROOT", tmp_path)
    assert CV.scan(["connectors/catalog/x/connector.json"])
