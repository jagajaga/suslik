# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for the `vault-fs` skill (Phase 2b file-agent).

Operations are confined to the vault by construction: ``safe_join`` rejects any
path that escapes the vault (``..``, absolute, symlink). Writes/moves refuse to
clobber existing files unless forced. Failures soft-fail (clear message,
non-zero exit). Writes go to a pytest tmp dir — no real vault touched.
"""

import pytest

import vault  # provided by conftest sys.path -> openclaw/skills/vault-fs


# --------------------------- safe_join (confinement) ---------------------------

def test_safe_join_allows_paths_inside_vault(tmp_path):
    p = vault.safe_join(str(tmp_path), "Travel Notes/berlin.md")
    assert str(tmp_path) in str(p)
    assert p.name == "berlin.md"


def test_safe_join_root_is_vault(tmp_path):
    assert vault.safe_join(str(tmp_path), "") == tmp_path.resolve()


@pytest.mark.parametrize("evil", ["../escape.md", "../../etc/passwd", "/etc/passwd", "a/../../b"])
def test_safe_join_rejects_escapes(tmp_path, evil):
    with pytest.raises(vault.VaultPathError):
        vault.safe_join(str(tmp_path), evil)


def test_safe_join_rejects_symlink_escape(tmp_path):
    outside = tmp_path.parent / "outside"
    outside.mkdir()
    (tmp_path / "link").symlink_to(outside)
    with pytest.raises(vault.VaultPathError):
        vault.safe_join(str(tmp_path), "link/secret.md")


# --------------------------- list / read ---------------------------

def test_op_list(tmp_path):
    (tmp_path / "Travel Notes").mkdir()
    (tmp_path / "note.md").write_text("hi", encoding="utf-8")
    entries = vault.op_list(str(tmp_path), "")
    assert any(e.rstrip("/") == "Travel Notes" for e in entries)
    assert "note.md" in entries
    # directories are marked with a trailing slash
    assert any(e.endswith("/") for e in entries)


def test_op_read_returns_content(tmp_path):
    (tmp_path / "a.md").write_text("hello vault", encoding="utf-8")
    assert vault.op_read(str(tmp_path), "a.md") == "hello vault"


def test_op_read_missing_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        vault.op_read(str(tmp_path), "nope.md")


# --------------------------- write / append (clobber guard) ---------------------------

def test_op_write_creates_parents(tmp_path):
    p = vault.op_write(str(tmp_path), "Ideas/2026/x.md", "content", force=False)
    assert p.read_text(encoding="utf-8") == "content"


def test_op_write_refuses_clobber_without_force(tmp_path):
    vault.op_write(str(tmp_path), "a.md", "v1", force=False)
    with pytest.raises(vault.VaultExistsError):
        vault.op_write(str(tmp_path), "a.md", "v2", force=False)
    # force overwrites
    vault.op_write(str(tmp_path), "a.md", "v2", force=True)
    assert (tmp_path / "a.md").read_text(encoding="utf-8") == "v2"


def test_op_append_creates_and_appends(tmp_path):
    vault.op_append(str(tmp_path), "log.md", "line1\n")
    vault.op_append(str(tmp_path), "log.md", "line2\n")
    assert (tmp_path / "log.md").read_text(encoding="utf-8") == "line1\nline2\n"


# --------------------------- move / mkdir ---------------------------

def test_op_move_within_vault(tmp_path):
    (tmp_path / "old.md").write_text("x", encoding="utf-8")
    vault.op_move(str(tmp_path), "old.md", "Archive/old.md", force=False)
    assert not (tmp_path / "old.md").exists()
    assert (tmp_path / "Archive" / "old.md").read_text(encoding="utf-8") == "x"


def test_op_move_rejects_escape(tmp_path):
    (tmp_path / "f.md").write_text("x", encoding="utf-8")
    with pytest.raises(vault.VaultPathError):
        vault.op_move(str(tmp_path), "f.md", "../escaped.md", force=False)


def test_op_mkdir(tmp_path):
    p = vault.op_mkdir(str(tmp_path), "People")
    assert p.is_dir()


# --------------------------- search (full-text retrieval) ---------------------------

def _seed_search_vault(root):
    """A small vault: one file cross-cutting two terms, one with a single term."""
    (root / "WhatsApp" / "Harvey").mkdir(parents=True)
    (root / "WhatsApp" / "Harvey" / "Harvey.md").write_text(
        "**2026-01-28 10:00 · Harvey**\nThe Musterhof boots are the best. Well worth it.\n",
        encoding="utf-8",
    )
    (root / "Gmail" / "Joerg").mkdir(parents=True)
    (root / "Gmail" / "Joerg" / "Joerg.md").write_text(
        "MUSTERHOF GmbH | Erika-Mustermann-Weg 10 | 99998 Musterhöhe\nCome pick up your order.\n",
        encoding="utf-8",
    )
    (root / "Telegram" / "Morgana").mkdir(parents=True)
    (root / "Telegram" / "Morgana" / "Morgana.md").write_text(
        "**2026-07-08 09:00 · Morgana**\nпримерка ботинок в субботу\n", encoding="utf-8"
    )


def test_op_search_ranks_cross_cutting_file_first(tmp_path):
    _seed_search_vault(tmp_path)
    ranked, root, total = vault.op_search(str(tmp_path), ["musterhof", "boots"])
    assert total >= 1
    top_path, top_rec = ranked[0]
    # The Harvey file matches BOTH terms → must outrank single-term files.
    assert "Harvey.md" in top_path
    assert top_rec["terms"] == {"musterhof", "boots"}


def test_op_search_case_insensitive_and_unicode(tmp_path):
    _seed_search_vault(tmp_path)
    ranked, _root, total = vault.op_search(str(tmp_path), ["MUSTERHÖHE"])
    assert total == 1
    assert "Joerg.md" in ranked[0][0]


def test_op_search_confined_to_source(tmp_path):
    _seed_search_vault(tmp_path)
    # Restrict to Telegram — the Gmail/WhatsApp hits must not appear.
    ranked, _root, total = vault.op_search(str(tmp_path), ["musterhof", "ботинок"], source="Telegram")
    assert total == 1
    assert "Morgana.md" in ranked[0][0]


def test_op_search_rejects_source_escape(tmp_path):
    with pytest.raises(vault.VaultPathError):
        vault.op_search(str(tmp_path), ["x"], source="../../etc")


def test_op_search_no_terms_raises(tmp_path):
    with pytest.raises(ValueError):
        vault.op_search(str(tmp_path), [])


def test_op_search_no_matches_returns_empty(tmp_path):
    _seed_search_vault(tmp_path)
    ranked, _root, total = vault.op_search(str(tmp_path), ["nonexistentzzz"])
    assert total == 0
    assert ranked == []


def test_python_matches_fallback_finds_terms(tmp_path, monkeypatch):
    """Force the no-grep path and confirm the stdlib scanner still works."""
    _seed_search_vault(tmp_path)
    monkeypatch.setattr(vault.shutil, "which", lambda _name: None)
    ranked, _root, total = vault.op_search(str(tmp_path), ["musterhof"])
    assert total == 2  # Harvey + Joerg both mention musterhof
    paths = {p for p, _ in ranked}
    assert any("Harvey.md" in p for p in paths)
    assert any("Joerg.md" in p for p in paths)


def test_main_search_cli(tmp_path, capsys):
    _seed_search_vault(tmp_path)
    rc = vault.main(["search", "musterhof", "boots"], env={"VAULT_DIR": str(tmp_path)})
    out = capsys.readouterr().out
    assert rc == 0
    assert "Harvey.md" in out
    assert "🔎" in out


def test_main_search_soft_fails_on_source_escape(tmp_path, capsys):
    rc = vault.main(["search", "x", "--source", "../../etc"], env={"VAULT_DIR": str(tmp_path)})
    err = capsys.readouterr().err
    assert rc != 0
    assert "vault" in err.lower()


def test_op_search_survives_non_utf8_note(tmp_path):
    """Regression (review #1): a malformed-UTF-8 note must not crash the whole search."""
    (tmp_path / "bad.md").write_bytes(b"musterhof \xff\xfe not valid utf8\n")
    (tmp_path / "good.md").write_text("musterhof clean note\n", encoding="utf-8")
    ranked, _root, total = vault.op_search(str(tmp_path), ["musterhof"])  # must not raise
    assert total >= 1
    assert any("good.md" in p for p, _ in ranked)


def test_op_search_handles_colon_in_filename(tmp_path):
    """Regression (review #4): a note whose PATH contains ':' still parses (grep -Z)."""
    (tmp_path / "Meetings").mkdir()
    (tmp_path / "Meetings" / "10:30 Standup.md").write_text("musterhof pickup\n", encoding="utf-8")
    ranked, _root, total = vault.op_search(str(tmp_path), ["musterhof"])
    assert total == 1
    assert "10:30 Standup.md" in ranked[0][0]


def test_op_search_clamps_absurd_max(tmp_path):
    """Regression (review #2): a huge --max is clamped, never unbounded."""
    _seed_search_vault(tmp_path)
    ranked, _root, _total = vault.op_search(str(tmp_path), ["musterhof"], max_files=10_000, per_file=10_000)
    assert len(ranked) <= vault._MAX_FILES_CAP
    # per_file is clamped too — no file shows more snippet lines than the grep cap.
    assert all(len(rec["lines"]) <= vault._GREP_PER_FILE for _p, rec in ranked)


# --------------------------- main (CLI + soft-fail) ---------------------------

def test_main_list_and_read(tmp_path, capsys):
    (tmp_path / "n.md").write_text("body", encoding="utf-8")
    assert vault.main(["list"], env={"VAULT_DIR": str(tmp_path)}) == 0
    assert "n.md" in capsys.readouterr().out
    assert vault.main(["read", "n.md"], env={"VAULT_DIR": str(tmp_path)}) == 0
    assert "body" in capsys.readouterr().out


def test_main_write_from_content_flag(tmp_path):
    rc = vault.main(["write", "x.md", "--content", "hi"], env={"VAULT_DIR": str(tmp_path)})
    assert rc == 0
    assert (tmp_path / "x.md").read_text(encoding="utf-8") == "hi"


def test_main_soft_fails_on_escape(tmp_path, capsys):
    rc = vault.main(["read", "../../etc/passwd"], env={"VAULT_DIR": str(tmp_path)})
    err = capsys.readouterr().err
    assert rc != 0
    assert "vault" in err.lower()
    # nothing outside the vault was created/read
    assert not (tmp_path.parent / "passwd").exists()


def test_main_write_soft_fails_on_clobber(tmp_path, capsys):
    vault.main(["write", "a.md", "--content", "v1"], env={"VAULT_DIR": str(tmp_path)})
    rc = vault.main(["write", "a.md", "--content", "v2"], env={"VAULT_DIR": str(tmp_path)})
    err = capsys.readouterr().err
    assert rc != 0
    assert "exists" in err.lower() or "--force" in err.lower()
