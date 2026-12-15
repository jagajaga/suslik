# SPDX-License-Identifier: AGPL-3.0-only
"""Part 4 of desk-core's mutants (tests/test_frontdesk_core_mutants.py holds the table and part 1): a file of its
own, so that CI deals it to a shard of its own."""
import pytest

import test_frontdesk_core_mutants as C

COPIED = ("frontdesk/",)       # what it breaks, for the planner (scripts/ci-changes.py MUTANT_TARGETS): C's copy


@pytest.mark.parametrize("tests", C.unbroken(3))
def test_the_unbroken_copy_passes(tmp_path, tests):
    C.unbroken_passes(tmp_path, tests)


@pytest.mark.parametrize("chunk", C.part(3))
def test_mutants_are_caught(tmp_path, chunk):
    C.catch(tmp_path, chunk)
