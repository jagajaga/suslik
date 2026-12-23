# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's two listeners (PROTOCOL.md §12): the owner routes of suslik/docs/API.md "Circles: asks, approval,
circles, askers" under /v1/ for the gateway's bearer, on `desk`; and /v1/inbound and /v1/outbound for desk-gate's
bearer, on `desk-core`. The gateway passes request and response bodies through unchanged."""
from __future__ import annotations

import json
import os
import re
import time
import unicodedata

import chains as CH
import core_decide as D
import core_fold as F
import core_ops as OPS
import core_readers as RDS
import core_release as RL
import core_sched as S
import desk_todo as TD
import devices as DV
import plural as PL
import proto as P
import render as RN
import sender as SND
import ticks as TK
from core_desk import DAY_MS, DECISION_VALID_MS, Desk
from fdhttp import HttpError, Router

_WORDS = None
LONG_POLL_S = 25
PROPOSALS_META = "circle_proposals"    # {proposal id: {state: accepted | deleted, name, circle}}
PROPOSAL_NAME_MAX = 80


def words(lang: str) -> dict:
    global _WORDS
    if _WORDS is None:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "core_words.json"), encoding="utf-8") as f:
            _WORDS = json.load(f)
    return _WORDS.get(lang) or _WORDS["en"]


def format_date(lang: str, d, form: str = "day") -> str:
    """A date as the apps write it into a word's {date} (frontdesk/vectors/dates.json): `day` ("14 Jan"), `day_year`
    ("14 Jan 2027"), `weekday` ("Thu 14 Jan", the cards' form). Month and weekday names and the forms are the words
    pack's `date.*`, the same as the language pack the cards render with."""
    w = words(lang)
    vals = {"day": d.day, "month": w[f"date.month.{d.month}"], "weekday": w[f"date.weekday.{d.isoweekday()}"],
            "year": d.year}
    tpl = w[{"day": "date.day", "day_year": "date.day_year", "weekday": "date.weekday_day"}[form]]
    return re.sub(r"{(\w+)}", lambda m: str(vals[m.group(1)]), tpl)


def format_range(lang: str, a, b, form: str = "day") -> str:
    """Two dates as one range, with the pack's own dash and spacing (`date.range`)."""
    return words(lang)["date.range"].replace("{from}", format_date(lang, a, form)).replace(
        "{to}", format_date(lang, b, form))


def _lang(desk: Desk) -> str:
    try:
        return desk.view().owner_lang if desk.has_genesis() else "en"
    except HttpError:
        return "en"


def page(desk: Desk, screen: str, extra: dict) -> dict:
    w = words(_lang(desk))
    out = {"title": w.get(f"title.{screen}", ""), "text": w.get(f"text.{screen}", ""), "words": w}
    if f"empty.{screen}" in w:
        out["empty"] = w[f"empty.{screen}"]
    out.update(extra)
    return out


def _body(req) -> dict:
    b = req["body"]
    if not isinstance(b, dict):
        raise HttpError(400, "bad_json", "a JSON object")
    return b


def _signed_change(desk: Desk, req, ops) -> dict:
    b = _body(req)
    checked = desk.verify_envelope(b, frozenset(ops))
    return desk.apply(b, checked)


def _taken(b: dict, *names) -> dict:
    """The fields sent beside the signed envelope: taken out of it, since verify_envelope takes no field it does not
    know."""
    return {k: b.pop(k) for k in names if k in b}


def _approver_change(desk: Desk, req, ops) -> dict:
    b = _body(req)
    files = _taken(b, "agree_pub", "wraps")
    return _apply_approver(desk, b, desk.verify_envelope(b, frozenset(ops)), files)


def _apply_approver(desk: Desk, b: dict, checked: dict, files: dict) -> dict:
    """An approvers change with the device key and the wraps its body names by hash (PROTOCOL.md §14): checked and
    written under the write lock, at the state it is appended to, so a device added or revoked meanwhile is seen.
    They are written before the record that names them: a refused change can leave a file no record names, never a
    record whose file is missing."""
    changes = [i["leaf"] for i in checked["changes"] if i["leaf"]["chain"] == "approvers"]
    if len(changes) != 1:
        raise HttpError(400, "bad_leaf", "one approvers change at a time")
    op, body, signer = changes[0]["op"], changes[0]["body"], checked["signer"]
    want = {k for k, f in (("agree_pub", "agree_sha256"), ("wraps", "wraps_sha256")) if f in body}

    def write():
        st, now, rows = desk.state(), desk.clock(), []
        # what a device signed after a revocation's `heads` is in doubt, so the record names every approvers record
        # before it: a later chain rule may ask for it, and a chain holding one that does not would replay no more
        if op == "approver.revoke" and b["env"]["heads"]["approvers"] != st.heads["approvers"]:
            raise HttpError(409, "heads", "a revocation is signed at the newest approvers record: replay the logs and "
                            "sign again", heads=dict(st.heads), seqs={c: st.seq(c) for c in P.CHAINS})
        try:
            if set(files) != want:
                raise DV.BadWraps(f"this change comes with {', '.join(sorted(want)) or 'nothing'} beside it")
            if "agree_pub" in want:
                rows.append(DV.agree_row(desk.dir, files["agree_pub"], body["agree_sha256"]))
            if "wraps" in want:
                rows.append(DV.wraps_row(desk.dir, st, signer, op, body, files["wraps"], now))
            if "audit_pub" in body:
                P.check_xwing(body["audit_pub"])                 # everything after this is sealed to it
        except (DV.BadWraps, P.ProtoError) as e:
            raise HttpError(422, "bad_wraps", str(e)) from e
        for path, raw in rows:
            if DV.read(desk.dir, P.hx(raw)) is None:              # missing, or damaged: a repeat repairs it
                CH.write_atomic(path, raw, mode=0o600)
    return desk.apply(b, checked, recheck=write)


# ------------------------------------------------------------------------------------------------ owner routes

def owner_router(desk: Desk) -> Router:
    r = Router()
    add = r.add

    def state(req):
        g = desk.has_genesis()
        out = {"genesis": "done" if g else "none", "genesis_form": CH.GENESIS_FORM, "host_path": os.environ.get("SETUP_HOST_PATH", "terminal"),
               "fingerprint": None, "short_fingerprint": None, "asker_host": desk.host or None,
               "can_invite": bool(desk.host), "invite_refused": None if desk.host else
               words(_lang(desk))["invite.refused.no_host"], "approver": None, "readers": [], "jobs": [],
               "unset": []}
        if g:
            st = desk.state()
            out["fingerprint"], out["short_fingerprint"] = st.fingerprint, P.short_fingerprint(st.fingerprint)
            out["readers"] = RDS.readers(desk.dir, st, words(_lang(desk)), desk.clock(), desk.peers)
            out["jobs"] = RDS.jobs(desk.dir, words(_lang(desk)), desk.clock())
            out["unset"] = RDS.unset(desk, words(_lang(desk)))
            k = req["headers"].get("x-approver-key")
            if k:
                # the same states as GET /v1/approvers: a suspended device is not yet revoked
                a = st.approvers.get(k)
                out["approver"] = "not_approver" if a is None else "revoked" if a.revoked_at is not None else \
                    "suspended" if st.suspended(k) else "provisional" if st.provisional(k, desk.clock()) else \
                    "approver" if st.key_valid(k) else "revoked"
        return 200, page(desk, "state", out)
    add("GET", "/v1/circles/state", state)

    # -- approvers and recovery
    def approvers(req):
        st = desk.state()
        now = desk.clock()
        rows = []
        for k, a in st.approvers.items():
            rows.append({"key": k, "kind": a.kind, "added_seq": a.added[0],
                         "added_at": st.records["approvers"][a.added[0] - 1].env["ts"] if a.added[0] else
                         st.genesis["ts"], "state": "revoked" if a.revoked_at is not None else
                         "suspended" if st.suspended(k) else "provisional" if a.provisional_until > now else "active",
                         "provisional_until": a.provisional_until if a.provisional_until > now else None,
                         "label_sha": desk.view().approver_names.get(k)})
        rot = next(({"seq": x["seq"], "effective_at": x["effective_ms"], "cancellable": True}
                    for x in st.pending_rotations if x["cancelled"] is None and x["effective_ms"] > now), None)
        # a recovery-key revocation of a device enrolled more than 72 hours ago waits; another such device cancels it
        revs = [{"seq": x["seq"], "key": x["target"], "effective_at": x["effective_ms"]}
                for x in st.pending_revocations if x["cancelled"] is None and not x.get("settled")
                and x["effective_ms"] > now]
        ctrs = {}
        for c in P.CHAINS:
            for rec in st.records[c]:
                ctrs[rec.env["key"]] = max(ctrs.get(rec.env["key"], 0), rec.env["ctr"])
        for x in desk.db.q("SELECT key, MAX(ctr) AS m FROM seen_env GROUP BY key"):
            ctrs[x["key"]] = max(ctrs.get(x["key"], 0), x["m"])
        return 200, page(desk, "approvers", {"approvers": rows, "rotation": rot, "revocations": revs,
                                             "counters": ctrs})
    add("GET", "/v1/approvers", approvers)
    add("POST", "/v1/approvers", lambda q: (200, {"applied": _approver_change(desk, q, {"approver.add",
                                                                                     "approver.name"})}))

    def revoke_approver(req):
        b = _body(req)
        files = _taken(b, "wraps")                   # what is left of b, the signed record, goes to desk-gate
        checked = desk.verify_envelope(b, frozenset({"approver.revoke"}))
        if [i["leaf"]["body"].get("key") for i in checked["changes"]] != [req["params"]["key"]]:
            raise HttpError(400, "bad_leaf", "the revocation names another key")
        out = _apply_approver(desk, b, checked, files)
        D.queue_signed_for_gate(desk, b)
        return 200, {"applied": out}
    add("DELETE", "/v1/approvers/:key", revoke_approver)

    def recovery(req):
        st = desk.state()
        sha = st.genesis["blob_sha256"]
        seq = 0
        # the blob in force: its recovery key is the one the app finds in the chain (PROTOCOL.md §6). Never the blob
        # of a rotation still waiting its 24 hours, when the old code is the right one, or of a cancelled one
        for x in st.pending_rotations:
            if x["cancelled"] is None and x["effective_ms"] <= desk.clock():
                sha, seq = st.records["approvers"][x["seq"] - 1].body.get("blob_sha256"), x["seq"]
        path = os.path.join(desk.dir, "anchor", "recovery-blob.cbor") if seq == 0 else \
            os.path.join(desk.dir, "desk", "recovery", f"{sha}.cbor")
        try:
            with open(path, "rb") as f:
                raw = f.read(1 << 16)
        except FileNotFoundError as e:
            raise HttpError(404, "no_blob") from e
        if P.hx(raw) != sha:
            raise HttpError(503, "blob_mismatch", "the recovery blob does not match the chain")
        wraps = DV.recovery_wraps(desk.dir, st, desk.clock())
        return 200, {"blob": P.b64u(raw), "blob_sha256": sha, "seq": seq, "audit_wraps": wraps,
                     "words": words(_lang(desk))}
    add("GET", "/v1/approvers/recovery", recovery)

    def audit_keys(req):
        """What a device needs to open what is sealed to the audit key, and to wrap the next one: every device's
        key-agreement key and every record's wraps, which the app checks against the hashes in the signed chain."""
        st = desk.state()
        agree = {}
        for k, a in st.approvers.items():
            raw = DV.read(desk.dir, a.agree_sha256) if a.agree_sha256 else None
            if raw is not None:
                agree[k] = P.b64u(raw)
        return 200, {"audit_pub": st.effective_audit_pub(desk.clock()),
                     "recovery_pubs": st.recovery_pubs(desk.clock()), "agree_pubs": agree,
                     "generations": DV.generations(desk.dir, st)}
    add("GET", "/v1/approvers/audit-keys", audit_keys)

    def pending_post(req):
        b = _body(req)
        if set(b) != {"pub", "agree_pub", "mac"} or not all(isinstance(b[k], str) and len(b[k]) < 2048 for k in b):
            raise HttpError(400, "bad_pending", "{pub, agree_pub, mac}")
        try:
            P.load_pub(b["pub"])
            P.check_xwing(b["agree_pub"])
        except P.ProtoError as e:
            raise HttpError(400, "bad_pending", "pub is a P-256 key and agree_pub an X-Wing one") from e
        _relay(desk, "pending_approver", dict(b))
        _relay(desk, "pending_pins", None, take=True)
        return 200, {"ok": True, "expires_in": PENDING_TTL_MS // 1000}
    add("POST", "/v1/approvers/pending", pending_post)
    add("GET", "/v1/approvers/pending", lambda q: (200, {"pending": _relay(desk, "pending_approver", take=True)}))

    def pins_post(req):
        b = _body(req)
        if set(b) != {"pins", "mac"} or not isinstance(b["pins"], dict) or not isinstance(b["mac"], str) \
                or len(json.dumps(b)) > 4096:
            raise HttpError(400, "bad_pins", "{pins, mac}")
        _relay(desk, "pending_pins", dict(b))
        return 200, {"ok": True}
    add("POST", "/v1/approvers/pending/pins", pins_post)

    def components_pending(req):
        """A component key enrolled later (phase 4 on), as the host's `./install module login <module>` published
        it in circles/enrol/component.json: {name, pub, mac, expires_at}; relayed unread."""
        try:
            with open(os.path.join(desk.dir, "enrol", "component.json"), encoding="utf-8") as f:
                c = json.load(f)
        except (OSError, ValueError):
            c = None
        if not isinstance(c, dict) or not isinstance(c.get("expires_at"), int) or c["expires_at"] <= desk.clock():
            c = None
        return 200, {"pending": {k: c[k] for k in ("name", "pub", "mac", "expires_at") if k in c} if c else None}
    add("GET", "/v1/circles/components/pending", components_pending)
    add("GET", "/v1/approvers/pending/pins", lambda q: (200, {"pins": _relay(desk, "pending_pins", take=True)}))

    def rotate(req):
        b = _body(req)
        blob, files = b.pop("blob", None), _taken(b, "wraps")
        checked = desk.verify_envelope(b, frozenset({"recovery.rotate"}))
        sha = checked["changes"][0]["leaf"]["body"].get("blob_sha256")
        try:
            raw = P.unb64u(blob or "")
        except P.ProtoError as e:
            raise HttpError(400, "bad_blob") from e
        if not raw or P.hx(raw) != sha or len(raw) > 1 << 16:
            raise HttpError(400, "bad_blob", "the blob does not match blob_sha256")
        CH.write_atomic(os.path.join(desk.dir, "desk", "recovery", f"{sha}.cbor"), raw)
        return 200, {"applied": _apply_approver(desk, b, checked, files)}
    add("POST", "/v1/approvers/recovery/rotate", rotate)

    def cancel(req):
        out = _approver_change(desk, req, {"recovery.cancel"})
        st = desk.state()
        live, gone = set(), set()
        for x in st.pending_rotations:
            (live if x["cancelled"] is None else gone).add(st.records["approvers"][x["seq"] - 1].body.get("blob_sha256"))
        for sha in gone - live:                   # a cancelled rotation's blob is never served: thrown away (§8.2)
            try:
                os.unlink(os.path.join(desk.dir, "desk", "recovery", f"{sha}.cbor"))
            except FileNotFoundError:
                pass
        return 200, {"applied": out}
    add("POST", "/v1/approvers/recovery/cancel", cancel)

    # -- asks
    def asks(req):
        state = req["query"].get("state", "open")
        if state not in ("open", "closed"):
            raise HttpError(400, "bad_state")
        # an answer of his that has not gone yet stays in the open list with its card: he can still take it back; and
        # a card he declined just now, for "Tell {person} no"
        sql = "SELECT a.* FROM asks a WHERE " + \
            (f"(a.state IN ('open', 'declined') OR a.state='decided' AND {ON_ITS_WAY})" if state == "open"
             else "a.state IN ('decided','dismissed','closed')") + " AND a.id > ? ORDER BY a.id LIMIT 100"
        rows = desk.db.q(sql, req["query"].get("cursor", ""))
        items, collapsed = [], {}
        w = words(_lang(desk))
        held_by = RDS.holding(desk, [r for r, _, _ in RDS.READERS]) if rows else []
        unset = RDS.unset(desk, w) if rows else []
        v = desk.view()
        for x in rows:
            if x["state"] == "open" and TD.waiting(v, x):
                continue                       # a to-do above the cards, not a card: to_confirm, first_asks
            lc = desk.load_card(x["id"])
            if lc is None:                     # decided or closed: its question and card are gone (§7.6)
                if state == "open" and x["state"] != "open":
                    continue
                d = desk.db.one("SELECT state, slot_at, payload FROM decisions WHERE ask=?", x["id"])
                items.append({"card": None, "ask": x["id"], "state": x["state"],
                              "decided": _decided(w, d, held_by)})
                continue
            card, sig, sha = lc
            if x["state"] == "open" and x["collapsed"] and card["ready_reason"] in ("hold", "over_budget"):
                c = collapsed.setdefault(x["person"], {"person": x["person"], "count": 0, "asks": [], "held":
                                                       card["ready_reason"] == "hold"})
                c["count"] += 1
                c["asks"].append(x["id"])
                if c["count"] > 1:
                    continue
            d = desk.db.one("SELECT state, slot_at, payload FROM decisions WHERE ask=?", x["id"])
            prev = desk.db.one("SELECT id FROM asks WHERE person=? AND received_at < ? AND state='decided' "
                               "ORDER BY received_at DESC LIMIT 1", x["person"], x["received_at"])
            items.append({"card": {"obj": card, "sig": sig, "by": "desk-core"}, "card_sha256": sha,
                          "refusal": desk.refusal_body(x), "partial": _partial(desk, x, card),
                          "previous": {"ask": prev["id"]} if prev else None, "receipt": None,
                          "learned": S.learned(desk, card),
                          # whether Suslik's draft goes by itself, and when, unless he answers first
                          "auto": S.auto_view(desk, x, card) if x["state"] == "open" else None,
                          **(_waits(w, card, held_by, unset, desk.clock()) if x["state"] == "open" else NO_WAIT),
                          # an ask that came back is as open as any other: what became of the answer before says nothing
                          "decided": None if x["state"] in ("open", "declined") else _decided(w, d, held_by),
                          "declined": _declined(w, x)})
        for c in collapsed.values():
            c["line"] = PL.counted(w, "collapsed.line", c["count"] - 1)
        return 200, page(desk, "asks", {"banner": None, "cards": items,
                                        "collapsed": [c for c in collapsed.values() if c["count"] > 1],
                                        "cursor": rows[-1]["id"] if len(rows) == 100 else None,
                                        "updated": int(time.time()),
                                        # the owner's to-dos above the cards (desk_todo): the open list's alone
                                        "to_confirm": TD.to_confirm(desk, v, w) if state == "open" else [],
                                        "first_asks": TD.first_asks(desk, v, w) if state == "open" else [],
                                        "registry_circles": TD.registry_circles(desk, v) if state == "open" else {}})
    add("GET", "/v1/asks", asks)

    def digest(req):
        out = D.digest(desk)
        w = words(_lang(desk))
        out["lines"] = [{"id": k, "text": PL.counted(w, f"lines.{k}", out["counts"][key])}
                        for k, key in (("expiring", "expiring"), ("no_draft", "no_draft"), ("review", "review"),
                                       ("held", "held"))
                        if out["counts"][key]]
        return 200, page(desk, "digest", out)
    add("GET", "/v1/asks/digest", digest)

    def decisions(req):
        out = D.decide(desk, _body(req))
        w = words(_lang(desk))
        for x in out["results"]:
            x["line"] = w.get(f"result.{x['state']}", "")
        return 200, {**out, "words": w}
    add("POST", "/v1/asks/decisions", decisions)
    add("POST", "/v1/asks/dismiss", lambda q: (200, {"dismissed": D.dismiss(desk, _body(q).get("asks")),
                                                     "words": words(_lang(desk))}))

    def undo(req):
        a = req["params"]["id"]
        applied = D.undo(desk, a, _body(req))
        d = desk.db.one("SELECT state, slot_at, payload FROM decisions WHERE ask=?", a)
        return 200, {"applied": applied, "ask": a, "decided": _decided(words(_lang(desk)), d)}
    add("POST", "/v1/asks/:id/undo", undo)
    add("POST", "/v1/asks/:id/release-hold",
        lambda q: (200, {**D.release_hold(desk, q["params"]["id"], _body(q)), "words": words(_lang(desk))}))

    # deprecated: builds from before draft-check's removal ask before they sign, and get a `proceed` at once
    def check_post(req):
        b = _body(req)
        text, lang = b.pop("text", None), b.pop("lang", None)
        return 200, {**D.check_post(desk, req["params"]["id"], b, text, lang), "words": words(_lang(desk))}
    add("POST", "/v1/asks/:id/check", check_post)
    add("GET", "/v1/asks/:id/check", lambda q: (200, {**D.check_get(desk, q["params"]["id"]),
                                                      "words": words(_lang(desk))}))

    def preview(req):
        b = _body(req)
        ask = b.pop("ask", None)
        out = D.preview(desk, req["params"]["id"], b, ask)
        return 200, page(desk, "preview", out)
    add("POST", "/v1/circles/people/:id/preview", preview)

    # -- trust circles
    def circles(req):
        v, st = desk.view(), desk.state()
        rel = SND.release_state(st)
        out = []
        for cid, c in v.circles.items():
            if c.get("deleted"):
                continue
            auto = {i: on for (tc, i), on in v.auto.items() if tc == cid}
            members = c.get("members") or []
            # `policy`: its policy.set3 body as signed, or null (none yet, or an old form, which shares no fact);
            # `blocks`: its list blocks (a policy.set3 with `blocked`, or an old Blocked record still its newest)
            old = None if c.get("set3") else c.get("policy")
            out.append({"id": cid, "members": members, "policy": c.get("policy") if c.get("set3") else None,
                        "blocks": bool((rel.policies.get(cid) or {}).get("blocks")),
                        # `blocked`: those of its people on a list that blocks (sender.blocked_by), who get
                        # nothing from this circle either, its automatic answers included: the app shows each with
                        # `circle.member.blocked` ({circle}: the blocking lists' names) instead of as a member
                        "blocked": _blocked_members(rel, members, cid),
                        "urgent": bool(c.get("urgent")), "budgets": v.budgets.get(cid),
                        "auto": S.auto_rows(desk, cid), "ticks": TK.ticks_of(old, auto),
                        "form": TK.form_of(old, auto, v.contours)})
        named = [{"id": k, "never_out": bool(c.get("never_out")), "quotable_ok": bool(c.get("quotable_ok")),
                  "kind": TK.part_kind(k, v.contours),
                  "name_sha": v.contour_names.get(k)}      # his signed name's hash (op contour.name); null: none yet
                 for k, c in v.contours.items() if not c.get("deleted")]
        out = page(desk, "circles", {
            # `contours`: his parts (and `never_out`, which can't be on); `intents`: for apps that still show the old
            # form, until they read `ticks`
            "circles": out, "contours": named,
            # `several`: everyone in more than one circle (each gets what every circle of theirs allows), for the app
            # to show the owner under `circle.several`, so a person placed twice by older records is never missed.
            # `blocked`: those of their circles that block (sender.blocked_by, the check every reader runs):
            # such a list blocks, so they get nothing from any circle, and the app says so once (circle.several.blocked)
            "several": [{"person": p, "circles": cs, "blocked": rel.blocked_by(p)} for p in sorted(v.person_circles)
                        if len(cs := v.circles_of(p)) > 1],
            "intents": [{"id": i, "precisions": list(p)} for i, p in F.PRECISIONS.items()],
            "versions": {f"{c}:{o}": n for (c, o), n in st.versions.items()}})
        out["words"] = {**out["words"], **TK.words(_lang(desk))}       # the registry's own: circles, kinds, levels
        return 200, out
    add("GET", "/v1/trust-circles", circles)

    def _blocked_members(rel, people, circle: str | None = None) -> list:
        """[{person, by: [circle]}] for each of `people` on a list that blocks other than `circle` (a list
        that blocks says so itself): they get nothing from any circle, only the polite no (sender.blocked_by)."""
        out = []
        for p in sorted(set(people)):
            by = [c for c in rel.blocked_by(p) if c != circle]
            if by:
                out.append({"person": p, "by": by})
        return out

    def _auto_leaves(checked, circles) -> None:
        """The auto_switch.set leaves of a save: each for a circle this save is about, and on only where automatic
        answers are available, for a template intent the circle grants above `none` as it is after this save
        (_intents_after): a switch over nothing shared would answer nothing."""
        v = desk.view()
        for i in checked["changes"]:
            body = i["leaf"]["body"]
            if i["leaf"]["op"] != "auto_switch.set":
                continue
            if body.get("circle") not in circles:
                raise HttpError(400, "bad_leaf", "a leaf names another circle")
            if body.get("on") and not desk.auto_answers:
                raise HttpError(409, "auto_unavailable", words(_lang(desk))["auto.unavailable"])
            if body.get("on") and body.get("intent") not in F.TEMPLATE_INTENTS:
                raise HttpError(422, "not_template", "only template intents answer automatically")
            if body.get("on") and not RN.granted(_intents_after(checked, body["circle"], v), body["intent"]):
                raise HttpError(422, "auto_ungranted", "the circle shares nothing of this kind of question")

    def _intents_after(checked, circle, v) -> dict:
        """The circle's {intent: level} once this save is applied: its last policy leaf here, else its policy now."""
        pol = (v.circles.get(circle) or {}).get("policy") or {}
        for i in checked["changes"]:
            b = i["leaf"]["body"]
            if b.get("circle") != circle:
                continue
            if i["leaf"]["op"] == "policy.set":
                pol = {"intents": dict(b.get("intents") or {})}
            elif i["leaf"]["op"] == "policy.set2":
                pol = TK.derive(b, v.contours) if TK.readable(b, v.contours) else {}
        return pol.get("intents") or {}

    def _set3_ok(checked) -> None:
        """Each policy.set3 every reader reads as signed (ticks.set3_ok), each of its lists of facts a sorted JSON
        list of refs: one they could not read would release nothing."""
        sent = {P.hx(raw): P.dcbor_decode(raw)["text"] for _, raw in checked.get("content") or []}
        for i in checked["changes"]:
            if i["leaf"]["op"] != "policy.set3":
                continue
            body = i["leaf"]["body"]
            if not TK.set3_ok(body):
                raise HttpError(422, "bad_policy", "a policy.set3 body is {circle, parts, facts_off, facts_on}: its "
                                "parts sorted, each once; `blocked: true` only with nothing ticked")
            for h in (body["facts_off"], body["facts_on"]):
                try:
                    text = sent[h] if h in sent else CH.load_content(desk.dir, h) if h is not None else None
                except (CH.ChainError, P.ProtoError, OSError, ValueError):
                    text = None
                if h is not None and TK.refs_of(text) is None:
                    raise HttpError(422, "bad_policy", "a list of facts is a sorted JSON list of fact refs")

    def _apply_with_auto(b, checked) -> dict:
        _set3_ok(checked)
        # a policy.set2 every reader reads as signed, or none: one it cannot read would release nothing
        set2 = [i["leaf"]["body"] for i in checked["changes"] if i["leaf"]["op"] == "policy.set2"]
        if set2 and not all(TK.readable(b2, desk.view().contours) for b2 in set2):
            raise HttpError(422, "bad_policy", "a policy.set2 body is {circle, kinds, parts, registry} of levels, "
                            "with `blocked: true` only when every kind is ask, off or never and no part is on")
        # the old form has no marker: a policy.set carrying `blocked` is refused, as a marker beside a tick is
        if any(i["leaf"]["op"] == "policy.set" and "blocked" in (i["leaf"]["body"] or {}) for i in checked["changes"]):
            raise HttpError(422, "bad_policy", "a policy.set never carries `blocked`: Blocked is a policy.set2")
        out = desk.apply(b, checked)
        last = {i["leaf"]["obj"]: i for i in checked["changes"] if i["leaf"]["op"] == "auto_switch.set"}
        # a switch off goes on the direct path too; a switch off, then on again, is on
        D.queue_signed_for_gate(desk, b, leaves=[i for i in last.values() if not i["leaf"]["body"].get("on")])
        return out

    # a new circle: its name, ticks and people, and its answers switches, under one signature
    def new_circle(req):
        b = _body(req)
        checked = desk.verify_envelope(b, frozenset({"circle.name", "policy.set", "policy.set2", "policy.set3",
                                                     "circle.members", "auto_switch.set", "contour.name"}))
        # its switches are the new circle's: the one circle this envelope names
        named = [i["leaf"]["body"].get("circle") for i in checked["changes"] if i["leaf"]["op"] == "circle.name"]
        if len(named) != 1:
            raise HttpError(400, "bad_leaf", "a new circle is one circle.name")
        _auto_leaves(checked, set(named))
        return 200, {"applied": _apply_with_auto(b, checked)}
    add("POST", "/v1/trust-circles", new_circle)

    def _for_circle(ops):
        def h(req):
            b = _body(req)
            checked = desk.verify_envelope(b, frozenset(ops))
            for i in checked["changes"]:
                if i["leaf"]["op"] == "contour.name":        # a topic's name, signed with the Save that ticks it
                    continue
                if i["leaf"]["body"].get("circle", i["leaf"]["body"].get("scope")) != req["params"]["id"]:
                    raise HttpError(400, "bad_leaf", "a leaf names another circle")
            _auto_leaves(checked, {req["params"]["id"]})
            return 200, {"applied": _apply_with_auto(b, checked)}
        return h
    # Save on a circle: its name, ticks, people, limits and answers switches, under one signature
    add("PATCH", "/v1/trust-circles/:id", _for_circle(
        {"circle.name", "policy.set", "policy.set2", "policy.set3", "circle.members", "budgets.set", "auto_switch.set",
         "contour.name"}))
    add("DELETE", "/v1/trust-circles/:id", _for_circle({"circle.delete"}))
    add("PUT", "/v1/trust-circles/:id/members", _for_circle({"circle.members"}))
    add("PUT", "/v1/trust-circles/:id/policy", _for_circle({"policy.set", "policy.set2", "policy.set3"}))

    def auto_get(req):
        w = words(_lang(desk))
        rows = S.auto_rows(desk, req["params"]["id"])
        for x in rows:
            x["line"] = PL.counted(w, "auto.line", x["unedited_in_row"], total=S.RECOMMENDED_UNEDITED)
        return 200, page(desk, "auto", {"explainer": _auto_explainer(desk, w), "rows": rows})
    add("GET", "/v1/trust-circles/:id/auto", auto_get)

    def auto_put(req):
        b = _body(req)
        checked = desk.verify_envelope(b, frozenset({"auto_switch.set"}))
        _auto_leaves(checked, {req["params"]["id"]})
        return 200, {"applied": _apply_with_auto(b, checked)}
    add("PUT", "/v1/trust-circles/:id/auto", auto_put)

    # -- proposed circles: one per job, per hobby, per family group, from his own parts (ticks.proposals). What he did
    # with each (renamed, deleted, accepted) is kept in circles.db's meta; nothing is shared until he signs one.
    def _proposals_done() -> dict:
        got = desk.db.meta(PROPOSALS_META, {})
        return got if isinstance(got, dict) else {}

    def _offered(v) -> list:
        done = _proposals_done()
        # a part some circle has on alone already has its circle; a circle of several parts (Work, Friends) does
        # not stop a part from getting one of its own
        alone = set()
        for c in v.circles.values():
            on = (c.get("policy") or {}).get("contours") or []
            if not c.get("deleted") and len(on) == 1:
                alone.add(on[0])
        out = TK.proposals(v.contours, alone, [k for k, x in done.items() if x.get("state") in ("accepted", "deleted")])
        for p in out:
            p["name"]["text"] = (done.get(p["id"]) or {}).get("name")       # his rename, or null: the part's name
        return out

    def _proposal(v, pid: str) -> dict:
        got = next((p for p in _offered(v) if p["id"] == pid), None)
        if got is None:
            raise HttpError(404, "no_proposal", "no such proposal")
        return got

    def _mark_proposal(pid: str, **kv) -> None:
        with desk.db.tx() as db:
            done = db.meta(PROPOSALS_META, {})
            done = done if isinstance(done, dict) else {}
            done[pid] = {**(done.get(pid) or {}), **kv}
            db.set_meta(PROPOSALS_META, done)

    def proposals_get(req):
        w = TK.words(_lang(desk))
        return 200, {"title": w["proposal.title"], "empty": w["proposal.none"], "words": w,
                     "proposals": _offered(desk.view())}
    add("GET", "/v1/trust-circles/proposals", proposals_get)

    def proposal_accept(req):
        """Accept a proposal: one new circle, its name, the proposal's ticks exactly as offered and the people he
        keeps, under his signature. Edited ticks are a Save on the circle afterwards, or a circle of his own."""
        pid = req["params"]["id"]
        b = _body(req)
        checked = desk.verify_envelope(b, frozenset({"circle.name", "policy.set2", "circle.members"}))
        v = desk.view()
        pr = _proposal(v, pid)
        named = [i["leaf"]["body"].get("circle") for i in checked["changes"] if i["leaf"]["op"] == "circle.name"]
        if len(named) != 1 or named[0] in v.circles:
            raise HttpError(400, "bad_leaf", "a proposal becomes one new circle: one circle.name")
        cid = named[0]
        if any(i["leaf"]["body"].get("circle") != cid for i in checked["changes"]):
            raise HttpError(400, "bad_leaf", "a leaf names another circle")
        set2 = [i["leaf"]["body"] for i in checked["changes"] if i["leaf"]["op"] == "policy.set2"]
        if set2 != [TK.set2_body(cid, pr["ticks"], v.contours)]:
            raise HttpError(409, "proposal_changed", "sign the proposal's ticks as they are offered now")
        # someone on a list that blocks would get nothing in the new circle either, while its reason says
        # what it shares: refused, nothing appended, and the app shows who and why (circle.member.blocked)
        people = [p for i in checked["changes"] if i["leaf"]["op"] == "circle.members"
                  for p in (i["leaf"]["body"].get("people") or []) if isinstance(p, str)]
        blocked = _blocked_members(SND.release_state(desk.state()), people)
        if blocked:
            raise HttpError(409, "blocked_member", words(_lang(desk))["circle.member.blocked.accept"], blocked=blocked)
        out = _apply_with_auto(b, checked)
        _mark_proposal(pid, state="accepted", circle=cid)
        return 200, {"applied": out, "circle": cid}
    add("POST", "/v1/trust-circles/proposals/:id/accept", proposal_accept)

    def proposal_rename(req):
        pid = req["params"]["id"]
        name = _body(req).get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > PROPOSAL_NAME_MAX \
                or unicodedata.normalize("NFC", name) != name or any(unicodedata.category(c)[0] == "C" for c in name):
            raise HttpError(422, "bad_name", f"a name of 1 to {PROPOSAL_NAME_MAX} characters, no hidden ones")
        _proposal(desk.view(), pid)
        _mark_proposal(pid, name=name.strip())
        return 200, {"renamed": pid}
    add("POST", "/v1/trust-circles/proposals/:id/rename", proposal_rename)

    def proposal_delete(req):
        pid = req["params"]["id"]
        _proposal(desk.view(), pid)
        _mark_proposal(pid, state="deleted")
        return 200, {"deleted": pid}
    add("POST", "/v1/trust-circles/proposals/:id/delete", proposal_delete)

    # -- people and askers
    add("POST", "/v1/circles/people", lambda q: (200, {"applied": _signed_change(
        desk, q, {"person.name", "circle.members", "person.registry"})}))
    # the first time someone in no circle asks: "Put Nina in Friends and family?" (desk_todo.place)
    add("POST", "/v1/circles/people/:id/place", lambda q: (200, {**TD.place(desk, q["params"]["id"], _body(q)),
                                                                  "words": words(_lang(desk))}))

    def askers(req):
        v = desk.view()
        rel = SND.release_state(desk.state())
        now = desk.clock()
        w = words(_lang(desk))
        people = {}
        for pid in set(v.people) | set(v.person_circles) | {a.person for a in v.askers.values()}:
            cs = v.circles_of(pid)          # `circle`: the one, for apps that show one (null in none or several)
            people[pid] = {"id": pid, "circle": cs[0] if len(cs) == 1 else None, "circles": cs,
                           # the lists that share nothing they are on: they get nothing (circle.member.blocked)
                           "blocked": rel.blocked_by(pid), "registry_id": v.people.get(pid, {}).get(
                "registry_id"), "widenings": v.widenings.get(pid, []), "invites": [], "devices": [],
                "budgets": v.budgets.get(pid), "held": bool(desk.db.one("SELECT 1 FROM holds WHERE person=?", pid))}
            since = now - desk.audit_days * DAY_MS                      # what the released ledger still holds
            told, trips = desk.ledger_days(pid, since), desk.ledger_trips(pid, since)
            people[pid]["summary"] = {"released_days": len(told), "released_trips": len(trips),
                                      "line": w["line.summary"].replace("{days}", str(len(told))).replace(
                                          "{trips}", str(len(trips)))}
        for a in v.askers.values():
            p = people.get(a.person)
            if p is None:
                continue
            regs = desk.db.q("SELECT * FROM creds WHERE asker=?", a.id)
            st_inv = "revoked" if a.revoked else ("used" if any(s == "confirmed" for s in a.creds.values()) else
                                                   "awaiting_confirmation" if regs else
                                                   "expired" if a.expires_at <= now else "not_opened")
            # "Joined on {date}", "Opened on {date}, …": the app fills {date} from opened_at, the first device's
            # registration
            p["invites"].append({"asker": a.id, "state": st_inv, "expires_at": a.expires_at,
                                 "opened_at": min((x["at"] for x in regs), default=None),
                                 "line": w[f"line.invite.{st_inv}"]})
            for x in regs:
                s = a.creds.get(x["cred_sha"], "registered")
                cp = desk.db.one("SELECT at FROM copied WHERE cred_sha=?", x["cred_sha"])
                p["devices"].append({"asker": a.id, "cred_sha256": x["cred_sha"], "cred_pub": x["cred_pub"],
                                     "state": s, "registered_at": x["at"], "copied_at": cp["at"] if cp else None,
                                     "line": w["line.device.copied" if cp else f"line.device.{s}"]})
        return 200, page(desk, "askers", {"host": desk.host or None, "can_invite": bool(desk.host),
                                          "invite_refused": None if desk.host else w["invite.refused.no_host"],
                                          "people": sorted(people.values(), key=lambda x: x["id"])})
    add("GET", "/v1/askers", askers)

    def invite(req):
        if not desk.host:
            raise HttpError(422, "no_host", words(_lang(desk))["invite.refused.no_host"])
        b = _body(req)
        checked = desk.verify_envelope(b, frozenset({"asker.invite"}))
        st = desk.state()

        def rules():
            # one live link asker per person (circles design §9.1): a re-invite names the person's asker id again; a
            # new id is refused while the person's link asker is not revoked as a whole. A peer asker is another
            # channel. Again under the write lock (apply): a concurrent invite for the same person is seen.
            live = {a.person: a.id for a in desk.view().askers.values() if a.channel == "link" and not a.revoked}
            for i in checked["changes"]:
                body = i["leaf"]["body"]
                if body.get("fingerprint") != st.fingerprint or not isinstance(body.get("expires_at"), int):
                    raise HttpError(422, "bad_invite", "the invite pins another genesis")
                if live.setdefault(body.get("person"), body.get("asker")) != body.get("asker"):
                    raise HttpError(422, "person_has_asker", words(_lang(desk))["invite.refused.person_has_asker"])
        rules()
        out = desk.apply(b, checked, recheck=rules)
        first = checked["changes"][0]["leaf"]["body"]
        return 200, {"asker": first["asker"], "host": desk.host, "fingerprint": st.fingerprint,
                     "expires_at": first["expires_at"], "applied": out}
    add("POST", "/v1/askers/invites", invite)
    add("POST", "/v1/askers/reinvite-all", invite)

    def nonce(req):
        b = _body(req)
        checked = desk.verify_envelope(b, frozenset({"asker.pending", "asker.nonce"}))
        for i in checked["changes"]:
            body = i["leaf"]["body"]
            if body.get("asker") != req["params"]["id"]:
                raise HttpError(400, "bad_leaf", "a leaf names another asker")
            if i["leaf"]["op"] == "asker.nonce":
                if len(P.unb64u(body.get("nonce") or "")) != 8:
                    raise HttpError(400, "bad_leaf", "the nonce is 64 bits")
        out = desk.apply(b, checked)
        D.queue_signed_for_gate(desk, b, kind="nonce",
                                leaves=[i for i in checked["changes"] if i["leaf"]["op"] == "asker.nonce"])
        return 200, {"applied": out}
    add("POST", "/v1/askers/:id/nonce", nonce)

    def confirm(req):
        b = _body(req)
        checked = desk.verify_envelope(b, frozenset({"asker.confirm"}))
        if [i["leaf"]["body"].get("asker") for i in checked["changes"]] != [req["params"]["id"]]:
            raise HttpError(400, "bad_leaf", "the leaf names another asker")
        out = desk.apply(b, checked)
        a = desk.view().askers.get(req["params"]["id"])
        if a is not None:                                  # what the phone asked: read and drafted now (desk_todo)
            desk.release_waiting(a.person)
        return 200, {"applied": out}
    add("POST", "/v1/askers/:id/confirm", confirm)

    def revoke(req):
        b = _body(req)
        checked = desk.verify_envelope(b, frozenset({"asker.revoke"}))
        if [i["leaf"]["body"].get("asker") for i in checked["changes"]] != [req["params"]["id"]]:
            raise HttpError(400, "bad_leaf", "the leaf names another asker")
        # an asker's channel is set where it is created and never changes; one created between this check and the
        # append has moved the leaf's base version, which apply checks again under its lock (409 stale)
        a = desk.view().askers.get(req["params"]["id"])
        if a is not None and a.channel == "peer" and checked["changes"][0]["leaf"]["body"].get("cred_sha256"):
            raise HttpError(400, "peer_device", "a peer asker has no devices: revoke the whole peer")
        out = desk.apply(b, checked)
        D.queue_signed_for_gate(desk, b)
        # revoking closes their asks (§7.6), answered or not: desk-gate sends nothing more to them; the ledger stays
        for x in desk.db.q("SELECT id FROM asks WHERE asker=? AND state IN ('open', 'new', 'declined', 'decided')",
                           req["params"]["id"]):
            desk.db.x("UPDATE asks SET state='closed' WHERE id=?", x["id"])
            desk.db.x("UPDATE decisions SET state='closed' WHERE ask=? AND state IN ('queued', 'undoing')", x["id"])
            desk.drop_open(x["id"])
        return 200, {"applied": out}
    add("DELETE", "/v1/askers/:id", revoke)

    def history(req):
        pid = req["params"]["id"]
        rows = desk.db.q("SELECT ask_id, at, sealed FROM audit WHERE person_id=? AND sealed != '' ORDER BY seq "
                         "DESC LIMIT 200", pid)
        return 200, page(desk, "history", {"items": [{"ask": x["ask_id"], "at": x["at"], "sealed": x["sealed"]}
                                                     for x in rows]})
    add("GET", "/v1/circles/people/:id/asks", history)

    # -- settings, changes, logs
    def settings(req):
        v = desk.view()
        w = words(_lang(desk))
        return 200, page(desk, "settings", {
            "owner_name": {"value": v.owner_name}, "digest": v.settings.get("digest") or {"times": ["09:00", "19:00"]},
            "quiet": v.settings.get("quiet"), "delivery": "slots",       # the only one there is: a stored value is ignored
            "send_now_line": w["delivery.nowUnavailable"], "urgent": [c for c, x in v.circles.items() if x.get("urgent")],
            "wording": [{"lang": k, "templates": v.wording.get(k) or {}, "defaults": dict(RN.pack(k)["t"])}
                        for k in RN.languages()],
            "calendars": [{"id": k, "class": c, "line": w[f"calendar.{c}" if c else "isThisYourCalendar"]}
                          for k, c in v.calendars.items()],
            "segments": {"sha": v.home_sha}, "trips": [{"id": k, "sha": t.get("sha"), "state": "confirmed", "sources": [],
                                                         "line": w["line.trip.confirmed"]} for k, t in v.trips.items()]
            + [{**{k: x for k, x in t.items() if k != "held"}, "sha": None,
                "state": "held" if t["held"] else "candidate",
                "line": w["line.trip.held" if t["held"] else "line.trip.found"]} for t in _found(desk, v)],
            "budgets": v.budgets_for(""), "asker_host": {
                "name": desk.host or None, "can_set": False,
                "line": w["line.askerHost"].replace("{host}", desk.host) if desk.host else w["invite.refused.no_host"]},
            "auto_explainer": {"title": w["title.auto"], "text": _auto_explainer(desk, w)}})
    add("GET", "/v1/circles-settings", settings)

    def changes(req):
        b = _body(req)
        checked = desk.verify_envelope(b, OPS.CHANGES_ROUTE)
        for i in checked["changes"]:
            x = i["leaf"]
            if x["op"] == "policy.widen" and x["body"].get("void") is not True:
                # "Remember for them" is gone (a circle is one level of access); one made before can still be voided,
                # and "add …?" for one answer rides with that answer's decision
                raise HttpError(422, "not_void", "a widening here can only void one made before")
            if x["op"] == "settings.set" and x["body"].get("key") == "delivery" and x["body"].get("value") != "slots":
                # desk-gate draws when an answer leaves and never sees this setting: it would promise what isn't so
                raise HttpError(409, "delivery_unavailable", words(_lang(desk))["delivery.nowUnavailable"])
        out = desk.apply(b, checked)
        D.queue_signed_for_gate(desk, b, leaves=[i for i in checked["changes"]
                                                 if i["leaf"]["op"] in ("stop.all", "heads.min")])
        return 200, {"applied": out}
    add("POST", "/v1/circles/changes", changes)

    def logs(req):
        st = desk.state()
        since = {}
        for part in (req["query"].get("since") or "").split(","):
            if ":" in part:
                c, n = part.split(":", 1)
                if c in P.CHAINS and n.isdigit():
                    since[c] = int(n)
        records, content = {}, {}
        for c in P.CHAINS:
            records[c] = []
            for rec in st.records[c][since.get(c, 0):]:
                with open(CH.record_path(desk.dir, c, rec.seq), "rb") as f:
                    records[c].append(P.b64u(f.read()))
                for v in rec.body.values():
                    if isinstance(v, str) and len(v) == 64 and all(ch in "0123456789abcdef" for ch in v):
                        p = os.path.join(desk.dir, "log", "content", f"{v}.cbor")
                        if os.path.exists(p):
                            with open(p, "rb") as f:
                                content[v] = P.b64u(f.read())
        with open(os.path.join(desk.dir, "anchor", "genesis.cbor"), "rb") as f:
            g = P.b64u(f.read())
        return 200, {"genesis": g, "records": records, "from": {c: since.get(c, 0) + 1 for c in P.CHAINS},
                     "content": content, "heads": dict(st.heads), "marks": desk.marks(),
                     "words": words(_lang(desk))}
    add("GET", "/v1/logs", logs)

    # -- for the gateway itself: new digests and urgent asks, long-polled (§8.1), and the audit head
    def events(req):
        cursor = int(req["query"].get("after") or 0)
        deadline = time.time() + min(LONG_POLL_S, float(req["query"].get("wait") or LONG_POLL_S))
        while True:
            ev = desk.events_after(cursor)
            if ev or time.time() >= deadline:
                return 200, {"events": ev, "cursor": ev[-1]["id"] if ev else cursor}
            with desk._wake:
                desk._wake.wait(timeout=max(0.05, min(1.0, deadline - time.time())))
    add("GET", "/v1/events", events)

    def audit_head(req):
        p = os.path.join(desk.dir, "desk", "audit-head.json")
        try:
            with open(p, encoding="utf-8") as f:
                return 200, json.load(f)
        except FileNotFoundError as e:
            raise HttpError(404, "no_head") from e
    add("GET", "/v1/audit-head", audit_head)
    return r


def _partial(desk: Desk, r, card: dict):
    """"Send the parts I can answer": the body of the drafted parts only, which the sender re-renders from the
    sender leaf's `parts` (PROTOCOL.md §10)."""
    drafted = [p["n"] for p in card["parts"] if p["status"] == "draft"]
    if not drafted or len(drafted) == len(card["parts"]):
        return None
    mat = D.material(desk, r, None, card)
    if mat is None:
        return None
    adjust = [{"n": n} for n in drafted]
    b = desk.render_body(mat["parse"], adjust, mat["policy"], mat["quotes"], mat["first_day"], mat["rows"],
                         mat["rel"], r, mat["his"])
    return None if b is None else {"parts": adjust, "text": b["text"], "preview": b["preview"]}


# the device-add relay (PROTOCOL.md §14): relayed only, 15 minutes, single use
PENDING_TTL_MS = 15 * 60_000


def _relay(desk: Desk, slot: str, value=None, take: bool = False):
    now = desk.clock()
    cur = desk.db.meta(slot)
    if cur and cur["until"] < now:
        cur = None
        desk.db.set_meta(slot, None)
    if value is not None:
        desk.db.set_meta(slot, {"until": now + PENDING_TTL_MS, "value": value})
        return value
    if take and cur:
        desk.db.set_meta(slot, None)
    return cur["value"] if cur else None


# ------------------------------------------------------------------------------------------------ desk-gate

def gate_router(desk: Desk) -> Router:
    r = Router()
    r.add("POST", "/v1/inbound", lambda q: (200, desk.inbound(_body(q))))

    def outbound(req):
        cursor = int(req["query"].get("after") or 0)
        D.ack_outbound(desk, cursor)
        deadline = time.time() + min(LONG_POLL_S, float(req["query"].get("wait") or LONG_POLL_S))
        while True:
            out = D.outbound_after(desk, cursor)
            if out["items"] or time.time() >= deadline:
                return 200, out
            with desk._wake:
                desk._wake.wait(timeout=max(0.05, min(1.0, deadline - time.time())))
    r.add("GET", "/v1/outbound", outbound)
    return r


# ------------------------------------------------------------------------------------------------ federation

class PeerCtx:
    """What a mounted federation module (frontdesk/peers.py, phase 4) gets: verify an owner envelope, the verified
    chains, append records, and write to the sealed audit."""

    def __init__(self, desk: Desk):
        self._desk = desk

    def verify_envelope(self, signed: dict, ops=frozenset(), text_ops=frozenset()) -> dict:
        """An approval-only op (peer.ask, peer.revocation) is never appended, so no base_version stops a second use:
        like a decision it must be recent (§8.2) and is spent once, by its id, counter and nonce."""
        checked = self._desk.verify_envelope(signed, frozenset(ops), text_ops=frozenset(text_ops))
        if any(it["leaf"]["op"] in OPS.NEVER_APPENDED for it in checked["changes"]):
            env, now = signed["env"], self._desk.clock()
            if not now - DECISION_VALID_MS <= env["ts"] <= now + 5 * 60_000:
                raise HttpError(422, "too_old", "an approval is valid for 24 hours")
            self._desk._replay_check(env, env["ts"] + DECISION_VALID_MS)
        return checked

    @property
    def chains(self):
        return self._desk.state()

    def view(self):
        return self._desk.view()

    def append(self, signed: dict, checked: dict | None = None) -> dict:
        """Append the change leaves of an envelope already verified with verify_envelope (pass its result)."""
        if checked is None:
            raise HttpError(400, "unverified", "verify the envelope first")
        return self._desk.apply(signed, checked)

    def audit(self, kind: str, person: str | None = None, ask: str | None = None, texts: dict | None = None) -> int:
        return self._desk.audit.append(kind, person, ask, texts, now_ms=self._desk.clock())

    def inbound_peer(self, ask_id: str, peer_fp: str, group: str, frame: dict, received_at: int | None,
                     root_pub: str | None = None) -> dict:
        """An ask from a bound peer becomes a card (channel "group"); an unknown or revoked root is refused (403)."""
        return self._desk.inbound_peer(ask_id, peer_fp, group, frame, received_at, root_pub)

    @property
    def peers_db_path(self) -> str:
        """The module's own durable state: backed up (connectors/platform/circles)."""
        return os.path.join(self._desk.dir, "desk", "peers.db")

    @property
    def peers_open_dir(self) -> str:
        """The module's clear text: never backed up, like the open asks beside it."""
        d = os.path.join(self._desk.open_dir, "peers")
        os.makedirs(d, mode=0o700, exist_ok=True)
        return d


def _found(desk, v) -> list:
    """The trips Suslik found, signed for someone or held, less every one he has spoken about (its id, or its days:
    the day signer drops those on its next run): each with "Not right?" in the apps, which signs a deleted
    `trip.confirm` of its id with its dates (his word wins over detection)."""
    store = RL.ReleaseStore(desk.dir, desk.state().components, desk.clock())
    return [t for t in store.found_trips() if t["id"] not in v.trips_owned
            and not any(a <= t["to"] and b >= t["from"] for a, b in v.trip_spans)]


def _auto_explainer(desk: Desk, w: dict) -> str:
    """What the automatic answers' screen says above its rows: how they work, or why there are none yet."""
    return w["auto.explainer" if desk.auto_answers else "auto.unavailable"]


# a decision of the owner's that has not gone and that an undo still takes back (an automatic one is in the summary). One
# for another Suslik goes to federation at once and its card with it, so the open list leaves it out
ON_ITS_WAY = "EXISTS(SELECT 1 FROM decisions d WHERE d.ask=a.id AND d.state IN ('queued','undoing','suspended') " \
    "AND d.kind != 'auto')"
NO_WAIT = {"unset": [], "waits_for": [], "waits_line": None}


def _declined(w: dict, r) -> dict | None:
    """A card he declined just now: nothing was sent; until `until` the app offers "Tell {person} no" (a refusal
    decision, signed), then the card goes."""
    if r["state"] != "declined":
        return None
    return {"until": r["decided_at"] + D.DECLINE_KEEP_MS, "person": r["person"], "title": w["declined"],
            "line": w["declined.line"], "tell_no": w["tellNo"]}         # the app fills {person} with their name


def _waits(w: dict, card: dict, held_by: list, unset: list, now: int) -> dict:
    """What a card waits for, and the line that says so: `unset`, what the owner has not set and its draft needs;
    `waits_for`, the readers it needs that hold it back now (core_readers), and the day signer while the card has no
    fresh rows or its flag statement has ended, whatever its marks say: it may have stopped."""
    days = card["ready_reason"] in ("stale", "checking", "no_draft")
    lacks = [x for x in unset if x["id"] == "owner_name" or days] if card["body"] is None else []
    needs = {"desk-gate"} if card["channel"] == "link" else set()
    if days:
        needs.add("day-signer")
    if any(p["intent"] in F.QUOTE_INTENTS for p in card["parts"]):
        needs.add("desk-export")
    old = card["ready_reason"] == "stale" or any(p["reason"] == "stale" for p in card["parts"]) or \
        (card["flag"] is not None and card["flag"]["obj"]["not_after"] <= now)
    first = ["day-signer"] if old else []
    waits = first + [r for r in held_by if r in needs and r not in first]
    return {"unset": [x["id"] for x in lacks], "waits_for": waits,
            "waits_line": lacks[0]["line"] if lacks else _waits_line(w, waits)}


def _waits_line(w: dict, waits: list) -> str | None:
    return w["decided.queued.waits"].replace("{reader}", w[f"reader.{waits[0]}"]) if waits else None


def _decided(w: dict, d, held_by: tuple | list = ()) -> dict | None:
    """An ask's decision for the Asks list: its state, slot and line; a refused one (a peer answer that will not go)
    with the reason it was given. A queued one's {time} is its slot_at, which the app fills; without one the line has
    no {time}. One that waits names what for, `waits_for`: the readers that must take in the owner's last change (desk-gate
    has looked at it and said so), else desk-gate itself while it takes nothing (its marks are missing)."""
    if d is None:
        return None
    line = w.get(f"decided.{d['state']}", "")
    if d["state"] == "queued" and d["slot_at"] is None:
        line = w["decided.queued.untimed"]
    payload = json.loads(d["payload"] or "{}")
    waits = (payload.get("waits") or [r for r in held_by if r == "desk-gate"]) if d["state"] == "queued" else []
    if d["state"] == "refused":
        code = payload.get("refused")
        line = line.replace("{reason}", w.get(f"peer.refused.{code}") or w.get("peer.refused.other", ""))
    return {"state": d["state"], "slot_at": d["slot_at"], "line": _waits_line(w, waits) or line,
            **({"waits_for": waits} if waits else {})}


def mount_peers(router: Router, desk: Desk, module) -> int:
    """Mount `module.ROUTES`, a list of (method, path, handler(ctx, request_json) -> (status, json)), on the owner
    listener. Paths are under /v1/peers or /v1/asks/outgoing; anything else is refused at mount time.

    desk-core hands a peer's answer over with `module.send_answer(ctx, item) -> {id, send_at}`, never under a lock
    of its own (core_decide.send_peer_answers), and again after a crash or a raised error: the module takes an answer
    once per `item["decision"]["C"]` and answers a repeat as it answered the first."""
    ctx = PeerCtx(desk)
    n = 0
    for method, path, handler in getattr(module, "ROUTES", []):
        if not (path.startswith("/v1/peers") or path.startswith("/v1/asks/outgoing")):
            raise ValueError(f"a federation route outside /v1/peers: {path}")

        def h(req, handler=handler):
            body = dict(req["body"] or {}) if isinstance(req["body"], dict) else {}
            body["_params"], body["_query"] = req["params"], req["query"]
            return handler(ctx, body)
        router.add(method, path, h)
        n += 1
    desk.peers = module
    start = getattr(module, "start", None)
    if start is not None:
        start(ctx)
    return n
