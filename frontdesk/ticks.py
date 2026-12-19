# SPDX-License-Identifier: AGPL-3.0-only
"""A circle's ticks and its signed records, both ways, by the one table in frontdesk/circle_parts.json.

The owner ticks parts of his data (the table's built-in kinds, such as his calendar, and his own named parts, the
contours) and picks Answers: I approve each, or Automatic. The apps turn the ticks into the `policy.set` body and the
`auto_switch.set` bodies he signs in one envelope; desk-core reads the records back into ticks for its circles answer.
The apps take the table from frontdesk/vectors/ticks.json, which this module writes, never from a server answer: a
server that could change the table could make a tick mean more than the owner saw.

    policy_body(circle, parts, contours) -> the policy.set body for these ticks
    auto_bodies(circle, parts, automatic) -> the auto_switch.set bodies, one per automatic intent
    ticks_of(policy, auto) -> {parts, automatic}: a circle's records read back
    form_of(policy, auto, contours) -> "ticks" when the records are exactly what their ticks sign, else "old"
"""
from __future__ import annotations

import functools
import json
import os

import render as R

HERE = os.path.dirname(os.path.abspath(__file__))
TABLE = os.path.join(HERE, "circle_parts.json")
NAMED_PREFIX = "ct_"                     # a contour's id; a kind's id never starts so
POLICY_INTENTS = tuple(i for i in R.LADDER if i != "other")


class TickError(ValueError):
    """These ticks make no body: a part that is unknown, gone, or never shared."""


def _check(t: dict) -> dict:
    ids = [k["id"] for k in t["kinds"]]
    assert len(set(ids)) == len(ids) and all(isinstance(i, str) and i and not i.startswith(NAMED_PREFIX)
                                             for i in ids), ids
    for grants in [k["intents"] for k in t["kinds"]] + [t["named"]["intents"]]:
        assert grants and all(i in POLICY_INTENTS and p in R.LADDER[i] and p != "none" for i, p in grants.items())
    # quote intents never go by themselves (sender._check_auto): a table cannot make them
    assert set(t["automatic"]) <= set(POLICY_INTENTS) - set(R.QUOTE_INTENTS), t["automatic"]
    assert isinstance(t["trip_lead_days"], int) and t["trip_lead_days"] >= 0 and t["quotes_auto"] is False
    for c in t["circles"]:
        assert set(c) == {"word", "parts", "named", "automatic"} and set(c["parts"]) <= set(ids), c
        assert isinstance(c["word"], str) and isinstance(c["named"], bool) and isinstance(c["automatic"], bool), c
    return t


@functools.lru_cache(maxsize=1)
def table() -> dict:
    with open(TABLE, encoding="utf-8") as f:
        return _check(json.load(f))


def kinds() -> list[str]:
    return [k["id"] for k in table()["kinds"]]


def _grants(parts) -> dict:
    """intent -> the finest precision any ticked part grants it."""
    t = table()
    out: dict = {}
    sources = [k["intents"] for k in t["kinds"] if k["id"] in parts]
    if any(p.startswith(NAMED_PREFIX) for p in parts):
        sources.append(t["named"]["intents"])
    for g in sources:
        for i, p in g.items():
            if i not in out or R.rank(i, p) > R.rank(i, out[i]):
                out[i] = p
    return out


def _shareable(cid: str, contours: dict) -> bool:
    c = contours.get(cid)
    return isinstance(c, dict) and not c.get("deleted") and not c.get("never_out")


def policy_body(circle: str, parts, contours: dict) -> dict:
    """The policy.set body the ticks `parts` sign. `contours`: id -> {never_out, deleted}, from the newest
    contours.set. A never-shared or missing part cannot be ticked."""
    parts = list(parts)
    if len(set(parts)) != len(parts):
        raise TickError("a part ticked twice")
    for p in parts:
        if p.startswith(NAMED_PREFIX):
            if not _shareable(p, contours):
                raise TickError(f"{p} cannot be shared")
        elif p not in kinds():
            raise TickError(f"no part {p}")
    g = _grants(parts)
    t = table()
    return {"circle": circle, "contours": sorted(p for p in parts if p.startswith(NAMED_PREFIX)),
            "intents": {i: g.get(i, "none") for i in POLICY_INTENTS},
            "trip_lead_days": t["trip_lead_days"], "quotes_auto": t["quotes_auto"]}


def auto_bodies(circle: str, parts, automatic: bool) -> list[dict]:
    """One auto_switch.set body per automatic intent: on where Automatic is picked and a tick grants the intent."""
    g = _grants(list(parts))
    return [{"circle": circle, "intent": i, "on": bool(automatic) and g.get(i, "none") != "none"}
            for i in table()["automatic"]]


def ticks_of(policy: dict | None, auto: dict) -> dict:
    """A circle's records read back: a kind is ticked when any intent it grants is above none, a named part when the
    policy names it; Automatic when any switch of the table's is on. `auto`: intent -> on."""
    pol = policy or {}
    intents = pol.get("intents") or {}
    parts = [k["id"] for k in table()["kinds"]
             if any(R.rank(i, intents.get(i, "none")) > 0 for i in k["intents"] if intents.get(i) in R.LADDER[i])]
    parts += sorted(c for c in (pol.get("contours") or []) if isinstance(c, str))
    return {"parts": parts, "automatic": any(bool(auto.get(i)) for i in table()["automatic"])}


def form_of(policy: dict | None, auto: dict, contours: dict) -> str:
    """"ticks" when the records are exactly what their own read-back ticks sign; "old" when the owner must check and
    save again (a precision the table does not make, a part gone or never shared, a lead or quotes setting of the old
    form, a switch the ticks would not set). A circle with no policy yet and no switch on has nothing to migrate."""
    if policy is None:
        return "old" if any(auto.values()) else "ticks"
    tk = ticks_of(policy, auto)
    try:
        want = policy_body("", tk["parts"], contours)
    except TickError:
        return "old"
    intents = policy.get("intents") or {}
    got = {"contours": sorted(policy.get("contours") or []),
           "intents": {i: intents.get(i, "none") for i in POLICY_INTENTS},
           "trip_lead_days": policy.get("trip_lead_days", 3), "quotes_auto": bool(policy.get("quotes_auto"))}
    if got != {k: v for k, v in want.items() if k != "circle"} or set(intents) - set(POLICY_INTENTS) - {"other"}:
        return "old"
    switches = {b["intent"]: b["on"] for b in auto_bodies("", tk["parts"], tk["automatic"])}
    return "ticks" if all(bool(auto.get(i)) == switches.get(i, False) for i in set(auto) | set(switches)) else "old"


# ------------------------------------------------------------------------------------------------ vectors

def vectors() -> dict:
    """frontdesk/vectors/ticks.json: the table, and what it makes of invented ticks and records."""
    contours = {"ct_a": {}, "ct_b": {}, "ct_never": {"never_out": True}, "ct_gone": {"deleted": True}}
    k = kinds()
    tick_cases = [[], k[:1], k, ["ct_a"], [*k, "ct_a", "ct_b"], ["ct_b", "ct_a"]]
    makes = []
    for parts in tick_cases:
        for automatic in (False, True):
            makes.append({"parts": parts, "automatic": automatic, "contours": contours,
                          "policy": policy_body("tc_x", parts, contours),
                          "auto": auto_bodies("tc_x", parts, automatic)})
    refusals = [{"parts": p, "contours": contours, "why": why} for p, why in (
        (["ct_never"], "a part marked never shared"), (["ct_gone"], "a deleted part"),
        (["ct_none"], "a part not in the contours"), (["nothing"], "no such kind"),
        ([*k[:1], *k[:1]], "a part ticked twice"))]
    for r in refusals:
        try:
            policy_body("tc_x", r["parts"], contours)
        except TickError:
            continue
        raise SystemExit(f"ticks {r['parts']} made a body")
    full = policy_body("tc_x", [*k, "ct_a"], contours)
    reads = [(None, {}, "nothing signed yet"),
             (full, {}, "the table's own body, every switch off"),
             (full, {b["intent"]: b["on"] for b in auto_bodies("tc_x", [*k, "ct_a"], True)}, "Automatic"),
             ({**full, "trip_lead_days": 5}, {}, "an old lead"),
             ({**full, "quotes_auto": True}, {}, "old quotes setting"),
             ({**full, "intents": {**full["intents"], "whereabouts": "country"}}, {}, "a precision the table does "
              "not make"),
             ({**full, "contours": ["ct_never"]}, {}, "a part never shared since"),
             ({**full, "intents": {i: "none" for i in POLICY_INTENTS}, "contours": []},
              {"availability": True}, "a switch on that no tick grants"),
             (None, {"availability": True}, "a switch with no policy")]
    readback = [{"policy": p, "auto": a, "contours": contours, "ticks": ticks_of(p, a),
                 "form": form_of(p, a, contours), "why": why} for p, a, why in reads]
    return {"ticks.json": {
        "about": "frontdesk/ticks.py over frontdesk/circle_parts.json (`table`, copied whole): `makes` are ticks and "
                 "the bodies they sign (policy.set, then one auto_switch.set per automatic intent, in this order); "
                 "`refusals` are ticks that make no body; `readback` is records read back into ticks, and `form` "
                 "\"old\" where the app shows the circle as saved in the old form, to check and save again. A part "
                 "whose id starts with \"ct_\" is one of the owner's contours.",
        "table": table(), "makes": makes, "refusals": refusals, "readback": readback}}
