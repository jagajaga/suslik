# SPDX-License-Identifier: AGPL-3.0-only
"""config/graph_backend.py: the Memgraph specifics of our Cypher.

The regexes are exercised with Python's `re.fullmatch`, which matches the whole value as `=~` does
in Memgraph; the patterns use only groups, alternation and `[\\s\\S]`, which ECMAScript (Memgraph)
and Python read alike. Memgraph ran these patterns on a full copy of the production graph as well.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from neo4j.time import DateTime

import graph_backend as gb


# ── iso(): the ISO form every reader expects ───────────────────────────────────────────────────

# The form our outputs always had (it was the old database's toString(datetime), recorded on the
# production server): seconds always, the fraction without trailing zeros, 'Z' for UTC.
ISO_FORMS = [
    ("2026-06-17T14:56:00Z", "2026-06-17T14:56:00Z"),
    ("2026-06-17T14:56:00.120Z", "2026-06-17T14:56:00.12Z"),
    ("2026-06-17T14:56:07.123450Z", "2026-06-17T14:56:07.12345Z"),
    ("2026-06-17T14:56:07.000000001Z", "2026-06-17T14:56:07.000000001Z"),
    ("2026-06-17T14:56:07+02:00", "2026-06-17T14:56:07+02:00"),
]


def _driver_value(text: str) -> DateTime:
    """The DateTime the driver would return for `text` (offset form)."""
    base, frac, off = re.fullmatch(r"(.{19})(?:\.(\d+))?(Z|[+-]\d\d:\d\d)", text).groups()
    nanos = int((frac or "0").ljust(9, "0"))
    tz = timezone.utc if off == "Z" else timezone(timedelta(hours=int(off[:3]), minutes=int(off[0] + off[4:])))
    d = datetime.fromisoformat(base)
    return DateTime(d.year, d.month, d.day, d.hour, d.minute, d.second, nanos, tzinfo=tz)


@pytest.mark.parametrize("given,expected", ISO_FORMS)
def test_iso_keeps_the_established_form(given, expected):
    assert gb.iso(_driver_value(given)) == expected


def test_iso_of_memgraph_value_drops_the_zone_name():
    # Memgraph hands every UTC value back with the zone 'Etc/UTC'. The zone name is left out on
    # purpose (the docstring says why).
    import pytz
    v = DateTime(2026, 6, 17, 14, 56, 0, 0, tzinfo=pytz.timezone("Etc/UTC"))
    assert gb.iso(v) == "2026-06-17T14:56:00Z"


def test_iso_python_datetime_none_string_and_local():
    assert gb.iso(datetime(2026, 1, 2, 3, 4, 5, 600000, tzinfo=timezone.utc)) == "2026-01-02T03:04:05.6Z"
    assert gb.iso(datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(-timedelta(hours=5, minutes=30)))) \
        == "2026-01-02T03:04:05-05:30"
    assert gb.iso(datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02T03:04:05"
    assert gb.iso(None) is None
    # entity_merge/consolidate store invalid_at as a Python isoformat string: kept as it is
    assert gb.iso("2026-01-02T03:04:05+00:00") == "2026-01-02T03:04:05+00:00"


def test_iso_keeps_date_prefix_and_order():
    # readers take [:10] and sort the strings
    a = gb.iso(_driver_value("2025-12-31T23:59:59Z"))
    b = gb.iso(_driver_value("2026-01-01T00:00:00Z"))
    assert a[:10] == "2025-12-31" and a < b


def test_iso_rows_formats_only_the_named_keys():
    v = _driver_value("2026-06-17T14:56:00Z")
    rows = [{"valid": v, "invalid": None, "other": v}]
    assert gb.iso_rows(rows, "valid", "invalid", "missing") is rows
    assert rows == [{"valid": "2026-06-17T14:56:00Z", "invalid": None, "other": v}]


# ── lower_in / lower_contains / caseless: toLower() without relying on toLower() ─────────────────

def _eq(pattern: str, value: str) -> bool:
    return re.fullmatch(pattern, value) is not None


def test_caseless_whole_value_any_case_cyrillic_and_latin():
    p = gb.caseless(["коля рига", "nikolai petrov"])
    for hit in ("Коля Рига", "КОЛЯ РИГА", "коля рига", "кОЛЯ рИГА", "Nikolai Petrov", "NIKOLAI petrov"):
        assert _eq(p, hit), hit
    for miss in ("Коля", "Коля Рига!", "x Коля Рига", "Коля  Рига", "Nikolai"):
        assert not _eq(p, miss), miss


def test_caseless_treats_punctuation_literally():
    p = gb.caseless(["musterhof.example", "a+b (c)", "x|y", "c:\\path"])
    assert _eq(p, "Musterhof.Example") and _eq(p, "A+B (C)") and _eq(p, "X|Y") and _eq(p, "C:\\Path")
    assert not _eq(p, "musterhofXexample") and not _eq(p, "aab c") and not _eq(p, "x") and not _eq(p, "y")


def test_caseless_letters_become_alternations_not_classes():
    # Memgraph's regex works on UTF-8 bytes: '[кК]' would be a class of four bytes
    assert gb.caseless(["ё1"]) == "((ё|Ё)1)"
    assert "[" not in gb.caseless(["коля"])


def test_caseless_empty_list_matches_nothing():
    for names in ([], [""]):
        p = gb.caseless(names)
        assert p == gb.NEVER
        assert not _eq(p, "") and not _eq(p, "anything")


def test_lower_in_is_a_caseless_regex():
    assert gb.lower_in("n.name", "names") == "n.name =~ $names"
    p = gb.lower_in_value(["Коля Рига", "Nikolai", "", "коля рига"])
    assert _eq(p, "КОЛЯ рига") and _eq(p, "nIKOLAI") and not _eq(p, "Коля")
    assert gb.lower_in_value([]) == gb.NEVER


def _contains(pred_value: list[str], text: str, *, ascii_tolower: bool) -> bool:
    """lower_contains() evaluated in Python: `text CONTAINS t OR toLower(text) CONTAINS t` for any t,
    with toLower() folding ASCII only (Memgraph) or everything (a full Unicode toLower())."""
    low = "".join(c.lower() if c.isascii() else c for c in text) if ascii_tolower else text.lower()
    return any(t in text or t in low for t in pred_value)


def test_lower_contains_predicate():
    assert gb.lower_contains("e.fact", "terms") == \
        "any(t IN $terms WHERE e.fact CONTAINS t OR toLower(e.fact) CONTAINS t)"


@pytest.mark.parametrize("text", [
    "переехал в Мадрид", "МАДРИД", "в мадриде", "Moved to MADRID", "madrid", "MaDrId trip",
])
def test_lower_contains_finds_the_usual_case_forms_even_where_tolower_is_ascii_only(text):
    v = gb.lower_contains_value(["Мадрид", "Madrid"])
    assert _contains(v, text, ascii_tolower=True)        # Memgraph
    assert _contains(v, text, ascii_tolower=False)       # a full Unicode toLower()


def test_lower_contains_value_forms():
    assert gb.lower_contains_value(["Erika mustermann", ""]) == [
        "erika mustermann", "Erika mustermann", "ERIKA MUSTERMANN", "Erika Mustermann"]
    assert not _contains(gb.lower_contains_value(["Мадрид"]), "Madrid", ascii_tolower=True)


# ── starts_word(): the old `(?iU).*\b\Q…\E.*`, in Python ───────────────────────────────────────

@pytest.mark.parametrize("term,text,hit", [
    ("brace", "a warm embrace", False),
    ("brace", "Brace yourself", True),
    ("orth", "worth it, Northern line", False),
    ("Мадрид", "переехал в Мадриде", True),
    ("мадрид", "МАДРИД", True),
    ("бон", "Мадрид", False),
    ("Musterhof.example", "wrote to info@musterhof.example", True),
    ("Musterhof.example", "musterhofXexample", False),
    ("Erika-Mustermann-Weg", "lives at Erika-Mustermann-Weg 5", True),
])
def test_starts_word(term, text, hit):
    assert (gb.starts_word(term).search(text) is not None) is hit


# ── full-text and vectors ───────────────────────────────────────────────────────────────────────

def test_tantivy_query_quotes_words_and_phrases():
    q = gb.tantivy_query(["Berlin", "Erika Mustermann", "Musterhof.example", "berlin", '"; DROP', "--"])
    assert q == ('data.name:"berlin" OR data.fact:"berlin" OR '
                 'data.name:"erika mustermann" OR data.fact:"erika mustermann" OR '
                 'data.name:"musterhof example" OR data.fact:"musterhof example" OR '
                 'data.name:"drop" OR data.fact:"drop"')
    assert gb.tantivy_query(["--", ""]) == ""


def test_fulltext_and_cosine_are_memgraphs():
    call, q = gb.edge_fulltext(["Berlin"])
    assert call.startswith('CALL text_search.search_edges("edge_name_and_fact", $q, {limit: $lim})')
    assert "YIELD edge AS e, score" in call and q == 'data.name:"berlin" OR data.fact:"berlin"'
    # Memgraph's function is the raw cosine in [-1, 1]; thresholds are on the (1 + cos) / 2 scale
    assert gb.cosine("a", "$v") == "((1.0 + vector_search.cosine_similarity(a, $v)) / 2.0)"


def test_a_leftover_graph_backend_other_than_memgraph_is_refused():
    gb.check_backend({})
    gb.check_backend({"GRAPH_BACKEND": " Memgraph "})
    with pytest.raises(RuntimeError, match="Memgraph only"):
        gb.check_backend({"GRAPH_BACKEND": "neo4j"})
    for name in ("backend", "is_memgraph", "lucene_query"):
        assert not hasattr(gb, name), name
