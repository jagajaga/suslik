# SPDX-License-Identifier: AGPL-3.0-only
"""Every guard of desk-core, desk-llm-proxy, the peer hooks and the genesis can fail: each mutant breaks one rule in a
copy of frontdesk/, and the tests that hold that rule must then fail. A control run shows the unbroken copy passes."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FD = ROOT / "frontdesk"
CORE, PEERS, GEN, LLM = ("test_frontdesk_core.py", "test_frontdesk_core_peers.py", "test_frontdesk_genesis.py",
                         "test_frontdesk_llm.py")
REVIEW = "test_frontdesk_core_review.py"           # imports the core and peers tests' helpers: copied with the kits
KITS = ("frontdesk_core_kit.py", "frontdesk_kit.py", CORE, PEERS)
# the genesis tests that need the whole checkout (suslik-connect, setup_boot) are not run on the copy,
# and those that read the docs or the backup descriptions beside frontdesk/
SELECT = {GEN: "not connector and not setup_origin", CORE: "not words_the_apps_read",
          PEERS: "not backup_plan"}

# (what breaks, file, text, replacement, the test file that must fail, -k filter or None)
MUTANTS = [
    # the peer hooks (phase 4)
    ("any obj passes for peer.revocation", "core_ops.py", "    want = OPS[op][1](b)\n",
     '    if op == "peer.revocation":\n        return True\n    want = OPS[op][1](b)\n', PEERS, "revocation"),
    ("an approval-only op is appended", "core_desk.py",
     'if any(it["leaf"]["op"] in OPS.NEVER_APPENDED for it in checked["changes"]):', "if False:", PEERS, "revocation"),
    ("a revoked peer stays bound", "core_desk.py",
     '            elif rec.op == "asker.revoke" and bound and rec.leaf.get("obj") == bound[0]:',
     "            elif False:", PEERS, "unknown_or_revoked"),
    ("the co-signature is not verified", "llmproxy.py",
     'Ed25519PublicKey.from_public_bytes(raw).verify(cosig, cosig_input(f, sig["group"], [ours]))',
     "Ed25519PublicKey.from_public_bytes(raw)", PEERS, "proxy"),
    ("any root key passes for the pinned root", "llmproxy.py", "P.hx(raw) != root or ", "", PEERS, "proxy"),
    ("a peer's answer goes to desk-gate", "core_decide.py", "cur = None if group else put_outbound(",
     "cur = put_outbound(", PEERS,
     "not_desk_gate"),
    ("an unverified peer gets drafts", "core_desk.py",
     'held = held or (None if self.peer_verified(o.get("peer", "")) else "unverified")', "held = held", PEERS,
     "until_verified"),
    ("a template goes to a peer", "core_decide.py", '    if group and (kind != "owner" or batch):', "    if False:",
     PEERS, "owners_words"),
    ("a link recipient passes on a group ask", "core_decide.py", '{"channel": "group" if group else "link",',
     '{"channel": sl["to"].get("channel"),', PEERS, "owners_words"),
    # automatic answers (phase 3): the item sender.check_auto reads
    ("an automatic answer names no switch", "core_sched.py", '"switches": switches,', '"switches": [],', CORE,
     "automatic"),
    ("an automatic answer carries no rows", "core_sched.py", '"rows": list(mat["rows"].values()),', '"rows": [],',
     CORE, "automatic"),
    ("desk-core's own released-log keys go out", "core_decide.py", 'rows_obj = item.pop("_rows_obj")',
     'rows_obj = item["_rows_obj"]', CORE, "bits_out"),
    ("an automatic answer ignores the day signer's hold", "core_sched.py",
     'if card["flag"]["obj"].get("auto") is not True:', "if False:", CORE, "day_signer_holds"),
    # a signer runs between draft, approval and delivery
    ("a card approved before its flag arrived is queued", "core_decide.py",
     '(eff.get("flag") is None or flag_content(desk.fresh_flag(eff)) != flag_content(eff["flag"])):',
     "False:", CORE, "waits_for_its_flag"),
    ("a flag arriving leaves the open card as it was", "core_desk.py",
     "            if self.fresh_flag(lc[0], store) is not None:", "            if False:", CORE, "waits_for_its_flag"),
    ("the item carries the card's flag, not the store's", "core_decide.py",
     '"flag": mat["flag"] if mat else desk.fresh_flag(card), "parse"', '"flag": card.get("flag"), "parse"', CORE,
     "changes_nothing_between"),
    ("a re-issue sends the superseded slices again", "core_decide.py",
     '        return {**item, "rows": list(mat["rows"].values()), "manifest": mat["manifest"], "flag": mat["flag"],\n'
     '                "quotes": mat["quotes"]}', "        return dict(item)", CORE, "reissues"),
    ("a re-issue ignores what the owner signed", "core_decide.py",
     '        if body_sha256(text) != sl["body_sha256"] or body_sha256(prev) != sl["preview_sha256"]:\n'
     '            return None', "        pass", CORE, "body_would_differ"),
    ("re-issues never stop", "core_decide.py", "code in FRESHNESS and n < MAX_REISSUES and", "code in FRESHNESS and",
     CORE, "reissues"),
    # the review's findings (tests/test_frontdesk_core_review.py)
    ("the same range is answered twice in a week", "core_desk.py", "        return bool(key and self.db.one(",
     "        return bool(False and self.db.one(", REVIEW, "same_range"),
    ("released days per ask are unbounded", "core_desk.py",
     '        if len(days) > b["days_ask"]:\n            return True', "        pass", REVIEW, "days_per_ask"),
    ("released days per month are unbounded", "core_desk.py",
     'if len(set(self.ledger_days(person, now - 30 * DAY_MS)) | days) > b["days_month"]:', "if False:", REVIEW,
     "days_per_ask"),
    ("quotes per week are unbounded", "core_desk.py", 'if sent + len(quotes) > b["quotes_week"]:', "if False:",
     REVIEW, "quotes_per_week"),
    ("a hold since the draft lets the owner's send go", "core_decide.py",
     "fresh = desk.draft(r, o, held=desk.held_now(r))", "fresh = desk.draft(r, o)", REVIEW, "owners_send"),
    ("a hold since the digest lets the automatic answer go", "core_sched.py",
     "why = desk.held_now(r) or _auto_blocker(card, v, circle)", "why = _auto_blocker(card, v, circle)", REVIEW,
     "stops_the_automatic"),
    ("an automatic answer is not in the ledger", "core_sched.py", "json.dumps(values), release_at)",
     "json.dumps(values), release_at) if False else None", REVIEW, "released_ledger"),
    ("an owner decision in a digest leaves before its automatic answers", "core_decide.py",
     "    if held_to is not None and not group:", "    if False:", REVIEW, "release_moment"),
    ("an old approval-only op passes", "core_routes.py",
     '            if not now - DECISION_VALID_MS <= env["ts"] <= now + 5 * 60_000:', "            if False:", REVIEW,
     "spent_once"),
    ("an approval-only op is spent twice", "core_routes.py",
     "            self._desk._replay_check(env, env[\"ts\"] + DECISION_VALID_MS)", "            pass", REVIEW,
     "spent_once"),
    ("desk-core trusts federation's co-signature", "core_desk.py",
     "            LP.check_peer_proof(self.state(),", "            (lambda *a: None)(self.state(),", REVIEW,
     "cosignature_itself"),
    ("an answer item sits in circles.db", "core_decide.py",
     'json.dumps({"type": item["type"], "ask": item["ask"], "open": True}), desk.clock())',
     "json.dumps(item), desk.clock())", REVIEW, "never_sit"),
    ("answer items are kept for ever", "core_sched.py", "    D.prune_outbound(desk, now)\n", "", REVIEW,
     "never_sit"),
    ("desk-gate's poll acknowledges nothing", "core_routes.py", "        D.ack_outbound(desk, cursor)\n", "", REVIEW,
     "acknowledged"),
    ("an acknowledged answer goes before its re-issue window", "core_decide.py", "        if r[\"cursor\"] in keep:",
     "        if False:", REVIEW, "acknowledged"),
    ("an acknowledged answer stays after its re-issue window", "core_sched.py", "    D.drop_acked(desk, now)\n", "",
     REVIEW, "acknowledged"),
    ("the daily summary is kept in clear", "core_sched.py",
     '    prev["sealed"].append(P.seal(desk.state().audit_pub, "digest", P.dcbor(part)))',
     '    prev["sealed"].append(P.b64u(P.dcbor(part)))', REVIEW, "phase_3_day"),
    ("a sent ask's question stays", "core_sched.py", "    drop_sent(desk, now)\n", "", REVIEW, "question_has_gone"),
    ("a decision past 24 hours at its slot is queued", "core_decide.py",
     '    if not group and slot > env["ts"] + DECISION_VALID_MS:', "    if False:", REVIEW, "24_hours"),
    ("a held ask goes to the parser", "core_desk.py", "        if not held:                     # an ask over budget",
     "        if True:                     # an ask over budget", CORE, "over_budget or lifted"),
    ("a burst counts the asks not yet processed", "core_desk.py", "state NOT IN ('preview', 'new')",
     "state != 'preview'", CORE, "together"),
    ("a lifted hold leaves the ask unparsed", "core_decide.py", "        desk.ensure_parsed(a)\n", "", CORE, "lifted"),
    ("a held ask without parts reads owner_only", "core_desk.py",
     '        if held in ("hold", "over_budget"):\n            return held', "", CORE, "over_budget or lifted"),
    ("the audit seals the card's draft, not what is sent", "core_decide.py",
     "        sent_text = text                 # as adjusted", '        sent_text = card["body"]["text"]  # as adjusted',
     REVIEW, "ledger_records"),
    ("a person's summary counts no trips", "core_routes.py", '"released_trips": len(trips),', '"released_trips": 0,',
     CORE, "summary_counts"),
    ("a refusal with no copy left is lost as unknown", "core_decide.py",
     '    if item is None:\n        _back_to_owner(desk, r)\n        return {"ok": True, "state": "changed"}',
     '    if item is None and prev is None:\n        return {"ok": True, "state": "unknown"}\n'
     '    if item is None:\n        _back_to_owner(desk, r)\n        return {"ok": True, "state": "changed"}',
     REVIEW, "copy_has_gone"),
    ("the question goes before the ask's ttl", "core_sched.py", "expires_at <= ? AND expires_at > ?\",\n                       now,",
     "expires_at <= ? AND expires_at > ?\",\n                       now + 7 * DAY_MS,", REVIEW, "copy_has_gone"),
    ("revoking leaves an answered ask's question", "core_routes.py", "state IN ('open', 'new', 'decided')",
     "state IN ('open', 'new')", REVIEW, "revoking"),
    ("the open directory drifts from the backup exclude", "proto.py", 'OPEN_DIR = "desk-open"',
     'OPEN_DIR = "core-open"', REVIEW, "backup_exclude"),
    ("desk-core writes beside the excluded directory", "core_desk.py", "os.path.join(circles_dir, P.OPEN_DIR)",
     'os.path.join(circles_dir, "core-open")', REVIEW, "phase_3_day or backup_exclude"),
    ("a late refusal reopens an ask with no question", "core_decide.py", '"open" if alive else "closed"', '"open"',
     REVIEW, "question_has_gone"),
    ("desk-gate's sent keeps the question", "core_decide.py", "    desk.drop_open(ask_id)\n    return {\"ok\": True, \"state\": \"sent\"}",
     '    return {"ok": True, "state": "sent"}', REVIEW, "went"),
    # §12 option B: who asked, in the proxy's signed parse, and desk-core's check of it
    ("the parse names no asker", "llmproxy.py", '"asker": who["asker"], "cred_sha256"', '"asker": None, "cred_sha256"',
     LLM, "who_asked"),
    ("the parse names no credential", "llmproxy.py", '"cred_sha256": who["cred_sha256"],\n',
     '"cred_sha256": None,\n', LLM, "who_asked"),
    ("the parse's language is not the ask's", "llmproxy.py", '"ask_lang": ask["lang"], "ask_tz"',
     '"ask_lang": "en", "ask_tz"', LLM, "who_asked"),
    ("the parse's zone is not the ask's", "llmproxy.py", '"ask_tz": ask["tz"], "parse"', '"ask_tz": "UTC", "parse"',
     LLM, "who_asked"),
    ("desk-core takes a parse about another asker", "core_desk.py",
     'if obj.get("asker") != who["asker"] or obj.get("cred_sha256")', 'if obj.get("cred_sha256")', LLM,
     "someone_or"),
    ("desk-core takes a parse of another credential", "core_desk.py",
     ' or obj.get("cred_sha256") != who["cred_sha256"]:', ":", LLM, "someone_or"),
    ("desk-core takes a parse in another language", "core_desk.py",
     'if obj.get("ask_lang") != ask["lang"] or obj.get("ask_tz")', 'if obj.get("ask_tz")', LLM, "someone_or"),
    ("desk-core takes a parse in another zone", "core_desk.py", ' or obj.get("ask_tz") != ask["tz"]:', ":", LLM,
     "someone_or"),
    # the decision's own guards, each held by a test of its own (the review's survivors)
    ("the page's recipient is not bound", "core_decide.py", 'or pl.get("to") != sl["to"] or ', "or ", REVIEW,
     "page_leaf_binds"),
    ("the page's approvers head is not bound", "core_decide.py",
     ' or pl.get("heads_approvers") != env["heads"]["approvers"]:', ":", REVIEW, "page_leaf_binds"),
    ("an ask past its life is decided", "core_decide.py",
     '    if r["expires_at"] <= desk.clock():\n        return res("refused", "expired")', "    pass", REVIEW,
     "past_its_life"),
    ("a blocking card goes in a batch", "core_decide.py", "    if batch and blocking:", "    if False:", REVIEW,
     "never_goes_in_a_batch"),
    ("a blocking card goes unflagged", "core_decide.py", '    if blocking and sl.get("flagged") is not True:',
     "    if False:", REVIEW, "goes_only_flagged"),
    ("an owner body other than the hashed one", "core_decide.py",
     '        if kind == "owner" and body_sha256(body["text"]) != sl["body_sha256"]:', "        if False:", REVIEW,
     "owner_body_is_the_one"),
    ("a failed check sends when confirmed", "core_decide.py",
     'if cls == "failed" or (cls == "held" and sl.get("second") is not True):',
     'if cls == "held" and sl.get("second") is not True:', REVIEW, "failed_check"),
    ("no step-8 redraft before a template send", "core_decide.py",
     '    if o is not None and kind == "template" and not pending:', "    if False:", REVIEW,
     "hold_raised_after_the_draft"),
    ("a template decision's preview is not checked", "core_decide.py",
     'if body_sha256(text) != sl["body_sha256"] or body_sha256(prev) != sl["preview_sha256"]:\n'
     '            return res("refused", "bad_body")',
     'if body_sha256(text) != sl["body_sha256"]:\n            return res("refused", "bad_body")', REVIEW,
     "binds_the_owners_preview"),
    ("an owner-only ask goes to the parser", "core_desk.py",
     'if r is None or o is None or r["owner_only"] or o.get("parse")', 'if r is None or o is None or o.get("parse")',
     REVIEW, "owner_only_ask_is_never_parsed"),
    ("revoking leaves the asker's asks open", "core_routes.py",
     '            desk.db.x("UPDATE asks SET state=\'closed\' WHERE id=?", x["id"])\n            desk.db.x("UPDATE decisions',
     '            desk.db.x("UPDATE decisions', REVIEW, "revoking_the_asker_closes"),
    # a re-invite brings back no device the revoke cut off
    ("a revoke of the asker leaves its devices", "core_fold.py",
     '            for c in a.creds:\n                a.creds[c] = "revoked"', "            pass", REVIEW, "reinvite"),
    ("a device registered while revoked comes back", "core_fold.py",
     'a.creds[cred] = "revoked" if a.revoked else a.creds.get(cred, "pending")',
     'a.creds.setdefault(cred, "pending")', REVIEW, "reinvite"),
    ("a re-invite forgets the revoked devices", "core_fold.py", "            a.creds, a.nonces = old.creds, old.nonces",
     "            a.nonces = old.nonces", REVIEW, "reinvite"),
    # a chain's head hashes the committed record: no time or counter in what a reader without the opening sees
    ("a head over the whole record", "chains.py",
     'rec = Record(chain, i, record_hash(r), r["prev"]', 'rec = Record(chain, i, P.hx(raw), r["prev"]', REVIEW,
     "without_when or differ_in_c"),
    ("an envelope's second record follows the raw head", "chains.py", "        heads[chain] = record_hash(rec)",
     "        heads[chain] = P.hx(raw)", REVIEW, "differ_in_c"),
    ("the committed record carries the time", "chains.py", '"key": env["key"], "op": env["op"]',
     '"key": env["key"], "ts": env["ts"], "op": env["op"]', REVIEW, "without_when or differ_in_c"),
    ("the committed record carries the counter", "chains.py", '"key": env["key"], "op": env["op"]',
     '"key": env["key"], "ctr": env["ctr"], "op": env["op"]', REVIEW, "without_when or differ_in_c"),
    ("C is not the envelope's commitment", "chains.py", '"C": P.commitment(env).hex()',
     '"C": P.hx(P.dcbor(env["heads"]))', REVIEW, "without_when or differ_in_c"),
    # counted words: every CLDR form of their language and no other, no bare key, the map's own language; the rules
    ("a ru counted word without its few", "core_words.json", '  "summary.line#few": "Сегодня автоматически ушло {n} ответа",\n',
     "", CORE, "plural_form"),
    ("a bare counted key", "core_words.json", '  "sendReady#one": "Send {n} ready",',
     '  "sendReady": "Send {n} ready",\n  "sendReady#one": "Send {n} ready",', CORE, "plural_form"),
    ("an en counted word with a form en lacks", "core_words.json",
     '  "summary.line#one": "{n} answer went automatically today",',
     '  "summary.line#few": "{n} answers went automatically today",\n'
     '  "summary.line#one": "{n} answer went automatically today",', CORE, "plural_form"),
    ("the ru words say they are en", "core_words.json", '  "lang": "ru",', '  "lang": "en",', CORE, "plural_form"),
    ("an app word with a bare count", "vectors/words.json",
     '"risk.told_changed#one": "{n} day changed since {person} was last told",',
     '"risk.told_changed": "{n} day changed since {person} was last told",\n'
     '   "risk.told_changed#one": "{n} day changed since {person} was last told",', CORE, "plural_form"),
    ("an app word without its ru many", "vectors/words.json",
     '   "risk.blocking_run#many": "{n} занятых дней подряд из того, что не выходит наружу, {from}–{to}",\n', "", CORE,
     "plural_form"),
    ("the app's ru words say they are en", "vectors/words.json", '"lang": "ru"', '"lang": "en"', CORE, "plural_form"),
    ("a ru word guesses the gender", "vectors/words.json", '"risk.first_ask": "{person}: первый ответ"',
     '"risk.first_ask": "{person} получил(а) первый ответ"', CORE, "plural_form"),
    ("a ru word declines a name", "core_words.json", '"asker.waiting": "Ответа пока нет; его пришлёт {owner}."',
     '"asker.waiting": "Ждём ответа от {owner}."', CORE, "plural_form"),
    ("ru 11 is one", "plural.py", "if n % 10 == 1 and n % 100 != 11:", "if n % 10 == 1:", CORE, "cldr or fills"),
    ("ru 14 is few", "plural.py", "not 12 <= n % 100 <= 14", "not 12 <= n % 100 <= 13", CORE, "cldr or fills"),
    ("ru 5 is few", "plural.py", "if 2 <= n % 10 <= 4 and", "if 2 <= n % 10 <= 5 and", CORE, "cldr or fills"),
    ("en 0 is one", "plural.py", 'return "one" if n == 1 else "other"', 'return "one" if n <= 1 else "other"', CORE,
     "cldr or fills"),
    ("a fraction is one", "plural.py", '        return "other"\n    n = abs', '        n = round(n)\n    n = abs', CORE,
     "cldr"),
    ("the server fills the count without its form", "plural.py",
     'text = words[f"{key}#{plural(words[\'lang\'], n)}"]', 'text = words[f"{key}#other"]', CORE, "fills"),
    # §12: desk-core's bind, field by field, its kind, its checks, and the day signer's co-signature
    ("the bind's version", "core_sched.py", 'has = {"v": 1, "k": "auto"', 'has = {"v": 2, "k": "auto"', REVIEW, "binds"),
    ("the bind's k", "core_sched.py", 'has = {"v": 1, "k": "auto"', 'has = {"v": 1, "k": "card"', REVIEW, "binds"),
    ("the bind names another ask", "core_sched.py", '"ask": r["id"], "ask_sha256": r["ask_sha256"]',
     '"ask": r["asker"], "ask_sha256": r["ask_sha256"]', REVIEW, "binds"),
    ("the bind's ask hash", "core_sched.py", '"ask": r["id"], "ask_sha256": r["ask_sha256"]',
     '"ask": r["id"], "ask_sha256": r["card_sha"]', REVIEW, "binds"),
    ("the bind's channel", "core_sched.py", '"to": {"channel": "link"', '"to": {"channel": "group"', REVIEW, "binds"),
    ("the bind's asker", "core_sched.py", '"asker": r["asker"], "person": r["person"]}',
     '"asker": r["person"], "person": r["person"]}', REVIEW, "binds"),
    ("the bind's person", "core_sched.py", '"asker": r["asker"], "person": r["person"]}',
     '"asker": r["asker"], "person": r["asker"]}', REVIEW, "binds"),
    ("the bind's body hash is the preview's", "core_sched.py", '"body_sha256": D.body_sha256(b["text"])',
     '"body_sha256": D.body_sha256(b["preview"])', REVIEW, "not_the_owners_preview"),
    ("the bind drops a field", "proto.py", '"body_sha256", "at"})  # PROTOCOL.md §12', '"body_sha256"})  # PROTOCOL.md §12',
     REVIEW, "binds"),
    ("the bind's at is the slot", "core_sched.py", '"body_sha256": D.body_sha256(b["text"]), "at": at}',
     '"body_sha256": D.body_sha256(b["text"]), "at": slot}', REVIEW, "binds"),
    ("the bind signed as a card", "core_sched.py", 'compkey.sign_obj(desk.priv, "desk-core", "bind", bind)',
     'compkey.sign_obj(desk.priv, "desk-core", "card", bind)', REVIEW, "binds"),
    ("a bind over another body", "core_sched.py", 'if b is None or b["text"] != (card.get("body") or {}).get("text"):',
     "if b is None:", REVIEW, "disagrees"),
    ("a bind under a parse of another asker", "core_sched.py",
     'if parse.get("asker") != r["asker"] or parse.get("ask_sha256")', 'if parse.get("ask_sha256")', REVIEW,
     "disagrees"),
    ("a bind under a parse of another ask", "core_sched.py", ' or parse.get("ask_sha256") != r["ask_sha256"]:', ":",
     REVIEW, "disagrees"),
    ("a bind signed after the slot", "core_sched.py", 'if not r["received_at"] <= at <= slot:',
     'if not r["received_at"] <= at:', REVIEW, "disagrees"),
    ("a bind signed before the ask", "core_sched.py", 'if not r["received_at"] <= at <= slot:', "if not at <= slot:",
     REVIEW, "disagrees"),
    ("a late release run signs after the slot", "core_sched.py",
     "    release_at = max(release_at, desk.clock())         #", "    pass         #", REVIEW, "run_late"),
    ("a co-signature over another object", "core_sched.py",
     'got.get("obj") == mine["bind"]["obj"] \\', 'True \\', REVIEW, "cosignature"),
    ("a co-signature by any key", "core_sched.py", 'and compkey.verify_obj(got, "day-signer", "bind", pub):',
     "and True:", REVIEW, "cosignature"),
    ("an automatic answer goes without the co-signature", "core_sched.py", "        if cosig is not None:",
     "        if mine is not None:", REVIEW, "cosignature"),
    ("an uncosigned answer waits for ever", "core_sched.py",
     'elif mine is None or now > d["slot_at"] + AUTO_COSIGN_WAIT_MS:', "elif mine is None:", REVIEW, "never_cosigned"),
    ("an uncosigned answer falls back early", "core_sched.py",
     'elif mine is None or now > d["slot_at"] + AUTO_COSIGN_WAIT_MS:',
     'elif mine is None or now >= d["slot_at"] + AUTO_COSIGN_WAIT_MS:', REVIEW, "never_cosigned"),
    ("an owner body waits in check-in/ for the app", "core_sched.py", "        D._collect_verdict(desk, c[\"ask\"], c)",
     "        pass", REVIEW, "never_sit"),
    ("the replay key is the signature's bytes", "assertion.py",
     "    return hashlib.sha256(ad + hashlib.sha256(cdj).digest()).hexdigest()", "    return hashlib.sha256(sig).hexdigest()",
     REVIEW, "signature_encoding"),
    ("an assertion from the future is taken", "assertion.py", '            raise AssertionError_("future")',
     "            pass", REVIEW, "future"),
    ("a cross-origin assertion is taken", "assertion.py",
     ' or cd.get("crossOrigin") is True:', ":", REVIEW, "cross_origin"),
    ("a registration's client data asks", "assertion.py", 'cd.get("type") != "webauthn.get"', "False", REVIEW,
     "create"),
    ("a decision's own change leaves are ignored", "core_decide.py",
     "            eff = desk.draft(r, o, held=desk.held_now(r), pending=pending)", "            eff = card", REVIEW,
     "substitute or widening"),
    ("the item's rows ignore the decision's widening", "core_decide.py",
     '        policy, parse = desk.with_pending(rel, policy, parse, pending, card["person"], card["ask"])',
     "        pass", REVIEW, "widening"),
    ("an Adjust records every drafted day", "core_decide.py",
     'if rng and o.get("k") == "day" and not rng["from"] <= o.get("date", "") <= rng["to"]:', "if False:", REVIEW,
     "ledger_records"),
    ("a polite no is recorded as told", "core_decide.py", '    if kind == "refusal":\n        return []\n', "", REVIEW,
     "polite"),
    ("a group decision may name any roots", "core_decide.py",
     '        want["members"] = [(desk.read_open(ask_id) or {}).get("peer")]',
     '        want["members"] = sl["to"]["members"]', PEERS, "peers_module"),
    ("a decided ask's text goes at once", "core_decide.py", "    if group:\n        desk.drop_open(ask_id)\n",
     "    desk.drop_open(ask_id)\n", REVIEW, "undo"),
    ("a batch carries a change leaf", "core_decide.py", "    if checked[\"changes\"] and not one:",
     "    if False:", REVIEW, "decide1"),
    ("a batch of one is one card", "core_decide.py", "    batch = not one", "    batch = len(senders) > 1", REVIEW,
     "decide1"),
    ("decide1 holds two cards", "core_decide.py",
     '    if one and (len(senders) != 1 or senders[0]["index"] != 1 or checked["pages"][0]["index"] != 0):',
     "    if False:", REVIEW, "decide1"),
    # desk-core's own checks
    ("a replayed assertion is taken", "core_desk.py", 'if db.one("SELECT 1 FROM replay WHERE key=?", rkey):',
     "if False:", CORE, None),
    ("a decision on a stale card passes", "core_decide.py", 'if lc is None or lc[2] != sl["card_sha256"]:',
     "if lc is None:", CORE, None),
    ("an owner body goes without its check", "core_decide.py", '            return res("refused", "no_check")',
     "            pass", CORE, "owner_body"),
    # the genesis
    ("a bundle under another secret is taken", "genesis.py",
     'if not isinstance(bundle.get("hmac"), str) or not hmac.compare_digest(P.genesis_mac(secret, bundle), '
     'bundle["hmac"]):', "if False:", GEN, None),
    ("a bundle with other component keys is taken", "genesis.py", '    if bundle["components"] != components:',
     "    if False:", GEN, None),
    ("a recovery blob of another hash is taken", "genesis.py", ' or P.hx(blob) != bundle["blob_sha256"]', "", GEN,
     None),
    ("the app path runs on a linux server", "genesis.py", "    if origin in APP_ORIGINS:\n        st = _state(",
     "    if True:\n        st = _state(", GEN, None),
    ("a second genesis replaces the first", "genesis.py", '            os.link(tmp, os.path.join(a, "genesis.cbor"))',
     '            os.replace(tmp, os.path.join(a, "genesis.cbor")); open(tmp, "wb").close()', GEN, None),
    ("a second writer replaces the blob", "genesis.py",
     '    finally:\n        os.unlink(tmp)\n    CH.write_atomic(os.path.join(a, "recovery-blob.cbor"), blob)\n',
     '    finally:\n        CH.write_atomic(os.path.join(a, "recovery-blob.cbor"), blob)\n        os.unlink(tmp)\n',
     GEN, None),
    ("the terminal writes without the owner's yes", "genesis.py",
     'if ask("Is it the same on the app? Type yes to finish: ").strip().lower() != "yes":', "if False:", GEN, None),
]


def copy_tree(tmp_path):
    shutil.copytree(FD, tmp_path / "frontdesk", ignore=shutil.ignore_patterns("__pycache__"))
    os.makedirs(tmp_path / "tests", exist_ok=True)
    os.makedirs(tmp_path / "scripts", exist_ok=True)
    shutil.copy(ROOT / "scripts" / "qr_text.py", tmp_path / "scripts" / "qr_text.py")     # the genesis draws its QR
    os.makedirs(tmp_path / "connectors" / "platform" / "circles", exist_ok=True)          # the backup exclude test
    shutil.copy(ROOT / "connectors" / "platform" / "circles" / "connector.json",
                tmp_path / "connectors" / "platform" / "circles" / "connector.json")
    for k in KITS:
        shutil.copy(ROOT / "tests" / k, tmp_path / "tests" / k)


def run_copy(tmp_path, tests, k=None):
    shutil.copy(ROOT / "tests" / tests, tmp_path / "tests" / tests)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(PYTHONPATH=str(tmp_path / "frontdesk"), PYTHONDONTWRITEBYTECODE="1",
               PEOPLE_REGISTRY_CODE=str(ROOT / "openclaw" / "skills" / "people-registry"))   # desk-export's names
    sel = " and ".join(f"({x})" for x in (k, SELECT.get(tests)) if x)
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--rootdir",
                           str(tmp_path), "-c", os.devnull, *(["-k", sel] if sel else []),
                           str(tmp_path / "tests" / tests)], cwd=tmp_path, env=env, capture_output=True, text=True,
                          timeout=900)


@pytest.mark.parametrize("tests", [CORE, PEERS, GEN, REVIEW])
def test_the_unbroken_copy_passes(tmp_path, tests):
    copy_tree(tmp_path)
    r = run_copy(tmp_path, tests)
    assert r.returncode == 0, r.stdout[-3000:]


@pytest.mark.parametrize("what, file, text, repl, tests, k", MUTANTS, ids=[m[0] for m in MUTANTS])
def test_mutant_is_caught(tmp_path, what, file, text, repl, tests, k):
    copy_tree(tmp_path)
    path = tmp_path / "frontdesk" / file
    src = path.read_text(encoding="utf-8")
    assert src.count(text) == 1, f"the mutant's text is in {file} once: {text!r}"
    path.write_text(src.replace(text, repl), encoding="utf-8")
    r = run_copy(tmp_path, tests, k)
    assert r.returncode == 1 and " failed" in r.stdout, f"no test caught the mutant: {what}\n{r.stdout[-2000:]}"
