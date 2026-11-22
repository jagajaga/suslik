# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/name-audit.py: the public tree must not mention anyone the installation knows.

The owner's own values are the business of tests/test_no_owner_literals.py. This is the other
half: names, addresses, numbers and ids of *other people*, taken from the people registry, the
roster and the contact files of the machine the tests run on. Without those files (a clone,
CI) the check of the real tree is skipped and only the scanner itself is tested, against an
invented registry.
"""
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("name_audit", ROOT / "scripts" / "name-audit.py")
na = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(na)


@pytest.fixture()
def root(tmp_path):
    """A checkout-shaped directory holding an invented registry, roster and contacts."""
    db = tmp_path / "openclaw" / "people-registry"
    db.mkdir(parents=True)
    con = sqlite3.connect(db / "people.db")
    con.executescript("""
        create table person (id text primary key, display_name text, is_owner integer default 0);
        create table alias (person_id text, text text);
        create table identifier (kind text, value text, person_id text);
        insert into person values ('me', 'Olive Ownerson', 1), ('p1', 'Zebediah Quillfeather', 0),
                                  ('p2', 'Марфа Тучкова', 0), ('p3', 'Support', 0), ('p4', 'Иван', 0);
        insert into alias values ('p1', 'Zeb'), ('p1', 'Quillfeather Z'), ('me', 'Ollie Ownerson');
        insert into identifier values ('email', 'zeb@quill.example', 'p1'), ('phone', '+44 7700 900123', 'p1'),
                                      ('tg', '555000111', 'p2'), ('email', 'olive@owner.example', 'me');
    """)
    con.commit(); con.close()
    (tmp_path / "graphiti-feeder").mkdir()
    (tmp_path / "graphiti-feeder" / "roster.json").write_text(json.dumps({
        "777000222": {"canonical": "Bartholomew Nettle", "aliases": ["Barty"], "is_group": False, "group_id": "tg_777000222"},
        "-1009998887": {"canonical": "Glimmerfolk Reunion", "aliases": [], "is_group": True, "group_id": "tgchat_1009998887"},
    }), encoding="utf-8")
    lex = tmp_path / "openclaw" / "skills" / "people-registry"
    lex.mkdir(parents=True)
    (lex / "people_names.py").write_text('_FAMILIES = ["Иван Ваня Ivan"]\n', encoding="utf-8")
    return tmp_path


@pytest.fixture()
def scanner(root, monkeypatch):
    monkeypatch.delenv("NAME_AUDIT_SOURCES", raising=False)
    monkeypatch.setenv("NAME_AUDIT_IGNORE", str(root / "no-ignore.json"))
    return na.make_scanner(root)


def classes(scanner, line):
    return sorted(kind for kind, _ in scanner.scan_line(line))


@pytest.mark.parametrize("line,expected", [
    ('"""e.g. Zebediah Quillfeather wrote"""', ["phrase"]),
    ("Quillfeather, Zebediah (reversed)", ["phrase"]),
    ("assert name == 'bartholomew nettle'", ["phrase"]),
    ("mail zeb@quill.example today", ["email"]),
    ("to: ZEB@QUILL.EXAMPLE", ["email"]),
    ("call +44 7700 900123", ["number"]),
    ("call 07700900123", ["number"]),                    # national form: same last ten digits
    ("ns = 'tg_555000111'", ["number"]),
    ("chat -1009998887", ["number"]),
    ("the Quillfeather case", ["name"]),
    ("с Тучковой говорили", ["name"]),                    # an oblique case of a known surname
    ("чат Марфа", ["name"]),
    ("Иван пришёл", ["given"]),                           # in the registry, but a lexicon given name
    ("the Glimmerfolk thread", ["title"]),
    ("Glimmerfolk Reunion 2019", ["phrase"]),
])
def test_what_is_flagged(scanner, line, expected):
    assert classes(scanner, line) == expected


@pytest.mark.parametrize("line", [
    "Olive Ownerson <olive@owner.example>",              # the owner is the other guard's business
    "contact support for help",                           # a contact saved as an ordinary word
    "Support is a class",
    "x = 5550001119",                                     # a longer number that only contains the id
    "port 7700 and 900123 apart",
    "Zebedee Quill",                                      # near, not equal
    "timeout=1009998",
])
def test_what_is_not(scanner, line):
    assert classes(scanner, line) == []


def test_instance_ignore_list_and_fixture_persona_are_skipped(root, monkeypatch):
    monkeypatch.delenv("NAME_AUDIT_SOURCES", raising=False)
    rules = root / "rules"; rules.mkdir()
    (rules / "name_audit_ignore.json").write_text('{"ignore": ["Quillfeather", "тучков"]}', encoding="utf-8")
    monkeypatch.setenv("NAME_AUDIT_IGNORE", str(rules / "name_audit_ignore.json"))
    (root / "config").mkdir()
    (root / "config" / "instance.example.env").write_text('OWNER_NAME="Marfa Example"\nX=555000111\n', encoding="utf-8")
    s = na.make_scanner(root)
    assert classes(s, "the Quillfeather case") == []
    assert classes(s, "с Тучковым говорили") == []                   # an inflected form of an ignored word
    assert classes(s, "tg_555000111") == []                          # an id the example settings use
    assert classes(s, "Zebediah Quillfeather") == ["phrase"]          # a full name is never ignorable by one word
    assert classes(s, "Bartholomew Nettle") == ["phrase"]


def test_scan_tree_reports_paths_and_never_the_value(root, scanner, capsys, monkeypatch):
    tree = root / "tree"; (tree / "a").mkdir(parents=True)
    (tree / "a" / "x.py").write_text("ok\n# Zebediah Quillfeather\n", encoding="utf-8")
    (tree / "Nettle_Bartholomew.md").write_text("clean\n", encoding="utf-8")       # a name in a file name
    (tree / "blob.bin").write_bytes(b"\xff\xfe\x00")
    (tree / "LICENSES").mkdir()                                       # verbatim licence texts are not ours to change
    for rel in ("LICENSE", "LICENSES/AGPL-3.0-only.txt"):
        (tree / rel).write_text("Zebediah Quillfeather\n", encoding="utf-8")
    hits = na.scan_tree(tree, na.tree_paths(tree), scanner)
    assert sorted((p, n, k) for p, n, k, _ in hits) == [("Nettle_Bartholomew.md", 0, "phrase"), ("a/x.py", 2, "phrase")]
    monkeypatch.setattr(na, "ROOT", root)
    assert na.main(["--tree", str(tree)]) == 1
    out = capsys.readouterr().out
    assert "a/x.py:2: phrase: z***(21)" in out
    assert "Nettle_Bartholomew.md:0: phrase: b***(18)" in out       # the path has to be shown; it is the finding
    for secret in ("ebediah", "uillfeather", "quill.example", "7700"):
        assert secret not in out.lower()


def test_the_copyright_holder_passes_in_the_licence_files_only(root, scanner):
    tree = root / "tree"; tree.mkdir()
    (tree / "NOTICE").write_text("x — Copyright (C) 2026 Zebediah Quillfeather. Licensed.\n", encoding="utf-8")
    (tree / "CLA.md").write_text("Zebediah Quillfeather; zeb@quill.example\n", encoding="utf-8")
    (tree / "README.md").write_text("by Zebediah Quillfeather\n", encoding="utf-8")
    hits = na.scan_tree(tree, na.tree_paths(tree), scanner)
    assert sorted((p, k) for p, _, k, _ in hits) == [("CLA.md", "email"), ("README.md", "phrase")]


def test_review_class_fails_only_when_strict(root, monkeypatch, capsys):
    monkeypatch.delenv("NAME_AUDIT_SOURCES", raising=False)
    monkeypatch.setenv("NAME_AUDIT_IGNORE", str(root / "no-ignore.json"))
    monkeypatch.setattr(na, "ROOT", root)
    tree = root / "tree"; tree.mkdir()
    (tree / "x.md").write_text("the Quillfeather case\n", encoding="utf-8")
    assert na.main(["--tree", str(tree)]) == 0
    assert na.main(["--tree", str(tree), "--strict"]) == 1
    (tree / "x.md").write_text("nothing here\n", encoding="utf-8")
    assert na.main(["--tree", str(tree), "--strict"]) == 0
    capsys.readouterr()


def test_without_any_source_it_says_so(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("NAME_AUDIT_SOURCES", raising=False)
    monkeypatch.setattr(na, "ROOT", tmp_path)
    assert na.load_dictionary(tmp_path).sources == []
    assert na.main([]) == 3
    assert "nothing to compare with" in capsys.readouterr().out


def test_keep_paths_applies_the_exclude_list():
    rules = "# c\n-docs/\n+docs/INSTALL.md\n-HANDOFF.md\n-voice/\n"
    paths = ["README.md", "docs/INSTALL.md", "docs/BACKUP.md", "HANDOFF.md", "voice/x.py", "voicemail.py", ""]
    assert na.keep_paths(rules, paths) == ["README.md", "docs/INSTALL.md", "voicemail.py"]


def test_the_export_script_runs_this_audit():
    script = (ROOT / "scripts" / "publish-export.sh").read_text(encoding="utf-8")
    assert "name-audit.py" in script and "--strict" in script


def test_public_tree_names_nobody_this_installation_knows():
    """The real check, on a machine that has the registry: no full name, address, phone number or
    id of a known person in the files that would be published. Hits are shown masked."""
    d = na.load_dictionary()
    if not d.sources:
        pytest.skip("no people registry, roster or contact file here: nothing to compare the tree with")
    if subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True).returncode != 0:
        pytest.skip("not a git checkout")
    hits = [h for h in na.scan_tree(ROOT, na.public_paths(), na.make_scanner(d=d)) if h[2] in na.STRONG]
    assert not hits, f"{len(hits)} mention(s) of known people in the public tree:\n" + "\n".join(
        f"{p}:{n}: {k}: {na.mask(v)}" for p, n, k, v in hits[:60])
