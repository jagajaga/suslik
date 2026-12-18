# SPDX-License-Identifier: AGPL-3.0-only
"""The his-days mutants that tests/test_circles_his_days.py must catch (tests/frontdesk_mutants.py): each breaks one
rule of frontdesk/hisdays.py, which of his days a question is about, in a copy of frontdesk/, and the named tests
must then fail. The day signer's side of the statement is in tests/test_frontdesk_release_mutants_daysign.py."""
from frontdesk_mutants import harness

TESTS = "test_circles_his_days.py"

# (what breaks, file, text, replacement, the test nodes that must fail)
MUTANTS = [
    ('a meeting partly at his night is answered', 'hisdays.py',
     '        if covered < b - a:',
     '        if covered <= 0:',
     ['test_his_days_of_a_question']),
    ("his parts read on the asker's clock", 'hisdays.py',
     '    met = his_parts(a, b, home_tz, hours)',
     '    met = his_parts(a, b, asker_tz, hours)',
     ['test_his_days_of_a_question']),
    ('a time already passed is drafted', 'hisdays.py',
     '    a = max(a, now)\n\n    def no(reason):',
     '\n    def no(reason):',
     ['test_his_days_of_a_question']),
    ('another date of his told without naming whose', 'hisdays.py',
     '    if not place:\n        return no("other_day" if len(dates) == 1 else "two_days")\n    if not mine:',
     '    if not mine:',
     ['test_his_days_of_a_question']),
    ('a day he is away is told as his', 'hisdays.py',
     '    if any(d in away for d in mine):\n        return no("away")\n',
     '',
     ['test_his_days_of_a_question']),
    ('his dates with the asked ones keep an edge date', 'hisdays.py',
     '    mine = [d for d in days if d in dates or _his_day_left(d, home_tz, hours, now)]',
     '    mine = dates',
     ['test_his_days_of_a_question']),
    ('one asked slot on two of his dates may be split', 'hisdays.py',
     '    out["whole"] = asked_days == 1 and len(got["dates"]) > 1',
     '    out["whole"] = False',
     ['test_a_statement_entry_is_whole_when_one_asked_slot_lies_on_two_of_his_dates']),
    ('the edge left out is not named', 'hisdays.py',
     '    out["dropped"] = [d for d in touched',
     '    out["dropped"] = [d for d in [] ',
     ['test_a_statement_entry_names_his_date_and_leaves_the_edge_out']),
    ('a date not told whole is told whole', 'hisdays.py',
     '            out["cut"][d] = [segs[0], segs[-1]]',
     '            pass',
     ['test_a_statement_entry_cuts_a_date_not_told_whole_to_its_parts']),
    ('the end of the asked stretch is not cut', 'hisdays.py',
     '            out["cut"][d] = [segs[0], segs[-1]]',
     '            out["cut"][d] = [segs[0], SEGMENTS[-1]]',
     ['test_a_statement_entry_cuts_a_date_not_told_whole_to_its_parts']),
    ('a meeting is cut to its parts', 'hisdays.py',
     '        if kind != "meeting" and segs != list(SEGMENTS):',
     '        if segs != list(SEGMENTS):',
     ['test_a_statement_entry_cuts_a_date_not_told_whole_to_its_parts']),
    ('a country with several clocks has one', 'hisdays.py',
     '        if len({t.astimezone(z).utcoffset() for z in zones}) > 1:',
     '        if False:',
     ['test_a_country_has_one_clock_only_when_every_zone_of_it_shows_the_same_time']),
    ('a moment the clock skips lands before the jump', 'hisdays.py',
     't.replace(tzinfo=tz, fold=0)',
     't.replace(tzinfo=tz, fold=1)',
     ['test_a_moment_the_clock_jumps_over_lands_after_the_jump']),
]

test_names_are_unique, test_every_selector_passes_unbroken, test_mutants_are_caught = harness(TESTS, MUTANTS)
