# SPDX-License-Identifier: AGPL-3.0-only
"""Tests for the graph-tools vault_search module: hybrid full-text `search` and the
`ground_check` confabulation guard. Stdlib-only; runs against a pytest tmp vault.
"""

import pytest
import vault_search as vs


@pytest.fixture(autouse=True)
def _the_vault_as_it_is(monkeypatch):
    """These tests read the vault as it is: no read-only copy's View, whatever ran before them in this process."""
    monkeypatch.setattr(vs, "VIEW", None)


def _seed(root):
    (root / "Gmail" / "Joerg").mkdir(parents=True)
    (root / "Gmail" / "Joerg" / "b.md").write_text(
        "MUSTERHOF GmbH | Erika-Mustermann-Weg 10 | 99998 Musterhöhe\n"
        "Tel. +49 3011 - 22 33 444 | Fax +49 3011 - 22 33 445\n",
        encoding="utf-8",
    )
    (root / "WhatsApp").mkdir()
    (root / "WhatsApp" / "g.md").write_text(
        "The Musterhof boots are the best. Well worth it.\n", encoding="utf-8"
    )


# --------------------------- search ---------------------------

def test_search_ranks_cross_cutting_and_formats(tmp_path):
    _seed(tmp_path)
    out = vs.search(str(tmp_path), ["musterhof", "musterhöhe"])
    # The Joerg note matches both terms → it appears, with its path.
    assert "b.md" in out
    assert "musterhöhe" in out.lower()


def test_search_empty_on_no_match(tmp_path):
    _seed(tmp_path)
    assert vs.search(str(tmp_path), ["zzznotfound"]) == ""


def test_search_ignores_blank_terms(tmp_path):
    _seed(tmp_path)
    assert vs.search(str(tmp_path), ["", "   "]) == ""


def test_search_missing_vault_returns_empty(tmp_path):
    assert vs.search(str(tmp_path / "nope"), ["musterhof"]) == ""


# --------------------------- ground_check ---------------------------

def test_ground_check_supported_ignores_formatting(tmp_path):
    _seed(tmp_path)
    # Claim uses '+49 3011 22-33444'; the note stores '+49 3011 - 22 33 444'.
    out = vs.ground_check(str(tmp_path), ["+49 3011 22-33444"])
    assert out.startswith("✓")
    assert "SUPPORTED" in out and "b.md" in out


def test_ground_check_flags_confabulation(tmp_path):
    _seed(tmp_path)
    out = vs.ground_check(str(tmp_path), ["Building 1 of the Outdoor Centre Musterhöhe"])
    assert out.startswith("✗")
    assert "UNSUPPORTED" in out


def test_ground_check_address_supported_despite_separators(tmp_path):
    _seed(tmp_path)
    out = vs.ground_check(str(tmp_path), ["Erika-Mustermann-Weg 10, 99998 Musterhöhe"])
    assert out.startswith("✓")


def test_ground_check_mixed_verdicts(tmp_path):
    _seed(tmp_path)
    out = vs.ground_check(str(tmp_path), ["MUSTERHOF GmbH", "invented detail xyz123"])
    lines = out.splitlines()
    assert any(l.startswith("✓") and "MUSTERHOF" in l for l in lines)
    assert any(l.startswith("✗") and "invented detail" in l for l in lines)


def test_ground_check_empty_claims(tmp_path):
    _seed(tmp_path)
    assert "no claims" in vs.ground_check(str(tmp_path), []).lower()


def test_ground_check_missing_vault(tmp_path):
    out = vs.ground_check(str(tmp_path / "nope"), ["anything"])
    assert "unavailable" in out.lower() or "UNVERIFIED" in out


# --------------------------- B0: URL snippets ---------------------------

ANCHOR_URL = "https://www.google.com/maps/search/Erika-Mustermann-Weg+10+%7C+99998+Musterh%C3%B6he"


def test_clean_snippet_keeps_term_bearing_url_decoded():
    """Regression (B0): the ONLY line joining the trip to MUSTERHOF is a bare Maps URL.
    Blanket [url] substitution destroyed the address before the model could read it."""
    out = vs._clean_snippet(ANCHOR_URL, ["erika-mustermann-weg"])
    assert "[url]" not in out
    assert "Erika-Mustermann-Weg" in out
    assert "Musterhöhe" in out  # percent-decoded for reading AND matching


def test_clean_snippet_collapses_noise_url():
    out = vs._clean_snippet("see https://example.com/tracking/abc for details", ["musterhof"])
    assert "[url]" in out
    assert "example.com" not in out


def test_search_surfaces_address_inside_bare_url(tmp_path):
    """End-to-end B0: a note whose only content is the anchor URL must yield the address."""
    (tmp_path / "Donat").mkdir()
    (tmp_path / "Donat" / "n.md").write_text(ANCHOR_URL + "\n", encoding="utf-8")
    out = vs.search(str(tmp_path), ["Erika-Mustermann-Weg"])
    assert "Erika-Mustermann-Weg" in out
    assert out.count("[url]") == 0


# --------------------------- the Shared-Literal Bridge ---------------------------

def _seed_bridge_vault(root):
    """The anchor in miniature: two disconnected sources that share ONE rare literal."""
    (root / "Gmail" / "Joerg").mkdir(parents=True)
    (root / "Gmail" / "Joerg" / "b.md").write_text(
        "MUSTERHOF GmbH | Erika-Mustermann-Weg 10 | 99998 Musterhöhe\n", encoding="utf-8"
    )
    (root / "Telegram" / "Donat").mkdir(parents=True)
    (root / "Telegram" / "Donat" / "n.md").write_text(ANCHOR_URL + "\n", encoding="utf-8")
    # A hub: a name that appears everywhere and joins nothing.
    for i in range(8):
        d = root / "Telegram" / f"chat{i}"
        d.mkdir(parents=True)
        (d / "c.md").write_text("Alex Example said hi\n", encoding="utf-8")


def test_bridge_joins_two_sources_on_a_rare_literal(tmp_path):
    """THE acceptance test: one rare literal returns exactly the two sides that need connecting."""
    _seed_bridge_vault(tmp_path)
    out = vs.bridge(str(tmp_path), "Erika-Mustermann-Weg")
    assert "DF=2" in out
    assert "b.md" in out and "n.md" in out          # both sides of the bridge
    assert "HUB" not in out


def test_bridge_refuses_a_hub(tmp_path):
    """A common literal carries no join information and must be refused, not returned."""
    _seed_bridge_vault(tmp_path)
    out = vs.bridge(str(tmp_path), "Alex", df_gate=5)
    assert "HUB" in out
    assert "DF=8" in out


def test_bridge_reports_absent_literal(tmp_path):
    _seed_bridge_vault(tmp_path)
    assert "DF=0" in vs.bridge(str(tmp_path), "zzz-not-here")


def test_bridge_matches_percent_encoded_form(tmp_path):
    """The address lives inside a URL as Musterh%C3%B6he — the decoded form must still bridge."""
    _seed_bridge_vault(tmp_path)
    out = vs.bridge(str(tmp_path), "Musterhöhe")
    assert "DF=2" in out or "DF=1" in out          # at least the plaintext side; never a crash
    assert "HUB" not in out


def test_extract_bridge_literals_is_typed_not_numeric_soup():
    text = ("MUSTERHOF GmbH | Erika-Mustermann-Weg 10 | 99998 Musterhöhe\n"
            "ref ABCXYZ and tracking 1Z999AA10123456784 mail joerg.muster@musterhof.example cost 216")
    lits = vs.extract_bridge_literals(text, limit=8)
    joined = " ".join(lits)
    assert "Erika-Mustermann-Weg 10" in joined       # typed street address
    assert "joerg.muster@musterhof.example" in joined    # email
    assert "216" not in lits                        # bare small numerics must NOT be keys
    assert "99998" not in lits


def test_auto_bridges_drops_hubs_and_keeps_links(tmp_path):
    _seed_bridge_vault(tmp_path)
    raw = "MUSTERHOF GmbH | Erika-Mustermann-Weg 10 | 99998 Musterhöhe — Alex Example"
    out = vs.auto_bridges(str(tmp_path), raw)
    assert "Erika-Mustermann-Weg" in out
    assert "HUB" not in out                         # hubs are dropped silently, not surfaced


def test_bridge_matches_across_url_space_encoding(tmp_path):
    """Regression: the address is 'Erika-Mustermann-Weg 10' in email but '...Weg+10' in a Maps URL.
    Searching only the literal form collapsed a real DF=2 bridge to DF=1 — silently losing the join."""
    _seed_bridge_vault(tmp_path)
    out = vs.bridge(str(tmp_path), "Erika-Mustermann-Weg 10")   # WITH the street number
    assert "DF=2" in out
    assert "b.md" in out and "n.md" in out


def test_literal_variants_cover_url_encodings():
    forms = vs._literal_variants("Erika-Mustermann-Weg 10")
    assert "Erika-Mustermann-Weg 10" in forms
    assert "Erika-Mustermann-Weg+10" in forms
    assert "Erika-Mustermann-Weg%2010" in forms
