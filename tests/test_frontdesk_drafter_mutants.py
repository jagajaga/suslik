# SPDX-License-Identifier: AGPL-3.0-only
"""The drafter's rules can fail: each mutant breaks one in a copy of the front desk (desk-llm-proxy's row checks and
output checks, desk-core's suggestion), and the test of tests/test_frontdesk_drafter.py written for it must then fail
(tests/frontdesk_mutants.py runs them)."""
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import frontdesk_mutants as FM
import mutant_scope

COPIED = ("frontdesk/",)       # what it breaks, for the planner (scripts/ci-changes.py MUTANT_TARGETS)
TESTS = "test_frontdesk_drafter.py"
KITS = ("frontdesk_core_kit.py", "frontdesk_kit.py")
WRITTEN = "test_a_draft_is_written_from_the_persons_rows_alone_and_signed"
OTHER = "test_another_persons_rows_are_dropped_and_never_read"
POLICY = "test_rows_above_the_policy_stale_or_unsigned_are_dropped"
HEAD = "test_rows_older_than_the_newest_head_are_dropped_even_after_the_head_is_put_back"
MANIFEST = "test_a_day_row_outside_the_manifest_or_without_one_is_dropped"
HIS = "test_a_his_days_statement_for_another_question_is_dropped"
UNSAFE = "test_a_draft_with_a_link_a_hidden_character_or_too_long_is_signed_without_text"
SCHEMA = "test_output_that_is_not_the_schema_is_that_drafts_one_answer"
SHARED = "test_not_shared_is_only_what_the_policy_really_does_not_share"
LANG = "test_a_reply_in_the_askers_language_comes_with_the_owners_preview"
ONCE = "test_one_draft_per_set_of_facts_and_three_per_ask"
MODEL = "test_the_parse_keeps_its_own_model_and_the_draft_model_is_the_owners_setting"
STEERED = "test_a_steered_writer_can_only_tell_what_this_person_may_be_told"
HTTP = "test_desk_llm_forwards_a_draft_unchanged_in_a_fresh_worker"
CARD = "test_every_question_gets_a_suggestion_on_its_card_kept_out_of_circles_db"
PAUSED = "test_a_paused_allowance_is_said_and_tried_again_on_the_ladder"
HELD = "test_no_suggestion_for_the_owner_alone_or_a_held_ask"
HOLD = "test_a_person_under_a_probe_hold_gets_no_draft"
TIMES = "test_no_clock_time_reaches_the_writer_even_for_a_person_told_hours"
THREE = "test_new_facts_draft_again_at_most_three_times"
WAITS = "test_a_suggestion_waits_for_the_reading_and_reads_at_most_two_weeks"
FORGED = "test_desk_core_shows_no_draft_that_is_not_the_proxys_for_this_ask"
SLOW = "test_a_draft_sent_and_not_answered_in_time_counts_against_its_ask"
BUSY = "test_the_same_draft_asked_for_while_it_is_written_is_busy"
LOST = "test_a_draft_desk_core_did_not_receive_is_not_lost"
GAP = "test_a_draft_due_at_his_midnight_waits_for_his_rows_and_spends_no_try"
NIGHT = "test_his_midnight_is_not_new_facts_and_keeps_the_ready_draft"
GONE = "test_a_day_row_gone_is_not_new_facts"
READY = "test_a_ready_draft_stays_for_a_later_one_that_failed"
UNCITED = "test_a_draft_that_tells_more_than_it_cites_is_withdrawn_with_what_it_was_written_from"
HOLDING = "test_a_holding_reply_that_cites_nothing_is_withdrawn_too"
UNREADABLE = "test_a_card_is_signed_though_the_drafts_facts_cannot_be_read"
OFFSWITCH = "test_each_model_is_sent_the_off_switch_it_takes_and_effort_high_or_below"
WORDS = "test_a_ready_draft_whose_words_he_no_longer_shares_is_withdrawn"
UNTICKED = "test_a_ready_draft_whose_days_he_no_longer_shares_is_withdrawn_after_the_third"
GAP_POLICY = "test_in_his_midnight_gap_a_ready_draft_stays_only_under_the_same_policy"
FOUND = "test_a_found_trip_reaches_the_writer_outside_the_lead_time_only"
READING = "test_a_draft_reads_only_the_proxys_own_reading_of_that_very_ask"

# (what breaks, file, text, replacement, the test that must fail)
MUTANTS = [
    # desk-llm-proxy: what the writer may hold
    ("a row is checked for the person it names, not the asker's", "llmproxy.py",
     "obj = SND.check_draft_row(s, person, policy,", 'obj = SND.check_draft_row(s, s["obj"]["person"], policy,',
     OTHER),
    ("rows are not checked against the newest heads", "llmproxy.py", "rel, days_head, export_head, now,",
     "rel, None, None, now,", HEAD),
    ("a head put back moves the check back", "llmproxy.py",
     "if good(doc, signer) and (signer not in self.heads or\n", "if good(doc, signer) and (True or\n", HEAD),
    ("a day row outside the manifest is read", "llmproxy.py",
     '                    SND._need(manifest is not None and SND.in_manifest(manifest, obj["date"], now), '
     '"outside_manifest")', "                    pass", MANIFEST),
    ("the policy is wider than the person's", "llmproxy.py",
     '        policy = SND.draft_policy(rel, person, self.reading(req["parse"], rel, h, who))',
     '        policy = {**SND.draft_policy(rel, person, self.reading(req["parse"], rel, h, who)), '
     '"intents": {"availability": "segments"}}', POLICY),
    ("a his-days statement for another question is read", "llmproxy.py",
     '\n                          and o.get("ask_sha256") == ask_hash and isinstance(', "\n                          and isinstance(",
     HIS),
    ("the row's clock times reach the writer", "llmproxy.py",
     """        return f"Day {_day_name(o['date'])}, in the owner's own time: {told}{where}\"""",
     """        return f"Day {_day_name(o['date'])}, in the owner's own time: {told}{where} {o.get('local')}\"""", TIMES),
    ("the draft is written by the questions' model", "llmproxy.py",
     "DRAFT_MAX_TOKENS,\n                                                              self.draft_model)",
     "DRAFT_MAX_TOKENS)", MODEL),
    # each model's own off switch (THINKING_OFF): one it refuses is a 400 on every draft
    ("the draft model is sent disabled", "llmproxy.py", '{"claude-sonnet-5-5": {"type": "between_tools"},',
     '{"claude-sonnet-5-5": {"type": "disabled"},', WRITTEN),
    ("every model is sent disabled", "llmproxy.py", "        body[\"thinking\"] = dict(THINKING_OFF[model])",
     "        body[\"thinking\"] = dict(THINKING_OFF[model])\n    else:\n        body[\"thinking\"] = {\"type\": \"disabled\"}",
     MODEL),
    ("between_tools goes out with another thinking field", "llmproxy.py", '{"type": "between_tools"},',
     '{"type": "between_tools", "display": "omitted"},', OFFSWITCH),
    ("effort goes above high", "llmproxy.py", 'EFFORT = "low"', 'EFFORT = "xhigh"', OFFSWITCH),
    ("any name passes for the draft model", "llmproxy.py",
     '        if not MODEL_NAME.match(draft_model or ""):', "        if False:", MODEL),
    # desk-llm-proxy: the record
    ("the same facts are drafted twice", "llmproxy.py",
     '            if os.path.exists(self._served(one)):\n                raise Refused("served")',
     "            if False:\n                pass", ONCE),
    ("an ask has drafts without end", "llmproxy.py", "            if n >= DRAFTS_PER_ASK:", "            if False:", ONCE),
    ("a try the model never answered is counted", "llmproxy.py", "            self.unclaim_draft(name, one)",
     "            pass", ONCE),
    ("a draft sent and not answered in time is not counted", "llmproxy.py", "self.unclaim_draft(name, one, spent=True)",
     "self.unclaim_draft(name, one)", SLOW),
    ("a draft desk-core lost is not given again", "llmproxy.py", "                return kept[1]", "                pass",
     LOST),
    ("a draft is given again for ever", "llmproxy.py",
     "if kept is not None and self.clock() - kept[0] < DRAFT_KEEP_MS:", "if kept is not None:", ONCE),
    ("the same draft is written twice at once", "llmproxy.py", "            if one in self.drafting:",
     "            if False:", BUSY),
    ("a signer's run that says nothing new is new facts", "draft_schema.py",
     'FRESHNESS = ("export_seq", "heads", "not_after", "at")', "FRESHNESS = ()", ONCE),
    # the output's checks
    ("a link is signed as a draft", "draft_schema.py",
     "    if not t or len(t) > MAX_TEXT or not CN.is_canonical(t, langs):", "    if not t or len(t) > MAX_TEXT:", UNSAFE),
    ("a draft of any length is signed", "draft_schema.py",
     "    if not t or len(t) > MAX_TEXT or not CN.is_canonical(t, langs):",
     "    if not t or not CN.is_canonical(t, langs):", UNSAFE),
    ("a fact it was not given is cited", "draft_schema.py", "    if any(u not in refs for u in used):\n        raise Unsafe",
     "    if False:\n        raise Unsafe", SCHEMA),
    ("an answer that tells no fact stays an answer", "draft_schema.py", '    if kind == "answer" and not used:',
     "    if False:", POLICY),
    ("not shared is the model's word", "draft_schema.py", "if m in missing and m in unticked]", "if m in missing]",
     SHARED),
    ("a reply in another language needs no preview", "draft_schema.py",
     "    if reply_lang != owner_lang:\n        preview = _text(preview, langs)",
     "    if False:\n        preview = _text(preview, langs)", LANG),
    ("travel counts as shared without whereabouts", "draft_schema.py",
     '    if not any(one["where"] != "none" for one in each):', "    if False:",
     WRITTEN),
    ("desk-llm sends a draft to the parse", "llm.py", '    proxy = os.environ["PROXY_URL"].rstrip("/") + path',
     '    proxy = os.environ["PROXY_URL"].rstrip("/") + "/v1/parse"', HTTP),
    # desk-core
    ("desk-core shows a draft not signed by the proxy", "draft_schema.py",
     '    if not pub or not compkey.verify_obj(signed, "desk-llm-proxy", "draft", pub):', "    if not pub:", FORGED),
    ("the card never carries the draft", "core_desk.py", '"suggestion": self.suggestion_view(r, o, held, preview),',
     '"suggestion": None,', CARD),
    ("an ask for the owner alone does not say why it has no draft", "core_desk.py",
     '        if r["owner_only"]:\n            return {"state": "failed", "why": "no_ai", "signed": None}', "", HELD),
    ("a held ask reaches the writer", "core_desk.py",
     ' and self.held_now(r) not in ("hold", "over_budget") \\\n', " \\\n", HOLD),
    ("a draft is written before the reading", "core_desk.py",
     "            if drafts and not self._settled(r, o):\n                continue", "            if False:\n                continue",
     WAITS),
    ("the writer reads more than two weeks", "core_desk.py",
     "CONTEXT_DAYS, CONTEXT_FIRST_DAYS, CONTEXT_QUOTES = 14, 7, 20", "CONTEXT_DAYS, CONTEXT_FIRST_DAYS, CONTEXT_QUOTES = 30, 7, 20",
     WAITS),
    ("a paused draft is asked for at every pass", "core_desk.py",
     "next_at=self.clock() + READ_AGAIN_MS[min(tries - 1, len(READ_AGAIN_MS) - 1)])", "next_at=self.clock())", PAUSED),
    # desk-core: his midnight (the rows' gap, the window moving on) and a ready draft
    ("a draft is written while his rows are signed again", "core_desk.py",
     'if not ctx["current"]:                                     # wait', "if False:  # wait", GAP),
    ("the rows' gap is taken for facts", "core_desk.py", "current = not (days_out and (manifest is None",
     "current = True or not (days_out and (manifest is None", GAP),
    ("new facts are looked for in the rows' gap", "core_desk.py", 'return ctx["current"] and facts_changed(',
     "return facts_changed(", NIGHT),
    ("his days moving on are new facts", "core_desk.py",
     '        elif inside(new["spans"].get(i), old.get("window")):', "        else:", NIGHT),
    ("a day row gone is new facts", "core_desk.py", 'not i.startswith("d:") and ', "", GONE),
    # desk-core: a ready draft only while the facts it used may still be told as it says
    ("desk-core takes the rows unchecked by the policy as it is now", "core_desk.py",
     '                obj = SND.check_draft_row(x, person, policy, rel, heads, (store.export_head or {}).get("obj"),\n'
     '                                          self.clock(), manifest=told)',
     '                obj = x["obj"]', UNTICKED),
    ("a failed draft replaces a ready one", "core_desk.py", 'if not (ready and not obj["kind"]):', "if True:", READY),
    ("a ready draft is kept whatever its facts say now", "core_desk.py",
     '            if ctx["checked"].get(i) != h:\n                return False', "            if False:\n                return False",
     UNTICKED),
    ("only the days it was written from are checked again", "core_desk.py",
     '            if i.startswith("d:") and (first is None or', '            if not i.startswith("d:") or (first is None or',
     UNCITED),
    ("a day of his past withdraws a draft", "core_desk.py", 'i.rsplit(":", 1)[1] < first):', 'i.rsplit(":", 1)[1] < "0"):',
     NIGHT),
    ("a draft keeps nothing of what it was written from", "core_desk.py", 'given=dict(ctx["checked"]), ready_at',
     "given={}, ready_at", HOLDING),
    ("the card shows a ready draft its facts no longer back", "core_desk.py",
     '            if not still:\n                return {"state": "failed", "why": "changed", "signed": None}',
     '            if False:\n                return {"state": "failed", "why": "changed", "signed": None}', UNTICKED),
    ("a later try keeps a ready draft its facts no longer back", "core_desk.py",
     'ready = had.get("state") == "ready" and self._facts_still(r, o, had, ctx)', 'ready = had.get("state") == "ready"',
     WORDS),
    ("a card cannot be signed while the release store cannot be read", "core_desk.py",
     "                still = self._facts_still(r, o, sug)\n            except Exception:",
     "                still = self._facts_still(r, o, sug)\n            except ZeroDivisionError:", UNREADABLE),
    ("in the rows' gap a ready draft stays whatever the policy", "core_desk.py",
     '            return sug.get("policy") == ctx["policy"]', "            return True", GAP_POLICY),
    ("desk-core asks for drafts without end", "core_desk.py", 'sug.get("n", 0) < DRAFTS_PER_ASK and', "True and",
     THREE),
    # a found trip's lead time counts from the manifest's `from` (his today), in the proxy and in desk-core
    ("the proxy checks a found trip with no today", "llmproxy.py",
     'told = {"trips": [], "from": manifest["from"]} if manifest is not None else {"trips": []}',
     'told = {"trips": []}', FOUND),
    ("desk-core checks a found trip with no today", "core_desk.py",
     'told = {"trips": [], "from": manifest["obj"]["from"]} if manifest else {"trips": []}',
     'told = {"trips": []}', FOUND),
    # the reading desk-core names for an automatic circle's draft (review #265, round 3)
    ("the proxy reads a reading of another ask", "llmproxy.py",
     'SND._need(o.get("k") == "parse" and o.get("ask_sha256") == h and o.get("asker") == who["asker"], "parse")',
     'SND._need(o.get("k") == "parse" and o.get("asker") == who["asker"], "parse")', READING),
    ("the proxy reads a reading it did not sign", "llmproxy.py",
     '            o = SND._signed(signed, "parse", rel, "desk-llm-proxy")', '            o = signed["obj"]', READING),
    ("the proxy reads a reading of no question", "llmproxy.py", '            return SND.check_parse(o.get("parse"))',
     '            return o.get("parse")', READING),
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
