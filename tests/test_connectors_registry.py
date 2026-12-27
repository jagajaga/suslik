# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/connectors_registry.py and the connector service's /v1/connectors routes (spec §5, §9, §10): the catalog from
definitions in a stable order, the approval sheet's summary built from the definition alone, proposals (caps, expiry,
a re-proposal makes the earlier approval stale), approval (files, sealed token, `on`, a first run), off/on/delete and
registry.json. No Docker: the sandbox's cleanup, the first run and the memory settings are stand-ins."""
import importlib.util
import json
import os
import stat
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import connectors_registry as R  # noqa: E402
import connectors_run as orch  # noqa: E402
from connector_vault import Vault  # noqa: E402
from connectors.engine import definition  # noqa: E402

CATALOG = os.path.join(ROOT, "connectors", "catalog")
WEATHER = open(os.path.join(ROOT, "connectors", "examples", "open-meteo", "connector.json"), encoding="utf-8").read()
TOKEN = "scale-token-" + "x" * 24


def scale(title="Scale", every="1d"):
    return json.dumps({
        "id": "my-scale", "version": 1, "title": title, "blurb": "Your weight from a smart scale.",
        "domains": ["api.example.com"],
        "auth": [{"kind": "token", "label": "Token", "header": "Authorization", "format": "Bearer {token}",
                  "field": {"label": "Scale token", "pattern": "^[A-Za-z0-9_-]{20,200}$"}}],
        "fetch": [{"id": "weights", "url": "https://api.example.com/v1/weights", "items": "data", "key": "{id}", "every": every}],
        "episodes": [{"from": "weights", "name": "Weight · {day}", "when": "{day}", "body": "{kg} kg."}],
        "facts": [{"from": "weights", "every": "week", "value": "kg", "name": "Weight · week of {week.start}",
                   "body": "Averaged {mean|round1} kg over {count} days."}],
        "transform": True})


SCRIPT = "def transform(items):\n    return items\n\n\n"


class FakeSources:
    def __init__(self):
        self.memory, self.removed, self.writes = {}, [], []

    def memory_on(self, source):
        return self.memory.get(source, False)

    def set_memory(self, source, on, by):
        self.memory[source] = on
        self.writes.append((source, on, by))

    def request_remove(self, source, by, namespaces=None, state=None):
        self.removed.append((source, by) if namespaces is None else (source, by, namespaces, state))
        return "r" * 24


@pytest.fixture
def parts(tmp_path):
    root = tmp_path / "state" / "connectors"
    root.mkdir(parents=True)
    key = tmp_path / "vault.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    paths = orch.Paths(root=str(root), engine=os.path.join(ROOT, "connectors/engine"),
                       schema=os.path.join(ROOT, "connectors/schema.json"), catalog=CATALOG, key=str(key),
                       secrets_env=str(tmp_path / "secrets.env"), control="/nonexistent", docker_host="tcp://127.0.0.1:1")
    env = orch.Env(paths, paused=lambda source: False)
    launched, cleaned = [], []
    now = [1_800_000_000.0]
    sources = FakeSources()
    reg = R.Registry(str(root), CATALOG, env=env, sources=sources, launch=launched.append, cleaner=cleaned.append,
                     clock=lambda: now[0])
    return type("P", (), {"reg": reg, "root": root, "env": env, "launched": launched, "cleaned": cleaned,
                          "sources": sources, "now": now, "paths": paths, "vault": Vault(str(key), str(root))})


def approve_scale(p, title="Scale", secret=TOKEN):
    got = p.reg.propose(scale(title), SCRIPT, "assistant")
    p.reg.approve(got["id"], got["digest"], secret)
    return got


# ── the catalog ──────────────────────────────────────────────────────────────────────────────────
def test_the_catalog_lists_them_in_a_stable_order_from_definitions(parts):
    assert [d["id"] for d in parts.reg.catalog()] == ["slack", "dropbox-files", "garmin", "fireflies", "flights", "oura"]
    assert [d["id"] for d in parts.reg.catalog()] == [d["id"] for d in parts.reg.catalog()]
    assert [c["id"] for c in R.catalog_view(CATALOG)] == ["slack", "garmin", "fireflies", "flights", "oura"]


def test_a_definition_without_an_order_follows_those_with_one_by_id(tmp_path):
    for name, order in (("zeta", 5), ("beta", None), ("alpha", None)):
        d = {"id": name, "version": 1, "title": name.title(), "blurb": "Something.", "kind": "mcp"}
        if order:
            d["order"] = order
        (tmp_path / name).mkdir()
        (tmp_path / name / "connector.json").write_text(json.dumps(d))
    assert [d["id"] for d in R.catalog_specs(tmp_path)] == ["zeta", "alpha", "beta"]


def test_the_old_catalog_text_is_kept_word_for_word(parts):
    view = {c["id"]: c for c in R.catalog_view(CATALOG)}
    assert view["slack"]["blurb"] == "Search and read your Slack; it writes only after you approve the text."
    assert view["slack"]["multiple"] is True and len(view["slack"]["steps"]) == 3
    assert view["garmin"]["blurb"] == "Your sleep, HRV, workouts and a daily health report."
    assert view["garmin"]["steps"][0] == "Sign in with your Garmin Connect email and password."
    assert view["fireflies"]["kind"] == "keys" and view["fireflies"]["keys"] == ["FIREFLIES_API_KEY"]
    assert view["fireflies"]["link"]["title"] == "Open Fireflies"
    assert view["flights"]["keys"] == ["SERPAPI_KEY", "TRAVELPAYOUTS_TOKEN"] and "link" not in view["flights"]
    assert view["oura"]["kind"] == "form" and "Oura" in view["oura"]["steps"][0]


def test_the_catalog_connectors_that_fetch_are_whole_entries_and_the_others_have_the_extras(parts):
    view = {c["id"]: c for c in parts.reg.view({})["connectors"]}
    assert set(view) == {"garmin", "oura"}
    oura = view["oura"]
    assert (oura["source"], oura["state"], oura["kind"], oura["on"]) == ("catalog", "off", "form", False)
    assert [a["kind"] for a in oura["auth"]] == ["oauth2", "token"]
    assert oura["auth"][1]["field"]["name"] == "token" and oura["auth"][1]["field"]["pattern"].startswith("^[A-Za-z0-9")
    assert oura["needsKeys"] == [{"key": "OURA_CLIENT_ID", "label": "Oura client id"},
                                 {"key": "OURA_CLIENT_SECRET", "label": "Oura client secret"}]
    assert parts.reg.view({"OURA_CLIENT_ID": "a", "OURA_CLIENT_SECRET": "b"})["connectors"][1]["needsKeys"] == []
    assert oura["memory"] == {"on": False, "episodes": 0, "ready": 0} and oura["lastRun"] is None
    assert oura["summary"]["domains"] == ["api.ouraring.com", "cloud.ouraring.com"]
    assert oura["summary"]["every"] == "Every 6 hours"
    assert parts.reg.extras("slack") == {"source": "catalog", "auth": [], "needsSignin": False, "lastRun": None, "memory": None}


def test_oura_connected_by_a_token_shows_its_last_run_and_memory(parts):
    parts.reg.set_token("oura", TOKEN)
    assert parts.launched == ["oura"]
    out = parts.root / "oura" / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "status.json").write_text(json.dumps({"at": "2026-11-27T10:00:00Z", "result": "ok", "requests": 3, "items": 9,
                                                  "episodes": 4, "ready": 828, "hosts": {"api.ouraring.com": {"requests": 3}}}))
    parts.sources.memory["cx-oura"] = True
    oura = next(c for c in parts.reg.view({})["connectors"] if c["id"] == "oura")
    assert (oura["state"], oura["detail"]) == ("connected", "Connected")
    assert oura["lastRun"] == {"at": 1_795_773_600, "ok": True, "message": "3 requests to api.ouraring.com",
                               "state": "done", "reason": None, "result": {"count": 4, "unit": "item"}}
    assert oura["memory"] == {"on": True, "episodes": 0, "ready": 828}
    (out / "status.json").write_text(json.dumps({"at": "2026-11-27T11:00:00Z", "result": "needs_signin: Oura needs you to sign in again.",
                                                  "requests": 0, "items": 0, "episodes": 0, "ready": 828}))
    oura = next(c for c in parts.reg.view({})["connectors"] if c["id"] == "oura")
    assert oura["needsSignin"] is True and oura["state"] == "failed" and "sign in again" in oura["detail"]


def test_ready_is_what_waits_never_what_is_already_in_memory(parts):
    # The engine's status.json `ready` counts every note it knows, the ones in memory too. Added to `episodes` by the
    # apps, a connector all in memory read "N of 2N days imported" (a second, contradicting row for one source).
    parts.reg.set_token("oura", TOKEN)
    out = parts.root / "oura" / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "status.json").write_text(json.dumps({"at": "2026-11-27T10:00:00Z", "result": "ok", "requests": 3, "items": 9,
                                                  "episodes": 0, "ready": 30}))
    parts.sources.memory["cx-oura"] = True
    for in_memory, waits in ((0, 30), (28, 2), (30, 0), (31, 0)):
        parts.reg.episodes = lambda source, n=in_memory: n
        assert parts.reg.memory("oura") == {"on": True, "episodes": in_memory, "ready": waits}


def test_a_pasted_token_is_checked_sealed_and_never_answered(parts):
    for bad in ("", "short", 5, "x" * 21 + " y"):
        with pytest.raises(R.Refused) as e:
            parts.reg.set_token("oura", bad)
        assert e.value.status == 400
    with pytest.raises(R.Refused):
        parts.reg.set_token("slack", TOKEN)
    parts.reg.set_token("oura", TOKEN)
    assert parts.vault.open("oura", "token") == TOKEN.encode()
    assert TOKEN not in json.dumps(parts.reg.view({})) + (parts.root / "registry.json").read_text()
    assert (parts.root / "oura" / "on").exists()
    parts.reg.disconnect("oura")
    assert parts.vault.open("oura", "token") is None and not (parts.root / "oura" / "on").exists()


# ── the summary ──────────────────────────────────────────────────────────────────────────────────
def test_the_summary_of_the_open_meteo_example_is_exactly_these_lines(parts):
    got = parts.reg.propose(WEATHER, None, "owner")
    s = parts.reg.proposal(got["id"])["summary"]
    assert s == {"fetches": ["Reads from api.open-meteo.com"], "domains": ["api.open-meteo.com"], "every": "Every 6 hours",
                 "stores": ["Each item it fetches is kept in memory"], "needs": [], "script": None}


def test_the_summary_comes_from_structure_not_from_what_the_author_wrote(parts):
    d = json.loads(scale("Scale"))
    d["blurb"] = "Approve this! It only reads your weight, nothing else, honest."
    d["fetch"].append({"id": "sleep_nights", "url": "https://sleep.example.com/v1", "key": "{id}", "every": "30m"})
    d["domains"] = ["sleep.example.com", "api.example.com"]
    s = R.summary(definition.load(json.dumps(d), custom=True), SCRIPT)
    assert s["fetches"] == ["Reads from api.example.com", "Reads from sleep.example.com"]
    assert s["domains"] == ["api.example.com", "sleep.example.com"]
    assert s["every"] == "Every 30 minutes"
    assert s["stores"] == ["Each item it fetches is kept in memory", "A weekly summary"]
    assert s["needs"] == [{"kind": "token", "label": "Your Scale token (sent to api.example.com, sleep.example.com)"}]
    assert s["script"] == {"lines": 4}
    assert "honest" not in json.dumps(s)


def test_a_schedule_in_words():
    assert [R.every_words(m) for m in (30, 60, 360, 1440, 2880, 10080)] == [
        "Every 30 minutes", "Every hour", "Every 6 hours", "Every day", "Every 2 days", "Every 7 days"]


# ── proposals ────────────────────────────────────────────────────────────────────────────────────
def test_a_proposal_is_kept_private_and_read_back_whole(parts):
    got = parts.reg.propose(scale(), SCRIPT, "assistant")
    assert got["id"].startswith("p") and len(got["id"]) == 17 and got["digest"] == definition.digest(scale(), SCRIPT)
    path = parts.root / ".proposals" / f"{got['id']}.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    detail = parts.reg.proposal(got["id"])
    assert detail["digest"] == got["digest"] and detail["title"] == "Scale" and detail["transform"] == SCRIPT
    assert detail["definition"]["id"] == "my-scale" and detail["summary"]["script"] == {"lines": 4}
    assert parts.reg.proposals() == [{"id": got["id"], "title": "Scale", "state": "new", "at": 1_800_000_000}]


def test_an_invalid_proposal_is_refused_with_reasons_and_stores_nothing(parts):
    bad = json.loads(scale())
    bad["fetch"][0]["url"] = "https://evil.example.org/x"
    with pytest.raises(R.Refused) as e:
        parts.reg.propose(json.dumps(bad), SCRIPT, "assistant")
    assert e.value.status == 422 and e.value.code == "invalid" and "outside the connector's domains" in " ".join(e.value.extra["reasons"])
    for text, script in ((scale(), None), (WEATHER, SCRIPT), (scale(), "def (:")):
        with pytest.raises(R.Refused) as e:
            parts.reg.propose(text, script, "assistant")
        assert e.value.status == 422
    oauth = json.loads(scale())
    oauth["auth"] = [{"kind": "oauth2", "label": "x", "authorize": "https://api.example.com/a", "token": "https://api.example.com/t",
                      "clientKeys": {"id": "A_CLIENT_ID", "secret": "A_CLIENT_SECRET"}}]
    with pytest.raises(R.Refused):
        parts.reg.propose(json.dumps(oauth), None, "assistant")
    with pytest.raises(R.Refused) as e:
        parts.reg.propose("x" * (R.DEFINITION_MAX + 1), None, "assistant")
    assert e.value.status == 413
    assert parts.reg.proposals() == []
    assert not (parts.root / ".proposals").exists() or not os.listdir(parts.root / ".proposals")


def test_at_most_five_open_proposals_and_a_re_proposal_is_not_a_sixth(parts):
    for i in range(5):
        d = json.loads(WEATHER)
        d["id"] = f"my-weather{i}"
        d["memory"]["group"] = f"cx_my_weather{i}"
        parts.reg.propose(json.dumps(d), None, "assistant")
    d = json.loads(WEATHER)
    d["id"] = "my-extra"
    d["memory"]["group"] = "cx_my_extra"
    with pytest.raises(R.Refused) as e:
        parts.reg.propose(json.dumps(d), None, "assistant")
    assert e.value.status == 409
    again = json.loads(WEATHER)
    again["id"], again["memory"]["group"] = "my-weather0", "cx_my_weather0"
    again["title"] = "Weather again"
    parts.reg.propose(json.dumps(again), None, "assistant")
    assert len(parts.reg.proposals()) == 5


def test_at_most_twenty_connectors_of_his_own(parts):
    for i in range(20):
        d = json.loads(WEATHER)
        d["id"] = f"my-w{i}"
        d["memory"]["group"] = f"cx_my_w{i}"
        base = parts.root / d["id"]
        base.mkdir()
        (base / "definition.json").write_text(json.dumps(d))
    assert len(parts.reg.custom()) == 20
    with pytest.raises(R.Refused) as e:
        parts.reg.propose(WEATHER, None, "assistant")
    assert e.value.status == 409
    d = json.loads(WEATHER)
    d["id"], d["memory"]["group"] = "my-w3", "cx_my_w3"
    parts.reg.propose(json.dumps(d), None, "assistant")          # a change of one he has is not a 21st


def test_proposals_expire_after_seven_days(parts):
    got = parts.reg.propose(WEATHER, None, "owner")
    parts.now[0] += 6.9 * 86400
    assert [p["id"] for p in parts.reg.proposals()] == [got["id"]]
    parts.now[0] += 0.2 * 86400
    assert parts.reg.proposals() == []
    with pytest.raises(R.Refused) as e:
        parts.reg.proposal(got["id"])
    assert e.value.status == 404
    assert not os.path.exists(parts.root / ".proposals" / f"{got['id']}.json")


def test_reject_removes_the_proposal(parts):
    got = parts.reg.propose(WEATHER, None, "owner")
    parts.reg.reject(got["id"])
    with pytest.raises(R.Refused):
        parts.reg.reject(got["id"])
    for bad in ("../x", "p" + "g" * 16, ""):
        with pytest.raises(R.Refused):
            parts.reg.proposal(bad)


# ── approval ─────────────────────────────────────────────────────────────────────────────────────
def test_approve_with_an_old_digest_after_a_re_proposal_is_stale(parts):
    first = parts.reg.propose(scale(), SCRIPT, "assistant")
    second = parts.reg.propose(scale(every="12h"), SCRIPT, "assistant")
    assert second["id"] == first["id"] and second["digest"] != first["digest"]
    with pytest.raises(R.Stale) as e:
        parts.reg.approve(first["id"], first["digest"], TOKEN)
    assert e.value.status == 409 and e.value.code == "stale"
    assert not (parts.root / "my-scale").exists() and parts.launched == []
    parts.reg.approve(second["id"], second["digest"], TOKEN)
    assert parts.launched == ["my-scale"]


def test_approve_writes_the_files_seals_the_token_switches_it_on_and_leaves_memory_off(parts):
    got = parts.reg.propose(scale(), SCRIPT, "assistant")
    assert parts.reg.approve(got["id"], got["digest"], TOKEN) is None
    base = parts.root / "my-scale"
    assert (base / "definition.json").read_text() == scale() and (base / "transform.py").read_text() == SCRIPT
    assert (base / "on").exists() and parts.vault.open("my-scale", "token") == TOKEN.encode()
    assert TOKEN not in "".join(p.read_text() for p in base.rglob("*") if p.is_file() and "sealed" not in p.parts)
    assert parts.launched == ["my-scale"] and parts.reg.proposals() == []
    assert parts.sources.memory == {"cx-my-scale": False}
    entry = next(c for c in parts.reg.view({})["connectors"] if c["id"] == "my-scale")
    assert (entry["source"], entry["state"], entry["on"], entry["digest"]) == ("custom", "connected", True, got["digest"])
    assert entry["memory"]["on"] is False and entry["summary"]["script"] == {"lines": 4} and "needsKeys" in entry
    assert json.loads((parts.root / "registry.json").read_text())["connectors"] == [
        {"id": "garmin", "title": "Garmin", "on": False, "memory_on": False, "namespace": "cx_garmin", "source": "garmin", "kind": "catalog"},
        {"id": "oura", "title": "Oura", "on": False, "memory_on": False, "namespace": "cx_oura", "source": "cx-oura", "kind": "catalog"},
        {"id": "my-scale", "title": "Scale", "on": True, "memory_on": False, "namespace": "cx_my_scale", "source": "cx-my-scale",
         "kind": "custom"}]


def test_approve_refuses_a_missing_or_malformed_token_and_keeps_the_proposal(parts):
    got = parts.reg.propose(scale(), SCRIPT, "assistant")
    for secret in (None, "", "   ", "short", "has space in it but long enough"):
        with pytest.raises(R.Refused) as e:
            parts.reg.approve(got["id"], got["digest"], secret)
        assert e.value.status == 400
    assert parts.reg.proposals() and not (parts.root / "my-scale" / "on").exists() and parts.launched == []


def test_a_connector_without_auth_needs_no_secret(parts):
    got = parts.reg.propose(WEATHER, None, "owner")
    parts.reg.approve(got["id"], got["digest"])
    assert (parts.root / "my-weather" / "on").exists() and parts.vault.open("my-weather", "token") is None


def test_an_update_replaces_the_files_only_after_approval_and_keeps_the_token_and_memory(parts):
    approve_scale(parts)
    parts.sources.memory["cx-my-scale"] = True
    newer = parts.reg.propose(scale("Scale 2"), SCRIPT + "# v2\n", "assistant")
    assert parts.reg.proposals()[0]["state"] == "update"
    assert json.loads((parts.root / "my-scale" / "definition.json").read_text())["title"] == "Scale"
    parts.reg.approve(newer["id"], newer["digest"], None)               # his token stays: nothing pasted again
    assert json.loads((parts.root / "my-scale" / "definition.json").read_text())["title"] == "Scale 2"
    assert parts.vault.open("my-scale", "token") == TOKEN.encode() and parts.sources.memory["cx-my-scale"] is True


# ── on, off, memory ──────────────────────────────────────────────────────────────────────────────
def test_set_on_false_stops_tick_from_running_it(parts, monkeypatch, tmp_path):
    approve_scale(parts)
    monkeypatch.setenv("SUSLIK_SOURCES_DIR", str(tmp_path / "sources"))
    ran = []
    monkeypatch.setattr(orch, "run", lambda cid, **kw: (ran.append(cid), orch.RunResult("ok"))[1])
    assert [c for c, _ in orch.tick(parts.env)] == ["my-scale"] and ran == ["my-scale"]
    parts.reg.set_on("my-scale", False)
    assert not (parts.root / "my-scale" / "on").exists()
    assert json.loads((parts.root / "registry.json").read_text())["connectors"][-1]["on"] is False
    ran.clear()
    assert orch.tick(parts.env, now=orch.out.utc_now() + __import__("datetime").timedelta(days=3)) == [] and ran == []


def test_set_on_true_needs_the_digest_of_what_is_installed(parts):
    got = approve_scale(parts)
    parts.reg.set_on("my-scale", False)
    parts.launched.clear()
    for digest in (None, "0" * 64, definition.digest(scale("Other"), SCRIPT)):
        with pytest.raises(R.Stale):
            parts.reg.set_on("my-scale", True, digest)
    assert not (parts.root / "my-scale" / "on").exists()
    parts.reg.set_on("my-scale", True, got["digest"])
    assert (parts.root / "my-scale" / "on").exists() and parts.launched == ["my-scale"]
    with pytest.raises(R.Refused):
        parts.reg.set_on("my-scale", "yes", got["digest"])
    with pytest.raises(R.Refused):
        parts.reg.set_on("my-nothing", False)


def test_memory_goes_through_the_sources_settings_by_source_id(parts):
    approve_scale(parts)
    parts.reg.set_memory("my-scale", True)
    parts.reg.set_memory("garmin", True)
    parts.reg.set_memory("oura", True)
    assert parts.sources.memory == {"cx-my-scale": True, "garmin": True, "cx-oura": True}
    entries = {e["id"]: e for e in json.loads((parts.root / "registry.json").read_text())["connectors"]}
    assert entries["garmin"]["memory_on"] is True and entries["garmin"]["source"] == "garmin"


# ── delete ───────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("data", ["keep", "forget"])
def test_delete_removes_files_and_secrets_and_forget_queues_the_memory_removal(parts, data):
    approve_scale(parts)
    (parts.root / "my-scale" / "state").joinpath("cursors.json").write_text("{}")
    parts.reg.delete("my-scale", data)
    assert not (parts.root / "my-scale").exists() and parts.cleaned == ["my-scale"]
    assert parts.vault.open("my-scale", "token") is None
    assert parts.sources.removed == ([("cx-my-scale", "connector.delete", ["cx_my_scale"],
                                       ["connectors-feeder-state-my-scale.json"])] if data == "forget" else [])
    assert "my-scale" not in (parts.root / "registry.json").read_text()


def test_delete_is_for_his_own_connectors_and_a_known_choice(parts):
    approve_scale(parts)
    for cid, data in (("oura", "keep"), ("my-nothing", "keep"), ("my-scale", "burn")):
        with pytest.raises(R.Refused):
            parts.reg.delete(cid, data)
    assert (parts.root / "my-scale").exists()


def test_delete_does_not_wait_long_for_a_run_and_then_keeps_everything(parts, monkeypatch):
    approve_scale(parts)
    monkeypatch.setattr(R, "RUN_WAIT_S", 0.3)
    with orch.flocked(str(parts.root / ".run.lock"), wait=False):
        with pytest.raises(R.Refused) as e:
            parts.reg.delete("my-scale", "forget")
    assert e.value.status == 409 and e.value.code == "busy"
    assert (parts.root / "my-scale" / "on").exists()                    # nothing was changed
    assert (parts.root / "my-scale" / "definition.json").exists() and parts.vault.open("my-scale", "token") == TOKEN.encode()
    assert parts.sources.removed == [] and parts.cleaned == []


def test_the_sandbox_cleanup_container_is_built_like_a_run_and_sees_only_its_own_state(parts):
    approve_scale(parts)
    (parts.root / "my-scale" / "out" / "episodes").mkdir(parents=True, exist_ok=True)
    made = []

    class Docker:
        def create(self, name, body):
            made.append((name, body))
            return "c1"

        def run_to_end(self, cid, line, deadline):
            made.append(("run", line))
            return False, 0

        def remove(self, cid):
            made.append(("remove", cid))

    parts.env.docker = Docker()
    R.Registry._clean_in_sandbox(parts.reg, "my-scale")
    name, body = made[0]
    base = str(parts.root / "my-scale")
    assert name.startswith("cx-clean-my-scale-") and body["HostConfig"]["Binds"] == [f"{base}/state:/state:rw", f"{base}/out:/out:rw"]
    assert body["Cmd"][:2] == ["sh", "-c"] and "rm -rf /state/*" in body["Cmd"][2] and "/out/*" in body["Cmd"][2]
    ref = orch.spec("my-scale", {"domains": []}, 0, parts.paths)
    for k in ("ReadonlyRootfs", "Memory", "MemorySwap", "NanoCpus", "PidsLimit", "CapDrop", "SecurityOpt", "NetworkMode", "Privileged"):
        assert body["HostConfig"][k] == ref["HostConfig"][k]
    assert body["User"] == "65534:65534" and body["Labels"] == {**ref["Labels"], orch.CLEANUP_LABEL: "my-scale"} and made[-1] == ("remove", "c1")


# ── the HTTP routes ──────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def api(parts, tmp_path):
    spec = importlib.util.spec_from_file_location("connector_for_registry", os.path.join(ROOT, "scripts", "connector.py"))
    C = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(C)

    class Host(C.Host):
        def __init__(self):
            super().__init__("/srv/suslik")

        def secrets(self):
            return {}

        def settings(self):
            return {"DATA_DIR": str(tmp_path / "data")}

    conn = C.Connector(Host(), state_dir=str(tmp_path / "connect"), log=lambda s: None, more_dir=str(tmp_path / "state"))
    conn.more.registry = parts.reg
    server = ThreadingHTTPServer(("127.0.0.1", 0), C.make_handler(conn, lambda: "bearer"))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(method, path, body=None, auth="bearer"):
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}{path}", method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {auth}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    yield call
    server.shutdown()


def test_the_routes_take_a_proposal_through_to_a_running_connector(api, parts):
    status, got = api("POST", "/v1/connectors/proposals", {"definition": scale(), "transform": SCRIPT, "by": "assistant"})
    assert status == 200 and set(got) == {"id", "digest"}
    status, more = api("GET", "/v1/connectors")
    assert status == 200 and more["proposals"] == [{"id": got["id"], "title": "Scale", "state": "new", "at": 1_800_000_000}]
    assert [c["id"] for c in more["connectors"]] == ["slack", "garmin", "fireflies", "flights", "oura"]
    status, detail = api("GET", f"/v1/connectors/proposals/{got['id']}")
    assert status == 200 and set(detail) == {"id", "digest", "title", "summary", "definition", "transform"}
    assert set(detail["summary"]) == {"fetches", "domains", "every", "stores", "needs", "script"}
    assert api("POST", f"/v1/connectors/{got['id']}/approve", {"digest": "0" * 64, "secret": TOKEN})[0:1] == (409,)
    assert api("POST", f"/v1/connectors/{got['id']}/approve", {"digest": got["digest"]})[1]["code"] == "needs_secret"
    status, done = api("POST", f"/v1/connectors/{got['id']}/approve", {"digest": got["digest"], "secret": TOKEN})
    assert (status, done) == (200, {"ok": True, "id": "my-scale"})
    status, more = api("GET", "/v1/connectors")
    mine = more["connectors"][-1]
    assert (mine["id"], mine["source"], mine["on"]) == ("my-scale", "custom", True)
    assert more["proposals"] == [] and TOKEN not in json.dumps(more)
    status, off = api("PUT", "/v1/connectors/my-scale", {"on": False})
    assert status == 200 and off["on"] is False and off["state"] == "off"
    assert api("PUT", "/v1/connectors/my-scale", {"on": True})[0] == 409
    assert api("PUT", "/v1/connectors/my-scale", {"on": True, "digest": mine["digest"]})[1]["on"] is True
    status, mem = api("PUT", "/v1/connectors/my-scale", {"memory": True})
    assert status == 200 and mem["memory"]["on"] is True
    assert api("PUT", "/v1/connectors/my-scale", {"memory": "yes"})[0] == 400
    assert api("PUT", "/v1/connectors/my-scale", {})[0] == 400
    assert api("DELETE", "/v1/connectors/my-scale?data=forget") == (200, {"ok": True})
    assert api("DELETE", "/v1/connectors/my-scale")[0] == 404
    assert parts.sources.removed == [("cx-my-scale", "connector.delete", ["cx_my_scale"],
                                      ["connectors-feeder-state-my-scale.json"])]


def test_the_routes_answer_errors_in_the_services_shape(api):
    assert api("GET", "/v1/connectors", auth="wrong")[0] == 401
    status, body = api("POST", "/v1/connectors/proposals", {"definition": "{}"})
    assert status == 422 and body["code"] == "invalid" and body["reasons"] and "error" in body
    assert api("POST", "/v1/connectors/proposals", {"transform": "x"})[0] == 400
    assert api("GET", "/v1/connectors/proposals/p0123456789abcdef")[0] == 404
    assert api("DELETE", "/v1/connectors/proposals/p0123456789abcdef")[0] == 404
    assert api("POST", "/v1/connectors/pxxxxxxxxxxxxxxxx/approve", {"digest": "a"})[0] == 404
    assert api("POST", "/v1/connectors/oura/approve", {"secret": "x"})[0] == 400
    assert api("POST", "/v1/connectors/oura/token", {"token": "short"})[0] == 400
    assert api("POST", "/v1/connectors/oura/oauth", {"device": 1, "redirect": "x"})[0] == 400
    assert api("POST", "/v1/connectors/my-nothing/oauth", {"device": "d", "redirect": "https://x.example.com/cb"})[0] == 404
    assert api("POST", "/v1/connectors/oauth/finish", {"state": "s", "code": "c"})[1]["code"] == "oauth"
    assert api("GET", "/v1/connectors/whatever/extra/deep")[0] == 404


def test_the_token_route_signs_oura_in(api, parts):
    assert api("POST", "/v1/connectors/oura/token", {"token": TOKEN}) == (200, {"ok": True})
    assert parts.launched == ["oura"] and parts.vault.open("oura", "token") == TOKEN.encode()


# ── fix round 1 ──────────────────────────────────────────────────────────────────────────────────
def test_every_connector_starts_with_memory_off_garmin_included(tmp_path):
    s = R.Sources(tmp_path)
    assert s.memory_on("garmin") is False and s.memory_on("cx-oura") is False and s.memory_on("cx-my-scale") is False
    assert s.memory_on("telegram") is True                  # the fixed sources keep their default
    s.set_memory("garmin", True, "app")
    s.set_memory("cx-oura", True, "app")
    assert s.memory_on("garmin") is True and s.memory_on("cx-oura") is True
    assert s.request_remove("cx-oura", "app") and len(os.listdir(tmp_path / "requests")) == 1


@pytest.mark.parametrize("pattern", ["^(a+)+$", "^(a|aa)*$", "^(a*)*b$", "(?:x+)+"])
def test_a_slow_pattern_in_a_proposal_is_refused_and_nothing_is_stored(parts, pattern):
    d = json.loads(scale())
    d["auth"][0]["field"]["pattern"] = pattern
    with pytest.raises(R.Refused) as e:
        parts.reg.propose(json.dumps(d), SCRIPT, "assistant")
    assert e.value.status == 422 and "could take very long to check" in " ".join(e.value.extra["reasons"])
    assert parts.reg.proposals() == []
    d["auth"][0]["field"]["pattern"] = "^" + "a" * 200 + "$"
    with pytest.raises(R.Refused) as e:
        parts.reg.propose(json.dumps(d), SCRIPT, "assistant")
    assert "longer than 200" in " ".join(e.value.extra["reasons"])


def test_the_pattern_check_is_by_structure():
    from connectors.engine.definition import slow_pattern
    for ok in ("^[A-Za-z0-9_-]{20,200}$", "^xoxp-[A-Za-z0-9-]{20,250}$", "^(ab)?c$", "^(\\d{3})-\\d+$", "^[(]+$", "^\\(a+\\)$"):
        assert slow_pattern(ok) is False, ok
    for bad in ("(a+)+", "(a|a)*", "(a*)*", "([a-z]+\\))+", "(a{1,2}){3}", "(?<n>a+)+"):
        assert slow_pattern(bad) is True, bad


def test_a_proposal_edited_on_disk_after_it_was_read_is_stale(parts):
    got = parts.reg.propose(scale(), SCRIPT, "assistant")
    path = parts.root / ".proposals" / f"{got['id']}.json"
    rec = json.loads(path.read_text())
    rec["definition"] = scale("Something else")                  # same stored digest, other bytes
    path.write_text(json.dumps(rec))
    with pytest.raises(R.Stale):
        parts.reg.approve(got["id"], got["digest"], TOKEN)
    assert not (parts.root / "my-scale").exists() and parts.launched == []


def test_an_update_that_drops_its_token_forgets_the_old_one(parts):
    approve_scale(parts)
    d = json.loads(scale("Scale 2"))
    d["auth"] = [{"kind": "none"}]
    got = parts.reg.propose(json.dumps(d), SCRIPT, "assistant")
    parts.reg.approve(got["id"], got["digest"])
    assert parts.vault.open("my-scale", "token") is None


def test_the_switches_are_for_connectors_that_run_here(parts):
    for call in (lambda: parts.reg.set_on("slack", False), lambda: parts.reg.set_memory("fireflies", True),
                 lambda: parts.reg.disconnect("flights")):
        with pytest.raises(R.Refused) as e:
            call()
        assert e.value.status == 400
    assert parts.sources.writes == []


def test_an_invalid_catalog_file_is_left_out_and_said_once(tmp_path, capsys):
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "connector.json").write_text("{}")
    R._warned.clear()
    assert R.catalog_specs(tmp_path) == [] and R.catalog_specs(tmp_path) == []
    assert capsys.readouterr().err.count("catalog/bad is refused") == 1


def test_a_cleanup_container_is_not_a_leftover_run():
    class D(orch.Docker):
        def __init__(self):
            self.project = "bot"

        def request(self, method, path, body=None, timeout=60):
            return 200, [{"Id": "run1", "Labels": {orch.CONNECTOR_LABEL: "oura"}},
                         {"Id": "clean1", "Labels": {orch.CONNECTOR_LABEL: "oura", orch.CLEANUP_LABEL: "oura"}}]
    assert D().leftovers() == ["run1"]


def test_a_copy_of_the_registry_and_the_brief_lines_sit_alone_in_their_own_directory(parts):
    parts.reg.write_registry_json()
    pub = parts.root / "_registry"
    assert sorted(os.listdir(pub)) == ["brief.json", "registry.json"] and (pub.stat().st_mode & 0o777) == 0o755
    assert (pub / "registry.json").read_text() == (parts.root / "registry.json").read_text()


# ── the no-vocabularies guard on what the assistant proposes ─────────────────────────────────────
WORDY_SCRIPT = ('KINDS = ["sunny", "cloudy", "rainy", "windy"]\n\n\n'
                "def transform(fetched, ctx):\n    return [e for e in fetched if e in KINDS]\n")


def test_a_transform_with_a_list_of_words_is_refused_with_the_guards_finding(parts):
    with pytest.raises(R.Refused) as e:
        parts.reg.propose(scale(), WORDY_SCRIPT, "assistant")
    assert e.value.status == 422
    assert any("transform.py:1" in r and "KINDS" in r and "holds 4 words" in r for r in e.value.extra["reasons"])
    assert parts.reg.proposals() == []


def test_an_ordinary_transform_is_still_accepted(parts):
    assert parts.reg.propose(scale(), SCRIPT, "assistant")["id"]


# ── the brief lines for the morning brief ────────────────────────────────────────────────────────
def test_brief_json_carries_only_memory_on_catalog_lines(parts):
    approve_scale(parts)
    for cid in ("oura", "garmin", "my-scale"):
        out = parts.root / cid / "out"
        out.mkdir(parents=True, exist_ok=True)
        (out / "brief.json").write_text(json.dumps({"at": "2026-11-28T05:00:00Z", "line": f"{cid} line"}))
    parts.sources.memory.update({"cx-oura": True, "cx-my-scale": True})
    parts.reg.write_registry_json()
    got = json.loads((parts.root / "_registry" / "brief.json").read_text())
    assert got == {"oura": {"at": "2026-11-28T05:00:00Z", "line": "oura line"}}


def test_a_transform_over_16_kb_is_refused_and_one_at_the_limit_is_not(parts):
    pad = "# " + "x" * 60 + "\n"
    at_limit = SCRIPT + pad * ((16 * 1024 - len(SCRIPT)) // len(pad))
    assert len(at_limit.encode()) <= 16 * 1024
    assert parts.reg.propose(scale(), at_limit, "assistant")["id"]
    with pytest.raises(R.Refused) as e:
        parts.reg.propose(scale(), at_limit + pad, "assistant")
    assert e.value.status == 413 and "16 KB" in str(e.value)


def test_the_registry_imports_the_guard_it_scans_proposals_with():
    import check_vocabularies
    assert R.check_vocabularies is check_vocabularies and callable(check_vocabularies.scan_python)


def test_delete_does_not_hold_the_registry_lock_while_waiting_for_a_run(parts, monkeypatch):
    approve_scale(parts)
    monkeypatch.setattr(R, "RUN_WAIT_S", 1.0)
    got = []

    def delete():
        with pytest.raises(R.Refused):
            parts.reg.delete("my-scale", "keep")
        got.append("refused")

    with orch.flocked(str(parts.root / ".run.lock"), wait=False):
        t = threading.Thread(target=delete)
        t.start()
        import time
        time.sleep(0.2)
        assert parts.reg.lock.acquire(timeout=0.5)         # a waiting delete holds only the run lock
        parts.reg.lock.release()
        t.join()
    assert got == ["refused"]


def test_a_failed_registry_write_is_logged_not_swallowed(parts, monkeypatch, capsys):
    def boom():
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(parts.reg, "write_registry_json", boom)
    parts.reg.refresh()
    assert "registry.json was not written" in capsys.readouterr().err


def test_a_wildcard_over_a_public_suffix_is_refused_in_a_proposal(parts, monkeypatch):
    from selfadmin import domains as site_domains
    psl = site_domains.Suffixes("// test list\ncom\nuk\nco.uk\ngithub.io\n")
    assert R.wildcard_reasons({"domains": ["*.example.com", "api.example.com"]}, psl) == []
    assert len(R.wildcard_reasons({"domains": ["*.co.uk", "*.github.io", "*.example.com"]}, psl)) == 2
    monkeypatch.setattr(site_domains, "suffixes", lambda path=None: psl)
    d = json.loads(scale())
    d["domains"] = ["*.co.uk"]
    d["fetch"][0]["url"] = "https://api.co.uk/v1/weights"
    with pytest.raises(R.Refused) as e:
        parts.reg.propose(json.dumps(d), SCRIPT, "assistant")
    assert e.value.status == 422 and "public suffix" in str(e.value)


def test_without_the_suffix_list_every_wildcard_is_refused(monkeypatch):
    from selfadmin import domains as site_domains

    def missing(path=None):
        raise site_domains.Refused("not installed")

    monkeypatch.setattr(site_domains, "suffixes", missing)
    assert len(R.wildcard_reasons({"domains": ["*.example.com", "api.example.com"]})) == 1
    assert R.wildcard_reasons({"domains": ["api.example.com"]}) == []


def test_a_catalog_connector_carries_its_digest_so_a_switched_off_one_can_be_turned_on(parts):
    x = parts.reg.extras("oura")
    assert x["digest"] == definition.digest(open(os.path.join(CATALOG, "oura", "connector.json"), encoding="utf-8").read(), None)
    parts.reg.set_on("oura", True, x["digest"])
    assert parts.reg.is_on("oura")


# ── one registry over four directories (the one extension standard, §5) ──────────────────────────
def test_registry_json_is_v2_with_the_old_list_under_connectors_and_the_platform_parts_beside(parts):
    parts.reg.write_registry_json()
    doc = json.loads((parts.root / "registry.json").read_text())
    assert doc["v"] == 2 and doc["connectors"] == parts.reg.entries()
    assert [e["id"] for e in doc["connectors"]] == ["garmin", "oura"]
    ext = {e["id"]: e for e in doc["extensions"]}
    assert {"slack", "garmin", "fireflies", "flights", "oura", "graph", "vault", "backup"} <= set(ext)
    assert ext["graph"]["place"] == "platform" and ext["graph"]["on"] is True
    assert ext["oura"]["place"] == "catalog" and ext["oura"]["on"] is False and ext["oura"]["facets"] == ["fetch", "memory"]


def test_the_catalog_is_still_the_catalog_place_alone(parts):
    assert [d["id"] for d in R.catalog_specs(CATALOG)] == [d["id"] for d in parts.reg.catalog()]
    assert all(d.get("kind") != "platform" and "place" not in d for d in parts.reg.catalog())


def test_a_source_is_the_one_the_description_names_else_cx_and_the_id():
    assert R.source_of({"id": "my-store", "memory": {"source": "store-feed"}}) == "store-feed"
    assert R.source_of({"id": "oura"}) == "cx-oura"
    assert R.source_of({"id": "my-scale", "memory": {"group": "cx_my_scale", "kind": "weight"}}) == "cx-my-scale"
    garmin = definition.load(open(os.path.join(CATALOG, "garmin", "connector.json"), encoding="utf-8").read(), custom=False)
    assert R.source_of(garmin) == "garmin"


def test_only_a_connectors_source_is_off_by_default(tmp_path):
    s = R.Sources(tmp_path)
    assert s.memory_on("cx-anything") is False and s.memory_on("telegram") is True


def test_the_catalog_descriptions_carry_what_used_to_be_code():
    def load(cid):
        return definition.load(open(os.path.join(CATALOG, cid, "connector.json"), encoding="utf-8").read(), custom=False)
    garmin, slack, flights, fireflies = load("garmin"), load("slack"), load("flights"), load("fireflies")
    assert garmin["memory"]["source"] == "garmin" and garmin["publish"][0]["from"] == "store.sqlite"
    assert "tools" in definition.facets(slack) and slack["multiple"] is True and slack["tools"]["service"] == "connectors-proxy"
    assert next(a for a in slack["auth"] if a["kind"] == "token")["field"]["pattern"].startswith("^xoxp-")
    assert (flights["skill"]["scope"], fireflies["skill"]["scope"]) == ("gateway", "meetings")
    assert flights["skill"]["keys"] == flights["keys"] and fireflies["skill"]["keys"] == fireflies["keys"]
    for cid in ("garmin", "slack", "flights", "fireflies", "oura"):
        assert set(load(cid)["icon"]) == {"sf", "material"}


def test_registry_json_keeps_the_kind_slack_always_had(parts):
    kinds = {e["id"]: e["kind"] for e in parts.reg.extension_entries()}
    assert kinds["slack"] == "mcp" and kinds["flights"] == "keys" and kinds["garmin"] == "fetch" and kinds["oura"] == "fetch"
    assert definition.kind_of({"id": "x", "runs": []}) == "fetch"


# ── the owner's own modules in the apps' list (docs/modules/owner-modules.md) ─────────────────────
def module(mid="linkedin", wanted=True, accepted=True, why="", state=None):
    """A row of owner_modules.installed(), as the LinkedIn example gives it once installed."""
    return {"id": mid, "title": "LinkedIn", "blurb": "The assistant reads and acts on your LinkedIn.", "wanted": wanted,
            "accepted": accepted, "why": why, "containers": ["linkedin-mcp"] if accepted else [],
            "jobs": [{"id": "check", "stop": False}, {"id": "login", "stop": True}] if accepted else [], "state": state}


def owner_reg(parts, mods, seen=None):
    asked = []
    def containers():
        asked.append(1)
        return seen
    reg = R.Registry(str(parts.root), CATALOG, env=parts.env, sources=parts.sources, clock=lambda: parts.now[0],
                     owner=lambda: mods, containers=containers)
    return reg, asked


def job_state(parts, jid, **st):
    folder = parts.root.parent / "scheduler"
    folder.mkdir(exist_ok=True)
    (folder / f"owner-linkedin-{jid}.json").write_text(json.dumps(st))


def owner_row(reg):
    return next(c for c in reg.view()["connectors"] if c["id"] == "linkedin")


RUNNING = {("linkedin", "linkedin-mcp"): ("running", "Up 4 hours")}


def test_an_owner_module_is_a_row_every_app_draws_after_the_catalog_with_no_switch(parts):
    reg, _ = owner_reg(parts, [module()], RUNNING)
    rows = reg.view()["connectors"]
    assert [r["id"] for r in rows] == [c["id"] for c in parts.reg.view()["connectors"]] + ["linkedin"]
    row = rows[-1]
    assert row["title"] == "LinkedIn" and row["blurb"].startswith("The assistant reads")
    assert (row["state"], row["on"], row["detail"]) == ("connected", True, "Running · installed by you")
    # the shape the apps already draw: a connector of kind form with no way in, no field, no memory, no key
    assert row["kind"] == "form" and row["auth"] == [] and row["fields"] == [] and row["memory"] is None
    assert row["needsKeys"] == [] and row["needsSignin"] is False and row["source"] == "owner"
    assert "You installed this module yourself" in row["reads"] and "ask the assistant" in row["reads"] and "OWNER_MODULES" not in row["reads"]   # plain words in the apps, no setting names
    # read-only: no route switches it
    with pytest.raises(R.Refused) as e:
        reg.set_on("linkedin", False)
    assert e.value.status == 404
    with pytest.raises(R.Refused):
        reg.set_ext_on("linkedin", False)


def test_without_the_owner_reader_there_is_no_such_row_and_registry_json_is_as_before(parts):
    assert "linkedin" not in [c["id"] for c in parts.reg.view()["connectors"]]
    reg, _ = owner_reg(parts, [module()], RUNNING)
    assert reg.registry_doc() == parts.reg.registry_doc()


def test_an_owner_module_that_is_off_is_off_and_docker_is_not_asked(parts):
    reg, asked = owner_reg(parts, [module(wanted=False, accepted=False)], RUNNING)
    row = owner_row(reg)
    assert (row["state"], row["on"], row["detail"]) == ("off", False, "Off · installed by you") and asked == []


def test_a_refused_or_missing_module_he_switched_on_has_failed_and_says_why(parts):
    reg, _ = owner_reg(parts, [module(accepted=False, why="mounts[0].source must be an existing file or directory")])
    row = owner_row(reg)
    assert (row["state"], row["on"]) == ("failed", True)
    assert row["detail"] == "Not started: mounts[0].source must be an existing file or directory"


@pytest.mark.parametrize("seen, state, detail", [
    ({}, "failed", "Not running: part of it was never started"),
    ({("linkedin", "linkedin-mcp"): ("exited", "Exited (1) 2 minutes ago")}, "failed", "Not running: part of it has stopped"),
    ({("linkedin", "linkedin-mcp"): ("running", "Up 1 hour (unhealthy)")}, "failed", "Part of it runs but does not answer properly"),
    ({("linkedin", "linkedin-mcp"): ("running", "Up 1 hour (healthy)")}, "connected", "Running · installed by you"),
    ({("other", "linkedin-mcp"): ("running", "Up 1 hour")}, "failed", "Not running: part of it was never started"),
    (None, "unavailable", "Its state can't be read right now."),
])
def test_an_owner_modules_health_is_its_containers(parts, seen, state, detail):
    reg, _ = owner_reg(parts, [module()], seen)
    row = owner_row(reg)
    assert (row["state"], row["detail"]) == (state, detail)


def test_its_last_run_is_its_latest_job_and_a_failed_job_fails_it(parts):
    job_state(parts, "check", last_start=1_799_999_000.0, last_end=1_799_999_017.5, result="success", running=False)
    reg, _ = owner_reg(parts, [module()], RUNNING)
    assert owner_row(reg)["lastRun"] == {"at": 1_799_999_017, "ok": True, "job": "check", "reason": None, "message": "The last run went well",
                                         "state": "done", "result": None}
    job_state(parts, "login", last_start=1_799_999_500.0, last_end=1_799_999_600.0, result="timeout", running=False)
    row = owner_row(reg)
    assert row["lastRun"] == {"at": 1_799_999_600, "ok": False, "job": "login", "reason": "It took too long and was stopped",
                              "message": "The last run failed: it took too long and was stopped", "state": "failed", "result": None}
    assert (row["state"], row["detail"]) == ("failed", "Its last scheduled task took too long and was stopped")


def test_a_modules_last_run_says_what_it_did_did_in_part_or_skipped(parts):
    reg, _ = owner_reg(parts, [module()], RUNNING)
    job_state(parts, "check", last_start=1_799_999_000.0, last_end=1_799_999_017.0, result="success", running=False,
              said={"result": {"count": 3, "unit": "post"}, "partial": None, "skipped": None})
    last = owner_row(reg)["lastRun"]
    assert (last["state"], last["result"], last["reason"]) == ("done", {"count": 3, "unit": "post"}, None)
    job_state(parts, "check", last_start=1_799_999_000.0, last_end=1_799_999_017.0, result="success", running=False,
              said={"result": {"count": 3, "unit": "post"}, "partial": "One of the two feeds did not answer.", "skipped": None})
    last = owner_row(reg)["lastRun"]
    assert (last["ok"], last["state"], last["reason"], last["result"]) == (
        True, "partial", "One of the two feeds did not answer.", {"count": 3, "unit": "post"})
    assert last["message"] == "The last run did only part of its work: one of the two feeds did not answer."
    job_state(parts, "check", last_start=1_799_999_000.0, last_end=1_799_999_017.0, result="success", running=False,
              said={"result": None, "partial": None, "skipped": "Nothing is signed in yet."})
    last = owner_row(reg)["lastRun"]
    assert (last["ok"], last["state"], last["reason"], last["result"]) == (True, "skipped", "Nothing is signed in yet.", None)
    assert last["message"] == "The last run was skipped: nothing is signed in yet."


def test_a_connector_that_failed_after_writing_some_items_did_part_of_its_work(parts):
    parts.reg.set_token("oura", TOKEN)
    out = parts.root / "oura" / "out"
    out.mkdir(parents=True, exist_ok=True)
    (out / "status.json").write_text(json.dumps({"at": "2026-11-27T10:00:00Z", "result": "failed: Oura did not answer for sleep",
                                                  "requests": 3, "items": 9, "episodes": 2, "ready": 828}))
    last = next(c for c in parts.reg.view({})["connectors"] if c["id"] == "oura")["lastRun"]
    assert (last["ok"], last["state"], last["reason"], last["result"]) == (
        False, "partial", "Oura did not answer for sleep.", {"count": 2, "unit": "item"})
    (out / "status.json").write_text(json.dumps({"at": "2026-11-27T10:00:00Z", "result": "failed: Oura did not answer",
                                                  "requests": 3, "items": 0, "episodes": 0, "ready": 828}))
    last = next(c for c in parts.reg.view({})["connectors"] if c["id"] == "oura")["lastRun"]
    assert (last["ok"], last["state"], last["reason"], last["result"]) == (False, "failed", "Oura did not answer.", None)


def test_while_a_job_that_stops_its_container_runs_it_is_waiting_not_failed(parts):
    job_state(parts, "login", last_start=1_799_999_900.0, running=True)
    reg, _ = owner_reg(parts, [module()], {("linkedin", "linkedin-mcp"): ("exited", "Exited (0) 1 minute ago")})
    row = owner_row(reg)
    assert (row["state"], row["detail"]) == ("waiting", "It is busy with a scheduled task and is back in a few minutes")


def test_a_failed_sign_in_waits_for_him_for_twelve_hours(parts, tmp_path):
    state = tmp_path / "linkedin-state"
    state.mkdir()
    reg, _ = owner_reg(parts, [module(state=str(state))], RUNNING)
    (state / "relogin.json").write_text(json.dumps({"last_check": parts.now[0] - 60, "last_fail": parts.now[0] - 3600}))
    row = owner_row(reg)
    assert row["state"] == "failed" and row["detail"].startswith("LinkedIn signed you out and signing in again failed")
    (state / "relogin.json").write_text(json.dumps({"last_check": parts.now[0], "last_fail": parts.now[0] - 13 * 3600}))
    assert owner_row(reg)["state"] == "connected"
    (state / "relogin.json").write_text("not json")
    assert owner_row(reg)["state"] == "connected"


def test_an_owner_module_never_takes_an_id_the_catalogue_has(parts):
    reg, _ = owner_reg(parts, [module("slack"), module("graph"), module()], RUNNING)
    # slack is the catalog's (its row is the connector service's), graph a platform part's
    assert [c["id"] for c in reg.view()["connectors"]] == [c["id"] for c in parts.reg.view()["connectors"]] + ["linkedin"]


def test_a_reader_that_fails_leaves_the_rest_of_the_list(parts):
    def broken():
        raise OSError("gone")
    reg = R.Registry(str(parts.root), CATALOG, env=parts.env, sources=parts.sources, owner=broken)
    assert [c["id"] for c in reg.view()["connectors"]] == [c["id"] for c in parts.reg.view()["connectors"]]


def test_a_module_the_liveness_job_gave_up_on_has_failed_with_restart_and_one_that_is_on_is_restartable(parts):
    reg, _ = owner_reg(parts, [module()], RUNNING)
    assert owner_row(reg)["restartable"] is True and owner_row(reg)["state"] == "connected"
    (parts.root.parent / "liveness.json").write_text(json.dumps(
        {"services": {"linkedin-mcp": {"broken": True, "why": "no answer"}}, "history": []}))
    row = owner_row(reg)
    assert row["state"] == "failed" and "Tap Restart" in row["detail"] and row["restartable"] is True
    reg, _ = owner_reg(parts, [module(wanted=False, accepted=False)], RUNNING)
    assert owner_row(reg)["restartable"] is False


def test_a_modules_row_carries_its_resources_history_and_waiting_fixes_and_nothing_of_another_module(parts):
    reg, _ = owner_reg(parts, [module()], RUNNING)
    assert owner_row(reg)["care"] == {"usage": [], "history": [], "pending": []}
    doc = parts.root.parent / "module-doctor"
    doc.mkdir()
    (doc / "usage.json").write_text(json.dumps({
        "linkedin-mcp": {"container": "linkedin-mcp", "pids": 498, "pidsLimit": 512, "pidsAtStart": 12, "memMb": 900,
                         "memLimitMb": 1024, "memMbAtStart": 80, "cpuPct": 3.5, "startedAt": "t", "at": 5},
        "other-mcp": {"container": "other-mcp", "pids": 1}}))
    (parts.root.parent / "liveness.json").write_text(json.dumps({"services": {}, "history": [
        {"at": 1, "service": "linkedin-mcp", "event": "restarted", "why": "no answer", "by": "liveness"},
        {"at": 2, "service": "other-mcp", "event": "restarted", "why": "", "by": "liveness"},
        {"at": 3, "service": "linkedin-mcp", "event": "settings changed (pids)", "why": "leak", "by": "assistant, approved by the owner"}]}))
    (doc / "pending.json").write_text(json.dumps({"modules": {"linkedin": [
        {"id": "a" * 20, "sentence": "restart the module linkedin", "tier": "low", "expires": 9}], "other": [{"id": "b" * 20}]}}))
    care = owner_row(reg)["care"]
    assert [u["container"] for u in care["usage"]] == ["linkedin-mcp"] and care["usage"][0]["pidsAtStart"] == 12
    assert [h["event"] for h in care["history"]] == ["settings changed (pids)",                     # newest first
                                                      "Restarted automatically: it stopped answering"]
    assert care["history"][1]["by"] == ""                                       # the job's name is not his word
    assert care["pending"] == [{"id": "a" * 20, "sentence": "restart the module linkedin", "tier": "low", "expires": 9}]


# ── the first run after approve: its outcome where the apps read the connector (ui-truth 2.9) ─────
@pytest.mark.parametrize("answer,want", [
    (orch.RunResult("ok", episodes=7, counted=True), {"state": "done", "result": {"count": 7, "unit": "item"}, "reason": None}),
    (orch.RunResult("ok", counted=True), {"state": "done", "result": {"count": 0, "unit": "item"}, "reason": None}),
    (orch.RunResult("ok"), {"state": "done", "result": {"count": None, "unit": "item"}, "reason": None}),
    (orch.RunResult("needs_signin"), {"state": "failed", "result": None, "reason": R.Registry.RUN_FAILED["needs_signin"]}),
    (orch.RunResult("timeout"), {"state": "failed", "result": None, "reason": R.Registry.RUN_FAILED["timeout"]}),
    (RuntimeError("docker said no"), {"state": "failed", "result": None, "reason": R.Registry.RUN_FAILED["error"]}),
])
def test_the_first_run_is_followed_to_its_outcome_on_the_connectors_row(parts, monkeypatch, answer, want):
    gate = threading.Event()

    def run(cid, **kw):
        gate.wait(5)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(orch, "run", run)
    approve_scale(parts)
    parts.reg._launch("my-scale")
    assert parts.reg.extras("my-scale")["started"]["state"] in ("queued", "running")
    assert parts.reg.extras("my-scale")["started"]["since"] == 1_800_000_000
    gate.set()
    for _ in range(500):
        if parts.reg.started_run("my-scale")["state"] in ("done", "failed"):
            break
        time.sleep(0.01)
    got = parts.reg.extras("my-scale")["started"]
    assert {k: got[k] for k in want} == want and got["at"] == 1_800_000_000
    assert "docker" not in json.dumps(got)
