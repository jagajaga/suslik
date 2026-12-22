# SPDX-License-Identifier: AGPL-3.0-only
"""graph-tools/contour_parts.py: the owner's topic parts, made from his memory's facts by clustering their embeddings in
two levels, one model call a part for its name, the labeller's questions (tier, never) asked in batches, ids that stay
across runs, and mail only in the vault joined to its nearest part. A stand-in graph of synthetic facts and vectors, a
stand-in model and embedder. Invented people, places and companies only."""
import io
import json
import re
import sqlite3
import urllib.error

import pytest

# graph-tools runs on Python 3.12, the only one numpy 2.5 is built for: the 3.11 run has no numpy and skips this file
np = pytest.importorskip("numpy")

import contour_label as L
import contour_parts as P
import contours as C

DIM = 64
RNG = np.random.default_rng(7)
TENNIS, BUDGETS = (v / np.linalg.norm(v) for v in RNG.normal(size=(2, DIM)))


def vec(base, rng, noise=0.3):
    v = base + noise * rng.normal(size=DIM) / np.sqrt(DIM)
    return (v / np.linalg.norm(v)).tolist()


def fact(key, text, base, rng, ends=("e_owner", None), g="tg_101", at="2026-11-01T10:00:00Z"):
    a, b = ends
    return {"key": key, "g": g, "text": text, "at": at, "a": a, "b": b, "ac": "owner" if a == "e_owner" else None,
            "ap": None, "bc": None, "bp": None, "emb": vec(base, rng) if base is not None else
            (rng.normal(size=DIM) / np.sqrt(DIM)).tolist()}


def corpus(n=30, noise=4, seed=1, prefix=""):
    """Two clear topics (his tennis, his company's budgets), a few facts about nothing in particular."""
    rng = np.random.default_rng(seed)
    out = []
    for i in range(n):
        out.append(fact(f"{prefix}t{i:03d}", f"Alex played tennis at the Belmont club, match {prefix}{i}", TENNIS, rng,
                        ("e_owner", "e_club"), at=f"2026-11-{1 + i % 28:02d}T10:00:00Z"))
        text = (f"Alex's salary is part of the Northwind budget, line {prefix}{i}" if i % 10 == 0 else
                f"The Northwind budget review {prefix}{i} was approved by the board")
        out.append(fact(f"{prefix}b{i:03d}", text, BUDGETS, rng, ("e_owner", "e_board"), g="gmail_x",
                        at=f"2026-10-{1 + i % 28:02d}T10:00:00Z"))
    for i in range(noise):
        out.append(fact(f"{prefix}n{i:03d}", f"A thing happened, {prefix}{i}", None, rng, (f"e_x{i}", None)))
    return out


class FakeGraph:
    def __init__(self, facts):
        self.facts = facts
        self.queries = []

    def stream(self, query, **params):
        self.queries.append(query)
        assert not re.search(r"\b(SET|CREATE|MERGE|DELETE|REMOVE)\b", query), "read-only"
        if query == P.COUNT:
            return iter([{"n": len(self.facts)}])
        if query == P.SAMPLE:
            return iter([{"emb": f["emb"]} for f in self.facts if f["key"].startswith(params["head"])])
        if query == P.FACTS:
            return iter([dict(f) for f in self.facts])
        raise AssertionError(query)


class FakeModel(L.Model):
    """Names a part by what its facts say; for the labeller's questions, money for a salary, else nothing, tier 1."""

    def __init__(self, drop=(), kind=None):
        super().__init__("anthropic", "claude-haiku-5-5")
        self.requests, self.drop, self.kind = [], set(drop), dict(kind or {})

    def call(self, system, user, schema, max_tokens=400):
        self.requests.append({"system": system, "user": user, "schema": schema})
        self.usage.add(self.model, {"input_tokens": 1000, "output_tokens": 100}, self.price)
        if schema is P.NAME_SCHEMA:
            if "tennis" in user:
                return {"name": "Tennis", "description": "Matches, practice and the club.",
                        "kind": self.kind.get("tennis", "interests")}, 0.0
            return {"name": "Company budgets", "description": "Plans and approvals of spending.",
                    "kind": self.kind.get("budget", "work")}, 0.0
        out = []
        for n, text in re.findall(r"^(\d+)\. (.*)$", user, re.M):
            if not any(d in text for d in self.drop):
                out.append({"n": int(n), "detail_tier": 1, "never": ["money"] if "salary" in text else []})
        return {"facts": out}, 0.0

    def kinds(self):
        return ["name" if r["schema"] is P.NAME_SCHEMA else "check" for r in self.requests]


def sources():
    table = [("chats", "Chats", lambda g, a: g.startswith("tg_"), 2),
             ("email", "Email", lambda g, a: g.startswith("gmail_"), 2),
             ("other", "Everything else", lambda g, a: True, None)]
    return L.Sources(table, [{"id": "gmail", "graph": ("email",), "vault": "Gmail", "how": "Mail."}], set())


def job(tmp, facts, model=None, circles=None, **kw):
    return P.Job(FakeGraph(facts), model or FakeModel(), sources(), circles=circles or tmp / "circles",
                 state=tmp / "state", owner="Alex", vault=kw.pop("vault", None), workers=2, **kw)


def rows(circles):
    con = C.open_snapshot(str(circles / "labels" / "labels.db"))
    try:
        return {(r["kind"], r["key"]): C.row_from(r) for r in con.execute("SELECT * FROM label")}
    finally:
        con.close()


def parts_json(circles):
    return json.loads((circles / "labels" / "parts.json").read_text())["parts"]


def gateway_adds(circles, floors=None):
    """What the gateway does with parts.json (src/contours.js syncAuto, tested in suslik/test/contours.test.js): each
    new id a part, origin auto, version 1; and his floors confirmed for the sources."""
    path = circles / "defs" / "defs.json"
    d = {"seq": 0, "contours": [], **(json.loads(path.read_text()) if path.exists() else {})}
    have = {c["id"] for c in d["contours"]}
    for p in parts_json(circles):
        if p["id"] not in have:
            d["contours"].append({"id": p["id"], "name": p["name"], "description": p["description"], "version": 1,
                                  "origin": "auto", "created_seq": d["seq"] + 1})
    d["seq"] += 1
    d["floors"] = {**d.get("floors", {}), **(floors if floors is not None else {"chats": [], "email": [], "other": []})}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(d))
    return {p["name"]: p["id"] for p in parts_json(circles)}


def by_part(circles):
    out = {}
    for (kind, key), r in rows(circles).items():
        if kind == "edge":
            out.setdefault(r.contours[0][0], set()).add(key)
    return out


def test_two_clear_topics_make_two_parts_named_with_one_call_each_and_noise_in_none(tmp_path):
    facts = corpus()
    m = FakeModel()
    st = job(tmp_path, facts, m).run()
    ps = parts_json(tmp_path / "circles")
    assert sorted(p["name"] for p in ps) == ["Company budgets", "Tennis"]
    assert all(re.fullmatch(r"ct_[a-z2-7]{12}", p["id"]) for p in ps)
    assert m.kinds().count("name") == 2                                   # one call a part, never one a fact
    assert m.kinds().count("check") == 1                                  # 60 facts: one batch of BATCH
    assert all(r["user"].count("<fact>") <= P.NAME_FACTS for r in m.requests if r["schema"] is P.NAME_SCHEMA)
    ids = {p["name"]: p["id"] for p in ps}
    got = by_part(tmp_path / "circles")
    assert got[ids["Tennis"]] == {f["key"] for f in facts if f["key"].startswith("t")}
    assert got[ids["Company budgets"]] == {f["key"] for f in facts if f["key"].startswith("b")}
    assert st["parts"] == 2 and st["noise"] == 4 and st["in_parts"] == 60
    r = rows(tmp_path / "circles")[("edge", "t000")]
    assert r.tier == 1 and r.never == [] and r.episodes == [] and r.source == "chats"


def test_every_part_gets_its_kind_from_its_naming_call_and_none_is_listed_without_one(tmp_path):
    """The owner: "no-one will label anything, do that automatically". The naming call also gives the part's kind
    (the registry's part kinds only), parts.json carries it for the gateway, and his app signs it with the name. An
    answer with no kind the registry has lists nothing and is asked again next run; a part named before parts had
    kinds keeps its name and takes only the kind."""
    circles = tmp_path / "circles"
    m = FakeModel()
    job(tmp_path, corpus(), m).run()
    assert {p["name"]: p["kind"] for p in parts_json(circles)} == {"Tennis": "interests", "Company budgets": "work"}
    assert m.requests[0]["schema"]["properties"]["kind"]["enum"] == list(P.KIND_IDS)
    assert all(k in m.requests[0]["system"] for k in P.KIND_IDS)
    # a kind off the registry: that part waits, unlisted, for the next run
    tmp2 = tmp_path / "again"
    m = FakeModel(kind={"tennis": "hobby"})
    job(tmp2, corpus(), m).run()
    assert [p["name"] for p in parts_json(tmp2 / "circles")] == ["Company budgets"]
    kept = L.Work(tmp2 / "state" / "work.db").meta("auto_parts", {})
    assert sorted(v["name"] for v in kept.values()) == ["Company budgets"]   # nothing kept of the odd answer
    m = FakeModel()
    job(tmp2, corpus(), m).run()
    assert m.kinds().count("name") == 1
    assert {p["name"]: p["kind"] for p in parts_json(tmp2 / "circles")} == {"Tennis": "interests",
                                                                            "Company budgets": "work"}
    # named before kinds: the name stays, the kind is added, and the gateway's part is not asked about again
    w = L.Work(tmp_path / "state" / "work.db")
    named = w.meta("auto_parts", {})
    for v in named.values():
        v.pop("kind")
        v["name"] = "Old " + v["name"]
    w.set_meta("auto_parts", named)
    gateway_adds(circles)
    job(tmp_path, corpus(), FakeModel(kind={"tennis": "hobby", "budget": "hobby"})).run()
    assert parts_json(circles) == []                                     # not listed until a kind comes
    m = FakeModel()
    job(tmp_path, corpus(), m).run()
    assert m.kinds().count("name") == 2
    assert {p["name"]: p["kind"] for p in parts_json(circles)} == {"Old Tennis": "interests",
                                                                   "Old Company budgets": "work"}
    m = FakeModel()
    job(tmp_path, corpus(), m).run()
    assert "name" not in m.kinds()


def test_a_rerun_keeps_each_parts_id_and_name_and_asks_only_about_new_facts(tmp_path):
    first = corpus()
    job(tmp_path, first).run()
    before = {p["name"]: p["id"] for p in parts_json(tmp_path / "circles")}
    gateway_adds(tmp_path / "circles")
    # new facts, whose keys come first in the order level 1 reads them, and the old ones in another order
    more = corpus(n=12, noise=0, seed=2, prefix="0")
    m = FakeModel()
    job(tmp_path, more + first[::-1], m).run()
    after = {p["name"]: p["id"] for p in parts_json(tmp_path / "circles")}
    assert after == before
    assert m.kinds() == ["check"]                                         # no new name; the 24 new facts only
    assert m.requests[0]["user"].count("\n") - 1 == 24
    got = by_part(tmp_path / "circles")
    assert {k for k in got[before["Tennis"]] if k.startswith("0")} == {f"0t{i:03d}" for i in range(12)}


def test_the_never_categories_stay_out_and_unasked_facts_have_no_tier(tmp_path):
    facts = corpus()
    st = job(tmp_path, facts, FakeModel(drop={"review 3 "})).run()
    rs = rows(tmp_path / "circles")
    salary = [k for k, r in rs.items() if r.never == ["money"]]
    assert sorted(k for _, k in salary) == ["b000", "b010", "b020"]
    assert st["kept_out"] == 3 and st["never"] == {"money": 3}
    assert rs[("edge", "b003")].tier is None and rs[("edge", "b003")].never is None   # left out of the answer
    # the run's budget spent: nothing is asked, and no fact has a tier
    job(tmp_path / "poor", corpus(seed=3), FakeModel(), run_usd=0.0).run()
    assert all(r.tier is None for r in rows(tmp_path / "poor" / "circles").values())


@pytest.mark.parametrize("answer", [{"facts": [{"n": 1, "detail_tier": 7, "never": "money"}]},
                                    {"facts": [{"n": 1, "detail_tier": True, "never": [3]}]}])
def test_an_answer_off_the_schema_reads_as_the_strictest(answer):
    assert P.parse_check(answer, 2) == {1: (3, sorted(L.NEVER_IDS))}


def test_the_labellers_own_words_for_tier_and_never():
    assert P.TIER_WORDS in L.LABEL_PROMPT
    assert "{never}" in P.CHECK_PROMPT and "never:" in L.LABEL_PROMPT
    schema = P.check_schema()["properties"]["facts"]["items"]["properties"]
    assert schema["never"]["items"]["enum"] == list(L.NEVER_IDS) and schema["detail_tier"]["enum"] == list(L.TIERS)


def test_vault_mail_goes_to_the_nearest_part_and_other_notes_are_not_read(tmp_path):
    vault = tmp_path / "vault"
    (vault / "Gmail").mkdir(parents=True)
    (vault / "Notes").mkdir()
    (vault / "Gmail" / "2026-11-03 Court.md").write_text("The Belmont club confirms the tennis court for Sunday.\n")
    (vault / "Gmail" / "2026-11-04 Review.md").write_text("Attached: the Northwind budget for the board.\n")
    (vault / "Notes" / "2026-11-05 Tennis.md").write_text("My own tennis notes.\n")
    seen = []

    def embed(texts):
        seen.extend(texts)
        rng = np.random.default_rng(5)
        return np.asarray([vec(TENNIS if "tennis" in t else BUDGETS, rng, 0.2) for t in texts], dtype=np.float32)

    st = job(tmp_path, corpus(), vault=vault, embed=embed).run()
    ids = {p["name"]: p["id"] for p in parts_json(tmp_path / "circles")}
    units = {k: r for (kind, k), r in rows(tmp_path / "circles").items() if kind == "unit"}
    assert {k.split("#")[0]: r.contours[0][0] for k, r in units.items()} == {
        "Gmail/2026-11-03 Court.md": ids["Tennis"], "Gmail/2026-11-04 Review.md": ids["Company budgets"]}
    assert all(r.source == "email" and r.tier is None for r in units.values())
    assert not any("own tennis notes" in t for t in seen) and st["units"] == 2
    # their vectors are kept: a rerun embeds nothing; with no embedder reachable, no unit and no failure
    seen.clear()
    job(tmp_path, corpus(), vault=vault, embed=embed).run()
    assert seen == []

    def down(texts):
        raise OSError("no embedder here")
    st = job(tmp_path / "exp", corpus(), vault=vault, embed=down).run()
    assert st["units"] == 0 and "embedder: OSError" in st["notes"]


def test_a_part_he_deleted_takes_no_facts_and_his_own_labels_stay(tmp_path):
    facts = corpus()
    job(tmp_path, facts).run()
    circles = tmp_path / "circles"
    ids = gateway_adds(circles)
    d = json.loads((circles / "defs" / "defs.json").read_text())
    for c in d["contours"]:
        c["deleted"] = c["id"] == ids["Company budgets"]
    (circles / "defs" / "defs.json").write_text(json.dumps(d))
    con = sqlite3.connect(str(tmp_path / "state" / "work.db"))
    con.execute("UPDATE label SET by = 'model', contours = '[[\"ct_hisownlabel\", 0.9]]' WHERE key = 't001'")
    con.commit()
    con.close()
    job(tmp_path, facts).run()
    got = by_part(circles)
    assert ids["Company budgets"] not in got and not any(k.startswith("b") for ks in got.values() for k in ks)
    assert got["ct_hisownlabel"] == {"t001"} and "t001" not in got[ids["Tennis"]]
    # and the next run does not bring it back under a new id and a new name
    m = FakeModel()
    job(tmp_path, facts, m).run()
    assert "name" not in m.kinds() and {p["id"] for p in parts_json(circles)} == set(ids.values())
    assert not any(k.startswith("b") for ks in by_part(circles).values() for k in ks)


def test_the_count_reads_and_clusters_only(tmp_path):
    g = FakeGraph(corpus())
    out = P.Job(g, None, sources(), circles=tmp_path / "c", state=tmp_path / "s").count()
    assert out["parts"] == 2 and out["sizes"] == [30, 30] and out["noise"] == 4
    assert not (tmp_path / "c").exists() and not (tmp_path / "s").exists()


def test_level2_merges_split_topics_and_keeps_unlike_ones_apart():
    rng = np.random.default_rng(3)
    x = P.unit_rows(np.stack([vec(TENNIS, rng, 0.15) for _ in range(3)] + [vec(BUDGETS, rng, 0.15) for _ in range(2)]))
    ov = np.zeros((5, 5), dtype=np.float32)
    groups = P.level2(x * 10, np.full(5, 10.0), ov, 50, max_share=1.0)
    assert sorted(sorted(g) for g in groups) == [[0, 1, 2], [3, 4]]
    # no merge past the share of the facts a part may hold
    assert len(P.level2(x * 10, np.full(5, 10.0), ov, 50, max_share=0.3)) == 5
    # nor below the least score
    assert len(P.level2(x * 10, np.full(5, 10.0), ov, 50, threshold=1.5, max_share=1.0)) == 5


def test_stable_ids_follow_the_majority_and_a_split_gets_a_new_id():
    member = np.asarray([0, 0, 0, 1, 1, 1, 2])
    keys = ["a", "b", "c", "d", "e", "f", "g"]
    old = {"a": "ct_old1", "b": "ct_old1", "c": "ct_old2", "d": "ct_old1", "e": "ct_old3", "f": "ct_old3"}
    made = iter(["ct_new1", "ct_new2"])
    assert P.stable_ids(member, keys, old, 3, make=lambda: next(made)) == ["ct_old1", "ct_old3", "ct_new1"]
    # both halves of a split had the same id: the larger keeps it
    old = {k: "ct_old1" for k in keys}
    made = iter(["ct_new1", "ct_new2"])
    assert P.stable_ids(member, keys, old, 3, make=lambda: next(made)) == ["ct_old1", "ct_new1", "ct_new2"]


# ── the subscription first, then DESK_LLM_API_KEY (the owner, 2026-12-22: "as usual subscription or if it's blocked:
# key") ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def answer(user, schema):
    """What FakeModel answers, as a Messages response."""
    got, _ = FakeModel().call("", user, P.NAME_SCHEMA if schema == P.NAME_SCHEMA else schema)   # it came as JSON
    return {"content": [{"type": "text", "text": json.dumps(got)}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 1000, "output_tokens": 100}}


class Subscription:
    """subscription_llm's shape for contour_label.Model: messages_sync(body, env), and its subscription_cap module,
    whose CapPaused is what a held cap raises before anything is sent. `held`: the cap holds for every call;
    `sorting`: the cap lets the naming calls through and answers the sorting ones with a 429."""

    class subscription_cap:
        class CapPaused(Exception):
            def __init__(self, reason, until=None):
                super().__init__(f"{reason}; resumes later")
                self.reason, self.until = reason, until

    def __init__(self, held=False, sorting=True):
        self.held, self.sorting, self.sent = held, sorting, []

    def messages_sync(self, body, env):
        if self.held:
            raise self.subscription_cap.CapPaused("the subscription answered 429", 1798048800.0)
        user = body["messages"][0]["content"]
        if not self.sorting and "detail_tier" in json.dumps(body["output_config"]):
            raise urllib.error.HTTPError("https://api.anthropic.com/v1/messages", 429, "Too Many Requests",
                                         {"retry-after": "3600"}, None)
        self.sent.append(body)
        return answer(user, body["output_config"]["format"]["schema"])


class Key:
    """api.anthropic.com on DESK_LLM_API_KEY, as contour_label.Model posts to it (its opener)."""

    def __init__(self):
        self.sent = []

    def __call__(self, req, timeout=None):
        assert req.full_url == "https://api.anthropic.com/v1/messages" and req.get_header("X-api-key") == "sk-invented"
        body = json.loads(req.data)
        self.sent.append(body)
        return io.BytesIO(json.dumps(answer(body["messages"][0]["content"],
                                            body["output_config"]["format"]["schema"])).encode())


def accounts(sub, fallback, key=None, logged=None):
    m = L.Model("claude-subscription", "claude-haiku-5-5", subscription=sub, env={})
    k = L.Model("anthropic", "claude-haiku-5-5", key="sk-invented", usage=m.usage, opener=key) if key else None
    return P.Accounts(m, k, fallback, log=(logged.append if logged is not None else lambda _m: None))


def test_a_held_subscription_with_the_fallback_off_asks_no_key_names_nothing_and_says_why(tmp_path):
    sub, key = Subscription(held=True), Key()
    st = job(tmp_path, corpus(), accounts(sub, False, key)).run()
    assert key.sent == [] and sub.sent == []
    assert parts_json(tmp_path / "circles") == []
    assert ("naming waits: the subscription's cap holds (the subscription answered 429); CONTOUR_PARTS_KEY_FALLBACK "
            "is off") in st["notes"]
    assert st["answered"] == {} and st["key_usd"] == 0
    # on with no key in the container: the same, said so
    st = job(tmp_path / "nokey", corpus(), accounts(sub, True)).run()
    assert parts_json(tmp_path / "nokey" / "circles") == []
    assert any("CONTOUR_PARTS_KEY_FALLBACK is on but DESK_LLM_API_KEY is not set" in n for n in st["notes"])


def test_a_held_subscription_with_the_fallback_on_is_answered_on_the_key_and_the_parts_are_named(tmp_path):
    sub, key, logged = Subscription(held=True), Key(), []
    st = job(tmp_path, corpus(), accounts(sub, True, key, logged)).run()
    assert sorted(p["name"] for p in parts_json(tmp_path / "circles")) == ["Company budgets", "Tennis"]
    assert all(r.tier == 1 for r in rows(tmp_path / "circles").values())
    assert len(key.sent) == 3 and {b["model"] for b in key.sent} == {"claude-haiku-5-5"}     # the same small model
    assert st["answered"] == {"DESK_LLM_API_KEY": 3} and st["key_usd"] > 0
    assert logged == ["parts: claude-haiku-5-5 answered on DESK_LLM_API_KEY (the subscription's cap holds (the "
                      "subscription answered 429))"]
    assert not any("sk-invented" in line for line in logged)


def test_the_subscription_answers_first_and_the_key_only_what_it_refuses(tmp_path):
    sub, key, logged = Subscription(), Key(), []
    st = job(tmp_path, corpus(), accounts(sub, True, key, logged)).run()
    assert key.sent == [] and len(sub.sent) == 3 and st["answered"] == {"the owner's Claude subscription": 3}
    assert logged == ["parts: claude-haiku-5-5 answered on the owner's Claude subscription"]
    # names on the subscription, the sorting refused with a 429: the sorting goes to the key
    sub, key = Subscription(sorting=False), Key()
    st = job(tmp_path / "b", corpus(), accounts(sub, True, key)).run()
    assert len(sub.sent) == 2 and len(key.sent) == 1
    assert st["answered"] == {"DESK_LLM_API_KEY": 1, "the owner's Claude subscription": 2}
    # any other failure is the answer, never a switch to the key
    m = accounts(Subscription(), True, key)
    m.sub.subscription.messages_sync = lambda body, env: (_ for _ in ()).throw(OSError("no route"))
    with pytest.raises(OSError):
        m.call("s", "u", P.NAME_SCHEMA)
    assert len(key.sent) == 1


def test_the_key_stops_at_the_runs_dollars(tmp_path):
    sub, key = Subscription(held=True), Key()
    st = job(tmp_path, corpus(), accounts(sub, True, key), run_usd=0.0001).run()     # a call is $0.00015 here
    assert len(key.sent) == 1 and len(parts_json(tmp_path / "circles")) == 1
    assert any("the run's or the day's dollars for DESK_LLM_API_KEY are spent" in n for n in st["notes"])


def test_the_key_is_read_only_with_the_setting_on():
    def sub_model(kind, ai_too=False):
        assert ai_too
        return L.Model("claude-subscription", "claude-haiku-5-5", subscription=Subscription(), env={})
    off = P.model_from_settings({"CONTOUR_PARTS_KEY_FALLBACK": "0", "DESK_LLM_API_KEY": "sk-invented"}, sub_model)
    assert isinstance(off, P.Accounts) and off.key is None and not off.fallback
    on = P.model_from_settings({"CONTOUR_PARTS_KEY_FALLBACK": "1", "DESK_LLM_API_KEY": "sk-invented"}, sub_model)
    assert on.fallback and on.key.provider == "anthropic" and on.key.key == "sk-invented"
    assert on.key.model == on.model == "claude-haiku-5-5" and on.key.usage is on.usage    # one budget for both
    # not on the subscription: the provider as it is, no key of the desk's
    other = P.model_from_settings({"CONTOUR_PARTS_KEY_FALLBACK": "1", "DESK_LLM_API_KEY": "sk-invented"},
                                  lambda kind, ai_too=False: L.Model("openai", "gpt-5.4-nano", key="k"))
    assert other.provider == "openai" and other.key == "k"


def test_names_made_and_the_sorting_refused_still_lists_the_parts_and_asks_nothing(tmp_path):
    """The owner confirms and ticks parts as soon as they have names; their facts stay unasked (no tier: desk-export
    signs nothing of them) until the sorting runs."""
    sub = Subscription(sorting=False)
    st = job(tmp_path, corpus(), accounts(sub, False)).run()
    assert {p["name"]: p["kind"] for p in parts_json(tmp_path / "circles")} == {"Tennis": "interests",
                                                                               "Company budgets": "work"}
    assert all(r.tier is None and r.never is None for r in rows(tmp_path / "circles").values())
    assert st["asked"] == 0 and any(n.startswith("sorting waits: the subscription answered 429") for n in st["notes"])
    # and the next run, the subscription free again, sorts them under the same ids, naming nothing again
    ids = {p["name"]: p["id"] for p in parts_json(tmp_path / "circles")}
    sub.sorting = True
    sub.sent.clear()
    st = job(tmp_path, corpus(), accounts(sub, False)).run()
    assert {p["name"]: p["id"] for p in parts_json(tmp_path / "circles")} == ids
    assert st["asked"] == 60 and all("detail_tier" in json.dumps(b["output_config"]) for b in sub.sent)


def test_the_provider_is_the_subscription_when_only_ai_provider_names_it():
    assert L.graph_provider("", "claude-subscription", ai_too=True) == "claude-subscription"
    assert L.graph_provider("", "claude-subscription") == "openai"                  # the labeller, as before
    assert L.graph_provider("openai", "claude-subscription", ai_too=True) == "openai"   # GRAPH_LLM_PROVIDER first
    assert L.graph_provider("", "", ai_too=True) == "openai"
