# SPDX-License-Identifier: AGPL-3.0-only
"""The graph's host-side LLM steps on the owner's Claude subscription (GRAPH_LLM_PROVIDER=claude-subscription):
scripts/salience.py (fact categories) and openclaw/skills/people-registry/people_spelling.py (name spellings).

What must hold for the owner:
- with claude-subscription they never call DeepSeek (or any GRAPH_LLM_BASE_URL): they ask api.anthropic.com with
  OpenClaw's token, the oauth beta and the Claude Code identity, as the feeders do (graphiti-feeder/subscription_llm);
- their calls count toward the feeders' 0.20 share of the week (the one shared cap state);
- while the feeders are paused (share, hard stop, rejection, 429) they send nothing, and a 429 they get pauses
  the feeders too.
"""
import io
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from email.message import Message

import pytest

import subscription_cap as C
import subscription_llm as L

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import salience  # noqa: E402
import people_spelling as PS  # noqa: E402

WEEK_END = 1_795_629_600
TOKEN = "sk-ant-oat01-test"


def headers(util, status="allowed", **extra):
    m = Message()
    for k, v in {C.H_UTIL: f"{util:.2f}", C.H_RESET: str(WEEK_END), C.H_STATUS: status, **extra}.items():
        m[k] = v
    return m


class Answer(io.BytesIO):
    def __init__(self, body: dict, hdrs):
        super().__init__(json.dumps(body).encode())
        self.headers = hdrs

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeAPI:
    """urllib.request.urlopen standing in for api.anthropic.com: answers in order, records each request."""

    def __init__(self, answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


def text_answer(text, util, status="allowed"):
    return Answer({"content": [{"type": "text", "text": text}]}, headers(util, status))


def http_429(reset):
    m = Message()
    m[C.H_UNIFIED_RESET] = str(reset)
    return urllib.error.HTTPError(L.MESSAGES_URL, 429, "Too Many Requests", m, io.BytesIO(b"{}"))


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A host checkout: OpenClaw's state with a token, the cap state the feeders share, the subscription chosen,
    and a fake clock inside the current week."""
    db = tmp_path / "openclaw" / "state" / "openclaw.sqlite"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT)")
    con.execute("INSERT INTO config_machine_state VALUES (?, ?)",
                ("authProfiles.store", json.dumps({"profiles": {"anthropic:manual": {"token": TOKEN}}})))
    con.commit()
    con.close()
    state = tmp_path / "data" / "graph-subcap" / "state.json"
    monkeypatch.setenv("GRAPH_LLM_PROVIDER", "claude-subscription")
    monkeypatch.setenv("GRAPH_LLM_MODEL", "claude-haiku-5-5")
    monkeypatch.setenv("GRAPH_LLM_BASE_URL", "https://api.deepseek.com")   # what the live host still has
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-must-not-be-used")
    monkeypatch.setenv("OPENCLAW_DB", str(db))
    monkeypatch.setenv("SUBSCRIPTION_CAP_STATE", str(state))
    monkeypatch.setattr(C.time, "time", lambda: WEEK_END - 9 * 3600)
    return state


def fake_api(monkeypatch, answers):
    api = FakeAPI(answers)
    monkeypatch.setattr(urllib.request, "urlopen", api)
    return api


def assert_subscription_request(req):
    assert req.full_url == "https://api.anthropic.com/v1/messages"
    h = {k.lower(): v for k, v in req.header_items()}
    assert h["authorization"] == "Bearer " + TOKEN and "x-api-key" not in h
    assert L.shared().OAUTH_BETA in h["anthropic-beta"]
    body = json.loads(req.data)
    assert body["model"] == "claude-haiku-5-5"
    assert body["system"][0]["text"] == L.shared().IDENTITY
    return body


# --------------------------- salience ---------------------------

def test_salience_asks_the_subscription_not_deepseek(host, monkeypatch):
    api = fake_api(monkeypatch, [text_answer('{"1": "relationship", "2": "link_share"}', 0.40)])
    assert salience.classify_facts(["they are friends", "a video link"]) == ["relationship", "link_share"]
    assert len(api.requests) == 1
    body = assert_subscription_request(api.requests[0])
    assert "Classify each numbered fact" in body["system"][1]["text"]


def test_salience_calls_count_toward_the_feeders_share(host, monkeypatch):
    fake_api(monkeypatch, [text_answer('{"1": "fact"}', 0.40), text_answer('{"1": "fact"}', 0.43)])
    salience.classify_facts(["a"])
    salience.classify_facts(["b"])
    st = C.read_state(host)
    assert st["calls"] == 2 and st["total"] == 0.43 and st["share"] == pytest.approx(0.03)


def test_salience_sends_nothing_while_the_feeders_are_paused(host, monkeypatch):
    api = fake_api(monkeypatch, [text_answer('{"1": "fact"}', 0.40), text_answer('{"1": "fact"}', 0.60)])
    salience.classify_facts(["a"])
    salience.classify_facts(["b"])                       # the feeders' share reaches 0.20
    with pytest.raises(C.CapPaused):
        salience.classify_facts(["c"])
    assert len(api.requests) == 2


# --------------------------- people_spelling ---------------------------

PAIRS = [{"name": "Артём Барсуков", "alias": "Artyom Barsukov", "person_id": "p"},
         {"name": "Ольга Ветрова", "alias": "Olga Vetrova", "person_id": "q"}]


def test_spelling_asks_the_subscription_not_deepseek(host, monkeypatch):
    cfg = PS.llm_config()
    assert cfg["provider"] == "claude-subscription" and "deepseek" not in json.dumps(cfg)
    api = fake_api(monkeypatch, [text_answer('{"1": true, "2": false}', 0.40)])
    out = PS.judge(PAIRS, cfg, log=io.StringIO())
    assert [o["same"] for o in out] == [True, False]
    body = assert_subscription_request(api.requests[0])
    assert "two names of a person" in body["system"][1]["text"]
    assert C.read_state(host)["calls"] == 1


def test_spelling_stops_at_the_cap_and_sends_no_more_batches(host, monkeypatch):
    monkeypatch.setattr(PS, "BATCH", 1)
    api = fake_api(monkeypatch, [text_answer('{"1": true}', 0.40), text_answer('{"1": true}', 0.60)]
                   + [text_answer('{"1": true}', 0.61)] * 3)
    log = io.StringIO()
    out = PS.judge(PAIRS * 2, PS.llm_config(), log=log)
    assert [o["same"] for o in out] == [True, True, None, None]
    assert len(api.requests) == 2 and log.getvalue().count("cap paused") == 1   # said once, not per batch


def test_a_429_to_spelling_pauses_the_feeders_too(host, monkeypatch):
    monkeypatch.setattr(PS, "BATCH", 1)
    api = fake_api(monkeypatch, [http_429(WEEK_END - 3600)] + [text_answer('{"1": true}', 0.40)] * 3)
    out = PS.judge(PAIRS * 2, PS.llm_config(), log=io.StringIO())
    assert [o["same"] for o in out] == [None] * 4 and len(api.requests) == 1
    with pytest.raises(C.CapPaused) as e:                # the feeders read the same state
        C.Cap(C.Config(dict(os.environ)), clock=lambda: WEEK_END - 9 * 3600).check(share=False)
    assert e.value.until == WEEK_END - 3600


# --------------------------- the shared host client ---------------------------

def test_host_env_points_at_the_feeders_mounts(tmp_path):
    env = L.host_env(tmp_path, env={})
    assert env["SUBSCRIPTION_CAP_STATE"] == str(tmp_path / "data/graph-subcap/state.json")
    assert env["OPENCLAW_DB"] == str(tmp_path / "openclaw/state/openclaw.sqlite")
    env = L.host_env(tmp_path, env={}, openclaw_dir="/srv/oc")
    assert env["OPENCLAW_DB"] == "/srv/oc/state/openclaw.sqlite"


def test_a_host_script_can_lock_the_state_the_feeders_made(tmp_path, monkeypatch):
    """The feeders (root in their containers) create the lock file 0644; the owner's host scripts must still
    take the lock and account their calls."""
    state = tmp_path / "subcap" / "state.json"
    state.parent.mkdir()
    lock = state.with_name("state.json.lock")
    lock.write_text("")
    lock.chmod(0o444)
    if os.access(lock, os.W_OK):
        pytest.skip("running as root: every file is writable")
    cap = C.Cap(C.Config({"SUBSCRIPTION_CAP_STATE": str(state)}), clock=lambda: WEEK_END - 9 * 3600)
    cap.record({C.H_UTIL: "0.40", C.H_RESET: str(WEEK_END), C.H_STATUS: "allowed"})
    assert C.read_state(state)["calls"] == 1
