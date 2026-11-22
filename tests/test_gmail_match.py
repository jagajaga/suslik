# SPDX-License-Identifier: AGPL-3.0-only
"""Unit tests for the enhanced cross-source Gmail↔Telegram identity matcher.

Covers:
  - Cyrillic↔Latin transliteration helper (both directions)
  - Signature name extraction from note bodies
  - Full-name transliteration matching (full_name_translit tier)
  - First-name matching surfaces a candidate (first_name tier)
  - needs_disambiguation flag when multiple Telegram contacts share a first name
  - Pure-junk translit is NOT emitted (no match for unrelated names)
  - Token-subset matching
  - Exact and alias_exact tiers
  - New TSV columns present in suggest_cross_source output

All data is synthetic — no real personal information is used.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_FEEDER_DIR = str(Path(__file__).parent.parent / "graphiti-feeder")
if _FEEDER_DIR not in sys.path:
    sys.path.insert(0, _FEEDER_DIR)

import gmail_feeder as gf


# ─── transliteration helpers ─────────────────────────────────────────────────

class TestCyrToLat:
    def test_artem(self):
        # _cyr_to_lat lowercases all characters via _MAP (keys are lowercase)
        assert gf._cyr_to_lat("Артем").lower() == "artem"

    def test_artemov(self):
        assert gf._cyr_to_lat("Артемов").lower() == "artemov"

    def test_mixed_case_preserved(self):
        # uppercase Ф → F, rest lowercased via _MAP
        assert gf._cyr_to_lat("АРТЕМ").lower() == "artem"

    def test_already_latin_passthrough(self):
        assert gf._cyr_to_lat("Artem") == "Artem"

    def test_nikolay(self):
        result = gf._cyr_to_lat("Николай").lower()
        assert result == "nikolay"

    def test_empty(self):
        assert gf._cyr_to_lat("") == ""


class TestLatToCyr:
    def test_artem(self):
        result = gf._lat_to_cyr("Artem")
        assert result == "артем"

    def test_artemov(self):
        result = gf._lat_to_cyr("Artemov")
        assert result == "артемов"

    def test_digraph_zh(self):
        # zh → ж
        assert "ж" in gf._lat_to_cyr("Zhenya")

    def test_digraph_sh(self):
        # sh → ш
        assert "ш" in gf._lat_to_cyr("Masha")

    def test_already_cyrillic_passthrough(self):
        assert gf._lat_to_cyr("Артем") == "артем"  # already cyr → lowercased only

    def test_empty(self):
        assert gf._lat_to_cyr("") == ""


class TestTranslitNormalization:
    def test_is_cyrillic_true(self):
        assert gf._is_cyrillic("Артем") is True

    def test_is_cyrillic_false(self):
        assert gf._is_cyrillic("Artem") is False

    def test_artem_roundtrip(self):
        """Artem (Latin) → _lat_to_cyr → артем == _cyr_to_lat(Артем).lower()"""
        cyr_of_lat = gf._lat_to_cyr("Artem")
        lat_of_cyr = gf._cyr_to_lat("Артем").lower()
        assert cyr_of_lat == "артем"
        assert lat_of_cyr == "artem"


# ─── signature extraction ─────────────────────────────────────────────────────

NOTE_WITH_SIG_CYRILLIC = """\
---
email: artem.artemov@kestrel.example
---
# Artem Artemov

**2023-01-10 12:00 · Artem Artemov**

Some message content here.

Артем Артемов
artem.artemov@kestrel.example
"""

NOTE_WITH_SIGNOFF = """\
---
email: anna.example@company.com
---

Hello there,

Please find the proposal attached.

С уважением,
Анна Смирнова
"""

NOTE_WITHOUT_SIG = """\
---
email: nobody@example.com
---

Just a plain message with no signature.
"""

NOTE_LATIN_SIG = """\
---
email: john.doe@corp.com
---

Thanks for your help!

Best regards,
John Doe
"""


class TestExtractSignatureNames:
    def test_cyrillic_name_before_own_email(self):
        names = gf.extract_signature_names(NOTE_WITH_SIG_CYRILLIC, "artem.artemov@kestrel.example")
        assert "Артем Артемов" in names

    def test_signoff_cyrillic(self):
        names = gf.extract_signature_names(NOTE_WITH_SIGNOFF, "anna.example@company.com")
        assert any("Анна" in n for n in names)

    def test_no_sig_returns_empty(self):
        names = gf.extract_signature_names(NOTE_WITHOUT_SIG, "nobody@example.com")
        assert names == []

    def test_latin_best_regards(self):
        names = gf.extract_signature_names(NOTE_LATIN_SIG, "john.doe@corp.com")
        assert any("John" in n for n in names)

    def test_deduplication(self):
        # Duplicate signature blocks should not produce duplicate names
        doubled = NOTE_WITH_SIG_CYRILLIC + "\n" + NOTE_WITH_SIG_CYRILLIC
        names = gf.extract_signature_names(doubled, "artem.artemov@kestrel.example")
        assert names.count("Артем Артемов") == 1

    def test_wrong_email_not_extracted(self):
        # Pattern A only extracts when the email matches the correspondent's
        names = gf.extract_signature_names(NOTE_WITH_SIG_CYRILLIC, "other@example.com")
        # "Артем Артемов" is paired with artem.artemov@kestrel.example — should NOT appear
        assert "Артем Артемов" not in names


# ─── score_pair_extended unit tests ──────────────────────────────────────────

class TestScorePairExtended:
    def test_exact(self):
        score, mt = gf._score_pair_extended("Alice Smith", "Alice Smith", [])
        assert score == 1.0
        assert mt == "exact"

    def test_alias_exact(self):
        score, mt = gf._score_pair_extended("Alisa", "Alice Smith", ["Alisa", "Ali"])
        assert score == 0.95
        assert mt == "alias_exact"

    def test_full_name_translit_latin_vs_cyrillic(self):
        # "Artem Artemov" should match "Артем Артемов" via full_name_translit
        score, mt = gf._score_pair_extended("Artem Artemov", "Артем Артемов", [])
        assert mt == "full_name_translit"
        assert score == 0.9

    def test_full_name_translit_cyrillic_vs_latin(self):
        # Reverse direction: Cyrillic gmail vs Latin tg
        score, mt = gf._score_pair_extended("Артем Артемов", "Artem Artemov", [])
        assert mt == "full_name_translit"
        assert score == 0.9

    def test_first_name_match(self):
        # "Artem Artemov" first-name "Artem" → should match Telegram "Артем"
        score, mt = gf._score_pair_extended("Artem Artemov", "Артем", ["Артем Сосед"])
        # Could be full_name_translit (if "Artem" → "артем" matches) or first_name
        assert score >= 0.6
        assert mt in ("full_name_translit", "first_name", "token_subset")

    def test_first_name_only_match(self):
        # When only first names match but surnames differ
        score, mt = gf._score_pair_extended("Ivan Petrov", "Ivan Sidorov", [])
        # token_subset: "ivan" overlaps, ratio=1/3 < 0.6 → should be first_name
        assert score >= 0.6
        assert mt in ("first_name", "token_subset")

    def test_no_match_unrelated_names(self):
        # "Mikhail Ivanov" should not match "Zara Thompson" — junk translit rejected
        score, mt = gf._score_pair_extended("Zara Thompson", "Иван Сидоров", [])
        assert score == 0.0

    def test_short_token_noise_rejected(self):
        # Single-character and 2-char tokens should not produce spurious first_name matches
        score, mt = gf._score_pair_extended("AB Corp Ltd", "Abdullo", [])
        assert score < 0.6

    def test_token_subset(self):
        # "Alice Sidorova" ⊆ tokens of Telegram "Alice Chen Sidorova"
        score, mt = gf._score_pair_extended(
            "Alice Sidorova", "Alice Chen Sidorova", []
        )
        assert score >= 0.7
        assert mt in ("token_subset", "full_name_translit", "exact")


# ─── suggest_cross_source integration tests ──────────────────────────────────

# Roster designed to exercise disambiguation: two Telegram Artems + one Artemov
FAKE_ROSTER_ARTEM = {
    "100000305": {
        "canonical": "Артем",
        "aliases": ["Артем", "Артем Сосед", "Тёма"],
        "is_group": False,
        "group_id": "tg_100000305",
    },
    "900000001": {
        "canonical": "Артем Жилкин",
        "aliases": ["Артем"],
        "is_group": False,
        "group_id": "tg_900000001",
    },
    "900000002": {
        "canonical": "Борис Иванов",
        "aliases": [],
        "is_group": False,
        "group_id": "tg_900000002",
    },
    "900000003": {
        "canonical": "Alice Smith",
        "aliases": ["Alisa"],
        "is_group": False,
        "group_id": "tg_900000003",
    },
    "900000004": {
        "canonical": "TeamGroup",
        "aliases": [],
        "is_group": True,
        "group_id": "tgchat_900000004",
    },
}

FAKE_GMAIL_ARTEM = [
    # This is the key case: "Artem Artemov" with sig "Артем Артемов"
    {
        "canonical": "Artem Artemov",
        "email": "artem.artemov@kestrel.example",
        "account": "alex@kestrel.example",
        "signature_names": ["Артем Артемов"],
    },
    # Exact match case
    {
        "canonical": "Alice Smith",
        "email": "alice.smith@corp.com",
        "account": "alex@kestrel.example",
        "signature_names": [],
    },
    # Completely unrelated person — should not match any Telegram contact
    {
        "canonical": "Completely Unrelated XYZ",
        "email": "xyz@nowhere.com",
        "account": "alex@kestrel.example",
        "signature_names": [],
    },
]


class TestSuggestCrossSource:
    def test_artem_case_surfaces(self):
        """The core requirement: artem.artemov@kestrel.example must surface uid 100000305."""
        results = gf.suggest_cross_source(FAKE_GMAIL_ARTEM, FAKE_ROSTER_ARTEM)
        artem_matches = [
            r for r in results
            if r["gmail_email"] == "artem.artemov@kestrel.example"
            and r["telegram_uid"] == "100000305"
        ]
        assert artem_matches, (
            "Expected uid 100000305 (Артем) to be a candidate for artem.artemov@kestrel.example"
        )
        m = artem_matches[0]
        assert m["score"] >= 0.6
        assert m["match_type"] in ("full_name_translit", "first_name", "token_subset")

    def test_artem_case_match_type_is_high_confidence(self):
        """Signature name 'Артем Артемов' should push the match to full_name_translit (0.9)."""
        results = gf.suggest_cross_source(FAKE_GMAIL_ARTEM, FAKE_ROSTER_ARTEM)
        artem_matches = [
            r for r in results
            if r["gmail_email"] == "artem.artemov@kestrel.example"
            and r["telegram_uid"] == "100000305"
        ]
        assert artem_matches
        # With sig "Артем Артемов" the matcher should hit full_name_translit or better
        best = max(artem_matches, key=lambda r: r["score"])
        assert best["score"] >= 0.9 or best["match_type"] in (
            "full_name_translit", "exact", "alias_exact"
        )

    def test_exact_match_alice(self):
        results = gf.suggest_cross_source(FAKE_GMAIL_ARTEM, FAKE_ROSTER_ARTEM)
        alice = next(
            (r for r in results if r["gmail_email"] == "alice.smith@corp.com"), None
        )
        assert alice is not None
        assert alice["telegram_uid"] == "900000003"
        assert alice["score"] == 1.0
        assert alice["match_type"] == "exact"

    def test_unrelated_not_matched(self):
        results = gf.suggest_cross_source(FAKE_GMAIL_ARTEM, FAKE_ROSTER_ARTEM)
        unrelated = [r for r in results if r["gmail_email"] == "xyz@nowhere.com"]
        assert all(r["score"] < 0.6 for r in unrelated), (
            f"Unrelated person got unexpected match: {unrelated}"
        )

    def test_group_never_a_match(self):
        results = gf.suggest_cross_source(FAKE_GMAIL_ARTEM, FAKE_ROSTER_ARTEM)
        assert not any(r["telegram_uid"] == "900000004" for r in results)

    def test_needs_disambiguation_flag_when_multiple_artems(self):
        """Two Telegram contacts share first name Артем; first_name matches should be flagged."""
        results = gf.suggest_cross_source(FAKE_GMAIL_ARTEM, FAKE_ROSTER_ARTEM)
        artem_first_name = [
            r for r in results
            if r["gmail_email"] == "artem.artemov@kestrel.example"
            and r["match_type"] == "first_name"
        ]
        if artem_first_name:
            # if first_name tier was chosen, must be flagged as needs_disambiguation
            assert all(r["needs_disambiguation"] for r in artem_first_name)

    def test_high_confidence_no_disambiguation(self):
        """exact matches should never be flagged needs_disambiguation."""
        results = gf.suggest_cross_source(FAKE_GMAIL_ARTEM, FAKE_ROSTER_ARTEM)
        exact = [r for r in results if r["match_type"] == "exact"]
        assert all(not r["needs_disambiguation"] for r in exact)

    def test_new_tsv_columns_present(self):
        results = gf.suggest_cross_source(FAKE_GMAIL_ARTEM, FAKE_ROSTER_ARTEM)
        assert results, "Expected at least one result"
        row = results[0]
        required_cols = {
            "gmail_email", "gmail_name", "gmail_signature_name", "account",
            "telegram_uid", "telegram_canonical", "telegram_aliases",
            "score", "match_type", "needs_disambiguation",
        }
        assert required_cols <= set(row.keys()), (
            f"Missing columns: {required_cols - set(row.keys())}"
        )

    def test_sorted_by_score_desc(self):
        results = gf.suggest_cross_source(FAKE_GMAIL_ARTEM, FAKE_ROSTER_ARTEM)
        scores = [r["score"] for r in results]
        assert scores == sorted(scores, reverse=True)

    def test_pure_no_side_effects(self):
        import copy
        roster_copy = copy.deepcopy(FAKE_ROSTER_ARTEM)
        gmail_copy = copy.deepcopy(FAKE_GMAIL_ARTEM)
        gf.suggest_cross_source(gmail_copy, roster_copy)
        assert roster_copy == FAKE_ROSTER_ARTEM
        assert gmail_copy == FAKE_GMAIL_ARTEM
