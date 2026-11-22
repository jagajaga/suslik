# SPDX-License-Identifier: AGPL-3.0-only
from datetime import datetime

from app import vault

FV = ["Том", "Иван Новак", "Беккерсон Джордан Григорьевич", "Иван Курсы", "Лена Новакова",
      "Samuel Okafor", "Прия Наир", "Сэмми Окафоров"]
TITLE = "Брейншторм проекта по ремонту садового домика у реки Оки"
START = datetime(2026, 11, 9, 18, 57)


def test_many_cyrillic_participants_fit_as_plus_n():
    """A meeting with eight Cyrillic names made a 400-byte name and the relabel crashed (Errno 36)."""
    stem = vault.base_name(START, TITLE, FV)
    assert stem == f"18-57 {TITLE} — Том, Иван Новак +6"
    assert len(f"{stem} (99).opus".encode()) <= vault.NAME_BYTES
    assert vault.base_name(START, TITLE, FV) == stem  # the same people always give the same name


def test_short_names_are_unchanged():
    assert vault.base_name(START, "Sync", ["Sasha", "Petr", "Sasha"]) == "18-57 Sync — Sasha, Petr"
    assert vault.base_name(START, "Sync") == "18-57 Sync"


def test_any_title_and_people_fit_without_splitting_a_letter():
    for title, people in [("Я" * 300, ["Петр"]), ("Я" * 70, ["Ж" * 40] * 1), ("Sync", ["Ж" * 40 + str(i) for i in range(30)]),
                          ("🙂" * 90, ["Том"])]:
        stem = vault.base_name(START, title, people)
        stem.encode("utf-8").decode("utf-8")
        assert len(f"{stem} (99).opus".encode()) <= vault.NAME_BYTES, stem
        assert stem.startswith("18-57 ")


def test_long_names_are_placed_renamed_and_still_linked(tmp_path):
    folder, base = vault.meeting_base(tmp_path, START, TITLE, ".m4a", FV[:2])
    (tmp_path / "a.m4a").write_bytes(b"a")
    (tmp_path / "p.pdf").write_bytes(b"p")
    note = f"![[{base}.m4a]]\nPDF: [[{base}.pdf]]\n"
    placed = vault.place(folder, base, audio_src=tmp_path / "a.m4a", audio_ext=".m4a", note=note, pdf_src=tmp_path / "p.pdf")
    stem = vault.base_name(START, TITLE, FV)
    new = vault.unique_base(folder, stem, ".m4a")
    placed = vault.rename(placed, new, ".m4a", folder)  # used to raise OSError: File name too long
    text = open(placed["note"], encoding="utf-8").read()
    assert f"[[{new}.m4a]]" in text and f"[[{new}.pdf]]" in text
    assert vault.unique_base(folder, stem, ".m4a") == f"{stem} (2)"  # a second such meeting still fits
    (folder / f"{stem} (2).md").write_text("x")
