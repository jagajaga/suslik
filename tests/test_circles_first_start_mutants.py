# SPDX-License-Identifier: AGPL-3.0-only
"""The rules that a first set-up and the first answers stand on can fail: each mutant breaks one in a copy of the front
desk, and the test written for it, on the real services, must then fail (tests/frontdesk_mutants.py runs them)."""
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import frontdesk_mutants as FM
import mutant_scope

COPIED = ("frontdesk/", "stack/public/asker/", "stack/compose.yml",
          "stack/optional/suslik/EXPERIMENTAL_OF_DATA_DIR.yml")       # what it breaks or reads, for the planner (scripts/ci-changes.py)
EVERY, FLAG, LIST, STAND = ("circles_every_question_kit.py", "test_circles_late_flag.py", "circles_open_list_kit.py",
                            "test_circles_standing.py")
READ, KEYS, HOLD = "test_circles_reading.py", "test_circles_own_keys.py", "test_circles_release_hold.py"
ASKS, PEERS = "test_frontdesk_llm.py", "test_frontdesk_core_peers.py"
KITS = ("frontdesk_core_kit.py", "frontdesk_kit.py", "gate_kit.py", "test_circles_e2e.py", "circles_undo_kit.py", EVERY,
        LIST, ASKS, PEERS, "test_frontdesk_core.py")
FAST = "test_a_set_up_from_a_device_with_a_fast_clock_is_taken_once_its_time_has_come[90000]"
GONE = "test_a_reader_whose_marks_are_gone_waits_for_his_signature_however_its_clock_goes"
POLLS = "test_the_day_signer_computes_no_more_often_once_it_has_looked"
LATE = "test_a_flag_after_desk_gate_took_the_answer_brings_the_card_back"
OWN = "test_his_own_words_and_the_polite_no_never_wait_for_a_flag"
SENT = "test_a_sent_answer_stays_in_the_open_list_until_it_has_gone"
LATER = "test_a_question_the_model_missed_is_read_later_and_its_card_renewed[busy]"
NEVER = "test_a_question_that_will_not_be_read_says_so_and_is_asked_no_more"
AGAIN = "test_the_same_words_asked_again_are_read_again_and_an_older_reading_is_refused"
ONE = "test_questions_are_read_one_at_a_time_and_waiting_holds_up_nothing"
TRIES = "test_the_tries_are_spaced_out_until_the_ask_ends_and_a_restart_changes_nothing"
PINS = "test_the_set_up_pins_the_key_the_part_signs_with"
STAYS = "test_a_set_up_done_again_leaves_every_mounted_folder_where_it_is"
ASKED = "test_a_question_still_open_is_asked_again_under_the_new_set_up"
LATE_RUN = "test_a_run_that_outlives_the_old_set_up_leaves_nothing_for_the_new"
HALF = "test_a_set_up_done_again_that_was_stopped_is_finished_by_the_next_login"
DOCTOR = "test_the_doctor_names_a_part_that_signs_with_another_key"
DAY = "test_circles_asked_day.py"
OVER = "test_no_draft_once_the_day_is_over_for_the_asker_and_an_open_card_says_so"
WAY = "test_what_is_on_its_way_is_never_collapsed_and_an_automatic_answer_is_not_listed"
SEND = "test_circles_set3_send.py"
UNDONE = "test_an_answer_taken_back_before_it_left_never_arrives_and_his_next_one_leaves_once"
REMOVED = "test_an_answer_a_removed_device_sent_never_leaves_and_the_other_device_sends_his"
FIVE = "test_five_in_an_hour_hold_the_fifth_and_one_lift_lets_five_more_through_once"

# (what breaks, file, text, replacement, the test file, the test that must fail)
MUTANTS = [
    # an answer that a device approved which he has removed since, in a circle of ticked facts
    ("a removed device still approves at desk-core", "core_desk.py",
     """        if signer is None or not st.key_valid(env["key"], narrowing=True) \\
                or not st.key_valid(env["key"], ap, narrowing=True):""", "        if signer is None:", SEND, REMOVED),
    ("a refused answer does not bring the question back", "core_decide.py",
     '        _back_to_owner(desk, r)\n        return {"ok": True, "state": "changed"}',
     '        return {"ok": True, "state": "changed"}', SEND, REMOVED),
    # an undo before the answer leaves
    ("an answer desk-gate took back leaves the ask decided", "core_decide.py",
     '    _back_to_owner(desk, r, "undone")\n    return {"ok": True, "state": "undone"}',
     '    return {"ok": True, "state": "undone"}', SEND, UNDONE),
    # "Release hold": what raised a hold raises no other, and one signature lifts one hold
    ("a lifted hold comes back with the same hour", "core_desk.py",
     "        since = self._counts_from(person, now - 3600_000)", "        since = now - 3600_000", SEND, FIVE),
    ("a refused lift ends the hold", "core_decide.py",
     "        recs = desk.append(signed, checked)          # his signature, once: refused, it changes nothing here\n"
     "        with desk.db.tx() as db:\n", "        recs = None\n        with desk.db.tx() as db:\n", SEND, FIVE),
    # each part's own key is the one the set-up pins
    ("desk-gate signs with a key of its own", "gate.py", "        self.key = compkey.load_or_make(cfg.circles_dir, READER)",
     "        self.key = load_or_make_vapid(cfg.key_dir)", KEYS, f"{PINS}[desk-gate-the part]"),
    ("the set-up pins a key of its own", "genesis.py", "P.pub_of(compkey.load_or_make(d, c)) if make",
     "P.pub_of(P.new_key()) if make", KEYS, f"{PINS}[day-signer-the part]"),
    ("a key made at the same time put over the one there", "compkey.py", "            os.link(tmp, path)",
     "            CH.write_atomic(path, scalar.encode(), mode=0o600)", KEYS, "test_a_key_that_is_there_is_never_replaced"),
    ("a part goes on with the key that came second", "compkey.py", "        _make(kpath)\n        priv = _load(kpath)",
     "        priv = P.new_key()\n        _make(kpath)", KEYS, "test_a_start_and_a_set_up_at_once_have_one_key"),
    ("the doctor looks only at the published key", "core_readers.py",
     ' and (mark is None or compkey.verify_obj(mark, c, "mark", pub))', "", KEYS, DOCTOR),
    ("the doctor looks only at the mark", "core_readers.py", "CH.published_pub(circles_dir, c) == pub and ", "", KEYS, DOCTOR),
    ("another key is no fault for the doctor", "core_readers.py", " and not strange else 1", " else 1", KEYS, DOCTOR),
    # the set-up done again: the folders stay, and one that was stopped is finished first
    # (the walk is named in two pieces: scripts/ci-changes.py takes a test that names one for a reader of every doc)
    ("a reset moves the folders", "genesis.py", "        for folder, _, names in os.walk" "(top):\n",
     '        os.makedirs(os.path.join(d, f"{sub}-before-{stamp}"), exist_ok=True)\n'
     "        for n in [x for x in os.listdir(top) if os.path.isdir(os.path.join(top, x))]:\n"
     '            os.rename(os.path.join(top, n), os.path.join(d, f"{sub}-before-{stamp}", n))\n'
     "        for folder, _, names in os.walk" "(top):\n", KEYS, STAYS),
    ("a reset makes the folders anew", "genesis.py", "                    _move(os.path.join(folder, n), os.path.join(kept, n))\n",
     "                    _move(os.path.join(folder, n), os.path.join(kept, n))\n"
     "            if folder != top:\n                os.rename(folder, folder + '.old')\n"
     "                os.mkdir(folder)\n                os.rmdir(folder + '.old')\n", KEYS, STAYS),
    ("a reset moves the logs before the genesis", "genesis.py",
     '    if anchored(d):\n        _move(os.path.join(anchor, "genesis.cbor"), os.path.join(d, f"anchor-before-{stamp}", '
     '"genesis.cbor"))\n    for sub in ("anchor", "log", "digest"):', '    for sub in ("log", "anchor", "digest"):', KEYS, f"{HALF}[plain login]"),
    ("the old calendar questions stay", "genesis.py", '("anchor", "log", "digest"):', '("anchor", "log"):', KEYS,
     f"{ASKED}[day-signer]"),
    ("the old quote questions stay", "genesis.py", '("anchor", "log", "digest"):', '("anchor", "log", "digest/horizon"):',
     KEYS, f"{ASKED}[desk-export]"),
    ("a late run's marks stay", "genesis.py", "else [*_marks(d), *glob.glob(", "else [*glob.glob(", KEYS,
     f"{LATE_RUN}[day-signer]"),
    ("a late run's questions stay", "genesis.py", 'else [*_marks(d), *glob.glob(os.path.join(d, "digest", "*", "*.cbor"))]',
     "else _marks(d)", KEYS, f"{LATE_RUN}[desk-export]"),
    ("a second writer clears what the first one's readers wrote", "genesis.py", "for p in [] if anchored(d) else [", "for p in [",
     KEYS, f"{LATE_RUN}[day-signer]"),
    ("a genesis is written beside half-moved logs", "genesis.py",
     '    if unfinished_reset(d) is not None:\n        raise', "    if False:\n        raise", KEYS, f"{HALF}[plain login]"),
    ("the app is offered a set-up beside half-moved logs", "genesis.py",
     "    if unfinished_reset(d) is not None:\n        return base", "    if False:\n        return base", KEYS,
     f"{HALF}[plain login]"),
    ("a plain login forgets a reset that was stopped", "genesis.py", "    stopped = unfinished_reset(d) is not None\n",
     "    stopped = reset and unfinished_reset(d) is not None\n", KEYS, f"{HALF}[plain login]"),
    ("a file that is kept already is written over", "genesis.py", "    while os.path.lexists(kept):", "    while False:", KEYS,
     f"{HALF}[--reset-approvers]"),
    # "Release hold": what raised a hold raises no other
    # a set-up from a device with a fast clock
    ("desk-gate keeps a view from before the set-up's time", "gate.py",
     " and (self._view.again_at is None or now_ms < self._view.again_at):", ":", STAND, FAST),
    ("desk-gate does not know when to look again", "gate.py",
     "                    v.again_at = CH.looks_again_at(self.cfg.circles_dir, READER, st, now_ms)\n",
     "                    pass\n", STAND, FAST),
    ("the day signer looks again after a quarter of an hour", "daysign.py", "key != last_key or early:",
     "key != last_key:", STAND, POLLS),
    ("the day signer computes at every poll once it was early", "daysign.py", "            was, early = early, False\n",
     "            was = early\n", STAND, POLLS),
    ("a reader that is early says no more than that it is not ready", "reader.py",
     "        if CH.looks_again_at(circles_dir, reader, st, now) is not None:", "        if False:", STAND, POLLS),
    ("a reader with a mark left looks again by itself", "chains.py",
     '(*(f"{c}.json" for c in P.CHAINS), "mark.cbor"))\n', '(f"{c}.json" for c in P.CHAINS))\n', STAND, GONE),
    ("a reader that waits for him looks again by itself", "chains.py",
     'return None if json.load(f).get("genesis") == st.fingerprint else at', "return at", STAND, GONE),
    ("the state calls it a reader that never started", "core_readers.py", "        return AGAIN, None\n",
     "        pass\n", STAND, FAST),
    ("the state leaves out when it looks again", "core_readers.py",
     'st.genesis["ts"] if state == AGAIN else None', "None", STAND, FAST),
    ("the doctor calls it a fault", "core_readers.py", 'x["state"] in (OK, AGAIN)', 'x["state"] == OK', STAND,
     "test_the_doctor_takes_a_reader_that_looks_again_by_itself_for_no_fault"),
    # the scheduled jobs in the state
    ("the log's words reach the app", "core_readers.py", '"late_after_s", "failed_at")', '"late_after_s", "failed_at", "why")',
     STAND, "test_the_state_shows_each_job_with_its_last_success_and_one_sentence"),
    ("a job that is well has a sentence of trouble", "core_readers.py", 'None if r["state"] == JS.OK else ', "",
     STAND, "test_the_state_shows_each_job_with_its_last_success_and_one_sentence"),
    # what an answer about days needs, and what needs none
    ("a no is not sent again without a statement", "core_decide.py",
     'if item.get("type") == "answer" and item["decision"]["sender"]["leaf"]["kind"] != "template":', "if False:", FLAG,
     "test_a_polite_no_is_sent_again_whatever_the_day_signer_says_meanwhile"),
    # a flag raised after he signed
    # the open list
    ("an answer whose card is gone is in the open list", "core_routes.py",
     '                if state == "open" and x["state"] != "open":', "                if False:",
     "test_frontdesk_core_peers.py", "test_an_answer_to_a_peer_is_never_listed_as_one_he_can_still_take_back"),
    # a question the model could not read when it came
    ("a parse is given back and the text may be parsed again", "llmproxy.py",
     "            pass                                # it answered", "            self.unclaim(name)  # it answered",
     "test_frontdesk_llm.py", "test_output_that_fails_the_schema_is_this_asks_one_answer"),
    ("the proxy signs a day no calendar is asked about", "parse_schema.py", "    if not R.in_years(d):",
     "    if False:", "test_frontdesk_llm.py", "test_output_that_fails_the_schema_becomes_other"),
    ("the proxy signs a meeting no calendar is asked about", "parse_schema.py",
     "            if not R.in_years(start.date()):", "            if False:", "test_frontdesk_llm.py",
     "test_output_that_fails_the_schema_becomes_other"),
    ("an ask closed while it was read is opened again", "core_desk.py", "collapsed=0 WHERE id=? AND state='new'\"",
     'collapsed=0 WHERE id=?"', READ, "test_an_ask_closed_while_the_model_is_asked_stays_closed"),
    ("the provider's message is in the log", "llmproxy.py", ' and re.fullmatch(r"[a-z_]{1,40}", kind) else ""',
     ' else ""', READ, "test_the_proxys_log_names_the_fault_and_nothing_else"),
    ("every due question is read in one go", "core_desk.py", "            self.ensure_parsed(min(due)[2])",
     "            [self.ensure_parsed(x[2]) for x in due]", READ, ONE),
    ("it asks every minute for ever", "core_desk.py", "READ_AGAIN_MS[min(tries, len(READ_AGAIN_MS)) - 1]", "60_000", READ, TRIES),
    ("a restart forgets the tries", "core_desk.py", "            self._write_open(ask_id, o)\n        if signed is not None:",
     "            if signed is not None:\n                self._write_open(ask_id, o)\n        if signed is not None:", READ, TRIES),
    ("a refusal of the text is asked about for ever", "core_desk.py", 'None if why == "final" or bad > 1 else', "None if bad > 1 else",
     READ, f"{NEVER}[refused: served]"),
    ("answers that fail the check are asked for for ever", "core_desk.py", 'None if why == "final" or bad > 1 else',
     'None if why == "final" else', READ, f"{NEVER}[two answers fail the check]"),
    ("a held question reaches the model", "core_desk.py", 'o.get("parse") is not None or self.held_now(r) or ',
     'o.get("parse") is not None or ', READ, "test_only_open_questions_meant_for_the_model_are_read_again"),
    ("an answered question reaches the model", "core_desk.py",
     "WHERE state='open' AND owner_only=0\") if self.llm", 'WHERE owner_only=0") if self.llm', READ,
     "test_only_open_questions_meant_for_the_model_are_read_again"),
    ("the model is waited for under the person's lock", "core_desk.py",
     "        signed, why = self._parse(o, r)                            # up to a minute, so under no lock\n",
     '        with self.person_lock(r["person"]):\n            signed, why = self._parse(o, r)\n', READ, ONE),
    ("a late parse brings back a question that is gone", "core_desk.py",
     '            o = self.read_open(ask_id)\n            if o is None or o.get("parse") is not None:            # gone',
     "            if False:            # gone", READ, "test_an_answer_that_comes_after_the_ask_has_gone_writes_nothing"),
    ("a question tried no more still says not yet", "core_desk.py", 'return "unreadable" if self.llm is None or',
     'return "unreadable" if False and', READ, f"{NEVER}[refused: served]"),
    ("an ask is forgotten before its signature is too old", "llmproxy.py", " - AS.MAX_SKEW_MS          # a signature", "  # a signature",
     ASKS, "test_an_ask_is_remembered_for_as_long_as_its_signature_is_taken"),
    # one parse per signed ask: never per text, and never per signature
    ("the same question is read once, whoever asks it", "llmproxy.py", "        self.claim(name)\n", "        name = h\n        self.claim(name)\n",
     ASKS, "test_the_same_question_is_read_for_everyone_who_asks_it"),
    ("one credential's two asks are one", "llmproxy.py", 'sig["assertion"]["gate_nonce"], signed_at, h)', "h)", ASKS,
     "test_the_same_question_is_read_for_everyone_who_asks_it"),
    ("a preview is read once, however often it is signed", "llmproxy.py", 'served_name("preview", env["key"], env["id"], h)',
     'served_name("preview", env["key"], h)', ASKS, "test_the_same_question_is_read_for_everyone_who_asks_it"),
    ("the twin of a signature buys another parse", "llmproxy.py", 'served_name("assertion", who["cred_sha256"],',
     'served_name("assertion", sig["assertion"]["signature"], who["cred_sha256"],', ASKS, "test_one_signed_ask_gets_one_parse_however_it_is_spelled"),
    ("the twin of a preview's signature buys another parse", "llmproxy.py", 'served_name("preview", env["key"],',
     'served_name("preview", s["sig"], env["key"],', ASKS, "test_one_signed_ask_gets_one_parse_however_it_is_spelled"),
    ("an ask is claimed only when the model has answered", "llmproxy.py", "        self.claim(name)\n", "", ASKS,
     "test_a_stop_in_the_middle_of_a_parse_never_buys_a_second_one"),
    ("a peer's unsigned field makes another ask", "llmproxy.py", 'served_name("peer", P.hx(signed))',
     'served_name("peer", P.dhash(f))', PEERS, "test_the_proxy_checks_the_cosignature_against_the_pinned_root"),
    ("an older reading of the same words is taken", "core_desk.py",
     "        if not SND.read_for(obj, asked_at):", "        if False:", READ, AGAIN),
    ("a reading made before the ask is taken for a peer", "core_desk.py",
     'o["frame"]["at"] * 60_000 if r["channel"]', 'o["frame"]["at"] if r["channel"]', READ,
     "test_a_peers_question_takes_no_reading_from_before_it"),
    ("a preview takes an older reading", "core_decide.py", 'signed["env"]["ts"]):', "0):", READ,
     "test_a_preview_takes_no_reading_from_before_it"),
    ("a reading is refused when the gate's clock is ahead", "sender.py", "asked_at - READ_SKEW_MS", "asked_at", READ,
     "test_a_phone_whose_clock_runs_ahead_is_still_read"),
    ("an ask the record has forgotten is read again", "llmproxy.py", "not now - self.ttl_ms <= signed_at <= now", "not signed_at <= now",
     READ, "test_an_ask_older_than_the_record_is_refused_whoever_signed_it"),
    ("a peer's question counts as signed before the start", "llmproxy.py", 'sig["frame"]["at"] * 60_000', 'sig["frame"]["at"]',
     READ, AGAIN),
    # the day a question is about
    ("the model is told the weekday short", "llmproxy.py", "({calendar.day_name[today.weekday()]})",
     "({today.strftime('%a')})", DAY, "test_the_model_is_told_the_weekday_in_english_whatever_the_locale[C]"),
    ("the model is told the day before's weekday", "llmproxy.py", "calendar.day_name[today.weekday()]",
     "calendar.day_name[today.weekday() - 1]", DAY,
     "test_the_model_is_told_the_weekday_in_english_whatever_the_locale[C]"),
    ("the reading says when it was read, not when it was asked", "llmproxy.py", '"asked_at": asked_at, "parse"',
     '"asked_at": self.clock(), "parse"', DAY, "test_a_preview_counts_from_the_time_he_signed_it"),
    ("a zone that does not exist is read in UTC", "llmproxy.py", """        if P.zone(ask["tz"]) is None:""",
     "        if False:", DAY, "test_a_zone_that_does_not_exist_is_never_read_as_another[Mars/Olympus]"),
]
CHUNK = 6
CHUNKS = [MUTANTS[i:i + CHUNK] for i in range(0, len(MUTANTS), CHUNK)]


def copy_tree(dest: Path) -> None:
    FM.copy_tree(dest)
    shutil.copytree(FM.ROOT / "stack" / "public" / "asker", dest / "stack" / "public" / "asker")
    for c in COPIED[2:]:
        (dest / c).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(FM.ROOT / c, dest / c)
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


NODES = sorted({(m[4], m[5]) for m in MUTANTS})


@pytest.mark.parametrize("tests", sorted({t for t, _ in NODES}))
def test_the_unbroken_copy_passes(tmp_path, tests):
    """Every test a mutant names exists and passes on the copy."""
    nodes = [n for t, n in NODES if t == tests]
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
