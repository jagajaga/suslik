# SPDX-License-Identifier: AGPL-3.0-only
"""A circle's signed records, as every reader takes them, and the circles registry (frontdesk/circle_parts.json).

A circle is its people (circle.members) and the facts it ticks (policy.set3: its ticked parts, the facts of those
parts he unticked, the private facts he ticked by themselves). Several circles are independent sets: a person in
several gets the union of the facts each ticks; a list that blocks wins over all of them. The apps take the registry
from frontdesk/vectors/ticks.json, which this module writes, never from a server answer.

    members_of(body, obj) -> (circle, people | None): a circle.members record as every reader takes it
    blocks(op, body) -> whether a circle's newest policy record makes its list a block (sender.blocked_by): a
        policy.set3 (or an older policy.set2) carrying the signed marker `blocked`, or an old-form policy.set that
        shares nothing
    set3_ok(body), set3_read(body, load), fact_in(...) -> a policy.set3 as signed, and what it releases
"""
from __future__ import annotations

import functools
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
TABLE = os.path.join(HERE, "circle_parts.json")
PART_PREFIX = "ct_"                      # a part is one of his contours


def _check(t: dict) -> dict:
    ids = [c["id"] for c in t["circles"]] + [t["blocked"]["id"]]
    assert len(ids) == len(set(ids))
    assert len({n["id"] for n in t["never"]}) == len(t["never"])
    assert set(t["words"]) >= {"en", "ru"}
    for lang, w in t["words"].items():
        for cid in ids:
            assert w.get(f"circle.{cid}"), (lang, cid)
        for n in t["never"]:
            assert w.get(f"never.{n['id']}"), (lang, n["id"])
    return t


@functools.lru_cache(maxsize=1)
def table() -> dict:
    with open(TABLE, encoding="utf-8") as f:
        return _check(json.load(f))


def shares_nothing(op: str, body) -> bool:
    """Whether an old-form policy.set, as signed, turns nothing on (no intent above `none` and no contour): read from
    the body as he signed it, never from what it releases today. A body of another shape is not (every reader already
    releases nothing for it). Since the marker (`blocks`), only such a record blocks."""
    if not isinstance(body, dict):
        return False
    if op == "policy.set":
        intents, contours = body.get("intents"), body.get("contours")
        return (intents is None or isinstance(intents, dict) and all(v == "none" for v in intents.values())) \
            and (contours is None or contours == [])
    return False


def blocks(op: str, body) -> bool:
    """Whether a circle's newest policy record makes its list a block: anyone on it gets nothing from ANY circle,
    however many others they are in (sender.ReleaseState.blocked_by; the day signer, the senders and desk-core all
    read it there). The one check every reader runs, from the body as he signed it:

    - policy.set3 and the older policy.set2: the signed marker alone. A body with a `blocked` key blocks (desk-core
      takes only `blocked: true` with nothing ticked; any other value, signed anyway, still blocks: fail closed). One
      without it never blocks, even when it shares nothing: a new or emptied circle cuts nobody off from their other
      circles.
    - policy.set (the oldest form, before the marker): one that shares nothing (`shares_nothing`) keeps blocking
      until he saves that circle again. The old form never carries `blocked`; one signed with it anyway blocks
      (fail closed)."""
    if op in ("policy.set3", "policy.set2"):
        return isinstance(body, dict) and "blocked" in body
    if op == "policy.set":
        return shares_nothing(op, body) or isinstance(body, dict) and "blocked" in body     # a marker anyway: a block
    return False


def members_of(body, obj) -> tuple:
    """A circle.members record as every reader takes it: (circle, set of people), its whole list. The circle is the
    one its obj (`members:<circle>`) names, None when it names none (no reader applies it). A body that is not
    exactly {circle: that circle, people: [person id, each once]} gives (circle, None): the circle has nobody in it,
    never the list signed before. A person may be on several circles' lists: circles are independent sets."""
    circle = obj[len("members:"):] if isinstance(obj, str) and obj.startswith("members:") else ""
    if not circle:
        return None, None
    ppl = body.get("people") if isinstance(body, dict) else None
    if not isinstance(body, dict) or set(body) != {"circle", "people"} or body["circle"] != circle \
            or not isinstance(ppl, list) or not all(isinstance(p, str) and p for p in ppl) \
            or len(set(ppl)) != len(ppl):
        return circle, None
    return circle, set(ppl)


def words(lang: str) -> dict:
    w = table()["words"]
    return w.get(lang) or w["en"]


# ------------------------------------------------------------------------------------------------ policy.set3

# One circle is its people and checkboxes over his facts (suslik/docs/API.md "policy.set3"):
#     {circle, parts: [ct_…] sorted, each once, facts_off: sha | null, facts_on: sha | null}, or Blocked:
#     {circle, parts: [], facts_off: null, facts_on: null, blocked: true}
# facts_off / facts_on name content rows whose text is a JSON array of fact refs ("edge:<uuid>"), sorted, each once.
# A fact is in the circle when one of its parts is ticked, it is not in facts_off, and, if it is private
# (starts_unticked), it is in facts_on.
SET3_KEYS = frozenset({"circle", "parts", "facts_off", "facts_on"})
REFS_MAX = 256 * 1024                    # a refs row's text at most (desk-core refuses a longer one)
_HEX64 = frozenset("0123456789abcdef")


def _sha_or_none(v) -> bool:
    return v is None or isinstance(v, str) and len(v) == 64 and set(v) <= _HEX64


def set3_ok(body) -> bool:
    """Whether a policy.set3 body is of its documented shape (desk-core appends no other)."""
    if not isinstance(body, dict) or set(body) - {"blocked"} != SET3_KEYS or not isinstance(body["circle"], str) \
            or not body["circle"]:
        return False
    ps = body["parts"]
    if not isinstance(ps, list) or not all(isinstance(p, str) and p.startswith(PART_PREFIX) for p in ps) \
            or ps != sorted(set(ps)):
        return False
    if not _sha_or_none(body["facts_off"]) or not _sha_or_none(body["facts_on"]):
        return False
    return "blocked" not in body or body["blocked"] is True and ps == [] and body["facts_off"] is None \
        and body["facts_on"] is None


def refs_of(text) -> frozenset | None:
    """The fact refs of a facts_off / facts_on row's text, or None when it is not a sorted JSON list of refs."""
    if not isinstance(text, str) or len(text) > REFS_MAX:
        return None
    try:
        got = json.loads(text)
    except ValueError:
        return None
    if not isinstance(got, list) or not all(isinstance(r, str) and r.startswith("edge:") and len(r) <= 100
                                            for r in got) or got != sorted(set(got)):
        return None
    return frozenset(got)


def set3_read(body, load) -> dict:
    """What a policy.set3 record releases, as every reader takes it: {parts: set, off: set, on: set, blocks: bool}.
    `load(sha)` gives a content row's text (None: gone or unreadable). A body not of its shape releases nothing (and
    blocks when it carries `blocked` at all: fail closed); a facts_off row that cannot be read releases nothing; a
    facts_on row that cannot be read ticks no private fact."""
    none = {"parts": frozenset(), "off": frozenset(), "on": frozenset(),
            "blocks": isinstance(body, dict) and "blocked" in body}
    if not set3_ok(body) or "blocked" in body:
        return none

    def refs(h):
        if h is None:
            return frozenset()
        try:
            return refs_of(load(h))
        except Exception:                # noqa: BLE001 - a row that cannot be read is no list
            return None
    off, on = refs(body["facts_off"]), refs(body["facts_on"])
    if off is None:
        return none
    return {"parts": frozenset(body["parts"]), "off": off, "on": on or frozenset(), "blocks": False}


# What a ticked topic takes in with it (the owner, 2026-12-23): his facts about money, health and beliefs too. Only a
# password or a login ("credentials") stays out until he ticks that fact by itself, and so does any category not
# listed here. He still approves every answer. graph-tools/contours.py holds the same list for the app's checkboxes.
WITH_TOPIC = frozenset({"money", "health", "beliefs"})


def starts_unticked(never) -> bool:
    """Whether a fact of these never-without-asking categories is private: out of a ticked topic until ticked itself."""
    return not set(never) <= WITH_TOPIC


def fact_in(ref: str, contours, private: bool, parts, off, on) -> bool:
    """Whether one circle (its set3_read parts, off, on) shares this fact."""
    return any(c in parts for c in contours) and ref not in off and (not private or ref in on)


# ------------------------------------------------------------------------------------------------ vectors

def vectors() -> dict:
    """frontdesk/vectors/ticks.json: the registry, and which policy records make a circle's list a block."""
    b3 = {"circle": "tc_x", "parts": [], "facts_off": None, "facts_on": None}
    old2 = {"circle": "tc_x", "kinds": {"availability": "ask"}, "parts": {}, "registry": 3}
    blocks_ = [
        {"op": "policy.set3", "body": {**b3, "blocked": True}, "why": "Blocked: the marker, nothing ticked"},
        {"op": "policy.set3", "body": b3, "why": "nothing ticked, no marker: shares nothing, no block"},
        {"op": "policy.set3", "body": {**b3, "parts": ["ct_a"]}, "why": "a part ticked: no block"},
        {"op": "policy.set3", "body": {**b3, "blocked": False},
         "why": "the marker false: desk-core refuses it; signed anyway, it blocks (fail closed)"},
        {"op": "policy.set2", "body": {**old2, "blocked": True}, "why": "an older Blocked record: still a block"},
        {"op": "policy.set2", "body": old2, "why": "an older record with no marker: no block, shares nothing"},
        {"op": "policy.set", "body": {"circle": "tc_x", "intents": {"availability": "none"}, "contours": []},
         "why": "the oldest form, sharing nothing: a block until he saves it again"},
        {"op": "policy.set", "body": {"circle": "tc_x", "intents": {"availability": "segments"}, "contours": []},
         "why": "the oldest form, turning something on: no block"}]
    for b in blocks_:
        b["blocks"] = blocks(b["op"], b["body"])
    return {"ticks.json": {
        "about": "frontdesk/ticks.py over frontdesk/circle_parts.json (`table`, copied whole). `blocks`: whether a "
                 "circle's newest policy record makes its list a block (ticks.blocks): a policy.set3 or an older "
                 "policy.set2 carrying the signed marker `blocked` (desk-core takes only `blocked: true` with nothing "
                 "ticked), or an old-form policy.set that shares nothing; anyone on such a list gets nothing from "
                 "any circle. Only policy.set3 releases facts; an older record releases nothing.",
        "table": table(), "blocks": blocks_}}
