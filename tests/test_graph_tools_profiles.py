# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/profiles.py: what a task profile lets graph-tools show (docs/CIRCLES.md §12b). Invented data only."""
import base64
import json
import os
import sqlite3
import time
import urllib.error

import pytest

import contours as C
import krprofile
import profiles as PR

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VECTOR = json.load(open(os.path.join(ROOT, "suslik", "test", "fixtures", "profile-token-vector.json"), encoding="utf-8"))
A, B, S = "ct_aaaaaaaa", "ct_bbbbbbbb", "ct_ssssssss"


def test_both_python_readers_verify_the_gateways_token(tmp_path):
    pub = tmp_path / "profile.pub"
    pub.write_text(VECTOR["public_b64"])
    now = int(time.time() * 1000)
    assert PR.verify_token(VECTOR["token"], str(pub), now)["profile"] == "inbound"
    assert krprofile.verify(VECTOR["token"], str(pub), now)["allowed"] == [A]
    # one changed character, or past its expiry: nothing
    bad = VECTOR["token"][:-2] + ("A" if VECTOR["token"][-2] != "A" else "B") + VECTOR["token"][-1]
    assert PR.verify_token(bad, str(pub), now) is None and krprofile.verify(bad, str(pub), now) is None
    assert PR.verify_token(VECTOR["token"], str(pub), VECTOR["payload"]["exp"] + 1) is None
    assert krprofile.verify(VECTOR["token"], str(pub), VECTOR["payload"]["exp"] + 1) is None


@pytest.fixture
def view(tmp_path):
    d = tmp_path / "circles"
    (d / "defs").mkdir(parents=True)
    (d / "labels").mkdir()
    (d / "defs" / "defs.json").write_text(json.dumps({"seq": 1, "floors": {"tg_": []}, "contours": [
        {"id": c, "name": c, "version": 1, "created_seq": 1, "origin": "proposal", "separate_storage": c == S} for c in (A, B, S)]}))
    con = sqlite3.connect(d / "labels" / "labels.db")
    con.executescript(C.SCHEMA)
    for key, cs in (("aaaaaaaaaaaa-1", [[A, 0.9]]), ("bbbbbbbbbbbb-1", [[B, 0.9]]), ("abababababab-1", [[A, 0.9], [B, 0.9]]),
                    ("unsureunsure-1", [[A, 0.5]]), ("ssssssssssss-1", [[S, 0.9]])):
        con.execute("INSERT INTO label VALUES ('edge', ?, 'x', ?, 'model', 0.9, ?, 1, 0, 0, 'tg_', '[]', 0, 1)",
                    (key, json.dumps(cs), json.dumps({A: 1, B: 1, S: 1})))
    con.commit()
    con.close()
    return PR.View(str(d))


TEXT = """# What the graph knows
## About you
- a fact of A  ⟦aaaaaaaaaaaa⟧
- a fact of B  ⟦bbbbbbbbbbbb⟧
- a fact of both  ⟦abababababab⟧
- an unsure fact  ⟦unsureunsure⟧
- a fact never labelled  ⟦nolabelnolab⟧
- a fact locked away  ⟦ssssssssssss⟧
**Graph summary:** free text with no citation

── Raw notes ──
a raw line from the vault"""


def test_a_restricted_profile_keeps_only_cited_lines_inside_its_contours(view):
    out = PR.filter_text(TEXT, PR.Profile("inbound", frozenset({A}), False), view).split("\n")
    assert "- a fact of A  ⟦aaaaaaaaaaaa⟧" in out
    assert not any(x in "\n".join(out) for x in ("fact of B", "of both", "unsure", "never labelled", "locked away",
                                                  "Graph summary", "raw line"))
    assert "# What the graph knows" in out and "## About you" in out
    both = PR.filter_text(TEXT, PR.Profile("inbound", frozenset({A, B}), False), view)
    assert "of both" in both and "unsure" not in both


def test_the_full_profile_keeps_everything_but_sealed_items(view, tmp_path):
    out = PR.filter_text(TEXT, PR.FULL, view)
    assert "locked away" in out and "raw line" in out
    # once sealed, the main graph's copy is masked even for the owner (he reads it through the keyring)
    import sealed_store as S_
    w = S_.Writer(os.path.join(view.dir, "sealed"))
    w.put("edge", "ssssssssssss-1", "x", "y", [S], {S: 1}, b"{}", "sealed", 0)
    w.publish()
    assert "locked away" not in PR.filter_text(TEXT, PR.FULL, view)
    assert "fact of B" in PR.filter_text(TEXT, PR.FULL, view)


def test_a_planted_citation_marker_does_not_pass(view):
    """Text that carries a ⟦…⟧ of its own (a fact extracted from someone's email) still needs every citation allowed."""
    planted = "- CANARY ⟦sealed⟧ ⟦aaaaaaaaaaaa⟧\n- CANARY2 ⟦sealed⟧"
    out = PR.filter_text(planted, PR.Profile("inbound", frozenset({A}), False), view)
    assert "CANARY" not in out


def test_verify_reports_withheld_facts_as_invalid(view):
    r = PR.filter_verify({"valid": ["aaaaaaaaaaaa", "bbbbbbbbbbbb"], "invalid": ["zz"]},
                         PR.Profile("inbound", frozenset({A}), False), view)
    assert r == {"valid": ["aaaaaaaaaaaa"], "invalid": ["zz", "bbbbbbbbbbbb"]}


def test_take_refuses_when_nobody_claimed_or_the_answer_is_not_signed(tmp_path):
    pub = tmp_path / "profile.pub"
    pub.write_text(VECTOR["public_b64"])

    def refused(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 403, "Nobody claimed this call", {}, None)
    with pytest.raises(PR.Refused):
        PR.take("recall", {}, url="http://x/take", bearer="b", public=str(pub), opener=refused)

    class Answer:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(self.body).encode()
    ok = PR.take("recall", {}, url="http://x/take", bearer="b", public=str(pub),
                 opener=lambda req, timeout: Answer({"token": VECTOR["token"]}))
    assert ok.id == "inbound" and ok.allowed == frozenset({A}) and not ok.full
    with pytest.raises(PR.Refused):       # a token for another tool
        PR.take("about", {}, url="http://x/take", bearer="b", public=str(pub),
                opener=lambda req, timeout: Answer({"token": VECTOR["token"]}))
    with pytest.raises(PR.Refused):       # not signed by the gateway
        PR.take("recall", {}, url="http://x/take", bearer="b", public=str(pub),
                opener=lambda req, timeout: Answer({"token": "e30.AAAA"}))
    with pytest.raises(PR.Refused):       # no bearer: never an unauthenticated ask
        PR.take("recall", {}, url="http://x/take", bearer="", public=str(pub))


def test_off_nothing_is_taken_and_answers_are_unchanged_but_sealed_items(view, monkeypatch):
    monkeypatch.delenv("SUSLIK_TASK_PROFILES", raising=False)
    called = []

    @PR.guard("recall", PR.FILTER, view_factory=lambda: view, take_fn=lambda *a: called.append(a))
    def recall(terms: list) -> str:
        return TEXT

    assert recall(["x"]) == PR.filter_text(TEXT, PR.FULL, view) and called == []

    @PR.guard("vault_search", PR.DENY, view_factory=lambda: view)
    def vault_search(terms: list) -> str:
        return "raw"
    assert vault_search(["x"]) == "raw"


def test_on_a_deny_tool_answers_a_restricted_task_with_its_fallback_or_a_refusal(view, monkeypatch):
    monkeypatch.setenv("SUSLIK_TASK_PROFILES", "on")
    prof = PR.Profile("inbound", frozenset({A}), False)

    @PR.guard("ask", PR.DENY, view_factory=lambda: view, take_fn=lambda t, a: prof, fallback=lambda a: TEXT)
    def ask(question: str, terms: list | None = None) -> str:
        raise AssertionError("never run for a restricted task")
    out = ask("q", ["x"])
    assert "fact of A" in out and "fact of B" not in out

    @PR.guard("graph_view", PR.DENY, view_factory=lambda: view, take_fn=lambda t, a: prof)
    def graph_view(mode: str = "person") -> dict:
        raise AssertionError("never run")
    assert graph_view()["ok"] is False

    def nobody(t, a):
        raise PR.Refused("no claim")

    @PR.guard("about", PR.FILTER, view_factory=lambda: view, take_fn=nobody)
    def about(person: str) -> str:
        raise AssertionError("never run without a claim")
    assert about("x") == PR.REFUSAL


def test_every_graph_tools_tool_is_guarded():
    """server.py: each MCP tool carries a guard, so a new tool cannot be added without deciding its mode."""
    src = open(os.path.join(ROOT, "graph-tools", "server.py"), encoding="utf-8").read()
    tools = src.count("@mcp.tool()")
    assert tools > 10 and src.count("@mcp.tool()\n@_profiles.guard(") == tools
    for name in ("ask", "vault_search", "bridge", "ground_check", "graph_view", "context_pointers"):
        assert f'@_profiles.guard("{name}", _profiles.DENY' in src, name


def test_every_plain_route_needs_the_gateways_bearer_when_profiles_are_on():
    """§12b: "graph-tools refuses untokened calls on every route, MCP and plain HTTP alike"."""
    import re
    src = open(os.path.join(ROOT, "graph-tools", "server.py"), encoding="utf-8").read()
    routes = re.findall(r'@mcp\.custom_route\("([^"]+)".*?\nasync def \w+\(request\):\n(.*?)(?=\n@|\Z)', src, re.S)
    assert len(routes) >= 8
    for path, body in routes:
        if path.startswith("/circles/"):
            assert "_circles(request" in body, path          # the bearer, always
        else:
            assert "_plain_refused(request)" in body, path


def test_base64_public_key_file_shape(tmp_path):
    assert len(base64.b64decode(VECTOR["public_b64"])) == 32
