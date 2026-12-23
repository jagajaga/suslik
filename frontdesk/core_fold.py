# SPDX-License-Identifier: AGPL-3.0-only
"""desk-core's view of the verified chains (docs/CIRCLES.md §6.1, §8.2; the op bodies in suslik/docs/API.md "Ops").

A pure fold over chains.State: nothing here reads a file or trusts desk-core's own database. The senders keep their own
fold (frontdesk/sender.py `release_state`) and never take this one's word; both read the same records."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import proto as P
import render as R
import ticks as TK

# Intent and precision ids are the parser's closed schema, defined once in frontdesk/render.py (§6.3)
INTENTS = R.INTENTS
PRECISIONS = {k: v for k, v in R.LADDER.items() if k != "other"}
TEMPLATE_INTENTS = ("availability", "whereabouts", "plans", "meeting_request")
QUOTE_INTENTS = ("recommendation", "preference", "status")
DEFAULT_BUDGETS = {"asks_day": 10, "asks_month": 40, "first_week_day": 5, "first_week_total": 10, "days_ask": 120,
                   "days_month": 180, "quotes_week": 5, "repeat_days": 7, "gate_share": 100,
                   "global_days_month": None}


def finer(intent: str, a: str, b: str) -> str:
    order = PRECISIONS.get(intent, ("none",))
    ia = order.index(a) if a in order else 0
    ib = order.index(b) if b in order else 0
    return order[max(ia, ib)]


def coarser_or_equal(intent: str, a: str, b: str) -> bool:
    """a is at most as fine as b."""
    order = PRECISIONS.get(intent, ("none",))
    return a in order and b in order and order.index(a) <= order.index(b)


@dataclass
class Asker:
    id: str
    person: str
    token_sha256: str
    expires_at: int
    fingerprint: str
    seq: int
    creds: dict = field(default_factory=dict)        # cred_sha256 -> "pending" | "nonce_sent" | "confirmed" | "revoked"
    nonces: dict = field(default_factory=dict)       # cred_sha256 -> the signed record's seq
    revoked: bool = False
    suspended: bool = False
    channel: str = "link"
    root: str | None = None


@dataclass
class View:
    circles: dict = field(default_factory=dict)      # tc -> {members, policy, deleted, name_sha, urgent, members_seq}
    person_circles: dict = field(default_factory=dict)   # pe -> [tc]: every circle whose list names them, sorted
    people: dict = field(default_factory=dict)       # pe -> {name_sha, registry_id, moved_seq}
    widenings: dict = field(default_factory=dict)    # pe -> [widening]
    askers: dict = field(default_factory=dict)       # as -> Asker
    cred_askers: dict = field(default_factory=dict)  # cred_sha256 -> {as}: every asker the chain names it under
    budgets: dict = field(default_factory=dict)      # "default" | tc | pe -> budgets
    contours: dict = field(default_factory=dict)     # ct -> {never_out, quotable_ok, separate_storage, deleted, version}
    owner_name: str | None = None
    owner_lang: str = "en"
    wording: dict = field(default_factory=dict)
    auto: dict = field(default_factory=dict)         # (tc, intent) -> on
    stops: dict = field(default_factory=dict)        # record hash -> active
    holds_lifted: dict = field(default_factory=dict)  # pe -> seq of the newest hold.lift
    settings: dict = field(default_factory=dict)
    statements: dict = field(default_factory=dict)
    quotes: dict = field(default_factory=dict)
    trips: dict = field(default_factory=dict)        # tr -> the newest trip.confirm body, deleted ones left out
    trips_owned: set = field(default_factory=set)    # every trip id a trip.confirm names, deleted ones too
    trip_spans: list = field(default_factory=list)   # [from, to] of every trip.confirm body that names its dates
    substitutes: dict = field(default_factory=dict)  # ask -> parse
    slots: dict = field(default_factory=dict)
    home_sha: str | None = None
    calendars: dict = field(default_factory=dict)
    approver_names: dict = field(default_factory=dict)
    contour_names: dict = field(default_factory=dict)    # ct -> the newest signed name's content hash

    # -- policy questions ---------------------------------------------------------------------------------------

    @property
    def stopped(self) -> bool:
        return any(self.stops.values())

    def circles_of(self, person: str) -> list:
        """Every circle the person is in: circles are independent sets, and a person in several gets what each
        allows (the senders' sender.ReleaseState.policy_for is the one that counts)."""
        return list(self.person_circles.get(person) or [])

    def policies_of(self, person: str) -> list:
        return [p for p in (self.circles[c].get("policy") for c in self.circles_of(person)) if p is not None]

    def allowed(self, person: str, intent: str) -> str:
        """The finest precision this person may get for an intent: the finest of their circles', plus widenings
        (§8.4)."""
        pols = self.policies_of(person)
        if not pols or intent not in PRECISIONS:
            return "none"
        prec = "none"
        for pol in pols:
            intents = pol.get("intents") or {}
            if isinstance(intents, dict) and isinstance(intents.get(intent), str):
                prec = finer(intent, prec, intents[intent])
        for w in self.widenings.get(person, []):
            if w.get("intent") == intent and not w.get("once") and w.get("precision"):
                prec = finer(intent, prec, w["precision"])
        return prec

    def allowed_contours(self, person: str) -> set:
        out = {c for pol in self.policies_of(person) for c in pol.get("contours") or []}
        for w in self.widenings.get(person, []):
            if w.get("contour") and not w.get("once"):
                out.add(w["contour"])
        return {c for c in out if c in self.contours and not self.contours[c].get("deleted")
                and not self.contours[c].get("never_out")}

    def budgets_for(self, person: str) -> dict:
        b = dict(DEFAULT_BUDGETS)
        b.update({k: v for k, v in (self.budgets.get("default") or {}).items() if k in DEFAULT_BUDGETS})
        base, first = dict(b), True
        for c in self.circles_of(person):        # each budget the largest of their circles' (none: no limit)
            mine = {**base, **{k: v for k, v in (self.budgets.get(c) or {}).items() if k in DEFAULT_BUDGETS}}
            b = mine if first else {k: None if b[k] is None or mine[k] is None else max(b[k], mine[k]) for k in b}
            first = False
        b.update({k: v for k, v in (self.budgets.get(person) or {}).items() if k in DEFAULT_BUDGETS})
        return b

    def device_state(self, asker: str, cred_sha: str) -> str | None:
        a = self.askers.get(asker)
        if a is None or a.revoked:
            return None
        return a.creds.get(cred_sha)


def fold(st) -> View:
    v = View()
    for chain, apply in (("askers", _askers), ("changes", _changes), ("release", _release)):
        for rec in st.records[chain]:
            if not rec.in_batch:            # signed in a batch of decisions: on the chain, applied by no reader (§2)
                apply(v, rec)
    # circles are independent sets: a person is in every circle whose current list names them
    for cid, c in sorted(v.circles.items()):
        if c.get("deleted"):
            continue
        for p in c.get("members") or []:
            v.person_circles.setdefault(p, []).append(cid)
    # a policy.set2's levels mean what the registry says, by the parts as the newest contours.set has them
    for c in v.circles.values():
        if "set2" in (c.get("policy") or {}):
            body = c["policy"]["set2"]
            c["policy"] = {**TK.derive(body, v.contours), "set2": body}
    # moving a person voids their widenings (§6.1): only widenings signed after their newest move count
    for p, ws in v.widenings.items():
        moved = v.people.get(p, {}).get("moved_seq", 0)
        v.widenings[p] = [w for w in ws if w["seq"] > moved and not w.get("void")]
    return v


def _askers(v: View, rec) -> None:
    b, op = rec.body, rec.op
    aid = b.get("asker")
    if op in ("asker.invite", "asker.peer"):
        if op == "asker.invite":
            if rec.leaf.get("obj") != aid:                 # malformed (PROTOCOL.md §4): refused, nothing changes
                return
            a = Asker(aid, b.get("person"), b.get("token_sha256"), b.get("expires_at", 0), b.get("fingerprint"),
                      rec.seq)
        else:
            aid = rec.leaf["obj"]                          # a peer asker's obj is the asker, by definition
            a = Asker(aid, b.get("person"), "", 0, "", rec.seq, channel="peer", root=b.get("root"))
        old = v.askers.get(aid)
        if old is not None:                                # back again: devices as they were, revoked ones stay so
            a.creds, a.nonces = old.creds, old.nonces
            a.suspended = old.suspended                    # and it lifts no suspension: only suspend on:false does
        v.askers[aid] = a
        return
    a = v.askers.get(aid)
    if a is None:
        return
    cred = b.get("cred_sha256")
    if op in ("asker.pending", "asker.nonce", "asker.confirm"):
        if not P.cred_ok(cred):   # names no device (not 64 lowercase hex): changes nothing, in every reader
            return
        named = v.cred_askers.setdefault(cred, set())
        named.add(aid)
        if len(named) > 1:        # one device under two askers (a key re-registered through another's link, §7.1):
            for other in named:   # cut off for every asker that names it, in either order, for good (fail closed)
                if other in v.askers:
                    v.askers[other].creds[cred] = "revoked"
            return
    if op == "asker.pending" and cred and a.creds.get(cred) != "revoked":
        # a device registered while the whole asker is revoked is cut off with it: a re-invite (a new Asker that
        # keeps these creds) lets in only devices registered after it, as the gate does (§7.1)
        a.creds[cred] = "revoked" if a.revoked else a.creds.get(cred, "pending")
    elif op == "asker.nonce" and a.creds.get(cred) in ("pending", "nonce_sent"):
        a.creds[cred] = "nonce_sent"
        a.nonces[cred] = rec.seq
    elif op == "asker.confirm" and a.creds.get(cred) == "nonce_sent":
        a.creds[cred] = "confirmed"
    elif op == "asker.revoke":
        # a peer has no devices: any revoke naming it revokes the whole peer, as peer_binding, check_peer_proof and
        # federation read it; a cred that names no device (not 64 lowercase hex) revokes the whole asker too
        if P.cred_ok(cred) and a.channel != "peer":
            a.creds[cred] = "revoked"
        else:
            a.revoked = True
            for c in a.creds:
                a.creds[c] = "revoked"
    elif op == "asker.suspend" and isinstance(b.get("on"), bool):   # without `on` it is malformed: no change
        a.suspended = b["on"]


def _changes(v: View, rec) -> None:
    b, op = rec.body, rec.op
    if op == "person.name":
        v.people.setdefault(b.get("person"), {})["name_sha"] = b.get("name_sha")
    elif op == "person.registry":
        v.people.setdefault(b.get("person"), {})["registry_id"] = b.get("registry_id")
    elif op == "circle.name":
        c = v.circles.setdefault(b.get("circle"), {"members": [], "members_seq": 0})
        c["name_sha"], c["urgent"] = b.get("name_sha"), bool(b.get("urgent"))
    elif op == "contour.name":
        v.contour_names[b.get("contour")] = b.get("name_sha")
    elif op == "approver.name":
        v.approver_names[b.get("key")] = b.get("name_sha")
    elif op == "hold.lift":
        v.holds_lifted[b.get("person")] = rec.seq
    elif op == "settings.set":
        v.settings[b.get("key")] = b.get("value")
    elif op == "home.set":
        v.home_sha = b.get("sha")
    elif op == "calendar.classify":
        v.calendars[b.get("calendar")] = b.get("class")
    elif op == "slot.accept":
        v.slots[b.get("ask")] = b.get("sha")


def _release(v: View, rec) -> None:
    b, op = rec.body, rec.op
    if op == "policy.set":
        c = v.circles.setdefault(b.get("circle"), {"members": [], "members_seq": 0})
        c["policy"] = {"contours": list(b.get("contours") or []), "intents": dict(b.get("intents") or {}),
                       "trip_lead_days": b.get("trip_lead_days", 3), "quotes_auto": bool(b.get("quotes_auto")),
                       **({"registry": b["registry"]} if "registry" in b else {}),
                       # a marker the old form never carries: kept, so every reader takes it as a block (ticks.blocks)
                       **({"blocked": b["blocked"]} if "blocked" in b else {})}
        c.pop("set3", None)
    elif op == "policy.set2":
        c = v.circles.setdefault(b.get("circle"), {"members": [], "members_seq": 0})
        c["policy"] = {"set2": b}
        c.pop("set3", None)
    elif op == "policy.set3":
        # the body as signed: {circle, parts, facts_off, facts_on} (ticks.set3_read says what it releases); it tells
        # no intent and no contour
        c = v.circles.setdefault(b.get("circle"), {"members": [], "members_seq": 0})
        c["policy"], c["set3"] = dict(b), True
    elif op == "circle.members":
        # the senders' reading (ticks.members_of): one not of the documented shape empties the circle
        cid, people = TK.members_of(b, rec.leaf["obj"])
        if cid is None:
            return
        c = v.circles.setdefault(cid, {"members": [], "members_seq": 0})
        before = set(c.get("members") or [])
        c["members"], c["members_seq"] = (list(b["people"]) if people is not None else []), rec.seq
        for p in set(c["members"]) ^ before:
            v.people.setdefault(p, {})["moved_seq"] = rec.seq
    elif op == "circle.delete":
        c = v.circles.setdefault(b.get("circle"), {"members": [], "members_seq": 0})
        for p in c.get("members") or []:
            v.people.setdefault(p, {})["moved_seq"] = rec.seq
        c["deleted"], c["members"] = True, []
    elif op == "policy.widen":
        p = b.get("person")
        w = {k: b.get(k) for k in ("intent", "contour", "precision", "from_ask", "once", "void")}
        w["seq"], w["obj"] = rec.seq, rec.leaf["obj"]
        ws = [x for x in v.widenings.get(p, []) if x["obj"] != w["obj"]]
        v.widenings[p] = ws + [w]
    elif op == "budgets.set":
        v.budgets[b.get("scope") or "default"] = b
    elif op == "contours.set":
        v.contours = {c["id"]: dict(c) for c in b.get("contours") or [] if isinstance(c, dict) and "id" in c}
    elif op == "owner.name":
        v.owner_name, v.owner_lang = b.get("name"), b.get("lang") or v.owner_lang
    elif op == "wording.set":
        v.wording[b.get("lang")] = b.get("templates") or {}
    elif op == "auto_switch.set":
        v.auto[(b.get("circle"), b.get("intent"))] = bool(b.get("on"))
    elif op == "stop.all":
        v.stops[rec.hash] = True
    elif op == "lift.stop":
        if b.get("stop") in v.stops:
            v.stops[b["stop"]] = False
    elif op == "statement.mark":
        v.statements[rec.leaf["obj"]] = b
    elif op == "quote.mark":
        v.quotes[b.get("key")] = b
    elif op == "trip.confirm":
        if b.get("deleted"):                 # deleted, or a found trip he said is not right: not his trip
            v.trips.pop(b.get("trip"), None)
        else:
            v.trips[b.get("trip")] = b
        v.trips_owned.add(b.get("trip"))     # his word on this id, either way: a found trip with it is dropped
        if all(isinstance(b.get(k), str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", b[k]) for k in ("from", "to")) \
                and b["from"] <= b["to"]:
            v.trip_spans.append((b["from"], b["to"]))     # and on these days, whatever the found trip's id
    elif op == "parse.substitute":
        v.substitutes[b.get("ask")] = b.get("parse")
