# SPDX-License-Identifier: AGPL-3.0-only
"""Part 6 of desk-gate's mutants (tests/test_frontdesk_gate_mutants.py holds the table and part 1): a file of its
own, so that CI deals it to a shard of its own."""
import pytest

import test_frontdesk_gate_mutants as G

# what G.copy_tree copies, for the CI planner (scripts/ci-changes.py MUTANT_TARGETS): G's own, as its guard checks
COPIED = ("frontdesk/", "tests/gate_kit.py", "tests/frontdesk_kit.py", "stack/public/asker-edge.Caddyfile",
          "connectors/", "config/instance_settings.py")


@pytest.mark.parametrize("chunk", G.part(5))
def test_mutants_are_caught(tmp_path, chunk):
    G.catch(tmp_path, chunk)
