# SPDX-License-Identifier: AGPL-3.0-only
"""Memory search works in whatever languages the records are written in, with none configured or listed.

An invented person writes a diary and chats in two languages, one of them written without spaces between words. The
index finds the two languages in the records themselves (rawindex.language_groups), `ask` names them in every pack,
and a question asked in one language finds its answer, which is written only in the other, once the caller (the bot,
here a stand-in that recognises a language by its frequent words) adds queries in the language the pack names.
The mutants at the end break one step each; the scenario must then fail. Every name, place and date is made up."""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

import ask
import rawindex as R

ROOT = Path(__file__).resolve().parent.parent

DE_DAYS = [
    "Heute war ich mit Klara im Park und wir haben über die Arbeit gesprochen. Sie ist nicht zufrieden.",
    "Ich habe die Steuererklärung fertig gemacht und sie an das Finanzamt geschickt.",
    "Der Zug war wieder zu spät und ich bin erst um zehn Uhr nach Hause gekommen.",
    "Klara hat Geburtstag und ich habe ihr ein Buch über die Berge gekauft.",
    "Mit dem Chef über das neue Projekt gesprochen, und es ist nicht einfach, aber die Idee ist gut.",
    "Ich war beim Arzt und die Werte sind in Ordnung, nur der Blutdruck ist ein wenig hoch.",
    "Wir haben am Wochenende das Fahrrad repariert und sind dann an den See gefahren.",
    "Die Sprachschule hat angefangen und ich lerne jetzt jeden Abend, aber es ist nicht leicht.",
    "Ich habe mit der Mutter telefoniert und sie kommt im Sommer zu Besuch, das ist schön.",
    "Im Büro gab es Kuchen und ich habe zu viel gegessen, morgen gehe ich laufen.",
]
JA_DAYS = [
    "今日は会社の近くでラーメンを食べました。とてもおいしかったです。",
    "週末は友だちと映画を見に行きました。話がとても面白かったです。",
    "日本語の勉強は大変ですが、毎日少しずつ続けています。",
    "雨の日は家で本を読みました。静かでいい一日でした。",
    "来月から梅田の近くのアパートに住みます。大阪への引っ越しは三月十日です。",
    "新しい自転車を買いました。駅まで十分で行けます。",
    "母から電話がありました。元気だと言っていました。",
    "会議が長くて疲れました。明日は早く帰りたいです。",
    "公園で桜を見ました。たくさんの人がいました。",
    "友だちの誕生日に花を送りました。とても喜んでいました。",
]
ANSWER = "梅田"                         # written only in the second language
QUESTION = "Wann bin ich nach Osaka umgezogen?"


def chat(name: str, days: list[str], year: int) -> str:
    out = [f"# {name}", ""]
    for i, text in enumerate(days):
        out += [f"**{year}-0{1 + i // 5}-{10 + i:02d} 09:00 · {name}**", text, ""]
    return "\n".join(out)


def write_vault(v: Path) -> Path:
    (v / "Diary").mkdir(parents=True)
    for i, text in enumerate(DE_DAYS):
        (v / "Diary" / f"2024-02-{10 + i:02d}.md").write_text(f"---\ndate: 2024-02-{10 + i:02d}\n---\n{text}\n",
                                                               encoding="utf-8")
    (v / "Telegram" / "Hana Example").mkdir(parents=True)
    (v / "Telegram" / "Hana Example" / "2024.md").write_text(chat("Hana Example", JA_DAYS, 2024), encoding="utf-8")
    return v


# The stand-in for the bot: it recognises a language by its frequent words, as a model reading them does, and
# writes the question's queries in it. The first call uses the question's own language only.
def recognise(words: list[str]) -> str | None:
    return "de" if "und" in words else "ja" if "の" in words else None


QUERIES = {"de": ["Umzug Osaka", "nach Osaka gezogen", "neue Wohnung"], "ja": ["大阪 引っ越し", "アパート", "引っ越し"]}


def languages_named(pack: str) -> list[list[str]]:
    line = next((ln for ln in pack.splitlines() if ln.startswith("His records are written in")), "")
    return [g.split(", ") for g in re.findall(r"«([^»]*)»", line)]


def passages(pack: str) -> str:
    return next((s for s in pack.split("\n## ") if s.startswith("Passages from his own records")), "")


def scenario(R, A, tmp_path):
    """The whole path: index, find the languages, ask, follow the pack's note, find the answer."""
    root = write_vault(tmp_path / "vault")
    ix = R.RawIndex(root, tmp_path / "state" / "raw.sqlite")
    assert ix.update()["done"]
    langs = ix.languages()
    assert sorted(recognise(g["words"]) or "" for g in langs) == ["de", "ja"], langs
    a = A.Asker(str(root), lexicon=A.Lexicon(), raw=ix)

    first = a.ask(QUESTION, terms=QUERIES["de"])
    assert ANSWER not in passages(first)                       # the question's language alone misses it
    named = languages_named(first)
    assert sorted(recognise(w) or "" for w in named) == ["de", "ja"], first[:600]
    missed = [ln for ln in first.splitlines() if ln.startswith("No passage came back")]
    assert len(missed) == 1 and "の" in missed[0] and "und" not in missed[0], first[:600]

    terms = [q for w in named for q in QUERIES.get(recognise(w), [])]
    second = a.ask(QUESTION, terms=terms)
    assert ANSWER in passages(second), second[:1500]
    assert not any(ln.startswith("No passage came back") for ln in second.splitlines())


def test_a_question_in_one_language_finds_its_answer_in_another(tmp_path):
    scenario(R, ask, tmp_path)


def test_the_languages_come_from_the_records(tmp_path):
    def units(texts):                                   # as the index holds them: a header line, then the text
        return [f"Notes · {i}\n{t}" for i, t in enumerate(texts)]
    one = R.language_groups(units(DE_DAYS * 3))
    assert len(one) == 1 and "und" in one[0]["words"]
    two = R.language_groups(units(DE_DAYS + JA_DAYS))
    assert sorted(recognise(g["words"]) or "" for g in two) == ["de", "ja"], two
    assert all(0.4 <= g["share"] <= 0.6 for g in two)
    assert R.language_groups([]) == []


def test_a_word_inside_unspaced_text_is_found(tmp_path):
    root = write_vault(tmp_path / "vault")
    ix = R.RawIndex(root, tmp_path / "raw.sqlite")
    ix.update()
    hits = ix.search(["梅田"])
    assert hits and ANSWER in hits[0]["body"]
    assert not any("梅田" not in h["body"] for h in hits)


def test_query_words_are_cut_by_the_index_tokenizer(tmp_path):
    """A script whose marks the tokenizer splits words on: the query is split the same way, so it still matches."""
    word = "न" + "म" + "स" + "्" + "त" + "े"
    v = tmp_path / "vault"
    v.mkdir()
    (v / "note.md").write_text(f"{word} x\n", encoding="utf-8")
    ix = R.RawIndex(v, tmp_path / "raw.sqlite")
    ix.update()
    assert [h["path"] for h in ix.search([word])] == ["note.md"]


def test_an_index_of_the_old_layout_is_rebuilt(tmp_path):
    import sqlite3
    root = write_vault(tmp_path / "vault")
    db = tmp_path / "raw.sqlite"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT); INSERT INTO meta VALUES ('schema', '1');"
                      "CREATE TABLE files(path TEXT PRIMARY KEY, mtime INTEGER, size INTEGER);"
                      "CREATE TABLE chunks(id INTEGER PRIMARY KEY, path TEXT, day TEXT, body TEXT);")
    con.commit()
    con.close()
    ix = R.RawIndex(root, db)
    assert ix.update()["done"]
    assert ix.search(["梅田"]) and ix.status()["files"] == 11


# ── mutants: each breaks one step in a copy; the scenario must fail ──────────────────────────────────
RX, AK = "graph-tools/rawindex.py", "graph-tools/ask.py"
MUTANTS = [
    ("one fixed language instead of those in the records", RX,
     'for g in groups]\n\n\ndef written_in', 'for g in groups][:1]\n\n\ndef written_in'),
    ("unspaced text indexed as whole runs", RX, "spaced(u.body) if WIDE.search(u.body) else None", "None"),
    ("unspaced words not found by their letters", RX, 'return WIDE.sub(r" \\g<0> ", text)', "return text"),
    ("the pack does not name the languages", AK, "out += self.languages_note(found)", "pass"),
    ("the pack does not say which language found nothing", AK, "if missed and len(groups) > 1:", "if False:"),
]


def _load(path: Path, name: str, monkeypatch):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, mod)        # dataclasses look their module up while it loads
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("what, rel, old, new", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_mutant(what, rel, old, new, tmp_path, monkeypatch):
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert text.count(old) == 1, f"the mutant's text is in {rel} once: {old}"
    copy = tmp_path / "mutant" / Path(rel).name
    copy.parent.mkdir()
    copy.write_text(text.replace(old, new), encoding="utf-8")
    if rel == RX:
        rx = _load(copy, "mutant_rawindex", monkeypatch)
        monkeypatch.setitem(sys.modules, "rawindex", rx)
        ak = _load(ROOT / AK, "mutant_ask", monkeypatch)             # the real ask, on the broken index module
    else:
        rx, ak = R, _load(copy, "mutant_ask", monkeypatch)
    with pytest.raises(AssertionError):
        scenario(rx, ak, tmp_path / "run")


def test_the_languages_follow_the_records(tmp_path):
    """Found again when the records grow by more than a tenth (a first import into an empty vault)."""
    v = tmp_path / "vault"
    (v / "Diary").mkdir(parents=True)
    (v / "Diary" / "one.md").write_text(DE_DAYS[0] + "\n", encoding="utf-8")
    ix = R.RawIndex(v, tmp_path / "raw.sqlite")
    ix.update()
    assert len(ix.languages()) <= 1
    write_vault(tmp_path / "more")
    for f in (tmp_path / "more").rglob("*.md"):
        dst = v / f.relative_to(tmp_path / "more")
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    ix.update()
    assert sorted(recognise(g["words"]) or "" for g in ix.languages()) == ["de", "ja"]
