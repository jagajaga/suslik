# SPDX-License-Identifier: AGPL-3.0-only
"""frontdesk/vectors/writes.json, the list of signed writes the apps check their envelopes against: it is what
frontdesk/make_writes.py makes of the handlers now, the gateway passes every route in it, and a real desk-core takes
and refuses what it says. Invented values only."""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

import core_ops as OPS
import make_writes as W
import proto as P
from frontdesk_core_kit import Kit

ROOT = Path(__file__).resolve().parent.parent
LIST = json.loads((ROOT / "frontdesk" / "vectors" / "writes.json").read_text(encoding="utf-8"))
ROUTES = {f"{r['method']} {r['path']}": r for r in LIST["routes"]}
CHANGES = {k: r for k, r in ROUTES.items() if r["env_op"] == r["ops"] and "/peers/" not in k}


@pytest.fixture
def kit(tmp_path):
    k = Kit(tmp_path)
    k.setup_person()
    return k


def test_the_list_is_what_the_generator_writes():
    r = subprocess.run([sys.executable, str(ROOT / "frontdesk" / "make_writes.py"), "--check"],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr


def test_the_gateway_passes_every_route_in_it():
    proxy = (ROOT / "suslik" / "src" / "circles-proxy.js").read_text(encoding="utf-8")
    passed = {f"{m.upper()} {p}" for m, p in re.findall(r"\['(\w+)', '(/api/v1/[^']*)'", proxy)}
    assert len(ROUTES) > 20 and set(ROUTES) <= passed, set(ROUTES) - passed


def test_every_op_has_a_route_or_is_named_as_having_none():
    routed = {op for r in LIST["routes"] for op in r["ops"]}
    assert routed | set(LIST["unrouted"]) == set(OPS.OPS) == set(LIST["ops"]) and not routed & set(LIST["unrouted"])
    assert LIST["unrouted"] == ["root.pin"]                # this server's own root: no app signs it


def _value(field: str) -> str:
    return {"person": "pe_AAAAAAAA", "circle": "tc_AAAAAAAA", "asker": "as_AAAAAAAA",
            "scope": "tc_AAAAAAAA"}.get(field, "a" * 32)


def _leaf(kit, op, of=_value):
    """A change of `op` with the object the list gives it, its fields filled in."""
    form = LIST["ops"][op]
    fields = re.findall(r"<(\w+)[^>]*>", form["obj"])
    body = {f: of(f) for f in fields}
    obj = re.sub(r"<(\w+)[^>]*>", lambda m: body[m.group(1)], form["obj"])
    if op == "asker.nonce":
        body.update(nonce=P.b64u(b"\0" * 8), ts=kit.clock())
    if op == "statement.mark":
        obj, body = "statement:st_AAAAAAAA", {}
    return kit.owner.change(form["chain"], op, obj, body)


def _send(kit, key, leaves, path_id=None):
    method, path = key.split(" ")
    ids = {"approvers": "a" * 32, "askers": _value("asker"), "trust-circles": _value("circle"), "asks": "a" * 32,
           "people": _value("person"), "proposals": "pp_ct_AAAAAAAA"}
    path = re.sub(r"/([\w-]+)/:\w+", lambda m: f"/{m.group(1)}/{path_id or ids[m.group(1)]}", path[4:])
    return kit.call(method, path, kit.owner.sign(leaves[0]["op"], leaves, ts=kit.clock()))


OWN = [op for op in LIST["ops"] if LIST["ops"][op]["chain"] and not op.startswith("peer.")
       and op not in ("asker.peer", "root.pin")]


@pytest.mark.parametrize("key", sorted(CHANGES))
def test_a_real_desk_core_takes_the_ops_it_lists_and_no_other(kit, key):
    """On the real route: an op outside the list is `op_not_here`; one in it gets past that, whatever its invented body
    then comes to. What the list says of a second change and of the path's object holds too."""
    route = CHANGES[key]
    for op in OWN:
        s, out = _send(kit, key, [_leaf(kit, op)])
        assert (out.get("code") == "op_not_here") == (op not in route["ops"]), (op, s, out)
    op = route["ops"][0]
    if route.get("of_path") and LIST["ops"][op]["chain"] != "approvers":       # there its own rules refuse it first
        right = _send(kit, key, [_leaf(kit, op)])[1].get("code")
        assert right != "bad_leaf" or op == "hold.lift", right                 # (a hold's path is an ask: none here)
        s, out = _send(kit, key, [_leaf(kit, op)], path_id="zz_AAAAAAAA")
        assert (s, out["code"]) == (400, "bad_leaf"), out
    for op in route.get("once", []):
        leaf = _leaf(kit, op)
        if leaf["chain"] == "approvers":
            continue                                       # a second one of an object is stale there already
        again = {**leaf, "salt": P.salt(), "base_version": leaf["base_version"] + 1}
        s, out = _send(kit, key, [leaf, again])
        assert (s, out["code"]) == (400, "bad_leaf"), out


def test_a_nonce_before_its_pending_changes_nothing(kit):
    """`after`: the order the list gives is the fold's."""
    import os

    import assertion as AS
    assert LIST["after"] == {"asker.nonce": "asker.pending", "asker.confirm": "asker.nonce"}
    sha = AS.cred_sha256(P.pub_of(P.new_key()))
    body = {"asker": kit.asker, "cred_sha256": sha}
    n = kit.owner.state().versions[("askers", kit.asker)]
    nonce = {**body, "nonce": P.b64u(os.urandom(8)), "ts": kit.clock()}
    leaves = [kit.owner.change("askers", op, kit.asker, b, base_version=n + i)
              for i, (op, b) in enumerate((("asker.nonce", nonce), ("asker.pending", body)))]
    s, out = _send(kit, "POST /api/v1/askers/:id/nonce", leaves)
    assert s == 200 and kit.desk.view().device_state(kit.asker, sha) == "pending", out


def test_the_generator_stops_at_a_write_that_asks_for_no_envelope(tmp_path):
    desk = W.Desk(str(tmp_path))
    with pytest.raises(SystemExit, match="asked for no envelope"):
        W._route(desk, "POST", "/v1/new", lambda req: desk.apply())
    assert W._route(desk, "POST", "/v1/asks/dismiss", lambda req: (200, {})) is None


@pytest.fixture(autouse=True)
def _calendar_answers(monkeypatch):
    """desk-core's calendar answers (templates, day rows, his days) are off in production while circles share only
    ticked facts (core_desk.CALENDAR); this file drives that path, as it was until it is removed."""
    import core_desk
    monkeypatch.setattr(core_desk, "CALENDAR", True)
