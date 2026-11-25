# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/lexicon.py: reading a question with the owner's own data, no word lists. Filler is a
word frequent in the notes and written in lower case mid-sentence; a name is frequent too but
capitalised; month names come from CLDR; a word's other forms are its siblings in the notes."""
from datetime import date

import lexicon as L


def _vault(tmp_path):
    v = tmp_path / "vault"
    for folder, n in (("Telegram/a", 30), ("Gmail/b", 30)):
        d = v / folder
        d.mkdir(parents=True)
        for i in range(n):
            (d / f"{i}.md").write_text(
                f"---\ntags: [x]\n---\n**2026-01-0{1 + i % 9} 10:00 · Alex Example**\n"
                f"Вчера мы и Paris обсуждали, что плитка дорогая. Then we met in Paris again {i}.\n"
                f"Купили плитку и плитки, write to ops@paris.example or https://paris.example/x\n")
    (v / "Telegram" / "a" / "rare.md").write_text("Говорили с Дубковым про лодку.\n")
    return v


def test_filler_is_frequent_and_lowercase_names_are_capitalised(tmp_path):
    c = L.CorpusStats(_vault(tmp_path))
    c.build()
    assert c.common("мы") and c.common("we") and c.common("что")
    assert not c.common("Paris")                              # as frequent, but a name: capitalised
    assert c.capitalised("paris") == 1.0                      # its address and URL uses are not prose
    assert not c.common("Дубковым") and not c.common("лодку")  # rare
    assert c.stem("плитки") == "плитк"                       # the notes also say плитка, плитку
    assert c.stem("Paris") == "Paris"


def test_corpus_starts_empty_and_answers_unknown(tmp_path):
    c = L.CorpusStats(tmp_path / "nothing")
    assert not c.common("мы") and c.stem("плитки") == "плитки"


def test_months_come_from_the_owners_locales():
    m = L.Months(["en", "ru"])
    assert m("сентября") == m("сентябре") == m("September") == 9
    assert m("июне") == 6 and m("мая") == 5
    assert m("Marc") is None and m("marching") is None and m("maybe") is None
    assert m("sept") is None and m("sept", abbreviated=True) == 9
    assert L.Months(["en"])("сентября") is None


def test_inflected_is_a_length_rule():
    for w, b in (("ане", "аня"), ("ваней", "ваня"), ("дедом", "дед"), ("гоши", "гоша"), ("ольшанским", "ольшанский")):
        assert L.inflected(w, b), (w, b)
    for w, b in (("федя", "федор"), ("ира", "ирак"), ("marc", "march"), ("кот", "кит")):
        assert not L.inflected(w, b), (w, b)


def test_calendar_index_caches_its_vectors(tmp_path):
    v = tmp_path / "vault"
    (v / "Calendar" / "2026").mkdir(parents=True)
    (v / "Calendar" / "2026" / "2026-10-02.md").write_text("## 06:40–18:00 · Flight to Santa Cruz (ZZ 82)\n")

    class E:
        def embed(self, texts, kind="document", timeout=0):
            return [L.unit_vector([1.0, float(len(t))]) for t in texts]
    ix = L.CalendarIndex(v, E(), cache_file=str(tmp_path / "c.json"))
    ix._scan()
    ix.vectors = {t: E().embed([t])[0] for t in ix.entries}
    ix._save_cache()
    again = L.CalendarIndex(v, E(), cache_file=str(tmp_path / "c.json"))
    assert list(again.vectors) == ["Flight to Santa Cruz (ZZ 82)"]
    assert abs(L.dot(again.vectors["Flight to Santa Cruz (ZZ 82)"], ix.vectors["Flight to Santa Cruz (ZZ 82)"]) - 1) < 1e-5
    assert ix.entries["Flight to Santa Cruz (ZZ 82)"] == [(date(2026, 10, 2).isoformat(), "06:40–18:00 · Flight to Santa Cruz (ZZ 82)")]


def test_an_index_answers_from_a_snapshot_while_it_fills():
    ix = L.TextIndex.__new__(L.TextIndex)
    ix.vectors = {}

    class Growing(dict):
        def items(self):
            for k, v in list(super().items()):
                self[k + "+"] = v                     # what the background thread does meanwhile
                yield k, v
    ix.vectors = Growing({L.TextIndex.key("a", "t"): L.unit_vector([1.0, 0.0])})
    assert ix.similar(L.unit_vector([1.0, 0.0]), {"a": "t"})[0][1] == "a"
