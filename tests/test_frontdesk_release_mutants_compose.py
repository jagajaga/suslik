# SPDX-License-Identifier: AGPL-3.0-only
"""The mutants that tests/test_frontdesk_compose_notes.py must catch (tests/frontdesk_mutants.py): each drops one
long-running service's section from frontdesk/COMPOSE-NOTES.md, as a merge resolved the wrong way would."""
from pathlib import Path

from frontdesk_mutants import harness

TESTS = "test_frontdesk_compose_notes.py"
_NOTES = (Path(__file__).resolve().parent.parent / "frontdesk" / "COMPOSE-NOTES.md").read_text(encoding="utf-8")


def _section(heading: str) -> str:
    """A whole `## heading` section: from its heading to the next heading of any level."""
    i = _NOTES.index(heading)
    nxt = [j for j in (_NOTES.find("\n## ", i + 1), _NOTES.find("\n# ", i + 1)) if j != -1]
    return _NOTES[i:min(nxt) + 1]


# (what breaks, file, text, replacement, the test nodes that must fail)
MUTANTS = [
    (f"the {name} section is gone", "COMPOSE-NOTES.md", _section(heading), "",
     ["test_compose_notes_has_a_section_for_every_long_running_circles_service"])
    for name, heading in (("desk-core", "## desk-core ("), ("desk-llm", "## desk-llm ("),
                          ("desk-llm-proxy", "## desk-llm-proxy ("), ("day-signer", "## day-signer ("))
]

test_names_are_unique, test_every_selector_passes_unbroken, test_mutants_are_caught = harness(TESTS, MUTANTS)
