# SPDX-License-Identifier: AGPL-3.0-only
"""A circle's choice and its signed records, both ways, by the circles registry (frontdesk/circle_parts.json).

The owner sets, per circle, a level for each kind of his data that has one level (availability, whereabouts, contact
details) and a level for each of his own parts (his contours: each job, each hobby), and picks Answers: I approve
each, or Automatic. A level is a ceiling: the finest level at or below it that the server enforces is what goes, and
the apps offer no level the server does not enforce. The apps turn the choice into the `policy.set` body and the
`auto_switch.set` bodies he signs in one envelope; desk-core reads the records back for its circles answer. The apps
take the registry from frontdesk/vectors/ticks.json, which this module writes, never from a server answer: a server
that could change it could make a level mean more than the owner saw.

    choice = {"levels": {kind: level | "ask" | "never"}, "parts": {"ct_…": level | "off" | "never"}, "blocked": true?}
    set2_body(circle, choice, contours) -> the policy.set2 body (the levels themselves, as signed; `blocked: true`
        only for a circle that blocks, which then shares nothing at all)
    derive(body, contours) -> what a policy.set2 record means to every reader: its intents and contours as policy.set
        had them, and each part's level (never raises: a body it cannot read releases nothing)
    readable(body, contours) -> whether derive reads that body as signed (desk-core appends no other)
    facts_of(kind, level) -> the finest tier of his facts in a part of that kind the drafter may read at that level
    policy_body(circle, choice, contours) -> the policy.set body (the old form, for apps that do not sign policy.set2)
    auto_bodies(circle, choice, automatic) -> the auto_switch.set bodies, one per automatic intent
    ticks_of(policy, auto) -> {levels, parts, automatic}: a circle's records read back
    form_of(policy, auto, contours) -> "ticks" when the records are exactly what their read-back signs, else "old"
    template(circle, preset, parts_by_kind) -> [(name, choice)]: a ready-made circle (one per job for `per_part`)
    members_of(body, obj) -> (circle, people | None): a circle.members record as every reader takes it
    blocks(op, body) -> whether a circle's policy record makes its list a block (sender.blocked_by): a policy.set2
        carrying the signed marker `blocked`, or an old-form policy.set that shares nothing
    proposals(contours, taken, dismissed) -> the circles Suslik proposes from his parts: one per job, hobby, family
"""
from __future__ import annotations

import functools
import json
import os

import render as R

HERE = os.path.dirname(os.path.abspath(__file__))
TABLE = os.path.join(HERE, "circle_parts.json")
PART_PREFIX = "ct_"                      # a part is one of his contours
POLICY_INTENTS = tuple(i for i in R.LADDER if i != "other")
NONE = ("ask", "off", "never")           # cells that release nothing


class TickError(ValueError):
    """This choice makes no body: an unknown kind or level, or a part that is gone or never shared."""


def _check(t: dict) -> dict:
    kinds = {k["id"]: k for k in t["kinds"]}
    assert len(kinds) == len(t["kinds"]) and all(k["per"] in ("kind", "part") for k in kinds.values())
    for k in kinds.values():
        ns = [lv["n"] for lv in k["levels"]]
        assert ns == list(range(1, len(ns) + 1)), k["id"]
        on = [lv["enforced"] for lv in k["levels"]]
        assert on == sorted(on, reverse=True), k["id"]           # enforced levels are the coarsest ones
        for lv in k["levels"]:
            assert bool(lv.get("grants")) == lv["enforced"], (k["id"], lv["n"])
            assert all(i in POLICY_INTENTS and p in R.LADDER[i] and p != "none"
                       for i, p in (lv.get("grants") or {}).items()), (k["id"], lv["n"])
        enforced = [lv["grants"] for lv in k["levels"] if lv["enforced"]]
        for a, b in zip(enforced, enforced[1:]):                 # a finer level never grants less
            assert all(i in b and R.rank(i, b[i]) >= R.rank(i, p) for i, p in a.items()), k["id"]
        # a part level's `facts`: the finest tier of his facts the drafter reads; only an enforced part level has one,
        # and a finer level never reads less
        tiers = [lv.get("facts") for lv in k["levels"]]
        if k["per"] == "part":
            assert all((f is not None) == lv["enforced"] for f, lv in zip(tiers, k["levels"])), k["id"]
            on = [f for f in tiers if f is not None]
            assert all(isinstance(f, int) and not isinstance(f, bool) and 0 <= f <= t["fact_tiers"] for f in on)
            assert on == sorted(on), k["id"]
        else:
            assert tiers == [None] * len(tiers), k["id"]
    # a part whose kind is not known yet is capped by what every part kind enforces alike
    part_kinds = [k for k in kinds.values() if k["per"] == "part"]
    assert part_kinds and all(a.get("grants") == b.get("grants") for k in part_kinds
                              for a, b in zip(k["levels"], part_kinds[0]["levels"]) if a["enforced"] and b["enforced"])
    # quote intents never go by themselves (sender._check_auto): a registry cannot make them
    assert set(t["automatic"]) <= set(POLICY_INTENTS) - set(R.QUOTE_INTENTS), t["automatic"]
    assert isinstance(t["trip_lead_days"], int) and t["trip_lead_days"] >= 0 and t["quotes_auto"] is False
    assert set(t["cells"]) == set(NONE) and t["cells"]["ask"]["enforced"] and t["cells"]["off"]["enforced"]
    rules = {r["id"] for r in t["rules"]}

    def cells_ok(c: dict) -> None:
        per_kind = {k for k, x in kinds.items() if x["per"] == "kind"}
        assert set(c["levels"]) == per_kind and set(c["parts"]) == set(kinds) - per_kind, c
        for kid, v in [*c["levels"].items(), *c["parts"].items()]:
            assert v in t["cells"] or isinstance(v, int) and 1 <= v <= len(kinds[kid]["levels"]), (kid, v)
        assert c.get("own") is None or 1 <= c["own"] <= len(kinds[c["per_part"]]["levels"])

    ids = []
    for c in [*t["circles"], t["blocked"]]:
        ids.append(c["id"])
        cells_ok(c)
        assert ("per_part" in c) == ("own" in c) and c.get("per_part") in (None, *(k for k in kinds
                                                                                   if kinds[k]["per"] == "part"))
        for rule, sub in (c.get("when") or {}).items():
            assert rule in rules
            cells_ok({"per_part": c.get("per_part"), **sub})
    assert len(set(ids)) == len(ids)
    # a proposed circle per part of each listed kind: its kind's levels, its own part at `own`, the other parts off
    assert t["proposals"] and set(t["proposals"]) <= {k for k, x in kinds.items() if x["per"] == "part"}
    for kid, pr in t["proposals"].items():
        assert set(pr) == {"levels", "own"}, kid
        cells_ok({"levels": pr["levels"], "parts": {k: "off" for k, x in kinds.items() if x["per"] == "part"}})
        assert isinstance(pr["own"], int) and 1 <= pr["own"] <= len(kinds[kid]["levels"]), kid
    assert [p["id"] for p in t["presets"] if p.get("default")] == ["balanced"]
    assert all(set(p["circles"]) <= set(ids) - {t["blocked"]["id"]} for p in t["presets"])
    assert all(n["enforced"] in (True, False) and n.get("by") in ("labeller", "contour", "people") for n in t["never"])
    keys = [*(f"circle.{i}" for i in ids), *(f"type.{k}" for k in kinds),
            *(f"type.{k}.{lv['n']}" for k in kinds for lv in kinds[k]["levels"]),
            *(f"cell.{c}" for c in ("ask", "off", "never")), *(f"preset.{p['id']}" for p in t["presets"]),
            *(f"never.{n['id']}" for n in t["never"]), *(f"rule.{r}" for r in rules), "level.notYet", "never.title",
            *(f"proposal.{k}" for k in t["proposals"]), *(f"proposal.{k}.why" for k in t["proposals"]),
            "proposal.people.why", "proposal.shares", "proposal.asksFirst", "proposal.people", "proposal.none", "proposal.title", "proposal.accept", "proposal.rename",
            "proposal.delete"]
    assert set(t["words"]["en"]) == set(t["words"]["ru"]) and set(keys) <= set(t["words"]["en"]), \
        set(keys) - set(t["words"]["en"])
    # a level his approval holds is worded by the tier of facts the drafter may read for it (desk-export and the proxy
    # check the tier): only what he marked at tier 0, never as a detail the server does not check
    for k in kinds.values():
        for lv in k["levels"]:
            assert lv.get("check") in (None, "server", "approval") and (lv.get("check") is None) != lv["enforced"]
            if lv.get("check") == "approval":
                said = "level.marked" if not lv.get("facts") else f"level.facts{lv['facts']}"
                assert all(t["words"][lang][f"type.{k['id']}.{lv['n']}"] == t["words"][lang][said]
                           for lang in ("en", "ru")), (k["id"], lv["n"])
    return t


@functools.lru_cache(maxsize=1)
def table() -> dict:
    with open(TABLE, encoding="utf-8") as f:
        return _check(json.load(f))


def kinds(per: str | None = None) -> list[str]:
    return [k["id"] for k in table()["kinds"] if per is None or k["per"] == per]


def _kind(kid: str) -> dict:
    for k in table()["kinds"]:
        if k["id"] == kid:
            return k
    raise TickError(f"no kind {kid}")


def _part_levels() -> list:
    """The levels a part of a kind not known yet may have: up to the finest any part kind has, enforced only where
    every part kind enforces that level (they enforce theirs alike, _check)."""
    ks = [_kind(k)["levels"] for k in kinds("part")]
    out = []
    for n in range(1, max(len(x) for x in ks) + 1):
        on = all(len(x) >= n and x[n - 1]["enforced"] for x in ks)
        out.append({"n": n, "enforced": on, **({"grants": ks[0][n - 1]["grants"]} if on else {})})
    return out


def facts_of(kind, level) -> int:
    """The finest tier of his facts in a part of this kind the drafter may read at this level: 0 for a part of no
    known kind, a level that releases nothing, or one not enforced."""
    if not isinstance(level, int) or isinstance(level, bool) or kind not in kinds("part"):
        return 0
    lv = [x for x in _kind(kind)["levels"] if x["n"] == level]
    return lv[0].get("facts") or 0 if lv and lv[0]["enforced"] else 0


def cap(levels: list, v) -> int | str:
    """The finest enforced level at or below v; a cell that releases nothing stays what it is (`never` falls back
    while it is not enforced)."""
    cells = table()["cells"]
    if isinstance(v, str) and v in cells:
        return v if cells[v]["enforced"] else cells[v]["until"]
    if not isinstance(v, int) or isinstance(v, bool) or not 1 <= v <= len(levels):
        raise TickError(f"no level {v!r}")
    on = [lv["n"] for lv in levels if lv["enforced"] and lv["n"] <= v]
    return max(on) if on else "ask"


def _coarser(a, b):
    rank = (lambda v: 0 if v in NONE else v)
    return a if rank(a) <= rank(b) else b


def part_kind(cid: str, contours: dict | None):
    """A part's kind, from its contours.set entry; None when it has none the registry knows."""
    k = ((contours or {}).get(cid) or {}).get("kind")
    return k if isinstance(k, str) and k in kinds("part") else None


def _levels_of(p: str, contours: dict | None) -> list:
    k = part_kind(p, contours)
    return _kind(k)["levels"] if k else _part_levels()


def effective(choice: dict, contours: dict | None = None) -> dict:
    """The choice as it is signed: each cell capped to what the server enforces, a part by its kind's levels (one of
    no known kind by what every part kind enforces alike)."""
    lv = choice.get("levels") or {}
    out = {"levels": {k: cap(_kind(k)["levels"], lv.get(k, "ask")) for k in kinds("kind")}, "parts": {}}
    for p, v in (choice.get("parts") or {}).items():
        if not isinstance(p, str) or not p.startswith(PART_PREFIX):
            raise TickError(f"no part {p!r}")
        c = cap(_levels_of(p, contours), v)
        out["parts"][p] = "off" if c == "ask" else c
    if set(lv) - set(kinds("kind")):
        raise TickError(f"no kind {sorted(set(lv) - set(kinds('kind')))}")
    return out


def _grants(eff: dict) -> dict:
    """intent -> the finest precision any enforced cell grants it."""
    sources = [lv["grants"] for k, v in eff["levels"].items() if v not in NONE for lv in _kind(k)["levels"]
               if lv["n"] == v]
    # a part's grants are its kind's, which every part kind has alike: those of the finest level every one enforces
    pl = [lv for lv in _part_levels() if lv["enforced"]]
    sources += [max((lv for lv in pl if lv["n"] <= v), key=lambda lv: lv["n"])["grants"]
                for v in eff["parts"].values() if v not in NONE]
    out: dict = {}
    for g in sources:
        for i, p in g.items():
            if i not in out or R.rank(i, p) > R.rank(i, out[i]):
                out[i] = p
    return out


def _shareable(cid: str, contours: dict) -> bool:
    c = contours.get(cid)
    return isinstance(c, dict) and not c.get("deleted") and not c.get("never_out")


def policy_body(circle: str, choice: dict, contours: dict) -> dict:
    """The policy.set body this choice signs. `contours`: id -> {never_out, deleted}, from the newest contours.set.
    A part that is gone or never shared cannot be on."""
    eff = effective(choice)
    on = sorted(p for p, v in eff["parts"].items() if v not in NONE)
    for p in on:
        if not _shareable(p, contours):
            raise TickError(f"{p} cannot be shared")
    g = _grants(eff)
    t = table()
    return {"circle": circle, "contours": on, "intents": {i: g.get(i, "none") for i in POLICY_INTENTS},
            "trip_lead_days": t["trip_lead_days"], "quotes_auto": t["quotes_auto"], "registry": t["version"]}


def set2_body(circle: str, choice: dict, contours: dict) -> dict:
    """The policy.set2 body this choice signs: the levels themselves, capped to what the server enforces, and only
    the parts that are on (a part left out is off). A part that is gone or never shared cannot be on. A choice with
    `blocked` (the Blocked circle) signs `blocked: true`, and it must share nothing: every kind at a cell that
    releases nothing, every part off. Any other circle's body has no `blocked` key at all."""
    eff = effective(choice, contours)
    on = {p: v for p, v in sorted(eff["parts"].items()) if v not in NONE}
    for p in on:
        if not _shareable(p, contours):
            raise TickError(f"{p} cannot be shared")
    body = {"circle": circle, "kinds": eff["levels"], "parts": on, "registry": table()["version"]}
    if choice.get("blocked") is not None:
        if choice["blocked"] is not True:
            raise TickError("`blocked` is true or left out")
        if on or any(v not in NONE for v in eff["levels"].values()):
            raise TickError("a blocked circle shares nothing")
        body["blocked"] = True
    return body


EMPTY = dict(intents={}, contours=[], parts={}, kinds={}, registry=None)     # what a body it cannot read means


def _read(body, contours: dict):
    """A policy.set2 body as effective reads it with the contours as they are now, or None when it is not one: its
    keys, a level for every kind and part (a number, or a cell that releases nothing: cap refuses anything else, a
    map or a list too), every kind and level the registry's, every part one of his contours, the registry's version a
    number. A part whose kind changed since he signed may have fewer levels now: its finest, never more. The marker
    `blocked`, when there, is exactly true, with every kind at a cell that releases nothing and no part."""
    keys = set(set2_body("", {}, {}))
    if not isinstance(body, dict) or set(body) - {"blocked"} != keys or not isinstance(body["circle"], str) \
            or not isinstance(body["kinds"], dict) or not isinstance(body["parts"], dict) \
            or not isinstance(body["registry"], int) or isinstance(body["registry"], bool):
        return None
    if "blocked" in body and (body["blocked"] is not True or body["parts"] != {}
                              or not all(isinstance(v, str) and v in NONE for v in body["kinds"].values())):
        return None                      # a block shares nothing: the marker with anything ticked is no body
    parts = {p: min(v, len(_levels_of(p, contours))) if isinstance(v, int) and not isinstance(v, bool) and v >= 1
             else v for p, v in body["parts"].items()}
    try:
        return effective({"levels": body["kinds"], "parts": parts}, contours)
    except TickError:
        return None


def readable(body, contours: dict) -> bool:
    """Whether derive reads this policy.set2 body as signed. desk-core refuses any other before it is appended; a
    reader given one anyway releases nothing (derive), and never fails on it."""
    return _read(body, contours) is not None


def derive(body: dict, contours: dict) -> dict:
    """What a policy.set2 record means: its intents and contours as a policy.set of the same choice, each part's
    level (`parts`, only parts that are on and still shareable) and each kind's (`kinds`). Capped again to what the
    server enforces, whatever was signed. A body it cannot read means nothing is released: it never falls back to an
    older record for the same circle."""
    t = table()
    out = {**EMPTY, "trip_lead_days": t["trip_lead_days"], "quotes_auto": t["quotes_auto"], "form": 2}
    eff = _read(body, contours)
    if eff is None:
        return out
    parts = {p: v for p, v in eff["parts"].items() if v not in NONE and _shareable(p, contours)}
    g = _grants({"levels": eff["levels"], "parts": parts})
    # `registry`: saved in the registry's form, so a trip of no part goes with whereabouts alone (sender, day signer)
    return {**out, "intents": {i: g.get(i, "none") for i in POLICY_INTENTS}, "contours": sorted(parts),
            "parts": parts, "kinds": eff["levels"], "registry": body["registry"]}


def shares_nothing(op: str, body) -> bool:
    """Whether a circle's policy record, as signed, turns nothing on (every kind and part at a cell that releases
    nothing, or no intent above `none` and no contour): read from the body as he signed it, never from what it
    releases today. A body of another shape is not (every reader already releases nothing for it). Since the marker
    (`blocks`), only an old-form policy.set that shares nothing blocks; a policy.set2 that shares nothing simply
    shares nothing."""
    if not isinstance(body, dict):
        return False
    if op == "policy.set2":
        kinds, parts = body.get("kinds"), body.get("parts")
        return isinstance(kinds, dict) and isinstance(parts, dict) \
            and all(isinstance(v, str) and v in NONE for v in [*kinds.values(), *parts.values()])
    if op == "policy.set":
        intents, contours = body.get("intents"), body.get("contours")
        return (intents is None or isinstance(intents, dict) and all(v == "none" for v in intents.values())) \
            and (contours is None or contours == [])
    return False


def blocks(op: str, body) -> bool:
    """Whether a circle's newest policy record makes its list a block: anyone on it gets nothing from ANY circle,
    however many others they are in (sender.ReleaseState.blocked_by; the day signer, the senders and desk-core all
    read it there). The one check every reader runs, from the body as he signed it:

    - policy.set2: the signed marker alone. A body with a `blocked` key blocks (desk-core takes only `blocked: true`
      with nothing ticked; any other value, signed anyway, still blocks: fail closed). One without it never blocks,
      even when it shares nothing: a new or emptied circle cuts nobody off from their other circles.
    - policy.set (the old form, before the marker): one that shares nothing (`shares_nothing`) keeps blocking until
      he saves that circle again (form_of says "old"). The old form never carries `blocked` (desk-core refuses it,
      422); one signed with it anyway blocks, whatever else it turns on (fail closed)."""
    if op == "policy.set2":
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


def auto_bodies(circle: str, choice: dict, automatic: bool) -> list[dict]:
    """One auto_switch.set body per automatic intent: on where Automatic is picked and a cell grants the intent."""
    g = _grants(effective(choice))
    return [{"circle": circle, "intent": i, "on": bool(automatic) and g.get(i, "none") != "none"}
            for i in table()["automatic"]]


def _registry(policy: dict):
    """The registry version a policy.set was saved in, as the senders read it (an int, never a bool); None: the old
    form."""
    r = policy.get("registry")
    return r if isinstance(r, int) and not isinstance(r, bool) else None


def _covering(levels: list, intents: dict):
    """The coarsest enforced level that grants at least what the policy lets go of this kind's intents (rounded up:
    a circle in the old form never reads back as telling less than goes); `ask` when nothing of it goes. A policy
    beyond every enforced level reads as the finest, and its form is "old" (form_of)."""
    on = [lv for lv in levels if lv["enforced"]]
    mine = {i for lv in on for i in lv["grants"]}
    rk = (lambda i, p: R.rank(i, p) if isinstance(p, str) and p in R.LADDER.get(i, ()) else 0)
    if not on or all(rk(i, intents.get(i)) == 0 for i in mine):
        return "ask"
    for lv in on:
        if all(rk(i, intents.get(i)) <= rk(i, lv["grants"].get(i, "none")) for i in mine):
            return lv["n"]
    return on[-1]["n"]


def ticks_of(policy: dict | None, auto: dict) -> dict:
    """A circle's records read back: each kind at the coarsest enforced level that covers what the policy lets go,
    each part the policy names at the part level that covers it; Automatic when any switch of the registry's is
    on; `blocked: true` for a policy.set2 that carries the marker (`policy` as desk-core folds it, with `set2`: the
    body as signed), and for an old-form record that blocks (form_of says "old"), so a choice signed back as it reads
    keeps the block; no `blocked` key otherwise. A block reads back with nothing ticked: it releases nothing."""
    pol = policy or {}
    automatic = any(bool(auto.get(i)) for i in table()["automatic"])
    if pol.get("form") == 2:                  # policy.set2: the levels as signed, and the marker of a block
        out = {"levels": dict(pol.get("kinds") or {}), "parts": dict(pol.get("parts") or {}), "automatic": automatic}
        return {**out, "blocked": True} if blocks("policy.set2", pol.get("set2")) else out
    if policy is not None and blocks("policy.set", pol):        # the old form's block, never "shares nothing"
        return {"levels": {k: "ask" for k in kinds("kind")}, "parts": {}, "automatic": automatic, "blocked": True}
    intents = pol.get("intents") or {}
    levels = {k: _covering(_kind(k)["levels"], intents) for k in kinds("kind")}
    held = _covering(_part_levels(), intents)
    where = intents.get("whereabouts")
    if held == "ask" and where in R.LADDER["whereabouts"] and R.rank("whereabouts", where) > 0:
        held = min(lv["n"] for lv in _part_levels() if lv["enforced"])     # its trips go: at least on
    parts = {c: ("off" if held == "ask" else held) for c in sorted(pol.get("contours") or []) if isinstance(c, str)}
    return {"levels": levels, "parts": parts, "automatic": automatic}


def form_of(policy: dict | None, auto: dict, contours: dict) -> str:
    """"ticks" when the records are exactly what their own read-back signs; "old" when the owner must check and save
    again (a precision no level makes, a part gone or never shared, the old lead or quotes setting, a switch the cells
    would not set, or a body saved before the registry). A circle with no policy yet and no switch on has nothing to
    migrate. An old-form circle that shares nothing is "old" too: it blocks until he saves it again, and saving it
    asks him whether it blocks (a policy.set2 with `blocked`) or simply shares nothing."""
    if policy is None:
        return "old" if any(auto.values()) else "ticks"
    if policy.get("form") != 2 and blocks("policy.set", policy):
        return "old"
    tk = ticks_of(policy, auto)
    if policy.get("form") == 2:
        choice = {"levels": tk["levels"], "parts": tk["parts"]}
        switches = {b["intent"]: b["on"] for b in auto_bodies("", choice, tk["automatic"])}
        return "ticks" if all(bool(auto.get(i)) == switches.get(i, False) for i in set(auto) | set(switches)) \
            else "old"
    choice = {"levels": tk["levels"], "parts": tk["parts"]}
    try:
        want = policy_body("", choice, contours)
    except TickError:
        return "old"
    intents = policy.get("intents") or {}
    got = {"contours": sorted(policy.get("contours") or []),
           "intents": {i: intents.get(i, "none") for i in POLICY_INTENTS},
           "trip_lead_days": policy.get("trip_lead_days", 3), "quotes_auto": bool(policy.get("quotes_auto")),
           # saved in the registry's form: a trip of no part goes with whereabouts only then (sender, day signer)
           "registry": table()["version"] if _registry(policy) is not None else None}
    if got != {k: v for k, v in want.items() if k != "circle"} or set(intents) - set(POLICY_INTENTS) - {"other"}:
        return "old"
    switches = {b["intent"]: b["on"] for b in auto_bodies("", choice, tk["automatic"])}
    return "ticks" if all(bool(auto.get(i)) == switches.get(i, False) for i in set(auto) | set(switches)) else "old"


def _shift(kid: str, v, by: int):
    if v in NONE or by == 0:
        return v
    top = len(_kind(kid)["levels"])
    n = min(top, v + by)
    return n if n >= 1 else ("off" if _kind(kid)["per"] == "part" else "ask")


def template(circle_id: str, preset: str = "balanced", parts_by_kind: dict | None = None) -> list[tuple]:
    """A ready-made circle as choices: [(part or None, choice)], one per part of its `per_part` kind (that part at
    `own`, the kind's other parts off), else one. `parts_by_kind`: kind -> his part ids; a part of no known kind is
    off. A rule not enforced makes each cell the coarser of the circle's and the rule's (`when`)."""
    t = table()
    c = next(x for x in [*t["circles"], t["blocked"]] if x["id"] == circle_id)
    p = next(x for x in t["presets"] if x["id"] == preset)
    by = p["shift"] if circle_id in p["circles"] else 0
    rules = {r["id"]: r["enforced"] for r in t["rules"]}
    subs = [{"levels": c["levels"], "parts": c["parts"], "own": c.get("own")}]
    subs += [s for r, s in (c.get("when") or {}).items() if not rules[r]]
    parts_by_kind = parts_by_kind or {}

    def cell_of(get):
        out = None
        for s in subs:
            v = get(s)
            out = v if out is None else _coarser(out, v)
        return out

    def choice(own_part):
        levels = {k: cell_of(lambda s, k=k: _shift(k, s["levels"][k], by)) for k in kinds("kind")}
        parts = {}
        for k in kinds("part"):
            for part in parts_by_kind.get(k, []):
                if c.get("per_part") == k:
                    v = cell_of(lambda s, k=k: _shift(k, s["own"], by)) if part == own_part else "off"
                else:
                    v = cell_of(lambda s, k=k: _shift(k, s["parts"][k], by))
                parts[part] = v
        out = effective({"levels": levels, "parts": parts},
                        {part: {"kind": k} for k, ps in parts_by_kind.items() for part in ps})
        # the registry's Blocked circle signs the marker: its list blocks (blocks), whatever else its people are in
        return {**out, "blocked": True} if circle_id == t["blocked"]["id"] else out

    if c.get("per_part") and t["part_kinds"]["enforced"]:
        return [(part, choice(part)) for part in parts_by_kind.get(c["per_part"], [])]
    return [(None, choice(None))]


PROPOSAL_PREFIX = "pp_"


def proposals(contours: dict, taken=(), dismissed=()) -> list[dict]:
    """The circles Suslik proposes from his own parts (circles are independent sets: one per job, per hobby, per
    family group), sorted by kind as the registry lists them, then by part id. Only from what the server knows: a
    part's kind, signed by his app in contours.set (a part of no kind is never guessed into one), each part shareable
    (not deleted, not never shared). One proposal per part, never for a part some circle already has on (`taken`) or
    one he deleted (`dismissed`: proposal ids). Each is

        {id: "pp_<part>", part, kind, ticks: {levels, parts: {part: own}, automatic: false},
         name: {key, part}, why: {key, part}}

    `ticks` is a choice the app turns into the policy.set2 body (set2_body) for him to sign; `name` and `why` are the
    registry's words with the part's own name put in by the app. Nothing is signed or shared until he accepts it."""
    t = table()
    out = []
    order = list(t["proposals"])
    for cid in sorted(contours or {}):
        kind = part_kind(cid, contours)
        pid = PROPOSAL_PREFIX + cid
        if kind not in t["proposals"] or not cid.startswith(PART_PREFIX) or not _shareable(cid, contours) \
                or cid in set(taken) or pid in set(dismissed):
            continue
        pr = t["proposals"][kind]
        choice = effective({"levels": pr["levels"], "parts": {cid: pr["own"]}}, contours)
        out.append({"id": pid, "part": cid, "kind": kind,
                    "ticks": {"levels": choice["levels"], "parts": choice["parts"], "automatic": False},
                    "name": {"key": f"proposal.{kind}", "part": cid},
                    "why": {"key": f"proposal.{kind}.why", "part": cid}})
    return sorted(out, key=lambda p: (order.index(p["kind"]), p["part"]))


def words(lang: str) -> dict:
    w = table()["words"]
    return w.get(lang) or w["en"]


# ------------------------------------------------------------------------------------------------ policy.set3

# One circle is its people and checkboxes over his facts (suslik/docs/API.md "policy.set3"):
#     {circle, parts: [ct_…] sorted, each once, facts_off: sha | null, facts_on: sha | null}, or Blocked:
#     {circle, parts: [], facts_off: null, facts_on: null, blocked: true}
# facts_off / facts_on name content rows whose text is a JSON array of fact refs ("edge:<uuid>"), sorted, each once.
# A fact is in the circle when one of its parts is ticked, it is not in facts_off, and, if the labeller flagged it
# private (a never-without-asking category), it is in facts_on.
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


def fact_in(ref: str, contours, private: bool, parts, off, on) -> bool:
    """Whether one circle (its set3_read parts, off, on) shares this fact."""
    return any(c in parts for c in contours) and ref not in off and (not private or ref in on)


# ------------------------------------------------------------------------------------------------ vectors

def vectors() -> dict:
    """frontdesk/vectors/ticks.json: the registry, and what it makes of invented choices and records."""
    contours = {"ct_a": {}, "ct_b": {}, "ct_never": {"never_out": True}, "ct_gone": {"deleted": True}}
    k = kinds("kind")
    choices = [{"levels": {}, "parts": {}},
               {"levels": {k[0]: 1}, "parts": {}},
               {"levels": {x: 2 for x in k if len(_kind(x)["levels"]) >= 2}, "parts": {"ct_a": 1}},
               {"levels": {x: len(_kind(x)["levels"]) for x in k}, "parts": {"ct_a": 2, "ct_b": "off"}},
               {"levels": {x: "never" for x in k}, "parts": {"ct_a": "never", "ct_b": 1}}]
    makes = []
    for ch in choices:
        for automatic in (False, True):
            makes.append({"choice": ch, "automatic": automatic, "contours": contours, "effective": effective(ch),
                          "policy": policy_body("tc_x", ch, contours), "auto": auto_bodies("tc_x", ch, automatic)})
    refusals = [{"choice": ch, "contours": contours, "why": why} for ch, why in (
        ({"levels": {}, "parts": {"ct_never": 1}}, "a part marked never shared"),
        ({"levels": {}, "parts": {"ct_gone": 1}}, "a deleted part"),
        ({"levels": {}, "parts": {"ct_none": 1}}, "a part not in the contours"),
        ({"levels": {}, "parts": {"elsewhere": 1}}, "a part that is not a contour"),
        ({"levels": {"nowhere": 1}, "parts": {}}, "no such kind"),
        ({"levels": {k[0]: 99}, "parts": {}}, "no such level"))]
    for r in refusals:
        try:
            policy_body("tc_x", r["choice"], contours)
        except TickError:
            continue
        raise SystemExit(f"{r['choice']} made a body")
    full_choice = {"levels": {x: len(_kind(x)["levels"]) for x in k}, "parts": {"ct_a": 1}}
    full = policy_body("tc_x", full_choice, contours)
    on = {b["intent"]: b["on"] for b in auto_bodies("tc_x", full_choice, True)}
    reads = [(None, {}, "nothing signed yet"),
             (full, {}, "the registry's own body, every switch off"),
             (full, on, "Automatic"),
             ({**full, "trip_lead_days": 5}, {}, "an old lead"),
             ({**full, "quotes_auto": True}, {}, "old quotes setting"),
             ({**full, "intents": {**full["intents"], "whereabouts": "country"}}, {}, "a precision no level makes"),
             ({**full, "contours": ["ct_never"]}, {}, "a part never shared since"),
             ({**full, "intents": {i: "none" for i in POLICY_INTENTS}, "contours": []},
              {"availability": True}, "a switch on that no cell grants"),
             (None, {"availability": True}, "a switch with no policy"),
             ({**full, "intents": {i: "none" for i in POLICY_INTENTS}, "contours": []}, {},
              "the old form sharing nothing: it blocks until he saves it again, as Blocked or as sharing nothing")]
    for blocked in (True, False):         # policy.set2 as desk-core folds it: what it derives, and its body as signed
        b2 = set2_body("tc_x", {"levels": {}, "parts": {}, **({"blocked": True} if blocked else {})}, contours)
        reads.append(({**derive(b2, contours), "set2": b2}, {}, "policy.set2 with the Blocked marker" if blocked
                      else "policy.set2 sharing nothing, no marker: no block"))
    readback = [{"policy": p, "auto": a, "contours": contours, "ticks": ticks_of(p, a),
                 "form": form_of(p, a, contours), "why": why} for p, a, why in reads]
    jobs = {"work": ["ct_job1", "ct_job2"], "interests": ["ct_rowing"], "personal_life": ["ct_family"]}
    templates = [{"circle": c, "preset": p["id"], "parts_by_kind": jobs,
                  "choices": [{"own": own, "choice": ch} for own, ch in template(c, p["id"], jobs)]}
                 for c in [x["id"] for x in table()["circles"]] + [table()["blocked"]["id"]]
                 for p in table()["presets"]]
    kc = {cs[0]: {"kind": kind} for kind, cs in jobs.items()}        # a part of each kind, with its kind
    kc.update(ct_a={}, ct_never=dict(kc["ct_job1"], never_out=True))
    set2 = []
    for ch in [{"levels": {k[0]: 1}, "parts": {"ct_job1": 1}},
               {"levels": {x: len(_kind(x)["levels"]) for x in k},
                "parts": {"ct_job1": 3, "ct_rowing": 2, "ct_family": "off", "ct_a": 1}},
               {"levels": {}, "parts": {"ct_job1": 2, "ct_family": 3}}]:
        body = set2_body("tc_x", ch, kc)
        set2.append({"choice": ch, "contours": kc, "body": body, "derived": derive(body, kc), "why": "signed"})
    signed = set2[1]["body"]
    for body, cs, why in (
            (signed, {**kc, "ct_job1": kc["ct_rowing"]}, "a part's kind changed since: its finest level, no more"),
            (signed, {**kc, "ct_rowing": dict(kc["ct_rowing"], never_out=True)}, "a part never shared since"),
            ({**signed, "registry": True}, kc, "a registry that is not a number: nothing goes"),
            ({**signed, "intents": {}}, kc, "a key the body does not have: nothing goes"),
            ({k_: v for k_, v in signed.items() if k_ != "registry"}, kc, "a key missing: nothing goes")):
        set2.append({"choice": None, "contours": cs, "body": body, "derived": derive(body, cs), "why": why})
    # which lists block (ticks.blocks, sender.blocked_by): every ready-made circle's records, in both forms (only
    # Blocked's policy.set2 carries the marker; any old-form record that shares nothing blocks until he saves it
    # again), a policy.set2 that shares nothing with no marker (no block), and the marker in bodies of other shapes
    every = {c: {"kind": kind} for kind, cs in jobs.items() for c in cs}
    blocks_ = []
    for t in templates:
        ch, why = t["choices"][0]["choice"], f"ready-made {t['circle']}, {t['preset']}"
        blocks_.append({"op": "policy.set2", "body": set2_body("tc_x", ch, every), "why": why})
        blocks_.append({"op": "policy.set", "body": policy_body("tc_x", ch, every), "why": f"{why}, the old form"})
    cells = {k: NONE[n % len(NONE)] for n, k in enumerate(kinds("kind"))}
    off = {**set2_body("tc_x", {"levels": {}, "parts": {}}, every), "kinds": cells}
    marked = set2_body("tc_x", {"levels": {}, "parts": {}, "blocked": True}, every)
    blocks_ += [
        {"op": "policy.set2", "body": off, "why": "every kind at a cell that releases nothing, no marker: no block"},
        {"op": "policy.set2", "body": {**off, "kinds": list(cells)}, "why": "not of its shape, no marker: no block"},
        {"op": "policy.set2", "body": marked, "why": "the marker, nothing ticked: a block"},
        {"op": "policy.set2", "body": {**marked, "blocked": False},
         "why": "the marker false: desk-core refuses it; signed anyway, it blocks (fail closed)"},
        {"op": "policy.set2", "body": {**marked, "kinds": {**marked["kinds"], k[0]: 1}},
         "why": "the marker with a kind ticked: desk-core refuses it; signed anyway, it blocks and releases nothing"},
        {"op": "policy.set", "body": {**policy_body("tc_x", {"levels": {}, "parts": {}}, every), "blocked": False},
         "why": "the old form, sharing nothing: its marker is not read, it blocks"}]
    for b in blocks_:
        b["blocks"] = blocks(b["op"], b["body"])
        b["readable"] = readable(b["body"], every) if b["op"] == "policy.set2" else None
    # choices that sign no policy.set2: the marker on a choice that shares something, or not true
    blocked_refusals = [{"choice": ch, "contours": every, "why": why} for ch, why in (
        ({"levels": {k[0]: 1}, "parts": {}, "blocked": True}, "the marker with a kind ticked"),
        ({"levels": {}, "parts": {"ct_job1": 1}, "blocked": True}, "the marker with a part on"),
        ({"levels": {}, "parts": {}, "blocked": False}, "the marker false: left out instead"))]
    for r in blocked_refusals:
        try:
            set2_body("tc_x", r["choice"], every)
        except TickError:
            continue
        raise SystemExit(f"{r['choice']} made a body")
    job, hobby, family = table()["proposals"]           # the kinds proposed, in the registry's order
    pc = {"ct_job1": {"kind": job}, "ct_job2": {"kind": job}, "ct_rowing": {"kind": hobby},
          "ct_family": {"kind": family}, "ct_nokind": {}, "ct_health": {"kind": family, "never_out": True},
          "ct_gone": {"kind": job, "deleted": True}}
    proposed = [{"contours": pc, "taken": [], "dismissed": [], "proposals": proposals(pc)},
                {"contours": pc, "taken": ["ct_job2"], "dismissed": ["pp_ct_rowing"],
                 "proposals": proposals(pc, ["ct_job2"], ["pp_ct_rowing"])}]
    for x in proposed:
        for pr in x["proposals"]:
            pr["set2"] = set2_body("tc_x", pr["ticks"], pc)
    return {"ticks.json": {
        "about": "frontdesk/ticks.py over frontdesk/circle_parts.json (`table`, copied whole): `makes` are choices, "
                 "each capped to what the server enforces (`effective`), and the bodies they sign (policy.set, then "
                 "one auto_switch.set per automatic intent, in this order); `refusals` are choices that make no body; "
                 "`readback` is records read back into a choice, `form` \"old\" where the app shows the circle as "
                 "saved in the old form, to check and save again; `templates` are the ready-made circles per preset, "
                 "for invented parts by kind (a Work circle of its own per job where the preset makes one). A "
                 "part's id starts with \"ct_\": it is one of the owner's contours. `set2` is policy.set2: a choice "
                 "(null: a body built by hand), the body it signs and what every reader derives from it with "
                 "the contours (each with its `kind`) as they are now. `blocks`: whether a circle's newest policy "
                 "record makes its list a block (`blocks`, ticks.blocks): a policy.set2 carrying the signed marker "
                 "`blocked` (desk-core takes only `blocked: true` with every kind at ask, off or never and no part, "
                 "`readable`), or an old-form policy.set that shares nothing; anyone on such a list gets nothing "
                 "from any circle. A policy.set2 with no `blocked` key never blocks, even when it shares nothing. "
                 "`blocked_refusals` are choices that sign no policy.set2: the marker with anything on, or not "
                 "true. The ready-made Blocked circle's choices carry `blocked: true` (`templates`). `proposals` are the circles Suslik proposes "
                 "from invented parts (ticks.proposals: one per part of a kind the registry's `proposals` lists, "
                 "never for a part of no kind, never shared, deleted, already on in a circle (`taken`) or "
                 "deleted as a proposal (`dismissed`)), each with the policy.set2 body its ticks sign.",
        "table": table(), "makes": makes, "refusals": refusals, "readback": readback, "templates": templates,
        "set2": set2, "blocks": blocks_, "blocked_refusals": blocked_refusals, "proposals": proposed}}
