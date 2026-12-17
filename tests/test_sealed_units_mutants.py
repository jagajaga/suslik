# SPDX-License-Identifier: AGPL-3.0-only
"""Every guarantee about the raw-text units of the locked-away contours can fail (graph-tools/contour_label.py,
contour_seal.py, rawindex.py, vault_search.py, ask.py, graphs_api.py, lexicon.py, server.py, contours.py, circles_api.py): each mutant breaks one in a copy of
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
          "graph-tools/contours.py", "graph-tools/rawindex.py", "graph-tools/vault_search.py", "graph-tools/ask.py",
          "graph-tools/circles_api.py", "graph-tools/memory_evidence.py", "graph-tools/graphs_api.py",
          "graph-tools/lexicon.py")
U = "test_sealed_units.py::"
R = "test_sealed_units_routes.py::"
SERVE = [f"{R}test_the_copy_serves_the_open_unit_and_no_locked_one[{n}]" for n in ("ask", "/memory/ask",
                                                                                     "vault_search", "recall")]
SERVE_ASK = SERVE[:2]
LABELLED = f"{R}test_the_locked_units_and_only_they_are_labelled_and_sealed"
SEALED_LIVE = f"{R}test_a_unit_sealed_while_the_copy_serves_is_never_served_again"
NOT_BACK = f"{R}test_a_sealed_unit_does_not_come_back_on_the_next_update"
RENAMED = f"{R}test_a_sealed_unit_does_not_come_back_under_another_name_or_changed"
ANYWHERE = f"{U}test_a_sealed_text_is_withheld_in_whatever_note_it_is_now"
RELEASED = f"{U}test_a_sealed_unit_whose_text_is_gone_is_released_once_its_whole_note_is_labelled"
ASK_CASE = U + "test_ask_serves_no_withheld_unit_from_any_of_its_readers[{}]"
GT, CL, CS, RI, VS = ("graph-tools/" + f for f in ("server.py", "contour_label.py", "contour_seal.py", "rawindex.py",
                                                     "vault_search.py"))

# (what breaks, file, text, replacement, the tests that must each fail on an assertion)
MUTANTS = [
    # cutting
    ("a mail conversation's subject is in the unit before it", RI,
     r'(?:## [^\n]*\n_\d{4}-\d{2}-\d{2} · \d+ msgs_\n(?:[ \t]*\n)*)?', "",
     [f"{U}test_a_mail_conversations_subject_is_in_its_own_unit", ASK_CASE.format("gmail_hits")]),
    ("what a log says first is in no unit", RI, '            out.append((TOP, "", COUNT.sub(r"\\1", text[a:b]), ((a, b),)))', "            pass",
     [f"{U}test_what_a_note_says_before_its_first_message_is_locked_by_its_own_label",
      f"{U}test_a_unit_knows_its_number_and_every_place_its_text_comes_from"]),
    ("a log's count of its messages is in its text", RI, 'COUNT.sub(r"\\1", text[a:b])', "text[a:b]",
     [f"{U}test_a_logs_own_count_of_its_messages_is_no_part_of_its_text"]),
    ("a file name that is not UTF-8 is read", RI, "        except UnicodeEncodeError:\n            return True",
     "        except UnicodeEncodeError:\n            pass",
     [f"{U}test_a_file_name_that_is_not_utf8_is_left_out_everywhere"]),
    # labelling and sealing
    ("a link to nothing keeps a sealed unit for good", RI, "os.path.islink(full) and (not os.path.exists(full) or ",
     "os.path.islink(full) and (",
     [f"{U}test_a_link_to_nothing_does_not_keep_a_sealed_unit_for_good",
      f"{U}test_a_link_out_of_the_vault_is_not_labelled_indexed_or_served_on_a_copy"]),
    ("a copy indexes what a link out of the vault names", RI, "return files if self.withheld is None else",
     "return files if True else", [f"{U}test_a_link_out_of_the_vault_is_not_labelled_indexed_or_served_on_a_copy"]),
    ("the view serves what a link out of the vault names", VS, '        if real.startswith(".."):\n            return set()\n',
     "", [f"{U}test_a_link_out_of_the_vault_is_not_labelled_indexed_or_served_on_a_copy"]),
    ("a note unreadable for a moment lets go of its sealed units", CS,
     """            if any(f"{rec['path']}#{rec['text_sha']}" == key for rec in places):""", "            if False:",
     [f"{U}test_a_note_that_could_not_be_read_for_a_moment_keeps_its_sealed_units"]),
    ("an emptied note lets go of its sealed units", CS, "note_units(self.vault, path) or None", "note_units(self.vault, path)",
     [f"{U}test_an_emptied_note_keeps_its_sealed_units"]),
    ("a moved text of no separate contour is kept for good", CS, "            if not cs and not all((row :=",
     "            if not cs or not all((row :=",
     [f"{U}test_a_moved_text_whose_contour_is_not_separate_any_more_is_let_go_once_it_is_labelled_there"]),
    ("a moved text of no separate contour is let go unlabelled", CS, "            if not cs and not all((row :=",
     "            if False and not all((row :=",
     [f"{U}test_a_moved_text_whose_contour_is_not_separate_any_more_is_let_go_once_it_is_labelled_there"]),
    ("contour-label skips the units", CL, "        self.scan_units(defs, rows, census, need, seen)", "        pass",
     [f"{U}test_contour_label_labels_units_as_the_index_cuts_them", LABELLED] + SERVE),
    ("contour-label hashes a unit otherwise than contour-seal", CL, "                sha = C.sha256(u.body)",
     "                sha = C.sha256(u.text)",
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
    ("a note whose label failed is skipped as done", CL,
     "if not any(C.needs_label(r, defs, sha) or r.source != src for r, sha in zip(rs, had.values())):",
     "if not any(C.needs_label(r, defs, r.sha256) or r.source != src for r, sha in zip(rs, had.values())):",
     [f"{U}test_a_changed_unit_whose_label_failed_is_labelled_by_the_next_pass"]),
    ("a renamed note is no change", CL, 'seen.append(f"{rel}\\0{st.st_size}', 'seen.append(f"{st.st_size}',
     [f"{U}test_a_renamed_note_is_a_change_for_the_quiet_check"]),
    ("no vault drops the units' labels", CL,
     '            seen.update(k for k in rows if k[0] == "unit")      # not mounted: what is labelled stays',
     "            pass", [f"{U}test_no_vault_mounted_keeps_the_units_labels"]),
    ("contour-seal skips the units", CS, '        for kind in ("edge", "episode", "unit"):',
     '        for kind in ("edge", "episode"):',
     [f"{U}test_contour_seal_seals_the_units_of_a_separate_contour", LABELLED] + SERVE),
    ("contour-seal seals a unit whose text changed since it was labelled", CS,
     '            if C.sha256(rec["text"]) == rows[("unit", key)].sha256:', "            if True:",
     [f"{U}test_a_unit_whose_text_changed_since_it_was_labelled_waits_for_the_labeller"]),
    ("a sealed unit is kept by its number", CS, """                to = f"{rec['path']}#{rec['text_sha']}"
                out.setdefault""", """                to = key
                out.setdefault""",
     [f"{U}test_contour_seal_seals_the_units_of_a_separate_contour",
      f"{U}test_sealing_a_new_unit_keeps_the_seal_of_the_one_that_had_its_number"]),
    ("a stale sealed unit is never released", CS, '            store.drop("unit", key)', "            pass",
     [RELEASED, f"{U}test_a_sealed_text_moved_to_another_note_stays_sealed_there"]),
    ("a sealed unit is released before its note is labelled", CS,
     "                if not all(row is not None and row.sha256 == C.sha256(u.body) for row, u in labels):",
     "                if False:", [RELEASED]),
    ("a moved text is released and not sealed where it went", CS, "            for rec in places if cs else ():", "            for rec in ():",
     [f"{U}test_a_sealed_text_moved_to_another_note_stays_sealed_there",
      f"{U}test_a_note_that_is_gone_keeps_its_sealed_units_unless_their_text_is_elsewhere"]),
    ("a note that is gone lets go of its sealed units", CS,
     '            if not places and notes[key.rpartition("#")[0]] is None:', "            if False:",
     [f"{U}test_a_note_that_is_gone_keeps_its_sealed_units_unless_their_text_is_elsewhere"]),
    ("a unit is released while a note cannot be read", CS, "        if units is None:\n            return None\n        here",
     "        if units is None:\n            continue\n        here",
     [f"{U}test_nothing_is_released_while_a_note_cannot_be_read"]),
    ("the owner's review counts the units", "graph-tools/circles_api.py", " WHERE kind IN ('edge', 'episode')", "",
     [f"{U}test_the_owners_review_counts_no_unit"]),
    ("the memory evidence reads the index whole", "graph-tools/memory_evidence.py", "ask.SKIP_DIRS, withheld=units)",
     "ask.SKIP_DIRS)", [f"{U}test_the_memory_evidence_reads_no_withheld_unit_on_a_copy"]),
    # the raw-text index
    ("the index keeps a withheld unit", RI, "if u.n != TOP and u.n not in locked]", "if u.n != TOP]",
     [f"{U}test_the_index_never_stores_a_withheld_unit"] + SERVE_ASK),
    ("the index stores what a log says first", RI, "if u.n != TOP and u.n not in locked]", "if u.n not in locked]",
     [f"{U}test_the_index_never_stores_a_withheld_unit"]),
    ("the index serves while it holds a withheld unit", RI, "                if self._holding(con, w):",
     "                if False:",
     [f"{U}test_the_index_serves_nothing_while_it_holds_a_withheld_unit_or_cannot_tell", SEALED_LIVE]),
    ("the index does not catch up on a seal", RI, "                if row is None or row[0] != w.digest:",
     "                if False:",
     [f"{U}test_a_unit_sealed_later_leaves_at_the_next_update_though_its_note_did_not_change", SEALED_LIVE]),
    ("a sealed text is let go in another place", RI, "return {n for n, s in units if whole or s in self.texts}",
     "return {n for n, s in units if whole}",
     [f"{U}test_a_sealed_unit_does_not_come_back_when_its_note_grows_or_a_day_is_put_before_it",
      f"{U}test_the_gate_withholds_the_sealed_stores_units_by_their_text", ANYWHERE, NOT_BACK]),
    ("a sealed text is withheld in its own note only", RI, "if whole or s in self.texts}",
     "if whole or s in self.notes.get(path, ())}",
     [f"{U}test_the_gate_withholds_the_sealed_stores_units_by_their_text", ANYWHERE, RENAMED]),
    ("a changed unit is let go", RI, "        return not self.notes.get(path, frozenset()) <= set(shas)",
     "        return False",
     [f"{U}test_a_unit_changed_in_place_stays_withheld_in_the_index_and_the_view",
      f"{U}test_a_note_whose_sealed_text_is_gone_is_withheld_whole",
      f"{U}test_the_gate_withholds_the_sealed_stores_units_by_their_text", RENAMED]),
    ("the copy's index withholds nothing", GT, "withheld=_COPY_GATE.units if _COPY_GATE is not None else None",
     "withheld=None", SERVE_ASK),
    # every other reader of the vault
    ("the copy's vault readers skip the view", GT,
     "    _vault_search.VIEW = _vault_search.View(_VAULT_DIR, _COPY_GATE.units)", "    pass", SERVE),
    ("grep's matches are served whole", VS, "        out = served(matches())", "        out = list(matches())",
     [f"{U}test_vault_search_bridge_and_ground_check_serve_no_withheld_line",
      ASK_CASE.format("diary_hits"), ASK_CASE.format("calendar_hits")] + SERVE[2:]),
    ("withheld lines use up a note's matches", VS, 'if VIEW is None else []', "",
     [f"{U}test_withheld_lines_do_not_use_up_a_notes_share_of_the_matches"]),
    ("a note gives any number of matches", VS, "        if n[m[0]] <= _PER_FILE_CAP:", "        if True:",
     [f"{U}test_withheld_lines_do_not_use_up_a_notes_share_of_the_matches"]),
    ("the view serves a locked line", VS, "(lineno not in blank and 0 < lineno", "(0 < lineno",
     [f"{U}test_the_view_serves_a_grep_match_only_on_an_open_line_the_note_still_holds"] + SERVE[2:]),
    ("the view serves a line the note no longer holds", VS,
     """
                             and lines[lineno - 1] == text.removesuffix("\\r")):""", "):",
     [f"{U}test_the_view_serves_a_grep_match_only_on_an_open_line_the_note_still_holds"]),
    ("the view's notes keep their locked lines", VS, '"" if i in blank else ln', "ln",
     [f"{U}test_the_view_blanks_the_lines_of_withheld_units_and_keeps_the_rest",
      ASK_CASE.format("chat_lines"), ASK_CASE.format("gmail_hits"), ASK_CASE.format("meetings")]),
    ("the view withholds nothing when it cannot tell", VS,
     "        except Exception:  # noqa: BLE001 - cannot tell what is withheld: nothing\n            return None",
     "        except Exception:  # noqa: BLE001 - cannot tell what is withheld: nothing\n            w = _R.Withheld({})",
     [f"{U}test_the_view_serves_nothing_of_a_note_when_it_cannot_tell"]),
    ("the view trusts a lone carriage return", VS,
     '        if locked and b"\\r" in raw.replace(b"\\r\\n", b""):\n            return None\n', "",
     [f"{U}test_the_view_serves_nothing_of_a_note_when_it_cannot_tell"]),
    ("the view serves what the labeller never reads", VS,
     "        if not rels or not all(_R.readable(r) for r in rels):", "        if not rels:",
     [f"{U}test_the_view_serves_nothing_the_labeller_never_reads"]),
    ("the view keeps what it found before a seal", VS, "        if was is None or was[0] != key:", "        if was is None:",
     [f"{U}test_what_a_note_says_before_its_first_message_is_locked_by_its_own_label"]),
    ("ask's notes are read as they are", VS, "    if VIEW is not None:\n        return VIEW.read(path)\n", "",
     [ASK_CASE.format(c) for c in ("chat_lines", "gmail_hits", "meetings", "people_note")]),
    ("ask names a note by what the copy does not serve of it", "graph-tools/ask.py",
     "            if _vs.VIEW.whole(f) or any(x in _vs.read(f).lower() for x in low):", "            if True:",
     [ASK_CASE.format("people_note")]),
    ("a locked meeting is listed by its file's name", "graph-tools/ask.py",
     "                    if _vs.VIEW is not None and not _vs.VIEW.opens(f):", "                    if False:",
     [f"{U}test_a_meeting_whose_title_is_locked_is_not_listed_by_its_files_name[{t}]" for t in (False, True)]),
    ("a meeting is listed when any of it is open", VS, "        return bool(first) and first not in got[1]",
     "        return bool(first) and len(got[1]) < got[0].count(chr(10))",
     [f"{U}test_a_meeting_whose_title_is_locked_is_not_listed_by_its_files_name[True]"]),
    ("grep's matches are all held", VS, "        out = served(matches())", "        out = served(list(matches()))",
     [f"{U}test_a_broad_search_holds_only_what_it_may_serve"]),
    ("the start of a note is read as it is", VS, "    if VIEW is not None:\n        return VIEW.read(path)[:n]\n", "",
     [f"{U}test_the_graphs_readers_of_the_vault_go_through_the_view",
      f"{U}test_the_words_the_notes_use_are_counted_through_the_view"]),
    ("a group's name outlives its seal", "graph-tools/graphs_api.py",
     "time.monotonic() - self.at > self.TTL or not self.at or epoch != self.epoch:",
     "time.monotonic() - self.at > self.TTL or not self.at:",
     [f"{U}test_the_graphs_readers_of_the_vault_go_through_the_view"]),
    ("a group's writers outlive their seal", "graph-tools/graphs_api.py", "            if epoch is None or epoch != self.epoch:",
     "            if epoch is None:", [f"{U}test_the_graphs_readers_of_the_vault_go_through_the_view"]),
    ("a mail domain's people outlive their seal", "graph-tools/graphs_api.py", "self.TTL and epoch == self.epoch:",
     "self.TTL:", [f"{U}test_the_graphs_readers_of_the_vault_go_through_the_view"]),
    ("the notes' words are counted as they are", "graph-tools/ask.py", "lx.CorpusStats(self.vault, reader=_vs)",
     "lx.CorpusStats(self.vault)", [f"{U}test_the_words_the_notes_use_are_counted_through_the_view"]),
    ("the served lexicon counts the words as they are", "graph-tools/ask.py", "lx.CorpusStats(Path(vault_dir), reader=_vs)",
     "lx.CorpusStats(Path(vault_dir))", [f"{U}test_the_words_the_notes_use_are_counted_through_the_view"]),
    ("the notes' words outlive their seal", "graph-tools/lexicon.py", " or self.epoch != self._epoch()", "",
     [f"{U}test_the_words_the_notes_use_are_counted_through_the_view"]),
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
