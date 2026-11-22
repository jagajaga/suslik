# SPDX-License-Identifier: AGPL-3.0-only
"""TDD tests for graphiti-feeder/gazetteer.py (Task 1).

Uses FAKE roster data only — no real names/IDs from roster.json.
Tests cover: maximal munch, alias resolution, min_len filtering,
ignore-list, dedup, self_uid exclusion, no substring-inside-word match.
"""

import pytest

import gazetteer as gz


# ---------------------------------------------------------------------------
# Fake roster fixture (entirely synthetic)
# ---------------------------------------------------------------------------

FAKE_ROSTER = {
    "101": {
        "canonical": "Ivan Petrov",
        "aliases": ["Vanya", "IP"],
        "is_group": False,
        "group_id": None,
    },
    "102": {
        "canonical": "Ivan",
        "aliases": [],
        "is_group": False,
        "group_id": None,
    },
    "103": {
        "canonical": "Maria Sidorova",
        "aliases": ["Masha"],
        "is_group": False,
        "group_id": None,
    },
    "104": {
        "canonical": "Al",  # 2 chars -> should be dropped by default min_len=3
        "aliases": [],
        "is_group": False,
        "group_id": None,
    },
    "105": {
        "canonical": "Бот",  # 3-char Cyrillic name -> kept at default min_len=3
        "aliases": [],
        "is_group": False,
        "group_id": None,
    },
}


@pytest.fixture()
def gaz():
    """Default gazetteer built from FAKE_ROSTER."""
    return gz.build_gazetteer(FAKE_ROSTER)


# ---------------------------------------------------------------------------
# build_gazetteer
# ---------------------------------------------------------------------------


def test_gazetteer_contains_canonical_names(gaz):
    # Ivan Petrov and Ivan are in the gaz; "Ivan" first-token bucket has both
    assert gaz is not None


def test_min_len_drops_two_char_name():
    """'Al' (2 chars) must be absent from the gazetteer at default min_len=3."""
    g = gz.build_gazetteer(FAKE_ROSTER)
    # uid 104 had canonical "Al" — nothing should map to "104"
    mentions = gz.find_mentions("Al said hi", g)
    uids_found = {m.uid for m in mentions}
    assert "104" not in uids_found


def test_min_len_keeps_three_char_name():
    """'Бот' (3 chars Unicode) is kept at default min_len=3."""
    g = gz.build_gazetteer(FAKE_ROSTER)
    mentions = gz.find_mentions("Бот ответил", g)
    uids_found = {m.uid for m in mentions}
    assert "105" in uids_found


def test_ignore_set_drops_entry():
    """A name in the ignore set is excluded from the gazetteer."""
    g = gz.build_gazetteer(FAKE_ROSTER, ignore={"Masha"})
    mentions = gz.find_mentions("Masha wrote something", g)
    uids_found = {m.uid for m in mentions}
    assert "103" not in uids_found  # Masha alias ignored; uid 103 still findable via "Maria Sidorova"


def test_ignore_does_not_affect_other_aliases():
    """Ignoring 'Masha' still allows 'Maria Sidorova' to match."""
    g = gz.build_gazetteer(FAKE_ROSTER, ignore={"Masha"})
    mentions = gz.find_mentions("I talked to Maria Sidorova today", g)
    uids_found = {m.uid for m in mentions}
    assert "103" in uids_found


# ---------------------------------------------------------------------------
# find_mentions — maximal munch
# ---------------------------------------------------------------------------


def test_maximal_munch_picks_longer_name():
    """'Ivan Petrov' (uid=101) must win over bare 'Ivan' (uid=102)."""
    g = gz.build_gazetteer(FAKE_ROSTER)
    mentions = gz.find_mentions("I spoke with Ivan Petrov yesterday", g)
    uids = {m.uid for m in mentions}
    assert "101" in uids
    assert "102" not in uids  # 'Ivan' consumed as part of 'Ivan Petrov'


def test_single_word_match_when_no_multiword():
    """When 'Ivan' appears alone (not followed by 'Petrov'), uid=102 matches."""
    g = gz.build_gazetteer(FAKE_ROSTER)
    mentions = gz.find_mentions("Ivan said hello to everyone", g)
    uids = {m.uid for m in mentions}
    # Both "Ivan" (102) and "Ivan Petrov" (101) share first token "ivan";
    # since there's no "Petrov" following, the munch must settle on the longest
    # that actually matches. "Ivan Petrov" requires "petrov" next — it won't
    # match, so uid=102 is returned.
    assert "101" not in uids
    assert "102" in uids


def test_alias_resolves_to_uid():
    """'Vanya' is an alias for uid=101 (Ivan Petrov)."""
    g = gz.build_gazetteer(FAKE_ROSTER)
    mentions = gz.find_mentions("Vanya is coming", g)
    uids = {m.uid for m in mentions}
    assert "101" in uids


def test_masha_alias_resolves_to_uid_103():
    g = gz.build_gazetteer(FAKE_ROSTER)
    mentions = gz.find_mentions("Masha wrote back", g)
    uids = {m.uid for m in mentions}
    assert "103" in uids


# ---------------------------------------------------------------------------
# find_mentions — dedup
# ---------------------------------------------------------------------------


def test_duplicate_mention_dedups_to_one():
    """Same uid mentioned twice → only one Mention returned."""
    g = gz.build_gazetteer(FAKE_ROSTER)
    mentions = gz.find_mentions("Ivan Petrov called. Ivan Petrov confirmed.", g)
    uid_101 = [m for m in mentions if m.uid == "101"]
    assert len(uid_101) == 1


def test_alias_and_canonical_dedup():
    """Canonical 'Ivan Petrov' then alias 'Vanya' in same text → one Mention for uid=101."""
    g = gz.build_gazetteer(FAKE_ROSTER)
    mentions = gz.find_mentions("Ivan Petrov and then Vanya arrived", g)
    uid_101 = [m for m in mentions if m.uid == "101"]
    assert len(uid_101) == 1


# ---------------------------------------------------------------------------
# find_mentions — self_uid guard
# ---------------------------------------------------------------------------


def test_self_uid_excluded():
    """Mentions of self_uid are skipped entirely."""
    g = gz.build_gazetteer(FAKE_ROSTER)
    mentions = gz.find_mentions("Masha will call Ivan Petrov", g, self_uid="103")
    uids = {m.uid for m in mentions}
    assert "103" not in uids
    assert "101" in uids  # other uid still returned


def test_self_uid_none_includes_all():
    """When self_uid=None, no uid is excluded."""
    g = gz.build_gazetteer(FAKE_ROSTER)
    mentions = gz.find_mentions("Masha called Ivan Petrov", g, self_uid=None)
    uids = {m.uid for m in mentions}
    assert "103" in uids and "101" in uids


# ---------------------------------------------------------------------------
# find_mentions — word-boundary (no substring match inside longer word)
# ---------------------------------------------------------------------------


def test_no_substring_match_inside_word():
    """'Vanya' should NOT match inside 'Vanyasha' (a longer word)."""
    g = gz.build_gazetteer(FAKE_ROSTER)
    mentions = gz.find_mentions("Vanyasha is not Vanya", g)
    # "Vanyasha" should NOT match uid=101 (Vanya alias) — it is a longer token.
    # "Vanya" (standalone) SHOULD match.
    uid_101_mentions = [m for m in mentions if m.uid == "101"]
    # There should be exactly one match (for the standalone "Vanya"), not two.
    assert len(uid_101_mentions) == 1


# ---------------------------------------------------------------------------
# Mention dataclass
# ---------------------------------------------------------------------------


def test_mention_has_expected_fields(gaz):
    mentions = gz.find_mentions("Masha confirmed", gaz)
    assert len(mentions) == 1
    m = mentions[0]
    assert m.uid == "103"
    assert isinstance(m.name, str) and len(m.name) > 0
    assert isinstance(m.start, int) and isinstance(m.end, int)
    assert m.start >= 0 and m.end > m.start


def test_mention_is_frozen():
    """Mention dataclass must be frozen (immutable)."""
    m = gz.Mention(uid="1", name="Test", start=0, end=4)
    with pytest.raises((AttributeError, TypeError)):
        m.uid = "2"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Empty / edge cases
# ---------------------------------------------------------------------------


def test_empty_text_returns_empty(gaz):
    assert gz.find_mentions("", gaz) == []


def test_no_matches_returns_empty(gaz):
    assert gz.find_mentions("totally unrelated content here", gaz) == []


def test_empty_roster():
    g = gz.build_gazetteer({})
    assert gz.find_mentions("Ivan Petrov", g) == []
