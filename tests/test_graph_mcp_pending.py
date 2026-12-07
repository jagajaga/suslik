# SPDX-License-Identifier: AGPL-3.0-only
"""What the assistant saves to memory on a Claude subscription (graphiti/memgraph/graphiti_memgraph: pending.py,
subscription.py; patch_graphiti.py's queue patch).

What must hold for the owner:
- a save is on disk before graphiti-mcp answers, and goes only once it is in the graph: a restart loses nothing, and
  what was kept is saved after the restart, oldest first;
- on the subscription no save starts while the memory jobs' share of the week is used up, past the hard stop or
  after a 429 (the same cap state the feeders write); it waits, and goes in once the cap allows;
- a save refused part-way by the cap starts again; one with no extraction model is kept for the next start; any other
  failure is set aside in failed/ and the queue goes on;
- off the subscription nothing waits for the cap.
The image build runs the same module against the real graphiti-core and MCP server (graphiti/memgraph/test_build.py).
"""
import asyncio
import enum
import json
import os
import stat
import sys
import types

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "graphiti", "memgraph"))
from graphiti_memgraph import pending as P  # noqa: E402
from graphiti_memgraph import subscription as S  # noqa: E402
import patch_graphiti  # noqa: E402  (graphiti_core is imported inside main() only)

FEEDER = os.path.join(ROOT, "graphiti-feeder")
WEEK_END = 1_795_629_600


class EpisodeType(enum.Enum):
    message = "message"
    json = "json"
    text = "text"


@pytest.fixture(autouse=True)
def fake_graphiti_nodes(monkeypatch):
    mod = types.ModuleType("graphiti_core.nodes")
    mod.EpisodeType = EpisodeType
    monkeypatch.setitem(sys.modules, "graphiti_core", types.ModuleType("graphiti_core"))
    monkeypatch.setitem(sys.modules, "graphiti_core.nodes", mod)


class UpstreamQueue:
    """graphiti-mcp 1.0.2's QueueService, as far as durable() relies on it: one worker per group, in order."""

    def __init__(self):
        self._graphiti_client = None
        self.tasks = []

    async def initialize(self, graphiti_client):
        self._graphiti_client = graphiti_client

    async def add_episode_task(self, group_id, process_func):
        self.tasks.append((group_id, process_func))
        return len(self.tasks)

    async def run_all(self):
        while self.tasks:
            _, fn = self.tasks.pop(0)
            try:
                await fn()
            except Exception:  # noqa: BLE001 - upstream logs and goes on
                pass


class CapPausedCall(Exception):
    pass


class ExtractionKeyMissing(Exception):
    pass


class Graph:
    def __init__(self, fail=()):
        self.saved, self.fail = [], list(fail)

    async def add_episode(self, **kw):
        if self.fail:
            raise self.fail.pop(0)
        self.saved.append(kw)


class Clock:
    def __init__(self, t=1_000.0):
        self.t, self.slept = t, []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.slept.append(s)
        self.t += s


def service(tmp_path, hold=lambda: None, clock=None, spool=None):
    clock = clock or Clock()
    done = []
    q = P.durable(UpstreamQueue, spool=spool or P.Spool(tmp_path / "pending"), hold=hold, done=lambda: done.append(1),
                  sleep=clock.sleep, clock=clock, poll_s=300)()
    return q, clock, done


def add(q, body="Alex moved to Porto", group="main", kind=EpisodeType.message):
    return asyncio.run(q.add_episode(group, "chat note", body, "his message in chat, 7 Dec", kind, None, None))


def files(tmp_path):
    return sorted(p.name for p in (tmp_path / "pending").glob("*.json"))


def test_a_save_is_on_disk_before_the_answer_and_gone_once_in_the_graph(tmp_path):
    q, clock, done = service(tmp_path)
    g = Graph()
    asyncio.run(q.initialize(g))
    add(q)
    [name] = files(tmp_path)
    path = tmp_path / "pending" / name
    assert json.loads(path.read_text())["episode_body"] == "Alex moved to Porto"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE((tmp_path / "pending").stat().st_mode) == 0o700
    asyncio.run(q.run_all())
    assert files(tmp_path) == [] and done == [1]
    [kw] = g.saved
    assert kw["episode_body"] == "Alex moved to Porto" and kw["source"] is EpisodeType.message
    assert kw["group_id"] == "main" and kw["reference_time"].timestamp() == 1_000.0      # when he said it


def test_a_restart_saves_what_was_kept_oldest_first(tmp_path):
    q, _, _ = service(tmp_path)
    asyncio.run(q.initialize(Graph()))
    add(q, "first")
    add(q, "second", kind=EpisodeType.text)
    assert len(files(tmp_path)) == 2                         # the server stopped before its worker ran
    q2, _, done = service(tmp_path)
    g = Graph()
    asyncio.run(q2.initialize(g))
    asyncio.run(q2.run_all())
    assert [k["episode_body"] for k in g.saved] == ["first", "second"]
    assert [k["source"] for k in g.saved] == [EpisodeType.message, EpisodeType.text]
    assert files(tmp_path) == [] and done == [1, 1]


def test_no_save_starts_while_the_cap_holds_and_it_goes_in_after(tmp_path):
    pauses = [("the feeders used 0.20 of the week (cap 0.20)", 1_700.0)] * 3
    q, clock, _ = service(tmp_path, hold=lambda: pauses.pop(0) if pauses else None)
    g = Graph()
    asyncio.run(q.initialize(g))
    add(q)
    asyncio.run(q.run_all())
    assert clock.slept == [300, 300, 100]                    # looks again every 300 s, never past the reset
    assert len(g.saved) == 1 and files(tmp_path) == []


def test_a_save_refused_part_way_by_the_cap_starts_again(tmp_path):
    q, clock, done = service(tmp_path)
    g = Graph(fail=[CapPausedCall("the week is at 0.95 of its limit")])
    asyncio.run(q.initialize(g))
    add(q)
    asyncio.run(q.run_all())
    assert clock.slept == [P.RETRY_AFTER_REFUSAL_S] and len(g.saved) == 1 and done == [1] and files(tmp_path) == []


def test_a_save_with_no_extraction_model_is_kept_for_the_next_start(tmp_path):
    q, _, done = service(tmp_path)
    g = Graph(fail=[ExtractionKeyMissing("no key")])
    asyncio.run(q.initialize(g))
    add(q)
    asyncio.run(q.run_all())
    assert g.saved == [] and done == [] and len(files(tmp_path)) == 1
    q2, _, _ = service(tmp_path)
    g2 = Graph()
    asyncio.run(q2.initialize(g2))
    asyncio.run(q2.run_all())
    assert len(g2.saved) == 1 and files(tmp_path) == []


def test_another_failure_is_set_aside_and_the_queue_goes_on(tmp_path):
    q, _, _ = service(tmp_path)
    g = Graph(fail=[ValueError("the model's answer did not parse")])
    asyncio.run(q.initialize(g))
    add(q, "bad")
    add(q, "good")
    asyncio.run(q.run_all())
    assert [k["episode_body"] for k in g.saved] == ["good"] and files(tmp_path) == []
    failed = tmp_path / "pending" / "failed"
    [kept] = list(failed.glob("*.json"))
    assert json.loads(kept.read_text())["episode_body"] == "bad"
    assert "did not parse" in (failed / (kept.stem + ".error.txt")).read_text()
    q2, _, _ = service(tmp_path)                             # never retried
    asyncio.run(q2.initialize(Graph()))
    assert q2.tasks == []


def test_an_unreadable_spool_file_is_set_aside(tmp_path):
    (tmp_path / "pending").mkdir()
    (tmp_path / "pending" / "00000000000000000001-x.json").write_text("{not json")
    q, _, _ = service(tmp_path)
    asyncio.run(q.initialize(Graph()))
    assert q.tasks == [] and len(list((tmp_path / "pending" / "failed").glob("*.json"))) == 1


def test_a_spool_that_cannot_be_written_still_lets_the_save_through(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    q, _, _ = service(tmp_path, spool=P.Spool(blocker / "pending"))
    g = Graph()
    asyncio.run(q.initialize(g))
    add(q)
    asyncio.run(q.run_all())
    assert len(g.saved) == 1


# ----------------------------------------------------------------------------- the cap (subscription.held)

def cap_env(tmp_path, **kw):
    return {"GRAPH_MCP_LLM_PROVIDER": "claude-subscription", "SUBSCRIPTION_LLM_DIR": FEEDER,
            "SUBSCRIPTION_CAP_STATE": str(tmp_path / "subcap" / "state.json"), "SUBSCRIPTION_FEEDER_SHARE_7D": "0.20",
            "SUBSCRIPTION_HARD_STOP": "0.95", **kw}


def write_state(tmp_path, **st):
    (tmp_path / "subcap").mkdir(exist_ok=True)
    (tmp_path / "subcap" / "state.json").write_text(json.dumps({"window": WEEK_END, "status": "allowed", **st}))


@pytest.mark.parametrize("state,why", [
    ({"total": 0.40, "share": 0.20}, "feeders used 0.20"),                   # the memory jobs' share
    ({"total": 0.95, "share": 0.01}, "hard stop"),                           # the week, whatever the share
    ({"total": 0.40, "share": 0.01, "status": "rejected"}, "rejected"),
    ({"total": 0.40, "share": 0.01, "backoff_until": WEEK_END - 10}, "429"),
])
def test_a_save_waits_while_the_shared_cap_holds(tmp_path, state, why):
    write_state(tmp_path, **state)
    reason, until = S.held(cap_env(tmp_path), clock=lambda: WEEK_END - 3600)
    assert why in reason and until
    assert S.held(cap_env(tmp_path), clock=lambda: WEEK_END + 1) is None             # the week has reset


def test_the_owner_raising_his_cap_lets_saves_go_on(tmp_path):
    write_state(tmp_path, total=0.40, share=0.20)
    assert S.held(cap_env(tmp_path), clock=lambda: WEEK_END - 3600)
    (tmp_path / "subcap" / "owner-cap.json").write_text(json.dumps({"cap": "35%"}))
    assert S.held(cap_env(tmp_path), clock=lambda: WEEK_END - 3600) is None


def test_under_the_cap_or_off_the_subscription_nothing_waits(tmp_path):
    write_state(tmp_path, total=0.40, share=0.05)
    assert S.held(cap_env(tmp_path), clock=lambda: WEEK_END - 3600) is None
    write_state(tmp_path, total=0.99, share=0.50)
    for provider in ("openai", "anthropic", ""):
        assert S.held(cap_env(tmp_path, GRAPH_MCP_LLM_PROVIDER=provider)) is None


def test_a_save_counts_as_an_episode_of_the_window(tmp_path):
    write_state(tmp_path, total=0.40, share=0.05, episodes=3)
    S.episode_done(cap_env(tmp_path))
    S.episode_done(cap_env(tmp_path, GRAPH_MCP_LLM_PROVIDER="openai"))      # not a subscription save
    assert json.loads((tmp_path / "subcap" / "state.json").read_text())["episodes"] == 4


def test_the_feeders_modules_are_required_on_the_subscription(tmp_path):
    with pytest.raises(RuntimeError, match="mounted from ./graphiti-feeder"):
        S._load("subscription_cap_not_mounted", tmp_path / "subscription_cap.py")


# ----------------------------------------------------------------------------- the patch of the MCP server

QUEUE_SOURCE = "".join(patch_graphiti.MCP_QUEUE_EXPECT)


def test_the_queue_patch_appends_one_swap_and_refuses_a_changed_server():
    out = patch_graphiti.patch_queue_source(QUEUE_SOURCE)
    assert out.startswith(QUEUE_SOURCE) and out.endswith("QueueService = _durable(QueueService)\n")
    with pytest.raises(AssertionError):
        patch_graphiti.patch_queue_source(out)                               # never twice
    for part in patch_graphiti.MCP_QUEUE_EXPECT[1:]:
        with pytest.raises(AssertionError, match="queue_service.py changed"):
            patch_graphiti.patch_queue_source(QUEUE_SOURCE.replace(part, part.replace("self", "this")))


def test_the_graph_default_llm_patch_builds_the_subscription_client():
    patches = dict(patch_graphiti.PATCHES)
    new = patches["            self.llm_client = OpenAIClient()\n"]
    assert "default_llm_client()" in new and "NoExtractionClient()" not in new
