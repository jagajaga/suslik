# SPDX-License-Identifier: AGPL-3.0-only
"""The mutants that tests/test_circles_his_days.py must catch (tests/frontdesk_mutants.py): each breaks one rule of
frontdesk/hisdays.py, whether a country keeps one clock, in a copy of frontdesk/, and the named tests must then fail."""
from frontdesk_mutants import harness

TESTS = "test_circles_his_days.py"

# (what breaks, file, text, replacement, the test nodes that must fail)
MUTANTS = [
    ('a country with several clocks has one', 'hisdays.py',
     '        if len({t.astimezone(z).utcoffset() for z in zones}) > 1:',
     '        if False:',
     ['test_a_country_has_one_clock_only_when_every_zone_of_it_shows_the_same_time']),
]

test_names_are_unique, test_every_selector_passes_unbroken, test_mutants_are_caught = harness(TESTS, MUTANTS)
