# SPDX-License-Identifier: AGPL-3.0-only
"""Every guard of desk-core, desk-llm-proxy, the peer hooks and the genesis can fail: each mutant breaks one rule in a
copy of frontdesk/, and the tests that hold that rule must then fail. A control run shows the unbroken copy passes."""
import ast
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cpus import usable_cpus

ROOT = Path(__file__).resolve().parent.parent
FD = ROOT / "frontdesk"
CORE, PEERS, GEN, LLM = ("test_frontdesk_core.py", "test_frontdesk_core_peers.py", "test_frontdesk_genesis.py",
                         "test_frontdesk_llm.py")
REVIEW = "test_frontdesk_core_review.py"           # imports the core and peers tests' helpers: copied with the kits
ENTRY = "test_frontdesk_entrypoints.py"           # desk-core, desk-llm and the proxy's entry points
RULES = "test_frontdesk_approver_rules.py"         # the approvers chain's 72-hour rules (chains.approver_rule)
FED = "test_frontdesk_peers.py"                    # frontdesk/peers.py, the federation module, against a fake
DEVICES = "test_frontdesk_devices.py"               # the devices' key-agreement keys and the wrapped audit keys (§14)
TICKS = "test_circles_ticks.py"                    # a circle's ticks: the table, the read-back, one signed Save
FIRST = "test_circles_first_askers.py"             # the to-dos above the cards: a phone to confirm, a person to place
KITS = ("frontdesk_core_kit.py", "frontdesk_kit.py", CORE, PEERS, FED)      # PEERS uses FED's stand-in federation
# what copy_tree copies, for the planner (scripts/ci-changes.py MUTANT_TARGETS); the kits and tests come from tests/
COPIED = ("frontdesk/", "scripts/qr_text.py", "connectors/platform/circles/connector.json", "graph-tools/contours.py")
# the genesis tests that need the whole checkout (suslik-connect, setup_boot) are not run on the copy,
# and those that read the docs or the backup descriptions beside frontdesk/
SELECT = {ENTRY: "not no_deployment_sets", GEN: "not connector and not setup_origin", CORE: "not words_the_apps_read",
          PEERS: "not backup_plan"}

# (what breaks, file, text, replacement, the test file that must fail, -k filter or None)
MUTANTS = [
    # the wrapped audit keys (devices.py, PROTOCOL.md §14)
    ("a revoked device gets the new audit key", "chains.py", '            return out - {body["key"]}', "            return out",
     DEVICES, "opens_on_every_other_device"),
    ("a suspended device gets the new audit key", "chains.py",
     "               and not self.suspended(k) and not self.removed_by(k, now_ms)}", "               }", RULES, "shared_vector"),
    ("a device the old recovery key added gets the rotation's audit key", "chains.py",
     "{k for k in out if self.approvers[k].via != signer}", "out", DEVICES, "wraps_its_key_for_the_new_code"),
    ("a provisional device's device counts as not added by the recovery key", "chains.py",
     'signer.via if rule["provisional_until"] else ""', '""', RULES, "shared_vector"),
    ("the old recovery key gets what a revocation sets while a rotation is pending", "chains.py",
     "            return pubs[1:] or pubs", "            return pubs", DEVICES, "opens_nothing_new"),
    ("a revocation signed at an older approvers head is taken", "core_routes.py",
     'if op == "approver.revoke" and b["env"]["heads"]["approvers"] != st.heads["approvers"]:', "if False:", DEVICES,
     "older_head"),
    ("a pending rotation's key gets no revocation's audit key", "chains.py",
     "            return pubs[1:] or pubs", "            return pubs[:1]", DEVICES, "opens_nothing_new"),
    ("a cancelled rotation sets no new audit key", "chains.py",
     '            _new_audit_pub(st, i, b["audit_pub"], None)\n        pending', "            pass\n        pending",
     DEVICES, "makes_the_old_code_whole"),
    ("a rotation's cancel wraps for nobody's code", "chains.py",
     'return pubs[:1] if op == "recovery.cancel"', 'return [] if op == "recovery.cancel"', DEVICES, "code_in_force"),
    ("a rotation's audit key is in force at once", "chains.py",
     'if rot is None or rot["effective_ms"] <= now_ms:', "if True:", DEVICES, "wraps_its_key_for_the_new_code"),
    ("an audit key comes back", "chains.py", 'or pub in [g["pub"] for g in st.audit_gens]', "", RULES, "shared_vector"),
    ("two devices share a key-agreement key", "chains.py",
     'if any(a.agree_sha256 == b["agree_sha256"] for a in st.approvers.values()):', "if False:", RULES, "shared_vector"),
    ("a genesis device without a key-agreement key", "chains.py",
     'if a["kind"] == "hardware" and not P.sha_ok(a["agree_sha256"]):', "if False:", GEN, "names_each_devices"),
    ("two genesis devices share a key-agreement key", "chains.py", "    if len(set(agree)) != len(agree):", "    if False:",
     GEN, "names_each_devices"),
    ("the wraps may leave out any device", "devices.py", 'if not need <= set(wraps["devices"]) <= devices:',
     'if not set(wraps["devices"]) <= devices:', DEVICES, "anyone_but"),
    ("the wraps may be for a stranger", "devices.py", 'if not need <= set(wraps["devices"]) <= devices:',
     'if not need <= set(wraps["devices"]):', DEVICES, "anyone_but"),
    ("a lost key file stops a revocation", "devices.py",
     'op == "approver.add" or read(circles_dir, st.approvers[k].agree_sha256) is not None', "True", DEVICES,
     "lost_key_file"),
    ("a new device's own wrap may be left out", "devices.py",
     'op == "approver.add" or read(circles_dir, st.approvers[k].agree_sha256) is not None', 'op != "approver.add"',
     DEVICES, "never_left_out"),
    ("a changed file is served", "devices.py", "    return raw if P.hx(raw) == sha else None", "    return raw",
     DEVICES, "lost_file or lost_key_file"),
    ("an unreadable key file breaks the route", "devices.py", "    except OSError:", "    except FileNotFoundError:",
     DEVICES, "lost_key_file"),
    ("any recovery key may get a wrap", "devices.py",
     'if set(wraps["recovery"]) != {P.hx(P.unb64u(p)) for p in pubs}:', "if False:", DEVICES, "anyone_but"),
    ("an old audit key is wrapped beside the new", "devices.py", "seeds_in(w) != 1 if one else not seeds_in(w)",
     "not seeds_in(w)", DEVICES, "anyone_but"),
    ("what is no wrap is taken", "devices.py", "any(seeds_in(w) != 1 if one else not seeds_in(w) for w in", "any(False for w in",
     DEVICES, "anyone_but"),
    ("the wraps need not be those the record names", "devices.py",
     'if len(raw) > MAX_WRAPS or P.hx(raw) != body.get("wraps_sha256"):', "if len(raw) > MAX_WRAPS:", DEVICES, "anyone_but"),
    ("a device key need not be the one its record names", "devices.py", "    if P.hx(raw) != sha:", "    if False:",
     DEVICES, "record_names"),
    ("the wraps are not asked for", "core_routes.py", "            if set(files) != want:", "            if False:",
     DEVICES, "anyone_but or record_names"),
    ("a damaged file stays under a record's name", "core_routes.py",
     "            if DV.read(desk.dir, P.hx(raw)) is None:", "            if not os.path.exists(path):", DEVICES, "damaged_file"),
    ("an audit key nothing can be sealed to", "core_routes.py", '            if "audit_pub" in body:', "            if False:",
     DEVICES, "nothing_can_be_sealed"),
    ("the audit log stays sealed to the genesis's key", "core_desk.py", "effective_audit_pub(", "genesis_audit_pub_of(",
     DEVICES, "opens_on_every_other_device"),
    ("the pending relay takes any key", "core_routes.py", '            P.check_xwing(b["agree_pub"])\n', "", DEVICES,
     "pending_relay"),
    ("the genesis writes no device keys", "genesis.py", "    for path, raw in agree:", "    for path, raw in []:", GEN, "under_the_hashes"),
    ("a genesis without every device's key", "genesis.py",
     "if not isinstance(agree_pubs, dict) or set(agree_pubs) != set(devices):", "if not isinstance(agree_pubs, dict):",
     GEN, "under_the_hashes"),
    # the approvers chain's 72-hour rules (chains.approver_rule, docs/CIRCLES.md §8.2)
    ("a device the recovery key adds is not provisional", "chains.py",
     "            out[\"provisional_until\"] = signed + APPROVER_WAIT_MS\n", "            pass\n", RULES,
     "provisional_for_72"),
    ("a provisional device's device is not provisional", "chains.py",
     "            out[\"provisional_until\"] = s.provisional_until ", "            pass  # ", RULES, "provisional_for_72"),
    ("a provisional device revokes an older approver", "chains.py",
     "if s.provisional_until > t and x.added[0] < s.added[0]:", "if False:", RULES, "provisional_for_72"),
    ("a provisional device cancels a rotation", "chains.py",
     '        if s.provisional_until > t:\n            no("provisional"', '        if False:\n            no("provisional"',
     RULES, "cancels_no_rotation"),
    ("the recovery key revokes a seasoned device at once", "chains.py",
     "            out.update(at_once=False, effective_ms=signed + APPROVER_WAIT_MS)\n", "            pass\n", RULES,
     "waits_72"),
    ("the recovery key waits on a device that just revoked another", "chains.py",
     "                and not (x.last_revoke_ms is not None and t - x.last_revoke_ms < APPROVER_WAIT_MS):",
     ":", RULES, "young_device"),
    ("a device enrolled any time ago counts as seasoned", "chains.py",
     '    return a.kind == "hardware" and at_ms - a.added_ms > APPROVER_WAIT_MS', '    return a.kind == "hardware"',
     RULES, "young_device or cancels_the_revocation"),
    ("a suspended device signs widenings", "chains.py", "            and (narrowing or not self.suspended(key, pos))",
     "", RULES, "waits_72"),
    ("a suspended device may not narrow", "chains.py",
     '            narrowing = narrows(chain, r["leaf"].get("op"), r["leaf"].get("body"))',
     "            narrowing = False", RULES, "waits_72"),
    ("a suspended device's stashed widening goes", "chains.py",
     '            if not narrowing and st.suspended(env["key"], acked):', "            if False:", RULES, "stashed"),
    ("a suspended device passes approver_rule", "chains.py",
     '    if st.suspended(key):\n        no("suspended"', '    if False:\n        no("suspended"', RULES, "waits_72"),
    ("a cancelled revocation still suspends", "chains.py",
     '(r["cancelled"] is None or r["cancelled"] > pos)', "True", RULES, "cancels_the_revocation"),
    ("a revocation is cancelled after its wait", "chains.py",
     ' or live["effective_ms"] <= t or live', " or live", RULES, "cancels_the_revocation"),
    ("a young device cancels a revocation", "chains.py", "        if not _seasoned(s, t):", "        if False:",
     RULES, "cancels_the_revocation"),
    ("a device cannot revoke a suspended device at once", "chains.py",
     "            return out                                            # a device revokes it at once",
     '            no("pending", "pending")', RULES, "revokes_a_suspended"),
    ("a second rotation goes while the first is pending", "chains.py",
     'if any(r["cancelled"] is None and r["effective_ms"] > t for r in st.pending_rotations):', "if False:", RULES,
     "compete"),
    ("a replay never settles what waited", "chains.py", '                _settle_by(st, at, i) ',
     "                pass  # ", RULES, "replay"),
    ("the current state never settles a revocation", "chains.py", "    _settle_by(st, now_ms, None)\n",
     "    pass\n", RULES, "waits_72"),
    # the #140 review: each rule the review found open, and the vector and desk-core test that hold it
    ("a provisional device revokes a suspended older device at once", "chains.py",
     '        if s.provisional_until > t and x.added[0] < s.added[0]:\n'
     '            no("provisional", "a device added through recovery revokes no older approver for 72 hours")\n'
     '        if any(r["target"] == x.key and r["cancelled"] is None for r in st.pending_revocations):',
     '        if any(r["target"] == x.key and r["cancelled"] is None for r in st.pending_revocations) '
     'and s.kind != "recovery":\n'
     '            return out\n'
     '        if s.provisional_until > t and x.added[0] < s.added[0]:\n'
     '            no("provisional", "a device added through recovery revokes no older approver for 72 hours")\n'
     '        if any(r["target"] == x.key and r["cancelled"] is None for r in st.pending_revocations):',
     RULES, "approvers_fold or settles_by_its_clock"),
    ("a suspended device lifts a suspension", "chains.py",
     '    return op != "asker.suspend" or (isinstance(body, dict) and body.get("on") is True)', "    return True",
     RULES, "approvers_fold or settles_by_its_clock"),
    ("desk-core takes asker.suspend as a narrowing by its name", "core_desk.py",
     '                                                     it["leaf"].get("body")) for it in leaves)',
     '                                                     {"on": True}) for it in leaves)', RULES,
     "settles_by_its_clock"),
    ("the recovery key cancels its own rotation", "chains.py",
     "            if s.kind != \"hardware\":              # veto every rotation away from a leaked code",
     "            if False:", RULES, "approvers_fold"),
    ("a writer takes an approvers change dated before the last", "chains.py",
     '    if st.approvers_ts is not None and ts < st.approvers_ts - APPROVER_BACK_MS:\n        no("ts_order"',
     '    if False:\n        no("ts_order"', RULES, "approvers_fold or goes_back"),
    ("the replay takes an approvers record dated before the last", "chains.py",
     '                if st.approvers_ts is not None and env["ts"] < st.approvers_ts - APPROVER_BACK_MS:',
     "                if False:", RULES, "goes_back"),
    # the 5-second bound below the newest approvers time, off by one either way, in the writer and in the replay
    ("a writer refuses a change exactly 5 seconds before the newest", "chains.py",
     "ts < st.approvers_ts - APPROVER_BACK_MS:", "ts <= st.approvers_ts - APPROVER_BACK_MS:", RULES, "approvers_fold"),
    ("a writer takes a change 5 seconds and 1 ms before the newest", "chains.py",
     "ts < st.approvers_ts - APPROVER_BACK_MS:", "ts < st.approvers_ts - APPROVER_BACK_MS - 1:", RULES,
     "approvers_fold"),
    ("the replay refuses a record exactly 5 seconds before the newest", "chains.py",
     'env["ts"] < st.approvers_ts - APPROVER_BACK_MS:', 'env["ts"] <= st.approvers_ts - APPROVER_BACK_MS:', RULES,
     "approvers_fold"),
    ("the replay takes a record 5 seconds and 1 ms before the newest", "chains.py",
     'env["ts"] < st.approvers_ts - APPROVER_BACK_MS:', 'env["ts"] < st.approvers_ts - APPROVER_BACK_MS - 1:', RULES,
     "approvers_fold"),
    # a record takes effect at the newest time the chain has seen, not its own
    ("the rules read a record's own time, not the newest", "chains.py", '        out, refused = _judge(st, key, op, body, at, at), None',
     '        out, refused = _judge(st, key, op, body, ts, ts), None', RULES,
     "approvers_fold"),
    ("an approvers record takes effect at its own time", "chains.py",
     '    at = st.approvers_at(rec.env["ts"])', '    at = rec.env["ts"]', RULES, "goes_back"),
    ("the replay never moves its newest approvers time", "chains.py",
     '                st.approvers_ts = at = st.approvers_at(env["ts"])',
     '                at = st.approvers_at(env["ts"])', RULES, "approvers_fold or goes_back"),
    ("a key signs past its due time until an approvers record settles it", "chains.py",
     '            if st.removed_by(env["key"], at):', "            if False:", RULES, "approvers_fold"),
    ("desk-core settles only when a chain file changes", "core_desk.py",
     "            CH.settle_rotations(self._st, self.clock())\n", "", RULES, "settles_by_its_clock"),
    ("the state route says revoked for a suspended device", "core_routes.py",
     '"suspended" if st.suspended(k) else "provisional" if st.provisional(k, desk.clock()) else \\',
     '"provisional" if st.provisional(k, desk.clock()) else \\', RULES, "settles_by_its_clock"),
    ("a cancel's seq true cancels seq 1", "chains.py",
     '        if not is_int(seq):                       # {seq: true} is no seq 1, nor is "1"',
     "        if False:", RULES, "approvers_fold"),
    ("a revoke's key need not be a string", "chains.py",
     "x = st.approvers.get(k) if isinstance(k, str) else None", "x = st.approvers.get(k)", RULES, "approvers_fold"),
    ("a stored record's seq may be a bool", "chains.py", 'not is_int(r["seq"]) or r["seq"] != seq',
     'r["seq"] != seq', RULES, "position_is_a_bool"),
    ("a reader's mark may name its seq loosely", "chains.py", 'not is_int(m.get("seq"))',
     'm.get("seq") is None', RULES, "mark_whose"),
    # the shared vector every chain reader ports the rules against (frontdesk/vectors/approvers-fold.json)
    # a record signed a little before the newest approvers time takes effect at the newest (State.approvers_at)
    ("the shared approvers fold: a revoker's last revocation reads its own ts", "chains.py",
     "        signer.last_revoke_ms = at", '        signer.last_revoke_ms = rec.env["ts"]', RULES, "approvers_fold"),
    ("the shared approvers fold: a waited revocation's due time reads its own ts", "chains.py",
     "        out, refused = _judge(st, key, op, body, at, at), None",
     "        out, refused = _judge(st, key, op, body, at, ts), None", RULES, "approvers_fold"),
    ("the shared approvers fold: a rotation's day reads its own ts", "chains.py",
     '"effective_ms": at + RECOVERY_DELAY_MS', '"effective_ms": rec.env["ts"] + RECOVERY_DELAY_MS', RULES,
     "approvers_fold"),
    ("the shared approvers fold: a replay judges a signer's removal at its own ts", "chains.py",
     '            if st.removed_by(env["key"], at):', '            if st.removed_by(env["key"], env["ts"]):', RULES,
     "approvers_fold"),
    # the writer judges every time rule at its clock too: each rule judged at the signed time alone is caught
    ("the writer never judges at its clock", "chains.py",
     "    if now_ms is not None:            # the writer: every time rule again at its own clock, and the same outcome",
     "    if False:", RULES, "approvers_fold or late_cancel"),
    ("the writer compares refusals only, not what a taken change does", "chains.py",
     " or (out and again and _outcome(out) != _outcome(again)):", ":", RULES, "approvers_fold"),
    ("at the writer's clock, a provisional device's device still inherits", "chains.py",
     "        elif s.provisional_until > t:", "        elif s.provisional_until > signed:", RULES, "approvers_fold"),
    ("at the writer's clock, a provisional device still may not revoke", "chains.py",
     "if s.provisional_until > t and x.added[0] < s.added[0]:",
     "if s.provisional_until > signed and x.added[0] < s.added[0]:", RULES, "approvers_fold"),
    ("at the writer's clock, a target is as seasoned as at the signed time", "chains.py",
     "_seasoned(x, t)", "_seasoned(x, signed)", RULES, "approvers_fold"),
    ("at the writer's clock, a target revoked another as recently as at the signed time", "chains.py",
     "t - x.last_revoke_ms < APPROVER_WAIT_MS", "signed - x.last_revoke_ms < APPROVER_WAIT_MS", RULES,
     "approvers_fold"),
    ("at the writer's clock, a rotation is as pending as at the signed time", "chains.py",
     'r["effective_ms"] > t for r in st.pending_rotations', 'r["effective_ms"] > signed for r in st.pending_rotations',
     RULES, "approvers_fold"),
    ("at the writer's clock, a provisional device still may not cancel", "chains.py",
     '        if s.provisional_until > t:\n            no("provisional", "a device added through recovery cancels',
     '        if s.provisional_until > signed:\n            no("provisional", "a device added through recovery cancels',
     RULES, "approvers_fold"),
    ("at the writer's clock, a cancel is as due as at the signed time", "chains.py",
     'live["effective_ms"] <= t or live', 'live["effective_ms"] <= signed or live', RULES, "approvers_fold or late_cancel"),
    ("a cancel exactly at its due time is taken", "chains.py",
     'live["effective_ms"] <= t or live', 'live["effective_ms"] < t or live', RULES, "approvers_fold"),
    ("at the writer's clock, a canceller is as young as at the signed time", "chains.py",
     "        if not _seasoned(s, t):", "        if not _seasoned(s, signed):", RULES, "approvers_fold"),
    ("the shared approvers fold: a suspended device passes approver_rule", "chains.py",
     '    if st.suspended(key):\n        no("suspended"', '    if False:\n        no("suspended"', RULES, "approvers_fold"),
    ("the shared approvers fold: a chain's acknowledged suspension is not checked", "chains.py",
     '            if not narrowing and st.suspended(env["key"], acked):', "            if False:", RULES,
     "approvers_fold"),
    ("the shared approvers fold: a cancelled revocation is cancelled again before its due time", "chains.py",
     'if live is None or live["cancelled"] is not None or live["effective_ms"] <= t or live',
     'if live is None or live["effective_ms"] <= t or live', RULES, "approvers_fold"),
    ("the shared approvers fold: a revocation is cancelled after another device's took effect", "chains.py",
     ' or live.get("overtaken"):', ":", RULES, "approvers_fold"),
    ("the shared approvers fold: a device's key is no point of the curve", "chains.py",
     '            P.load_pub(b["pub"])              # a chain', "            pass                              # a chain",
     RULES, "approvers_fold"),
    ("the shared approvers fold: the replay takes a component.add dated before the newest", "chains.py",
     '                if st.approvers_ts is not None and env["ts"] < st.approvers_ts - APPROVER_BACK_MS:',
     "                if False:", RULES, "approvers_fold"),
    ("the shared approvers fold: a device that revoked exactly 72 hours ago is revoked at once", "chains.py",
     "t - x.last_revoke_ms < APPROVER_WAIT_MS", "t - x.last_revoke_ms <= APPROVER_WAIT_MS", RULES,
     "approvers_fold"),
    ("the shared approvers fold: a device added through recovery is provisional at its 72nd hour", "chains.py",
     "if s.provisional_until > t and x.added[0] < s.added[0]:", "if s.provisional_until >= t and x.added[0] < "
     "s.added[0]:", RULES, "approvers_fold"),
    ("the shared approvers fold: the recovery key cancels a revocation", "chains.py",
     "        if not _seasoned(s, t):", "        if s.kind != \"recovery\" and not _seasoned(s, t):", RULES,
     "approvers_fold"),
    ("the shared approvers fold: a writer compares refusals only, not codes", "chains.py",
     "        if (refused.code if refused else None) != code or", "        if (refused is None) != (code is None) or",
     RULES, "approvers_fold"),
    ("a writer takes a change signed far after its clock", "chains.py",
     "    if now_ms is not None and ts > now_ms + APPROVER_AHEAD_MS:", "    if False:", RULES, "clock"),
    ("a writer takes a change signed far before its clock", "chains.py",
     "    if now_ms is not None and ts < now_ms - APPROVER_SKEW_MS:", "    if False:", RULES, "clock"),
    ("a replay applies the writer's 30-second bound at its own clock", "chains.py", "    _settle_by(st, now_ms, None)\n",
     '    if any(r.env["ts"] < now_ms - APPROVER_SKEW_MS for r in st.records["approvers"]):\n'
     '        raise ChainError("signed more than 30 seconds before the clock")\n    _settle_by(st, now_ms, None)\n',
     RULES, "approvers_fold"),
    ("a writer refuses a change signed exactly 30 seconds before its clock", "chains.py",
     "ts < now_ms - APPROVER_SKEW_MS:", "ts <= now_ms - APPROVER_SKEW_MS:", RULES, "approvers_fold"),
    ("a writer takes a change signed 30 seconds and 1 ms before its clock", "chains.py",
     "ts < now_ms - APPROVER_SKEW_MS:", "ts < now_ms - APPROVER_SKEW_MS - 1:", RULES, "approvers_fold"),
    ("a writer takes a change signed 10 minutes before its clock again", "chains.py",
     "APPROVER_SKEW_MS = 30 * 1000 ", "APPROVER_SKEW_MS = 10 * 60 * 1000 ", RULES, "approvers_fold"),
    ("a writer refuses a change signed exactly 2 seconds after its clock", "chains.py",
     "ts > now_ms + APPROVER_AHEAD_MS:", "ts >= now_ms + APPROVER_AHEAD_MS:", RULES, "approvers_fold"),
    ("a writer takes a change signed 2 seconds and 1 ms after its clock", "chains.py",
     "ts > now_ms + APPROVER_AHEAD_MS:", "ts > now_ms + APPROVER_AHEAD_MS + 1:", RULES, "approvers_fold"),
    ("desk-core's ts_order leaves out the newest approvers time", "core_desk.py",
     '            extra["last_ts"] = st.approvers_ts', "            pass", RULES, "desk_core"),
    ("desk-core's ts_order leaves out its time", "core_desk.py",
     '        extra = {"server_time": self.clock()}', "        extra = {}", RULES, "desk_core"),
    ("desk-core's ts_order says it in English only", "core_desk.py",
     'words(_lang(self))[f"approvers.refused.{e.code}"]', "str(e)", RULES, "desk_core"),
    ("desk-core's clock refusal leaves out its time", "core_desk.py",
     '["approvers.refused.clock"],\n                         server_time=max(self.clock(), at_least))',
     '["approvers.refused.clock"])', RULES, "desk_core"),
    ("desk-core's clock refusal says it in English only", "core_desk.py",
     'words(_lang(self))["approvers.refused.clock"]', '"clock"', RULES, "desk_core"),
    ("desk-core checks the rules without its clock", "core_desk.py",
     'CH.approver_rule(st, env["key"], leaf["op"], leaf["body"], env["ts"], self.clock())',
     'CH.approver_rule(st, env["key"], leaf["op"], leaf["body"], env["ts"])', RULES, "desk_core"),
    ("desk-core takes a suspended device's widening to the chains", "core_desk.py",
     'if not narrow and (st.suspended(env["key"]) or st.suspended(env["key"], ap)):', "if False:", RULES, "desk_core"),
    ("GET /v1/approvers never shows a suspended device", "core_routes.py",
     '"suspended" if st.suspended(k) else "provisional" if a.provisional_until > now else "active"',
     '"provisional" if a.provisional_until > now else "active"', RULES, "desk_core"),
    ("the asker page's invite heading is missing in Russian", "core_words.json",
     '  "asker.heading_invite": "Вас пригласили задавать вопросы",\n', "", REVIEW, "as_agreed"),
    ("a heading ends with a full stop", "core_words.json",
     '"asker.heading_signin": "Welcome back"', '"asker.heading_signin": "Welcome back."',
     REVIEW, "as_agreed"),
    ("a dead link's heading ends with a full stop", "core_words.json",
     '"asker.link_dead": "Эта ссылка больше не работает"', '"asker.link_dead": "Эта ссылка больше не работает."',
     REVIEW, "as_agreed"),
    ("the unreachable desk's note is missing in English", "core_words.json",
     '  "asker.down_note": "Nothing you typed is lost.",\n', "", REVIEW, "as_agreed"),
    ("the clock refusal's behind word is missing in Russian", "vectors/words.json",
     '   "clock.behind": "Часы этого устройства отстают на {minutes} мин. Включите автоматическое время и подпишите '
     'ещё раз.",\n', "", REVIEW, "as_agreed"),
    ("the asker page asks for the number by message again", "core_words.json",
     '"asker.confirm_code_note": "Say it then. Don\'t send it in a message: anyone with your link could send one."',
     '"asker.confirm_code_note": "The same way you got the link: in a message, or say it."', REVIEW, "as_agreed"),
    ("the asker page says code again in Russian", "core_words.json",
     '"asker.unconfirmed": "Вопрос у адресата. Ответ сможет прийти только после проверки числа."',
     '"asker.unconfirmed": "Вопрос у адресата. Ответ сможет прийти только после проверки кода."', REVIEW, "as_agreed"),
    ("the sheet line for sending a number is missing in Russian", "core_words.json",
     '  "sendNumber": "Отправить число на их телефон",\n', "", REVIEW, "as_agreed"),
    ("the device row still says code sent", "core_words.json",
     '"line.device.nonce_sent": "Number sent to their phone"', '"line.device.nonce_sent": "Code sent to them"',
     REVIEW, "as_agreed"),
    ("the suspended device's line is missing in English", "core_words.json",
     '  "line.approver.suspended": "Suspended until {date}: a recovery is removing it",\n', "", REVIEW, "as_agreed"),
    # the circle editor's words (a circle signed Blocked blocks, one that shares nothing does not) and its count
    ("the circle editor's Blocked line is missing in Russian", "core_words.json",
     '  "circle.blocks.line": "Блокирует: его люди ничего не получают ни от одного круга",\n', "", REVIEW, "as_agreed"),
    ("a Blocked card says a list that shares nothing again", "vectors/words.json",
     '"ready.blocked": "Blocked: only the polite no goes"',
     '"ready.blocked": "On a list that shares nothing: only the polite no goes"', REVIEW, "as_agreed"),
    ("a blocked member's ru line says a list that shares nothing again", "core_words.json",
     '"circle.member.blocked": "В круге «{circle}», который блокирует: ничего не получает"',
     '"circle.member.blocked": "В списке «{circle}», который ничего не открывает: ничего не получает"', REVIEW,
     "as_agreed"),
    ("a held phone's count wraps away from its noun", "core_words.json",
     'пришло {n}\\u00a0вопросов.', 'пришло {n} вопросов.', REVIEW, "as_agreed"),
    ("a ru circle count without its many", "core_words.json", '  "circle.count#many": "{n}\\u00a0человек",\n', "",
     CORE, "plural_form"),
    # the words the apps kept pending until they were here: the number said, never sent; the old-form block; a name
    # never declined; a count with its noun; taking out of a circle is not removing the person; what stays the apps'
    ("the call note lets the number come by message", "core_words.json",
     '"confirm.call.note": "Or meet. Not by message: anyone with the link could send you the number."',
     '"confirm.call.note": "Or meet, or ask them to message you the number."', REVIEW, "as_agreed"),
    ("an old-form circle only shares nothing again", "core_words.json",
     "Keep Blocked on, or switch it off so that it blocks no one.",
     "Keep Blocked on, or switch it off and it only shares nothing.", REVIEW, "as_agreed"),
    ("a ru blocked person's circle is declined again", "core_words.json",
     "состоит в круге «{circles}», который блокирует", "состоит в {circles}, который блокирует", REVIEW, "as_agreed"),
    ("the sheet takes someone out of a circle by removing the person", "core_words.json",
     '"members.takeOut": "Take out of this circle"', '"members.takeOut": "Remove person"', REVIEW, "as_agreed"),
    ("a ru day count wraps away from its noun", "core_words.json", '"ago.d#many": "{n}\\u00a0дней назад"',
     '"ago.d#many": "{n} дней назад"', REVIEW, "as_agreed"),
    ("a ru unblocked line without its few", "core_words.json",
     '  "circle.unblocked.line#few": "{n}\\u00a0человека снова получают от своих кругов то, чем они делятся: '
     '{people}",\n', "", CORE, "plural_form"),
    ("a ru confirm word says their phone of one person", "core_words.json",
     "Если {person} не видит ни одного, телефон чужой.", "Если {person} не видит ни одного, это не их телефон.",
     REVIEW, "as_agreed"),
    ("the set-up number's note is missing in Russian", "vectors/words.json",
     '   "setupNumber.note": "Ваш сервер показывает для кругов тот же номер. Другой номер значит, что круги первым '
     'настроил кто-то другой.",\n', "", REVIEW, "as_agreed"),
    ("the questions intro says nothing goes without Send again", "core_words.json",
     "Nothing goes out until you tap Send, except in circles you set to answer automatically: there it goes at the time "
     "shown unless you answer first.", "Nothing goes out until you tap Send.", REVIEW, "as_agreed"),
    ("the ru phone to confirm is theirs again", "core_words.json",
     "подтвердите, что приглашение открыто с телефона этого человека.",
     "подтвердите, что телефон, открывший приглашение, — их.", REVIEW, "as_agreed"),
    ("the clipboard toast is the server's word", "core_words.json", '  "members.takeOut": "Убрать из этого круга",\n',
     '  "members.takeOut": "Убрать из этого круга",\n  "copied": "Скопировано",\n', REVIEW, "as_agreed"),
    ("GET /v1/approvers never shows a provisional device", "core_routes.py",
     '"provisional" if a.provisional_until > now else ', "", RULES, "desk_core"),
    # the peer hooks (phase 4)
    ("any obj passes for peer.revocation", "core_ops.py", "    want = OPS[op][1](b)\n",
     '    if op == "peer.revocation":\n        return True\n    want = OPS[op][1](b)\n', PEERS, "revocation"),
    ("an approval-only op is appended", "core_desk.py",
     'if any(it["leaf"]["op"] in OPS.NEVER_APPENDED for it in checked["changes"]):', "if False:", PEERS, "revocation"),
    ("a revoked peer stays bound", "core_desk.py",
     '            elif rec.op == "asker.revoke" and bound and rec.leaf.get("obj") == bound[0]:',
     "            elif False:", PEERS, "unknown_or_revoked"),
    ("the co-signature is not verified", "llmproxy.py",
     "Ed25519PublicKey.from_public_bytes(raw).verify(cosig, signed)",
     "Ed25519PublicKey.from_public_bytes(raw)", PEERS, "proxy"),
    ("any root key passes for the pinned root", "llmproxy.py", "P.hx(raw) != root or ", "", PEERS, "proxy"),
    ("a peer's answer goes to desk-gate", "core_decide.py", "cur = None if group else put_outbound(",
     "cur = put_outbound(", PEERS,
     "not_desk_gate"),
    # automatic answers (phase 3): the item sender._check_auto reads
    # a signer runs between draft, approval and delivery
    # the review's findings (tests/test_frontdesk_core_review.py)
    ("an old approval-only op passes", "core_routes.py",
     '            if not now - DECISION_VALID_MS <= env["ts"] <= now + 5 * 60_000:', "            if False:", REVIEW,
     "spent_once"),
    ("desk-core takes a heads.accept at any signed ts", "core_desk.py",
     '        if not now - CH.APPROVER_SKEW_MS <= env["ts"] <= now + CH.APPROVER_AHEAD_MS:\n            raise self.clock_refused()\n',
     "", REVIEW, "heads_accept"),
    ("desk-core refuses a heads.accept signed exactly 30 seconds before its clock", "core_desk.py",
     'if not now - CH.APPROVER_SKEW_MS <= env["ts"]', 'if not now - CH.APPROVER_SKEW_MS < env["ts"]', REVIEW, "heads_accept"),
    ("desk-core takes a heads.accept signed 30 seconds and 1 ms before its clock", "core_desk.py",
     'if not now - CH.APPROVER_SKEW_MS <= env["ts"]', 'if not now - CH.APPROVER_SKEW_MS - 1 <= env["ts"]', REVIEW,
     "heads_accept"),
    ("desk-core refuses a heads.accept signed exactly 2 seconds after its clock", "core_desk.py",
     'env["ts"] <= now + CH.APPROVER_AHEAD_MS:', 'env["ts"] < now + CH.APPROVER_AHEAD_MS:', REVIEW, "heads_accept"),
    ("desk-core takes a heads.accept signed 2 seconds and 1 ms after its clock", "core_desk.py",
     'env["ts"] <= now + CH.APPROVER_AHEAD_MS:', 'env["ts"] <= now + CH.APPROVER_AHEAD_MS + 1:', REVIEW, "heads_accept"),
    ("desk-core takes a heads.accept with 10 minutes' leeway", "core_desk.py",
     'if not now - CH.APPROVER_SKEW_MS <= env["ts"]', 'if not now - 10 * 60 * 1000 <= env["ts"]', REVIEW, "heads_accept"),
    ("desk-core takes a heads.accept naming old heads", "core_desk.py",
     '        if body != {"heads": heads, "seqs": seqs}:', "        if False:", REVIEW, "heads_accept"),
    ("desk-core takes a heads.accept with wrong seqs", "core_desk.py",
     '        if body != {"heads": heads, "seqs": seqs}:', '        if body.get("heads") != heads:', REVIEW, "heads_accept"),
    ("desk-core takes a heads.accept beside other changes", "core_desk.py",
     "        if len(leaves) != 1:", "        if False:", REVIEW, "heads_accept"),
    ("desk-core never checks a heads.accept", "core_desk.py",
     '                if leaf["op"] == "heads.accept":', "                if False:", REVIEW, "heads_accept"),
    ('desk-core takes a change signed before the newest heads.accept', 'core_desk.py',
     '            self._after_accept_ok(env, st)\n',
     '            pass\n', REVIEW, "newest_heads_accept or late_change"),
    ('desk-core takes a change signed against a release head before the heads.accept', 'core_desk.py',
     'if st.positions["release"][env["heads"]["release"]] < rec.seq:',
     'if False:', REVIEW, "newest_heads_accept"),
    ("desk-core refuses a change signed against the heads.accept's own head", 'core_desk.py',
     'if st.positions["release"][env["heads"]["release"]] < rec.seq:',
     'if st.positions["release"][env["heads"]["release"]] <= rec.seq:', REVIEW, "newest_heads_accept"),
    ('desk-core takes a change signed against the head just before the heads.accept', 'core_desk.py',
     'if st.positions["release"][env["heads"]["release"]] < rec.seq:',
     'if st.positions["release"][env["heads"]["release"]] < rec.seq - 1:', REVIEW, "newest_heads_accept"),
    ('desk-core takes a change dated before the heads.accept', 'core_desk.py',
     '            if env["ts"] < rec.env["ts"]:\n                raise self.clock_refused(rec.env["ts"])\n',
     '', REVIEW, "newest_heads_accept or minute_slow"),
    ('desk-core refuses a change dated at the heads.accept', 'core_desk.py',
     '            if env["ts"] < rec.env["ts"]:\n                raise self.clock_refused(rec.env["ts"])\n',
     '            if env["ts"] <= rec.env["ts"]:\n                raise self.clock_refused(rec.env["ts"])\n', REVIEW, "newest_heads_accept"),
    ('desk-core takes a change dated 1 ms before the heads.accept', 'core_desk.py',
     '            if env["ts"] < rec.env["ts"]:\n                raise self.clock_refused(rec.env["ts"])\n',
     '            if env["ts"] < rec.env["ts"] - 1:\n                raise self.clock_refused(rec.env["ts"])\n', REVIEW, "newest_heads_accept"),
    ('desk-core answers a slow clock after a heads.accept with 409 heads', 'core_desk.py',
     '            if env["ts"] < rec.env["ts"]:\n                raise self.clock_refused(rec.env["ts"])\n',
     '            if env["ts"] < rec.env["ts"]:\n                raise HttpError(409, "heads", "signed before the newest heads.accept")\n', REVIEW, "newest_heads_accept or minute_slow"),
    ('desk-core holds a change to the oldest heads.accept', 'core_desk.py',
     '        for rec in reversed(st.records["release"]):\n            if rec.op != "heads.accept" or rec.in_batch:',
     '        for rec in st.records["release"]:\n            if rec.op != "heads.accept" or rec.in_batch:', REVIEW, "newest_heads_accept"),
    ('desk-core holds an approval it never appends to the heads.accept', 'core_desk.py',
     '        if any(it["leaf"]["op"] not in OPS.NEVER_APPENDED for it in out["changes"]):',
     '        if out["changes"]:', REVIEW, "spent_once"),
    ('desk-core gives a late change no current heads', 'core_desk.py',
     '"signed before the newest heads.accept: replay the logs and sign again",\n                                heads=dict(st.heads), seqs={c: st.seq(c) for c in P.CHAINS})',
     '"signed before the newest heads.accept: replay the logs and sign again")', REVIEW, "newest_heads_accept or late_change"),
    ('desk-core appends without verifying the envelope again', 'core_desk.py',
     '                self.verify_envelope(signed, *checked["verified_as"])\n',
     '', REVIEW, "again_where_it_appends or again_at_its_clock"),
    ("desk-core appends without the route's own checks again", 'core_desk.py',
     '                if recheck is not None:\n                    recheck()\n',
     '', REVIEW, "two_invites"),
    ('the invite route gives apply no checks to run again', 'core_routes.py',
     '        rules()\n        out = desk.apply(b, checked, recheck=rules)\n        first =',
     '        rules()\n        out = desk.apply(b, checked)\n        first =', REVIEW, "two_invites"),
    ("a clock refusal after a heads.accept answers the server's time only", "core_desk.py",
     '                raise self.clock_refused(rec.env["ts"])\n', '                raise self.clock_refused()\n',
     REVIEW, "fast_one"),
    ("an ask is found held without its person's lock", "core_desk.py",
     '        with self.person_lock(r["person"]):\n            held = self._budget_or_probe(r, v)',
     '        if True:\n            held = self._budget_or_probe(r, v)', REVIEW, "lifted_while"),
    ("a peer's answer is handed to the peers module under the person's lock", "core_decide.py",
     '    if group:\n        desk.drop_open(ask_id)\n',
     '    if group:\n        send_peer_answers(desk)\n        desk.drop_open(ask_id)\n', PEERS, "every_desk_lock"),
    ("a peer_out row is marked done when the hand-off failed for now", "core_decide.py",
     '    desk.db.x("UPDATE peer_out SET tries=tries+1, next_at=? WHERE id=?", now + wait, row["id"])\n',
     '    desk.db.x("UPDATE peer_out SET done=1 WHERE id=?", row["id"])\n', PEERS,
     "sends_the_answer_once or fails_for_now"),
    ("a final refusal of a peer answer is tried again", "core_decide.py",
     '    if peer_refusal_is_final(e):\n', '    if False:\n', PEERS, "tried_once_and_shown"),
    ("a template refused for a peer is tried again", "core_decide.py",
     '400 <= status < 500 and status not in (408, 429)', '400 <= status < 500 and status not in (408, 409, 429)',
     PEERS, "tried_once_and_shown"),
    ("a peer hand-off failing for now is taken as final", "core_decide.py",
     '    return isinstance(status, int) and 400 <= status < 500 and status not in (408, 429)',
     '    return True', PEERS, "fails_for_now"),
    ("fed-signer's hold is taken as final", "core_decide.py",
     '    if getattr(e, "code", None) == PEER_HELD:\n        return False\n', '', PEERS, "lifted_while_the_hand_off"),
    ("fed-signer's hold is tried again like an unreachable peer", "core_decide.py",
     '    if getattr(e, "code", None) == PEER_HELD and _peer_suspended(desk, row):', '    if False:',
     PEERS, "once_the_suspension_is_lifted"),
    ("a hold already lifted waits for another lift", "core_decide.py",
     '    if getattr(e, "code", None) == PEER_HELD and _peer_suspended(desk, row):',
     '    if getattr(e, "code", None) == PEER_HELD:', PEERS, "lifted_while_the_hand_off"),
    ("a held peer answer is tried on every tick", "core_decide.py",
     '                if _peer_suspended(desk, row):\n                    continue ',
     '                if False:\n                    continue ', PEERS, "once_the_suspension_is_lifted"),
    ("a held peer answer outlives its 24 hours", "core_decide.py",
     '            if gone is not None:\n', '            if gone is not None and row["outcome"] != "held":\n', PEERS,
     "ends_with_its_24_hours"),
    ("a second hand-off of a row starts beside the one running", "core_decide.py",
     '            if row["id"] in live:\n', '            if False:\n', PEERS, "slower_than_its_time"),
    ("hand-offs run at once without a cap", "core_decide.py",
     '            if sum(1 for t, _ in live.values() if t.is_alive()) >= PEER_HANDOFF_LIVE:\n', '            if False:\n',
     PEERS, "stay_bounded"),
    ("with federation off, a waiting answer never ends", "core_decide.py",
     '    n = 0\n    # one pass at a time', '    if getattr(desk, "peers", None) is None:\n        return 0\n    n = 0\n    # one pass at a time',
     PEERS, "federation_off"),
    # two changes of one object in one envelope
    ("a second change of an object in an envelope is stale", "core_desk.py",
     'if leaf["base_version"] != cur + before.get(vk, 0):', 'if leaf["base_version"] != cur:', REVIEW,
     "one_envelope or standing_stop"),
    ("leaves of other objects count for a version", "core_desk.py",
     "!= cur + before.get(vk, 0):", "!= cur + sum(before.values()):", REVIEW, "standing_stop"),
    ("a wrong version later in an envelope is left to the chains", "core_desk.py",
     "!= cur + before.get(vk, 0):", "!= cur and not before.get(vk):", REVIEW, "one_wrong_version"),
    ("a second approvers change of an object rides along", "core_desk.py",
     'if not decision and leaf["chain"] != "approvers" and', "if not decision and", REVIEW, "second_approvers"),
    ("a decision's envelope takes two changes of an object", "core_desk.py",
     'if not decision and leaf["chain"] != "approvers" and', 'if leaf["chain"] != "approvers" and', REVIEW,
     "takes_one_change"),
    ("desk-gate is sent the pending leaf with the nonce", "core_routes.py",
     'leaves=[i for i in checked["changes"] if i["leaf"]["op"] == "asker.nonce"])', 'leaves=checked["changes"])',
     REVIEW, "one_envelope"),
    ("desk-gate is sent a change it refuses beside a stop", "core_routes.py",
     """        D.queue_signed_for_gate(desk, b, leaves=[i for i in checked["changes"]
                                                 if i["leaf"]["op"] in ("stop.all", "heads.min")])
""", "        D.queue_signed_for_gate(desk, b)\n", REVIEW, "standing_stop"),
    # a person's move and a circle's save, each one signature
    ("a move is not taken in one envelope", "core_ops.py", '"circle.members", "statement.mark"', '"statement.mark"',
     REVIEW, "a_move or half_a_move"),
    ("a circle's save leaves its members out", "core_routes.py",
     '"policy.set3", "circle.members", "budgets.set"', '"policy.set3", "budgets.set"',
     REVIEW, "circles_save"),
    ("a circle's save takes another circle's members", "core_routes.py",
     'if i["leaf"]["body"].get("circle", i["leaf"]["body"].get("scope")) != req["params"]["id"]:', "if False:",
     REVIEW, "circles_save"),
    # circles are independent sets: someone added to a second circle is in both
    ("desk-core keeps a person in one circle only", "core_fold.py",
     "            v.person_circles.setdefault(p, []).append(cid)", "            v.person_circles[p] = [cid]", REVIEW,
     "second_circle"),
    ("the card names one circle for someone in two", "core_desk.py",
     '"circle": circles[0] if len(circles) == 1 else None', '"circle": circles[0] if circles else None', REVIEW,
     "second_circle"),
    ("the circles answer lists everyone in a circle as in several", "core_routes.py",
     "                        if len(cs := v.circles_of(p)) > 1],", "                        if (cs := v.circles_of(p))],",
     REVIEW, "second_circle"),
    # a list that shares nothing blocks, in desk-core too; an automatic answer's rows go through its circle alone
    # (review #265 round 2: the high, the medium, and the guards no test held)
    # since #292 a blocked card has no part, so it has none to widen: what keeps the widening off is the part-less card
    # review #265 round 3: someone blocked gets only the polite no, so no model reads them and nothing is urgent; the
    # owner's lists say who is blocked, and an accepted proposal takes no one blocked
    ("a circle's screen does not say who is blocked", "core_routes.py",
     '"blocked": _blocked_members(rel, members, cid),', '"blocked": [],', REVIEW, "lists_say_who"),
    ("a list that shares nothing says it blocks its own people", "core_routes.py",
     "            by = [c for c in rel.blocked_by(p) if c != circle]", "            by = rel.blocked_by(p)", REVIEW,
     "lists_say_who"),
    ("the people list does not say who is blocked", "core_routes.py", '"blocked": rel.blocked_by(pid),',
     '"blocked": [],', REVIEW, "lists_say_who"),
    ("to-dos name the first circle for someone in two", "desk_todo.py",
     '"circle": cs[0] if len(cs) == 1 else None', '"circle": cs[0] if cs else None', FIRST, "opened_the_invite"),
    ("desk-core appends a members list not of its shape", "core_desk.py",
     'if it["leaf"]["op"] == "circle.members" and TK.members_of(it["leaf"]["body"], it["leaf"]["obj"])[1] is None:',
     "if False:", REVIEW, "members_list_not_of_its_shape"),
    ("a hand-off's late outcome is dropped", "core_decide.py",
     '                n += _peer_outcome(desk, row, box, desk.clock())\n', '                n += 1\n', PEERS,
     "slower_than_its_time"),
    ("a failed peer hand-off is tried again on every tick", "core_decide.py",
     '    wait = min(PEER_RETRY_MS << min(row["tries"], 20), PEER_RETRY_MAX_MS)\n',
     '    wait = 0\n', PEERS, "fails_for_now"),
    ("a failed peer hand-off waits ever longer", "core_decide.py",
     'wait = min(PEER_RETRY_MS << min(row["tries"], 20), PEER_RETRY_MAX_MS)',
     'wait = PEER_RETRY_MS << min(row["tries"], 20)', PEERS, "whole_life"),
    ("a hung peers module holds the hand-off up", "core_decide.py",
     '    t.join(PEER_HANDOFF_S)\n', '    t.join()\n', PEERS, "slower_than_its_time"),
    ("a lost peer answer is marked done as if handed over", "core_decide.py",
     '                _peer_refused(desk, row, "lost")\n',
     '                desk.db.x("UPDATE peer_out SET done=1 WHERE id=?", row["id"])\n', PEERS, "lost"),
    ("an unknown refusal code is shown to the owner as it is", "core_routes.py",
     'w.get("peer.refused.other", "")', '"" + code', PEERS, "reason_has_a_word"),
    ("the scheduler never hands a left peer answer over", "core_sched.py",
     '    D.send_peer_answers(desk)                         # a peer answer', '    (desk)                         # a peer answer',
     PEERS, "sends_the_answer_once"),
    # automatic answers are unavailable until the sender signs the daily summary (core.py AUTO_ANSWERS)
    ("a hold is lifted without its person's lock", "core_decide.py",
     '    with desk.person_lock(r["person"]):              # never between a decision\'s checks and its writes\n'
     '        recs = desk.append(signed, checked)  ',
     '    if True:\n        recs = desk.append(signed, checked)  ', REVIEW, "lifted_while"),
    ("an approval-only op is spent twice", "core_routes.py",
     "            self._desk._replay_check(env, env[\"ts\"] + DECISION_VALID_MS)", "            pass", REVIEW,
     "spent_once"),
    ("desk-core trusts federation's co-signature", "core_desk.py",
     "            LP.check_peer_proof(self.state(),", "            (lambda *a: None)(self.state(),", REVIEW,
     "cosignature_itself"),
    # an undo is settled by desk-gate, and an answer's time is the one it drew (tests/circles_undo_kit.py runs both)
    # older than his own newest change: the answer waits for the signers, says so, and is no failed try
    ("an answer from no slice goes to and fro", "core_decide.py", 'json.dumps(new), r["id"])\n    if not go',
     """json.dumps({k: x for k, x in new.items() if k != "from"}), r["id"])\n    if not go""", REVIEW, "from_no_slice"),
    ("an answer waits for the wrong reader", "core_decide.py",
     "    return late if late and code == HEADS_MIN[0] else", "    return late if late else", REVIEW, "which_reader"),
    ("an answer with no time yet loses its copy", "core_decide.py",
     "state='queued' AND (slot_at IS NULL OR slot_at > ?)", "state='queued' AND slot_at > ?", REVIEW, None),
    ("a burst counts the asks not yet processed", "core_desk.py", "state NOT IN ('preview', 'new')",
     "state != 'preview'", CORE, "together"),
    ("a deleted trip stays a confirmed one", "core_fold.py", '        if b.get("deleted"):                 # deleted',
     "        if False:                            # deleted", CORE, "found_trip"),
    ("a found trip he said is not right is still listed", "core_routes.py",
     'for t in store.found_trips() if t["id"] not in v.trips_owned\n', "for t in store.found_trips() if True\n", CORE,
     "found_trip"),
    ("a found trip on days he denied is still listed", "core_routes.py",
     '            and not any(a <= t["to"] and b >= t["from"] for a, b in v.trip_spans)]', "            ]", CORE,
     "found_trip"),
    ("the days he denied are not folded", "core_fold.py",
     '            v.trip_spans.append((b["from"], b["to"]))', "            pass", CORE, "found_trip"),
    ("Settings list no found trip", "core_routes.py",
     '            + [{**{k: x for k, x in t.items() if k != "held"}, "sha": None,',
     '            + [] and [{**{k: x for k, x in t.items() if k != "held"}, "sha": None,', CORE, "found_trip"),
    ("a held found trip reads as told", "core_routes.py", '"state": "held" if t["held"] else "candidate",',
     '"state": "candidate",', CORE, "found_trip"),
    ("a stale list of found trips is read", "core_release.py",
     'o = s["obj"] if s is not None and self._fresh(s, self.day_head) else {}', 'o = s["obj"] if s is not None else {}',
     CORE, "found_trip"),
    ("an unsigned list of found trips is read", "core_release.py",
     's = self._signed(os.path.join("days", "found.json"), "day-signer", "found")',
     's = {"obj": json.load(open(os.path.join(self.dir, "days", "found.json")))["obj"]}', CORE, "found_trip"),
    ("a found trip's sources are read as they come", "core_release.py",
     ' \\\n                    and t["sources"] == [x for x in P.TRIP_SOURCES if x in t["sources"]]:', ":", CORE,
     "found_trip"),
    ("a found trip with no sources is listed", "core_release.py",
     ' and isinstance(t.get("sources"), list) and t["sources"] \\\n',
     ' and isinstance(t.get("sources"), list) \\\n', CORE, "found_trip"),
    ("Settings name no source of a found trip", "core_release.py", '"held": t["held"], "sources": list(t["sources"])}',
     '"held": t["held"], "sources": []}', CORE, "found_trip"),
    ("a person's summary counts no trips", "core_routes.py", '"released_trips": len(trips),', '"released_trips": 0,',
     CORE, "summary_counts"),
    ("the open directory drifts from the backup exclude", "proto.py", 'OPEN_DIR = "desk-open"',
     'OPEN_DIR = "core-open"', REVIEW, "backup_exclude"),
    ("desk-core writes beside the excluded directory", "core_desk.py", "os.path.join(circles_dir, P.OPEN_DIR)",
     'os.path.join(circles_dir, "core-open")', REVIEW, "phase_3_day or backup_exclude"),
    # §12 option B: who asked, in the proxy's signed parse, and desk-core's check of it
    # llm-proxy/ is not backed up: a start with no record serves nothing signed before it, and keeps when it began
    ("an empty record serves what was signed before the start", "llmproxy.py",
     '        if signed_at < self.floor:', "        if False:", LLM, "no_record"),
    ("every restart begins a new record", "llmproxy.py", '            with open(p, encoding="utf-8") as f:\n'
     '                at = json.load(f)["at"]', "            at = None", LLM, "kept_the_record"),
    ("the served hashes are kept for ever", "llmproxy.py", '                    if json.load(f)["at"] < cut:',
     "                    if False:", LLM, "survives_a_restart"),
    ("pruning forgets when the record began", "llmproxy.py", "            if n == SINCE:\n                continue\n",
     "", LLM, "survives_a_restart"),
    ("the parse names no asker", "llmproxy.py", '"asker": who["asker"], "cred_sha256"', '"asker": None, "cred_sha256"',
     LLM, "who_asked"),
    ("the parse names no credential", "llmproxy.py", '"cred_sha256": who["cred_sha256"],\n',
     '"cred_sha256": None,\n', LLM, "who_asked"),
    ("the parse's language is not the ask's", "llmproxy.py", '"ask_lang": ask["lang"], "ask_tz"',
     '"ask_lang": "en", "ask_tz"', LLM, "who_asked"),
    ("the parse's zone is not the ask's", "llmproxy.py", '"ask_tz": ask["tz"], "asked_at"', '"ask_tz": "UTC", "asked_at"',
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
    ("an owner-only ask goes to the parser", "core_desk.py",
     'if r is None or o is None or r["owner_only"] or o.get("parse")', 'if r is None or o is None or o.get("parse")',
     REVIEW, "owner_only_ask_is_never_parsed"),
    ("a waiting rotation's blob is served", "core_routes.py",
     'if x["cancelled"] is None and x["effective_ms"] <= desk.clock():', 'if x["cancelled"] is None:', RULES,
     "blob_in_force"),
    ("a cancelled rotation's blob is served", "core_routes.py",
     'if x["cancelled"] is None and x["effective_ms"] <= desk.clock():', 'if x["effective_ms"] <= desk.clock():', RULES,
     "blob_in_force"),
    ("the genesis's blob is served for good", "core_routes.py",
     'if x["cancelled"] is None and x["effective_ms"] <= desk.clock():', "if False:", RULES, "blob_in_force"),
    ("a cancelled rotation's blob is kept", "core_routes.py", "        for sha in gone - live: ", "        for sha in (): ",
     RULES, "blob_in_force"),
    ("a cancel throws away the blob in force", "core_routes.py", "        for sha in gone - live: ",
     "        for sha in gone | live: ", RULES, "blob_in_force"),
    ("the changes route remembers a widening", "core_routes.py",
     'if x["op"] == "policy.widen" and x["body"].get("void") is not True:', "if False:", REVIEW,
     "widening_only_to_void"),
    ("a decline sends desk-gate's close at once", "core_decide.py",
     '        if not link:\n            desk.drop_open(a)\n',
     '        if not link:\n            desk.drop_open(a)\n'
     '        desk.db.x("INSERT INTO outbound(item, at) VALUES(?, ?)", json.dumps({"type": "close", "ask": a}), 1)\n',
     CORE, "decline_is_quiet"),
    ("a declined card's text stays for good", "core_sched.py", "    D.close_declined(desk, now)\n", "", CORE,
     "decline_is_quiet"),
    ("a declined card goes at once", "core_decide.py", 'now - DECLINE_KEEP_MS, now):', "now, now):", CORE,
     "decline_is_quiet or tell_them_no"),
    ("a declined card is not listed", "core_routes.py", "a.state IN ('open', 'declined') OR", "a.state='open' OR",
     CORE, "decline_is_quiet"),
    ("no polite no after a decline", "core_decide.py",
     'if r["state"] == "declined" and sl.get("kind") == "refusal" and', 'if False and', CORE, "tell_them_no"),
    ("a declined card takes the draft", "core_decide.py",
     'if r["state"] == "declined" and sl.get("kind") == "refusal" and', 'if r["state"] == "declined" and', CORE,
     "tell_them_no"),
    ("a polite no long after the decline", "core_decide.py",
     '            and r["decided_at"] + DECLINE_KEEP_MS > desk.clock():', "            and True:", CORE,
     "decline_is_quiet"),
    ("a re-invite lifts a suspension", "core_fold.py", "            a.suspended = old.suspended", "            pass",
     REVIEW, "suspension_lasts"),
    ("a suspend without on suspends or lifts", "core_fold.py",
     'elif op == "asker.suspend" and isinstance(b.get("on"), bool):', 'elif op == "asker.suspend":', REVIEW,
     "suspension_lasts"),
    # the first-answer proof: the owner's newest signed send to this person, never a refusal, never another's
    # each entry point binds its own interface address only, answers --check, and reads only its SETTINGS
    ("a wildcard listen address is taken", "fdhttp.py", '    if host.strip("[]") in WILDCARDS or not port.isdigit():',
     "    if not port.isdigit():", ENTRY, "own"),
    ("--check passes with nothing listening", "fdhttp.py",
     '            return 0 if s.recv(16).startswith(b"HTTP/1.") else 1\n    except OSError:\n        return 1',
     '            return 0 if s.recv(16).startswith(b"HTTP/1.") else 1\n    except OSError:\n        return 0', ENTRY,
     "check"),
    ("desk-core's --check is happy with one listener of two", "core.py",
     "    return max(H.check_listener(host, port)", "    return min(H.check_listener(host, port)", ENTRY,
     "every_listener"),
    ("desk-llm's --check starts the server", "llm.py", '    if sys.argv[1:] == ["--check"]:\n        sys.exit(check())\n',
     "", ENTRY, "check_answers"),
    ("desk-core reads a setting around its table", "core.py", 'ttl_ms=int(s("ASK_TTL_DAYS")) * DAY_MS',
     'ttl_ms=int(__import__("os").environ.get("ASK_TTL_DAYS", "7")) * DAY_MS', ENTRY, "settings_table"),
    ("a setting in the proxy's table that nothing reads", "llmproxy.py",
     '        "PROXY_STATE": {"required": False,', '        "PROXY_STATES": {"required": False, "default": None},\n'
     '        "PROXY_STATE": {"required": False,', ENTRY, "settings_table"),
    # the digest groups cards by the shared table (frontdesk/vectors/digest_groups.json), one mutant per group
    ("a reason left out of the table", "vectors/digest_groups.json", '  "today": "review",\n', "", REVIEW,
     "one_digest_group"),
    # each automatic answer's summary row carries the owner-language preview of its card
    # check-in/auto/<ask>.json is {item, bind} exactly (PROTOCOL.md §10): the day signer refuses anything more
    # a passkey that may have been copied: fd-gate's exact report, flagged until revoked or invited again
    ("a report with another field is taken", "core_desk.py", 'if set(b) != {"type", "cred_sha256"} or ', "if ",
     REVIEW, "may_have_been_copied"),
    ("a malformed hash is taken", "core_desk.py",
     ' or not re.fullmatch(r"[0-9a-f]{64}", sha):\n            raise HttpError(400, "bad_cred_count"',
     ':\n            raise HttpError(400, "bad_cred_count"', REVIEW, "may_have_been_copied"),
    ("an unknown hash is flagged", "core_desk.py", '        if self.db.one("SELECT 1 FROM creds WHERE cred_sha=?", sha) and',
     "        if True and", REVIEW, "may_have_been_copied"),
    ("the copied device's line says nothing", "core_routes.py", 'w["line.device.copied" if cp else f"line.device.{s}"]',
     'w[f"line.device.{s}"]', REVIEW, "may_have_been_copied"),
    ("a revoke leaves the copied flag", "core_desk.py", '                    self.db.x("DELETE FROM copied WHERE cred_sha=?", c)',
     "                    pass", REVIEW, "may_have_been_copied or reinvite_clears"),
    ("a line under the card title names the person again", "vectors/words.json",
     '"ready.first_ask": "First question: check it before it goes"',
     '"ready.first_ask": "{person}\'s first question: check it before it goes"', REVIEW, "repeat_the_name"),
    ("a Russian widen row names the person", "vectors/words.json",
     '"widen.contour": "Делиться подробнее: ещё и из «{contour}»"', '"widen.contour": "{person}: ещё и из «{contour}»"',
     REVIEW, "repeat_the_name"),
    ("the suspended card names the person again", "vectors/words.json",
     '"ready.suspended": "Held: suspended"', '"ready.suspended": "Held: {person} is suspended"', REVIEW, "as_agreed"),
    # a suspension holds new answers and nothing else
    # a re-invite brings back no device the revoke cut off
    ("a revoke of the asker leaves its devices", "core_fold.py",
     '            for c in a.creds:\n                a.creds[c] = "revoked"', "            pass", REVIEW, "reinvite"),
    ("a device registered while revoked comes back", "core_fold.py",
     'a.creds[cred] = "revoked" if a.revoked else a.creds.get(cred, "pending")',
     'a.creds.setdefault(cred, "pending")', REVIEW, "reinvite"),
    ("a re-invite forgets the revoked devices", "core_fold.py", "            a.creds, a.nonces = old.creds, old.nonces",
     "            a.nonces = old.nonces", REVIEW, "reinvite"),
    # a cred_sha256 that is not 64 lowercase hex names no device (proto.cred_ok, PROTOCOL.md §4)
    ("a device record with no key hash folded", "core_fold.py", "        if not P.cred_ok(cred):   # names no device",
     "        if False:   # names no device", REVIEW, "names_no_device"),
    ("a revoke with no key hash taken as one device's", "core_fold.py",
     'if P.cred_ok(cred) and a.channel != "peer":', 'if cred and a.channel != "peer":', REVIEW, "names_no_device"),
    # the shared askers-fold vector (frontdesk/vectors/askers-fold.json) catches each fold rule on its own
    ("a person gets a second live link asker", "core_routes.py",
     '            if live.setdefault(body.get("person"), body.get("asker")) != body.get("asker"):',
     "            if False:", REVIEW, "one_live_link_asker"),
    ("the shared fold: a re-invite keeps the old invite token", "core_fold.py",
     "            a.creds, a.nonces = old.creds, old.nonces",
     "            a.creds, a.nonces, a.token_sha256 = old.creds, old.nonces, old.token_sha256", REVIEW,
     "shared_vector"),
    ("the shared fold: a re-invite lifts a suspension", "core_fold.py", "            a.suspended = old.suspended",
     "            pass", REVIEW, "shared_vector"),
    ("the shared fold: a suspend without on counts", "core_fold.py",
     'elif op == "asker.suspend" and isinstance(b.get("on"), bool):', 'elif op == "asker.suspend":', REVIEW,
     "shared_vector"),
    ("the shared fold: a device registered while revoked is pending", "core_fold.py",
     'a.creds[cred] = "revoked" if a.revoked else a.creds.get(cred, "pending")',
     'a.creds[cred] = a.creds.get(cred, "pending")', REVIEW, "shared_vector"),
    ("the shared fold: a confirm without a nonce confirms", "core_fold.py",
     'elif op == "asker.confirm" and a.creds.get(cred) == "nonce_sent":',
     'elif op == "asker.confirm" and a.creds.get(cred) in ("pending", "nonce_sent"):', REVIEW, "shared_vector"),
    ("the shared fold: a revoked device's nonce counts", "core_fold.py",
     'elif op == "asker.nonce" and a.creds.get(cred) in ("pending", "nonce_sent"):',
     'elif op == "asker.nonce" and cred in a.creds:', REVIEW, "shared_vector"),
    ("the shared fold: an invite under another asker's obj counts", "core_fold.py",
     '            if rec.leaf.get("obj") != aid:', "            if False:", REVIEW, "shared_vector"),
    ("the shared fold: a peer asker comes back fresh", "core_fold.py", "        if old is not None:                    ",
     '        if old is not None and op == "asker.invite":', REVIEW, "shared_vector"),
    ("the vectors write a revoke's obj in another form", "release_vectors.py",
     '("asker.revoke", None, {"asker": kim, "cred_sha256": c2})',
     '("asker.revoke", f"revoke:{kim}", {"asker": kim, "cred_sha256": c2})', REVIEW, "obj_desk_core_writes"),
    ("the vectors write a suspend's obj in another form", "release_vectors.py",
     '("asker.suspend", None, {"asker": kim, "on": True})),\n        ("a suspend record whose',
     '("asker.suspend", f"suspend:{kim}", {"asker": kim, "on": True})),\n        ("a suspend record whose', REVIEW,
     "obj_desk_core_writes"),
    ("the shared fold: a re-invite forgets the devices", "core_fold.py",
     "            a.creds, a.nonces = old.creds, old.nonces", "            a.nonces = old.nonces", REVIEW,
     "shared_vector"),
    ("the shared fold: a record signed in a batch counts", "core_fold.py", "            if not rec.in_batch:  ",
     "            if True:  ", REVIEW, "shared_vector"),
    ("the shared fold: a device under two askers counts for both", "core_fold.py", "        if len(named) > 1:",
     "        if False:", REVIEW, "shared_vector or second_asker"),
    ("the shared fold: a device under two askers is cut off for one only", "core_fold.py",
     "            for other in named:", "            for other in [aid]:", REVIEW, "shared_vector"),
    ("the shared fold: a peer keeps working after a device revoke", "core_fold.py",
     '        if P.cred_ok(cred) and a.channel != "peer":', "        if P.cred_ok(cred):", PEERS, "device_revoke_on_a_peer"),
    ("the proxy takes a device named under a second asker", "core_fold.py", "        if len(named) > 1:",
     "        if False:", LLM, "second_asker"),
    ("desk-core signs a device revoke for a peer asker", "core_routes.py",
     '        if a is not None and a.channel == "peer" and checked["changes"][0]["leaf"]["body"].get("cred_sha256"):',
     "        if False:", PEERS, "device_revoke_on_a_peer"),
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
    ("the fingerprint over the raw genesis", "proto.py",
     "    return hx(dcbor(genesis_committed(dcbor_decode(genesis_bytes))))", "    return hx(genesis_bytes)", REVIEW,
     "committed_genesis or shared_vector"),
    ("the committed genesis keeps its time", "proto.py", 'if k not in ("ts", "salt")}', 'if k not in ("salt",)}',
     REVIEW, "committed_genesis"),
    ("the genesis time committed unsalted", "proto.py", 'hx(dcbor({"salt": g["salt"], "ts": g["ts"]}))',
     'hx(dcbor({"ts": g["ts"]}))', REVIEW, "committed_genesis or shared_vector"),
    ("the chains start from the raw genesis", "chains.py", "    gh = P.fingerprint(graw)", "    gh = P.hx(graw)", REVIEW,
     "committed_genesis or without_when"),
    # counted words: every CLDR form of their language and no other, no bare key, the map's own language; the rules
    ("a ru counted word without its few", "core_words.json", '  "summary.line#few": "Автоматически ушло {n} ответа",\n',
     "", CORE, "plural_form"),
    ("a bare counted key", "core_words.json", '  "sendReady#one": "Send {n} ready",',
     '  "sendReady": "Send {n} ready",\n  "sendReady#one": "Send {n} ready",', CORE, "plural_form"),
    ("an en counted word with a form en lacks", "core_words.json",
     '  "summary.line#one": "{n} answer went automatically",',
     '  "summary.line#few": "{n} answers went automatically",\n'
     '  "summary.line#one": "{n} answer went automatically",', CORE, "plural_form"),
    ("the ru words say they are en", "core_words.json", '  "lang": "ru",', '  "lang": "en",', CORE, "plural_form"),
    ("an app word with a bare count", "vectors/words.json",
     '"risk.told_changed#one": "{n} day changed since {person} was last told",',
     '"risk.told_changed": "{n} day changed since {person} was last told",\n'
     '   "risk.told_changed#one": "{n} day changed since {person} was last told",', CORE, "plural_form"),
    ("an app word without its ru many", "vectors/words.json",
     '   "risk.told_changed#many": "{person}: {n} дней изменились с последнего сообщения",\n', "", CORE,
     "plural_form"),
    ("the app's ru words say they are en", "vectors/words.json", '"lang": "ru"', '"lang": "en"', CORE, "plural_form"),
    ("a ru word guesses the gender", "vectors/words.json", '"risk.first_ask": "{person}: первый ответ"',
     '"risk.first_ask": "{person} получил(а) первый ответ"', CORE, "plural_form"),
    ("a ru word says Suslik in Latin", "core_words.json", '"suggestion.from.nothing": "Это написал Суслик"',
     '"suggestion.from.nothing": "Это написал Suslik"', CORE, "plural_form"),
    ("the pause says release again", "core_words.json", '"stopAll": "Pause all answers"',
     '"stopAll": "Stop all release"', REVIEW, "as_agreed"),
    ("a ru word declines a name", "core_words.json", '"asker.from_owner": "Отправитель: {owner}"',
     '"asker.from_owner": "От {owner}"', CORE, "plural_form"),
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
    ("the replay key is the signature's bytes", "assertion.py",
     "    return hashlib.sha256(ad + hashlib.sha256(cdj).digest()).hexdigest()", "    return hashlib.sha256(sig).hexdigest()",
     REVIEW, "signature_encoding"),
    ("an assertion from the future is taken", "assertion.py", '            raise AssertionError_("future")',
     "            pass", REVIEW, "future"),
    # with_pending: a substitute reading and a widening
    ("a polite no is recorded as told", "core_decide.py", '    if kind == "refusal":\n        return []\n', "", REVIEW,
     "polite"),
    ("a group decision may name any roots", "core_decide.py",
     '        want["members"] = [(desk.read_open(ask_id) or {}).get("peer")]',
     '        want["members"] = sl["to"]["members"]', PEERS, "peers_module"),
    # the federation module takes an answer once per decision commitment (core_routes.mount_peers)
    ("a repeated answer is handed to federation again", "peers.py",
     '        if done and done[0]["taken"]:\n', "        if False:\n", FED, "taken_once"),
    ("an attempt counts as sent", "peers.py", '        if done and done[0]["taken"]:\n', "        if done:\n", FED,
     "reply_was_lost or never_arrived"),
    ("a refusal after a lost attempt counts as sent", "peers.py",
     "        return fed().call(method, path, body, timeout)\n    except FedError as e:\n",
     "        return fed().call(method, path, body, timeout)\n    except FedError as e:\n"
     '        if e.status == 403 and path == "/v1/send":\n            return {}\n', FED, "never_arrived"),
    ("a lost hand-off goes again as a new frame", "peers.py",
     'frame_id = done[0]["frame"] if done else os.urandom(16).hex()', "frame_id = os.urandom(16).hex()", FED,
     "reply_was_lost"),
    ("the audit refuses the peers module's entries", "core_db.py",
     '"peer.invite", "peer.ask.sent", "peer.answer.sent", "peer.answer", ', "", PEERS,
     "makes_an_invite or ask_and_its_answer or federations_time"),
    ("federation's seconds are read as milliseconds", "peers.py", "return seconds * 1000 if", "return seconds if", PEERS,
     "ask_and_its_answer or federations_time"),
    ("one item desk-core fails on holds back the rest", "peers.py",
     "        except Exception:                                 # its message may hold a peer's words: never logged\n"
     "            now = _now_ms()\n", "        except ZeroDivisionError:\n            now = _now_ms()\n", FED, "holds_back"),
    ("an item set aside is never tried again", "peers.py", "    _retry_parked(ctx, s)\n", "", FED, "holds_back"),
    ("an item set aside stays for ever", "peers.py",
     '        self.x("DELETE FROM open.parked WHERE at < ?", now_ms - OPEN_KEEP_MS)\n', "", FED, "fourteen"),
    ("an answer needs no decision commitment", "peers.py",
     "    if not isinstance(c, str) or not C_RE.fullmatch(c):", "    if False:", FED, "commitment"),
    # desk-core's own checks
    ("a replayed assertion is taken", "core_desk.py", 'if db.one("SELECT 1 FROM replay WHERE key=?", rkey):',
     "if False:", CORE, None),
    ("a decision on a stale card passes", "core_decide.py", 'if lc is None or lc[2] != sl["card_sha256"]:',
     "if lc is None:", CORE, None),
    # the genesis
    ("a bundle under another secret is taken", "genesis.py",
     'if not isinstance(bundle.get("hmac"), str) or not hmac.compare_digest(P.genesis_mac(secret, bundle), '
     'bundle["hmac"]):', "if False:", GEN, None),
    ("a bundle with other component keys is taken", "genesis.py", '    if bundle["components"] != components:',
     "    if False:", GEN, None),
    ("a recovery blob of another hash is taken", "genesis.py", ' or P.hx(blob) != bundle["blob_sha256"]', "", GEN,
     None),
    ("the app path runs on a linux server", "genesis.py", "    return origin in APP_ORIGINS or enrol == ENROL_APP\n",
     "    return True\n", GEN, None),
    # one tap on a self-hosted server: CIRCLES_ENROL=app, written on the host only (genesis.app_path)
    ("any CIRCLES_ENROL opens the app path", "genesis.py", " or enrol == ENROL_APP\n", " or bool(enrol)\n", GEN,
     "without_the_setting"),
    ("CIRCLES_ENROL=terminal leaves a cloud server's app path open", "genesis.py",
     "    if enrol == ENROL_TERMINAL:\n        return False\n", "", GEN, "terminal_closes_the_app_path"),
    ("the app path's POST skips the path", "genesis.py", '    if st["path"] == "app":\n', "    if True:\n", GEN,
     "without_the_setting"),
    ("a second POST on the app path is not refused as set up", "genesis.py",
     "    if anchored(d):\n        raise _anchored_refusal(d)\n", "    if False:\n        raise _anchored_refusal(d)\n",
     GEN, "one_tap_and_the_anchor_once"),
    ("the app path hands out a secret where it is set up", "genesis.py", "    if anchored(d):\n        return {**base, **_done(d)}\n",
     "    if False:\n        return {**base, **_done(d)}\n", GEN, "one_tap_and_the_anchor_once"),
    ("a set-up server says no number", "genesis.py", "    if anchored(d):\n        return {**base, **_done(d)}\n",
     '    if anchored(d):\n        return {**base, "state": "done"}\n', GEN, "hear_that_number"),
    ("a refused second bundle hears no number", "genesis.py",
     '                        **{k: v for k, v in _done(d).items() if k != "state"})', ")", GEN, "hear_that_number"),
    ("the slower of two bundles hears no number", "genesis.py", "                raise _anchored_refusal(d) from None\n",
     "                raise\n", GEN, "hear_that_number"),
    ("an open login in the terminal does not come first", "genesis.py",
     "    app = app_path(origin, enrol) and not _terminal_open(session, now)\n", "    app = app_path(origin, enrol)\n", GEN,
     "answered_before_the_app_path"),
    ("a login killed long ago blocks the app path for good", "genesis.py",
     'state in ("received", "confirmed") and end + WRITE_AGE_MS / 1000 > now)', 'state in ("received", "confirmed"))',
     GEN, "answered_before_the_app_path"),
    ("circles-setup reads no CIRCLES_ENROL", "circles_setup.py", "call(circles, TERMINAL, *args, enrol=enrol)",
     'call(circles, TERMINAL, *args, enrol="")', GEN, "circles_setup_serves"),
    ("circles-enrol ends before circles is set up", "circles_setup.py", "        while not G.anchored(circles):\n",
     "        while False:\n", GEN, "circles_enrol_lives"),
    ("circles-enrol serves where circles is set up", "circles_setup.py",
     "    if app and (not G.app_path(TERMINAL, enrol) or G.anchored(circles)):\n",
     "    if app and not G.app_path(TERMINAL, enrol):\n", GEN, "serves_nothing"),
    ("circles-enrol serves without the setting", "circles_setup.py",
     "    if app and (not G.app_path(TERMINAL, enrol) or G.anchored(circles)):\n", "    if app and G.anchored(circles):\n",
     GEN, "serves_nothing"),
    ("circles-setup lives only until set up, also for a reset", "circles_setup.py", "    if app:                    # until",
     "    if True:                   # until", GEN, "circles_enrol_lives"),
    ("a reset leaves the app path a moment", "genesis.py",
     '    CH.write_atomic(os.path.join(d, "enrol", "session.json"), json.dumps(session).encode())\n    if reset or stopped:\n'
     '        stamp = start_over(d)\n',
     '    if reset or stopped:\n        stamp = start_over(d)\n'
     '        CH.write_atomic(os.path.join(d, "enrol", "session.json"), json.dumps(session).encode())\n'
     '    else:\n        CH.write_atomic(os.path.join(d, "enrol", "session.json"), json.dumps(session).encode())\n'
     '    if reset or stopped:\n', GEN, "no_moment"),
    ("a login waits on past another genesis", "genesis.py", "            if anchored(d):                    # another",
     "            if False:                          # another", GEN, "another_genesis"),
    ("status reads no environment", "genesis.py",
     '        return status(d, os.environ.get("SETUP_ORIGIN", "linux"), os.environ.get("CIRCLES_ENROL", ""))',
     '        return status(d, "linux", "")', GEN, "from_its_environment"),
    ("a second genesis replaces the first", "genesis.py", '            os.link(tmp, os.path.join(a, "genesis.cbor"))',
     '            os.replace(tmp, os.path.join(a, "genesis.cbor")); open(tmp, "wb").close()', GEN, None),
    ("a second writer replaces the blob", "genesis.py", '    finally:\n        os.unlink(tmp)\n',
     '    finally:\n        CH.write_atomic(os.path.join(a, "recovery-blob.cbor"), blob)\n        os.unlink(tmp)\n',
     GEN, None),
    ("a set-up leaves the first-use secret", "genesis.py", "    _drop_tofu(d)\n    CH.write_atomic", "    CH.write_atomic",
     GEN, "first_use_secret"),
    ("a look that loses the race leaves a fresh first-use secret", "genesis.py",
     "            if anchored(d):\n                _drop_tofu(d)\n                return {**base, **_done(d)}\n", "", GEN,
     "two_requests_meet"),
    ("the terminal writes without the owner's yes", "genesis.py",
     'if ask("Is it the same on the app? Type yes to finish: ").strip().lower() != "yes":', "if False:", GEN, None),
    # contour names (op contour.name): the owner's one Confirm of the parts Suslik found
    ("a contour list without its signed names", "core_routes.py", '"name_sha": v.contour_names.get(k)}', '"name_sha": None}',
     CORE, "contour_name"),
    ("a signed contour name is not folded", "core_fold.py",
     '        v.contour_names[b.get("contour")] = b.get("name_sha")', "        pass", CORE, "contour_name"),
    ("the first contour name wins", "core_fold.py", '        v.contour_names[b.get("contour")] = b.get("name_sha")',
     '        v.contour_names.setdefault(b.get("contour"), b.get("name_sha"))', CORE, "rename"),
    ("a contour name's text is not asked for", "core_ops.py", '                  "contour.name": "name_sha",\n', "",
     CORE, "contour_name_with_a_wrong_hash"),
    ("any contour can be named", "core_desk.py", '            if b["contour"] not in live:', "            if False:", CORE,
     "live_contour"),
    ("a deleted contour can be named", "core_desk.py", 'for c in known if not c.get("deleted")}', "for c in known}", CORE,
     "live_contour"),
    ("the contours signed with the names do not count", "core_desk.py",
     '            if it["leaf"]["op"] == "contours.set":\n                known', '            if False:\n                known',
     CORE, "one_confirm or contour_name"),
    ("a blank contour name is taken", "core_desk.py", "            if not _shows(text):", "            if False:", CORE,
     "shows_nothing"),
    ("a hidden character shows", "core_desk.py", ' and not CN._is("default_ignorable", ord(ch))', "", CORE,
     "shows_nothing"),
    ("a contour.name with another field", "core_desk.py",
     'if set(b) != {"contour", "name_sha"} or not isinstance(h, str):', "if not isinstance(h, str):", CORE, "two_fields"),
    ("a contour.name without a hash", "core_desk.py", 'if set(b) != {"contour", "name_sha"} or not isinstance(h, str):',
     'if set(b) != {"contour", "name_sha"}:', CORE, "two_fields"),
    ("the generic route refuses contour names", "core_ops.py", '"calendar.classify", "calendar.seen", "contour.name"})',
     '"calendar.classify", "calendar.seen"})', CORE, "one_confirm"),
    # cards that wait for his rows or his name, or whose flag statement ends (Desk.redraft_waiting)
    # his days: drafted only from the day signer's statement for this very question (tests/test_frontdesk_core.py)
    # a circle's one signed Save (core_routes.py)
    ("a new circle's save may name no circle or several", "core_routes.py",
     "        if len(named) != 1:", "        if False:", TICKS, "names_exactly_one_circle"),
    # the signed Blocked marker (ticks.blocks): an older record keeps it, and the old form never carries it
    ("an older Blocked record stops blocking", "ticks.py", '    if op in ("policy.set3", "policy.set2"):',
     '    if op == "policy.set3":', TICKS, "old_blocked_record_keeps_blocking"),
    ("desk-core appends a policy.set carrying the marker", "core_routes.py",
     '        if any(i["leaf"]["op"] == "policy.set" and "blocked" in (i["leaf"]["body"] or {}) for i in checked["changes"]):',
     "        if False:", TICKS, "with_the_marker_is_refused"),
    ("an old-form record carrying the marker does not block", "ticks.py",
     '        return shares_nothing(op, body) or isinstance(body, dict) and "blocked" in body',
     "        return shares_nothing(op, body)", TICKS, "with_the_marker_is_refused"),
    ("desk-core drops the old form's marker", "core_fold.py",
     '                       **({"blocked": b["blocked"]} if "blocked" in b else {})}', "                       }", TICKS,
     "with_the_marker_is_refused"),
    ("desk-core misses the Blocked marker", "ticks.py",
     '        return isinstance(body, dict) and "blocked" in body', "        return False", FIRST,
     "blocks_by_the_signed_marker"),
    # the to-dos above the cards (desk_todo.py): a phone to confirm, someone in no circle who asked
    # CIRCLES-RULES S8: whatever he signs for a phone he has not confirmed, desk-core takes none of it
    ("desk-core queues an answer to a phone he has not confirmed", "core_decide.py",
     '    if not group and unconfirmed(desk.view(), r):\n        return res("refused", "unconfirmed")',
     '    if False:\n        return res("refused", "unconfirmed")', FIRST, "no_answer_of_any_kind_is_taken"),
    ("a phone named and sent its code counts as confirmed", "core_desk.py",
     '    return a is not None and not a.revoked and a.creds.get(r["cred_sha"]) not in ("confirmed", "revoked")',
     '    return a is not None and not a.revoked and a.creds.get(r["cred_sha"]) not in ("confirmed", "revoked",'
     ' "nonce_sent")', FIRST, "no_answer_of_any_kind_is_taken"),
    ("a person in no circle's question is a card", "core_desk.py",
     '    if not in_a_circle(v, r["person"]):\n        return "circle"', '    if False:\n        return "circle"', FIRST,
     "their_question_waits"),
    ("the open list shows what waits on him as cards", "core_routes.py",
     '            if x["state"] == "open" and TD.waiting(v, x):', "            if False:", FIRST, "question_waits"),
    ("the digest counts what waits on him", "core_decide.py", "        if TD.waiting(v, c):", "        if False:", FIRST,
     "question_waits"),
    ("desk-gate's held count left out", "desk_todo.py", '            n = (gate["n"] if gate else 0) + here["n"]',
     '            n = here["n"]', FIRST, "what_desk_gate_holds"),
    ("a confirmed phone is a to-do", "desk_todo.py", 'if state in ("confirmed", "revoked")', 'if state in ("revoked",)',
     FIRST, "once_confirmed"),
    ("a revoked phone is a to-do", "desk_todo.py", 'if state in ("confirmed", "revoked")', 'if state in ("confirmed",)',
     FIRST, "once_confirmed"),
    ("a phone from before a whole revoke is a to-do", "desk_todo.py", ' or x["at"] <= cut', "", FIRST, "whole_revoke"),
    ("one device's revoke cuts off every phone before it", "desk_todo.py",
     '                and not isinstance(rec.body.get("cred_sha256"), str):', "                :", FIRST,
     "once_confirmed"),
    ("a copied passkey is offered to confirm", "desk_todo.py",
     ' \\\n                    or desk.db.one("SELECT 1 FROM copied WHERE cred_sha=?", x["cred_sha"]):', ":", FIRST,
     "once_confirmed"),
    ("a revoked asker's phones are to-dos", "desk_todo.py", '        if a.revoked or a.channel != "link":',
     '        if a.channel != "link":', FIRST, "whole_revoke"),
    ("no line for a phone that holds nothing", "desk_todo.py",
     'PL.counted(w, "confirm.line", n) if n else w["confirm.line.none"]', 'PL.counted(w, "confirm.line", n)', FIRST,
     "what_desk_gate_holds"),
    ("a held count of any size", "core_desk.py", " or not 0 <= n <= HELD_MAX:", ":", FIRST, "four_fields"),
    ("a held count of a bool", "core_desk.py", " or isinstance(n, bool) or", " or", FIRST, "four_fields"),
    ("a held count for another asker's phone", "core_desk.py",
     '"SELECT 1 FROM creds WHERE cred_sha=? AND asker=?", sha, asker', '"SELECT 1 FROM creds WHERE cred_sha=?", sha', FIRST,
     "four_fields"),
    ("a zero held count kept", "core_desk.py", "        if n:\n            self.db.x(\"INSERT OR REPLACE INTO held_asks",
     "        if True:\n            self.db.x(\"INSERT OR REPLACE INTO held_asks", FIRST, "what_desk_gate_holds"),
    ("asked for the first time though asked before", "desk_todo.py",
     "    if desk.db.one(\"SELECT 1 FROM asks WHERE person=? AND received_at < ? AND state != 'preview'\", person, since):",
     "    if False:", FIRST, "first_only"),
    ("asked for the first time though invited before what desk-core keeps", "desk_todo.py",
     "    return bool(born) and min(born) >= desk.clock() - desk.audit_days * DAY_MS", "    return True", FIRST,
     "first_only"),
    ("placing moves someone already in a circle", "desk_todo.py", "        if in_a_circle(v, person):",
     "        if False:", FIRST, "alone_to_a_circle"),
    ("placing drops the circle's others", "desk_todo.py", "sorted(map(str, people)) != sorted(before + [person])",
     "person not in people", FIRST, "alone_to_a_circle"),
    ("placing takes a deleted circle", "desk_todo.py", '            if c is None or c.get("deleted"):',
     "            if c is None:", FIRST, "deleted_circle"),
    ("placing checks only the first circle's list", "desk_todo.py", "        for circle, body in zip(circles, bodies):",
     "        for circle, body in zip(circles[:1], bodies[:1]):", FIRST, "alone_to_a_circle"),
    ("placing someone nobody knows", "desk_todo.py",
     "        if person not in v.people and person not in {a.person for a in v.askers.values()}:", "        if False:",
     FIRST, "alone_to_a_circle"),
    ("two circles of one name both ready-made", "desk_todo.py",
     "    return {rid: cs[0] for rid, cs in found.items() if len(cs) == 1}",
     "    return {rid: cs[0] for rid, cs in found.items()}", FIRST, "ready_made"),
    ("a circle named in Russian not read", "desk_todo.py", 'for lang in t["words"]}', 'for lang in ("en",)}', FIRST,
     "ready_made"),
    ("a waiting question drafted", "core_desk.py", "            and waiting(v if v is not None else self.view(), r) is None",
     "            and True", FIRST, "no_model"),
    ("placing not checked again as it is applied", "desk_todo.py", "    out = desk.apply(b, checked, recheck=rules)",
     "    out = desk.apply(b, checked)", FIRST, "checked_again"),
    ("the closed list has to-dos", "core_routes.py", '"to_confirm": TD.to_confirm(desk, v, w) if state == "open" else [],',
     '"to_confirm": TD.to_confirm(desk, v, w),', FIRST, "closed_list"),
]


def copy_tree(tmp_path):
    shutil.copytree(FD, tmp_path / "frontdesk", ignore=shutil.ignore_patterns("__pycache__"))
    os.makedirs(tmp_path / "tests", exist_ok=True)
    os.makedirs(tmp_path / "scripts", exist_ok=True)
    shutil.copy(ROOT / "scripts" / "qr_text.py", tmp_path / "scripts" / "qr_text.py")     # the genesis draws its QR
    os.makedirs(tmp_path / "graph-tools", exist_ok=True)                                 # desk-export's one rule
    shutil.copy(ROOT / "graph-tools" / "contours.py", tmp_path / "graph-tools" / "contours.py")
    os.makedirs(tmp_path / "connectors" / "platform" / "circles", exist_ok=True)          # the backup exclude test
    shutil.copy(ROOT / "connectors" / "platform" / "circles" / "connector.json",
                tmp_path / "connectors" / "platform" / "circles" / "connector.json")
    for k in KITS:
        shutil.copy(ROOT / "tests" / k, tmp_path / "tests" / k)


def run_copy(tmp_path, tests, k=None, only=()):
    """That test file on the copy: the tests -k selects, or just the functions named in `only`."""
    shutil.copy(ROOT / "tests" / tests, tmp_path / "tests" / tests)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env.update(PYTHONPATH=str(tmp_path / "frontdesk"), PYTHONDONTWRITEBYTECODE="1",
               PEOPLE_REGISTRY_CODE=str(ROOT / "openclaw" / "skills" / "people-registry"))   # desk-export's names
    sel = " and ".join(f"({x})" for x in (k, SELECT.get(tests)) if x)
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--rootdir",
                           str(tmp_path), "-c", os.devnull, *(["-k", sel] if sel else []),
                           *([f"{tmp_path / 'tests' / tests}::{t}" for t in only] or [str(tmp_path / "tests" / tests)])],
                          cwd=tmp_path, env=env, capture_output=True, text=True, timeout=900)


# The control runs, by part file: (a test file, which group of its tests, how many groups). A whole file is one run,
# except the review file: one run of it took 206 s alone on CI's box and 488 s at a load of 90, past the 300 s
# pytest.ini gives a test, so its tests are dealt to REVIEW_GROUPS runs, every REVIEW_GROUPS-th one to each.
REVIEW_GROUPS = 8
CONTROLS = (((CORE, 0, 1),), ((PEERS, 0, 1),), ((GEN, 0, 1),),
            ((REVIEW, 2, REVIEW_GROUPS), (REVIEW, 3, REVIEW_GROUPS),
             (REVIEW, 4, REVIEW_GROUPS), (REVIEW, 5, REVIEW_GROUPS)),
            ((ENTRY, 0, 1), (REVIEW, 6, REVIEW_GROUPS), (REVIEW, 7, REVIEW_GROUPS)),
            ((RULES, 0, 1), (FED, 0, 1), (DEVICES, 0, 1), (TICKS, 0, 1), (FIRST, 0, 1)),
            ((REVIEW, 0, REVIEW_GROUPS), (REVIEW, 1, REVIEW_GROUPS)))
# mutants per test, run side by side, each in its own copy and its own pytest process, and dealt with the control
# runs to PARTS files (this one, test_frontdesk_core_mutants_2.py, ...), whole files being what CI deals to its
# shards: one after another in one file, the list outgrew a shard's 20 minutes (tests/test_frontdesk_gate_mutants.py
# likewise). Each file holds the control runs of its row in CONTROLS. The three with no mutants (NO_MUTANTS) hold the
# core file's run and three of the review file's groups, so every part stays under scripts/ci-local's 300 s a step.
CHUNK = 8
CHUNKS = [MUTANTS[i:i + CHUNK] for i in range(0, len(MUTANTS), CHUNK)]
PARTS = len(CONTROLS)
NO_MUTANTS = (0, 3, 6)
_LIGHT = [i for i in range(PARTS) if i not in NO_MUTANTS]


def part(i: int) -> list:
    """The chunks of the i-th file: dealt in turn to the files whose control run is light, so each gets mutants from
    every part of the table."""
    return [pytest.param(c, id=f"{c}: {CHUNKS[c][0][0]}") for c in range(len(CHUNKS)) if _LIGHT[c % len(_LIGHT)] == i]


def unbroken(i: int) -> list:
    """The control runs of the i-th file: the unbroken copy passes that test file, or that group of its tests."""
    return [pytest.param(c, id=c[0] if c[2] == 1 else f"{c[0]} {c[1] + 1} of {c[2]}") for c in CONTROLS[i]]


def group(tests, g, n) -> list:
    """The g-th of n groups of a file's tests, by name: every n-th one, so that slow neighbours go to different ones."""
    tree = ast.parse((ROOT / "tests" / tests).read_text(encoding="utf-8"))
    return [f.name for f in tree.body if isinstance(f, ast.FunctionDef) and f.name.startswith("test_")][g::n]


def _workers(n: int) -> int:
    return max(1, min(8, usable_cpus(), n))         # the CPUs this job has, never the host's count


def _mutate_and_run(dest: Path, mutant) -> tuple[str, int, str]:
    """('count', n, '') when the text is not in its file exactly once; else ('ran', caught, output tail)."""
    what, file, text, repl, tests, k = mutant
    dest.mkdir()
    copy_tree(dest)
    path = dest / "frontdesk" / file
    src = path.read_text(encoding="utf-8")
    if src.count(text) != 1:
        return "count", src.count(text), ""
    path.write_text(src.replace(text, repl), encoding="utf-8")
    r = run_copy(dest, tests, k)
    shutil.rmtree(dest, ignore_errors=True)
    return "ran", int(r.returncode == 1 and " failed" in r.stdout), r.stdout[-2000:]


def test_mutant_names_are_unique():
    assert len({m[0] for m in MUTANTS}) == len(MUTANTS)


def unbroken_passes(tmp_path, control):
    tests, g, n = control
    copy_tree(tmp_path)
    r = run_copy(tmp_path, tests, only=group(tests, g, n) if n > 1 else ())
    assert r.returncode == 0, r.stdout[-3000:]


@pytest.mark.parametrize("tests", unbroken(0))
def test_the_unbroken_copy_passes(tmp_path, tests):
    unbroken_passes(tmp_path, tests)


def test_every_chunk_is_in_exactly_one_part():
    import glob
    dealt = sorted(p.values[0] for i in range(PARTS) for p in part(i))
    assert dealt == list(range(len(CHUNKS)))
    assert not any(part(i) for i in NO_MUTANTS)
    here = os.path.dirname(os.path.abspath(__file__))
    files = sorted(os.path.basename(f) for f in glob.glob(os.path.join(here, "test_frontdesk_core_mutants*.py")))
    assert files == ["test_frontdesk_core_mutants.py"] + [f"test_frontdesk_core_mutants_{i + 1}.py"
                                                          for i in range(1, PARTS)]
    for i, f in enumerate(files[1:], 1):
        with open(os.path.join(here, f), encoding="utf-8") as fh:
            text = fh.read()
            assert f"C.part({i})" in text and f"C.unbroken({i})" in text, f


def test_the_control_runs_cover_every_test_of_their_files_exactly_once():
    """Every file the mutants are caught by (but the model proxy's, which has no control run) has all of its groups, each
    once; and the groups hold every test pytest itself collects from that file, none left out and none twice."""
    runs = [p.values[0] for i in range(PARTS) for p in unbroken(i)]
    files = {t for t, _, _ in runs}
    assert {m[4] for m in MUTANTS} - files == {LLM}
    for t in files:
        (n,) = {c[2] for c in runs if c[0] == t}
        assert sorted(c[1] for c in runs if c[0] == t) == list(range(n)), t
        if n > 1:
            assert t not in SELECT                         # a group is named, so a -k filter would not be seen here
            env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")} | {"PYTHONDONTWRITEBYTECODE": "1"}
            r = subprocess.run([sys.executable, "-m", "pytest", "-q", "--collect-only", "-p", "no:cacheprovider",
                                f"tests/{t}"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
            collected = {x.split("::")[1].split("[")[0] for x in r.stdout.splitlines() if "::" in x}
            assert r.returncode == 0 and collected, r.stdout[-2000:]
            assert sorted(x for g in range(n) for x in group(t, g, n)) == sorted(collected), t


def catch(tmp_path, chunk):
    mutants = CHUNKS[chunk]
    with ThreadPoolExecutor(max_workers=_workers(len(mutants))) as ex:
        got = list(ex.map(lambda im: _mutate_and_run(tmp_path / f"m{im[0]}", im[1]), enumerate(mutants)))
    miscounted = [f"{m[0]} ({m[1]}: {n} times)" for m, (kind, n, _) in zip(mutants, got) if kind != "ran"]
    survived = [f"{m[0]}\n{out}" for m, (kind, caught, out) in zip(mutants, got) if kind == "ran" and not caught]
    assert not miscounted, "the mutant's text is not in its file exactly once: " + "; ".join(miscounted)
    assert not survived, "no test caught: " + "\n\n".join(survived)


@pytest.mark.parametrize("chunk", part(0))
def test_mutants_are_caught(tmp_path, chunk):
    catch(tmp_path, chunk)
