# SPDX-License-Identifier: AGPL-3.0-only
"""The release path's mutants that tests/test_frontdesk_proto.py must catch (tests/frontdesk_mutants.py): each breaks one
rule in a copy of frontdesk/, and the named tests must then fail (docs/CIRCLES.md §16.1 "Release", "Calendar",
"Trips"; §16.3 "Hidden data", "draft-check")."""
from frontdesk_mutants import harness, selectors_hold

TESTS = "test_frontdesk_proto.py"

# (what breaks, file, text, replacement, the test nodes that must fail)
MUTANTS = [
    ("one card's op signs with the change label", "proto.py",
     "DECIDE_OPS = frozenset({DECIDE_BATCH, DECIDE_ONE})", "DECIDE_OPS = frozenset({DECIDE_BATCH})",
     ["test_envelopes_verify_and_every_tampered_copy_fails[one card's decision with its change leaf]"]),
]

test_names_are_unique, test_every_selector_passes_unbroken, test_mutants_are_caught = harness(TESTS, MUTANTS)


def test_a_selector_naming_no_test_fails_the_guard(tmp_path):
    """The guard itself can fail: a renamed or missing test is refused, not run as nothing."""
    ok, _ = selectors_hold(tmp_path, TESTS, [MUTANTS[0][4][0], "test_no_such_test"])
    assert not ok
