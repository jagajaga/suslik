# SPDX-License-Identifier: AGPL-3.0-only
"""graph-ui: nickname mining and alias candidates, without word lists (graph-ui/nickname_detect.py,
graph-ui/app.py). Filler is what the chat itself writes in lower case, media placeholders are the
lines a chat repeats, a greeting is a position, case forms are a length rule, a role address is a
local part the graph sees at many domains."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "graph-ui"))
import nickname_detect as nd  # noqa: E402


def test_names_compare_across_scripts_through_the_library():
    assert nd._skeleton("Кирилл") == nd._skeleton("Kirill") == nd._skeleton("Kiriill")
    assert nd.latin("Донат") == "donat"
    roots = nd.name_roots("Kirill Vetrov", [])
    assert nd._matches_root("Кирыч", roots) and nd._matches_root("Кирюня", roots)


def test_a_greeting_is_a_position_not_a_word():
    for s, name in (("привет Донч", "Донч"), ("спасибо тебе Кирилл!", "Кирилл"), ("hey Kirill", "Kirill"),
                    ("dobry den Marek", "Marek")):
        m = nd._CLOSING_NAME_RE.match(s)
        assert m and m.group(1) == name, s
    assert nd._CLOSING_NAME_RE.match("я пошел к Кириллу домой") is None


def test_media_placeholders_are_the_lines_a_chat_repeats():
    msgs = [("A", "🩷 Sticker")] * 12 + [("A", "🖼 Photo _(missing)_")] * 11 + [("A", "😂 Донч")]
    boiler = nd.placeholder_lines(msgs)
    assert boiler == {"🩷 Sticker", "🖼 Photo _(missing)_"}


def test_case_forms_collapse_by_a_length_rule():
    cand = {"Федя": {"count": 5}, "Феди": {"count": 1}, "Федор": {"count": 2}}
    assert nd.collapse_inflections(["Федя", "Феди", "Федю", "Федор", "Федора", "Кирыч"], cand) == ["Федя", "Федор", "Кирыч"]
    assert not nd.same_word("Федя", "Федор") and nd.same_word("Кирилла", "Кирилл")


def test_filler_is_what_the_chat_writes_in_lower_case():
    msgs = [("A", "Ну давай. ну ладно, ну хорошо, ну да, ну нет"), ("B", "Донч, ну что"), ("A", "Донч, привет")]
    common = nd.corpus_common_words(msgs)
    cand = nd.gather_candidates(["Ну, давай", "Донч, привет", "Донч"], set(), common)
    assert "Донч" in cand and "Ну" not in cand


@pytest.fixture
def app(monkeypatch):
    sys.modules.pop("app", None)
    import app as A
    rows = [{"e": e} for e in ("billing@a.example", "billing@b.example", "billing@c.example",
                               "donat.s@a.example", "donat@b.example", "olga@c.example")]

    class S:
        def run(self, *a, **k):
            return rows

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    monkeypatch.setattr(A, "_driver", type("D", (), {"session": lambda self: S()})())
    monkeypatch.setattr(A, "load_roster", lambda: {"1": {"canonical": "Olga Lind", "aliases": []}})
    A._role_cache.update(at=0.0, parts=frozenset())
    return A


def test_a_role_address_is_one_the_graph_sees_at_many_domains(app):
    assert app._role_localparts() == frozenset({"billing"})
    out = app.detect_candidates([{"name": "billing@z.example", "mentions": 9}, {"name": "donat@z.example", "mentions": 1},
                                 {"name": "jobs@z.example", "mentions": 5}, {"name": "olga@z.example", "mentions": 2}],
                                "Донат", [])
    names = [c["name"] for c in out]
    assert "billing@z.example" not in names
    assert names[0] == "donat@z.example"                       # his own address, found across scripts
    assert names.index("olga@z.example") < names.index("jobs@z.example")   # a person's before a role's


def test_a_form_said_to_many_people_is_not_one_persons_nickname():
    msgs = ["Йоу, как дела", "Донч, ты где?", "Донч", "привет Донч"]
    assert {"йоу", "донч"} <= nd.address_forms(msgs)
    cand = nd.gather_candidates(msgs, nd.name_roots("Донат", []), set(), generic={"йоу": 40})
    assert cand["Донч"]["score"] > 1 and cand["Йоу"]["score"] < 0.1     # said to forty people: weak evidence
    # a form from the person's own name stays, however many people are called so
    cand = nd.gather_candidates(["Донат, привет"], nd.name_roots("Донат", []), set(), generic={"донат": 9})
    assert cand["Донат"]["score"] == 3                  # vocative 2 + name root 1, not divided
