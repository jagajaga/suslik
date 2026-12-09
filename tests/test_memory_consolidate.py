# SPDX-License-Identifier: AGPL-3.0-only
"""Memory consolidation (graph-tools/memory_evidence.py, scripts/memory_consolidate.py, memory-consolidate.sh): the
owner's timeline and people's profiles, every line with its sources, resumable and inside the cap. Invented data only.

Each rule is a guard (GUARDS) that takes the two modules; the mutants at the end break one rule in a copy of the code
and the guard that holds it must then fail."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "graph-tools"))

import ask  # noqa: E402
import memory_consolidate as C  # noqa: E402
import memory_evidence as E  # noqa: E402
import rawindex as R  # noqa: E402

CHAT = """# Ada Sample

**2016-03-04 10:00 · Ada Sample**
How did the move to Brenwal go?

**2016-03-04 10:05 · Me**
We moved to Brenwal in February, the flat is by the river.

**2016-06-01 09:00 · Ada Sample**
Is the tennis club near the harbour still open on Sundays?

**2017-07-01 09:00 · Ada Sample**
Did you get the sailing licence from the harbour office?
"""
DIARY = "---\ndate: 2016-06-10\n---\nGot the tennis club membership near the harbour, Sundays at nine.\n"
SUMMARY = "---\nderived: true\n---\n## 2016\n- **2016-02** Moved to Brenwal. ([[Telegram/Ada Sample/2016|2016-03-04]])\n"


@pytest.fixture()
def raw(tmp_path):
    v = tmp_path / "vault"
    (v / "Telegram" / "Ada Sample").mkdir(parents=True)
    (v / "Telegram" / "Ada Sample" / "2016.md").write_text(CHAT, encoding="utf-8")
    (v / "Diary").mkdir()
    (v / "Diary" / "2016-06-10.md").write_text(DIARY, encoding="utf-8")
    (v / "Memory Summaries").mkdir()
    (v / "Memory Summaries" / "Timeline.md").write_text(SUMMARY, encoding="utf-8")
    ix = R.RawIndex(v, tmp_path / "state" / "raw.sqlite")
    assert ix.update()["done"]
    return ix


def fact(text, day, uuid, eps=("e1",), a="Alex Example", b="Brenwal", **kw):
    return {"uuid": uuid, "fact": text, "valid": f"{day}T00:00:00Z" if day else None, "invalid": None,
            "created": "2018-01-01T00:00:00Z", "episodes": list(eps), "a": a, "b": b, "a_cid": "owner", **kw}


EPISODES = {"e1": {"name": "Telegram · Ada Sample · 2016-03-04", "day": "2016-03-04", "source": "telegram chat"},
            "e2": {"name": "Diary 2016-06-10", "day": "2016-06-10", "source": "diary"},
            "e3": {"name": "Telegram · Ada Sample · 2017-07-01", "day": "2017-07-01", "source": "telegram chat"}}


def unit_2016():
    return {"unit": "owner/2016", "subject": "owner", "year": 2016, "title": "Alex Example", "facts_hash": "h1",
            "facts": [{"id": "f1", "uuid": "u1", "text": "Alex moved to Brenwal", "day": "2016-02-01", "until": "",
                       "episodes": [{"name": "Telegram · Ada Sample · 2016-03-04", "day": "2016-03-04", "source": ""}]},
                      {"id": "f2", "uuid": "u2", "text": "Alex joined a tennis club", "day": "2016-06-10", "until": "",
                       "episodes": [{"name": "Diary 2016-06-10", "day": "2016-06-10", "source": ""}]}],
            "passages": [{"id": "p1", "path": "Telegram/Ada Sample/2016.md", "day": "2016-03-04", "text": "…",
                          "facts": ["f1"]},
                         {"id": "p2", "path": "Diary/2016-06-10.md", "day": "2016-06-10", "text": "…", "facts": []}]}


def answer(*statements):
    return json.dumps({"statements": [dict(zip(("date", "text", "sources"), s)) for s in statements]})


# ── guards ───────────────────────────────────────────────────────────────────────────────────────
def g_sources_required(C, E, tmp):
    kept, dropped = C.check(answer(("2016-02", "Moved to Brenwal.", ["p1"]),
                                   ("2016-05", "No source at all.", []),
                                   ("2016-05", "A source that was not in the evidence.", ["p9"]),
                                   ("2016-05", "Not an evidence id.", ["Telegram/Ada Sample/2016.md"])), unit_2016())
    assert [s["text"] for s in kept] == ["Moved to Brenwal."] and dropped == 3


def g_dates_in_year(C, E, tmp):
    kept, dropped = C.check(answer(("2015-12", "Before the year.", ["p1"]), ("2016", "In the year.", ["p2"]),
                                   ("June 2016", "Not a date.", ["p2"])), unit_2016())
    assert [s["date"] for s in kept] == ["2016"] and dropped == 2


def g_fact_cites_its_record(C, E, tmp):
    kept, _ = C.check(answer(("2016-02", "Moved to Brenwal.", ["f1"])), unit_2016())
    assert kept[0]["records"] == [{"path": "Telegram/Ada Sample/2016.md", "day": "2016-03-04"}]
    assert kept[0]["facts"][0]["fact"] == "u1"


def g_every_line_links(C, E, tmp):
    kept, _ = C.check(answer(("2016-02", "Moved to Brenwal.", ["f1", "p2"]),
                             ("2016-06", "Joined a tennis club.", ["f2"])), unit_2016())
    text = C.render("owner", "Alex Example", {"owner/2016": {"statements": kept}}, "2026-12-05")
    lines = [ln for ln in text.splitlines() if ln.startswith("- ")]
    assert len(lines) == 2
    assert "[[Telegram/Ada Sample/2016|2016-03-04]]" in lines[0] and "[[Diary/2016-06-10|2016-06-10]]" in lines[0]
    assert "memory: Diary 2016-06-10, 2016-06-10" in lines[1]       # a fact with no record found names its episode


def g_notes_derived(C, E, tmp):
    text = C.render("owner", "Alex Example", {"owner/2016": {"statements": [
        {"date": "2016", "text": "x", "records": [{"path": "a.md", "day": ""}], "facts": []}]}}, "2026-12-05")
    front = text.split("---")[1]
    assert "derived: true" in front and "subject: owner" in front


def g_only_changed_units(C, E, tmp):
    years = E.by_year([fact("Alex moved to Brenwal", "2016-02-01", "u1")], EPISODES)
    subjects = [{"subject": "owner", "years": years}]
    manifest, todo = E.plan(subjects, {}, 5)
    assert [u["unit"] for u in todo] == ["owner/2016"]
    known = {u["unit"]: u["facts_hash"] for u in manifest}
    assert E.plan(subjects, known, 5)[1] == []
    assert [u["unit"] for u in E.plan(subjects, known, 5, refresh=["owner/2016"])[1]] == ["owner/2016"]
    more = E.by_year([fact("Alex moved to Brenwal", "2016-02-01", "u1"),
                      fact("Alex signed the flat lease", "2016-02-10", "u9")], EPISODES)
    assert [u["unit"] for u in E.plan([{"subject": "owner", "years": more}], known, 5)[1]] == ["owner/2016"]


def g_cap_stops_and_keeps(C, E, tmp):
    st = {"version": C.STATE_VERSION, "units": {}, "titles": {}}
    saved, asked = [], []
    units = [dict(unit_2016(), unit=f"owner/{y}", year=y) for y in (2016, 2015, 2014)]

    def ask_(u):
        asked.append(u["unit"])
        if len(asked) == 2:
            raise C.Paused("share used up")
        return answer((f"{u['year']}", "Something.", ["p1"]))
    done, stop = C.write_units(st, units, ask_, lambda: saved.append(json.dumps(st)), 1.0, log=lambda *_: None)
    assert done == 1 and asked == ["owner/2016", "owner/2015"] and "subscription cap" in (stop or "")
    assert saved and "owner/2016" in json.loads(saved[-1])["units"]
    assert "owner/2015" not in st["units"]                         # asked again next run


def g_cut_answer_is_asked_again(C, E, tmp):
    """An answer cut off by the output limit (or not JSON) is not saved as a unit with nothing to say."""
    st = {"version": C.STATE_VERSION, "units": {}, "titles": {}}
    units = [dict(unit_2016(), unit=f"owner/{y}", year=y) for y in (2016, 2015)]
    full = answer(("2016", "Something.", ["p1"]))
    cut = {"owner/2016": full[:len(full) // 2], "owner/2015": answer(("2015", "Something.", ["p1"]))}
    logs = []
    done, stop = C.write_units(st, units, lambda u: cut[u["unit"]], lambda: None, 1.0, log=logs.append)
    assert done == 1 and stop is None and list(st["units"]) == ["owner/2015"]
    assert any("owner/2016" in m and "Unreadable" in m for m in logs)
    assert C.MAX_TOKENS >= C.MAX_STATEMENTS * C.MAX_TEXT // 2     # the limit has room for a full answer


def g_fact_passage_is_its_day(C, E, tmp):
    raw = tmp["raw"]
    facts = [{"id": "f1", "text": "tennis club harbour Sundays", "day": "2016-06-10", "episode_days": ["2016-06-10"]},
             {"id": "f2", "text": "tennis club harbour Sundays", "day": "2016-04-02", "episode_days": ["2016-04-02"]}]
    ps = E.passages_for(raw, 2016, facts, [], ("Memory Summaries/",), R)
    tied = {fid: p["day"] for p in ps for fid in p["facts"]}
    assert tied == {"f1": "2016-06-10"}                              # no record of 2016-04-02: f2 has none


def g_summaries_not_evidence(C, E, tmp):
    ps = E.passages_for(tmp["raw"], 2016, [], ["Brenwal"], ("Memory Summaries/",), R)
    assert ps and not any(p["path"].startswith("Memory Summaries/") for p in ps)


def g_passages_in_year(C, E, tmp):
    ps = E.passages_for(tmp["raw"], 2017, [], ["Ada Sample", "sailing licence harbour office"], ("Memory Summaries/",), R)
    assert ps and {p["day"][:4] for p in ps} == {"2017"}


def g_owner_first_newest_first(C, E, tmp):
    subjects = [{"subject": "person:p2", "years": E.by_year([fact("a", "2016-01-01", "x1")], {})},
                {"subject": "owner", "years": E.by_year([fact("b", "2014-01-01", "x2"),
                                                         fact("c", "2016-01-01", "x3")], {})},
                {"subject": "person:p1", "years": E.by_year([fact("d", "2015-01-01", "x4")], {})}]
    _, todo = E.plan(subjects, {}, 10, rank={"person:p1": 0, "person:p2": 1})
    assert [u["unit"] for u in todo] == ["owner/2016", "owner/2014", "person:p1/2015", "person:p2/2016"]


def g_pass_is_bounded(C, E, tmp):
    subjects = [{"subject": "owner", "years": E.by_year([fact("x", f"{y}-01-01", f"u{y}") for y in range(2004, 2014)], {})}]
    manifest, todo = E.plan(subjects, {}, 3)
    assert len(manifest) == 10 and len(todo) == 3


def g_state_private(C, E, tmp):
    p = tmp["path"] / "memory-consolidate" / "state.json"
    C.save_state(p, {"version": C.STATE_VERSION, "units": {"owner/2016": {"statements": []}}, "titles": {}})
    assert stat.S_IMODE(p.stat().st_mode) == 0o600 and stat.S_IMODE(p.parent.stat().st_mode) == 0o700
    assert C.load_state(p)["units"] == {"owner/2016": {"statements": []}}


GUARDS = {
    "a statement needs a source from its own evidence": g_sources_required,
    "a statement is dated within its year": g_dates_in_year,
    "a cited fact links to the record it came from": g_fact_cites_its_record,
    "every line of a note links its sources": g_every_line_links,
    "the notes say they are derived": g_notes_derived,
    "a unit is asked again only when its facts change": g_only_changed_units,
    "the cap stops the run and keeps what was written": g_cap_stops_and_keeps,
    "a cut-off answer is asked again": g_cut_answer_is_asked_again,
    "a fact's record is the one of its own day": g_fact_passage_is_its_day,
    "the summaries are never evidence": g_summaries_not_evidence,
    "passages come from the unit's year": g_passages_in_year,
    "the owner first, newest year first": g_owner_first_newest_first,
    "a pass is bounded": g_pass_is_bounded,
    "the state is private": g_state_private,
}


@pytest.fixture()
def tmp(raw, tmp_path):
    return {"raw": raw, "path": tmp_path}


@pytest.mark.parametrize("name", sorted(GUARDS))
def test_guard(name, tmp):
    GUARDS[name](C, E, tmp)


# ── more behaviour ───────────────────────────────────────────────────────────────────────────────
def test_facts_are_dated_by_validity_then_episode_and_merged_across_chats():
    years = E.by_year([fact("Alex moved to Brenwal", "2016-02-01", "u1", eps=["e1"]),
                       fact("Alex  moved to Brenwal", "2016-02-01", "u7", eps=["e2"]),     # another chat says it too
                       fact("Alex got the sailing licence", None, "u3", eps=["e3"]),
                       fact("No date anywhere", None, "u4", eps=["missing"], created=None)], EPISODES)
    assert sorted(years) == [2016, 2017]
    assert [f["episodes"] for f in years[2016]] == [["e1", "e2"]]
    assert years[2017][0]["day"] == "2017-07-01"


def test_the_most_attested_facts_are_kept_when_a_year_has_too_many(monkeypatch):
    facts = [dict(fact(f"fact {i}", f"2016-01-{i % 28 + 1:02d}", f"u{i}"), day=f"2016-01-{i % 28 + 1:02d}",
                  episodes=["e"] * (3 if i == 7 else 1)) for i in range(200)]
    chosen = E.pick(facts, 10)
    assert len(chosen) == 10 and any(f["fact"] == "fact 7" for f in chosen)
    assert [f["day"] for f in chosen] == sorted(f["day"] for f in chosen)


def test_the_hash_changes_when_a_fact_ends():
    a = E.by_year([fact("Alex lives in Brenwal", "2016-02-01", "u1")], EPISODES)[2016]
    b = [dict(a[0], invalid="2018-05-01T00:00:00Z")]
    assert E.facts_hash(a) != E.facts_hash(b) and E.facts_hash(a) == E.facts_hash([dict(a[0])])


def test_owner_names_are_what_his_year_is_about_not_himself():
    key = lambda s: " ".join(s.casefold().split())       # noqa: E731
    facts = [fact("x", "2016-01-01", "u1", b="Brenwal"), fact("y", "2016-02-01", "u2", b="Brenwal"),
             fact("z", "2016-03-01", "u3", a="Ada Sample", b="Alex Example", a_cid="person:p1", b_cid="owner")]
    assert E.owner_names(facts, {"alex example"}, key) == ["Brenwal", "Ada Sample"]


class FakeSession:
    def __init__(self, data):
        self.data_ = data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, q, **kw):
        if "STARTS WITH 'person:'" in q:
            rows = [{"cid": "person:p1", "n": 4}][:kw["k"]]
        elif "a.canonical_id = $c" in q:
            rows = self.data_["facts"].get(kw["c"], [])[kw["s"]:kw["s"] + kw["k"]]
        elif "ep.uuid IN $u" in q:
            rows = [{"uuid": u, "name": EPISODES[u]["name"], "valid": EPISODES[u]["day"] + "T12:00:00Z",
                     "source": EPISODES[u]["source"]} for u in kw["u"] if u in EPISODES]
        else:
            raise AssertionError(q)
        return SimpleNamespace(data=lambda: rows)


def test_the_evidence_step_speaks_its_protocol(raw):
    data = {"facts": {"owner": [fact("Alex moved to Brenwal", "2016-02-01", "u1", eps=["e1"]),
                                fact("Alex got the sailing licence", "2017-07-01", "u3", eps=["e3"])],
                      "person:p1": [fact("Ada Sample plays tennis near the harbour", "2016-06-01", "u5",
                                         a="Ada Sample", b="tennis club", a_cid="person:p1", eps=["e2"])]}}
    driver = SimpleNamespace(session=lambda: FakeSession(data))
    owner = SimpleNamespace(keys={"alex example"}, name="Alex Example")
    pl = SimpleNamespace(owner=lambda: owner, person=lambda pid: SimpleNamespace(name="Ada Sample", aliases=["Ада"]),
                         N=SimpleNamespace(key=lambda s: " ".join(s.casefold().split())))

    class Out(list):
        def write(self, s):
            self.append(s)

        def flush(self):
            pass
    out = Out()
    s = E.run(driver, raw, pl, {"known": {}, "want": 2}, people=5, env={"OWNER_NAME": "Alex Example"}, raw_mod=R,
              out=out)
    rows = [json.loads(x) for x in out]
    manifest, units = [r for r in rows if "facts" not in r], [r for r in rows if "facts" in r]
    assert {r["unit"] for r in manifest} == {"owner/2016", "owner/2017", "person:p1/2016"} and s["built"] == 2
    assert [u["unit"] for u in units] == ["owner/2017", "owner/2016"]
    u22 = units[1]
    assert u22["title"] == "Alex Example" and u22["facts"][0]["episodes"][0]["day"] == "2016-03-04"
    assert any(p["path"] == "Telegram/Ada Sample/2016.md" and p["facts"] == ["f1"] for p in u22["passages"])
    known = {r["unit"]: r["facts_hash"] for r in manifest}
    out.clear()
    E.run(driver, raw, pl, {"known": known, "want": 2}, people=5, env={}, raw_mod=R, out=out)
    assert not [x for x in out if '"facts"' in x]                    # nothing changed: nothing to build


def test_a_run_resumes_and_rewrites_the_notes_only_when_they_change(tmp_path):
    vault = tmp_path / "vault"
    st = C.load_state(tmp_path / "none.json")
    u = unit_2016()
    done, stop = C.write_units(st, [u], lambda _u: answer(("2016-02", "Moved to Brenwal.", ["p1"])), lambda: None,
                               5.0, log=lambda *_: None)
    assert done == 1 and stop is None
    manifest = [{"unit": "owner/2016", "subject": "owner", "year": 2016, "facts_hash": "h1"}]
    sp = tmp_path / "state" / "state.json"
    assert C.render_all(st, vault, "2026-12-05", manifest, state=sp) == 1
    note = vault / "Memory Summaries" / "Timeline.md"
    assert "Moved to Brenwal." in note.read_text()
    assert C.render_all(st, vault, "2026-12-05", manifest, state=sp) == 0     # unchanged: not rewritten
    note.write_text(note.read_text() + "\nmy own line\n")
    st["units"]["owner/2016"]["statements"].append({"date": "2016-06", "text": "Joined a club.", "records": [
        {"path": "Diary/2016-06-10.md", "day": "2016-06-10"}], "facts": []})
    assert C.render_all(st, vault, "2026-12-05", manifest, state=sp) == 0     # he edited it: left as he made it
    assert note.read_text().endswith("my own line\n")
    req = C.request(st, 8, 90, now=5.0 + 10 * 86400)
    assert req["known"] == {"owner/2016": "h1"} and req["refresh"] == []
    assert C.request(st, 8, 90, now=5.0 + 91 * 86400)["refresh"] == ["owner/2016"]


def test_a_year_that_is_gone_goes_but_a_person_out_of_the_top_keeps_the_profile(tmp_path):
    st = {"version": 1, "titles": {"person:p1": "Ada Sample"}, "units": {
        "owner/2015": {"statements": [{"date": "2015", "text": "a", "records": [{"path": "x.md", "day": ""}]}]},
        "owner/2016": {"statements": [{"date": "2016", "text": "b", "records": [{"path": "x.md", "day": ""}]}]},
        "person:p1/2016": {"statements": [{"date": "2016", "text": "c", "records": [{"path": "x.md", "day": ""}]}]}}}
    C.render_all(st, tmp_path, "2026-12-05", [{"unit": "owner/2016", "subject": "owner", "year": 2016}],
                 state=tmp_path / "s" / "state.json")
    assert sorted(st["units"]) == ["owner/2016", "person:p1/2016"]
    assert (tmp_path / "Memory Summaries" / "People" / "Ada Sample.md").exists()


def test_a_person_note_name_is_safe():
    assert C.note_path("person:p1", "Ada/Sample: [x]") == "Memory Summaries/People/Ada Sample   x.md"


def test_the_prompt_carries_every_evidence_id_and_the_language():
    system, user = C.prompt(unit_2016(), "ru")
    assert "Write in ru" in system and "2016" in system
    for i in ("[f1]", "[f2]", "[p1]", "[p2]"):
        assert i in user


def test_the_subscription_goes_through_the_feeders_cap(monkeypatch, tmp_path):
    calls = []

    class CapPaused(Exception):
        pass
    sl = SimpleNamespace(text_of=lambda a: a["content"][0]["text"], host_env=lambda root, openclaw_dir=None: {"R": root},
                         messages_sync=lambda body, env: calls.append(body) or {"content": [{"text": "{}"}]})
    monkeypatch.setitem(sys.modules, "subscription_llm", sl)
    monkeypatch.setitem(sys.modules, "subscription_cap", SimpleNamespace(CapPaused=CapPaused))
    cfg = {"provider": C.SUBSCRIPTION, "model": "m", "root": str(ROOT)}
    assert C.complete(cfg, "sys", "user") == "{}" and calls[0]["system"] == "sys"

    def paused(body, env):
        raise CapPaused("feeders' share 0.30 reached; resumes Tue")
    sl.messages_sync = paused
    with pytest.raises(C.Paused):
        C.complete(cfg, "sys", "user")


def test_llm_config_follows_the_graph_settings(monkeypatch):
    env = {"GRAPH_LLM_PROVIDER": "claude-subscription", "GRAPH_LLM_MODEL": "m1"}
    assert C.llm_config(env)["provider"] == C.SUBSCRIPTION and C.llm_config(env)["model"] == "m1"
    env = {"GRAPH_LLM_PROVIDER": "openai", "GRAPH_LLM_MODEL": "m2", "GRAPH_LLM_BASE_URL": "https://llm.example/v1",
           "DEEPSEEK_API_KEY": "k", "MEMORY_CONSOLIDATE_MODEL": "m3"}
    cfg = C.llm_config(env)
    assert cfg["url"] == "https://llm.example/v1/chat/completions" and cfg["model"] == "m3" and cfg["key"] == "k"


def test_ask_shows_a_summary_as_a_summary(raw, monkeypatch):
    a = ask.Asker(raw.vault, engine=None, lexicon=None, raw=raw)
    lines = a.passages("Brenwal", ["Brenwal moved"], [], set(), set())
    heads = [ln for ln in lines if ln.startswith("▸ ")]
    assert any("Memory Summaries/" in h and "summary written from his records" in h for h in heads)
    assert any("Telegram/" in h and "summary" not in h for h in heads)


# ── the wrapper ──────────────────────────────────────────────────────────────────────────────────
FAKE_GUARD = '''feeder_cap_paused() { [ -n "${FAKE_PAUSED:-}" ] && FEEDER_CAP_WHY="paused until Tuesday" && return 0; return 1; }
'''
FAKE_COMPOSE = r'''#!/usr/bin/env bash
echo "run $*" >> "$CALLS"
cat > /dev/null
echo '{"unit": "owner/2016", "subject": "owner", "year": 2016, "facts_hash": "h"}'
'''
FAKE_CONSOLIDATE = r'''import os, sys
open(os.environ["CALLS"], "a").write("py " + " ".join(sys.argv[1:]) + "\n")
if sys.argv[1] == "request":
    print('{"known": {}, "want": 8}')
else:
    print("memory-consolidate: 1 of 1 units written")
    print("RESULT 1 unit")
'''


@pytest.fixture
def wrapper(tmp_path):
    repo = tmp_path / "repo"
    for d in ("config", "scripts", "bin"):
        (repo / d).mkdir(parents=True)
    shutil.copy(ROOT / "memory-consolidate.sh", repo)
    (repo / "config" / "instance_settings.sh").write_text("true\n")
    (repo / "scripts" / "feeder-guard.sh").write_text(FAKE_GUARD)
    (repo / "scripts" / "memory_consolidate.py").write_text(FAKE_CONSOLIDATE)
    (repo / "bin" / "docker-compose").write_text(FAKE_COMPOSE)
    (repo / "bin" / "docker-compose").chmod(0o755)
    calls = tmp_path / "calls"

    def go(**env):
        r = subprocess.run(["bash", str(repo / "memory-consolidate.sh")], cwd=repo, capture_output=True, text=True,
                           env={**os.environ, "PATH": f"{repo / 'bin'}:{os.environ['PATH']}", "CALLS": str(calls),
                                "TMPDIR": str(tmp_path), **env}, timeout=60)
        r.calls = calls.read_text().splitlines() if calls.exists() else []
        r.log = (repo / "memory-consolidate.log").read_text() if (repo / "memory-consolidate.log").exists() else ""
        r.left = [p.name for p in tmp_path.iterdir() if p.name.startswith("consolidate-")]
        calls.unlink(missing_ok=True)
        return r
    return go


def test_the_wrapper_gathers_evidence_then_writes_and_leaves_no_evidence_behind(wrapper):
    out = wrapper()
    assert out.returncode == 0 and out.stdout.strip().splitlines()[-1] == "RESULT 1 unit", out.stdout + out.log
    assert out.calls[0] == "py request"
    assert out.calls[1].startswith("run run --rm --no-deps -T") and "graph-tools python memory_evidence.py" in out.calls[1]
    assert out.calls[2].startswith("py write --evidence ")
    assert out.left == []                                        # the private evidence is removed


@pytest.mark.parametrize("env, said", [({"FAKE_PAUSED": "1"}, "paused: paused until Tuesday"),
                                       ({"MEMORY_CONSOLIDATE": "0"}, "off (MEMORY_CONSOLIDATE=0)")])
def test_the_wrapper_does_nothing_when_paused_or_off(wrapper, env, said):
    out = wrapper(**env)
    assert out.returncode == 0 and out.calls == [] and "RESULT" not in out.stdout and said in out.log


def test_the_job_is_the_graphs_daily_run():
    import jobs
    job = jobs.known()["memory-consolidate"]
    assert job.module == "ext:graph" and job.run == [["./memory-consolidate.sh"]] and job.cron == ["20 8 * * *"]


def test_the_image_ships_the_evidence_step():
    assert "memory_evidence.py" in (ROOT / "graph-tools" / "Dockerfile").read_text()


# ── mutants: each breaks one rule in a copy; its guard must fail ───────────────────────────────────
CS, EV = "scripts/memory_consolidate.py", "graph-tools/memory_evidence.py"
MUTANTS = [
    ("a statement needs a source from its own evidence", CS, "not ids or", "False or"),
    ("a statement needs a source from its own evidence", CS, "if any(c is None for c in cites):", "if False:"),
    ("a statement is dated within its year", CS, 'int(m.group(1)) != int(unit["year"]) or', "False or"),
    ("a cited fact links to the record it came from", CS, "records += records_of(c, unit, i)", "pass"),
    ("every line of a note links its sources", CS, " ({'; '.join(refs)})", ""),
    ("the notes say they are derived", CS, '"derived: true", ', ""),
    ("a unit is asked again only when its facts change", EV,
     'if known.get(u["unit"]) != u["facts_hash"] or u["unit"] in refresh:', "if True:"),
    ("a unit is asked again only when its facts change", EV, " or u[\"unit\"] in refresh:", ":"),
    ("the cap stops the run and keeps what was written", CS,
     'return done, f"paused by the subscription cap: {exc}"', "continue"),
    ("the cap stops the run and keeps what was written", CS,
     '        save()\n        done += 1', '        done += 1'),
    ("a cut-off answer is asked again", CS,
     'raise Unreadable(f"no statements in an answer of {len(text)} chars (cut off, or not JSON)")', "return [], 0"),
    ("a fact's record is the one of its own day", EV, 'if h["day"] in days:', "if True:"),
    ("the summaries are never evidence", EV,
     "hits = raw.search([name], limit=4, only_years={year}, skip_prefixes=skip)",
     "hits = raw.search([name], limit=4, only_years={year})"),
    ("passages come from the unit's year", EV,
     "hits = raw.search([name], limit=4, only_years={year}, skip_prefixes=skip)",
     "hits = raw.search([name], limit=4, skip_prefixes=skip)"),
    ("the owner first, newest year first", EV, "return (0 if s == OWNER else 1, rank.get(s, 0), -unit[\"year\"])",
     "return (0 if s == OWNER else 1, rank.get(s, 0), unit[\"year\"])"),
    ("the owner first, newest year first", EV, "0 if s == OWNER else 1", "1 if s == OWNER else 0"),
    ("a pass is bounded", EV, "return manifest, todo[:max(0, int(want))]", "return manifest, todo"),
    ("the state is private", CS, "os.chmod(tmp, 0o600)", "os.chmod(tmp, 0o644)"),
    ("the state is private", CS, "os.chmod(path.parent, 0o700)", "pass"),
]


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("guard, rel, old, new", MUTANTS, ids=[f"{m[0]}: {m[2][:30]}" for m in MUTANTS])
def test_mutant(guard, rel, old, new, tmp, tmp_path):
    assert guard in GUARDS, guard
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert text.count(old) == 1, f"the mutant's text is in {rel} once: {old}"
    copy = tmp_path / "mutant" / Path(rel).name
    copy.parent.mkdir()
    copy.write_text(text.replace(old, new), encoding="utf-8")
    mods = {"C": C, "E": E}
    mods["C" if rel == CS else "E"] = _load(copy, f"mutant_{Path(rel).stem}")
    with pytest.raises(Exception):               # an assertion, or a crash: either way the guard fails
        GUARDS[guard](mods["C"], mods["E"], tmp)
