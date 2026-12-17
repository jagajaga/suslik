# SPDX-License-Identifier: AGPL-3.0-only
"""The release path's mutants that tests/test_frontdesk_render.py must catch (tests/frontdesk_mutants.py): each breaks one
rule in a copy of frontdesk/, and the named tests must then fail (docs/CIRCLES.md §16.1 "Release", "Calendar",
"Trips"; §16.3 "Hidden data", "draft-check")."""
from frontdesk_mutants import harness

TESTS = "test_frontdesk_render.py"

# (what breaks, file, text, replacement, the test nodes that must fail)
MUTANTS = [
    ("the trip question has no Russian words", "lang/ru.json", '    "digest.trip": "Это поездка? {place}, {from} – {to}",\n',
     "", ["test_every_digest_question_kind_has_its_words_in_both_languages"]),
    ("a counted digest word misses a Russian form", "lang/ru.json",
     '    "digest.trip_detail#few": "Событий в календаре: {count}",\n', "",
     ["test_every_digest_question_kind_has_its_words_in_both_languages"]),
    ("travel shows at day precision", "render.py",
     '    if s == "travel" and rank("availability", precision) < rank("availability", "free_busy_travel_day"):',
     "    if False:", ["test_hours_only_with_the_city_and_travel_only_where_allowed"]),
    ("clock times show without whereabouts", "render.py",
     '            times = r.get("times") if times_ok else None', '            times = r.get("times")',
     ["test_hours_only_with_the_city_and_travel_only_where_allowed"]),
    ("hours show for a country", "render.py", 'return rank("whereabouts", where) >= rank("whereabouts", "city")',
     'return rank("whereabouts", where) >= 1', ["test_hours_only_with_the_city_and_travel_only_where_allowed"]),
    # ---- review of #130: render
    ("a missing day row renders", "render.py", '        raise RenderError("a day row is missing")',
     '        return {"k": "day", "state": "free", "segs": {"morning": "free", "afternoon": "free", '
     '"evening": "free"}, "precision": "segments"}', ["test_missing_or_coarser_rows_make_no_body"]),
    ("a coarser day row renders", "render.py", '            raise RenderError("a day row is coarser than the part")',
     "            pass", ["test_missing_or_coarser_rows_make_no_body"]),
    ("more than three quotes render", "render.py",
     "    if not 1 <= len(ids) <= MAX_QUOTES or len(set(ids)) != len(ids):", "    if not ids:",
     ["test_quotes_are_one_to_three_of_this_persons_own"]),
    ("a coarser trip row renders", "render.py", '            raise RenderError("a trip row is coarser than the part")',
     "            pass", ["test_a_trip_row_coarser_than_the_part_makes_no_body"]),
    ("a city shows at country precision", "render.py",
     '        if where == "city" and isinstance(r.get("city"), str) and r["city"]:',
     '        if isinstance(r.get("city"), str) and r["city"]:',
     ["test_render_vectors_byte_for_byte[whereabouts by country]"]),
    ("an override's placeholders are not checked", "render.py",
     "        if not isinstance(tpl, str) or any(m not in vals for m in _PH.findall(tpl)):",
     "        if not isinstance(tpl, str):", ["test_an_override_with_an_unknown_placeholder_is_ignored"]),
    ("another person's quote renders", "render.py", 'r.get("k") != "quote" or r.get("person") != person',
     'r.get("k") != "quote"', ["test_quotes_are_one_to_three_of_this_persons_own"]),
    ("a suggestion looks outside the slot's week", "render.py",
     "        raise RenderError(\"a suggestion looks in the slot's week\")", "        pass",
     ["test_a_suggestion_looks_only_in_the_slots_week_and_shows_times_only_with_whereabouts"]),
    ("suggested times show without whereabouts", "render.py",
     'times_ok = p == "segments" and hours_ok(part.get("where", "none")) and asker_tz',
     'times_ok = p == "segments" and asker_tz',
     ["test_a_suggestion_looks_only_in_the_slots_week_and_shows_times_only_with_whereabouts"]),
]

test_names_are_unique, test_every_selector_passes_unbroken, test_mutants_are_caught = harness(TESTS, MUTANTS)
