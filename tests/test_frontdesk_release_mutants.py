# SPDX-License-Identifier: AGPL-3.0-only
"""Every guard of the release path can fail: each mutant breaks one rule in a copy of frontdesk/, and the tests that
hold that rule must then fail (docs/CIRCLES.md §16.1 "Release", "Calendar", "Trips"; §16.3 "Hidden data",
"draft-check"). The senders, the canonical form, the templates, the day signer, desk-export and draft-check."""
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FD = ROOT / "frontdesk"
SND, CAN, REN, DAY, EXP, DCK, PRO = ("test_frontdesk_sender.py", "test_frontdesk_canonical.py",
                                     "test_frontdesk_render.py", "test_frontdesk_daysign.py", "test_frontdesk_export.py",
                                     "test_frontdesk_draftcheck.py", "test_frontdesk_proto.py")

# (what breaks, file, text, replacement, the test file that must fail)
MUTANTS = [
    ("stop.all is ignored", "sender.py", '    _need(not rel.stopped(), "stopped")', "    pass", SND),
    ("a key revoked since it signed passes", "sender.py",
     '_need(st.key_valid(env["key"], at) and st.key_valid(env["key"]), "key_not_valid")',
     '_need(st.key_valid(env["key"], at), "key_not_valid")', SND),
    ("a replayed decision passes", "sender.py",
     '        return (n is not None and n["c"] != c_hex) or (c is not None and c["c"] != c_hex) or ask in self.asks',
     "        return False", SND),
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
     '_need(cls == "proceed" or (cls == "held" and snd.get("second") is True and single), "held")',
     '_need(cls == "proceed" or (cls == "held" and single), "held")', SND),
    ("a held verdict goes in a batch", "sender.py",
     '_need(cls == "proceed" or (cls == "held" and snd.get("second") is True and single), "held")',
     '_need(cls == "proceed" or (cls == "held" and snd.get("second") is True), "held")', SND),
    ("a failed verdict is sent", "sender.py",
     '_need(cls == "proceed" or (cls == "held" and snd.get("second") is True and single), "held")',
     '_need(cls != "held" or (snd.get("second") is True and single), "held")', SND),
    ("an owner body outside canonical form passes", "sender.py",
     '_need(CN.canonical(text, (owner["lang"], asked["ask"]["lang"])) == text, "not_canonical")', "pass", SND),
    ("the per-ask budget is ignored", "sender.py", '_need(days <= int(b["days_ask"]), "over_budget")', "pass", SND),
    ("the month's budget is ignored", "sender.py",
     '_need(ledger.days_since(person, now - MONTH_MS) + days <= int(b["days_month"]) * share // 100, "over_budget")',
     "pass", SND),
    ("a flagged card goes in a batch", "sender.py",
     '_need(snd.get("flagged") is True and single, "flagged")', '_need(snd.get("flagged") is True, "flagged")', SND),
    ("a change leaf rides in a batch", "sender.py",
     '        _need(env["op"] == P.DECIDE_ONE, "change_in_batch")', "        pass", SND),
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
     "        blocked = any(i.trip_block and i.a < hi and i.b > lo for i in ivs)", "        blocked = False", DAY),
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
    # ---- review of #130: batches, owner bodies, devices, change leaves, contours, heads
    ("a batch's second answer is a replay", "sender.py", '(n is not None and n["c"] != c_hex)', "(n is not None)", SND),
    ("a nonce reused under another envelope passes", "sender.py",
     '        return (n is not None and n["c"] != c_hex) or (c is not None', "        return (c is not None", SND),
    ("a counter reused under another envelope passes", "sender.py",
     ' or (c is not None and c["c"] != c_hex) or ask in self.asks', " or ask in self.asks", SND),
    ("an owner body rides in a batch", "sender.py",
     '        _need(single, "not_alone")', "        pass", SND),
    ("one card's envelope holds a decision at 2/3", "sender.py",
     '        _need(dec["page"]["index"] == 0 and dec["sender"]["index"] == 1, "not_alone")', "        pass", SND),
    ("one card's decision follows a sibling decision", "sender.py",
     '        _need(ledger.envs.get(c_hex) in (None, ask_id), "not_alone")', "        pass", SND),
    ("a batch's decision counts as one card's", "sender.py",
     '    single = env["op"] == P.DECIDE_ONE', '    single = env["op"] in P.DECIDE_OPS', SND),
    ("a revoked device gets the answer", "sender.py",
     '    _need(a["creds"].get(asked.get("cred")) != "revoked", "device_revoked")', "    pass", SND),
    ("a change leaf from a batch takes effect", "sender.py",
     '        if rec.in_batch:\n            continue                     # a change leaf rides',
     "        if False:\n            continue                     # a change leaf rides", SND),
    ("a quote survives a contour merge", "sender.py",
     '    _need(rel.marks_hold(m["contours"], m["seq"]), "contour_changed")', "    pass", SND),
    ("a trip survives a contour merge (sender)", "sender.py",
     '            _need(rel.marks_hold(t["contours"], t["seq"]), "contour_changed")', "            pass", SND),
    ("a trip survives a contour merge (day signer)", "daysign.py",
     '            and rel.marks_hold(trip["contours"], trip["seq"])\n', "", DAY),
    ("desk-export keeps a quote after a contour merge", "export.py",
     '            if not rel.marks_hold(m["contours"], m["seq"]):\n                continue',
     "            if False:\n                continue", EXP),
    ("no head seen skips freshness", "sender.py", '    _need(h is not None, "no_head")',
     "    if h is None:\n        return None", SND),
    ("heads.min goes down", "sender.py", "rs.heads_min[c] = max(int(n), rs.heads_min.get(c, 0))",
     "rs.heads_min[c] = int(n)", SND),
    ("a trip line's days are clipped to the asked range", "sender.py",
     '                a, b = R._date(t["from"]), R._date(t["to"])',
     '                a = max(R._date(t["from"]), R.dates_of(p["range"])[0])\n'
     '                b = min(R._date(t["to"]), R.dates_of(p["range"])[-1])', SND),
    # ---- review of #130: today, the home zone and phase 3
    ("the manifest names the home zone", "daysign.py", '"to": out["last"].isoformat(), "trips"',
     '"to": out["last"].isoformat(), "tz": str(out["tz"]), "trips"', DAY),
    ("rows outlive the home-zone midnight", "daysign.py",
     '    not_after = min(now + NOT_AFTER_MS, midnight_after(now, out["tz"]))', "    not_after = now + NOT_AFTER_MS",
     DAY),
    ("the day signer's head is never published to days-head/", "daysign.py",
     '    for sub in ("days", "days-head"):', '    for sub in ("days",):', DAY),
    ("desk-export's head is not published to release-head/", "export.py",
     'RD.write_json(os.path.join(circles_dir, "release-head", "head.json")',
     'RD.write_json(os.path.join(circles_dir, "release", "head.json")', EXP),
    ("phase 3 ignores the auto switch", "sender.py",
     '        _need(sw is not None and sw["hash"] in switches, "auto_off")', "        pass", SND),
    ("phase 3 ignores the flag statement's auto", "sender.py",
     '    _need(fobj is not None and fobj.get("auto") is True, "auto_blocked")', "    pass", SND),
    ("the day signer says auto over model-labelled busy", "daysign.py",
     '        auto = not flag and not any(lo <= d <= hi for d in p["auto_block"])', "        auto = not flag", DAY),
    ("model-labelled busy blocks nothing", "daysign.py",
     "    auto_block = {d for d in days if any(b for b, _ in tab_model[d])}", "    auto_block = set()", DAY),
    ("a model-labelled pattern is not smoothed", "daysign.py", "    tab_model = smooth(table(",
     "    tab_model = (table(", DAY),
    ("an owner label counts like the model's", "daysign.py",
     '    return lab is None or lab.get("by") != "owner" or blocks_trip(e, labels, rel)',
     "    return lab is None or blocks_trip(e, labels, rel)", DAY),
    # ---- review of #130: the day signer's trips and seen versions
    ("a shared trip is withheld", "daysign.py", "        blocked = any(i.trip_block and", "        blocked = any(i.hidden and",
     DAY),
    ("a never_out event that moved unseen stops blocking", "daysign.py",
     "    trips = trips_for(rel, circles_dir, ivs_seen + ivs_now, tz)", "    trips = trips_for(rel, circles_dir, ivs_now, tz)",
     DAY),
    ("every seen version counts", "daysign.py", 'versions[max(versions)]', 'versions[min(versions)]', DAY),
    ("a not_mine calendar's old versions count", "daysign.py",
     ' or ch["classes"].get(v.get("cal")) == "not_mine"', "", DAY),
    ("a hidden run that began before today is missed", "daysign.py", "    full_block = blocking_days(tab, unseen)",
     "    full_block = blocking_days({d: tab[d] for d in days}, unseen)", DAY),
    ("withheld trips do not block", "daysign.py", "        block = (full_block & set(days)) | (withheld & set(days))",
     "        block = full_block & set(days)", DAY),
    ("an unclassified calendar does not flag", "daysign.py",
     '        flag = out["unclassified"] or any(lo <= d <= hi for d in p["block"])',
     '        flag = any(lo <= d <= hi for d in p["block"])', DAY),
    ("trip receivers are not checked", "daysign.py",
     '            and rel.receives(person, trip["receivers"], trip["seq"])\n', "", DAY),
    ("a stale calendar fetch is used", "daysign.py",
     '        if now is not None and not now - FETCH_MAX_AGE_MS <= int(meta["fetched_at"]) <= now + 600_000:',
     "        if False:", DAY),
    ("not_mine events count", "daysign.py", '    if cls == "not_mine" or e.get("status") == "cancelled":',
     '    if e.get("status") == "cancelled":', DAY),
    ("declined events count", "daysign.py", '    if resp == "declined":\n        return False',
     "    if False:\n        return False", DAY),
    ("travel shows below travel precision", "daysign.py",
     '    travel_ok = travel and R.rank("availability", precision) >= R.rank("availability", "free_busy_travel_day")',
     "    travel_ok = travel", DAY),
    ("times show without whereabouts (day signer)", "daysign.py",
     '    if seg_on and R.rank("whereabouts", pol["where"]) >= 1:', "    if seg_on:", DAY),
    # ---- review of #130: desk-export and draft-check
    ("desk-export runs without the graph", "export.py", '        raise RD.NotReady("the graph is not configured")',
     "        pass", EXP),
    ("desk-export lapses every fact when the graph is down", "export.py",
     '        raise RD.NotReady("the graph cannot be read") from e', "        others, owner, facts = set(), set(), {}",
     EXP),
    ("desk-export quotes a fact without quotable_ok", "export.py", 'not rel.contour_ok(c, kind == "fact")',
     "not rel.contour_ok(c)", EXP),
    ("desk-export ignores receivers", "export.py",
     '            if not rel.receives(person, m["receivers"], m["seq"]):\n                continue',
     "            if False:\n                continue", EXP),
    ("desk-export reads separate storage without the keyring", "export.py",
     "            if any(c in separate for c in m[\"contours\"]) and keyring is None:", "            if False:", EXP),
    ("desk-export trusts a statement's content without its hash", "export.py",
     "    if P.hx(raw) != h:\n        return None", "    if False:\n        return None", EXP),
    ("draft-check proceeds without its data", "draftcheck.py",
     '    if missing:\n        return "failed", {"reason": missing}', '    if False:\n        return "failed", {}', DCK),
    ("draft-check proceeds without the graph", "draftcheck.py",
     '    missing = None if driver is not None else "no_graph"', "    missing = None", DCK),
    ("draft-check proceeds without the vault", "draftcheck.py", '        missing = missing or "no_vault"',
     "        pass", DCK),
    ("draft-check proceeds when the graph is down", "draftcheck.py",
     '        facts, missing = [], missing or "no_graph"', "        facts = []", DCK),
    ("an unsorted item lets a body proceed", "draftcheck.py",
     "        bad = lab is None or not cs or lab.get(\"mentions_others\")",
     "        bad = bool(lab and lab.get(\"mentions_others\"))", DCK),
    ("draft-check proceeds without the registry", "draftcheck.py",
     '    if check is None:\n        return "failed", {"reason": "no_registry"}',
     "    if check is None:\n        check = PE.PersonCheck({})", DCK),
    ("draft-check checks a text that is not canonical", "draftcheck.py",
     '        if CN.canonical(text, langs) != text:\n            return "failed", {"reason": "not_canonical"}',
     "        if False:\n            pass", DCK),
    ("draft-check accepts another op", "draftcheck.py", '        if env["op"] != "draft.check" or len(leaves) != 1:',
     "        if len(leaves) != 1:", DCK),
    # ---- review of #130: canonical form
    ("look-alike dots slip past the URL check", "canonical.py", "    folded, idx = _url_folded(s)",
     "    folded, idx = s, list(range(len(s)))", CAN),
    ("mailto: and javascript: pass", "canonical.py", "(?:mailto|javascript|vbscript):", "(?:vbscript):", CAN),
    ("a precomposed letter's own marks are not counted", "canonical.py",
     '            marks = list(unicodedata.normalize("NFD", ch)[1:])', "            marks = []", CAN),
    ("a mark repeated apart passes", "canonical.py", "            if ch in marks or",
     "            if marks and marks[-1] == ch or", CAN),
    ("control characters pass", "canonical.py", '    if gc == "Cc":', "    if False:", CAN),
    ("bidi controls pass", "canonical.py", '    if _is("bidi_control", cp):', "    if False:", CAN),
    ("private use passes", "canonical.py", '    if gc == "Co":', "    if False:", CAN),
    ("default-ignorables pass", "canonical.py", '    if _is("default_ignorable", cp):', "    if False:", CAN),
    ("a lone regional indicator passes", "canonical.py", '    if _is("regional_indicator", cp):', "    if False:", CAN),
    ("any script passes", "canonical.py", "    if sx & allowed:\n        return", "    if True:\n        return", CAN),
    ("Common letters pass", "canonical.py", 'and not gc.startswith("L"):', ":", CAN),
    ("mixed digits pass", "canonical.py", "            elif z != zero:", "            elif False:", CAN),
    ("too long passes", "canonical.py", "    if len(s) > MAX_CHARS:", "    if False:", CAN),
    ("lone surrogates pass", "canonical.py", "        if 0xD800 <= cp <= 0xDFFF:", "        if False:", CAN),
    ("no NFC", "canonical.py", '_collapse(unicodedata.normalize("NFC", text))', "_collapse(text)", CAN),
    # ---- review of #130: render
    ("a missing day row renders", "render.py", '        raise RenderError("a day row is missing")',
     '        return {"k": "day", "state": "free", "segs": {"morning": "free", "afternoon": "free", '
     '"evening": "free"}, "precision": "segments"}', REN),
    ("a coarser day row renders", "render.py", '            raise RenderError("a day row is coarser than the part")',
     "            pass", REN),
    ("more than three quotes render", "render.py",
     "    if not 1 <= len(ids) <= MAX_QUOTES or len(set(ids)) != len(ids):", "    if not ids:", REN),
    ("a coarser trip row renders", "render.py", '            raise RenderError("a trip row is coarser than the part")',
     "            pass", REN),
    ("a city shows at country precision", "render.py",
     '        if where == "city" and isinstance(r.get("city"), str) and r["city"]:',
     '        if isinstance(r.get("city"), str) and r["city"]:', REN),
    ("an override's placeholders are not checked", "render.py",
     "        if not isinstance(tpl, str) or any(m not in vals for m in _PH.findall(tpl)):",
     "        if not isinstance(tpl, str):", REN),
    ("another person's quote renders", "render.py", 'r.get("k") != "quote" or r.get("person") != person',
     'r.get("k") != "quote"', REN),
    ("a suggestion looks outside the slot's week", "render.py",
     "        raise RenderError(\"a suggestion looks in the slot's week\")", "        pass", REN),
    ("suggested times show without whereabouts", "render.py",
     'times_ok = p == "segments" and rank("whereabouts", part.get("where", "none")) >= 1 and asker_tz',
     'times_ok = p == "segments" and asker_tz', REN),
    # ---- review of #130: sender guards no test held
    ("a forged component signature passes", "sender.py",
     '    _need(P.component_verify(pub, by, kind, o["obj"], o["sig"]), "bad_component_signature")', "    pass", SND),
    ("a row by another signer passes", "sender.py", '    _need(signer is None or by == signer, "wrong_signer")',
     "    pass", SND),
    ("another op decides", "sender.py", '    _need(env["op"] in P.DECIDE_OPS, "wrong_op")', "    pass", SND),
    ("an unknown head decides", "sender.py", '        _need(env["heads"][c] in st.positions[c], "unknown_head")',
     "        pass", SND),
    ("a leaf with a bad path passes", "sender.py",
     '        _need(P.verify_leaf(env, it["leaf"], it["index"], it["path"], sig, pub), "bad_signature")',
     "        pass", SND),
    ("a page leaf of another sender leaf passes", "sender.py",
     '    _need(snd.get("page_leaf") == P.leaf_hash(page).hex(), "page_leaf_mismatch")', "    pass", SND),
    ("page and sender leaves may differ", "sender.py", '        _need(page[k] == snd.get(k), "page_leaf_mismatch")',
     "        pass", SND),
    ("a decision for another ask sends", "sender.py",
     '    _need(snd.get("ask") == ask_id and snd["ask_sha256"] == ask_hash, "wrong_ask")', "    pass", SND),
    ("a manifest of another person passes", "sender.py",
     '    _need(manifest.get("k") == "manifest" and manifest.get("person") == person, "wrong_manifest")', "    pass",
     SND),
    ("a row outside the manifest passes", "sender.py",
     '_need(manifest["from"] <= d.isoformat() <= manifest["to"], "outside_manifest")', "pass", SND),
    ("a row of another person passes", "sender.py",
     '_need(ROW_SIGNER.get(k) == s["by"] and obj.get("person") == person, "wrong_row")', "pass", SND),
    ("a fact whose text changed passes", "sender.py",
     '_need(P.hx(text.encode("utf-8")) == m["sha256"] == obj.get("sha256"), "quote_hash")', "pass", SND),
    ("a quote goes without a quote intent", "sender.py",
     '    _need(R.rank("status", "quotable") <= max(R.rank(i, policy["intents"].get(i, "none")) for i in '
     'R.QUOTE_INTENTS),\n          "policy_intent")', "    pass", SND),
    ("a flag statement over a shorter range passes", "sender.py",
     '        _need(isinstance(obj.get("from"), str) and isinstance(obj.get("to"), str)\n'
     '              and obj["from"] <= days[0] and days[-1] <= obj["to"], "flagged")', "        pass", SND),
    ("a stale flag statement passes", "sender.py", "        _fresh(obj, rel, head_days, now, chains)\n        return obj",
     "        return obj", SND),
    ("an owner sentence needs no verdict", "sender.py",
     '        _check_verdict(item.get("verdict"), snd, extra, rel, single)\n', "", SND),
    ("an owner body needs no verdict", "sender.py",
     '        _check_verdict(item.get("verdict"), snd, text, rel, single)\n        return _ok(base, text, 0, now)',
     "        return _ok(base, text, 0, now)", SND),
    ("a part at precision none is sent", "sender.py", '        _need(R.rank(intent, precision) > 0, "policy_intent")',
     "        pass", SND),
    ("a past range is answered", "sender.py", '            _need(rng is not None, "past")', "            pass", SND),
    ("a body goes without the owner's name", "sender.py",
     '    _need(owner.get("name") and owner.get("lang"), "no_owner_name")\n    kind = snd["kind"]',
     '    kind = snd["kind"]', SND),
    ("phase 3 sends to a revoked asker", "sender.py",
     '    _need(a is not None and not a["revoked"] and not a["suspended"] and a["channel"] == state.channel,\n'
     '          "asker_revoked")', "    pass", SND),
    ("phase 3 takes a parse of another ask", "sender.py",
     '    _need(parse.get("k") == "parse" and parse.get("ask_sha256") == ask_hash, "wrong_parse")\n    p = check_parse',
     "    p = check_parse", SND),
    ("phase 3 sends a body outside canonical form", "sender.py",
     "    _canonical(body, lang, owner, asked)\n    days = _within_budget", "    days = _within_budget", SND),
    ("phase 3 ignores the budgets", "sender.py",
     "    days = _within_budget(released_days(parts, rows, person), person, rel, ledger, now)\n    out = _ok(",
     "    days = released_days(parts, rows, person)\n    out = _ok(", SND),
    # review #130, round 2
    ("the senders' clamp runs a day past the horizon", "sender.py",
     "today + dt.timedelta(days=R.HORIZON_DAYS - 1)", "today + dt.timedelta(days=R.HORIZON_DAYS)", DAY),
    ("the day signer's horizon runs a day long", "daysign.py",
     "    last = today + dt.timedelta(days=HORIZON_DAYS - 1)", "    last = today + dt.timedelta(days=HORIZON_DAYS)",
     DAY),
    ("a substitute parse of another ask counts", "sender.py",
     '    _need(body.get("ask_sha256") == ask_hash and body.get("ask") == item["ask"], "wrong_parse")', "    pass",
     SND),
    ("a stale manifest passes", "sender.py", "    _fresh(manifest, rel, head_days, now, chains)\n", "", SND),
    ("a stale row passes", "sender.py",
     '        _fresh(obj, rel, head_days if s["by"] == "day-signer" else head_rel, now, chains)', "        pass", SND),
    ("a template body outside canonical form passes", "sender.py",
     "    _canonical(body, lang, owner, asked)\n    for p in parts:", "    for p in parts:", SND),
    ("a day row finer than the policy passes", "sender.py",
     '            _need(R.rank("availability", obj.get("precision", "segments")) <= R.rank("availability", avail),\n'
     '                  "row_precision")', "            pass", SND),
    ("clock times without whereabouts pass", "sender.py",
     '                _need(R.rank("whereabouts", policy["where"]) >= 1, "row_precision")', "                pass", SND),
    ("a trip row finer than the policy passes", "sender.py",
     '            _need(R.rank("whereabouts", obj.get("precision", "city")) <= R.rank("whereabouts", policy["where"])\n'
     '                  and R.rank("whereabouts", policy["where"]) >= 1, "row_precision")', "            pass", SND),
    ("a trip of a contour the policy lacks passes", "sender.py",
     '            _need(t["contours"] and all(c in policy["contours"] for c in t["contours"]), "policy_contour")',
     "            pass", SND),
    ("a key added after the signed head passes", "sender.py",
     '_need(st.key_valid(env["key"], at) and st.key_valid(env["key"]), "key_not_valid")',
     '_need(st.key_valid(env["key"]), "key_not_valid")', SND),
    ("an owner text the page does not name passes", "sender.py",
     '        _need(CN.body_sha256(text) == snd["body_sha256"] == snd.get("preview_sha256"), "body_hash_mismatch")',
     "        pass", SND),
    ("a verdict the owner did not see passes", "sender.py",
     '    _need(snd.get("check") == P.dhash(obj), "verdict_mismatch")', "    pass", SND),
    ("one card's op signs with the change label", "proto.py",
     "DECIDE_OPS = frozenset({DECIDE_BATCH, DECIDE_ONE})", "DECIDE_OPS = frozenset({DECIDE_BATCH})",
     PRO),
    ("a seen version forgets its labels", "daysign.py",
     "        by_label = rel is not None and hidden_by_label(ref, labels, rel)", "        by_label = False", DAY),
    # review #130, lows
    ("a Remember for another person or ask passes", "sender.py",
     '        _need(single and len(widens) == 1 and snd.get("widen") == widens[0]["leaf"]       # person and its ask\n'
     '              and widens[0]["person"] == person and widens[0]["from_ask"] == ask_id, "wrong_widen")',
     "        pass", SND),
    ("a one-card widen naming no ask applies", "sender.py",
     "                    if not b.get(\"from_ask\"):\n                        continue\n", "", SND),
    ("an asker change in a batch folds", "sender.py",
     "        b, op = rec.body, rec.op\n        if rec.in_batch:\n            continue\n        try:\n"
     "            if op in (\"asker.invite\"", "        b, op = rec.body, rec.op\n        try:\n"
     "            if op in (\"asker.invite\"", SND),
    ("an approver key added in a batch counts", "chains.py",
     '            if chain == "approvers" and not rec.in_batch:', '            if chain == "approvers":', SND),
    ("a heads.accept in a batch counts", "chains.py",
     "        if rec.in_batch:\n            continue                                  # signed in a batch of decisions: "
     "no reader applies it\n", "", SND),
    ("a calendar class in a batch counts", "daysign.py",
     "        if rec.in_batch:\n            continue                                  # signed in a batch of decisions: "
     "no reader applies it (§2)\n", "", DAY),
    ("registered schemes pass", "canonical.py", '    return frozenset(_scheme_data()["schemes"])',
     "    return frozenset()", CAN),
    ("a scheme before a space is a link", "canonical.py", ':(\\S*))")', ':(.*))")', CAN),
    ("only a scheme's first character after its colon counts", "canonical.py", ':(\\S*))")', ':(\\S?))")', CAN),
    ("closing punctuation makes a link", "canonical.py", "    ssp = rest.rstrip(_CLOSERS)", "    ssp = rest", CAN),
    ("an empty scheme part is a link", "canonical.py", "    return bool(ssp) and (name in _opens() or",
     "    return (name in _opens() or", CAN),
    ("a scheme apps open needs a link's marks", "canonical.py", "(name in _opens() or (name in names and",
     "((name in names and", CAN),
    ("the data file's opens are not read", "canonical.py", '    return frozenset(_scheme_data()["opens"])',
     "    return frozenset()", CAN),
    ("a registered scheme with a link's marks passes", "canonical.py",
     "(name in names and _LINK_MARK.search(ssp) is not None))", "False)", CAN),
    ("any registered scheme before a word is a link", "canonical.py",
     "(name in names and _LINK_MARK.search(ssp) is not None))", "name in names)", CAN),
    ("the polite no outside canonical form passes", "sender.py",
     "        _canonical(body, lang, owner, asked)\n        _need(CN.body_sha256(body) == snd[\"body_sha256\"] and",
     "        _need(CN.body_sha256(body) == snd[\"body_sha256\"] and", SND),
    ("a trip row at country precision names its city", "sender.py",
     '            _need(obj.get("city") is None or obj.get("precision") == "city", "row_precision")', "            pass",
     SND),
    ("a manifest with no from passes", "sender.py", '    _need(isinstance(manifest.get("from"), str), "wrong_manifest")\n',
     "", SND),
    ("a card may carry two widenings", "sender.py", "_need(single and len(widens) == 1 and", "_need(single and", SND),
]


def copy_tree(dest: Path):
    shutil.copytree(FD, dest / "frontdesk", ignore=shutil.ignore_patterns("__pycache__"))
    os.makedirs(dest / "tests", exist_ok=True)


def run_copy(dest: Path, tests: str):
    shutil.copy(ROOT / "tests" / tests, dest / "tests" / tests)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(PYTHONPATH=str(dest / "frontdesk"), PYTHONDONTWRITEBYTECODE="1",
               PEOPLE_REGISTRY_CODE=str(ROOT / "openclaw" / "skills" / "people-registry"))
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--rootdir",
                           str(dest), "-c", os.devnull, str(dest / "tests" / tests)], cwd=dest, env=env,
                          capture_output=True, text=True, timeout=900)


def mutate_and_run(base: Path, i: int, mutant) -> tuple[str, int, str]:
    """('count', n, '') when the text is not in the file exactly once; else ('ran', returncode, output tail)."""
    what, file, text, repl, tests = mutant
    dest = base / f"m{i}"
    copy_tree(dest)
    path = dest / "frontdesk" / file
    src = path.read_text(encoding="utf-8")
    if src.count(text) != 1:
        return "count", src.count(text), ""
    path.write_text(src.replace(text, repl), encoding="utf-8")
    r = run_copy(dest, tests)
    shutil.rmtree(dest, ignore_errors=True)
    return "ran", r.returncode, r.stdout[-2000:]


@pytest.fixture(scope="module")
def outcomes(tmp_path_factory):
    """Every mutant at once, in parallel: each is its own copy and its own pytest process."""
    base = tmp_path_factory.mktemp("mutants")
    workers = max(2, min(8, (os.cpu_count() or 2)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {m[0]: ex.submit(mutate_and_run, base, i, m) for i, m in enumerate(MUTANTS)}
        return {what: f.result() for what, f in futs.items()}


def test_names_are_unique():
    assert len({m[0] for m in MUTANTS}) == len(MUTANTS)


@pytest.mark.parametrize("tests", [SND, CAN, REN, DAY, EXP, DCK, PRO])
def test_the_unbroken_copy_passes(tmp_path, tests):
    copy_tree(tmp_path)
    r = run_copy(tmp_path, tests)
    assert r.returncode == 0, r.stdout[-3000:]


@pytest.mark.parametrize("what", [m[0] for m in MUTANTS])
def test_mutant_is_caught(outcomes, what):
    kind, code, out = outcomes[what]
    file = next(m[1] for m in MUTANTS if m[0] == what)
    assert kind == "ran", f"the mutant's text is in {file} {code} times, not once: {what}"
    assert code != 0, f"no test caught the mutant: {what}\n{out}"
