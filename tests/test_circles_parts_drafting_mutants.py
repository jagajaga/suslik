# SPDX-License-Identifier: AGPL-3.0-only
"""Answering any question that fits the circle can fail: each mutant breaks one rule in a copy of the front desk
(desk-core's free-form drafting, desk-export's part rows, the stops the owner removed), and the test of
tests/test_circles_parts_drafting.py written for it must then fail (tests/frontdesk_mutants.py runs them)."""
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import frontdesk_mutants as FM
import mutant_scope

COPIED = ("frontdesk/",)       # what it breaks, for the planner (scripts/ci-changes.py MUTANT_TARGETS)
TESTS = "test_circles_parts_drafting.py"
KITS = ("frontdesk_core_kit.py", "frontdesk_kit.py", "test_frontdesk_drafter.py")
RAFA = "test_a_tennis_circle_answers_where_he_knows_rafa_from_its_memory_and_mail_and_shows_the_quotes"
NOT_NORTHWIND = "test_a_tennis_circle_does_not_answer_a_northwind_budget_question"
UNTICKED = "test_an_unticked_fact_and_an_unticked_private_fact_never_reach_the_writer"
PRIVATE = "test_a_private_fact_he_ticked_by_itself_reaches_the_writer_and_says_it_is_private"
PROXY = "test_the_proxy_drops_a_part_row_his_circle_no_longer_ticks"
NOTHING = "test_no_ticked_fact_gives_the_no_draft_card_and_nothing_reaches_a_model"
OLD = "test_an_old_policy_shares_no_fact"
FOLD = "test_set3_folds_for_every_reader_as_signed"
SHAPE = "test_a_set3_not_of_its_shape_releases_nothing_and_is_refused"
LISTS = "test_a_list_of_facts_that_cannot_be_read_releases_nothing"
SAVE = "test_a_save_signs_set3_with_its_lists_and_the_parts_names_in_one_envelope"
BLOCKS = "test_a_blocked_set3_blocks_and_an_old_blocked_record_still_does"
HOLDING = "test_a_question_the_shared_facts_do_not_answer_gets_no_holding_draft"
BLOCKED = "test_a_blocked_person_gets_only_the_polite_no_and_nothing_reaches_a_model"
LIMITS = "test_no_daily_or_first_week_question_limit_holds_a_question_back"
UNION = "test_someone_in_two_circles_gets_the_union_each_circle_by_its_own_lists"
FIRST_TICK = "test_a_question_from_before_the_first_tick_is_drafted_once_he_ticks"

MUTANTS = [
    ("a question from before the first tick is never looked at again", "core_desk.py",
     'if WN.read(self.dir, r["id"]) is None and SND.release_state(self.state()).policy_for(r["person"]).get("parts"):',
     "if False:", FIRST_TICK),
    ("a part row is checked against the union of the person's circles", "sender.py",
     "any_circle(policy, lambda one: _part_in(key, cs, TK.starts_unticked(never), one, rel))",
     "_part_in(key, cs, TK.starts_unticked(never), policy, rel)", UNION),
    ("desk-export signs a part row through the person's first circle only (drafting)", "export.py",
     'and (important or ref in (one.get("facts_on") or ())) for one in S.each(pol)):',
     'and (important or ref in (one.get("facts_on") or ())) for one in [next(iter(S.each(pol)))]):', UNION),
    ("desk-export keeps out a fact naming someone else", "export.py",
     "        cs = got[0]\n", "        cs = got[0]\n        if row.mentions_others:\n            continue\n", RAFA),
    ("desk-export signs a fact its circles do not tick", "export.py",
     'if score > 0 and any(part_ok(one, ref, cs, TK.starts_unticked(never), rel)\n'
     '                                 and (important or ref in (one.get("facts_on") or ())) for one in S.each(pol)):',
     "if score > 0:", NOT_NORTHWIND),
    ("a fact he unticked stays in", "ticks.py", " and ref not in off and (not private or ref in on)",
     " and (not private or ref in on)", UNTICKED),
    ("a private fact goes without his tick", "ticks.py", " and ref not in off and (not private or ref in on)",
     " and ref not in off", UNTICKED),
    ("a private fact he ticked stays out", "ticks.py", " and ref not in off and (not private or ref in on)",
     " and ref not in off and not private", PRIVATE),
    ("a private fact is in where its part is not ticked", "ticks.py",
     "    return any(c in parts for c in contours) and ref not in off", "    return ref not in off", PRIVATE),
    ("the proxy reads a fact by its part alone", "sender.py",
     '    _need(TK.fact_in(key, cs, private, parts, policy.get("facts_off") or frozenset(),',
     '    _need(True or TK.fact_in(key, cs, private, parts, policy.get("facts_off") or frozenset(),', PROXY),
    ("a list of facts that cannot be read unticks nothing", "ticks.py", "    if off is None:\n        return none",
     "    if off is None:\n        off = frozenset()", LISTS),
    ("a set3 of any shape is read", "ticks.py", "    if not set3_ok(body) or \"blocked\" in body:",
     "    if \"blocked\" in body:", SHAPE),
    ("desk-core appends a set3 of any shape", "core_routes.py", "            if not TK.set3_ok(body):",
     "            if False:", SHAPE),
    ("a set3 Blocked does not block", "ticks.py", '"blocks": isinstance(body, dict) and "blocked" in body}',
     '"blocks": False}', BLOCKS),
    ("an old set2 still gives the drafter its parts", "sender.py",
     '{**SET3_BASE, "seq": seq, "blocks": TK.blocks(op, b)}',
     '{**SET3_BASE, "seq": seq, "blocks": TK.blocks(op, b), "parts": {c: 1 for c in b.get("parts") or {}}}', OLD),
    ("the readers fold no set3", "sender.py", '            elif op == "policy.set3":', '            elif False:', FOLD),
    ("a Save cannot name the parts it ticks", "core_routes.py",
     '"circle.name", "policy.set", "policy.set2", "policy.set3", "circle.members", "budgets.set", "auto_switch.set",\n'
     '         "contour.name"}))',
     '"circle.name", "policy.set", "policy.set2", "policy.set3", "circle.members", "budgets.set", "auto_switch.set",\n'
     '         }))', SAVE),
    ("no ticked fact still goes to the model", "core_desk.py",
     '        if not any(x["obj"].get("k") == "part" and x["obj"].get("id") in ctx["checked"] for x in ctx["rows"]):',
     '        if False:', NOTHING),
    ("a holding reply is shown as a draft", "core_desk.py",
     '                none = obj["kind"] == "holding"', "                none = False", HOLDING),
    ("the card shows no quotes under a draft", "core_desk.py",
     '            out["quotes"] = sug["quotes"]', "            pass", RAFA),
    ("a question about someone else is refused", "core_desk.py",
     '        # (suggest), or the card comes with no draft\n        return no("other")',
     '        # (suggest), or the card comes with no draft\n'
     '        if (parse or {}).get("about") != "owner":\n            return no("about_other")\n'
     '        return no("other")', RAFA),
    ("a daily question limit comes back", "core_desk.py",
     "        if self._probe(person, now, times):",
     '        if len(times) >= 5:\n            return "over_budget"\n        if self._probe(person, now, times):',
     LIMITS),
    ("a blocked person's question reaches a model", "core_desk.py",
     "        if self.blocked(r[\"person\"]):                              # nor ever for someone who gets only the no\n"
     "            return o\n", "", BLOCKED),
]
NODES = sorted({m[4] for m in MUTANTS})
CHUNK = 6
CHUNKS = [MUTANTS[i:i + CHUNK] for i in range(0, len(MUTANTS), CHUNK)]


def copy_tree(dest: Path) -> None:
    FM.copy_tree(dest)
    for k in KITS:
        shutil.copy(FM.ROOT / "tests" / k, dest / "tests" / k)


def _mutate_and_run(dest: Path, mutant) -> tuple[str, int, str]:
    """('count', n, '') when the text is not in its file exactly once; else ('ran', caught, output tail)."""
    what, file, text, repl, node = mutant
    copy_tree(dest)
    path = dest / "frontdesk" / file
    src = path.read_text(encoding="utf-8")
    if src.count(text) != 1:
        return "count", src.count(text), ""
    path.write_text(src.replace(text, repl), encoding="utf-8")
    r = FM.run_copy(dest, TESTS, [node])
    shutil.rmtree(dest, ignore_errors=True)
    return "ran", int(r.returncode == 1 and " failed" in r.stdout), r.stdout[-2000:]


def test_mutant_names_are_unique():
    assert len({m[0] for m in MUTANTS}) == len(MUTANTS)


def test_the_unbroken_copy_passes(tmp_path):
    """Every test a mutant names exists and passes on the copy."""
    k = max(1, min(FM._workers(), len(NODES)))

    def one(i: int):
        copy_tree(tmp_path / f"s{i}")
        return FM.run_copy(tmp_path / f"s{i}", TESTS, NODES[i::k], stop_first=False)
    with ThreadPoolExecutor(max_workers=k) as ex:
        for r in ex.map(one, range(k)):
            assert r.returncode == 0, (r.stdout + r.stderr)[-3000:]


@pytest.mark.parametrize("chunk", range(len(CHUNKS)))
def test_mutants_are_caught(tmp_path, chunk):
    # the gate: only those its change can reach (tests/mutant_scope.py); the nightly run takes every one
    mutants = [m for m in CHUNKS[chunk] if mutant_scope.wanted(__file__, m[1], [TESTS], KITS)]
    if not mutants:
        pytest.skip("the change reaches none of this chunk's mutants")
    with ThreadPoolExecutor(max_workers=max(1, min(FM._workers(), len(mutants)))) as ex:
        got = list(ex.map(lambda im: _mutate_and_run(tmp_path / f"m{im[0]}", im[1]), enumerate(mutants)))
    miscounted = [f"{m[0]} ({m[1]}: {n} times)" for m, (kind, n, _) in zip(mutants, got) if kind != "ran"]
    survived = [f"{m[0]}\n{out}" for m, (kind, caught, out) in zip(mutants, got) if kind == "ran" and not caught]
    assert not miscounted, "the mutant's text is not in its file exactly once: " + "; ".join(miscounted)
    assert not survived, "no test caught: " + "\n\n".join(survived)
