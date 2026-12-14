# SPDX-License-Identifier: AGPL-3.0-only
"""Every guard of the release path can fail: each mutant breaks one rule in a copy of frontdesk/, and the tests that
hold that rule must then fail (docs/CIRCLES.md §16.1 "Release", "Calendar", "Trips"; §16.3 "Hidden data",
"draft-check"). The senders, the canonical form, the templates, the day signer, desk-export and draft-check."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FD = ROOT / "frontdesk"
SND, CAN, REN, DAY, EXP, DCK = ("test_frontdesk_sender.py", "test_frontdesk_canonical.py", "test_frontdesk_render.py",
                                "test_frontdesk_daysign.py", "test_frontdesk_export.py",
                                "test_frontdesk_draftcheck.py")

# (what breaks, file, text, replacement, the test file that must fail)
MUTANTS = [
    ("stop.all is ignored", "sender.py", '    _need(not rel.stopped(), "stopped")', "    pass", SND),
    ("a key revoked since it signed passes", "sender.py",
     '_need(st.key_valid(env["key"], at) and st.key_valid(env["key"]), "key_not_valid")',
     '_need(st.key_valid(env["key"], at), "key_not_valid")', SND),
    ("a replayed decision passes", "sender.py",
     '_need(nonce not in ledger.nonces and ctr_key not in ledger.ctrs and ask_id not in ledger.asks, "replay")',
     "pass", SND),
    ("a body that does not re-render passes", "sender.py",
     '_need(CN.body_sha256(body) == snd["body_sha256"], "rerender_mismatch")', "pass", SND),
    ("a preview that differs passes", "sender.py",
     '_need(CN.body_sha256(preview) == snd.get("preview_sha256"), "preview_mismatch")', "pass", SND),
    ("the gate looks up a changes head it never verified (slices)", "sender.py",
     "    for c in chains:\n        p = _pos(rel, c, heads[c])", "    for c in P.CHAINS:\n        p = _pos(rel, c, heads[c])",
     SND),
    ("the gate looks up a changes head it never verified (decision)", "sender.py",
     '    for c in chains:\n        _need(env["heads"][c] in st.positions[c], "unknown_head")',
     '    for c in P.CHAINS:\n        _need(env["heads"][c] in st.positions[c], "unknown_head")', SND),
    ("another asker receives it", "sender.py", '_need(to.get("asker") == asked["asker"], "wrong_recipient")',
     "pass", SND),
    ("another channel sends it", "sender.py",
     '_need(isinstance(to, dict) and to.get("channel") == state.channel, "wrong_channel")',
     '_need(isinstance(to, dict), "wrong_channel")', SND),
    ("a slice past not_after passes", "sender.py",
     '_need(isinstance(obj.get("not_after"), int) and obj["not_after"] > now, "stale")',
     '_need(isinstance(obj.get("not_after"), int), "stale")', SND),
    ("a slice older than the head passes", "sender.py",
     '_need(isinstance(obj.get("export_seq"), int) and obj["export_seq"] >= head["export_seq"], "older_than_head")',
     "pass", SND),
    ("heads.min is ignored", "sender.py", '_need(p >= rel.heads_min.get(c, 0), "below_heads_min")', "pass", SND),
    ("a held verdict sends without the second step", "sender.py",
     '_need(cls == "proceed" or (cls == "held" and snd.get("second") is True), "held")',
     '_need(cls in ("proceed", "held"), "held")', SND),
    ("an owner body outside canonical form passes", "sender.py",
     '_need(CN.canonical(text, (owner["lang"], asked["ask"]["lang"])) == text, "not_canonical")', "pass", SND),
    ("the per-ask budget is ignored", "sender.py", '_need(days <= int(b["days_ask"]), "over_budget")', "pass", SND),
    ("the month's budget is ignored", "sender.py",
     '_need(ledger.days_since(person, now - MONTH_MS) + days <= int(b["days_month"]) * share // 100, "over_budget")',
     "pass", SND),
    ("a flagged card goes in a batch", "sender.py",
     '_need(snd.get("flagged") is True and dec["page"]["index"] == 0 and dec["sender"]["index"] == 1, "flagged")',
     '_need(snd.get("flagged") is True, "flagged")', SND),
    ("a change leaf rides in a batch", "sender.py",
     '_need(dec["page"]["index"] == 0 and dec["sender"]["index"] == 1, "change_in_batch")', "pass", SND),
    ("a left-out trip row passes", "sender.py", '_need(tid in out, "left_out_row")', "pass", SND),
    ("a quote goes to someone the mark does not name", "sender.py",
     '_need(rel.receives(person, m["receivers"], m["seq"]), "not_a_receiver")', "pass", SND),
    ("an unconfirmed trip passes", "sender.py",
     '_need(t is not None and t["trip"] == obj["trip"], "trip_not_confirmed")', "pass", SND),
    ("Adjust widens the policy", "sender.py",
     '_need(R.rank(intent, precision) <= R.rank(intent, allowed), "widens_policy")', "pass", SND),
    ("an undone ask still sends", "sender.py", '_need(ask_id not in rel.undone, "undone")', "pass", SND),
    ("an old decision passes", "sender.py",
     '_need(now - env["ts"] <= DECISION_TTL_MS and env["ts"] <= now + CLOCK_SKEW_MS, "decision_expired")', "pass",
     SND),
    ("format characters pass", "canonical.py", '    if gc == "Cf":', "    if False:", CAN),
    ("variation selectors pass", "canonical.py", '    if _is("variation_selector", cp):', "    if False:", CAN),
    ("mixed-script words pass", "canonical.py", "            if not resolved:", "            if False:", CAN),
    ("URLs pass", "canonical.py", "    for rx in _URL:", "    for rx in ():", CAN),
    ("unassigned code points pass", "canonical.py", '    if gc in ("Cs", "Cn"):', '    if gc == "Cs":', CAN),
    ("travel shows at day precision", "render.py",
     '    if s == "travel" and rank("availability", precision) < rank("availability", "free_busy_travel_day"):',
     "    if False:", REN),
    ("clock times show without whereabouts", "render.py",
     '            times = r.get("times") if times_ok else None', '            times = r.get("times")', REN),
    ("an invitation of tuned length measures the calendar", "daysign.py",
     "            busy = bool(foreign) or own_cover * 2 >= (b - a)", "            busy = own_cover * 2 >= (b - a)",
     DAY),
    ("unseen events count", "daysign.py", "        if use_seen and not cur_seen:", "        if False:", DAY),
    ("a trip inside the lead time is released", "daysign.py",
     '            and trip["from"] >= today + dt.timedelta(days=lead))', "            )", DAY),
    ("hidden patterns are not smoothed", "daysign.py",
     "            if weekly >= SMOOTH_MIN or monthly >= SMOOTH_MIN:", "            if False:", DAY),
    ("a trip over a hidden event is released", "daysign.py",
     "        blocked = any(i.hidden and i.a < hi and i.b > lo for i in ivs)", "        blocked = False", DAY),
    ("desk-export quotes someone else's name", "export.py",
     "            if not CN.is_canonical(text, (owner_lang,)) or check.names_someone(text):",
     "            if not CN.is_canonical(text, (owner_lang,)):", EXP),
    ("a changed fact is still exported", "export.py",
     '        if text is None or hashlib.sha256(text.encode("utf-8")).hexdigest() != m["sha256"]:',
     "        if text is None:", EXP),
    ("desk-export guesses without the registry", "export.py",
     '        raise RD.NotReady("the registry snapshot cannot be read") from e',
     '        registry = {"owner": [], "others": []}', EXP),
    ("draft-check accepts a revoked key", "draftcheck.py",
     '        if pos is None or not st.key_valid(env["key"], pos) or not st.key_valid(env["key"]):',
     "        if pos is None:", DCK),
    ("draft-check checks a text it was not asked about", "draftcheck.py",
     ' or leaf["sha256"] != CN.body_sha256(text):', ":", DCK),
    ("a body touching a hidden item proceeds", "draftcheck.py",
     '    return ("held" if names or hidden else "proceed"), detail',
     '    return ("held" if names else "proceed"), detail', DCK),
]


def copy_tree(tmp_path):
    shutil.copytree(FD, tmp_path / "frontdesk", ignore=shutil.ignore_patterns("__pycache__"))
    os.makedirs(tmp_path / "tests", exist_ok=True)


def run_copy(tmp_path, tests):
    shutil.copy(ROOT / "tests" / tests, tmp_path / "tests" / tests)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(PYTHONPATH=str(tmp_path / "frontdesk"), PYTHONDONTWRITEBYTECODE="1",
               PEOPLE_REGISTRY_CODE=str(ROOT / "openclaw" / "skills" / "people-registry"))
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--rootdir",
                           str(tmp_path), "-c", os.devnull, str(tmp_path / "tests" / tests)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=600)


@pytest.mark.parametrize("tests", [SND, CAN, REN, DAY, EXP, DCK])
def test_the_unbroken_copy_passes(tmp_path, tests):
    copy_tree(tmp_path)
    r = run_copy(tmp_path, tests)
    assert r.returncode == 0, r.stdout[-3000:]


@pytest.mark.parametrize("what, file, text, repl, tests", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_mutant_is_caught(tmp_path, what, file, text, repl, tests):
    copy_tree(tmp_path)
    path = tmp_path / "frontdesk" / file
    src = path.read_text(encoding="utf-8")
    assert src.count(text) == 1, f"the mutant's text is in {file} once: {text!r}"
    path.write_text(src.replace(text, repl), encoding="utf-8")
    r = run_copy(tmp_path, tests)
    assert r.returncode != 0, f"no test caught the mutant: {what}\n{r.stdout[-2000:]}"
