# SPDX-License-Identifier: AGPL-3.0-only
"""The release path's mutants that tests/test_frontdesk_export.py must catch (tests/frontdesk_mutants.py): each breaks one
rule in a copy of frontdesk/, and the named tests must then fail (docs/CIRCLES.md §16.1 "Release", "Calendar",
"Trips"; §16.3 "Hidden data", "draft-check")."""
from frontdesk_mutants import harness

TESTS = "test_frontdesk_export.py"

# (what breaks, file, text, replacement, the test nodes that must fail)
MUTANTS = [
    ("desk-export quotes someone else's name", "export.py",
     "            if not CN.is_canonical(text, (owner_lang,)) or check.names_someone(text):",
     "            if not CN.is_canonical(text, (owner_lang,)):",
     ["test_a_text_that_names_someone_else_is_never_exported"]),
    ("a changed fact is still exported", "export.py",
     '        if text is None or hashlib.sha256(text.encode("utf-8")).hexdigest() != m["sha256"]:',
     "        if text is None:", ["test_a_run_signs_rows_the_sender_accepts"]),
    ("desk-export guesses without the registry", "export.py",
     '        raise RD.NotReady("the registry snapshot cannot be read") from e',
     '        registry = {"owner": [], "others": []}', ["test_a_run_signs_rows_the_sender_accepts"]),
    ("desk-export keeps a quote after a contour merge", "export.py",
     '            if not rel.marks_hold(m["contours"], m["seq"]):\n                continue',
     "            if False:\n                continue", ["test_a_contour_change_drops_marked_quotes_from_the_export"]),
    ("desk-export's head is not published to release-head/", "export.py",
     'RD.write_json(os.path.join(circles_dir, "release-head", "head.json")',
     'RD.write_json(os.path.join(circles_dir, "release", "head.json")',
     ["test_the_head_is_published_where_desk_gate_reads_it"]),
    # ---- review of #130: desk-export and draft-check
    ("desk-export runs without the graph", "export.py", '        raise RD.NotReady("the graph is not configured")',
     "        pass", ["test_without_the_graph_nothing_is_exported_or_lapsed"]),
    ("desk-export lapses every fact when the graph is down", "export.py",
     '        raise RD.NotReady("the graph cannot be read") from e', "        others, owner, facts = set(), set(), {}",
     ["test_without_the_graph_nothing_is_exported_or_lapsed"]),
    ("desk-export quotes a fact without quotable_ok", "export.py", 'not rel.contour_ok(c, kind == "fact")',
     "not rel.contour_ok(c)", ["test_a_fact_needs_a_contour_that_allows_quoting_facts"]),
    ("desk-export ignores receivers", "export.py",
     '            if not rel.receives(person, m["receivers"], m["seq"], m["contours"]):\n                continue',
     "            if False:\n                continue", ["test_receivers_contours_and_hidden_characters"]),
    ("desk-export reads separate storage without the keyring", "export.py",
     "            if any(c in separate for c in m[\"contours\"]) and keyring is None:", "            if False:",
     ["test_separate_storage_needs_the_keyring_and_a_refusal_is_skipped"]),
    ("desk-export trusts a statement's content without its hash", "export.py",
     "    if P.hx(raw) != h:\n        return None", "    if False:\n        return None",
     ["test_a_statement_whose_content_file_was_changed_is_not_exported"]),
    ("desk-export signs without the definitions", "export.py",
     '        raise RD.NotReady("the definitions (defs/defs.json) cannot be read") from e', "        return set()",
     ["test_without_the_definitions_or_a_chain_nothing_is_signed"]),
    ("a chain nobody can see is an empty one", "chains.py",
     '            raise ChainError(f"log/{chain} cannot be read") from e', "            names = []",
     ["test_without_the_definitions_or_a_chain_nothing_is_signed"]),
    # his part rows (policy.set2 circles only)
    ("desk-export signs a fact past its circle's tier", "export.py",
     'TK.facts_of(rel.contours[c].get("kind"), parts[c]) >= tier', "True",
     ["test_part_rows_are_his_sorted_facts_at_the_tier_his_circle_allows_and_never_on_the_never_list"]),
    ("desk-export signs a fact on the never list", "export.py",
     "or not eff.contours or row.never:", "or not eff.contours:",
     ["test_part_rows_are_his_sorted_facts_at_the_tier_his_circle_allows_and_never_on_the_never_list"]),
    ("desk-export signs a fact about someone else", "export.py",
     "        if eff.unsorted or eff.mentions_others or eff.never_out", "        if eff.unsorted or eff.never_out",
     ["test_part_rows_are_his_sorted_facts_at_the_tier_his_circle_allows_and_never_on_the_never_list"]),
    ("desk-export signs a fact naming someone", "export.py",
     "or not CN.is_canonical(text, (owner_lang,)) \\\n                or check.names_someone(text):",
     "or not CN.is_canonical(text, (owner_lang,)):",
     ["test_part_rows_are_his_sorted_facts_at_the_tier_his_circle_allows_and_never_on_the_never_list"]),
    ("desk-export signs a fact labelled before its tier was asked", "export.py",
     " or row.tier is None or row.never is None:", ":",
     ["test_part_rows_are_his_sorted_facts_at_the_tier_his_circle_allows_and_never_on_the_never_list"]),
    ("desk-export's manifest leaves its part rows out", "export.py",
     '"parts": [o["id"] for o in parts.get(person, [])],', '"parts": [],',
     ["test_a_run_signs_part_rows_the_drafters_check_accepts"]),
]

test_names_are_unique, test_every_selector_passes_unbroken, test_mutants_are_caught = harness(TESTS, MUTANTS)
