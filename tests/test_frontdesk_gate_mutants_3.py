# SPDX-License-Identifier: AGPL-3.0-only
"""Part 3 of desk-gate's mutants (tests/test_frontdesk_gate_mutants.py holds the table and part 1): a file of its
own, so that CI deals it to a shard of its own."""
import pytest

import test_frontdesk_gate_mutants as G


@pytest.mark.parametrize("chunk", G.part(2))
def test_mutants_are_caught(tmp_path, chunk):
    G.catch(tmp_path, chunk)
