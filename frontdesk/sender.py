# SPDX-License-Identifier: AGPL-3.0-only
"""The senders' checks (docs/CIRCLES.md §7.1 step 9, §16.1 "Release"; frontdesk/PROTOCOL.md §10).

desk-gate (and, in phase 4, federation and fed-signer) runs check_outbound on every answer desk-core hands it, and
sends nothing that fails. It trusts nothing desk-core says: the decision is checked against the approver chain the
sender verified itself, the policy is recomputed from log/release/, the body is rendered again from the signed rows,
and the released-days budget is counted in the sender's own ledger.

    release_state(chains_state) -> ReleaseState     the release chain folded: policies, members, widenings, wording,
                                                    budgets, marks, trips, auto switches, stops, heads.min, and the
                                                    askers chain's bindings. desk-core, desk-export, the day signer
                                                    and the senders all use it.
    check_outbound(item, state, ledger, now_ms) -> Outcome      pure; the caller records the outcome in its ledger
                                                                (Ledger.record) only once it has delivered.

Every refusal is a protocol code (Outcome.code); nothing in it echoes a body, a question or a name.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import re
from dataclasses import dataclass, field

import canonical as CN
import chains as CH
import compkey
import proto as P
import render as R
import ticks as TK

DAY_MS = 24 * 3600 * 1000
DECISION_TTL_MS = DAY_MS                   # a decision is valid for 24 hours (§8.2)
NONCE_TTL_MS = 2 * DAY_MS                  # nonces are kept 48 hours
CLOCK_SKEW_MS = 5 * 60 * 1000
MONTH_MS = 30 * DAY_MS
DEFAULT_BUDGET = {"days_ask": 120, "days_month": 180, "gate_share": 100}      # suslik/docs/API.md "Budgets"
ROW_SIGNER = {"day": "day-signer", "trip": "day-signer", "flags": "day-signer", "quote": "desk-export",
              "part": "desk-export"}
FOUND_TRIP = re.compile(r"^tf_[0-9a-f]{32}$")  # a found trip's id: graph-tools/trip_detect.py's evidence hash
PARSE_KEYS = {"asks", "about", "lang"}
PART_KEYS = {"intent", "range", "slot", "topic"}
BY_PART = "by_part"                        # a mark's receivers: every circle that ticks all of its parts


class Refusal(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ------------------------------------------------------------------------------------------------ the release fold

@dataclass
class ReleaseState:
    """What log/release/ (and the askers bindings) say now. Built only from verified records."""
    chains: CH.State
    contours: dict = field(default_factory=dict)        # id -> {version, never_out, quotable_ok, separate_storage,
    #                                                     kind (a part kind of the registry, or None)}
    contours_seq: int = 0
    policies: dict = field(default_factory=dict)        # circle -> {intents, contours, trip_lead_days, seq, blocks}; from
    #                                                     a policy.set2 also {parts, kinds, form: 2, set2: its body}
    members: dict = field(default_factory=dict)         # circle -> set(person): its newest circle.members
    joined: dict = field(default_factory=dict)          # (person, circle) -> seq of the record that put them there
    widenings: dict = field(default_factory=dict)       # person -> {obj: {intents, contours, seq}}
    once: dict = field(default_factory=dict)            # ask -> {obj: {person, intents, contours, seq}}
    undone: dict = field(default_factory=dict)          # ask the owner took back -> its newest asks.undo's seq
    wording: dict = field(default_factory=dict)         # lang -> {key: text}
    budgets: dict = field(default_factory=dict)         # scope -> body
    owner: dict = field(default_factory=dict)           # {name, lang}
    statements: dict = field(default_factory=dict)      # record hash -> {sha, contours, receivers, seq, obj}
    quotes: dict = field(default_factory=dict)          # record hash -> {key, sha256, contours, receivers, seq, obj}
    trips: dict = field(default_factory=dict)           # record hash -> {trip, sha, contours, receivers?, seq}
    trips_owned: dict = field(default_factory=dict)     # trip id -> seq of the owner's newest trip.confirm naming
                                                        # it, deleted ones too: his word on that trip overrides a
                                                        # found one with the same id ("Not right?")
    trip_spans: list = field(default_factory=list)      # [from, to] of every trip.confirm body that names its
                                                        # dates ("Not right?" does): no found trip on those days
    trip_shas: list = field(default_factory=list)       # the content of every trip.confirm ever signed, moved
                                                        # and deleted ones too (the day signer reads their dates)
    current: dict = field(default_factory=dict)         # obj -> record hash of its newest record
    auto: dict = field(default_factory=dict)            # (circle, intent) -> {on, seq, hash}
    stops: dict = field(default_factory=dict)           # stop record hash -> seq (not lifted)
    heads_min: dict = field(default_factory=dict)       # chain -> seq
    askers: dict = field(default_factory=dict)          # asker -> {person, channel, creds, revoked, suspended}
    change_envs: set = field(default_factory=set)       # hex C of every envelope that signed a change record
    env_widens: dict = field(default_factory=dict)      # hex C of an asks.decide1 -> [{leaf, person, from_ask}]

    def contour_ok(self, cid: str, for_fact: bool = False) -> bool:
        c = self.contours.get(cid)
        return bool(c) and not c.get("deleted") and not c.get("never_out") and (not for_fact or c.get("quotable_ok"))

    def marks_hold(self, contours, mark_seq: int) -> bool:
        """A quotable confirmation or trip confirmation stands only while none of its contours changed version
        (merge, split, description) or was deleted after the owner signed it (§5.5, §16.1 "Edits")."""
        return all(self.contours.get(c, {}).get("seq_changed", 1 << 60) < mark_seq for c in contours)

    def circles_of(self, person: str) -> list:
        """Every circle whose newest list names this person, sorted. Circles are independent sets: a person may be in
        several, and gets what each of them allows (`policy_for`)."""
        return sorted(c for c, ppl in self.members.items() if person in ppl)

    def blocked_by(self, person: str) -> list:
        """The person's circles whose policy, as signed, blocks (ticks.blocks: a policy.set2 carrying the signed marker
        `blocked`, as the registry's Blocked circle signs it, or an old-form policy.set that shares nothing, until he
        saves it again). A policy.set2 that shares nothing with no marker is no block: it adds nothing, and its people
        get what their other circles allow. A list that blocks is not a circle that adds nothing: anyone
        on it gets nothing from ANY circle, however many others they are in. No data, no automatic answer and no
        widening; only the polite no. The day signer, the senders and desk-core all ask this through `policy_for` and
        `auto_circle`, and desk-core shows the owner each such person in several circles (`several`)."""
        return [c for c in self.circles_of(person) if (self.policies.get(c) or {}).get("blocks")]

    def _one(self, person: str, circle: str, extra: list, joined: int) -> dict:
        """What one circle allows this person: its policy and the person's widenings, as policy_for had it when a
        person had one circle."""
        pol = self.policies[circle]
        intents = dict(pol["intents"])
        contours = {c for c in pol["contours"] if self.contour_ok(c)}
        for w in extra:
            if not w or w["seq"] < joined or w.get("person", person) != person:
                continue
            if any(not self.contour_ok(c) or self.contours[c].get("seq_changed", 0) > w["seq"] for c in w["contours"]):
                continue
            for i, p in w["intents"].items():
                if i in R.LADDER and p in R.LADDER[i] and (i not in intents or R.rank(i, p) > R.rank(i, intents[i])):
                    intents[i] = p
            contours |= set(w["contours"])
        intents = {i: p for i, p in intents.items() if i in R.LADDER and p in R.LADDER[i]}
        return {"intents": intents, "contours": contours, "where": intents.get("whereabouts", "none"),
                "trip_lead_days": pol.get("trip_lead_days", 3), "circle": circle, "registry": pol.get("registry"),
                "parts": {c: n for c, n in (pol.get("parts") or {}).items() if self.contour_ok(c)},  # never widened
                "facts_off": pol.get("facts_off") or frozenset(), "facts_on": pol.get("facts_on") or frozenset()}

    def policy_for(self, person: str, ask: str | None = None) -> dict:
        """{intents: {intent: precision}, contours: set, where, trip_lead_days, circles, parts: {contour: level},
        each: [one circle's policy]}. A person in no circle gets nothing; one in several gets the union of what each
        allows, and no more:

        - `each`: one policy per circle the person is in (sorted, those with a policy), each with the person's
          widenings. Anything of his parts (a trip, a quote, a part row, a mark's receivers) goes only where ONE
          circle allows all of it alone (`any_circle`): a part never reaches someone through a circle that has it
          off because another circle of theirs tells something else (its whereabouts, say).
        - the rest is the union, for what has no part: each intent at the finest any circle allows (a part of an
          answer is one intent), `where`, every contour any circle allows and each part at its highest level (for
          what the drafter is told is not ticked), the shortest lead.

        `parts` only from a policy.set2: a circle signed in the old form lets the drafter read no unmarked fact.
        Widenings made before the person's newest join into a circle they are in now are void, as is one naming a
        contour that is gone, merged, split or never_out. Monotonic: every contour must still be allowed by the newest
        contours.set. Someone on a list that blocks (`blocked`, blocked_by) gets nothing at all, as someone in
        no circle does, whatever their other circles allow."""
        circles = self.circles_of(person)
        blocked = self.blocked_by(person)
        out = {"intents": {}, "contours": set(), "where": "none", "trip_lead_days": None, "circles": circles,
               "registry": None, "parts": {}, "each": [], "blocked": blocked}
        if blocked:
            return out              # on a list that blocks: nothing from any circle, widenings included
        joined = max((self.joined.get((person, c), 0) for c in circles), default=0)
        extra = list(self.widenings.get(person, {}).values())
        if ask is not None:
            extra += [w for w in self.once.get(ask, {}).values() if w["person"] == person]
        out["each"] = [self._one(person, c, extra, joined) for c in circles if c in self.policies]
        for one in out["each"]:
            for i, p in one["intents"].items():
                if i not in out["intents"] or R.rank(i, p) > R.rank(i, out["intents"][i]):
                    out["intents"][i] = p
            out["contours"] |= one["contours"]
            for c, n in one["parts"].items():
                out["parts"][c] = n if c not in out["parts"] else max(out["parts"][c], n)
            lead = one["trip_lead_days"]
            out["trip_lead_days"] = lead if out["trip_lead_days"] is None else min(out["trip_lead_days"], lead)
            if one["registry"] is not None:
                out["registry"] = max(out["registry"] or 0, one["registry"])
        out["where"] = out["intents"].get("whereabouts", "none")
        return out

    def receives(self, person: str, receivers, mark_seq: int, contours=(), circle: str | None = None) -> bool:
        """A mark names this person, or `circle`, one they are in; a circle counts only for members who joined it
        before the owner signed the mark (adding a member is a widening, §5.6). `"by_part"`: `circle`'s policy ticks
        all of the mark's `contours` (at least one), whoever is in it now, as its ticks say today. A trip carries no
        receivers (`None`): the person's whereabouts precision decides. Always asked of one circle (`circle`, from
        policy_for's `each`): a mark goes through the circle that allows its parts, never through another one the
        person is also in. No circle: only a mark that names the person, or none."""
        if receivers is None:
            return True
        inside = circle is not None and person in self.members.get(circle, ())
        if receivers == BY_PART:
            pol = self.policies.get(circle) if inside else None
            return pol is not None and bool(contours) and all(c in pol["contours"] for c in contours)
        if not isinstance(receivers, dict):
            return False
        if person in (receivers.get("people") or []):
            return True
        return inside and circle in (receivers.get("circles") or []) \
            and self.joined.get((person, circle), 1 << 60) < mark_seq

    def budget(self, person: str, circle: str | None = None) -> dict:
        """Each budget the largest any of the person's circles has (the default where a circle sets none), then the
        person's own. An automatic answer goes through one circle (`circle`, auto_circle's) and takes that circle's
        own budgets, never a larger one of another circle the person is also in, then the person's own."""
        base = dict(DEFAULT_BUDGET)
        base.update({k: v for k, v in self.budgets.get("default", {}).items() if k in DEFAULT_BUDGET})
        circles = self.circles_of(person) if circle is None else [circle]
        b = dict(base)
        for i, c in enumerate(circles):
            mine = {**base, **{k: v for k, v in self.budgets.get(c, {}).items() if k in DEFAULT_BUDGET}}
            b = mine if i == 0 else {k: max(b[k], mine[k]) for k in DEFAULT_BUDGET}
        b.update({k: v for k, v in self.budgets.get(person, {}).items() if k in DEFAULT_BUDGET})
        return b

    def stopped(self) -> bool:
        return bool(self.stops)

    def auto_on(self, circle: str, intent: str) -> dict | None:
        a = self.auto.get((circle, intent))
        return a if a and a["on"] else None


def each(policy: dict) -> list:
    """The policies to check something of his parts against, one at a time: policy_for's `each` (one per circle the
    person is in), or the policy itself where it is one circle's (auto_policy) or the person is in none (it allows
    nothing, so the check refuses with the code it always had)."""
    return policy.get("each") or [policy]


# refusals that say only that a circle does not share this at all (the kind of thing, or a part of it, is off there):
# where another circle shares it and refuses for something else, that refusal says what really holds it back
NOT_SHARED_HERE = frozenset({"policy_intent", "policy_contour", "policy_part"})


def any_circle(policy: dict, check):
    """check(one circle's policy) for each circle in turn: the first that passes is what goes. A part is checked
    against one circle at a time, never against the union, so it never reaches someone through a circle that has it
    off. When none passes, the most specific refusal: the first circle's (by id) that shares the thing and refuses
    it for something else (its whereabouts, say), else the first circle's."""
    refused = []
    for one in each(policy):
        try:
            return check(one)
        except Refusal as e:
            refused.append(e)
    raise next((e for e in refused if e.code not in NOT_SHARED_HERE), refused[0])


def day_precision(policy: dict) -> str:
    """The finest a day row may say of his availability: the finest of the day intents."""
    return max((policy["intents"].get(i, "none") for i in R.DAY_INTENTS), key=lambda p: R.rank("availability", p))


def hours_allowed(policy: dict) -> bool:
    """Clock hours on a day row (its `times`, `local`) only where ONE circle tells both his segments and enough of
    where he is (R.hours_ok): never from one circle's segments and another's whereabouts. The day signer and the
    senders read it the same way."""
    return any(day_precision(one) == "segments" and R.hours_ok(one["where"]) for one in each(policy))


def _ids(x) -> list:
    return [i for i in x if isinstance(i, str)] if isinstance(x, list) else []


def _receivers(x) -> dict | str:
    if x == BY_PART:
        return BY_PART
    x = x if isinstance(x, dict) else {}
    return {"circles": _ids(x.get("circles")), "people": _ids(x.get("people"))}


# a policy.set3 circle tells no intent and no contour: only the facts it ticks, to the drafter (check_part_row)
SET3_BASE = {"intents": {}, "contours": frozenset(), "trip_lead_days": 3, "quotes_auto": False, "registry": None,
                   "parts": {}, "facts_off": frozenset(), "facts_on": frozenset()}


def release_state(st: CH.State) -> ReleaseState:
    """Fold the verified release and askers chains (PROTOCOL.md §4). A record whose body is not the documented shape
    is skipped, which only ever releases less."""
    rs = ReleaseState(chains=st)
    for chain in P.CHAINS:
        for rec in st.records[chain]:
            rs.change_envs.add(P.commitment(rec.env).hex())
    member_since: dict = {}
    for rec in st.records["release"]:
        op, b, seq, obj = rec.op, rec.body, rec.seq, rec.leaf["obj"]
        if rec.in_batch:
            continue                     # a change leaf rides only with one card's decision (asks.decide1), never a batch
        rs.current[obj] = rec.hash
        try:
            if op == "contours.set":
                new = {}
                for c in b["contours"]:
                    cid = c["id"]
                    old = rs.contours.get(cid)
                    flags = {k: bool(c.get(k)) for k in ("never_out", "quotable_ok", "separate_storage", "deleted")}
                    changed = old is None or old.get("version") != c.get("version") or old.get("deleted") != \
                        flags["deleted"]
                    new[cid] = {"version": c.get("version"), **flags, "kind": TK.part_kind(cid, {cid: c}),
                                "seq_changed": seq if changed else old.get("seq_changed", 0)}
                rs.contours, rs.contours_seq = new, seq
            elif op == "policy.set":
                intents = {i: p for i, p in (b.get("intents") or {}).items() if i in R.LADDER and p in R.LADDER[i]}
                rs.policies[b["circle"]] = {"intents": intents, "contours": _ids(b.get("contours")), "seq": seq,
                                            "blocks": TK.blocks(op, b),       # the old form: it shares nothing
                                            "trip_lead_days": int(b.get("trip_lead_days", 3)),
                                            "quotes_auto": bool(b.get("quotes_auto")),
                                            # saved in the registry's form (ticks.policy_body): its version
                                            "registry": b["registry"] if isinstance(b.get("registry"), int)
                                            and not isinstance(b["registry"], bool) else None}
            elif op == "policy.set2":      # read by the registry once every contours.set is in (below)
                rs.policies[b["circle"]] = {**TK.derive(None, {}), "seq": seq, "set2": b}
            elif op == "policy.set3":
                # his ticked parts and facts (ticks.set3_read): the drafter's part rows only, nothing else
                got = TK.set3_read(b, lambda h: CH.load_content(st.dir, h) if st.dir else None)
                rs.policies[b["circle"]] = {**SET3_BASE, "seq": seq, "blocks": got["blocks"],
                                            "parts": {c: 1 for c in sorted(got["parts"])},
                                            "facts_off": got["off"], "facts_on": got["on"]}
            elif op == "circle.members":
                # the whole list; one not of the documented shape empties the circle, never keeps the older list
                circle, people = TK.members_of(b, obj)
                if circle is None:
                    continue
                for p in (people or set()) - rs.members.get(circle, set()):
                    member_since[(p, circle)] = seq
                rs.members[circle] = people or set()
            elif op == "circle.delete":
                rs.members.pop(b["circle"], None)
                rs.policies.pop(b["circle"], None)
            elif op == "policy.widen":
                person, intent, contour = b["person"], b.get("intent"), b.get("contour")
                if rec.env["op"] == P.DECIDE_ONE:          # a Remember: it names the ask its card answers
                    if not b.get("from_ask"):
                        continue
                    rs.env_widens.setdefault(P.commitment(rec.env).hex(), []).append(
                        {"leaf": P.leaf_hash(rec.leaf).hex(), "person": person, "from_ask": b["from_ask"]})
                w = {"person": person, "seq": seq, "intents": {}, "contours": []}
                if intent is not None:
                    if intent not in R.LADDER or b.get("precision") not in R.LADDER[intent]:
                        continue
                    w["intents"] = {intent: b["precision"]}
                if contour is not None:
                    w["contours"] = [contour]
                if b.get("once"):
                    if b.get("from_ask"):
                        rs.once.setdefault(b["from_ask"], {})[obj] = w
                elif b.get("void"):
                    rs.widenings.get(person, {}).pop(obj, None)
                else:
                    rs.widenings.setdefault(person, {})[obj] = w
            elif op == "wording.set":
                rs.wording[b["lang"]] = {k: v for k, v in (b.get("templates") or {}).items()
                                         if isinstance(k, str) and isinstance(v, str)}
            elif op == "budgets.set":
                scope = obj.split(":", 1)[1]
                rs.budgets[scope] = {k: v for k, v in b.items() if k in DEFAULT_BUDGET and isinstance(v, int)}
            elif op == "owner.name":
                rs.owner = {"name": str(b["name"]), "lang": str(b["lang"])}
            elif op == "statement.mark":
                rs.statements = {h: m for h, m in rs.statements.items() if m["obj"] != obj}
                if b.get("sha"):
                    rs.statements[rec.hash] = {"sha": b["sha"], "contours": _ids(b.get("contours")), "seq": seq,
                                               "receivers": _receivers(b.get("receivers")), "obj": obj}
            elif op == "quote.mark":
                rs.quotes = {h: m for h, m in rs.quotes.items() if m["obj"] != obj}
                if b.get("sha256"):
                    rs.quotes[rec.hash] = {"key": b["key"], "sha256": b["sha256"], "obj": obj, "seq": seq,
                                           "contours": _ids(b.get("contours")),
                                           "receivers": _receivers(b.get("receivers"))}
            elif op == "trip.confirm":
                rs.trips = {h: m for h, m in rs.trips.items() if m["obj"] != obj}
                rs.trips_owned[str(b["trip"])] = seq
                if _iso(b.get("from")) and _iso(b.get("to")) and b["from"] <= b["to"]:
                    rs.trip_spans.append((b["from"], b["to"]))   # his word on these days, whatever the id
                if isinstance(b.get("sha"), str) and b["sha"] not in rs.trip_shas:
                    rs.trip_shas.append(b["sha"])
                if not b.get("deleted"):
                    rs.trips[rec.hash] = {"trip": b["trip"], "sha": b.get("sha"), "obj": obj, "seq": seq,
                                          "contours": _ids(b.get("contours")),
                                          "receivers": _receivers(b["receivers"]) if "receivers" in b else None}
            elif op == "auto_switch.set":
                rs.auto[(b["circle"], b["intent"])] = {"on": bool(b.get("on")), "seq": seq, "hash": rec.hash}
            elif op == "stop.all":
                rs.stops[rec.hash] = seq
            elif op == "lift.stop":
                rs.stops.pop(b.get("stop"), None)
            elif op == "heads.min":
                for c, n in (b.get("seqs") or {}).items():
                    if c in P.CHAINS:
                        rs.heads_min[c] = max(int(n), rs.heads_min.get(c, 0))     # never goes down
            elif op == "asks.undo":
                rs.undone[b["ask"]] = seq
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    for circle, pol in rs.policies.items():  # a policy.set2's levels mean what the registry says, by today's parts
        if "set2" in pol:
            # its parts no longer reach the drafter: his facts go only where a policy.set3 ticks them
            rs.policies[circle] = {**TK.derive(pol["set2"], rs.contours), "seq": pol["seq"], "set2": pol["set2"],
                                   "parts": {}, "blocks": TK.blocks("policy.set2", pol["set2"])}  # its signed marker
    for (p, circle), seq in member_since.items():
        if p in rs.members.get(circle, set()):
            rs.joined[(p, circle)] = seq
    named: dict = {}                     # cred_sha256 -> every asker the chain names it under
    for rec in st.records["askers"]:
        if not rec.in_batch:
            try:
                _fold_asker(rs.askers, named, rec)
            except (KeyError, TypeError):
                continue
    return rs


def _fold_asker(askers: dict, named: dict, rec) -> None:
    """One askers record, the fold every reader shares (vectors/askers-fold.json; desk-core's core_fold): a device
    goes pending, nonce_sent, confirmed, one record each and in that order; a whole-asker revoke revokes its devices,
    and one registered while it is revoked is revoked; a re-invite or a repeated `asker.peer` clears `revoked` and
    keeps every device and the suspension; a device named under two askers is revoked under both."""
    b, op = rec.body, rec.op
    if op in ("asker.invite", "asker.peer"):
        aid = rec.leaf["obj"]
        if op == "asker.invite" and aid != b.get("asker"):
            return                                       # malformed (PROTOCOL.md §4): nothing changes
        old = askers.get(aid) or {"creds": {}, "suspended": False}
        a = {"creds": old["creds"], "revoked": False, "suspended": old["suspended"], "person": b["person"],
             "channel": "link" if op == "asker.invite" else "group"}
        if op == "asker.peer":
            a["root"] = b.get("root")
        askers[aid] = a
        return
    a = askers.get(b.get("asker"))
    if a is None:
        return
    cred = b.get("cred_sha256")
    if op in ("asker.pending", "asker.nonce", "asker.confirm"):
        if not P.cred_ok(cred):                          # names no device (not 64 lowercase hex): no change
            return
        names = named.setdefault(cred, set())
        names.add(b["asker"])
        if len(names) > 1:                               # one device under two askers: cut off under both
            for other in names:
                if other in askers:
                    askers[other]["creds"][cred] = "revoked"
            return
    state = a["creds"].get(cred) if P.cred_ok(cred) else None    # a list or a map is no key, and never hashed
    if op == "asker.pending" and cred and state != "revoked":
        a["creds"][cred] = "revoked" if a["revoked"] else (state or "pending")
    elif op == "asker.nonce" and state in ("pending", "nonce_sent"):
        a["creds"][cred] = "nonce_sent"
    elif op == "asker.confirm" and state == "nonce_sent":
        a["creds"][cred] = "confirmed"
    elif op == "asker.revoke":
        # a peer has no devices, and a cred that names none (not 64 lowercase hex) is no device: the whole asker
        if P.cred_ok(cred) and a["channel"] != "group":
            a["creds"][cred] = "revoked"
        else:
            a["revoked"] = True
            for c in a["creds"]:
                a["creds"][c] = "revoked"
    elif op == "asker.suspend" and isinstance(b.get("on"), bool):     # without a boolean `on`: no change
        a["suspended"] = b["on"]


# ------------------------------------------------------------------------------------------------ the ledger

@dataclass
class Ledger:
    """The sender's own ledger: released days per person, nonces, counters, decided asks, envelopes that carried a
    change leaf, automatic answers. Plain data, saved by the sender as JSON."""
    released: list = field(default_factory=list)        # [{person, days, at}]
    nonces: dict = field(default_factory=dict)          # nonce -> {c: hex C, at}: one nonce, one envelope
    ctrs: dict = field(default_factory=dict)            # "key:ctr" -> {c: hex C, at}: one counter, one envelope
    asks: dict = field(default_factory=dict)            # ask -> at
    envs: dict = field(default_factory=dict)            # hex C -> ask: an asks.decide1 envelope sends one ask only
    auto: list = field(default_factory=list)            # [{ask, person, intents, days, at}]: the daily summary

    def days_since(self, person: str, since: int) -> int:
        return sum(r["days"] for r in self.released if r["person"] == person and r["at"] >= since)

    def record(self, out: "Outcome", now: int) -> None:
        if not out.ok:
            return
        self.released.append({"person": out.person, "days": out.released_days, "at": now})
        if out.nonce:
            self.nonces[out.nonce] = {"c": out.c_hex, "at": now}
            self.ctrs[out.ctr_key] = {"c": out.c_hex, "at": now}
            self.envs[out.c_hex] = out.ask
        self.asks[out.ask] = now
        if out.auto:
            self.auto.append({"ask": out.ask, "person": out.person, "intents": out.intents, "days": out.released_days,
                              "at": now})
            self.auto = [a for a in self.auto if a["at"] >= now - 2 * DAY_MS]
        cut = now - max(NONCE_TTL_MS, MONTH_MS)
        self.released = [r for r in self.released if r["at"] >= now - MONTH_MS]
        self.nonces = {k: v for k, v in self.nonces.items() if v["at"] >= now - NONCE_TTL_MS}
        self.ctrs = {k: v for k, v in self.ctrs.items() if v["at"] >= cut}

    def replayed(self, c_hex: str, nonce: str, ctr_key: str, ask: str) -> bool:
        """A batch shares one envelope (one nonce, one counter), so each of its decisions goes once by its ask id (a
        sender leaf names exactly one ask). A nonce or counter already seen under another envelope is a replay."""
        n, c = self.nonces.get(nonce), self.ctrs.get(ctr_key)
        return (n is not None and n["c"] != c_hex) or (c is not None and c["c"] != c_hex) or ask in self.asks

    def to_json(self) -> str:
        return json.dumps(dataclasses.asdict(self), sort_keys=True)

    @classmethod
    def from_json(cls, s: str) -> "Ledger":
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in json.loads(s).items() if k in known})   # a retired field is dropped


# ------------------------------------------------------------------------------------------------ the state a sender holds

GATE_CHAINS = ("approvers", "askers", "release")   # desk-gate's mounts (docs/CIRCLES.md §4): never `changes`


@dataclass
class SenderState:
    """What the sender verified itself: the chains (chains.verify of its own mounts), the fold, the newest signed heads
    it has seen of each signer ({obj, sig, by}: days-head/ and release-head/), its channel, and the asks it received,
    by ask id: {asker, ask: {text, owner_only, lang, tz}, received_at, asked_at: the ms signed with it}."""
    rel: ReleaseState
    heads: dict
    channel: str
    asks: dict
    chains: tuple = P.CHAINS        # the chains this sender verified itself; desk-gate passes GATE_CHAINS


@dataclass
class Outcome:
    ok: bool
    code: str
    ask: str = ""
    person: str = ""
    asker: str = ""
    body: str = ""
    released_days: int = 0
    receipt: dict | None = None
    nonce: str = ""
    ctr_key: str = ""
    c_hex: str = ""
    auto: bool = False
    intents: list = field(default_factory=list)
    bind: dict | None = None


def _need(cond, code: str) -> None:
    if not cond:
        raise Refusal(code)


def _signed(o, kind: str, rel: ReleaseState, signer: str | None = None) -> dict:
    """A component-signed object {obj, sig, by} whose key is the one the approver chain enrolled for `by`."""
    _need(isinstance(o, dict) and set(o) == {"obj", "sig", "by"}, "signed_shape")
    by = o["by"]
    _need(signer is None or by == signer, "wrong_signer")
    pub = rel.chains.components.get(by)
    _need(pub is not None, "unknown_signer")
    _need(P.component_verify(pub, by, kind, o["obj"], o["sig"]), "bad_component_signature")
    obj = o["obj"]
    _need(isinstance(obj, dict) and obj.get("v") == P.VERSION, "bad_version")
    return obj


def _pos(rel: ReleaseState, chain: str, head) -> int:
    p = rel.chains.positions[chain].get(head) if isinstance(head, str) else None
    _need(p is not None, "unknown_head")
    return p


def _fresh(obj: dict, rel: ReleaseState, head: dict | None, now: int, chains=P.CHAINS) -> None:
    """Not past not_after; heads and export_seq at least the newest signed head seen and every heads.min. `heads`
    names all four chains (the signer saw them all), but only the `chains` this sender verified can be compared: a
    head on a chain it does not mount (desk-gate never mounts `changes`) is neither known nor refused."""
    _need(isinstance(obj.get("not_after"), int) and obj["not_after"] > now, "stale")
    heads = obj.get("heads")
    _need(isinstance(heads, dict) and set(heads) == set(P.CHAINS), "stale")
    for c in chains:
        p = _pos(rel, c, heads[c])
        _need(p >= rel.heads_min.get(c, 0), "below_heads_min")
        if head is not None:
            _need(p >= _pos(rel, c, head["heads"][c]), "older_than_head")
    if head is not None:
        _need(isinstance(obj.get("export_seq"), int) and obj["export_seq"] >= head["export_seq"], "older_than_head")


def _head(state: SenderState, signer: str):
    """The newest signed head seen of this signer. None seen yet: nothing of it can be shown fresh, so refuse."""
    h = state.heads.get(signer)
    _need(h is not None, "no_head")
    return _signed(h, "head", state.rel, signer)


def check_parse(p) -> dict:
    """§6.3's closed schema, exactly."""
    _need(isinstance(p, dict) and set(p) == PARSE_KEYS, "bad_parse")
    _need(isinstance(p["asks"], list) and 1 <= len(p["asks"]) <= 3, "bad_parse")
    _need(p["about"] in ("owner", "someone_else", "unclear") and isinstance(p["lang"], str), "bad_parse")
    for a in p["asks"]:
        _need(isinstance(a, dict) and set(a) == PART_KEYS and a["intent"] in R.INTENTS, "bad_parse")
        if a["range"] is not None:
            try:
                R.dates_of(a["range"])
            except R.RenderError as e:
                raise Refusal("bad_parse") from e
        if a["slot"] is not None:
            _need(a["intent"] == "meeting_request", "bad_parse")
            try:
                R._slot({"slot": a["slot"]})
            except R.RenderError as e:
                raise Refusal("bad_parse") from e
        t = a["topic"]
        _need(t is None or (isinstance(t, list) and len(t) <= 3 and all(
            isinstance(s, list) and len(s) == 2 and all(isinstance(x, int) and not isinstance(x, bool) for x in s)
            and 0 <= s[0] < s[1] and s[1] - s[0] <= 80 for s in t)), "bad_parse")
    return p


def _clamp(rng: dict, today: dt.date) -> dict | None:
    a, b = R._date(rng["from"]), R._date(rng["to"])
    a, b = max(a, today), min(b, today + dt.timedelta(days=R.HORIZON_DAYS - 1))
    return {"from": a.isoformat(), "to": b.isoformat()} if a <= b else None


def _within(inner: dict, outer: dict) -> bool:
    return R._date(outer["from"]) <= R._date(inner["from"]) <= R._date(inner["to"]) <= R._date(outer["to"])


def _his_range(entry: dict) -> dict:
    """The day signer's dates for one part as a range: they run on without a gap, or the statement is not one."""
    ds = [R._date(d) for d in entry["dates"]]
    _need(ds and all(b - a == dt.timedelta(days=1) for a, b in zip(ds, ds[1:])), "wrong_statement")
    return {"from": entry["dates"][0], "to": entry["dates"][-1]}


def resolve_parts(parse: dict, adjust, policy: dict, quotes: dict, today: str, his: dict | None = None) -> list[dict]:
    """The parts a template body answers, from the signed parse, the person's policy now, and the owner's Adjust
    (which only narrows). desk-core drafts with this and every sender recomputes it, so both render the same parts.

    - `adjust`: None (every part), or [{n, precision?, range?, meeting?}] (only these parts: "Send the parts I can
      answer"); `n` is the part's index in parse.asks.
    - `quotes`: {str(n): [quote row ids]}, desk-core's ranked choice for quote parts (bound by the body hash).
    - `today`: the first day the rows cover (the day manifest's `from`); ranges are clamped to the day
      signer's horizon, today .. today + 365 (`render.HORIZON_DAYS` days).
    - `his`: the day signer's his-days statement, {n: entry} (check_hisdays). With it a part that tells days answers
      HIS dates, the entry's, and nothing else: no clamp at `today` (the statement fixed what is left when the card
      was drafted), an Adjust's `range` in his dates (his_part_code), `cut` and `name_place` for render.
    """
    t0 = R._date(today)
    if adjust is None:
        adjust = [{"n": n} for n in range(len(parse["asks"]))]
    _need(isinstance(adjust, list) and adjust, "bad_adjust")
    seen = set()
    parts = []
    for adj in adjust:
        _need(isinstance(adj, dict) and set(adj) <= {"n", "precision", "range", "meeting"}, "bad_adjust")
        n = adj.get("n")
        _need(isinstance(n, int) and 0 <= n < len(parse["asks"]) and n not in seen, "bad_adjust")
        seen.add(n)
        a = parse["asks"][n]
        intent = a["intent"]
        _need(intent != "other" and parse["about"] == "owner", "no_template")
        allowed = policy["intents"].get(intent, "none")
        precision = adj.get("precision", allowed)
        _need(precision in R.LADDER[intent], "bad_adjust")
        _need(R.rank(intent, precision) <= R.rank(intent, allowed), "widens_policy")
        _need(R.rank(intent, precision) > 0, "policy_intent")
        part = {"n": n, "intent": intent, "range": None, "slot": None, "precision": precision,
                "where": policy["where"], "meeting": None, "quotes": [], "cut": {}, "name_place": False}
        entry = his.get(n) if his is not None and day_bound(intent) else None
        _need(his is None or not day_bound(intent) or entry is not None, "wrong_statement")
        if entry is not None:
            code = his_part_code(entry, adj.get("range"))
            _need(code == "ok", code)
            part["cut"], part["name_place"] = dict(entry["cut"]), entry["name_place"]
            his_rng = adj.get("range", _his_range(entry))
        if intent in R.QUOTE_INTENTS:
            part["quotes"] = list(quotes.get(str(n)) or [])
            _need("range" not in adj and "meeting" not in adj, "bad_adjust")
        elif intent == "meeting_request":
            _need(a["slot"] is not None and "range" not in adj, "bad_adjust")
            part["slot"] = a["slot"]
            mode = adj.get("meeting")
            _need(mode in (None, "accept", "suggest"), "bad_adjust")
            part["meeting"] = mode
            if mode == "suggest":
                part["range"] = _clamp(R.week_of(a["slot"]["start"]), t0 + dt.timedelta(days=1))   # never today
                part["cut"], part["name_place"] = {}, False         # days of the slot's week, said as days
            elif entry is not None:
                part["range"] = his_rng                               # his date(s) of the slot
            else:
                part["range"] = _clamp({"from": a["slot"]["start"][:10], "to": a["slot"]["start"][:10]}, t0)
            _need(part["range"] is not None, "past")
        elif entry is not None:
            _need(a["range"] is not None and "meeting" not in adj, "no_range")
            part["range"] = his_rng
        else:
            _need(a["range"] is not None and "meeting" not in adj, "no_range")
            rng = _clamp(a["range"], t0)
            _need(rng is not None, "past")
            if "range" in adj:
                try:
                    R.dates_of(adj["range"])
                except R.RenderError as e:
                    raise Refusal("bad_adjust") from e
                _need(_within(adj["range"], rng), "widens_range")
                rng = adj["range"]
            part["range"] = rng
        parts.append(part)
    return sorted(parts, key=lambda p: p["n"])


# ------------------------------------------------------------------------------------------------ the checks

def check_decision(dec: dict, rel: ReleaseState, now: int, auto: bool = False,
                   chains=P.CHAINS) -> tuple[dict, dict, dict]:
    """The decision envelope: (env, page leaf, sender leaf), or a Refusal. The key must be a valid approver at the
    head the owner signed against and at the sender's current head. Only the heads of the `chains` this sender
    verified are looked up; the envelope still names all four, and the approver's signature covers them."""
    _need(isinstance(dec, dict) and {"env", "page", "sender", "sig"} <= set(dec), "no_envelope")
    env, sig = dec["env"], dec["sig"]
    try:
        P.check_env(env)
    except P.ProtoError as e:
        raise Refusal("no_envelope") from e
    _need(env["op"] in P.DECIDE_OPS, "wrong_op")
    st = rel.chains
    for c in chains:
        _need(env["heads"][c] in st.positions[c], "unknown_head")
    at = st.positions["approvers"][env["heads"]["approvers"]]
    _need(st.key_valid(env["key"], at) and st.key_valid(env["key"]), "key_not_valid")
    pub = st.approvers[env["key"]].pub
    _need(now - env["ts"] <= DECISION_TTL_MS and env["ts"] <= now + CLOCK_SKEW_MS, "decision_expired")
    leaves = {}
    for side in ("page", "sender"):
        it = dec[side]
        _need(isinstance(it, dict) and set(it) == {"leaf", "index", "path"}, "no_envelope")
        _need(P.verify_leaf(env, it["leaf"], it["index"], it["path"], sig, pub), "bad_signature")
        leaves[side] = it["leaf"]
    page, snd = leaves["page"], leaves["sender"]
    _need(page.get("t") == "decision.page" and snd.get("t") == "decision.sender", "bad_leaf")
    _need(set(page) == P.PAGE_KEYS, "bad_leaf")
    _need(snd.get("page_leaf") == P.leaf_hash(page).hex(), "page_leaf_mismatch")
    for k in ("ask", "ask_sha256", "body_sha256", "to"):
        _need(page[k] == snd.get(k), "page_leaf_mismatch")
    _need(page["heads_approvers"] == env["heads"]["approvers"], "page_leaf_mismatch")
    _need(snd.get("do") == "send" and snd.get("kind") in ("template", "owner", "refusal"), "bad_leaf")
    return env, page, snd


def _check_change_leaf(dec, env, rel, c_hex) -> None:
    """A change leaf rides only with one card's decision (Remember, a substitute parse): under `asks.decide1`, which
    `_check` holds to page leaf 0, sender leaf 1 and no other decision. Under the batch op it is refused."""
    if c_hex in rel.change_envs or dec.get("substitute"):
        _need(env["op"] == P.DECIDE_ONE, "change_in_batch")


def check_outbound(item: dict, state: SenderState, ledger: Ledger, now: int) -> Outcome:
    """Every check of §7.1 step 9. Never raises: a fault anywhere is a refusal."""
    try:
        return _check(item, state, ledger, now)
    except Refusal as r:
        return Outcome(False, r.code)
    except CN.Refused as e:
        return Outcome(False, f"canonical_{e.code}")
    except R.RenderError:
        return Outcome(False, "render")
    except (CH.ChainError, P.ProtoError):
        return Outcome(False, "malformed")
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return Outcome(False, "malformed")


def _check(item: dict, state: SenderState, ledger: Ledger, now: int) -> Outcome:
    rel = state.rel
    _need(isinstance(item, dict) and item.get("type") in ("answer", "auto"), "malformed")
    _need(not rel.stopped(), "stopped")
    ask_id = item.get("ask")
    asked = state.asks.get(ask_id)
    _need(asked is not None, "unknown_ask")
    ask_hash = P.ask_sha256(asked["ask"])
    if item["type"] == "auto":
        out = _check_auto(item, state, ledger, now, ask_hash)
    else:
        out = _check_answer(item, state, ledger, now, asked, ask_hash)
    # last, after every check that voids: a suspension holds the decision until the lift (PROTOCOL.md §10)
    _need(not rel.askers[asked["asker"]]["suspended"], "asker_suspended")
    return out


def _check_answer(item: dict, state: SenderState, ledger: Ledger, now: int, asked: dict, ask_hash: str) -> Outcome:
    """An owner-signed answer (`type: "answer"`): every check but the stop and the suspension, which _check makes."""
    rel, ask_id = state.rel, item.get("ask")
    dec = item.get("decision")
    env, page, snd = check_decision(dec, rel, now, chains=state.chains)
    c_hex = P.commitment(env).hex()
    _need(snd.get("ask") == ask_id and snd["ask_sha256"] == ask_hash, "wrong_ask")
    # taken back (asks.undo): only a decision the owner signed with that undo in sight may leave. By position in the
    # chain, not by clock: the decision that was taken back never saw its own undo
    _need(_pos(rel, "release", env["heads"]["release"]) >= rel.undone.get(ask_id, 0), "undone")
    nonce, ctr_key = env["nonce"], f"{env['key']}:{env['ctr']}"
    _need(not ledger.replayed(c_hex, nonce, ctr_key, ask_id), "replay")
    _check_change_leaf(dec, env, rel, c_hex)
    single = env["op"] == P.DECIDE_ONE
    if single:       # one card's envelope: page leaf 0, sender leaf 1, and no other decision under it, either order
        _need(dec["page"]["index"] == 0 and dec["sender"]["index"] == 1, "not_alone")
        _need(ledger.envs.get(c_hex) in (None, ask_id), "not_alone")
    to = snd["to"]
    person, asker = _recipient(to, asked, state)
    widens = rel.env_widens.get(c_hex, [])
    if widens or snd.get("widen") is not None:     # a Remember: one widen leaf, the one this card names, for its
        _need(single and len(widens) == 1 and snd.get("widen") == widens[0]["leaf"]       # person and its ask
              and widens[0]["person"] == person and widens[0]["from_ask"] == ask_id, "wrong_widen")
    base = dict(ask=ask_id, person=person, asker=asker, nonce=nonce, ctr_key=ctr_key, c_hex=c_hex)
    owner = rel.owner
    _need(owner.get("name") and owner.get("lang"), "no_owner_name")
    kind = snd["kind"]
    if kind == "refusal":
        lang = R.body_lang(asked["ask"]["lang"], owner["lang"])
        body, preview = R.render_refusal(lang, rel.wording, owner["name"], owner["lang"])
        _canonical(body, lang, owner, asked)
        _need(CN.body_sha256(body) == snd["body_sha256"] and CN.body_sha256(preview) == snd.get("preview_sha256"),
              "rerender_mismatch")
        return _ok(base, body, 0, now)
    if kind == "owner":
        _need(single, "not_alone")       # an owner-written body is signed one card at a time (§8.2, §8.3)
        text = (snd.get("body") or {}).get("text")
        _need(isinstance(text, str), "no_body")
        _need(CN.canonical(text, (owner["lang"], asked["ask"]["lang"])) == text, "not_canonical")
        _need(CN.body_sha256(text) == snd["body_sha256"] == snd.get("preview_sha256"), "body_hash_mismatch")
        return _ok(base, text, 0, now)
    # template
    parse = _parse_of(item, dec, env, rel, ask_hash, asked)
    policy = rel.policy_for(person, ask_id)
    head_days, head_rel = _head(state, "day-signer"), _head(state, "desk-export")
    manifest = _day_manifest(item, rel, person, head_days, now, state.chains)
    rows = _rows(item.get("rows"), person, policy, manifest, rel, head_days, head_rel, now, state.chains)
    his = None
    if any(day_bound(a["intent"]) for a in parse["asks"]):
        his = check_hisdays(item, dec, asked, ask_hash, person, [a["intent"] for a in parse["asks"]], rel,
                            head_days, now, state.chains)
    parts = resolve_parts(parse, snd.get("parts"), policy, item.get("quotes") or {}, manifest["from"], his)
    for p in parts:
        if day_bound(p["intent"]):
            _need(not passed(asker_range(parse["asks"][p["n"]]), asked["ask"]["tz"], now), "passed")
        if p["name_place"]:
            for d in R.dates_of(p["range"]):
                _need(R.day_row(rows, person, d).get("place") is not None, "no_place")
    for p in parts:
        if p["range"]:
            for d in R.dates_of(p["range"]):
                _need(in_manifest(manifest, d.isoformat(), now), "outside_manifest")
    _check_flag(item.get("flag"), parts, snd, single, person, rel, head_days, now, state.chains)
    lang = R.body_lang(parse["lang"], owner["lang"])
    body, preview = R.render(parts, rows, lang, rel.wording, owner["name"], asked["ask"]["tz"], owner["lang"],
                             person)
    extra = (snd.get("body") or {}).get("text") if snd.get("body") else None
    if extra is not None:                                   # "Add a sentence": its own canonical form
        _need(isinstance(extra, str) and CN.canonical(extra, (owner["lang"], asked["ask"]["lang"])) == extra,
              "not_canonical")
        body, preview = R.with_sentence(body, extra), R.with_sentence(preview, extra)
    _need(CN.body_sha256(body) == snd["body_sha256"], "rerender_mismatch")
    _need(CN.body_sha256(preview) == snd.get("preview_sha256"), "preview_mismatch")
    _canonical(body, lang, owner, asked)
    for p in parts:
        if p["intent"] in R.QUOTE_INTENTS:
            for q in p["quotes"]:
                _need(q in rows, "quote_not_sent")
    days = _within_budget(released_days(parts, rows, person), person, rel, ledger, now)
    return _ok(base, body, days, now)


def _within_budget(days: int, person: str, rel: ReleaseState, ledger: Ledger, now: int,
                   circle: str | None = None) -> int:
    """The released days fit `days_ask`, and this channel's share of `days_month` over 30 days in its own ledger: the
    budgets of the person's circles, or of `circle` alone for an automatic answer (ReleaseState.budget)."""
    b = rel.budget(person, circle)
    _need(days <= int(b["days_ask"]), "over_budget")
    share = int(b["gate_share"])
    _need(ledger.days_since(person, now - MONTH_MS) + days <= int(b["days_month"]) * share // 100, "over_budget")
    return days


def _canonical(body: str, lang: str, owner: dict, asked: dict) -> None:
    """Every body that leaves is already in canonical form (PROTOCOL.md §10): template bodies included, so an
    override in the owner's wording cannot smuggle a hidden character either."""
    _need(CN.canonical(body, (owner["lang"], asked["ask"]["lang"], lang)) == body, "not_canonical")


def _recipient(to, asked: dict, state: SenderState) -> tuple[str, str]:
    """`to` names this channel, the asker who sent this ask id, and the person the askers chain binds it to; and the
    device that sent the ask is one the owner confirmed by its number (`asker.confirm`), whatever the answer: his own
    words, the polite no, a template, one card or a batch. A device only pending or sent its code, or one the chain
    never named, gets nothing (`unconfirmed`); a revoked one keeps its own code (`device_revoked`)."""
    _need(isinstance(to, dict) and to.get("channel") == state.channel, "wrong_channel")
    _need(to.get("asker") == asked["asker"], "wrong_recipient")
    a = state.rel.askers.get(asked["asker"])
    _need(a is not None and not a["revoked"], "asker_revoked")
    _need(a["creds"].get(asked.get("cred")) != "revoked", "device_revoked")    # the device that sent this ask
    _need(a["person"] == to.get("person") and a["channel"] == state.channel, "wrong_recipient")
    _need(a["creds"].get(asked.get("cred")) == "confirmed", "unconfirmed")      # S8: never to a phone he has not confirmed
    return a["person"], asked["asker"]


READ_SKEW_MS = 5 * 60 * 1000          # the gate's clock, which times an ask, and the proxy's may differ this much


def read_for(parse: dict, asked_at, before_field: bool = True) -> bool:
    """Whether this signed parse was made for the question signed at `asked_at` (ms), not for the same words signed
    another day, whose "tomorrow" is another: the hash, the asker and the device of both are the same. One signed
    before the field came (`before_field`) has its own time alone: not more than 5 minutes before the question's."""
    if not CH.is_int(asked_at):
        return False
    if "asked_at" in parse:
        return CH.is_int(parse["asked_at"]) and parse["asked_at"] == asked_at
    return before_field and CH.is_int(parse.get("at")) and parse["at"] >= asked_at - READ_SKEW_MS


def _asked_at(asked: dict):
    """The time signed with an ask, as this sender received it; one it kept before it kept that time has its arrival."""
    return asked["received_at"] if asked.get("asked_at") is None else asked["asked_at"]


def _parse_of(item: dict, dec: dict, env: dict, rel: ReleaseState, ask_hash: str, asked: dict) -> dict:
    """The proxy-signed parse of this ask, or the owner's substitute parse ("No AI reads this"), a change leaf
    under the same signature."""
    if item.get("parse") is not None:
        obj = _signed(item["parse"], "parse", rel, "desk-llm-proxy")
        _need(obj.get("k") == "parse" and obj.get("ask_sha256") == ask_hash, "wrong_parse")
        _need(read_for(obj, _asked_at(asked)), "wrong_parse")
        return check_parse(obj.get("parse"))
    sub = dec.get("substitute")
    _need(isinstance(sub, dict) and set(sub) == {"leaf", "index", "path"}, "no_parse")
    leaf = sub["leaf"]
    pub = rel.chains.approvers[env["key"]].pub
    _need(P.verify_leaf(env, leaf, sub["index"], sub["path"], dec["sig"], pub), "bad_signature")
    _need(leaf.get("t") == "change" and leaf.get("op") == "parse.substitute", "no_parse")
    body = leaf.get("body") or {}
    _need(body.get("ask_sha256") == ask_hash and body.get("ask") == item["ask"], "wrong_parse")
    return check_parse(body.get("parse"))


HISDAYS_REASONS = (None, "night", "two_days", "other_day", "away", "past", "no_range")
HISDAYS_PART = frozenset({"n", "dates", "cut", "dropped", "name_place", "whole", "reason"})
PASSED_AFTER_MS = 14 * 3600 * 1000       # the coarse "period over": the asker's last asked date, over in her zone, + 14 h


def day_bound(intent) -> bool:
    """A part that tells days (render.told_days): the his-days statement has an entry for each, and only for these."""
    return intent in (*R.DAY_INTENTS, "whereabouts")


def reading_of(item: dict, dec: dict) -> dict:
    """What the his-days statement names as the reading of the question: the proxy-signed parse, or the owner's
    substitute (PROTOCOL.md §9)."""
    if item.get("parse") is not None:
        return {"kind": "proxy", "sha256": P.dhash((item["parse"] or {}).get("obj"))}
    try:
        return {"kind": "substitute", "sha256": P.leaf_hash((dec.get("substitute") or {}).get("leaf")).hex()}
    except (P.ProtoError, TypeError, ValueError):
        return None                                 # no reading: no statement names it


def _iso(d) -> bool:
    return isinstance(d, str) and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d))


def _cut_ok(c) -> bool:
    """[first, last] of his parts of one date, in order, and not all three (a date told whole is not in `cut`)."""
    return isinstance(c, list) and len(c) == 2 and all(s in R.SEGMENTS for s in c) \
        and R.SEGMENTS.index(c[0]) <= R.SEGMENTS.index(c[1]) and c != [R.SEGMENTS[0], R.SEGMENTS[-1]]


def hisdays_code(obj, question: dict, person: str, reading: dict, intents: list) -> str:
    """"ok", or why this his-days statement is not the one for this question, apart from its signature and freshness:
    `question` is {ask, ask_sha256, asked_at, tz} as this sender received it, `intents` the parse's, in order. Every
    reader takes the same answer (vectors/hisdays.json)."""
    if not isinstance(obj, dict) or obj.get("k") != "hisdays" or obj.get("id") != f"h:{person}:{question['ask']}":
        return "wrong_statement"
    for k, want in (("ask", question["ask"]), ("ask_sha256", question["ask_sha256"]), ("asked_at", question["asked_at"]),
                    ("asker_tz", question["tz"]), ("person", person), ("reading", reading)):
        if obj.get(k) != want:
            return "wrong_statement"
    parts = obj.get("parts")
    want_n = [n for n, i in enumerate(intents) if day_bound(i)]
    if not isinstance(parts, list) or [p.get("n") if isinstance(p, dict) else None for p in parts] != want_n:
        return "wrong_statement"
    for p in parts:
        if set(p) != HISDAYS_PART or not isinstance(p["dates"], list) or not all(map(_iso, p["dates"])) \
                or p["dates"] != sorted(set(p["dates"])) or not isinstance(p["dropped"], list) \
                or not all(map(_iso, p["dropped"])) or set(p["dropped"]) & set(p["dates"]) \
                or not isinstance(p["cut"], dict) or not set(p["cut"]) <= set(p["dates"]) \
                or not all(map(_cut_ok, p["cut"].values())) \
                or not isinstance(p["name_place"], bool) or not isinstance(p["whole"], bool) \
                or p["reason"] not in HISDAYS_REASONS or (p["reason"] is None and not p["dates"]):
            return "wrong_statement"
    return "ok"


def check_hisdays(item: dict, dec: dict, asked: dict, ask_hash: str, person: str, intents: list, rel: ReleaseState,
                  head_days, now: int, chains=P.CHAINS) -> dict:
    """The day signer's his-days statement for this question and person, fresh: {n: entry}, an entry per part that
    tells days. A day-bound answer goes only with it (`no_statement`)."""
    st = item.get("hisdays")
    _need(st is not None, "no_statement")
    obj = _signed(st, "hisdays", rel, "day-signer")
    question = {"ask": item["ask"], "ask_sha256": ask_hash, "asked_at": _asked_at(asked), "tz": asked["ask"]["tz"]}
    code = hisdays_code(obj, question, person, reading_of(item, dec), intents)
    _need(code == "ok", code)
    _fresh(obj, rel, head_days, now, chains)
    return {p["n"]: p for p in obj["parts"]}


def his_part_code(entry: dict, adjusted) -> str:
    """"ok", or why a day-bound part may not go: a reason the day signer gave (`not_answerable`), or an Adjust whose
    `range` (his dates) leaves the statement's dates, or cuts one off where one asked day touches two of his."""
    if entry["reason"] is not None:
        return "not_answerable"
    if adjusted is None:
        return "ok"
    if not isinstance(adjusted, dict) or not _iso(adjusted.get("from")) or not _iso(adjusted.get("to")):
        return "bad_adjust"
    try:
        got = [d.isoformat() for d in R.dates_of(adjusted)]
    except R.RenderError:
        return "bad_adjust"
    if not set(got) <= set(entry["dates"]):
        return "widens_range"
    return "one_of_two_days" if entry["whole"] and got != entry["dates"] else "ok"


def asker_range(ask: dict):
    """The asker's own dates of one part of the parse: its range, or a meeting's day (the slot is her local time)."""
    if ask.get("range") is not None:
        return ask["range"]
    slot = ask.get("slot")
    return {"from": slot["start"][:10], "to": slot["start"][:10]} if isinstance(slot, dict) else None


def passed(asked_range, asker_tz: str, now: int) -> bool:
    """The senders' coarse "period over": the last date the asker asked about has ended in her zone, and 14 hours more
    have gone by. The precise one is desk-core's and the day signer's, in his parts of the day."""
    tz = P.zone(asker_tz)
    if tz is None or not isinstance(asked_range, dict) or not _iso(asked_range.get("to")):
        return True
    end = dt.datetime.combine(dt.date.fromisoformat(asked_range["to"]) + dt.timedelta(days=1), dt.time(), tz)
    return now >= int(end.timestamp() * 1000) + PASSED_AFTER_MS


def _rows(signed_rows, person: str, policy: dict, manifest: dict, rel: ReleaseState, head_days, head_rel,
          now: int, chains=P.CHAINS) -> dict:
    """Every row: signed by its signer, for this person, fresh, and allowed by the policy recomputed from
    log/release/ (precision, contours, receivers, the owner-signed record it is bound to)."""
    _need(isinstance(signed_rows, list) and len(signed_rows) <= 1000, "malformed")
    out = {}
    for s in signed_rows:
        _need(isinstance(s, dict) and s.get("by") in ("day-signer", "desk-export"), "wrong_signer")
        obj = _signed(s, "row", rel, s["by"])
        k = obj.get("k")
        _need(ROW_SIGNER.get(k) == s["by"] and obj.get("person") == person, "wrong_row")
        _fresh(obj, rel, head_days if s["by"] == "day-signer" else head_rel, now, chains)
        _need(obj.get("id") not in out, "duplicate_row")
        if k == "day":
            _need(obj["id"] == f"d:{person}:{obj.get('date')}", "wrong_row")
            avail = day_precision(policy)
            _need(R.rank("availability", obj.get("precision", "segments")) <= R.rank("availability", avail),
                  "row_precision")
            if obj.get("times") is not None or obj.get("local") is not None:
                _need(hours_allowed(policy), "row_precision")
            place = obj.get("place")      # his country, never finer: no city, and none where none may be told
            _need(place is None or (isinstance(place, dict) and set(place) == {"country"}
                                    and R.rank("whereabouts", policy["where"]) >= R.rank("whereabouts", "country")),
                  "row_precision")
        elif k == "trip" and obj.get("detected") is not None:
            _need(obj["id"] == f"t:{person}:{obj.get('trip')}", "wrong_row")
            any_circle(policy, lambda one: _check_found_trip(obj, one, manifest, rel))
        elif k == "trip":
            _need(obj["id"] == f"t:{person}:{obj.get('trip')}", "wrong_row")
            t = rel.trips.get(obj.get("record"))
            _need(t is not None and t["trip"] == obj["trip"], "trip_not_confirmed")
            any_circle(policy, lambda one: _check_trip(obj, t, person, one, rel))
        elif k == "quote":
            any_circle(policy, lambda one: _check_quote(obj, person, one, rel))
        else:
            raise Refusal("wrong_row")
        out[obj["id"]] = obj
    for tid in manifest.get("trips") or []:          # a left-out trip shows: every listed trip must come along
        _need(tid in out, "left_out_row")
    return out


def _check_trip(obj: dict, t: dict, person: str, policy: dict, rel: ReleaseState) -> None:
    """A confirmed trip's row against ONE circle's policy (any_circle): its whereabouts, every part of the trip on in
    that same circle, and the mark's receivers through that circle. Its parts first: a circle that has a part of it
    off does not share the trip at all (policy_contour, any_circle's least specific), whatever it tells of where he is."""
    # whereabouts releases a confirmed trip of no part; a trip of his parts goes only where every one of them is on
    # (another job's trip shows only as busy); policy_for has already dropped a part gone or never shared
    _need(all(c in policy["contours"] for c in t["contours"]), "policy_contour")
    _need(t["contours"] or policy.get("registry") is not None, "policy_contour")   # no part: the new form only
    _need(R.rank("whereabouts", obj.get("precision", "city")) <= R.rank("whereabouts", policy["where"])
          and R.rank("whereabouts", policy["where"]) >= 1, "row_precision")
    _need(obj.get("city") is None or obj.get("precision") == "city", "row_precision")
    _need(rel.marks_hold(t["contours"], t["seq"]), "contour_changed")
    _need(rel.receives(person, t["receivers"], t["seq"], t["contours"], policy.get("circle")), "not_a_receiver")


def _check_found_trip(obj: dict, policy: dict, manifest: dict, rel: ReleaseState) -> None:
    """A trip the day signer found (`detected`: graph-tools/trip_detect.py's id), not one the owner confirmed: no
    record of his binds it, so its row carries its own contours. It goes only while he has said nothing about that
    id or those days (a `trip.confirm` naming it, edited or deleted, or one whose body names days it meets: "Not
    right?" signs its dates, as the id changes with the evidence; `trip_overridden`), at his whereabouts
    precision, within the policy's contours, and never inside the circle's lead time (`trip_lead`): during a trip
    "where are you?" stays "busy". Never in an automatic answer: auto_draft refuses one among its rows."""
    tid, a, b = obj.get("trip"), obj.get("from"), obj.get("to")
    _need(isinstance(tid, str) and FOUND_TRIP.match(tid) is not None and obj["detected"] == tid
          and obj.get("record") is None and _iso(a) and _iso(b) and a <= b, "wrong_row")
    _need(tid not in rel.trips_owned, "trip_overridden")
    _need(not any(lo <= b and hi >= a for lo, hi in rel.trip_spans), "trip_overridden")
    cs = obj.get("contours")          # its parts before where he is: a circle with one of them off shares none of it
    _need(isinstance(cs, list) and cs and all(isinstance(c, str) and c in policy["contours"] and rel.contour_ok(c)
                                              for c in cs), "policy_contour")
    _need(R.rank("whereabouts", obj.get("precision", "city")) <= R.rank("whereabouts", policy["where"])
          and R.rank("whereabouts", policy["where"]) >= 1, "row_precision")
    _need(obj.get("precision") == "city" or obj.get("city") is None, "row_precision")
    lead = policy.get("trip_lead_days")
    lead = 3 if lead is None else int(lead)
    _need(_iso(manifest.get("from"))
          and dt.date.fromisoformat(a) >= dt.date.fromisoformat(manifest["from"]) + dt.timedelta(days=lead),
          "trip_lead")


def _check_quote(obj: dict, person: str, policy: dict, rel: ReleaseState) -> None:
    kind, text = obj.get("kind"), obj.get("text")
    _need(obj["id"].startswith(f"q:{person}:") and isinstance(text, str), "wrong_row")
    _need(CN.is_canonical(text), "not_canonical")
    if kind == "statement":
        m = rel.statements.get(obj.get("mark"))
        _need(m is not None, "quote_not_marked")
        salt = obj.get("salt")
        _need(isinstance(salt, str) and P.hx(P.dcbor({"salt": salt, "text": text})) == m["sha"] == obj.get("sha256"),
              "quote_hash")
        for_fact = False
    elif kind == "fact":
        m = rel.quotes.get(obj.get("mark"))
        _need(m is not None, "quote_not_marked")
        _need(P.hx(text.encode("utf-8")) == m["sha256"] == obj.get("sha256"), "quote_hash")
        for_fact = True
    else:
        raise Refusal("wrong_row")
    _need(R.rank("status", "quotable") <= max(R.rank(i, policy["intents"].get(i, "none")) for i in R.QUOTE_INTENTS),
          "policy_intent")
    _need(m["contours"] and all(c in policy["contours"] and rel.contour_ok(c, for_fact) for c in m["contours"]),
          "policy_contour")
    _need(rel.marks_hold(m["contours"], m["seq"]), "contour_changed")
    _need(rel.receives(person, m["receivers"], m["seq"], m["contours"], policy.get("circle")), "not_a_receiver")


def check_part_row(s, person: str, policy: dict, rel: ReleaseState, head_rel, now: int, chains=P.CHAINS) -> dict:
    """A part row: one of his facts, signed by desk-export for this person, for the drafter alone (never a row of an
    answer: _rows refuses it). Fresh against the newest export head; shared by ONE of this person's circles as its
    policy.set3 ticks it (ticks.fact_in: a part of it ticked, the fact not unticked, a private one ticked by itself),
    each part still shareable. The drafter's proxy and desk-core check it with this before the drafter reads it."""
    _need(isinstance(s, dict) and s.get("by") == "desk-export", "wrong_signer")
    obj = _signed(s, "row", rel, "desk-export")
    _need(obj.get("k") == "part" and obj.get("person") == person, "wrong_row")
    _fresh(obj, rel, head_rel, now, chains)
    key, text, cs, never = obj.get("key"), obj.get("text"), obj.get("contours"), obj.get("never")
    _need(isinstance(key, str) and key.startswith("edge:") and obj.get("id") == f"p:{person}:{key}", "wrong_row")
    _need(isinstance(text, str) and CN.is_canonical(text), "not_canonical")
    _need(obj.get("sha256") == P.hx(text.encode("utf-8")), "quote_hash")
    _need(isinstance(never, list) and all(isinstance(c, str) for c in never)
          and obj.get("private") is bool(never), "never_list")
    _need(isinstance(cs, list) and cs and len(set(cs)) == len(cs) and all(isinstance(c, str) for c in cs), "wrong_row")
    any_circle(policy, lambda one: _part_in(key, cs, bool(never), one, rel))
    return obj


def _part_in(key: str, cs: list, private: bool, policy: dict, rel: ReleaseState) -> None:
    """ONE circle's policy (any_circle) shares this fact: every part of it still shareable, one of them ticked, the
    fact not unticked there, and, if private, ticked there by itself."""
    parts = {c for c in policy.get("parts") or {} if rel.contour_ok(c)}
    _need(all(rel.contour_ok(c) for c in cs), "policy_contour")        # one of its parts never shared: nowhere
    _need(any(c in parts for c in cs), "policy_contour")
    _need(TK.fact_in(key, cs, private, parts, policy.get("facts_off") or frozenset(),
                     policy.get("facts_on") or frozenset()), "policy_part")


def check_draft_row(s, person: str, policy: dict, rel: ReleaseState, head_days, head_rel, now: int,
                    chains=P.CHAINS, manifest: dict | None = None) -> dict:
    """A row the drafter may read: a part row by check_part_row, any other by the senders' own row check (`manifest`:
    the day manifest's `from`, which a found trip's lead counts from)."""
    if isinstance(s, dict) and isinstance(s.get("obj"), dict) and s["obj"].get("k") == "part":
        return check_part_row(s, person, policy, rel, head_rel, now, chains)
    (obj,) = _rows([s], person, policy, manifest or {"trips": []}, rel, head_days, head_rel, now, chains).values()
    return obj


def _check_flag(flag, parts, snd, single, person, rel, head_days, now, chains=P.CHAINS) -> dict | None:
    """A body that tells days goes only with the day signer's fresh statement about this person over all of them: one
    that says no flag, or one that says `flag: true` on a card the owner signed alone with that line shown
    (`flagged: true` under `asks.decide1`, never in a batch, §7.6). With no statement nothing goes."""
    days = R.told_days(parts)
    if not days:
        return None
    obj = _flag_over(flag, days, person, rel, head_days, now, chains)
    _need(obj.get("flag") is False or (obj.get("flag") is True and snd.get("flagged") is True and single), "flagged")
    return obj


def _flag_over(flag, days: list, person: str, rel: ReleaseState, head_days, now: int, chains=P.CHAINS) -> dict:
    """The day signer's fresh flag statement about this person over every one of `days` (sorted, at least one)."""
    _need(flag is not None and days, "flagged")
    obj = _signed(flag, "flags", rel, "day-signer")
    _need(obj.get("k") == "flags" and obj.get("person") == person, "flagged")
    _need(isinstance(obj.get("from"), str) and isinstance(obj.get("to"), str)
          and obj["from"] <= days[0] and days[-1] <= obj["to"], "flagged")
    _fresh(obj, rel, head_days, now, chains)
    return obj


def in_manifest(manifest: dict, date: str, now: int) -> bool:
    """A date the manifest covers: from his today (`from`) to `to`, or the date it keeps from his yesterday (`kept`,
    PROTOCOL.md §9) until `kept.until`, so an answer approved before his midnight still leaves at its slot after it.
    An automatic answer takes nothing before `from`."""
    if manifest["from"] <= date <= manifest["to"]:
        return True
    kept = manifest.get("kept")
    return isinstance(kept, dict) and kept.get("date") == date and CH.is_int(kept.get("until")) and now < kept["until"] \
        and date < manifest["from"]


def _day_manifest(item: dict, rel: ReleaseState, person: str, head_days, now: int, chains) -> dict:
    """The day signer's manifest for this person, fresh. Its `from` is "today": the day signer writes today in the
    owner's home zone there and caps `not_after` at the next midnight in that zone, so a fresh manifest is today's.
    The zone itself never reaches a sender (§8.2, §22)."""
    manifest = _signed(item.get("manifest"), "manifest", rel, "day-signer")
    _need(manifest.get("k") == "manifest" and manifest.get("person") == person, "wrong_manifest")
    _fresh(manifest, rel, head_days, now, chains)
    _need(isinstance(manifest.get("from"), str), "wrong_manifest")
    return manifest


AUTO_INTENTS = ("availability", "whereabouts", "plans", "meeting_request")
AUTO_SKEW_MS = 5 * 60 * 1000              # the day signer takes a bind signed at most this far past its own clock


def _check_auto(item: dict, state: SenderState, ledger: Ledger, now: int, ask_hash: str) -> Outcome:
    """Phase 3 (§19, §7.2): an answer no one signed per ask, released only where every one of these holds:

    - every part's intent is a template intent (never a quote) with a verified `auto_switch.set` on for the person's
      circle, named by the item (`switches`: the switch records' hashes, which the asker page also verifies);
    - each part at the circle's own precision (no widening, no Adjust), from the proxy-signed parse (never a
      substitute) of a question about the owner, the parse naming this ask's asker, credential, language and zone;
    - to a confirmed device of the asker who sent the ask, and the owner has approved an answer to this person
      (`approved`, check_approved);
    - no part about today, a verified "no flag" over every day, fresh slices, and the budgets;
    - desk-core's bind and the day signer's co-signature over this ask, recipient and body (check_bind).

    The item: {type: "auto", ask, switches: [record hash], rows, manifest, flag, parse, slot_at, approved, bind,
    cosig, draft}: Suslik's written answer (auto_draft), its body the draft's text. One with no `draft` is
    refused (`auto_template`): an automatic answer is never a template. The Outcome carries the verified bind obj
    (`bind`).

    Only through _check: Stop all (first) and the suspension (last) are checked there, not here."""
    rel = state.rel
    asked = state.asks[item["ask"]]
    a = rel.askers.get(asked["asker"])
    _need(a is not None and not a["revoked"] and a["channel"] == state.channel, "asker_revoked")
    person = a["person"]
    _need(a["creds"].get(asked.get("cred")) == "confirmed", "unconfirmed")
    _need(item["ask"] not in ledger.asks and item["ask"] not in rel.undone, "replay")
    parse = _signed(item.get("parse"), "parse", rel, "desk-llm-proxy")
    _need(parse.get("k") == "parse" and parse.get("ask_sha256") == ask_hash, "wrong_parse")
    _need(read_for(parse, _asked_at(asked), before_field=False), "wrong_parse")
    _need(parse.get("asker") == asked["asker"] and parse.get("cred_sha256") == asked.get("cred")
          and parse.get("ask_lang") == asked["ask"]["lang"] and parse.get("ask_tz") == asked["ask"]["tz"], "auto_bind")
    check_approved(item.get("approved"), rel, person)
    asks = check_parse(parse.get("parse"))["asks"]
    his = check_hisdays(item, {}, asked, ask_hash, person, [a.get("intent") for a in asks], rel,
                        _head(state, "day-signer"), now, state.chains)
    for n, entry in his.items():           # only where his days are the asker's, whole, and need no naming (D13)
        _need(entry["reason"] is None and not entry["name_place"] and not entry["cut"] and not entry["dropped"]
              and asker_range(asks[n]) is not None
              and entry["dates"] == [d.isoformat() for d in R.dates_of(asker_range(asks[n]))], "auto_blocked")
    # Suslik's own written answer, the owner's choice for automatic circles, and nothing else: never a template
    body, days, parts = auto_draft(item, rel, person, parse, asked["ask"]["lang"], ask_hash, asked["asker"],
                                   _head(state, "day-signer"), _head(state, "desk-export"), ledger, now, state.chains)
    to = {"channel": state.channel, "asker": asked["asker"], "person": person}
    obj = check_bind(item, rel, ask_hash, to, body, asked["received_at"])
    out = _ok({"ask": item["ask"], "person": person, "asker": asked["asker"], "nonce": "", "ctr_key": "",
               "c_hex": ""}, body, days, now, auto=True)
    out.intents = sorted({part["intent"] for part in parts})
    out.bind = obj
    return out


def _auto_policy(item: dict, rel: ReleaseState, person: str, parse: dict) -> tuple[dict, dict, list]:
    """(owner, parse, policy) of an automatic answer: every part's intent a template intent with a verified switch on
    for the person's circle, named by the item; the circle's own policy, never a widening (an automatic answer is at
    the circle's own level), with the parts of a policy.set2 the drafter reads from. The circle is auto_circle's, one
    of the person's with every switch the item names on, never the union of their circles, and none for someone on a
    list that blocks."""
    _need(any(c in rel.policies for c in rel.circles_of(person)), "policy_intent")
    owner = rel.owner
    _need(owner.get("name") and owner.get("lang"), "no_owner_name")
    p = check_parse(parse.get("parse"))
    switches = set(item.get("switches") or [])
    for part in p["asks"]:
        _need(part["intent"] in AUTO_INTENTS, "auto_intent")
    circle = auto_circle(rel, person, [part["intent"] for part in p["asks"]], switches)
    _need(circle is not None, "auto_off")
    return owner, p, auto_policy(rel, circle)


def auto_draft(item: dict, rel: ReleaseState, person: str, parse: dict, ask_lang: str, ask_hash: str, asker: str,
               head_days, head_rel, ledger: Ledger, now: int, chains=P.CHAINS) -> tuple[str, int, list]:
    """Suslik's written answer going by itself (the owner's choice: "send Suslik's answer if I don't"), as every
    checker checks it: the senders from what the gate received, the day signer from the item alone, and desk-core
    before it binds one. Its body is the draft's text, exactly; it goes only where every one of these holds, besides
    the rules of every automatic answer (_check_auto):

    - the switches and the circle's own policy (_auto_policy), every part with a range and none about today;
    - every part's intent granted above `none` at the circle's own level (`auto_ungranted`), read here from the
      policy alone, never from what desk-core made of the part (its status) nor left to resolve_parts;
    - `draft`: desk-llm-proxy's signed draft for this ask and asker, a real answer (`kind: "answer"`, never a
      holding reply or a polite no), written from every row it was given (`dropped: 0`), its text canonical, and
      citing at least one of the rows it was given and no other (`used`: `auto_uncited`), so an answer that shares
      nothing of his data never goes by itself;
    - `rows`: each passes the senders' own row check now under that policy (check_draft_row: signer, person,
      freshness, precision, parts, receivers), a day row within the manifest after today, a trip row listed in it
      and never a found one, a quote or part row only where the circle lets quotes go by themselves (`quotes_auto`,
      which policy.set2 never sets: `auto_quote`); and together with `hisdays` and the parts not shared they say exactly what the draft
      was written from (its `context_sha256`), so not one fact changed, left or came since;
    - the day signer's flag statement, `flag: false` and `auto: true`, over every day it may tell (the parts' and
      the rows'), and the budgets.

    Returns (body, released days, parts)."""
    import draft_schema as DS
    _need(item.get("draft") is not None, "auto_template")      # never the template: a checked draft or nothing
    owner, p, pol = _auto_policy(item, rel, person, parse)
    for a in p["asks"]:                              # nothing granted, nothing goes: before the parts are made
        _need(R.granted(pol["intents"], a["intent"]), "auto_ungranted")
    quotes_auto = rel.policies[pol["circle"]].get("quotes_auto") is True
    manifest = _day_manifest(item, rel, person, head_days, now, chains)
    parts = resolve_parts(p, None, pol, {}, manifest["from"])
    for part in parts:
        _need(part["range"] is not None, "no_range")
        for d in R.dates_of(part["range"]):
            _need(manifest["from"] < d.isoformat() <= manifest["to"], "today")
    d = _signed(item.get("draft"), "draft", rel, "desk-llm-proxy")
    _need(d.get("k") == "draft" and d.get("ask_sha256") == ask_hash and d.get("asker") == asker, "auto_draft")
    _need(d.get("kind") == "answer" and d.get("dropped") == 0, "auto_draft")
    text, lang = d.get("text"), d.get("lang")
    _need(isinstance(text, str) and text and len(text) <= DS.MAX_TEXT and isinstance(lang, str), "auto_draft")
    _canonical(text, lang, owner, {"ask": {"lang": ask_lang}})
    rows = item.get("rows")
    _need(isinstance(rows, list) and len(rows) <= 1000, "malformed")
    objs, ids = [], set()
    for s in rows:
        # his own words and parts never go by themselves unless the circle says so (refused on the kind it claims,
        # before anything else is read of it)
        _need(quotes_auto or not (isinstance(s, dict) and isinstance(s.get("obj"), dict)
                                  and s["obj"].get("k") in ("quote", "part")), "auto_quote")
        obj = check_draft_row(s, person, pol, rel, head_days, head_rel, now, chains,
                              manifest={"trips": [], "from": manifest["from"]})
        _need(obj["id"] not in ids, "duplicate_row")
        ids.add(obj["id"])
        if obj["k"] == "day":
            _need(manifest["from"] < obj["date"] <= manifest["to"], "today")
        elif obj["k"] == "trip":
            _need(obj["id"] in (manifest.get("trips") or []), "outside_manifest")
            _need(obj.get("detected") is None, "auto_found_trip")    # a found trip goes only in a draft he approves
        objs.append(obj)
    his = None
    if item.get("hisdays") is not None:
        his = _signed(item["hisdays"], "hisdays", rel, "day-signer")
        _need(his.get("k") == "hisdays" and his.get("person") == person and his.get("ask_sha256") == ask_hash,
              "wrong_statement")
        _fresh(his, rel, head_days, now, chains)
    _need(DS.context_sha256(objs, his, DS.not_ticked(pol)) == d.get("context_sha256"), "auto_context")
    used = d.get("used")                             # it tells something of what it was given, and nothing else
    _need(isinstance(used, list) and used and all(isinstance(u, str) for u in used) and set(used) <= ids,
          "auto_uncited")
    told = sorted(set(R.told_days(parts)) | {o["date"] for o in objs if o["k"] == "day"})
    fobj = _flag_over(item.get("flag"), told, person, rel, head_days, now, chains)
    _need(fobj.get("flag") is False and fobj.get("auto") is True, "auto_blocked")
    shown = set(told)
    for o in objs:                                   # a trip shows its own dates, whole (released_days)
        if o["k"] == "trip":
            a, b = R._date(o["from"]), R._date(o["to"])
            shown.update((a + dt.timedelta(days=i)).isoformat() for i in range((b - a).days + 1))
    days = _within_budget(len(shown), person, rel, ledger, now, circle=pol["circle"])    # that circle's own budget
    return text, days, parts


def auto_policy(rel: ReleaseState, circle: str) -> dict:
    """What an automatic answer through `circle` may tell: that circle's own policy alone (no widening, never the
    union of the person's circles), and the parts of a policy.set2 the drafter reads from. Every row of the answer is
    checked against it (auto_draft): a day row carrying another circle's whereabouts (its country) or clock hours is
    refused, and desk-core runs auto_draft itself before it hands the answer on."""
    own = rel.policies[circle]
    return {"intents": {i: x for i, x in own["intents"].items()}, "contours": {c for c in own["contours"]
                                                                              if rel.contour_ok(c)},
            "where": own["intents"].get("whereabouts", "none"), "trip_lead_days": own.get("trip_lead_days"),
            "registry": own.get("registry"), "circle": circle,
            "parts": {c: n for c, n in (own.get("parts") or {}).items() if rel.contour_ok(c)},
            "facts_off": own.get("facts_off") or frozenset(), "facts_on": own.get("facts_on") or frozenset()}


def draft_policy(rel: ReleaseState, person: str, parse: dict | None = None) -> dict:
    """What Suslik's draft for an ask is written from, read the same way by desk-core (context_rows, the context hash)
    and desk-llm-proxy (draft): where one of the person's circles answers the ask by itself (auto_circle over the
    intents of `parse`, the proxy's reading of it), that circle's own policy alone (auto_policy), which is what
    auto_draft checks the draft against, so a draft for someone in two circles can go by itself; else the union of
    the person's circles (policy_for), for an answer he approves. Either is narrower than or the same as the union, and
    someone on a list that blocks gets the empty policy either way."""
    asks = parse.get("asks") if isinstance(parse, dict) else None
    intents = [a.get("intent") for a in asks if isinstance(a, dict)] if isinstance(asks, list) else []
    circle = auto_circle(rel, person, intents) if intents else None
    return auto_policy(rel, circle) if circle is not None else rel.policy_for(person)


def auto_circle(rel: ReleaseState, person: str, intents: list, switches=None) -> str | None:
    """The circle an automatic answer goes through: the first of the person's circles (sorted) with a policy and a
    switch on for every intent, each switch named in `switches` when given (an item's switches are all of one
    circle). The answer is that circle's own: its policy alone, never the union of the person's circles. None for
    someone on a list that blocks (blocked_by), whatever switch another circle of theirs has on."""
    if rel.blocked_by(person):
        return None
    for c in rel.circles_of(person):
        sw = [rel.auto_on(c, i) for i in intents]
        if c in rel.policies and intents and all(x is not None and (switches is None or x["hash"] in switches)
                                                 for x in sw):
            return c
    return None


def check_approved(ap, rel: ReleaseState, person: str) -> str:
    """The owner has approved an answer to this person (CIRCLES.md §8.4): one sender leaf of a decision he signed,
    `{C, env, sender: {leaf, index, path}, sig}`, under asks.decide or asks.decide1, whose `do` is `send`, whose kind
    is not a refusal and whose `to.person` is this person. Its key is checked at the envelope's approvers head and at
    the checker's current approvers head, so a key revoked since cannot mint one. No age limit. Returns C (hex)."""
    _need(isinstance(ap, dict) and len(ap) == 4, "first_ask")
    try:
        env, it, sig, c = ap["env"], ap["sender"], ap["sig"], ap["C"]     # these four and no other
        c_hex = P.commitment(env).hex()
    except (KeyError, P.ProtoError) as e:
        raise Refusal("first_ask") from e
    _need(c == c_hex and env["op"] in P.DECIDE_OPS, "first_ask")
    st = rel.chains
    at = st.positions["approvers"].get(env["heads"]["approvers"])
    _need(at is not None and st.key_valid(env["key"], at) and st.key_valid(env["key"]), "first_ask")
    _need(isinstance(it, dict) and set(it) == {"leaf", "index", "path"}, "first_ask")
    _need(P.verify_leaf(env, it["leaf"], it["index"], it["path"], sig, st.approvers[env["key"]].pub),
          "first_ask")
    leaf = it["leaf"]
    _need(isinstance(leaf, dict) and leaf.get("t") == "decision.sender" and leaf.get("do") == "send"
          and leaf.get("kind") in ("template", "owner") and isinstance(leaf.get("to"), dict)
          and leaf["to"].get("person") == person, "first_ask")
    return c_hex


def bind_obj(o) -> dict:
    """The bound obj of PROTOCOL.md §10, exactly: every field of P.BIND_FIELDS and no other, v 1, k "auto"."""
    _need(isinstance(o, dict) and set(o) == P.BIND_FIELDS and o["v"] == P.VERSION and o["k"] == "auto"
          and isinstance(o["at"], int) and not isinstance(o["at"], bool) and isinstance(o["to"], dict), "auto_bind")
    return o


def check_bind(item: dict, rel: ReleaseState, ask_hash: str, to: dict, body: str, received_at: int) -> dict:
    """desk-core's `bind` and the day signer's `cosig`, both kind `bind`, over one obj naming this ask, its hash, this
    recipient and this body, signed between the ask's arrival and its release moment. Returns the obj."""
    b, c = item.get("bind"), item.get("cosig")
    _need(isinstance(b, dict) and set(b) == {"obj", "sig", "by"} and b["by"] == "desk-core", "auto_bind")
    _need(isinstance(c, dict) and set(c) == {"sig", "by"} and c["by"] == "day-signer", "auto_bind")
    obj = bind_obj(b["obj"])
    for name, sig in (("desk-core", b["sig"]), ("day-signer", c["sig"])):
        pub = rel.chains.components.get(name)
        _need(pub is not None and isinstance(sig, str) and P.component_verify(pub, name, "bind", obj, sig),
              "auto_bind")
    _need(obj["ask"] == item["ask"] and obj["ask_sha256"] == ask_hash and obj["to"] == to, "auto_bind")
    _need(obj["body_sha256"] == CN.body_sha256(body), "auto_bind")
    slot_at = item.get("slot_at")
    _need(isinstance(slot_at, int) and received_at <= obj["at"] <= slot_at, "auto_bind")
    return obj


def cosign_check(entry, rel: ReleaseState, head_days: dict, ledger: Ledger, name: str,
                 now: int, resign: bool = False) -> tuple[dict, Outcome]:
    """What the day signer checks before it co-signs `check-in/auto/<name>.json` = {item, bind} (PROTOCOL.md §10):
    desk-core's bind; the proxy-signed parse naming the bind's ask and asker, that asker live, on the bind's channel,
    the bind's person and with a confirmed credential; `approved`; every rule of an automatic answer, from its own
    fresh rows; its own rendering's hash; the times; its own ledger. It never sees the ask or the asker's text.
    Returns the obj to sign with kind `bind` and the Outcome its ledger records; the caller signs and records.
    `resign`: the same bind again, already in the ledger; every check holds as before but the replay of its own ask
    (the caller passes a ledger without that ask's days)."""
    _need(not rel.stopped(), "stopped")                  # Stop all is the owner's brake, also on the last signer
    _need(isinstance(entry, dict) and set(entry) == {"item", "bind"}, "auto_bind")
    item, b = entry["item"], entry["bind"]
    _need(isinstance(item, dict) and item.get("type") == "auto" and item.get("ask") == name, "auto_bind")
    obj = bind_obj(_signed(b, "bind", rel, "desk-core"))
    _need(obj["ask"] == name, "auto_bind")
    parse = _signed(item.get("parse"), "parse", rel, "desk-llm-proxy")
    _need(parse.get("k") == "parse" and parse.get("ask_sha256") == obj["ask_sha256"]
          and parse.get("asker") == obj["to"].get("asker"), "auto_bind")
    a = rel.askers.get(parse["asker"])
    _need(a is not None and not a["revoked"], "asker_revoked")
    _need(isinstance(obj["to"], dict) and obj["to"] == {"channel": a["channel"], "asker": parse["asker"],
                                                       "person": a["person"]}, "auto_bind")
    _need(a["creds"].get(parse.get("cred_sha256")) == "confirmed", "unconfirmed")
    _need(isinstance(parse.get("ask_lang"), str) and isinstance(parse.get("ask_tz"), str), "auto_bind")
    person = a["person"]
    check_approved(item.get("approved"), rel, person)
    _need((resign or name not in ledger.asks) and name not in rel.undone, "replay")
    # Suslik's written answer and nothing else (auto_draft refuses a template, `auto_template`); also desk-export's
    # rows it was written from, whose freshness it checks by their own not_after and heads (it reads no export head)
    _need(isinstance(item.get("rows"), list) and all(
        isinstance(r, dict) and r.get("by") in ("day-signer", "desk-export") for r in item["rows"]), "wrong_signer")
    body, days, parts = auto_draft(item, rel, person, parse, parse["ask_lang"], obj["ask_sha256"],
                                   parse["asker"], head_days, None, ledger, now)
    _need(obj["body_sha256"] == CN.body_sha256(body), "auto_bind")
    slot_at = item.get("slot_at")
    _need(isinstance(slot_at, int) and obj["at"] <= slot_at and obj["at"] <= now + AUTO_SKEW_MS
          and abs(slot_at - now) <= DAY_MS, "auto_bind")
    _need(not a["suspended"], "asker_suspended")         # last, after every check that voids
    out = _ok({"ask": name, "person": person, "asker": parse["asker"], "nonce": "", "ctr_key": "", "c_hex": ""},
              body, days, now, auto=True)
    out.intents, out.bind = sorted({part["intent"] for part in parts}), obj
    return obj, out


def auto_summary(ledger: Ledger, day_start_ms: int) -> dict:
    """The daily summary's data (phase 3): what went automatically in the 24 hours from day_start_ms. The sender
    signs it (kind `digest`) and hands it to desk-core, which relays it into the digest."""
    sent = [a for a in ledger.auto if day_start_ms <= a["at"] < day_start_ms + DAY_MS]
    return {"v": P.VERSION, "k": "summary", "from": day_start_ms, "to": day_start_ms + DAY_MS,
            "sent": [{"ask": a["ask"], "person": a["person"], "intents": a["intents"], "released_days": a["days"]}
                     for a in sorted(sent, key=lambda a: a["at"])]}


def released_days(parts: list, rows: dict, person: str) -> int:
    """Distinct dates this answer tells: every day of a day part's range, and every day of each trip the body names,
    whole: a trip line shows the trip's own dates, even past the asked range, so the budget counts what is shown."""
    days: set = set()
    for p in parts:
        if p["intent"] in R.DAY_INTENTS and p["range"]:        # his dates: a meeting's are its range, never the
            days.update(d.isoformat() for d in R.dates_of(p["range"]))      # asker's slot day
        if p["intent"] in ("whereabouts", "plans") and p["range"] and \
                R.rank("whereabouts", p["precision"] if p["intent"] == "whereabouts" else p["where"]) > 0:
            for t in R.trips_in(rows, person, p["range"]):
                a, b = R._date(t["from"]), R._date(t["to"])
                days.update((a + dt.timedelta(days=i)).isoformat() for i in range((b - a).days + 1))
    return len(days)


def _ok(base: dict, body: str, days: int, now: int, auto: bool = False) -> Outcome:
    receipt = {"v": P.VERSION, "k": "receipt", "ask": base["ask"], "person": base["person"], "asker": base["asker"],
               "released_days": days, "at": now}
    return Outcome(True, "ok", body=body, released_days=days, receipt=receipt, auto=auto, **base)


def publish_summary(circles_dir: str, signer: str, priv, st, ledger: Ledger, day_start_ms: int) -> str:
    """Write the day's summary to digest/summary/<day_start_ms>.cbor: dCBOR({obj, sig, by, sealed}), where `sealed`
    = seal(audit_pub, "digest", dCBOR(auto_summary(...))) to the newest effective audit key and `obj` =
    {v, k: "summary", from, to, count, sealed_sha256} signed with kind `digest` (PROTOCOL.md §9). Returns the path."""
    import desk_digest as DG                      # desk_digest imports this module
    data = auto_summary(ledger, day_start_ms)
    sealed = P.seal(DG.audit_pub(st, day_start_ms + DAY_MS), "digest", P.dcbor(data))
    obj = {"v": P.VERSION, "k": "summary", "from": data["from"], "to": data["to"], "count": len(data["sent"]),
           "sealed_sha256": P.hx(sealed.encode("ascii"))}
    path = os.path.join(circles_dir, "digest", "summary", f"{day_start_ms}.cbor")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    CH.write_atomic(path, P.dcbor({**compkey.sign_obj(priv, signer, "digest", obj), "sealed": sealed}))
    return path
