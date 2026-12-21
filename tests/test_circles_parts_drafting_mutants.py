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
NORTHWIND = "test_a_northwind_circle_answers_the_budget_email_question_and_not_the_tennis_one"
HOLDING = "test_a_question_the_shared_facts_do_not_answer_gets_no_holding_draft"
AVAIL = "test_a_circle_sharing_only_availability_gets_no_draft_for_memory_questions"
BLOCKED = "test_a_blocked_person_gets_only_the_polite_no_and_nothing_reaches_a_model"
LIMITS = "test_no_daily_or_first_week_question_limit_holds_a_question_back"

MUTANTS = [
    ("desk-export keeps out a fact naming someone else", "export.py",
     "        if eff.unsorted or eff.never_out or not eff.contours or row.never:",
     "        if eff.unsorted or eff.mentions_others or eff.never_out or not eff.contours or row.never:", RAFA),
    ("desk-export signs a fact of a part the circle does not share", "export.py",
     "            if any(part_ok(rel, one, cs, tier) for one in S.each(pol)):", "            if True:", NORTHWIND),
    ("a free-form question no shared fact touches goes to the model", "core_desk.py",
     "        if free and not self._covering(ctx, o, r):", "        if False:", NOT_NORTHWIND),
    ("the gate reads the whole question, not what its reading says it is about", "core_desk.py",
     '_TOKEN.findall(" ".join(text[a:b] for a, b in spans)) if len(t) >= 4}', "_TOKEN.findall(text)}", NOT_NORTHWIND),
    ("a circle with no parts drafts a memory question", "core_desk.py",
     "        free = self.free_form(r, o)\n", "        free = False\n", AVAIL),
    ("a holding reply to a free-form question is shown as a draft", "core_desk.py",
     '                none = free and obj["kind"] == "holding"', "                none = False", HOLDING),
    ("the card shows no quotes under a draft", "core_desk.py",
     '            out["quotes"] = sug["quotes"]', "            pass", RAFA),
    ("a question about someone else is refused", "core_desk.py",
     '        if (parse or {}).get("about") != "owner" or intent not in R.LADDER or intent == "other":\n'
     '            return no("other")',
     '        if (parse or {}).get("about") != "owner":\n            return no("about_other")\n'
     '        if intent not in R.LADDER or intent == "other":\n            return no("other")', RAFA),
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
