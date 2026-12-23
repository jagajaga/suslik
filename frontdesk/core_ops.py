# SPDX-License-Identifier: AGPL-3.0-only
"""Every op an owner route may append: its chain and the `obj` its body fixes (suslik/docs/API.md "Ops").

desk-core refuses a leaf whose chain or obj does not match its body, so `base_version` counts per real object and one
op can never stand in for another."""
from __future__ import annotations

import proto as P


def _f(fmt: str, *keys):
    def obj(b: dict):
        vals = [b.get(k) for k in keys]
        if any(not isinstance(x, str) or not x or ":" in x and k != "key" for x, k in zip(vals, keys)):
            return None
        return fmt.format(*vals)
    return obj


def _hex(fmt: str, key: str, n: int):
    """An obj from one lowercase-hex field of exactly `n` digits (invite codes, root fingerprints, body hashes)."""
    def obj(b: dict):
        v = b.get(key)
        if not isinstance(v, str) or len(v) != n or any(c not in "0123456789abcdef" for c in v):
            return None
        return fmt.format(v)
    return obj


def _revocation(b: dict):
    """obj "revocation:<first 32 hex of sha256(agree_pub)>": the approving device's own P-256 key-agreement key
    (SEC1, base64url, 87 characters), which fed-signer wraps the revocation to."""
    k = b.get("agree_pub")
    if set(b) != {"agree_pub"} or not isinstance(k, str) or len(k) != 87:
        return None
    try:
        P.load_pub(k)
    except (P.ProtoError, ValueError, TypeError):
        return None
    return f"revocation:{P.hx(P.unb64u(k))[:32]}"


def _const(s: str):
    return lambda b: s


def _widen(b: dict):
    p = b.get("person")
    which = b.get("intent") or b.get("contour")
    if not isinstance(p, str) or not isinstance(which, str):
        return None
    return f"widen:{p}:{which}"


def _budgets(b: dict):
    s = b.get("scope")
    return f"budgets:{s}" if isinstance(s, str) and s else None


# op -> (chain, obj from body)
OPS = {
    "approver.add": ("approvers", _f("approver:{}", "key")),
    "approver.revoke": ("approvers", _f("approver:{}", "key")),
    "recovery.rotate": ("approvers", _const("recovery")),
    "recovery.cancel": ("approvers", _const("recovery")),
    "asker.invite": ("askers", _f("{}", "asker")),
    "asker.pending": ("askers", _f("{}", "asker")),
    "asker.nonce": ("askers", _f("{}", "asker")),
    "asker.confirm": ("askers", _f("{}", "asker")),
    "asker.revoke": ("askers", _f("{}", "asker")),
    "asker.suspend": ("askers", _f("{}", "asker")),
    "asker.peer": ("askers", lambda b: None),          # obj = the asker id (PROTOCOL.md §4); see obj_ok
    "root.pin": ("askers", lambda b: None),            # obj = our own root fingerprint, body {}
    "contours.set": ("release", _const("contours")),
    "policy.set": ("release", _f("policy:{}", "circle")),
    "policy.set2": ("release", _f("policy:{}", "circle")),     # the same obj: the newest of either form wins
    "policy.set3": ("release", _f("policy:{}", "circle")),     # the one form readers read (ticks.set3_read)
    "policy.widen": ("release", _widen),
    "circle.members": ("release", _f("members:{}", "circle")),
    "circle.delete": ("release", _f("circle:{}", "circle")),
    "wording.set": ("release", _f("wording:{}", "lang")),
    "budgets.set": ("release", _budgets),
    "owner.name": ("release", _const("owner.name")),
    "statement.mark": ("release", lambda b: None),     # obj "statement:<st>": checked against the leaf, see obj_ok
    "quote.mark": ("release", _f("quote:{}", "key")),
    "trip.confirm": ("release", _f("trip:{}", "trip")),
    "auto_switch.set": ("release", lambda b: f"auto:{b.get('circle')}:{b.get('intent')}"
                        if isinstance(b.get("circle"), str) and isinstance(b.get("intent"), str) else None),
    "stop.all": ("release", _const("stop")),
    "lift.stop": ("release", _const("stop")),
    "heads.min": ("release", _const("heads.min")),
    "heads.accept": ("release", _const("heads.accept")),
    "asks.undo": ("release", _f("undo:{}", "ask")),
    "parse.substitute": ("release", _f("parse:{}", "ask")),
    "person.name": ("changes", _f("person:{}", "person")),
    "person.registry": ("changes", _f("registry:{}", "person")),
    "circle.name": ("changes", _f("circle:{}", "circle")),
    "contour.name": ("changes", _f("contour:{}", "contour")),
    "approver.name": ("changes", _f("approver:{}", "key")),
    "hold.lift": ("changes", _f("hold:{}", "person")),
    "settings.set": ("changes", _f("settings:{}", "key")),
    "home.set": ("changes", _const("home")),
    "calendar.classify": ("changes", _f("calendar:{}", "calendar")),
    "calendar.seen": ("changes", _const("seen")),
    "slot.accept": ("changes", _f("slot:{}", "ask")),
    # Suslik-to-Suslik (frontdesk/peers.py, phase 4): root fingerprints are hex(sha256(root pub)), 64 digits
    "peer.invite": ("changes", _hex("invite:{}", "invite", 32)),
    "peer.accept": ("changes", _hex("peer:{}", "fp", 64)),
    "peer.remove": ("changes", _hex("peer:{}", "peer", 64)),
    "peer.verify": ("changes", _hex("verify:{}", "peer", 64)),
    "peer.rejoin": ("changes", _f("rejoin:{}", "group")),
    "peer.add": ("changes", _f("add:{}:{}", "group", "peer")),
    "peer.ask": ("changes", _hex("ask:{}", "body_sha256", 64)),     # verified as an approval, never appended
    "peer.revocation": ("changes", _revocation),                     # likewise
}

# ops verified as an owner's approval and never appended (like a preview's text leaf)
NEVER_APPENDED = frozenset({"peer.ask", "peer.revocation"})

# what the generic route, POST /v1/circles/changes, takes
CHANGES_ROUTE = frozenset({"asker.suspend", "contours.set", "policy.widen", "wording.set", "budgets.set", "owner.name",
                           "circle.members", "statement.mark", "quote.mark", "trip.confirm", "stop.all", "lift.stop",
                           "heads.min", "heads.accept", "approver.name", "settings.set", "home.set",
                           "calendar.classify", "calendar.seen", "contour.name"})

# the ops a decision envelope may carry beside its decisions (one card only)
DECISION_CHANGES = frozenset({"policy.widen", "parse.substitute", "slot.accept"})

# fields of each body that name a content row by hash (the row rides in the request's `content`); a tuple: several
CONTENT_FIELDS = {"person.name": "name_sha", "circle.name": "name_sha", "approver.name": "name_sha",
                  "contour.name": "name_sha",
                  "policy.set3": ("facts_off", "facts_on"),
                  "home.set": "sha", "trip.confirm": "sha", "slot.accept": "sha", "statement.mark": "sha"}


def obj_ok(leaf: dict) -> bool:
    op = leaf.get("op")
    if op not in OPS or OPS[op][0] != leaf.get("chain"):
        return False
    b = leaf.get("body") or {}
    if op == "asker.peer":
        o = leaf.get("obj")
        return isinstance(o, str) and o.startswith("as_") and isinstance(b.get("person"), str) \
            and isinstance(b.get("root"), str)
    if op == "root.pin":
        return b == {} and isinstance(leaf.get("obj"), str) and len(leaf["obj"]) == 64
    if op == "statement.mark":
        o = leaf.get("obj", "")
        return isinstance(o, str) and o.startswith("statement:st_") and len(o) <= 40
    want = OPS[op][1](b)
    return want is not None and want == leaf.get("obj")
