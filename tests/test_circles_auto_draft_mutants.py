# SPDX-License-Identifier: AGPL-3.0-only
""""Send Suslik's answer if I don't" can fail: each mutant breaks one of its rules in a copy of the front desk
(desk-core's auto_item, auto_release, auto_view and auto_checks, the senders' and the day signer's auto_draft,
draft-check's `drafted`, desk-core's reissue of a refused draft), and the test written for it must then fail
(tests/frontdesk_mutants.py runs them)."""
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import frontdesk_mutants as FM
import mutant_scope

COPIED = ("frontdesk/",)       # what it breaks, for the planner (scripts/ci-changes.py MUTANT_TARGETS)
TESTS = "test_circles_auto_draft.py"
VECTORS = "test_frontdesk_render.py"         # replays frontdesk/vectors/sender-checks.json, drafts among them
GATE = "test_frontdesk_gate_auto.py"         # desk-gate's side: what reaches the asker page
KITS = ("frontdesk_core_kit.py", "frontdesk_kit.py", "test_frontdesk_core.py", "test_frontdesk_core_review.py",
        "gate_kit.py")
WHAT = "test_what_goes_by_itself_is_suslik_s_draft_and_every_checker_takes_it"
HOLDING = "test_a_holding_reply_or_a_polite_no_never_goes_by_itself"
HELD = "test_a_draft_draft_check_held_or_could_not_check_waits_for_him"
OWN = "test_a_held_check_of_his_own_words_blocks_it"
HOLD = "test_a_hold_a_suspension_or_being_over_budget_blocks_it"
FACT = "test_a_fact_that_changed_since_the_draft_keeps_it_waiting"
LATER = "test_only_what_he_had_in_front_of_him_at_the_digest_goes"
APP = "test_the_app_is_told_whether_and_when_it_goes"
NOT_AUTO = "test_an_ask_of_a_circle_that_does_not_answer_by_itself_says_nothing"
ASKS = "test_desk_core_asks_draft_check_about_the_draft_as_soon_as_it_is_ready"
DRAFTED = "test_draft_check_takes_only_a_proxy_signed_answer_over_exactly_its_text"
CHECKERS = "test_the_senders_and_the_day_signer_refuse_a_draft_item_desk_core_changed"
REISSUE = "test_a_refused_draft_goes_again_only_while_what_it_was_written_from_holds"
REPLAY = "test_sender_check_vectors"
PARTS = "test_an_automatic_circles_draft_is_written_without_his_own_words_and_parts"
UNDONE = "test_an_answer_he_took_back_never_goes_by_itself"
SUBSTITUTE = "test_a_reading_he_picked_waits_for_him"
NO_APPROVAL = "test_without_an_answer_he_sent_this_person_nothing_goes"
BETWEEN = "test_between_a_digest_and_its_release_the_app_is_told_that_release"
PAGE = "test_suslik_s_written_answer_reaches_the_page_as_text_without_a_row"
SAID = "test_nothing_goes_by_itself_unless_its_card_said_so_since_the_digest"
BREAK = "test_a_break_in_the_cards_word_after_the_digest_holds_it_to_the_next_release"
UNGRANTED = "test_what_the_circle_grants_nothing_of_is_refused_by_auto_draft_itself"
UNGRANTED_APP = "test_the_app_is_told_the_circle_grants_nothing_of_it"
UNCITED = "test_a_draft_that_cites_none_of_its_rows_waits_for_him_and_the_app_is_told"
SWITCH = "test_a_switch_is_never_turned_on_for_what_the_circle_grants_nothing_of"
MOVED = "test_his_digest_moved_to_a_moment_past_never_sends_it_before_the_time_he_was_shown"
LATE = "test_a_digest_sent_late_after_a_restart_releases_nothing_and_the_card_says_the_next"
BACK = "test_taken_out_of_the_circle_and_back_before_a_tick_starts_the_cards_word_again"
TWO = "test_someone_in_two_circles_gets_the_automatic_circle_s_own_answer"


def checkers(case: str) -> str:
    """One case of CHECKERS, by its `what`."""
    return f"{CHECKERS}[{case}]"

# (what breaks, file, text, replacement, the test file, the test that must fail)
MUTANTS = [
    # desk-core: what lets the ask go by itself
    ("auto_release ignores a held check of his own words", "core_sched.py",
     '    if chk is not None and chk["verdict"] and json.loads(chk["verdict"])["obj"].get("class") == "held":',
     "    if False:", TESTS, OWN),
    ("a text of his at the draft check does not stop it", "core_sched.py",
     'if chk is not None and chk["body_sha256"] != D.body_sha256(d["text"]):', "if False:", TESTS, OWN),
    ("a holding reply goes by itself", "core_sched.py",
     'if d.get("kind") != "answer" or not isinstance(d.get("text"), str):',
     'if not isinstance(d.get("text"), str):', TESTS, HOLDING),
    ("a draft ready after the digest goes at it", "core_sched.py", 'or sug["ready_at"] > moment):', "or False):",
     TESTS, LATER),
    ("desk-core never notes when a draft was ready", "core_desk.py",
     'given=dict(ctx["checked"]), ready_at=self.clock())', 'given=dict(ctx["checked"]))', TESTS, WHAT),
    ("an automatic answer reads the card's copy of the phone, not the log now", "core_sched.py",
     '    if v.device_state(r["asker"], r["cred_sha"]) != "confirmed":\n        return "unconfirmed", None',
     '    if False:\n        return "unconfirmed", None', TESTS,
     "test_an_automatic_answer_asks_the_askers_log_now_never_the_card_s_copy"),
    ("a hold, a suspension or the budget lets it go", "core_sched.py",
     "    why = desk.held_now(r) or _auto_blocker(card, v, circle)", "    why = _auto_blocker(card, v, circle)",
     TESTS, HOLD),
    ("an ask for the next digest falls back at this one", "core_sched.py", 'if why in ("off", "later"):',
     'if why == "off":', TESTS, LATER),
    ("the draft is left off what desk-gate is handed", "core_decide.py", '"approved", "draft"}', '"approved"}',
     TESTS, WHAT),
    # the app: whether and when
    ("the app is told of a circle that does not answer by itself", "core_sched.py",
     '    if why == "off":\n        return None\n', "", TESTS, NOT_AUTO),
    ("the app is told an hour later than it goes", "core_sched.py",
     "at = max(m + RELEASE_DELAY_MS, desk.clock())", "at = max(m + RELEASE_DELAY_MS + 3600_000, desk.clock())",
     TESTS, APP),
    ("the app is told it goes while it waits for him", "core_sched.py",
     '        return {"goes": False, "release_at": None, "why": why}',
     '        return {"goes": True, "release_at": None, "why": why}', TESTS, APP),
    # draft-check
    ("desk-core never asks draft-check about the draft", "core_sched.py",
     "            auto_now(desk, r, lc[0], o, request=True)", "            pass", TESTS, ASKS),
    ("a request of an ask no longer open stays", "core_sched.py",
     "                _unlink(os.path.join(d, n))\n\n\nAUTO_COSIGN_WAIT_MS", "                pass\n\n\nAUTO_COSIGN_WAIT_MS",
     TESTS, ASKS),
    ("draft-check takes a holding reply", "draftcheck.py",
     'o.get("k") == "draft" and o.get("kind") == "answer" and', 'o.get("k") == "draft" and', TESTS, DRAFTED),
    ("draft-check takes a draft over another text", "draftcheck.py",
     ' and o.get("text") == text\n', "\n", TESTS, DRAFTED),
    ("draft-check takes a draft by any key", "draftcheck.py",
     'compkey.verify_obj(draft, "desk-llm-proxy", "draft", pub):', 'False:', TESTS, DRAFTED),
    # the senders and the day signer (sender.auto_draft)
    ("the senders take a holding reply", "sender.py",
     '_need(d.get("kind") == "answer" and d.get("dropped") == 0, "auto_draft")',
     '_need(d.get("dropped") == 0, "auto_draft")', TESTS, CHECKERS),
    ("the senders take a draft for another ask", "sender.py",
     'd.get("ask_sha256") == ask_hash and d.get("asker") == asker, "auto_draft")',
     'd.get("asker") == asker, "auto_draft")', TESTS, CHECKERS),
    ("the senders take a draft written from fewer rows", "sender.py",
     '_need(d.get("kind") == "answer" and d.get("dropped") == 0, "auto_draft")',
     '_need(d.get("kind") == "answer", "auto_draft")', TESTS, CHECKERS),
    ("the senders take a draft whose facts changed", "sender.py",
     '    _need(DS.context_sha256(objs, his, DS.not_ticked(pol)) == d.get("context_sha256"), "auto_context")\n', "",
     TESTS, FACT),
    ("the senders take a verdict over another text", "sender.py",
     '_need(v.get("k") == "verdict" and v.get("body_sha256") == CN.body_sha256(text), "verdict_mismatch")',
     '_need(v.get("k") == "verdict", "verdict_mismatch")', TESTS, CHECKERS),
    ("the senders take a held verdict", "sender.py", '    _need(v.get("class") == "proceed", "held")\n', "",
     TESTS, HELD),
    ("the senders take a flag that does not let it go by itself", "sender.py",
     '    _need(fobj.get("flag") is False and fobj.get("auto") is True, "auto_blocked")\n', "", VECTORS, REPLAY),
    ("the senders take a day row of today", "sender.py",
     '            _need(manifest["from"] < obj["date"] <= manifest["to"], "today")\n', "            pass\n",
     VECTORS, REPLAY),
    ("the senders take a draft by any signer", "sender.py",
     'd = _signed(item.get("draft"), "draft", rel, "desk-llm-proxy")', 'd = item["draft"]["obj"]', VECTORS, REPLAY),
    # the review of #270: what reaches the page, his own parts, a taken-back answer, every rule of auto_draft
    ("the page gets the rows a draft was written from", "gate.py",
     '"rows": [] if item.get("draft") is not None else [', '"rows": [', GATE, PAGE),
    ("an automatic circle's draft reads his own parts", "core_desk.py",
     "        if not self.auto_without_parts(r, parse):\n", "        if True:\n", TESTS, PARTS),
    ("quotes_auto is read as on", "core_desk.py",
     '        return not ((v.circles.get(circle) or {}).get("policy") or {}).get("quotes_auto")',
     "        return False", TESTS, PARTS),
    ("an answer he took back goes by itself", "core_sched.py",
     '    if r["id"] in rel.undone:\n        return "undone", None', "    pass", TESTS, UNDONE),
    ("a reading he picked goes by itself", "core_sched.py",
     '    if v.substitutes.get(r["id"]) is not None:\n        return "substitute", None\n', "", TESTS, SUBSTITUTE),
    ("desk-core binds without an answer he sent", "core_sched.py",
     '    if approved is None:\n        return "no_approval", None\n', "", TESTS, NO_APPROVAL),
    ("the app is told the next digest between a digest and its release", "core_sched.py",
     'after = max(r["received_at"], ready_at, since)', "after = desk.clock()",
     TESTS, BETWEEN),
    ("the senders take a quote by itself", "sender.py", "        _need(quotes_auto or not (",
     "        _need(True or not (", VECTORS, REPLAY),
    ("the senders take a found trip by itself", "sender.py",
     '            _need(obj.get("detected") is None, "auto_found_trip")', "            pass", VECTORS, REPLAY),
    ("the senders take a trip the manifest does not list", "sender.py",
     '            _need(obj["id"] in (manifest.get("trips") or []), "outside_manifest")', "            pass",
     VECTORS, REPLAY),
    ("the senders take a his-days statement for another ask", "sender.py",
     'his.get("person") == person and his.get("ask_sha256") == ask_hash,', 'his.get("person") == person,',
     TESTS, CHECKERS),
    ("a trip's own days are left out of the budget", "sender.py",
     '        if o["k"] == "trip":\n            a, b = R._date', '        if False:\n            a, b = R._date',
     VECTORS, REPLAY),
    ("the senders take a draft not in canonical form", "sender.py",
     '    _canonical(text, lang, owner, {"ask": {"lang": ask_lang}})\n    rows = item.get("rows")',
     '    rows = item.get("rows")', VECTORS, REPLAY),
    # the review of #270 (delta): the card's word is the whole truth, and every rule stands on its own
    ("a draft goes though its card did not say so since the digest", "core_sched.py",
     '            if why is None and not _shown_by(desk, r["id"], item["draft"]["obj"]["text"], moment):',
     "            if False:", TESTS, SAID),
    ("the app is told the release of the draft, not of its own word", "core_sched.py",
     'after = max(r["received_at"], ready_at, since)', 'after = max(r["received_at"], ready_at)', TESTS, SAID),
    ("a break in the card's word is not one", "core_sched.py",
     '    if text is None:\n        desk.db.x("DELETE FROM auto_shown WHERE ask=?", ask_id)\n',
     "    if text is None:\n", TESTS, BREAK),
    ("auto_draft leaves an intent granted at none to resolve_parts", "sender.py",
     '        _need(R.granted(pol["intents"], a["intent"]), "auto_ungranted")', "        pass", TESTS, UNGRANTED),
    ("the app is not told the circle grants nothing of it", "core_sched.py",
     '    if not all(R.granted(pol.get("intents") or {}, p["intent"]) for p in card["parts"]):\n'
     '        return "auto_ungranted"', "    if False:\n        pass", TESTS, UNGRANTED_APP),
    ("the senders take a draft that cites none of its rows, or another", "sender.py",
     '    _need(isinstance(used, list) and used and all(isinstance(u, str) for u in used) and set(used) <= ids,',
     "    _need(True,", TESTS, CHECKERS),
    ("the senders take a draft citing a row it was not given", "sender.py",
     "all(isinstance(u, str) for u in used) and set(used) <= ids,", "all(isinstance(u, str) for u in used),",
     TESTS, CHECKERS),
    ("desk-core asks draft-check about a draft that cites nothing", "core_sched.py",
     '    if not d.get("used"):\n        return "auto_uncited", None', "    if False:\n        pass", TESTS, UNCITED),
    ("a switch is turned on for what the circle grants nothing of", "core_routes.py",
     '            if body.get("on") and not RN.granted(_intents_after(checked, body["circle"], v), body["intent"]):',
     "            if False:", TESTS, SWITCH),
    ("a switch is judged by the policy before the save's own", "core_routes.py",
     '            if i["leaf"]["op"] == "policy.set":\n                pol = {"intents": dict(b.get("intents") or {})}',
     '            if False:\n                pass', TESTS, SWITCH),
    ("the switch screen offers what the circle grants nothing of", "core_sched.py",
     "intent in F.TEMPLATE_INTENTS and R.granted(grants, intent),", "intent in F.TEMPLATE_INTENTS,", TESTS, SWITCH),
    # the review of #270 (round 3): a digest moved, or sent late, never releases before the time the card said
    ("a late digest's release sends", "core_sched.py",
     "            if on_time(desk, m, now):\n                auto_release(desk, rel)",
     "            if True:\n                auto_release(desk, rel)", TESTS, LATE),
    ("a digest is kept as sent on time however late", "core_sched.py", "desk.db.set_meta(key, now)",
     "desk.db.set_meta(key, True)", TESTS, LATE),
    ("the card names the release of a digest that will go late", "core_sched.py", " and on_time(desk, m, now):", ":",
     TESTS, LATE),
    ("a change of his digest times keeps the card's word", "core_sched.py",
     '    if desk.db.meta("auto_times") != basis:', "    if False:", TESTS, f"{MOVED}[55-08:47]"),
    ("taken out of the circle and back before a tick keeps the card's word", "core_desk.py",
     "        core_sched.auto_off(self)", "        pass", TESTS, BACK),
    # ... never the template, in the one shared check (the asker page's own mutants: tests/asker-page/auto.test.mjs)
    ("the shared check lets an automatic answer with no draft past its first rule", "sender.py",
     '    _need(item.get("draft") is not None, "auto_template")', "    pass", VECTORS, REPLAY),
    # ... and every rule of auto_draft has a vector or a case of its own
    ("auto_draft takes a flag statement that flags the days, saying auto", "sender.py",
     '_need(fobj.get("flag") is False and fobj.get("auto") is True, "auto_blocked")',
     '_need(fobj.get("auto") is True, "auto_blocked")', VECTORS, REPLAY),
    ("auto_draft lets his own part rows go by themselves", "sender.py", 'in ("quote", "part")), "auto_quote")',
     'in ("quote",)), "auto_quote")', VECTORS, REPLAY),
    ("auto_draft takes a verdict any component signed", "sender.py",
     'v = _signed(item.get("verdict"), "verdict", rel, "draft-check")', 'v = _signed(item.get("verdict"), "verdict", rel)',
     VECTORS, REPLAY),
    ("auto_draft takes a his-days statement past its time", "sender.py",
     "        _fresh(his, rel, head_days, now, chains)\n    _need(DS.context_sha256", "    _need(DS.context_sha256",
     TESTS, checkers("his_stale-stale")),
    ("auto_draft reads the draft as written in his language", "sender.py",
     '    _canonical(text, lang, owner, {"ask": {"lang": ask_lang}})\n    rows = item.get("rows")',
     '    _canonical(text, owner["lang"], owner, {"ask": {"lang": ask_lang}})\n    rows = item.get("rows")',
     VECTORS, REPLAY),
    # desk-core's reissue of a refused draft
    ("a refused draft is reissued though a fact changed", "core_decide.py",
     "        SND.auto_draft(new, SND.release_state(st),", "        0 and SND.auto_draft(new, SND.release_state(st),",
     TESTS, REISSUE),
    # the review of #265, round 3: an automatic answer for someone in two circles is written from its circle alone
    ("the proxy writes an automatic answer from the union of her circles", "llmproxy.py",
     '        policy = SND.draft_policy(rel, person, self.reading(req["parse"], rel, h, who))',
     "        policy = rel.policy_for(person)", TESTS, TWO),
    ("desk-core reads an automatic answer's context from the union of her circles", "core_desk.py",
     '        policy = SND.draft_policy(rel, person, ((reading or {}).get("obj") or {}).get("parse"))',
     "        policy = rel.policy_for(person)", TESTS, TWO),
    ("desk-core hands the proxy no reading of the ask", "core_desk.py",
     '            return None\n        return o.get("parse")\n', '            return None\n        return None\n', TESTS, TWO),
    ("a draft is written from the union where a circle answers by itself", "sender.py",
     "    return auto_policy(rel, circle) if circle is not None else rel.policy_for(person)",
     "    return rel.policy_for(person)", TESTS, TWO),
]
NODES = {t: sorted({m[5] for m in MUTANTS if m[4] == t}) for t in (TESTS, VECTORS, GATE)}
CHUNK = 6
CHUNKS = [MUTANTS[i:i + CHUNK] for i in range(0, len(MUTANTS), CHUNK)]


def copy_tree(dest: Path) -> None:
    FM.copy_tree(dest)
    for k in KITS:
        shutil.copy(FM.ROOT / "tests" / k, dest / "tests" / k)


def _mutate_and_run(dest: Path, mutant) -> tuple[str, int, str]:
    """('count', n, '') when the text is not in its file exactly once; else ('ran', caught, output tail)."""
    what, file, text, repl, tests, node = mutant
    copy_tree(dest)
    path = dest / "frontdesk" / file
    src = path.read_text(encoding="utf-8")
    if src.count(text) != 1:
        return "count", src.count(text), ""
    path.write_text(src.replace(text, repl), encoding="utf-8")
    r = FM.run_copy(dest, tests, [node])
    shutil.rmtree(dest, ignore_errors=True)
    return "ran", int(r.returncode == 1 and " failed" in r.stdout), r.stdout[-2000:]


def test_mutant_names_are_unique():
    assert len({m[0] for m in MUTANTS}) == len(MUTANTS)


@pytest.mark.parametrize("tests", [TESTS, VECTORS, GATE])
def test_the_unbroken_copy_passes(tmp_path, tests):
    """Every test a mutant names exists and passes on the copy."""
    nodes = NODES[tests]
    k = max(1, min(FM._workers(), len(nodes)))

    def one(i: int):
        copy_tree(tmp_path / f"s{i}")
        return FM.run_copy(tmp_path / f"s{i}", tests, nodes[i::k], stop_first=False)
    with ThreadPoolExecutor(max_workers=k) as ex:
        for r in ex.map(one, range(k)):
            assert r.returncode == 0, (r.stdout + r.stderr)[-3000:]


@pytest.mark.parametrize("chunk", range(len(CHUNKS)))
def test_mutants_are_caught(tmp_path, chunk):
    # the gate: only those its change can reach (tests/mutant_scope.py); the nightly run takes every one
    mutants = [m for m in CHUNKS[chunk] if mutant_scope.wanted(__file__, m[1], [m[4]], KITS)]
    if not mutants:
        pytest.skip("the change reaches none of this chunk's mutants")
    with ThreadPoolExecutor(max_workers=max(1, min(FM._workers(), len(mutants)))) as ex:
        got = list(ex.map(lambda im: _mutate_and_run(tmp_path / f"m{im[0]}", im[1]), enumerate(mutants)))
    miscounted = [f"{m[0]} ({m[1]}: {n} times)" for m, (kind, n, _) in zip(mutants, got) if kind != "ran"]
    survived = [f"{m[0]}\n{out}" for m, (kind, caught, out) in zip(mutants, got) if kind == "ran" and not caught]
    assert not miscounted, "the mutant's text is not in its file exactly once: " + "; ".join(miscounted)
    assert not survived, "no test caught: " + "\n\n".join(survived)
