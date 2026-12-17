# SPDX-License-Identifier: AGPL-3.0-only
"""The release path's mutants that tests/test_frontdesk_draftcheck.py must catch (tests/frontdesk_mutants.py): each breaks one
rule in a copy of frontdesk/, and the named tests must then fail (docs/CIRCLES.md §16.1 "Release", "Calendar",
"Trips"; §16.3 "Hidden data", "draft-check")."""
from frontdesk_mutants import harness

TESTS = "test_frontdesk_draftcheck.py"

# (what breaks, file, text, replacement, the test nodes that must fail)
MUTANTS = [
    ("draft-check accepts a revoked key", "draftcheck.py",
     '        if pos is None or not st.key_valid(env["key"], pos) or not st.key_valid(env["key"]):',
     "        if pos is None:", ["test_a_revoked_device_cannot_ask_for_a_verdict"]),
    ("draft-check checks a text it was not asked about", "draftcheck.py",
     ' or leaf["sha256"] != CN.body_sha256(text):', ":", ["test_only_owner_signed_texts_get_a_verdict"]),
    ("a body touching a hidden item proceeds", "draftcheck.py",
     '    return ("held" if names or hidden else "proceed"), detail',
     '    return ("held" if names else "proceed"), detail',
     ["test_touching_a_never_out_item_is_held_and_the_overlap_never_leaves"]),
    ("draft-check proceeds without its data", "draftcheck.py",
     '    if missing:\n        return "failed", {"reason": missing}', '    if False:\n        return "failed", {}',
     ["test_without_the_graph_or_the_vault_nothing_proceeds"]),
    ("draft-check proceeds without the graph", "draftcheck.py",
     '    missing = None if driver is not None else "no_graph"', "    missing = None",
     ["test_without_the_graph_or_the_vault_nothing_proceeds"]),
    ("draft-check proceeds without the vault", "draftcheck.py", '        missing = missing or "no_vault"',
     "        pass", ["test_without_the_graph_or_the_vault_nothing_proceeds"]),
    ("draft-check proceeds when the graph is down", "draftcheck.py",
     '        facts, missing = [], missing or "no_graph"', "        facts = []",
     ["test_without_the_graph_or_the_vault_nothing_proceeds"]),
    ("an unsorted item lets a body proceed", "draftcheck.py",
     "        bad = lab is None or not cs or lab.get(\"mentions_others\")",
     "        bad = bool(lab and lab.get(\"mentions_others\"))", ["test_an_unsorted_item_it_touches_holds_the_body"]),
    ("draft-check proceeds without the registry", "draftcheck.py",
     '    if check is None:\n        return "failed", {"reason": "no_registry"}',
     "    if check is None:\n        check = PE.PersonCheck({})",
     ["test_a_body_outside_canonical_form_or_without_a_registry_fails"]),
    ("draft-check checks a text that is not canonical", "draftcheck.py",
     '        if CN.canonical(text, langs) != text:\n            return "failed", {"reason": "not_canonical"}',
     "        if False:\n            pass", ["test_a_body_outside_canonical_form_or_without_a_registry_fails"]),
    ("draft-check accepts another op", "draftcheck.py", '        if env["op"] != "draft.check" or len(leaves) != 1:',
     "        if len(leaves) != 1:", ["test_only_owner_signed_texts_get_a_verdict"]),
    ("draft-check calls a text clean without the calendar", "draftcheck.py",
     '        missing = missing or "no_calendar"', "        pass",
     ["test_without_the_calendar_folder_nothing_proceeds_and_an_empty_one_is_no_fetch_yet"]),
]

test_names_are_unique, test_every_selector_passes_unbroken, test_mutants_are_caught = harness(TESTS, MUTANTS)
