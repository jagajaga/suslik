# SPDX-License-Identifier: AGPL-3.0-only
"""Every guarantee about the raw-text units of the locked-away contours can fail (graph-tools/contour_label.py,
contour_seal.py, rawindex.py, vault_search.py, ask.py, server.py, contours.py): each mutant breaks one in a copy of
the tree, and each test it names must then fail on an assertion, over an unbroken copy that passes every test it
runs first (tests/test_sealed_copy_mutants.py's harness). A test that errors says nothing about the guarantee.

The mutants caught by tests/test_sealed_units_routes.py need its scratch Memgraph and graph-tools' own requirements:
    PEOPLE_GRAPH_TEST_BOLT=bolt://localhost:7695 PEOPLE_GRAPH_TEST_PASSWORD=… pytest tests/test_sealed_units_mutants.py
Without them those are skipped; the rest run anywhere.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

SCRATCH_URI = os.environ.get("PEOPLE_GRAPH_TEST_BOLT")
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_sealed_copy_mutants import COPY, _killed, run_copy  # noqa: E402

TESTS = ["conftest.py", "test_sealed_units.py", "test_sealed_units_routes.py", "test_sealed_copy_routes.py",
         "test_contour_seal.py", "test_contour_label.py", "test_graphtools_ask.py"]
DIRS = COPY + ["keyring"]
# what it breaks, for the planner (scripts/ci-changes.py MUTANT_TARGETS)
COPIED = ("graph-tools/server.py", "graph-tools/contour_label.py", "graph-tools/contour_seal.py",
          "graph-tools/contours.py", "graph-tools/rawindex.py", "graph-tools/vault_search.py", "graph-tools/ask.py")
U = "test_sealed_units.py::"
R = "test_sealed_units_routes.py::"
SERVE = [f"{R}test_the_copy_serves_the_open_unit_and_no_locked_one[{n}]" for n in ("ask", "/memory/ask",
                                                                                     "vault_search", "recall")]
SERVE_ASK = SERVE[:2]
LABELLED = f"{R}test_the_locked_units_and_only_they_are_labelled_and_sealed"
SEALED_LIVE = f"{R}test_a_unit_sealed_while_the_copy_serves_is_never_served_again"
NOT_BACK = f"{R}test_a_sealed_unit_does_not_come_back_on_the_next_update"
ASK_CASE = U + "test_ask_serves_no_withheld_unit_from_any_of_its_readers[{}]"
GT, CL, CS, RI, VS = ("graph-tools/" + f for f in ("server.py", "contour_label.py", "contour_seal.py", "rawindex.py",
                                                     "vault_search.py"))

# (what breaks, file, text, replacement, the tests that must each fail on an assertion)
MUTANTS = [
    # labelling and sealing
    ("contour-label skips the units", CL, "        self.scan_units(defs, rows, census, need, seen)", "        pass",
     [f"{U}test_contour_label_labels_units_as_the_index_cuts_them", LABELLED] + SERVE),
    ("contour-label hashes a unit otherwise than the index cuts it", CL, "                sha = C.sha256(u.body)",
     '                sha = C.sha256(u.body.partition("\\n")[2])',
     [f"{U}test_contour_label_labels_units_as_the_index_cuts_them", LABELLED] + SERVE),
    ("a shared folder is one source", CL,
     '                return "+".join(sorted(set(c.get("graph") or ()))) or c.get("id") or "other"',
     '                return c.get("id") or "other"',
     [f"{U}test_the_folder_says_a_notes_source", f"{U}test_contour_label_labels_units_as_the_index_cuts_them"]),
    ("a unit of several sources takes one floor", "graph-tools/contours.py",
     "            if not all(ok for ok, _ in parts):", "            if not parts[-1][0]:",
     [f"{U}test_a_unit_of_several_sources_waits_for_every_floor_and_carries_them_all"]),
    ("an unchanged note is read again", CL, "            if k is not None and k[:2] == sig:", "            if False:",
     [f"{U}test_an_unchanged_note_is_not_read_again_and_a_changed_one_is"]),
    ("no vault drops the units' labels", CL,
     '            seen.update(k for k in rows if k[0] == "unit")      # not mounted: what is labelled stays',
     "            pass", [f"{U}test_no_vault_mounted_keeps_the_units_labels"]),
    ("contour-seal skips the units", CS, '        for kind in ("edge", "episode", "unit"):',
     '        for kind in ("edge", "episode"):',
     [f"{U}test_contour_seal_seals_the_units_of_a_separate_contour", LABELLED] + SERVE),
    ("contour-seal seals a unit whose text changed since it was labelled", CS,
     "                if sha != rows[(kind, key)].sha256:\n", "                if False:\n",
     [f"{U}test_a_unit_whose_text_changed_since_it_was_labelled_waits_for_the_labeller"]),
    ("a stale sealed unit is never released", CS, "                store.drop(kind, key)\n                n_out += 1",
     "                n_out += 1",
     [f"{U}test_a_sealed_unit_whose_text_is_gone_is_released_once_its_number_is_labelled_open"]),
    ("a sealed unit is released before its number is labelled", CS,
     "            if int(n) in now and label is not None and label.sha256 == now[int(n)]:", "            if True:",
     [f"{U}test_a_sealed_unit_whose_text_is_gone_is_released_once_its_number_is_labelled_open"]),
    # the raw-text index
    ("the index keeps a withheld unit", RI, "                         for u, sha in us if u.n not in locked])",
     "                         for u, sha in us])",
     [f"{U}test_the_index_never_stores_a_withheld_unit"] + SERVE_ASK),
    ("the index serves while it holds a withheld unit", RI, "                if self._held(con, w):",
     "                if False:",
     [f"{U}test_the_index_serves_nothing_while_it_holds_a_withheld_unit_or_cannot_tell", SEALED_LIVE]),
    ("the index does not catch up on a seal", RI, "                if row is None or row[0] != w.digest:",
     "                if False:",
     [f"{U}test_a_unit_sealed_later_leaves_at_the_next_update_though_its_note_did_not_change", SEALED_LIVE]),
    ("a moved unit is found by its number alone", RI, "            out |= moved or {n}", "            out |= {n}",
     [f"{U}test_a_sealed_unit_does_not_come_back_when_its_note_grows_or_a_day_is_put_before_it",
      f"{U}test_the_gate_withholds_the_sealed_stores_units_by_their_text_else_their_number", NOT_BACK]),
    ("a unit changed in place is let go", RI, "            out |= moved or {n}", "            out |= moved",
     [f"{U}test_a_unit_changed_in_place_stays_withheld_in_the_index_and_the_view",
      f"{U}test_the_gate_withholds_the_sealed_stores_units_by_their_text_else_their_number"]),
    ("the copy's index withholds nothing", GT, "withheld=_COPY_GATE.units if _COPY_GATE is not None else None",
     "withheld=None", SERVE_ASK),
    # every other reader of the vault
    ("the copy's vault readers skip the view", GT,
     "    _vault_search.VIEW = _vault_search.View(_VAULT_DIR, _COPY_GATE.units)", "    pass", SERVE),
    ("grep's matches are served whole", VS, "                return served(out)", "                return out",
     [f"{U}test_vault_search_bridge_and_ground_check_serve_no_withheld_line"] + SERVE[2:]),
    ("the view serves a locked line", VS, "            if lineno not in blank and 0 < lineno", "            if 0 < lineno",
     [f"{U}test_the_view_serves_a_grep_match_only_on_an_open_line_the_note_still_holds"] + SERVE[2:]),
    ("the view serves a line the note no longer holds", VS,
     ' and lines[lineno - 1] == text.removesuffix("\\r"):', ":",
     [f"{U}test_the_view_serves_a_grep_match_only_on_an_open_line_the_note_still_holds"]),
    ("the view's notes keep their locked lines", VS, '"" if i in blank else ln', "ln",
     [f"{U}test_the_view_blanks_the_lines_of_withheld_units_and_keeps_the_rest",
      ASK_CASE.format("chat_lines"), ASK_CASE.format("gmail_hits"), ASK_CASE.format("meetings")]),
    ("the view reads a note when it cannot tell", VS,
     "        except Exception:  # noqa: BLE001 - cannot tell what is withheld: nothing\n            return None",
     '        except Exception:  # noqa: BLE001 - cannot tell what is withheld: nothing\n            return ""',
     [f"{U}test_the_view_serves_nothing_of_a_note_when_it_cannot_tell"]),
    ("the view trusts a lone carriage return", VS, '        if b"\\r" in raw.replace(b"\\r\\n", b""):\n            return None\n',
     "", [f"{U}test_the_view_serves_nothing_of_a_note_when_it_cannot_tell"]),
    ("the view reads a note under a second name", VS, "        if len(rels) != 1:\n            return None\n", "",
     [f"{U}test_the_view_serves_nothing_of_a_note_when_it_cannot_tell"]),
    ("ask's notes are read as they are", VS, "    if VIEW is not None:\n        return VIEW.read(path)\n", "",
     [ASK_CASE.format(c) for c in ("chat_lines", "gmail_hits", "meetings", "people_note")]),
    ("ask's grep skips the view", "graph-tools/ask.py", "        return _vs.served(out)", "        return out",
     [ASK_CASE.format("diary_hits"), ASK_CASE.format("calendar_hits")]),
    ("ask names a note by what the copy does not serve of it", "graph-tools/ask.py",
     '            if _vs.VIEW.note(f) == "" or any(x in _vs.read(f).lower() for x in low):', "            if True:",
     [ASK_CASE.format("people_note")]),
    ("the calendar's embeddings serve a locked title", "graph-tools/ask.py",
     "                if not _cal_open(cal, day, head):\n                    continue\n", "",
     [f"{U}test_a_calendar_title_known_to_the_embeddings_is_served_only_while_its_note_shows_it"]),
    ("the meetings read before a seal are kept", "graph-tools/ask.py",
     "            sig = (tuple((str(f), f.stat().st_mtime) for f in files), epoch)",
     '            sig = (tuple((str(f), f.stat().st_mtime) for f in files), "")',
     [f"{U}test_the_meetings_read_before_a_seal_are_read_again_after_it"]),
]

BASELINE_UNIT = [f"{U}{n}" for n in sorted({t.split("::", 1)[1] for m in MUTANTS for t in m[4] if t.startswith(U)})]
BASELINE_ROUTES = sorted({t for m in MUTANTS for t in m[4] if t.startswith(R)}
                         | {f"{R}test_before_its_units_are_sealed_the_copy_serves_them_as_any_unlabelled_item"})


def _routes_runnable() -> bool:
    return bool(SCRATCH_URI) and importlib.util.find_spec("mcp") is not None


def _needs(tests):
    if any(t.startswith(R) for t in tests) and not _routes_runnable():
        pytest.skip("set PEOPLE_GRAPH_TEST_BOLT to a scratch Memgraph, with graph-tools' requirements, for these")


def test_every_mutant_names_tests_that_exist():
    src = {f: (Path(__file__).parent / f).read_text(encoding="utf-8") for f in ("test_sealed_units.py",
                                                                                "test_sealed_units_routes.py")}
    for _, _, _, _, tests in MUTANTS:
        for t in tests:
            f, name = t.split("::", 1)
            assert f"def {name.split('[', 1)[0]}(" in src[f], t


@pytest.mark.parametrize("part", [pytest.param(BASELINE_UNIT, id="unit"), pytest.param(BASELINE_ROUTES, id="routes")])
def test_the_unbroken_copy_passes_and_skips_nothing(tmp_path, part):
    _needs(part)
    got = run_copy(tmp_path, only=part, tests=TESTS, dirs=DIRS)
    assert set(got) >= set(part), sorted(set(part) - set(got))
    assert all(k == "passed" for k, _ in got.values()), {t: v for t, v in got.items() if v[0] != "passed"}


@pytest.mark.parametrize("what, file, text, repl, tests", [pytest.param(*m, id=m[0]) for m in MUTANTS])
def test_mutant_is_caught_by_each_test_it_names(tmp_path, what, file, text, repl, tests):
    _needs(tests)

    def mutate(root):
        p = root / file
        src = p.read_text(encoding="utf-8")
        assert src.count(text) == 1, f"the mutant's text is in {file} once: {text!r}"
        p.write_text(src.replace(text, repl), encoding="utf-8")
    got = run_copy(tmp_path, mutate, only=tests, tests=TESTS, dirs=DIRS)
    missed = {t: got.get(t, ("not run", "")) for t in tests if not _killed(*got.get(t, ("not run", "")))}
    assert not missed, f"{what}: not caught on an assertion by {missed}"
