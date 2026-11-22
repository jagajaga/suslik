# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for the vault `capture` skill (Phase 2).

No real vault needed — writes go to a pytest tmp dir. Asserts the dated Daily
note is created/appended correctly, that the category is sanitized (no path
traversal out of the vault), and that failures soft-fail (clear message,
non-zero exit, no traceback).
"""

from datetime import datetime

import pytest

import capture  # provided by conftest sys.path -> openclaw/skills/capture

NOW = datetime(2026, 6, 4, 14, 30)


# --------------------------- note_path / sanitize ---------------------------

def test_note_path_is_dated_markdown_under_category(tmp_path):
    p = capture.note_path(str(tmp_path), NOW, category="Daily")
    assert p.name == "2026-06-04.md"
    assert p.parent.name == "Daily"
    assert str(tmp_path) in str(p)


def test_sanitize_category_defaults_and_strips_traversal():
    assert capture.sanitize_category("") == "Daily"
    assert capture.sanitize_category(None) == "Daily"
    # no slashes / dot-dot escape survive
    out = capture.sanitize_category("../../etc")
    assert "/" not in out and ".." not in out
    out2 = capture.sanitize_category("People/Misha")
    assert "/" not in out2


def test_category_cannot_escape_vault(tmp_path):
    p = capture.note_path(str(tmp_path), NOW, category="../../escape")
    # resolved path stays inside the vault dir
    assert str(tmp_path) in str(p.resolve())


# --------------------------- format_bullet ---------------------------

def test_format_bullet_has_time_and_text():
    line = capture.format_bullet("idea: build a thing", NOW)
    assert line.startswith("- ")
    assert "14:30" in line
    assert "idea: build a thing" in line


def test_format_bullet_collapses_newlines_into_one_line():
    line = capture.format_bullet("line one\nline two", NOW)
    assert "\n" not in line
    assert "line one" in line and "line two" in line


def test_format_bullet_with_tags_and_source():
    line = capture.format_bullet("trip planning", NOW, source="telegram", tags=["travel", "berlin"])
    assert "#travel" in line and "#berlin" in line
    assert "telegram" in line


# --------------------------- append_note ---------------------------

def test_append_creates_file_with_header_then_bullet(tmp_path):
    p = capture.append_note("remember the milk", vault_dir=str(tmp_path), now=NOW)
    text = p.read_text(encoding="utf-8")
    assert "# 2026-06-04" in text          # header
    assert "remember the milk" in text     # bullet
    assert p.exists()


def test_append_second_bullet_keeps_single_header(tmp_path):
    capture.append_note("first", vault_dir=str(tmp_path), now=NOW)
    p = capture.append_note("second", vault_dir=str(tmp_path), now=NOW)
    text = p.read_text(encoding="utf-8")
    assert text.count("# 2026-06-04") == 1
    assert "first" in text and "second" in text
    assert text.count("\n- ") >= 2 or text.count("- ") >= 2


# --------------------------- main (CLI + soft-fail) ---------------------------

def test_main_success_prints_relative_path(tmp_path, capsys):
    rc = capture.main(
        ["--text", "log coffee with Jane"],
        env={"VAULT_DIR": str(tmp_path)},
        now=NOW,
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "Daily/2026-06-04.md" in out
    assert (tmp_path / "Daily" / "2026-06-04.md").exists()


def test_main_requires_text(capsys):
    rc = capture.main([], env={"VAULT_DIR": "/tmp"}, now=NOW)
    assert rc != 0


def test_main_soft_fails_on_unwritable_vault(capsys):
    rc = capture.main(
        ["--text", "x"],
        env={"VAULT_DIR": "/proc/nonexistent-cannot-create"},
        now=NOW,
    )
    err = capsys.readouterr().err
    assert rc != 0
    assert "capture" in err.lower() and ("fail" in err.lower() or "could not" in err.lower())


def test_main_applies_tags_and_source(tmp_path, capsys):
    rc = capture.main(
        ["--text", "trip idea", "--source", "telegram", "--tag", "travel"],
        env={"VAULT_DIR": str(tmp_path)},
        now=NOW,
    )
    assert rc == 0
    text = (tmp_path / "Daily" / "2026-06-04.md").read_text(encoding="utf-8")
    assert "#travel" in text and "trip idea" in text
