# SPDX-License-Identifier: AGPL-3.0-only
"""Every guard of desk-gate and its passkey checks can fail: each mutant breaks one rule in a copy of frontdesk/, and
tests/test_frontdesk_gate.py (for phase 3's automatic answers, tests/test_frontdesk_gate_auto.py; for the refusal notice,
tests/test_frontdesk_gate_refused.py) must then fail (the
circles design, jagajaga/suslik#94, §16.1 "Release", §16.3 "Passkeys and the page" and "Timing")."""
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
FILES = ("proto.py", "chains.py", "compkey.py", "devices.py", "webauthn.py", "gate.py")
KIT = ("frontdesk_kit.py", "gate_kit.py")
# what copy_tree copies besides the tests, for the CI planner (scripts/ci-changes.py MUTANT_TARGETS); each part file
# says it again, a literal the planner's test reads
COPIED = ("frontdesk/", "tests/gate_kit.py", "tests/frontdesk_kit.py", "stack/public/asker-edge.Caddyfile",
          "connectors/", "config/instance_settings.py")
TESTS = "test_frontdesk_gate.py"

# (what breaks, file, text, replacement)
MUTANTS = [
    ("desk-gate starts without an asker host", "gate.py", "    if problem:                                        # the",
     "    if False:                                          # the"),
    ("an asker host with a scheme or path", "gate.py",
     "    if not HOST_RE.match(host) or dns_name(host) != host:\n        return (",
     "    if not host.replace('.', ''):\n        return ("),
    ("a host taken as it comes", "gate.py", '        host = host if not asker_host_problem(env) else ""', "        pass"),
    ("an origin from elsewhere", "gate.py", '                   rp_id=host, origin=f"https://{host}" if host else "",',
     '                   rp_id=host, origin=env.get("DESK_ASKER_ORIGIN") or f"https://{host}",'),
    ("a passkey from another origin", "webauthn.py", '    if cd.get("origin") != origin:', "    if False:"),
    ("a suspension revokes", "gate.py",
     '(v.suspended_askers.add if b["on"] else v.suspended_askers.discard)(asker)',
     '(v.revoked_askers.add if b["on"] else v.revoked_askers.discard)(asker)'),
    ("a suspended asker's answers go out", "gate.py",
     "        if asker in v.suspended_askers:\n            raise Refuse(\"suspended\")\n", ""),
    ("a suspend with no boolean on taken as one", "gate.py",
     '            if isinstance(b.get("on"), bool):\n                (v.suspended_askers.add if b["on"] else',
     '            if True:\n                (v.suspended_askers.add if b.get("on") is not False else'),
    ("an unconfirmed device reads every device's asks", "gate.py",
     'mine = "" if (sess["asker"], sess.get("cred")) in self.view().confirmed else " AND cred=?"', 'mine = ""'),
    ("a confirmed device reads only its own", "gate.py",
     'mine = "" if (sess["asker"], sess.get("cred")) in self.view().confirmed else " AND cred=?"', 'mine = " AND cred=?"'),
    ("a confirm with no nonce before it", "gate.py",
     'if op == "asker.confirm" and v.nonces.get(cred, (None,))[0] == asker:', 'if op == "asker.confirm":'),
    ("a stray pending lifted by a re-invite", "gate.py",
     "                if asker in v.revoked_askers:\n                    v.revoked_creds.add(cred)", "                pass"),
    ("devices named before a revoke brought back by a re-invite", "gate.py",
     "                v.revoked_creds |= creds_of.get(asker, set())\n", ""),
    ("devices the gate registered before a revoke brought back", "gate.py",
     "        if registered * 1000 <= v.revoked_at.get(asker, -1):", "        if False:"),
    ("a re-invite lifts a revoke whatever their order", "gate.py", ' and invited > n["ts"]', ""),
    ("a lifted revoke brings back the devices it cut off", "gate.py", ' and registered > n["at"]', ""),
    ("an invite used up by a revoked asker", "gate.py", "        if self.narrowed_out(inv[\"asker\"], cred):",
     "        if False:"),
    ("an older store never gains the narrowings' time", "gate.py",
     '        if "ts" not in {r[1] for r in self.db.execute("PRAGMA table_info(narrow)")}:', "        if False:"),
    ("strangers' challenges in the askers' table", "gate.py",
     "        table = self._open_challenges if kind in OPEN_KINDS else self._challenges",
     "        table = self._challenges"),
    ("the open challenges unbounded", "gate.py", "            if table is self._open_challenges:",
     "            if False:"),
    ("the newest open challenge pushed out", "gate.py",
     "while len(table) >= OPEN_CHALLENGES:\n                    del table[next(iter(table))]",
     "while len(table) >= OPEN_CHALLENGES:\n                    table.popitem()"),
    ("a busy table answers nothing", "gate.py",
     '            return getattr(self, "_r_" + name)(sess, body, t0)\n        except Refuse as r:',
     '            return getattr(self, "_r_" + name)(sess, body, t0)\n        except KeyError as r:'),
    ("the approvers doc for strangers", "gate.py",
     '("GET", "/v1/approvers"): ("session", "approvers"),', '("GET", "/v1/approvers"): ("open", "approvers"),'),
    ("the raw genesis served, its times with it", "gate.py",
     "        genesis = P.dcbor(P.genesis_committed(v.state.genesis))", "        genesis = P.dcbor(v.state.genesis)"),
    ("the record files served as they are", "gate.py",
     "                records.append(P.b64u(P.dcbor(CH.committed(P.dcbor_decode(f.read())))))",
     "                records.append(P.b64u(f.read()))"),
    ("a passkey for another RP ID", "webauthn.py",
     '    if ad["rp_id_hash"] != hashlib.sha256(rp_id.encode("ascii")).digest():', "    if False:"),
    ("no user verification", "webauthn.py", '    if not ad["flags"] & FLAG_UV:', "    if False:"),
    ("not ES256", "webauthn.py", "cose.get(3) != COSE_ES256 or ", ""),
    ("another challenge", "webauthn.py", '    if cd.get("challenge") != P.b64u(challenge):', "    if False:"),
    ("an assertion's signature unchecked", "webauthn.py",
     "        pub.verify(signature_der, msg, ec.ECDSA(hashes.SHA256()))", "        pass"),
    ("a used invite again", "gate.py",
     '        if self.store.one("SELECT 1 FROM invites_used WHERE token_sha256=?", (h,)):', "        if False:"),
    ("an expired invite", "gate.py", ' or inv["expires_ms"] < self.clock() * 1000 \\', " \\"),
    ("a challenge used twice", "gate.py", "            c = (self._open_challenges if kind in OPEN_KINDS else self._challenges).pop(nonce, None)",
     "            c = (self._open_challenges if kind in OPEN_KINDS else self._challenges).get(nonce)"),
    ("another device's assertion", "gate.py", ' or a.get("cred") != sess["cred_id"]:', ":"),
    ("an ask id desk-core refuses", "gate.py", '    return "ak_" + base64.b32encode(secrets.token_bytes(10)).decode("ascii")',
     '    return "ak_" + secrets.token_hex(12)'),
    ("a register item naming the key hash", "gate.py", '"asker": inv["asker"], "cred": cid,',
     '"asker": inv["asker"], "cred": cred,'),
    ("a bare outbound item taken", "gate.py",
     '                item = entry.get("item") if isinstance(entry, dict) and set(entry) == {"cursor", "item"} else None',
     '                item = entry.get("item", entry) if isinstance(entry, dict) else None'),
    ("a question over the limit", "gate.py", "        if len(text) > MAX_TEXT:", "        if False:"),
    ("the holding reply at once", "gate.py", "            time.sleep(wait)", "            pass"),
    ("a close at a fixed time", "gate.py", "            close_at = now + self.cfg.ask_ttl_s + self.rand.uniform(0, SLOT_S)",
     "            close_at = now + self.cfg.ask_ttl_s"),
    ("stop.all ignored", "gate.py",
     '        if any(n["body"].get("on") is not False for n in self.narrowings("stop.all")):', "        if False:"),
    ("a revoked asker answered", "gate.py",
     '        if self.cut_off(v, asker, cred):\n            raise Refuse("revoked")',
     '        if False:\n            raise Refuse("revoked")'),
    ("undo ignored", "gate.py",
     "        if self.undone(item, v):", "        if False:"),
    ("a key revoked since signs", "gate.py",
     "        if not v.state.key_valid(key) or key in self.narrow_revoked_keys() or key in self.narrow_suspended_keys():\n"
     '            raise Refuse("key")                        # valid',
     '        if False:\n            raise Refuse("key")                        # valid'),
    ("a decision's signature unchecked", "gate.py",
     '            if not P.verify_leaf(env, part["leaf"], part.get("index"), part.get("path"), sig, pub):',
     "            if False:"),
    ("a sender leaf for another page leaf", "gate.py",
     '        if sl.get("page_leaf") != P.leaf_hash(pl).hex() or sl.get("ask") != item.get("ask"):',
     "        if False:"),
    ("an answer to another ask", "gate.py",
     '        if pl.get("ask_sha256") != ask_h or sl.get("ask_sha256") != ask_h:', "        if False:"),
    ("another recipient", "gate.py",
     '        if to.get("channel") != "link" or to.get("asker") != asker or to.get("person") != v.persons.get(asker) \\\n'
     '                or sl.get("to") != pl.get("to"):', "        if False:"),
    ("a body the owner did not sign", "gate.py",
     '        if not isinstance(text, str) or body_sha256(text) != page["leaf"].get("body_sha256"):', "        if False:"),
    ("sender and page leaves binding other bodies", "gate.py",
     '        if sl.get("body_sha256") != pl.get("body_sha256"):', "        if False:"),
    ("an older slice after heads.min", "gate.py",
     "            if any(pos[c].get(heads.get(c), -1) < pos[c][head] for c, head in wants):", "            if False:"),
    ("any op on the narrowing path", "gate.py", ' or (ops and leaf.get("op") not in ops)', ""),
    ("a switch turned on by the narrowing path", "gate.py",
     '            if leaf["op"] == "auto_switch.set" and leaf["body"].get("on") is not False:', "            if False:"),
    ("a push host the setting does not name", "gate.py",
     "                not u.hostname or not host_matches(u.hostname, self.cfg.push_hosts):",
     "                not u.hostname:"),
    ("the senders' check is only advice", "gate.py", "    if res is True:", "    if True:"),
    ("a query in the log", "gate.py", '        log(f"{method} {route} {status}', '        log(f"{method} {self.path} {status}'),
    ("no nosniff", "gate.py", '        self.send_header("X-Content-Type-Options", "nosniff")\n', ""),
    ("an answer held for a slot", "gate.py", "self._deliver(item, v, asker, now, now, {**page",
     "self._deliver(item, v, asker, now, now + SLOT_S, {**page"),
    ("an answer left for the next tick", "gate.py", "                    g.release_due()      # an answer",
     "                    pass                 # an answer"),
    ("released without marks", "gate.py", "        return v.state is None or not v.marks_ok or self.standing(v).held",
     "        return v.state is None or self.standing(v).held"),
    ("an answer after the close", "gate.py", "        if self.clock() >= close_at:\n            raise Refuse(\"closed\")",
     "        if False:\n            raise Refuse(\"closed\")"),
]

# phase 3's automatic answers: caught by tests/test_frontdesk_gate_auto.py
AUTO = "test_frontdesk_gate_auto.py"
MUTANTS += [(what, file, text, repl, AUTO) for what, file, text, repl in [
    ("a decision the sender calls automatic", "gate.py", '        if _field(res, "auto") is True:', "        if False:"),
    ("the module sender without the device", "gate.py", '"cred": cred, ', ""),
    ("the senders' check over every chain", "gate.py", "asks=asks,\n                                   chains=GATE_CHAINS)",
     "asks=asks)"),
    ("an automatic answer at a slot", "gate.py", "self._deliver(item, v, asker, now, moment, answer,",
     "self._deliver(item, v, asker, now, now + SLOT_S, answer,"),
    ("a switch off in the chain", "gate.py", "            if newest.get(key) is not rec or key in off:",
     "            if key in off:"),
    ("a switch off on the direct path", "gate.py", "            if newest.get(key) is not rec or key in off:",
     "            if newest.get(key) is not rec:"),
    ("a switch that is off", "gate.py", 'rec.body.get("on") is not True:', 'rec.body.get("on") is False:'),
    ("switches of two circles", "gate.py", "        if len(circles) != 1:", "        if not circles:"),
    ("any minute", "gate.py", "        if not isinstance(at, int) or isinstance(at, bool) or at % 60_000:",
     "        if not isinstance(at, int):"),
    ("a moment far from the clock", "gate.py", "        if not now - RELEASE_LATE_S <= t <= now + RELEASE_AHEAD_S:",
     "        if False:"),
    ("a moment too soon after the ask", "gate.py", "        if t < received + MIN_AFTER_ASK_S:", "        if False:"),
    ("unbounded moments", "gate.py", "        if at not in recent and len(recent) >= MAX_MOMENTS_PER_DAY:",
     "        if False:"),
    ("moments never kept", "gate.py", '                self.store.q("INSERT OR IGNORE INTO moments(at) VALUES(?)", (pin,))',
     "                pass"),
    ("automatic without the sender's word", "gate.py", '        if _field(res, "auto") is not True:', "        if False:"),
    ("an empty automatic body", "gate.py", "        if not isinstance(text, str) or not text:",
     "        if not isinstance(text, str):"),
    ("narrowings skipped for automatic answers", "gate.py",
     "        self.check_narrowed(item, v, asker, cred)\n        switches", "        switches"),
    ("heads.min skipped for automatic answers", "gate.py",
     '        self.check_heads_min(item, v)\n        row = self.store.one("SELECT ask FROM asks',
     '        row = self.store.one("SELECT ask FROM asks'),
    ("the manifest to the page", "gate.py", ' else [_signed_part(r) for r in item.get("rows") or []],\n',
     ' else [_signed_part(r) for r in item.get("rows") or []], "manifest": item.get("manifest"),\n'),
]]
REFUSED = "test_frontdesk_gate_refused.py"
MUTANTS += [(what, file, text, repl, REFUSED) for what, file, text, repl in [
    ("no refusal notice", "gate.py",
     '                    log(f"outbound refused: {r.why}")\n                    self.notify_refused(item, r)',
     '                    log(f"outbound refused: {r.why}")'),
    ("a second copy of a stored answer refused", "gate.py",
     '                if r.why != "answered" or c is None or self._stored(ask) != c:\n', "                if True:\n"),
    ("another decision's answer dropped in silence", "gate.py",
     'if r.why != "answered" or c is None or self._stored(ask) != c:', 'if r.why != "answered":'),
    ("any refusal of a stored answer dropped in silence", "gate.py",
     'if r.why != "answered" or c is None or self._stored(ask) != c:', "if self._stored(ask) is None:"),
    ("a refusal that names no decision", "gate.py",
     '"ask": ask, "C": c, "code": notice_code(r)', '"ask": ask, "code": notice_code(r)'),
    ("a time that names no decision", "gate.py",
     '"ask": ask_id, "C": P.item_commitment(item),\n', '"ask": ask_id,\n'),
    ("an undo that names no decision", "gate.py",
     '"ask": ask_id, "C": c}', '"ask": ask_id}'),
    ("a notice for an item that is not an answer", "gate.py",
     '        ask = item.get("ask") if isinstance(item, dict) and item.get("type") in ("answer", "auto") else None',
     '        ask = item.get("ask") if isinstance(item, dict) else None'),
    ("a notice without the senders' code", "gate.py",
     '            raise Refuse("sender refused", by="sender", code=code if isinstance(code, str) else "refused")',
     '            raise Refuse("sender refused", by="sender", code="refused")'),
    ("a code in any form", "gate.py",
     '    return code if isinstance(code, str) and NOTICE_CODE_RE.fullmatch(code) else "refused"', "    return code"),
    ("a gate reason that reads as the senders' code", "gate.py", '("gate_" + re.sub(', '("" + re.sub('),
    ("a failing senders' check as the gate's", "gate.py",
     '            raise Refuse(f"sender: {type(e).__name__}", by="sender", code="error") from e',
     '            raise Refuse(f"sender: {type(e).__name__}") from e'),
    ("every notice as the gate's", "gate.py", '    code = r.code if r.by == "sender" else (',
     '    code = None if r.by == "sender" else ('),
    ("an item desk-core can never take holds the queue", "gate.py", '            if took == "refused":',
     "            if False:"),
    ("desk-core failing taken as a refusal", "gate.py",
     "        if r is not None and 400 <= r[0] < 500 and r[0] not in (408, 429):",
     "        if r is not None and r[0] >= 400:"),
    ("desk-core busy taken as a refusal", "gate.py", " and r[0] not in (408, 429):", ":"),
]]
SLOT = "test_frontdesk_gate_slot.py"
MUTANTS += [(what, file, text, repl, SLOT) for what, file, text, repl in [
    ("no second check at the slot", "gate.py", "                self._recheck(kind, item, ctx, now, v)",
     "                pass"),
    ("a key removed on the direct path signs", "gate.py",
     "        if not v.state.key_valid(key) or key in self.narrow_revoked_keys() or key in self.narrow_suspended_keys():",
     "        if not v.state.key_valid(key) or key in self.narrow_suspended_keys():"),
    ("the slot never comes", "gate.py", "        self.release_due()\n        self.view() ", "        self.view() "),
    ("an answer shows before its slot let it go", "gate.py", "if delivered and deliver_at <= now and not held:",
     "if delivered and deliver_at <= now:"),
    ("the gate's own checks skipped at the slot", "gate.py",
     "        self.check_gate_side(item, v, asker, cred, ask_h)\n        self._senders_check(item, v, now, recheck=ctx)",
     "        self._senders_check(item, v, now, recheck=ctx)"),
    ("the switches not checked again at a release moment", "gate.py",
     "            self.check_narrowed(item, v, asker, cred)\n            self.auto_switches(item, v)\n"
     "            self.check_heads_min(item, v)\n            received",
     "            self.check_narrowed(item, v, asker, cred)\n            self.check_heads_min(item, v)\n"
     "            received"),
    ("taken back but still counted", "gate.py",
     '            self.store.q("DELETE FROM ledger WHERE ask=?", (ask_id,))\n'
     '            self.store.q("DELETE FROM pending WHERE ask=?", (ask_id,))\n            delta = ctx.get("delta")',
     '            self.store.q("DELETE FROM pending WHERE ask=?", (ask_id,))\n            delta = ctx.get("delta")'),
    ("taken back but still in the senders' ledger", "gate.py",
     '            if delta and self.store.kv("sender_ledger"):', "            if False:"),
    ("an answer checked at its slot against itself", "gate.py",
     '(item.get("ask") if recheck is not None else None,)', "(None,)"),
    ("two clocks take one answer back twice", "gate.py",
     "        with self._slot_lock:\n            return self._release_due()", "        return self._release_due()"),
    ("chains that cannot be read refuse at the slot", "gate.py",
     "            if self.waits(v):\n                break",
     "            if False:\n                break"),
    ("desk-core never told an answer went", "gate.py",
     '                self.enqueue("sent", {"type": "sent", "ask": ask_id, "C": P.item_commitment(item)})\n', ""),
    ("taken back at the slot without the notice in the same transaction", "gate.py",
     "                with self.store.tx():            # taken back and desk-core told, or neither\n"
     "                    self._take_back(ask_id, ctx)\n                    self.notify_refused(item, r)",
     "                self._take_back(ask_id, ctx)\n                self.notify_refused(item, r)"),
    ("no notice for a slot's refusal", "gate.py",
     "                    self._take_back(ask_id, ctx)\n                    self.notify_refused(item, r)",
     "                    self._take_back(ask_id, ctx)"),
]]
OUTBOUND = "test_frontdesk_gate_outbound.py"
MUTANTS += [(what, file, text, repl, OUTBOUND) for what, file, text, repl in [
    ("the cursor moves before the item is handled", "gate.py",
     "                    self.handle_outbound(item)\n",
     "                    self._ack_outbound()\n                    self.handle_outbound(item)\n"),
    ("an answer stored outside one transaction", "gate.py", "        with self.store.tx():                   # the answer",
     "        with self.store.lock:                   # the answer"),
    ("the cursor not moved with the stored answer", "gate.py",
     "            self._ack_outbound()\n            if pin is not None:", "            if pin is not None:"),
    ("the notice and the cursor apart", "gate.py",
     '"code": notice_code(r)})\n                self._ack_outbound()', '"code": notice_code(r)})'),
    ("a failing database taken as a bad item", "gate.py", "                except sqlite3.Error:\n                    raise\n",
     ""),
    ("a failing item passed in silence", "gate.py", '                    self.notify_refused(item, Refuse("failed"))',
     "                    pass"),
    ("transactions that do not nest", "gate.py", "            if self._depth:", "            if False:"),
    ("the outbound cursor kept only at the end of a round", "gate.py",
     '            self.store.set_kv("outbound_cursor", str(c))', "            pass"),
    ("the cursor left short of desk-core's", "gate.py", '            self.store.set_kv("outbound_cursor", str(new_cursor))',
     "            pass"),
]]
PUSH = "test_frontdesk_gate_push_hosts.py"
MUTANTS += [(what, file, text, repl, PUSH) for what, file, text, repl in [
    ("a wildcard over any depth", "gate.py", "            if dot and label and rest == p[2:]:",
     "            if host.endswith(p[1:]):"),
    ("a wildcard without its dot", "gate.py", "            if dot and label and rest == p[2:]:",
     "            if host.endswith(p[2:]) and host != p[2:]:"),
    ("a wildcard over the apex", "gate.py", "            if dot and label and rest == p[2:]:",
     "            if (dot and label and rest == p[2:]) or host == p[2:]:"),
    ("a comma read as a separator", "gate.py",
     '    if "," in raw:\n        raise ValueError("DESK_PUSH_HOSTS separates its hosts with spaces, not commas")',
     '    raw = raw.replace(",", " ")'),
    ("an IP address as a host name", "gate.py", " or not labels[-1][0].isalpha():", ":"),
    ("an IP address as the asker host", "gate.py", "    if not HOST_RE.match(host) or dns_name(host) != host:",
     "    if not HOST_RE.match(host):"),
    ("desk-gate starting on a malformed push list", "gate.py",
     "    problem = asker_host_problem() or push_hosts_problem()", "    problem = asker_host_problem()"),
]]
BIND = "test_frontdesk_gate_bind.py"
MUTANTS += [(what, file, text, repl, BIND) for what, file, text, repl in [
    ("no binding check at the fetch", "gate.py",
     "        self.check_bind(item, v, asker, cred, ask_h, received, meta)\n", ""),
    ("no binding check at the release moment", "gate.py",
     '            self.check_bind(item, v, asker, cred, ask_h, received, ctx.get("meta") or {})\n', ""),
    ("only desk-core's signature verified", "gate.py",
     '        for signer, sig in ((BIND_SIGNER, b["sig"]), (AUTO_COSIGNER, c["sig"])):',
     '        for signer, sig in ((BIND_SIGNER, b["sig"]),):'),
    ("a card's signature taken as a binding", "gate.py",
     "P.component_verify(pub, signer, BIND_KIND, o, sig):",
     '(P.component_verify(pub, signer, BIND_KIND, o, sig) or P.component_verify(pub, signer, "card", o, sig)):'),
    ("the cosig's signer unchecked", "gate.py", ' or c["by"] != AUTO_COSIGNER:', ":"),
    ("the bound obj's shape unchecked", "gate.py", " or set(o) != P.BIND_FIELDS or", " or"),
    ("the bound obj's version unchecked", "gate.py", ' o.get("v") != 1 or', ""),
    ("the bound obj's kind unchecked", "gate.py", ' or o.get("k") != "auto":', ":"),
    ("the bound ask unchecked", "gate.py", '        if o.get("ask") != item.get("ask") or o.get("ask_sha256")',
     '        if o.get("ask_sha256")'),
    ("the bound ask hash unchecked", "gate.py", ' or o.get("ask_sha256") != ask_h or', " or"),
    ("the bound asker unchecked", "gate.py", 'or to.get("channel") != "link" or to.get("asker") != asker \\\n',
     'or to.get("channel") != "link" \\\n'),
    ("the bound channel unchecked", "gate.py", ' or to.get("channel") != "link"', ""),
    ("the binding's time unchecked", "gate.py", " or not int(received * 1000) <= o[\"at\"] <= slot:", ":"),
    ("the bound text unchecked", "gate.py",
     '        if P.dhash({"text": text}) != item["bind"]["obj"]["body_sha256"]:', "        if False:"),
    ("the parse's asker unchecked", "gate.py", ' or parse.get("asker") != asker', ""),
    ("the parse's key unchecked", "gate.py", ' or parse.get("cred_sha256") != cred', ""),
    ("the parse's lang unchecked", "gate.py", ' or parse.get("ask_lang") != meta.get("lang")', ""),
    ("the parse's tz unchecked", "gate.py", ' or parse.get("ask_tz") != meta.get("tz")', ""),
    ("the ask's lang and tz not kept for the release moment", "gate.py", '            ctx["meta"] = meta', "            pass"),
]]
ACCESS = "test_frontdesk_gate_access.py"
MUTANTS += [(what, file, text, repl, ACCESS) for what, file, text, repl in [
    ("matrix: an unconfirmed device reads its asker's every ask", "gate.py",
     'mine = "" if (sess["asker"], sess.get("cred")) in self.view().confirmed else " AND cred=?"', 'mine = ""'),
    ("matrix: a pending device read as confirmed", "gate.py",
     'mine = "" if (sess["asker"], sess.get("cred")) in self.view().confirmed else " AND cred=?"',
     'mine = "" if sess.get("cred") in self.view().known_creds else " AND cred=?"'),
    ("matrix: a device cut off keeps its session", "gate.py",
     "        if cred is None or v.state is None or self.cut_off(v, row[0], cred[0]) \\",
     "        if cred is None or v.state is None \\"),
    ("matrix: another asker's asks read", "gate.py", '"id IN (SELECT ask FROM pending), unnamed, failed FROM asks WHERE asker=?" + mine',
     '"id IN (SELECT ask FROM pending), unnamed, failed FROM asks WHERE (asker=? OR 1)" + mine'),
    ("matrix: the session's asker and device taken from the body", "gate.py",
     '    def _r_ask(self, sess, body, t0) -> int:\n        g = self.gate\n',
     '    def _r_ask(self, sess, body, t0) -> int:\n        g = self.gate\n'
     '        sess = {**sess, "asker": body.get("asker", sess["asker"])}\n'),
    ("matrix: a session route opened to strangers", "gate.py", '("GET", "/v1/asks"): ("session", "asks"),',
     '("GET", "/v1/asks"): ("open", "asks"),'),
    ("matrix: a confirmed device still served its nonce", "gate.py",
     '        if (sess["asker"], sess["cred"]) in self.view().confirmed:\n            return None\n', ""),
    ("matrix: nonces relayed under an old genesis kept", "gate.py",
     '                self.store.q("DELETE FROM nonces")\n', ""),
    ("matrix: another device's nonce served", "gate.py",
     '"SELECT page FROM nonces WHERE cred=? AND asker=?", (sess["cred"], sess["asker"])',
     '"SELECT page FROM nonces WHERE asker=? OR cred=?", (sess["asker"], sess["cred"])'),
    ("a revoked device's push kept (askers chain)", "gate.py", "        self.drop_cut_off_push(v)\n\n", "\n"),
    ("a revoked device's push kept (narrowing path)", "gate.py",
     "            if v.state is not None:\n                self.drop_cut_off_push(v)\n", ""),
    ("a code-ready notice to every device of the asker", "gate.py",
     '            self.notify(b["asker"], cred=b["cred_sha256"])', '            self.notify(b["asker"])'),
    ("a stranger's body left unread on the connection", "gate.py",
     '        data = self._take_body()\n        body = self._json(data) if method == "POST" else None\n'
     '        entry = ROUTES.get((method, route))\n',
     '        entry = ROUTES.get((method, route))\n        data = b""\n'
     '        if entry is not None and (entry[0] == "open" or g.session(self._cookie())):\n'
     '            data = self._take_body()\n'
     '        body = self._json(data) if method == "POST" else None\n'),
    ("desk-gate's 429 unlike the edge's", "gate.py", '            self._send(429, {"error": "rate"})',
     '            self._send(429, {"error": "slow down"})'),
]]
LEDGER = "test_frontdesk_gate_ledger.py"
MUTANTS += [(what, file, text, repl, SLOT) for what, file, text, repl in [
    ("an answer stored for a slot after its ask closes", "gate.py",
     '        if deliver_at >= self.store.one("SELECT close_at FROM asks WHERE id=?", (ask_id,))[0]:',
     "        if False:"),
    ("an answer released at a slot after its ask closed", "gate.py", "        if now >= close_at:", "        if False:"),
]]
MUTANTS += [(what, file, text, repl, LEDGER) for what, file, text, repl in [
    ("an undo leaves the senders' record of the answer", "gate.py",
     "            self._take_back(ask_id, json.loads(row[1]))\n",
     '            self.store.q("UPDATE asks SET delivered=0, deliver_at=NULL WHERE id=?", (ask_id,))\n'),
    ("a fetch's ledger not held from read to write", "gate.py",
     "        with self.store.lock:\n            return self._module_sender(item, st, now_ms, None)",
     "        if True:\n            return self._module_sender(item, st, now_ms, None)"),
    ("a fetch the gate refused left in the senders' ledger", "gate.py",
     "                self._snd.cursor = None\n                self._forget_fetch()", "                self._snd.cursor = None"),
    ("a count one record started taken back whole", "gate.py",
     "                if _count(x) and _count(cur[f].get(k)) and cur[f][k] > x:", "                if False:"),
]]
FOLD = "test_frontdesk_gate_askers_fold.py"
MUTANTS += [(what, file, text, repl, FOLD) for what, file, text, repl in [
    ("a confirm with no nonce sent confirms", "gate.py",
     '                if op == "asker.confirm" and v.nonces.get(cred, (None,))[0] == asker:',
     '                if op == "asker.confirm":'),
    ("a re-invite leaves the asker revoked", "gate.py",
     "            v.revoked_askers.discard(asker)             # a re-invite", "            pass  #"),
    ("a device registered while its asker is revoked is let in", "gate.py",
     "                    v.revoked_creds.add(cred)           # named while", "                    pass  #"),
    ("a whole-asker revoke leaves its devices", "gate.py",
     "                v.revoked_creds |= creds_of.get(asker, set())\n                v.revoked_at", "                v.revoked_at"),
    ("a suspend record with no boolean `on` read by its truth", "gate.py",
     '            if isinstance(b.get("on"), bool):\n                (v.suspended_askers.add if b["on"] else',
     '            if True:\n                (v.suspended_askers.add if b.get("on") else'),
    ("an invite whose obj is another asker taken", "gate.py",
     "            if rec.leaf.get(\"obj\") != asker:\n                continue", "            if False:\n                continue"),
    ("a repeated asker.peer lifts the suspension", "gate.py",
     "            v.revoked_askers.discard(asker)\n            peers.add(asker)\n",
     "            v.revoked_askers.discard(asker)\n            v.suspended_askers.discard(asker)\n            peers.add(asker)\n"),
    ("a repeated asker.peer leaves a whole-asker revoke", "gate.py",
     "# and no link of hers from before opens anything\n            v.revoked_askers.discard(asker)\n            peers.add(asker)",
     "# and no link of hers from before opens anything\n            peers.add(asker)"),
    ("a peer asker unknown to the fold", "gate.py",
     '        asker = rec.leaf.get("obj") if op == "asker.peer" else b.get("asker")', '        asker = b.get("asker")'),
    ("a re-invite lifts the suspension", "gate.py",
     "            v.revoked_askers.discard(asker)             # a re-invite",
     "            v.suspended_askers.discard(asker)\n            v.revoked_askers.discard(asker)             # a re-invite"),
]]
CHECKS = "test_frontdesk_gate_checks.py"
RESET = "test_frontdesk_gate_reset.py"
BATCH = "test_frontdesk_gate_batch.py"
REMOVED = "test_frontdesk_gate_removed.py"
MUTANTS += [(what, file, text, repl, REMOVED) for what, file, text, repl in [
    ("removed: what it signs on holds nothing", "gate.py", "lifted), bool(late) or any(", "lifted), any("),
    ("removed: a head the chain does not have holds nothing", "gate.py",
     "bool(late) or any(min(after.values()) < 0 for after, _, _ in still),", "bool(late),"),
    ("removed: holds for good", "gate.py", "a is None or a.revoked_at is not None or \\", "a is None or \\"),
    ("removed: a waiting removal holds for good", "gate.py",
     '(st.suspended(n["key"]) or self._cancelled(n, st))', "self._cancelled(n, st)"),
    ("removed: a waiting removal is taken as in the chain", "gate.py", '(n["waits"] and (st.suspended(', '(n["waits"] or (st.suspended('),
    ("removed: a waiting one may not narrow", "gate.py",
     'and not (removal["waits"] and CH.narrows(c, rec.op, rec.body)):', "and True:"),
    ("removed: one removed at once may still narrow", "gate.py",
     'not (removal["waits"] and CH.narrows(', "not (True and CH.narrows("),
    ("removed: a device it added is free", "gate.py",
     "                    keys |= {a.key for a in st.approvers.values() if a.added[0] == rec.seq}", "                    pass"),
    ("removed: all it ever signed counts as after", "gate.py", "st.records[c][max(after[c], 0):]", "st.records[c]"),
    ("removed: the record the removal saw counts as after", "gate.py", "max(after[c], 0):]", "max(after[c] - 1, 0):]"),
    ("removed: the first record after it is missed", "gate.py", "max(after[c], 0):]", "max(after[c], 0) + 1:]"),
    ("removed: it lifts stops and its own removal", "gate.py",
     'if not any(h not in lifted and signer in keys and seq > after["release"]', "if not any(False"),
    ("removed: its lifts from before count no more", "gate.py", ' and seq > after["release"]', ""),
    ("removed: one brought back lifts nothing", "gate.py", "any(h not in lifted and signer in keys", "any(signer in keys"),
    ("removed: nobody else lifts", "gate.py", "not any(h not in lifted and signer in keys and", "not any(h not in lifted and"),
    ("removed: a lifted removal holds on", "gate.py", "for h, x in open_.items() if h not in lifted]", "for h, x in open_.items()]"),
    ("removed: its invite opens", "gate.py", ' \\\n                or inv["asker"] in self.standing(v).askers:', ":"),
    ("removed: whom it invited signs in", "gate.py",
     "        if self.cut_off(v, asker, cred) or asker in self.standing(v).askers:", "        if self.cut_off(v, asker, cred):"),
    ("removed: whom it invited stays signed in", "gate.py", " \\\n                or row[0] in self.standing(v).askers:", ":"),
    ("removed: fetched while it holds", "gate.py", "        if self.waits(self.view()):\n            return 0 ",
     "        if not self.view().marks_ok:\n            return 0 "),
    ("removed: taken while it holds", "gate.py", '        if self.waits(v):\n            raise Refuse("chains")',
     '        if v.state is None or not v.marks_ok:\n            raise Refuse("chains")'),
    ("removed: released while it holds", "gate.py", "            if self.waits(v):\n                break",
     "            if v.state is None or not v.marks_ok:\n                break"),
    ("removed: a new removal is not seen", "gate.py", "if was[0] is v and was[1] == kept:", "if was[0] is v:"),
    ("removed: the chain's news is not seen", "gate.py", "if was[0] is v and was[1] == kept:", "if was[1] == kept:"),
    ("removed: the heads are not kept", "gate.py", 'json.dumps(signed["env"]["heads"]),\n', "None,\n"),
]]
MUTANTS += [(what, file, text, repl, CHECKS) for what, file, text, repl in [
    ("a device record with no key hash folded", "gate.py",
     "                not (isinstance(cred, str) and CRED_RE.match(cred)):", "                not isinstance(cred, str):"),
    ("a revoke with no key hash taken as one device's", "gate.py",
     "            if isinstance(cred, str) and CRED_RE.match(cred) and asker not in peers:",
     "            if isinstance(cred, str) and asker not in peers:"),
    ("a page leaf naming another ask taken", "gate.py",
     '        if set(pl) != P.PAGE_KEYS or pl.get("ask") != item.get("ask"):', "        if False:"),
]]
MUTANTS += [(what, file, text, repl, BATCH) for what, file, text, repl in [
    ("a record signed in a batch of decisions folded", "gate.py",
     "        if rec.in_batch:\n            continue                                    # signed in a batch",
     "        if False:\n            continue                                    # signed in a batch"),
    ("a key named for two askers kept", "gate.py", "            if len(named[cred]) > 1:", "            if False:"),
    ("a decision op taken on the direct path", "gate.py", '        if env["op"] in P.DECIDE_OPS:', "        if False:"),
]]
MUTANTS += [(what, file, text, repl, ACCESS) for what, file, text, repl in [
    ("a device from before a reset kept", "gate.py",
     "        if row is not None and row[1] != v.state.fingerprint:", "        if False:"),
    ("sign out ends every session of the device", "gate.py",
     '"DELETE FROM sessions WHERE id_sha256=?", (sess["id"],)', '"DELETE FROM sessions WHERE cred_id=?", (sess["cred_id"],)'),
    ("sign out from another page", "gate.py", '(method in ("POST", "DELETE") and origin', '(method == "POST" and origin'),
    ("sign out with a body", "gate.py", ' or (method == "DELETE" and data):', ":"),
    ("sign out leaves the cookie", "gate.py", 'cookie="", max_age=0)', ")"),
]]
COUNT = "test_frontdesk_gate_count.py"
MUTANTS += [(what, file, text, repl, COUNT) for what, file, text, repl in [
    ('count: regression accepted', 'gate.py', '            if (kept or count) and count <= kept:\n                self.report_count(cred)\n                raise Refuse(why)', '            if False:\n                self.report_count(cred)\n                raise Refuse(why)'),
    ('count: equal counts accepted', 'gate.py', 'and count <= kept:', 'and count < kept:'),
    ('count: the both-non-zero rule', 'gate.py', 'if (kept or count) and', 'if (kept and count) and'),
    ('count: zero-zero refused', 'gate.py', 'if (kept or count) and count <= kept:', 'if count <= kept:'),
    ('count: kept before verification', 'gate.py', '        pub, cred = self.store.one("SELECT pub, cred FROM creds WHERE cred_id=?", (cred_id,))\n', '        pub, cred = self.store.one("SELECT pub, cred FROM creds WHERE cred_id=?", (cred_id,))\n        self.store.q("UPDATE creds SET sign_count=MAX(sign_count, ?) WHERE cred_id=?", (W.parse_auth_data(P.unb64u(a.get("authenticatorData", "")))["sign_count"], cred_id))\n'),
    ('count: report carries more', 'gate.py', '{"type": "cred_count", "cred_sha256": cred}', '{"type": "cred_count", "cred_sha256": cred, "at": int(now)}'),
    ('count: report not rate-limited', 'gate.py', 'if last and last[0] > now - COUNT_REPORT_S:\n            return', 'if False:\n            return'),
    ('count: sign-in skips the count', 'gate.py', 'self.verify_passkey(body["id"], body, P.unb64u(body["nonce"]), "link")', 'W.verify_assertion(P.unb64u(self.store.one("SELECT pub FROM creds WHERE cred_id=?", (body["id"],))[0]), P.unb64u(body.get("authenticatorData", "")), P.unb64u(body.get("clientDataJSON", "")), P.unb64u(body.get("signature", "")), P.unb64u(body["nonce"]), self.cfg.origin, self.cfg.rp_id)'),
    ('count: request skips the count', 'gate.py', 'self.verify_passkey(sess["cred_id"], a, chal, "assertion")', 'W.verify_assertion(P.unb64u(self.store.one("SELECT pub FROM creds WHERE cred_id=?", (sess["cred_id"],))[0]), P.unb64u(a.get("authenticatorData", "")), P.unb64u(a.get("clientDataJSON", "")), P.unb64u(a.get("signature", "")), chal, self.cfg.origin, self.cfg.rp_id)'),
    ('count: store from before not migrated', 'gate.py', 'if "sign_count" not in {r[1] for r in self.db.execute("PRAGMA table_info(creds)")}:', 'if False:'),
]]
MUTANTS += [(what, file, text, repl, BATCH) for what, file, text, repl in [
    ("m1: a batch's switch counts as the newest", 'gate.py', 'if rec.op == "auto_switch.set" and not rec.in_batch:', 'if rec.op == "auto_switch.set":'),
]]
MUTANTS += [(what, file, text, repl, TESTS) for what, file, text, repl in [
    ("a lifted approver revoke still served", "gate.py",
     "            (self._genesis(v),)) if h not in lifted]", "            (self._genesis(v),)) if True]"),
]]
MUTANTS.append(('an answer notice to every device of the asker', 'gate.py', '            if cred == ask_cred or (asker, cred) in confirmed:', '            if True:', ACCESS))
MUTANTS.append(('a registration not one transaction', 'gate.py', "        with self.store.tx():\n            # a key is one asker's", "        with self.store.lock:\n            # a key is one asker's", CHECKS))
MUTANTS.append(('an older signed head replaces the newest', 'gate.py', '                if good(doc, signer) and (signer not in out or', '                if good(doc, signer) and (True or', CHECKS))
MUTANTS.append(("a head not signed by its signer's key kept", 'gate.py', 'P.component_verify(comps[signer], signer, "head", doc["obj"], doc["sig"])', 'True', CHECKS))
MUTANTS.append(("an approver revoke the chain's rules refuse taken", 'gate.py', '                except CH.ApproverRefused as e:\n                    raise Refuse(e.code) from e', '                except CH.ApproverRefused:\n                    rule = {"at_once": True}', CHECKS))
MUTANTS.append(('a waiting approver revoke taken at once', 'gate.py', '                if not rule["at_once"]:', '                if False:', CHECKS))
MUTANTS.append(('a device suspended on the direct path signs decisions', 'gate.py', '        if not v.state.key_valid(key) or key in self.narrow_revoked_keys() or key in self.narrow_suspended_keys():', '        if not v.state.key_valid(key) or key in self.narrow_revoked_keys():', CHECKS))
MUTANTS.append(('a device suspended in the chain signs decisions', 'gate.py', '        if not v.state.key_valid(key) or key in self.narrow_revoked_keys() or key in self.narrow_suspended_keys():', '        if not v.state.key_valid(key, narrowing=True) or key in self.narrow_revoked_keys() or key in self.narrow_suspended_keys():', CHECKS))
MUTANTS.append(('a suspended device signs any narrowing', 'gate.py', '                (key in self.narrow_suspended_keys() and not narrowing):', '                False:', CHECKS))
MUTANTS.append(('a waiting approver revoke served to the page', 'gate.py', '"SELECT hash, page FROM narrow WHERE op=\'approver.revoke\' AND effective IS NULL AND " + OURS', '"SELECT hash, page FROM narrow WHERE op=\'approver.revoke\' AND " + OURS', CHECKS))
MUTANTS += [(what, "gate.py", text, repl, RESET) for what, text, repl in [
    ("every narrowing counts under every genesis", "OURS = \"genesis IN ('', ?)\"", "OURS = \"'' IN ('', ?)\""),
    ("one whose genesis is not known counts nowhere", "OURS = \"genesis IN ('', ?)\"", "OURS = \"genesis IN ('-', ?)\""),
    ("a narrowing known under any genesis is not kept for this one",
     "self.store.one(\"SELECT 1 FROM narrow WHERE hash=? AND \" + OURS, (row[0], row[-1]))",
     "self.store.one(\"SELECT 1 FROM narrow WHERE hash=?\", (row[0],))"),
    ("the narrowings counted under the genesis last noted, not the one read",
     "return v.state.fingerprint if v.state is not None else", "return None or"),
    ("the chains read for a narrowing before its signature is checked",
     "        self._verify_owner(signed, NARROW_OPS)\n        n, under = 0, self.view()",
     "        n, under = 0, self.view()\n        self._verify_owner(signed, NARROW_OPS)"),
    ("a narrowing kept under a set-up it was not checked against", "self._verify_owner(signed, NARROW_OPS, under):",
     "self._verify_owner(signed, NARROW_OPS):"),
    ("the removed devices' rows read under every genesis",
     "\"SELECT hash, body, page, effective, heads FROM narrow WHERE op='approver.revoke' \"\n"
     "                                \"AND \" + OURS, fp)",
     "\"SELECT hash, body, page, effective, heads FROM narrow WHERE op='approver.revoke' \"\n"
     "                                \"AND ''=? OR 1\", fp)"),
    ("the page served the old set-up's removals", "AND effective IS NULL AND \" + OURS,\n            (self._genesis(v),))",
     "AND effective IS NULL\")"),
    ("a stop refused for good while no set-up can be read", "        if v.state is None:\n            raise Refuse(\"busy\")",
     "        if v.state is None:\n            raise Refuse(\"unsigned\")"),
    ("an item refused because the chains went is passed over", "                    if self.waits(self.view()):      # the",
     "                    if False:                        # the"),
    ("a store from before: its narrowings never placed", "        self._place_narrowings(v)\n", ""),
    ("a store from before: an earlier set-up's stay in force", "else BEFORE if signed_at and at < made else was", "else was"),
    ("a store from before: one that came after the set-up put aside", "BEFORE if signed_at and at < made else",
     "BEFORE if signed_at else"),
    ("a store from before: one with no heads kept put aside", "BEFORE if signed_at and at < made else",
     "BEFORE if at < made else"),
    ("a store from before: one signed on these chains put aside", "st.fingerprint if signed_at & ours else BEFORE if",
     "BEFORE if"),
    ("a store from before: only the phone's clock asked", "made = min(st.genesis[\"ts\"] / 1000,",
     "made = max(st.genesis[\"ts\"] / 1000,"),
    ("an earlier set-up's not looked at again when that is back", "WHERE genesis IN ('', ?)\", (BEFORE,))",
     "WHERE genesis=?\", (\"\",))"),
    ("a store from before changed outside one transaction", "\"BEGIN IMMEDIATE; ALTER TABLE narrow RENAME",
     "\"ALTER TABLE narrow RENAME"),
]]
MUTANTS.append(("an asker's earlier links kept by a re-invite", "gate.py",
                "            _drop_invites(v, asker)                     # a re-invite cuts off",
                "            pass  #", CHECKS))
MUTANTS.append(("a peer keeps her earlier links", "gate.py",
                "            _drop_invites(v, asker)                     # and no link of hers",
                "            pass  #", CHECKS))
MUTANTS.append(("a re-invite cuts off every asker's links", "gate.py",
                '    for tok, inv in list(v.invites.items()):\n        if inv["asker"] == asker:\n            del v.invites[tok]',
                '    for tok, inv in list(v.invites.items()):\n        if True:\n            del v.invites[tok]', CHECKS))
MUTANTS.append(("a suspension hold reported as a void", "gate.py",
                '    if r.by == "gate" and r.why == "suspended":\n        return SUSPENDED_CODE\n', "", REFUSED))
MUTANTS += [(what, file, text, repl, CHECKS) for what, file, text, repl in [
    # an undo by its place in the chain (PROTOCOL.md §4)
    ("a decision signed before the undo leaves", "gate.py",
     " or not CH.decided_after_undo(v.state, env, ask_id)", ""),
    ("no decision leaves after an undo", "gate.py",
     " or not CH.decided_after_undo(v.state, env, ask_id)", " or True"),
    ("an undo on the direct path alone stops nothing signed after it", "gate.py",
     "        return waiting or not", "        return not"),
    ("a second copy of an undo stops every later answer", "gate.py",
     'n["hash"] not in in_chain and at.get(n["release"], newest) >= newest for', 'n["hash"] not in in_chain for'),
    ("an undo signed at a head the chain does not have is settled", "gate.py",
     'at.get(n["release"], newest) >= newest', 'at.get(n["release"], -1) >= newest'),
    ("an undo signed with the newest one in sight is settled by it", "gate.py",
     'at.get(n["release"], newest) >= newest', 'at.get(n["release"], newest) > newest'),
    ("an undo from a device with old logs takes nothing back", "gate.py",
     " and not (new and kept[0] not in self._undos_in_chain(ask_id, v)):", ":"),
    ("an undo posted again takes back the answer after it", "gate.py",
     " and not (new and kept[0] not in", " and not (kept[0] not in"),
    ("an answer taken back leaves when it is sent again", "gate.py",
     '            self.store.q("INSERT OR IGNORE INTO taken(ask, c) VALUES(?,?)", (ask_id, c))\n', ""),
    ("one answer taken back stops every one of its ask", "gate.py",
     '"SELECT 1 FROM taken WHERE ask=? AND c=?", (ask_id, P.item_commitment(item))', '"SELECT 1 FROM taken WHERE ask=?", (ask_id,)'),
    ("an automatic answer after an undo", "gate.py",
     """(item.get("decision") or {}).get("env") if item.get("type") == "answer" else None""",
     """(item.get("decision") or {}).get("env")"""),
    ("the first undo of an ask is the one that counts", "chains.py",
     'return max((r.seq for r in st.records["release"] if r.op == "asks.undo"',
     'return min((r.seq for r in st.records["release"] if r.op == "asks.undo"'),
    ("a decision signed right after the undo refused", "chains.py",
     "    return at is not None and at >= undo_seq(st, ask)", "    return at is not None and at > undo_seq(st, ask)"),
    ("an undo at the slot comes too late", "gate.py",
     "            if row is None:\n                return\n            item",
     '            if row is None or self.store.one("SELECT deliver_at FROM asks WHERE id=?", (ask_id,))[0] <= '
     "self.clock():\n                return\n            item"),
    ("a late copy of an undo takes back a new answer", "gate.py",
     " and not (new and kept[0] not in self._undos_in_chain(ask_id, v)):", " and not new:"),
    ("desk-core not told of an undo", "gate.py",
     """            self.enqueue("undone", {"type": "undone", "ask": ask_id, "C": c})\n""",
     ""),
    ("desk-core not told the time", "gate.py",
     """            self.enqueue("slot", {"type": "slot", "ask": ask_id, "C": P.item_commitment(item),
                                  "slot_at": int(deliver_at * 1000)})\n""", ""),
    # the owner's newest heads (PROTOCOL.md §12)
    ("his own text held to slices it has none of", "gate.py",
     '        no_slice = item.get("type") == "answer" and sender.get("kind") in ("owner", "refusal")',
     "        no_slice = False"),
    ("a refusal held to slices it has none of", "gate.py", 'in ("owner", "refusal")\n', 'in ("owner",)\n'),
    ("an answer past the minimum by leaving its manifest out", "gate.py",
     '        no_slice = item.get("type") == "answer" and sender.get("kind") in ("owner", "refusal")',
     "        no_slice = True"),
    ("a minimum the chain has not reached stops no text of his own", "gate.py",
     "        if any(head not in v.state.positions[c] for c, head in wants):\n", "        if False:\n"),
    ("a minimum nobody can read is kept", "gate.py",
     """            if leaf["op"] == "heads.min" and not _is_heads(leaf["body"].get("heads")):""", "            if False:"),
    ("a minimum nobody can read stops every answer", "gate.py", """if _is_heads(m := n["body"].get("heads"))]""",
     """if (m := n["body"].get("heads")) or True]"""),
    # a recovery.cancel lifts every copy of the revocation posted here before it
    ("a cancelled revocation suspends here for good", "gate.py", "                and not self._cancelled(n, st)}",
     "                }"),
    ("a cancel lifts another device's suspension", "gate.py", """any(r["target"] == n["body"].get("key") and r[""",
     """any(r["""),
    ("a cancel lifts a revocation signed after it", "gate.py",
     """ is not None\n                                      and r["cancelled"] > at for r in""", " is not None for r in"),
]]
MUTANTS += [(what, file, text, repl, BATCH) for what, file, text, repl in [
    ("an undo signed in a batch stops an answer", "gate.py",
     'if r.op == "asks.undo" and not r.in_batch and r.body.get("ask") == ask_id}\n',
     'if r.op == "asks.undo" and r.body.get("ask") == ask_id}\n'),
    ("an undo signed in a batch has a place in the chain", "chains.py",
     'if r.op == "asks.undo" and not r.in_batch\n', 'if r.op == "asks.undo"\n'),
]]
MUTANTS.append(("an undo that meets the slot is told beside the answer it missed", "gate.py",
                "        with self._slot_lock, self.store.tx():\n            new = self._keep(kept)",
                "        with self.store.tx():\n            new = self._keep(kept)", SLOT))
MUTANTS += [(what, file, text, repl, CHECKS) for what, file, text, repl in [
    ("a question with a zone that does not exist taken", "gate.py", '        if P.zone(ask.get("tz")) is None:',
     '        if not isinstance(ask.get("tz"), str):'),
    ("a question with no zone named refused as any other", "gate.py", '{*ask, "tz"} != P.ASK_KEYS', "set(ask) != P.ASK_KEYS"),
    ("a refused zone told as any other fault", "gate.py", '"ask": 400, "tz": 400,', '"ask": 400,'),
    ("old names of a zone refused", "proto.py", "if isinstance(name, str) and name in _zones() else",
     'if isinstance(name, str) and name in _zones() - {"Asia/Calcutta"} else'),
]]
NOTICES = "test_frontdesk_gate_notices.py"
MUTANTS += [(what, file, text, repl, NOTICES) for what, file, text, repl in [
    ("a notice sent where the answer is", "gate.py", "            self.due.put_nowait(sub)", "            self.post(sub)"),
    ("no limit on the notices waiting", "gate.py", "queue.Queue(NOTICES_MAX)", "queue.Queue()"),
    ("a notice that fails ends its thread", "gate.py",
     "            except Exception as e:               # its name only", "            except OSError as e:               # its name only"),
    ("a failed notice's line says why", "gate.py", 'log(f"push notice failed ({type(e).__name__})")',
     'log(f"push notice failed ({e})")'),
    ("the notices' threads not started", "gate.py", "(inbound, outbound, clock, *[notices] * NOTICE_THREADS)",
     "(inbound, outbound, clock)"),
    ("a thread of its own for each notice", "gate.py", "def send(self, sub: dict) -> None:\n        try:\n            self.due.put_nowait(sub)",
     "def send(self, sub: dict) -> None:\n        try:\n            threading.Thread(target=self.post, args=(sub,), daemon=True).start()"),
]]
HELD = "test_frontdesk_gate_held.py"
MUTANTS += [(what, file, text, repl, HELD) for what, file, text, repl in [
    ("an ask from a device the chain does not name sent at once", "gate.py",
     'named = self.named(self.view(), sess["asker"], sess["cred"])', "named = True"),
    ("a held ask never goes", "gate.py",
     "            if self.named(v, asker, cred) and not self.cut_off(v, asker, cred) and now < self.held_until(received):",
     "            if False:"),
    ("a held ask goes for a device cut off since", "gate.py", " and not self.cut_off(v, asker, cred) and now <",
     " and now <"),
    ("a held ask goes after its time", "gate.py", " and now < self.held_until(received):", ":"),
    ("a held ask fails only at ask_ttl, when desk-core would refuse it", "gate.py",
     "        return received + self.cfg.ask_ttl_s - HELD_LATE_S", "        return received + self.cfg.ask_ttl_s"),
    ("held asks not counted toward the queue's cap", "gate.py", '"(SELECT COUNT(*) FROM asks WHERE unnamed=1)"', '"0"'),
    ("no limit on one asker's held asks", "gate.py", ">= HELD_PER_ASKER:", ">= 10 ** 9:"),
    ("an ask desk-core refused dropped in silence", "gate.py",
     'self.fail(json.loads(item)["ask_id"], "refused")', "pass"),
    ("a failed ask read as waiting", "gate.py",
     "            elif failed or (unnamed and now >= self.held_until(received)):", "            elif False:"),
    ("a held ask past its time read as held", "gate.py",
     "            elif failed or (unnamed and now >= self.held_until(received)):", "            elif failed:"),
    ("a held ask read as sent", "gate.py", '            elif unnamed:\n                item["state"] = "held"',
     '            elif False:\n                item["state"] = "held"'),
    ("a failed ask keeps its text", "gate.py", 'failed=?, unnamed=0, ask=NULL, assertion=NULL WHERE',
     'failed=?, unnamed=0 WHERE'),
    ("what a device held goes after what it asked once named", "gate.py",
     "            self.release_held()          # what this device", "            pass          # what this device"),
    ("the session never says the code is there", "gate.py", '"nonce": pf is not None,', '"nonce": False,'),
    ("the session names every nonce alike: a new number only after a reload", "gate.py",
     '    return hashlib.sha256(pf["leaf"]["body"]["nonce"].encode()).hexdigest()[:16]', '    return "0" * 16'),
    ("the session carries the nonce itself", "gate.py",
     '    return hashlib.sha256(pf["leaf"]["body"]["nonce"].encode()).hexdigest()[:16]',
     '    return pf["leaf"]["body"]["nonce"]'),
    ("the session names a nonce once the device is confirmed", "gate.py",
     '"nonce_id": nonce_id(pf)}', '"nonce_id": nonce_id(pf or self.gate.view().nonces.get(sess["cred"], (0, None))[1])}'),
    ("a store from before failed asks not given the column", "gate.py", '        if "failed" not in cols:',
     "        if False:"),
    # what desk-core hears of the held asks: the count alone, after each change
    ("a held ask not told to desk-core", "gate.py",
     '                else:\n                    self.enqueue_held(sess["asker"], sess["cred"])', ""),
    ("the count not told after a round", "gate.py", "            with self.store.tx():\n                self.enqueue_held(asker, cred)",
     "            pass"),
    ("a sent held ask leaves the count as it was", "gate.py",
     "                        n += 1\n                        changed[(asker, cred)] = True", "                        n += 1"),
    ("a failed held ask leaves the count as it was", "gate.py",
     '                self.fail(ask_id, "not_checked")\n                changed[(asker, cred)] = True',
     '                self.fail(ask_id, "not_checked")'),
    ("the count of the whole asker, not of the phone", "gate.py",
     '"SELECT COUNT(*) FROM asks WHERE unnamed=1 AND asker=? AND cred=?", (asker, cred))',
     '"SELECT COUNT(*) FROM asks WHERE unnamed=1 AND asker=?", (asker,))'),
]]
MUTANTS = [m if len(m) == 5 else (*m, TESTS) for m in MUTANTS]
# the checks the earlier layers mask (the sign count stops a replayed challenge, a cut-off device never reads its
# nonces): each is caught by its own direct test, in CHECKS
DIRECT = {"a challenge used twice", "an answer after the close", "an empty automatic body",
          "desk-gate starting on a malformed push list", "matrix: nonces relayed under an old genesis kept"}
MUTANTS = [(*m[:4], CHECKS) if m[0] in DIRECT else m for m in MUTANTS]


def copy_tree(tmp_path):
    (tmp_path / "frontdesk").mkdir()
    (tmp_path / "tests").mkdir()
    for f in FILES:
        shutil.copy(FD / f, tmp_path / "frontdesk" / f)
    shutil.copytree(FD / "vectors", tmp_path / "frontdesk" / "vectors")
    for f in KIT + (TESTS, AUTO, REFUSED, SLOT, OUTBOUND, PUSH, BIND, ACCESS, LEDGER, FOLD, CHECKS, BATCH, REMOVED, COUNT,
                    RESET, NOTICES, HELD):
        shutil.copy(ROOT / "tests" / f, tmp_path / "tests" / f)
    (tmp_path / "stack" / "public").mkdir(parents=True)                # the edge's 429, for ACCESS
    shutil.copy(ROOT / "stack" / "public" / "asker-edge.Caddyfile", tmp_path / "stack" / "public")
    (tmp_path / "config").mkdir()                                        # the settings' own rule, for PUSH
    shutil.copy(ROOT / "config" / "instance_settings.py", tmp_path / "config")
    (tmp_path / "connectors" / "engine").mkdir(parents=True)             # desk-egress's host rule, for PUSH
    for f in ("__init__.py", "schema.json", "engine/__init__.py", "engine/definition.py", "engine/template.py",
              "engine/wordlike.py"):
        shutil.copy(ROOT / "connectors" / f, tmp_path / "connectors" / f)


def run_copy(tmp_path, tests=TESTS):
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}, "PYTHONPATH": f"{tmp_path / 'frontdesk'}:{tmp_path / 'tests'}", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "--rootdir",
                           str(tmp_path), "-c", os.devnull, str(tmp_path / "tests" / tests)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=600)


UNBROKEN = (TESTS, AUTO, REFUSED, SLOT, OUTBOUND, PUSH, BIND, ACCESS, LEDGER, FOLD, CHECKS, BATCH, REMOVED, COUNT,
            RESET, NOTICES, HELD)
# mutants per test, run side by side, each in its own copy and its own pytest process (as tests/frontdesk_mutants.py
# runs the release path's): one after another, the whole list outgrew a CI shard's time. And dealt to PARTS files
# (this one, test_frontdesk_gate_mutants_2.py to _6.py), whole files being what CI deals to its shards: side by side
# in one file, the list still took 23 minutes on four CPUs, past a shard's 20, and a third of it 19 on a busy box
# Four per test, one round of four workers: each test stays well inside pytest.ini's per-test 300 s (eight, two rounds,
# took over 300 s on a busy box)
CHUNK = 4
CHUNKS = [MUTANTS[i:i + CHUNK] for i in range(0, len(MUTANTS), CHUNK)]
PARTS = 6


def part(i: int) -> list:
    """The chunks of the i-th file, every PARTS-th: each file gets mutants from every part of the table."""
    return [pytest.param(c, id=f"{c}: {CHUNKS[c][0][0]}") for c in range(i, len(CHUNKS), PARTS)]


def _workers(n: int) -> int:
    return max(1, min(8, usable_cpus(), n))         # the CPUs this job has, never the host's count


def _mutate_and_run(dest: Path, mutant) -> tuple[str, int, str]:
    """('count', n, '') when the text is not in its file exactly once; else ('ran', caught, output tail). Caught is a
    failed test: a copy that does not compile fails its collection instead, and proves nothing."""
    what, file, text, repl, tests = mutant
    dest.mkdir()
    copy_tree(dest)
    path = dest / "frontdesk" / file
    src = path.read_text(encoding="utf-8")
    if src.count(text) != 1:
        return "count", src.count(text), ""
    path.write_text(src.replace(text, repl), encoding="utf-8")
    r = run_copy(dest, tests)
    shutil.rmtree(dest, ignore_errors=True)
    return "ran", int(r.returncode == 1 and " failed" in r.stdout), r.stdout[-2000:]


def test_mutant_names_are_unique():
    assert len({m[0] for m in MUTANTS}) == len(MUTANTS)


def test_a_mutant_that_does_not_compile_is_not_caught(tmp_path):
    broken = ("no python", "gate.py", "def notice_code(", "def notice_code((", FOLD)
    kind, caught, out = _mutate_and_run(tmp_path / "m", broken)
    assert (kind, caught) == ("ran", 0) and "SyntaxError" in out


def test_every_unbroken_copy_passes(tmp_path):
    def one(i):
        dest = tmp_path / f"u{i}"
        dest.mkdir()
        copy_tree(dest)
        return run_copy(dest, UNBROKEN[i])
    with ThreadPoolExecutor(max_workers=_workers(len(UNBROKEN))) as ex:
        got = list(ex.map(one, range(len(UNBROKEN))))
    failed = [f"{t}\n{r.stdout[-3000:]}" for t, r in zip(UNBROKEN, got) if r.returncode != 0]
    assert not failed, "\n\n".join(failed)


def test_every_chunk_is_in_exactly_one_part():
    import glob
    dealt = sorted(p.values[0] for i in range(PARTS) for p in part(i))
    assert dealt == list(range(len(CHUNKS)))
    here = os.path.dirname(os.path.abspath(__file__))
    files = sorted(os.path.basename(f) for f in glob.glob(os.path.join(here, "test_frontdesk_gate_mutants*.py")))
    assert files == ["test_frontdesk_gate_mutants.py"] + [f"test_frontdesk_gate_mutants_{i + 1}.py"
                                                          for i in range(1, PARTS)]
    for i, f in enumerate(files[1:], 1):
        with open(os.path.join(here, f), encoding="utf-8") as fh:
            assert f"G.part({i})" in fh.read(), f
        assert __import__(f[:-3]).COPIED == COPIED, f


def catch(tmp_path, chunk):
    part = CHUNKS[chunk]
    with ThreadPoolExecutor(max_workers=_workers(len(part))) as ex:
        got = list(ex.map(lambda im: _mutate_and_run(tmp_path / f"m{im[0]}", im[1]), enumerate(part)))
    miscounted = [f"{m[0]} ({m[1]}: {code} times)" for m, (kind, code, _) in zip(part, got) if kind != "ran"]
    survived = [f"{m[0]}\n{out}" for m, (kind, code, out) in zip(part, got) if kind == "ran" and code == 0]
    assert not miscounted, "the mutant's text is not in its file exactly once: " + "; ".join(miscounted)
    assert not survived, "no test caught: " + "\n\n".join(survived)


@pytest.mark.parametrize("chunk", part(0))
def test_mutants_are_caught(tmp_path, chunk):
    catch(tmp_path, chunk)
