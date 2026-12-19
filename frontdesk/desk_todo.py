# SPDX-License-Identifier: AGPL-3.0-only
"""The owner's two to-dos above his questions (GET /v1/asks `to_confirm` and `first_asks`; suslik/docs/API.md "Asks").

- **A phone to confirm.** A device that opened an invite and that he has not confirmed yet. desk-gate holds what it
  asks until the askers chain names it (PROTOCOL.md §12) and tells desk-core how many (`held`); what it asked after
  that waits here until `asker.confirm`. Neither is a question card: "It reaches you once you confirm that phone".
- **A person to place.** Someone in no circle who asked. There is no default circle: nothing is shared with a person
  in no circle, and their question waits, out of the question cards, until he puts them in one or more circles
  (`place`, one signed `circle.members` for each), which redrafts it.

desk-core never reads his messages: the circle Suslik suggests comes from graph-tools, through the gateway, which fills
`suggested` only for a circle `registry_circles` names (frontdesk/circle_parts.json's ready-made circles, matched by the
name he gave it). Nothing here is shown to an asker."""
from __future__ import annotations

import chains as CH
import plural as PL
import proto as P
import ticks as TK
from core_desk import DAY_MS, Desk, channel_of
from fdhttp import HttpError


def waiting(v, r) -> str | None:
    """Why an open ask is not a question card yet: "device", asked from a phone he has not confirmed; "circle", asked
    by someone in no circle. None: it is a card."""
    if channel_of(r) == "link" and v.device_state(r["asker"], r["cred_sha"]) != "confirmed":
        return "device"
    if not in_a_circle(v, r["person"]):
        return "circle"
    return None


def in_a_circle(v, person: str) -> bool:
    """Whether any circle he has not deleted lists the person: the one test of "in no circle" here, whether a person
    is in one circle or in several."""
    return any(person in (c.get("members") or []) for c in v.circles.values() if not c.get("deleted"))


def _cut_off_before(st, asker: str) -> int:
    """The signed time (ms) of this asker's newest whole-asker revoke, or -1: a device registered before it stays cut
    off in desk-gate after a re-invite (gate.cut_off), so it is nothing to confirm."""
    at = -1
    for rec in st.records["askers"]:
        if rec.op == "asker.revoke" and rec.body.get("asker") == asker and not rec.in_batch \
                and not isinstance(rec.body.get("cred_sha256"), str):
            at = max(at, rec.env["ts"])
    return at


def to_confirm(desk: Desk, v, w: dict) -> list:
    """Every device that opened an invite of a link asker not revoked, that he has not confirmed or revoked: whose
    invite, when it opened it, its state on the askers chain, and how many questions it asked that wait for the confirm
    (desk-gate's count, and those desk-core has from it). A device whose passkey may have been copied is not offered:
    its row on the person's page says so."""
    st, out = desk.state(), []
    for a in sorted(v.askers.values(), key=lambda a: a.id):
        if a.revoked or a.channel != "link":
            continue
        cut = _cut_off_before(st, a.id)
        for x in desk.db.q("SELECT cred_sha, cred_pub, at FROM creds WHERE asker=? ORDER BY at, cred_sha", a.id):
            state = a.creds.get(x["cred_sha"], "registered")
            if state in ("confirmed", "revoked") or x["at"] <= cut \
                    or desk.db.one("SELECT 1 FROM copied WHERE cred_sha=?", x["cred_sha"]):
                continue
            gate = desk.db.one("SELECT n FROM held_asks WHERE cred_sha=? AND asker=?", x["cred_sha"], a.id)
            here = desk.db.one("SELECT COUNT(*) AS n FROM asks WHERE asker=? AND cred_sha=? AND state IN ('new', "
                               "'open')", a.id, x["cred_sha"])
            n = (gate["n"] if gate else 0) + here["n"]
            out.append({"asker": a.id, "person": a.person, "circle": v.circle_of(a.person),
                        "cred_sha256": x["cred_sha"], "cred_pub": x["cred_pub"], "state": state,
                        "opened_at": x["at"], "held": n,
                        "line": PL.counted(w, "confirm.line", n) if n else w["confirm.line.none"]})
    return out


def _first(desk: Desk, st, person: str, since: int) -> bool:
    """Whether `since` is this person's first ask, as far as desk-core can know it for sure: nothing asked before it,
    and the person's first invite inside the window desk-core keeps asks for (audit_days); older, it may have
    forgotten an ask, so it never says "for the first time"."""
    if desk.db.one("SELECT 1 FROM asks WHERE person=? AND received_at < ? AND state != 'preview'", person, since):
        return False
    born = [rec.env["ts"] for rec in st.records["askers"]
            if rec.op in ("asker.invite", "asker.peer") and rec.body.get("person") == person]
    return bool(born) and min(born) >= desk.clock() - desk.audit_days * DAY_MS


def first_asks(desk: Desk, v, w: dict) -> list:
    """Every person in no circle with a question waiting (from a confirmed device, or a connected Suslik): the oldest
    first. `suggested` stays null here; the gateway fills it."""
    st, by = desk.state(), {}
    for r in desk.db.q("SELECT * FROM asks WHERE state='open' ORDER BY received_at, id"):
        if waiting(v, r) == "circle":
            by.setdefault(r["person"], []).append(r)
    out = []
    for person, rows in by.items():
        out.append({"person": person, "registry_id": v.people.get(person, {}).get("registry_id"), "circle": None,
                    "asks": [r["id"] for r in rows], "count": len(rows), "asked_at": rows[0]["received_at"],
                    "first": _first(desk, st, person, rows[0]["received_at"]), "suggested": None,
                    "line": w["first.waits" if len(rows) == 1 else "first.waits.more"]})
    return out


def registry_circles(desk: Desk, v) -> dict:
    """{ready-made circle id (circle_parts.json): tc_…} for each ready-made circle exactly one of his circles is named
    as, in a language Suslik speaks ("Friends and family"). One he renamed, or two of one name, name none: Suslik
    then suggests no circle rather than a wrong one."""
    t = TK.table()
    ids = [c["id"] for c in t["circles"]] + [t["blocked"]["id"]]
    names = {rid: {(t["words"][lang].get(f"circle.{rid}") or "").strip() for lang in t["words"]} - {""}
             for rid in ids}
    found: dict = {}
    for cid, c in sorted(v.circles.items()):
        if c.get("deleted") or not isinstance(c.get("name_sha"), str):
            continue
        try:
            text = CH.load_content(desk.dir, c["name_sha"])
        except (CH.ChainError, P.ProtoError, OSError, ValueError):
            text = None
        if not isinstance(text, str):
            continue
        for rid in ids:
            if text.strip() in names[rid]:
                found.setdefault(rid, []).append(cid)
    return {rid: cs[0] for rid, cs in found.items() if len(cs) == 1}


def place(desk: Desk, person: str, b: dict) -> dict:
    """POST /v1/circles/people/:id/place: he puts a person in no circle into one or more circles, the first time they
    ask. One signed `circle.members` for each circle: its list as it is, and this person (a circle signed twice says
    the same twice, or is stale at its base_version). A person
    already in a circle is changed with POST /v1/circles/changes instead (409 `placed`), which lists their widenings
    first. Applying it redrafts their waiting questions, which become cards."""
    checked = desk.verify_envelope(b, frozenset({"circle.members"}))
    bodies = [x["leaf"]["body"] for x in checked["changes"]]
    circles = [x.get("circle") for x in bodies]
    if not bodies:
        raise HttpError(400, "bad_leaf", "a circle.members for each circle")

    def rules():
        v = desk.view()
        if person not in v.people and person not in {a.person for a in v.askers.values()}:
            raise HttpError(404, "unknown_person", "no such person")
        for circle in circles:
            c = v.circles.get(circle) if isinstance(circle, str) else None
            if c is None or c.get("deleted"):
                raise HttpError(404, "unknown_circle", "no such circle")
        if in_a_circle(v, person):
            raise HttpError(409, "placed", "this person is in a circle: change their circles instead")
        for circle, body in zip(circles, bodies):
            people, before = body.get("people"), list(v.circles[circle].get("members") or [])
            if not isinstance(people, list) or len(people) != len(set(map(str, people))) \
                    or sorted(map(str, people)) != sorted(before + [person]):
                raise HttpError(422, "bad_members", "each circle's people as they are, and this person")
    rules()
    out = desk.apply(b, checked, recheck=rules)
    v = desk.view()
    released = [r["id"] for r in desk.db.q("SELECT * FROM asks WHERE person=? AND state='open' ORDER BY received_at, "
                                           "id", person) if waiting(v, r) is None]
    return {"applied": out, "person": person, "circles": list(dict.fromkeys(circles)), "released": released}
