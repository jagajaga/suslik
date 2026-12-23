# SPDX-License-Identifier: AGPL-3.0-only
"""Several graph feeders at once (feeder-incremental.sh / whatsapp-graph-incremental.sh lanes).

What must hold for the owner while 3-6 feeders write the graph side by side:
- no chat is fed by two feeders at once (one feeder per namespace), and a chat another lane finished is not fed
  again (its watermark is re-read under the namespace lock): no duplicate episodes;
- no feeder overwrites another's progress in the shared watermark file (merge per chat key);
- the lanes cover every chat, starting far apart;
- a graph write conflict between two feeders is retried, and never stores an episode twice;
- a feeder asked to stop does so between days, with every finished day committed;
- the WhatsApp daily cost cap holds for all lanes together, and only for a paid API: on the Claude subscription
  the dollar guard never stops a run (its share cap is the limit);
- the host-wide feeder slots cap how many run at once, and a pass waits while the host is short of memory.
"""
import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timezone

import pytest

import feeder
import whatsapp_feeder as W

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import feeder_budget as B  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
GUARD = os.path.join(ROOT, "scripts", "feeder-guard.sh")


@pytest.mark.parametrize("path", [
    "feeder-incremental.sh", "gmail-incremental.sh", "whatsapp-graph-incremental.sh",
    "maps-graph-incremental.sh", "meetings-incremental.sh", "notes-incremental.sh",
    "scripts/extension-feed.sh",
])
def test_imports_require_the_configured_provider(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as script:
        text = script.read()
    assert "${GRAPH_LLM_PROVIDER:?" in text
    assert "deepseek" not in text.lower()


def _chat(root, dirname, chat_id, days):
    d = root / dirname
    d.mkdir(parents=True, exist_ok=True)
    blocks = "".join(f"**{day} 12:00 · Alex Example**\nnews from {dirname} on {day}\n\n" for day in reversed(days))
    (d / f"{dirname}.md").write_text(
        f'---\ntags: [telegram]\naliases: ["{dirname}"]\nchat_id: {chat_id}\n---\n\n# {dirname}\n\n'
        f"> Telegram · private · {len(days)} messages · newest first\n\n{blocks}", encoding="utf-8")


class FakeSink:
    def __init__(self, on_add=None):
        self.calls = []
        self.on_add = on_add

    def add(self, name, body, source_description, reference_time, group_id):
        self.calls.append({"name": name, "body": body, "group_id": group_id})
        if self.on_add:
            self.on_add(self, name)

    def close(self):
        pass


def _env(tmp_path, **kw):
    env = {"TELEGRAM_DIR": str(tmp_path / "tg"), "STATE_FILE": str(tmp_path / "state" / "feeder-state.json"),
           "FEEDER_WATERMARK_MODE": "daykey"}
    env.update(kw)
    return env


# --------------------------- the shared watermark file ---------------------------

def test_two_feeders_saving_different_chats_both_keep_their_progress(tmp_path):
    path = tmp_path / "feeder-state.json"
    feeder.save_state(path, {"a": {"v": 2, "days": ["2026-01-01"]}, "b": {"v": 2, "days": []}})
    lane1, lane2 = feeder.load_state(path), feeder.load_state(path)        # both loaded the same file
    lane1["a"] = {"v": 2, "days": ["2026-01-01", "2026-01-02"]}
    lane2["b"] = {"v": 2, "days": ["2026-03-03"]}
    feeder.save_state(path, lane1, keys=["a"])
    feeder.save_state(path, lane2, keys=["b"])                              # must not undo lane 1's day
    disk = feeder.load_state(path)
    assert disk["a"]["days"] == ["2026-01-01", "2026-01-02"]
    assert disk["b"]["days"] == ["2026-03-03"]


def test_concurrent_keyed_saves_lose_nothing(tmp_path):
    path = tmp_path / "feeder-state.json"
    feeder.save_state(path, {})

    def writer(n):
        mine = feeder.load_state(path)
        for j in range(25):
            mine[f"chat{n}-{j}"] = {"v": 2, "days": [f"2026-01-{j + 1:02d}"]}
            feeder.save_state(path, mine, keys=[f"chat{n}-{j}"])

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(feeder.load_state(path)) == 100
    assert not list(tmp_path.glob("*.tmp"))


# --------------------------- lanes: partition + one feeder per namespace ---------------------------

def test_lanes_start_far_apart_and_each_covers_every_chat():
    chats = [f"c{i}" for i in range(10)]
    orders = [feeder.lane_order(chats, (i, 3)) for i in (1, 2, 3)]
    assert [o[0] for o in orders] == ["c0", "c3", "c6"]
    for o in orders:
        assert sorted(o) == chats                   # nothing dropped or doubled
    assert feeder.lane_order(chats, None) == chats


@pytest.mark.parametrize("bad", ["0/3", "4/3", "x", "1/0", "2-3"])
def test_lane_must_be_i_of_k(bad):
    with pytest.raises(ValueError):
        feeder.parse_lane(bad)


def test_lanes_refuse_one_shared_namespace(tmp_path, capsys):
    _chat(tmp_path / "tg", "Anna", 100000001, ["2026-01-01"])
    fs = FakeSink()
    rc = feeder.main(["--all"], env=_env(tmp_path, FEEDER_LANE="1/3"), sink=fs)    # not grounded
    assert rc == 2 and fs.calls == []
    assert "FEEDER_GROUNDED" in capsys.readouterr().err


def _grounded(monkeypatch):
    monkeypatch.setattr(feeder, "load_roster", lambda env: {})
    monkeypatch.setattr(feeder, "ground_chat",
                        lambda doc, roster, self_name=None: (f"tg_{doc.chat_id}", "", doc.messages, "1:1"))


def test_a_chat_another_feeder_holds_is_left_to_it(tmp_path, monkeypatch, capsys):
    _grounded(monkeypatch)
    _chat(tmp_path / "tg", "Anna", 100000001, ["2026-01-01", "2026-01-02"])
    _chat(tmp_path / "tg", "Boris", 100000002, ["2026-01-01"])
    env = _env(tmp_path, FEEDER_LANE="1/2")
    other = feeder.namespace_lock(tmp_path / "state" / "locks", "tg_100000001")   # another lane is on Anna
    assert other is not None
    fs = FakeSink()
    assert feeder.main(["--all"], env=env, sink=fs) == 0
    assert {c["group_id"] for c in fs.calls} == {"tg_100000002"}
    assert "100000001" not in feeder.load_state(env["STATE_FILE"])
    assert "1 chat(s) busy in another feeder" in capsys.readouterr().out
    other.release()
    fs2 = FakeSink()                                                     # once free, the next pass feeds it
    assert feeder.main(["--all"], env=env, sink=fs2) == 0
    assert [c["group_id"] for c in fs2.calls] == ["tg_100000001", "tg_100000001"]


def test_a_chat_another_lane_finished_meanwhile_is_not_fed_again(tmp_path, monkeypatch):
    # This run loaded the state before lane 2 fed Boris; by the time it reaches Boris, his days are done.
    _grounded(monkeypatch)
    _chat(tmp_path / "tg", "Anna", 100000001, ["2026-01-01"])
    _chat(tmp_path / "tg", "Boris", 100000002, ["2026-01-01", "2026-01-02"])
    env = _env(tmp_path)

    def lane2_feeds_boris(sink, name):
        if "Anna" in name:
            st = feeder.load_state(env["STATE_FILE"])
            st["100000002"] = {"v": 2, "days": ["2026-01-01", "2026-01-02"]}
            feeder.save_state(env["STATE_FILE"], st, keys=["100000002"])

    fs = FakeSink(on_add=lane2_feeds_boris)
    assert feeder.main(["--all"], env=env, sink=fs) == 0
    assert [c["group_id"] for c in fs.calls] == ["tg_100000001"]          # Boris not sent twice
    st = feeder.load_state(env["STATE_FILE"])
    assert st["100000001"]["days"] == ["2026-01-01"] and len(st["100000002"]["days"]) == 2


def test_the_namespace_lock_is_released_after_the_run(tmp_path, monkeypatch):
    _grounded(monkeypatch)
    _chat(tmp_path / "tg", "Anna", 100000001, ["2026-01-01"])
    env = _env(tmp_path)
    assert feeder.main(["--all"], env=env, sink=FakeSink()) == 0
    lk = feeder.namespace_lock(tmp_path / "state" / "locks", "tg_100000001")
    assert lk is not None
    lk.release()


# --------------------------- graph write conflicts ---------------------------

class TransientError(Exception):          # the Bolt driver's class name for Memgraph's conflict error
    code = "Memgraph.TransientError.MemgraphError.MemgraphError"


def _ep(name="Telegram · Anna · 2026-01-01"):
    return feeder.Episode(name=name, body="b", source_description="sd",
                          reference_time=datetime(2026, 1, 1, tzinfo=timezone.utc), ref_ts=1, day="2026-01-01")


class ConflictSink:
    def __init__(self, conflicts, in_graph_after=None, error=None):
        self.conflicts, self.adds, self.in_graph_after, self.error = conflicts, 0, in_graph_after, error

    def add(self, *a, **k):
        self.adds += 1
        if self.adds <= self.conflicts:
            raise self.error or TransientError("Cannot resolve conflicting transactions. Retry this transaction")

    def episode_exists(self, name, group_id, body):
        return self.in_graph_after is not None and self.adds >= self.in_graph_after


def test_a_write_conflict_is_retried_with_backoff():
    sink, waits = ConflictSink(conflicts=2), []
    assert feeder._attempt_episode(sink, _ep(), "tg_1", (TimeoutError,), retries=4, sleep=waits.append) == "ok"
    assert sink.adds == 3 and len(waits) == 2 and waits[1] > waits[0] - 3


def test_a_conflict_retry_never_stores_the_episode_twice():
    sink = ConflictSink(conflicts=1, in_graph_after=1)          # the failed write did land after all
    assert feeder._attempt_episode(sink, _ep(), "tg_1", (TimeoutError,), retries=4, sleep=lambda s: None) == "ok"
    assert sink.adds == 1


def test_conflicts_past_the_retries_defer_the_day_and_other_errors_are_not_retried():
    sink = ConflictSink(conflicts=10)
    assert feeder._attempt_episode(sink, _ep(), "tg_1", (TimeoutError,), retries=2, sleep=lambda s: None) == "transient"
    assert sink.adds == 3
    other = ConflictSink(conflicts=1, error=ValueError("bad JSON from the LLM"))
    assert feeder._attempt_episode(other, _ep(), "tg_1", (TimeoutError,), retries=4, sleep=lambda s: None) == "transient"
    assert other.adds == 1


def test_a_wrapped_conflict_is_recognised():
    try:
        try:
            raise TransientError("Cannot resolve conflicting transactions")
        except TransientError as inner:
            raise RuntimeError("add_episode failed") from inner
    except RuntimeError as exc:
        assert feeder.is_graph_conflict(exc)
    assert not feeder.is_graph_conflict(ValueError("x"))


class ClientError(Exception):
    code = "Memgraph.ClientError.MemgraphError.MemgraphError"


def test_a_vector_search_hit_on_another_feeders_unfinished_entity_is_retried():
    # the HNSW index spans all namespaces and is not transactional (seen live with 3 lanes)
    err = ClientError("{message: Trying to get a property from an object that doesn't exist.}")
    sink = ConflictSink(conflicts=1, error=err)
    assert feeder._attempt_episode(sink, _ep(), "tg_1", (TimeoutError,), retries=4, sleep=lambda s: None) == "ok"
    assert sink.adds == 2
    assert not feeder.is_graph_conflict(ClientError("Invalid input 'MATC'"))


def test_the_visibility_race_is_retried_per_query_not_per_episode():
    import asyncio

    class Driver:
        calls = 0

        async def execute_query(self, q, **kw):
            Driver.calls += 1
            if Driver.calls < 3:
                raise ClientError("Trying to get a property from an object that doesn't exist.")
            return "rows"

    d = feeder.retry_visibility_race(Driver(), pause=0)
    assert asyncio.run(d.execute_query("CALL vector_search.search(...)")) == "rows" and Driver.calls == 3

    class Broken(Driver):
        async def execute_query(self, q, **kw):
            Driver.calls += 1
            raise ClientError("Invalid input 'MATC'")

    Driver.calls = 0
    with pytest.raises(ClientError):
        asyncio.run(feeder.retry_visibility_race(Broken(), pause=0).execute_query("MATC"))
    assert Driver.calls == 1                                  # other errors are not retried


# --------------------------- graceful stop between days ---------------------------

def test_a_stop_takes_effect_between_days_with_finished_days_committed(tmp_path, monkeypatch, capsys):
    _grounded(monkeypatch)
    _chat(tmp_path / "tg", "Anna", 100000001, ["2026-01-01", "2026-01-02", "2026-01-03"])
    stop = tmp_path / "stop"
    env = _env(tmp_path, FEEDER_STOP_FILE=str(stop))
    fs = FakeSink(on_add=lambda sink, name: stop.write_text("x"))       # asked to stop during day 1
    assert feeder.main(["--all"], env=env, sink=fs) == 0
    assert len(fs.calls) == 1
    assert feeder.load_state(env["STATE_FILE"])["100000001"]["days"] == ["2026-01-01"]
    out = capsys.readouterr().out
    assert "stopped early, more to send" in out and not out.splitlines()[-1].startswith("done: 0 ")


def test_stop_at_deadline():
    assert feeder.stop_requested({"FEEDER_STOP_AT": "100"}, now=100)
    assert not feeder.stop_requested({"FEEDER_STOP_AT": "100"}, now=99)
    assert not feeder.stop_requested({})


# --------------------------- WhatsApp lanes ---------------------------

def _wa(tmp_path):
    wa = tmp_path / "wa"
    for folder, phone in (("Anna", "79990000001"), ("Boris", "79990000002")):
        d = wa / folder
        d.mkdir(parents=True)
        (d / f"{folder}.md").write_text(
            f'---\ntags: [whatsapp]\naliases: ["{folder}"]\nchat_id: {phone}\n---\n\n# {folder}\n\n'
            f"> WhatsApp · private · 1 messages · oldest first\n\n"
            f"**2026-10-02 10:00 · {folder}**  \nвстречаемся в субботу на даче у озера\n\n", encoding="utf-8")
    (tmp_path / "meta.json").write_text(json.dumps({"groups": {}, "phones": {}}), encoding="utf-8")
    return dict(FEEDER_SELF_NAME="Owner Example", WHATSAPP_DIR=str(wa),
                WA_STATE_FILE=str(tmp_path / "state" / "wa.json"), WA_META=str(tmp_path / "meta.json"))


def test_whatsapp_lane_leaves_a_held_chat_and_keeps_the_others_progress(tmp_path, capsys):
    env = _wa(tmp_path)
    feeder.save_state(env["WA_STATE_FILE"], {"someone-else": {"v": 2, "days": ["2020-01-01"]}})
    other = feeder.namespace_lock(tmp_path / "state" / "locks", "wa_79990000001")

    def lane1_commits_meanwhile(sink, name):          # lane 1 finishes a day of its own chat during our pass
        st = feeder.load_state(env["WA_STATE_FILE"])
        st["lane-1-chat"] = {"v": 2, "days": ["2026-10-01"]}
        feeder.save_state(env["WA_STATE_FILE"], st, keys=["lane-1-chat"])

    fs = FakeSink(on_add=lane1_commits_meanwhile)
    assert W.main(["--all"], env=dict(env, FEEDER_LANE="2/3"), sink=fs) == 0
    other.release()
    assert [c["group_id"] for c in fs.calls] == ["wa_79990000002"]
    st = feeder.load_state(env["WA_STATE_FILE"])
    assert set(st) == {"someone-else", "lane-1-chat", "79990000002"}
    assert "busy in another feeder" in capsys.readouterr().out


# --------------------------- the daily cost cap across lanes ---------------------------

def test_lanes_together_never_reserve_past_the_daily_cap(tmp_path):
    ledger = tmp_path / "spent.json"
    grants = []

    def lane():
        for _ in range(10):
            g = B.reserve(ledger, "2026-11-19", cap=5.0, want=1.2)
            if not g:
                return
            grants.append(g)
            B.settle(ledger, "2026-11-19", reserved=g, spent=g)       # spent it all

    threads = [threading.Thread(target=lane) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert round(sum(grants), 2) <= 5.0
    assert B.reserve(ledger, "2026-11-19", cap=5.0, want=1.2) == 0
    assert B.reserve(ledger, "2026-11-20", cap=5.0, want=1.2) == 1.2          # the next daily run starts over


def test_open_reservations_count_against_the_cap(tmp_path):
    ledger = tmp_path / "spent.json"
    assert B.reserve(ledger, "w", cap=1.0, want=0.6) == 0.6
    assert B.reserve(ledger, "w", cap=1.0, want=0.6) == 0.4      # only what lane 1 has not reserved
    assert B.reserve(ledger, "w", cap=1.0, want=0.6) == 0
    B.settle(ledger, "w", reserved=0.6, spent=0.1)                # lane 1 spent less: the rest is free again
    assert B.reserve(ledger, "w", cap=1.0, want=0.6) == 0.5


def test_a_pass_that_died_counts_its_whole_reservation(tmp_path):
    ledger = tmp_path / "spent.json"
    g = B.reserve(ledger, "w", cap=1.0, want=0.6)
    B.settle(ledger, "w", reserved=g, spent=None)
    assert json.loads(ledger.read_text())["spent"] == 0.6


# --------------------------- host-wide slots + memory ---------------------------

def _bash(script, cwd, env=None, timeout=30):
    e = dict(os.environ, **(env or {}))
    return subprocess.run(["bash", "-c", f". {GUARD}\n{script}"], cwd=cwd, env=e, capture_output=True,
                          text=True, timeout=timeout)


def test_slots_cap_how_many_feeders_run_at_once(tmp_path):
    holders = [subprocess.Popen(["bash", "-c", f". {GUARD}; feeder_slot_acquire 5 && echo got $FEEDER_SLOT && exec sleep 8"],
                                cwd=tmp_path, env=dict(os.environ, FEEDER_MAX_CONCURRENT="2"),
                                stdout=subprocess.PIPE, text=True) for _ in range(2)]
    first = sorted(h.stdout.readline().strip() for h in holders)
    assert first == ["got 1", "got 2"]
    third = _bash("feeder_slot_acquire 1 && echo got || echo none", tmp_path,
                  {"FEEDER_MAX_CONCURRENT": "2", "FEEDER_SLOT_POLL_S": "1"})
    assert third.stdout.strip() == "none"
    for h in holders:
        h.kill()
        h.wait()
    again = _bash("feeder_slot_acquire 0 && echo got $FEEDER_SLOT; feeder_slot_release; "
                  "feeder_slot_acquire 0 && echo got $FEEDER_SLOT", tmp_path,
                  {"FEEDER_MAX_CONCURRENT": "2", "FEEDER_SLOT_POLL_S": "0.1"})
    assert again.stdout.split() == ["got", "1", "got", "1"]          # released slots are free again


WAIT_THEN_GET = """\
probe() { exec 7>.feeder-slots/slot-1.lock; command flock -n 7; echo $?; }  # only in $(...): 1 = held, 0 = free
flock() { command flock "$@"; local rc=$?; echo "flock $rc"; return $rc; }
sleep() {  # the retry's sleep: the only place that lets the holder go
  [ $((++sleeps)) = 1 ] || { echo "slept again"; exit 9; }
  echo "sleep $1, slot $(probe)"
  echo go >&"${HOLDER[1]}" || exit 9
  wait "$holder"; local rc=$?
  echo "holder $rc, slot $(probe)"
}
coproc HOLDER { exec timeout -s KILL 15 bash -c '. "$GUARD"
  feeder_slot_acquire 0 && echo "got $FEEDER_SLOT" && read -r -t 10 && [ "$REPLY" = go ]'; }
holder=$!
read -r -t 10 line <&"${HOLDER[0]}" && echo "holder $line" || exit 9
feeder_slot_acquire 600 && echo "got $FEEDER_SLOT" && feeder_slot_release &&
  feeder_slot_acquire 0 && echo "got $FEEDER_SLOT"
"""


def test_a_waiting_feeder_gets_the_slot_once_it_is_freed(tmp_path):
    """The waiter must find the one slot busy and reach its retry's sleep before the holder may leave: a stand-in
    sleep() lets it go and waits for it, so the order never depends on timing. flock() prints what each try found."""
    r = _bash(WAIT_THEN_GET, tmp_path, {"GUARD": GUARD, "FEEDER_MAX_CONCURRENT": "1", "FEEDER_SLOT_POLL_S": "0.1"})
    assert (r.returncode, r.stdout.splitlines()) == (0, [
        "holder got 1", "flock 1", "sleep 0.1, slot 1",         # found busy, then the retry's sleep
        "holder 0, slot 0",                                     # told to leave, gone, and nothing kept the slot
        "flock 0", "got 1", "flock 0", "got 1"]), r.stderr      # the retry got it, released it, and got it again


def _proc(tmp_path, avail_kb, load="1.00", swapin=(100, 100), psi60="0.00", total_kb=32000000):
    p = tmp_path / "proc"
    (p / "pressure").mkdir(parents=True, exist_ok=True)
    (p / "pressure" / "memory").write_text(f"some avg10=1.00 avg60={psi60} avg300=1.00 total=1\n"
                                           "full avg10=0.00 avg60=0.00 avg300=0.00 total=1\n")
    (p / "meminfo").write_text(f"MemTotal: {total_kb} kB\nMemAvailable: {avail_kb} kB\n")
    (p / "loadavg").write_text(f"{load} 1.00 1.00 1/100 1\n")
    (p / "vmstat").write_text(f"pswpin {swapin[0]}\npswpout 0\n")
    return p


def test_a_pass_waits_while_the_host_is_short_of_memory(tmp_path):
    env = {"FEEDER_PROC": str(_proc(tmp_path, 2_000_000)), "FEEDER_SWAP_SAMPLE_S": "0.1", "FEEDER_MAX_LOAD": "32"}
    r = _bash('feeder_resources_ok && echo ok || echo "wait: $FEEDER_RESOURCES_WHY"', tmp_path, env)
    assert r.stdout.startswith("wait: only 1953 MB available")
    env["FEEDER_PROC"] = str(_proc(tmp_path, 8_000_000))
    assert _bash("feeder_resources_ok && echo ok", tmp_path, env).stdout.strip() == "ok"
    env["FEEDER_PROC"] = str(_proc(tmp_path, 8_000_000, psi60="39.49"))     # cache evicted, MemAvailable fine
    assert "memory pressure 39%" in _bash('feeder_resources_ok || echo "$FEEDER_RESOURCES_WHY"', tmp_path, env).stdout
    env["FEEDER_PROC"] = str(_proc(tmp_path, 8_000_000, load="40.0"))
    assert "load 40" in _bash('feeder_resources_ok || echo "$FEEDER_RESOURCES_WHY"', tmp_path, env).stdout
    r = _bash("feeder_wait_resources 1 && echo ok || echo gave-up", tmp_path,
              dict(env, FEEDER_RESOURCES_POLL_S="0.2"))
    assert r.stdout.strip() == "gave-up"



def test_a_small_server_needs_a_quarter_of_its_memory_free_not_3_gb(tmp_path):
    """A 4 GB server runs the whole stack with about 1.2 GB available (setup-e2e, 2026-11-28): with a fixed 3 GB the
    feeders waited for ever there and nothing a source or a connector had ever reached memory."""
    env = {"FEEDER_SWAP_SAMPLE_S": "0.1", "FEEDER_MAX_LOAD": "32"}
    check = 'feeder_resources_ok && echo ok || echo "wait: $FEEDER_RESOURCES_WHY"'
    small = dict(env, FEEDER_PROC=str(_proc(tmp_path, 1_293_000, total_kb=3_905_000)))      # ~1263 of ~3813 MB
    assert _bash(check, tmp_path, small).stdout.strip() == "ok"
    tight = dict(env, FEEDER_PROC=str(_proc(tmp_path, 700_000, total_kb=3_905_000)))
    assert _bash(check, tmp_path, tight).stdout.startswith("wait: only 683 MB available (need 953)")
    big = dict(env, FEEDER_PROC=str(_proc(tmp_path, 2_000_000)))                            # 32 GB: still 3 GB
    assert "(need 3072)" in _bash(check, tmp_path, big).stdout
    assert _bash(check, tmp_path, dict(small, FEEDER_MIN_AVAIL_MB="2048")).stdout.startswith("wait:")   # setting wins


# The lane script, run for real with docker stubbed (bash functions win over PATH, and the script sets its own
# PATH). The ledger is already at the cap, as on 2026-11-25 when the $40 guard stopped the lanes at a 0.09 share.
_STUBS = r"""
docker-compose() { echo "$*" >> "$CALLS"; echo 'done: 3 episode(s) ingested (0 skipped), estimated $0.06'; }
docker() { :; }
timeout() { shift; "$@"; }
sleep() { :; }
export -f docker-compose docker timeout sleep
"""


def _wa_run(tmp_path, provider):
    import shutil
    from datetime import date
    root = tmp_path / "repo"
    for d in ("config", "scripts", "graphiti-feeder", "whatsapp-importer/data", "data/whatsapp-graph"):
        (root / d).mkdir(parents=True)
    shutil.copy(os.path.join(ROOT, "whatsapp-graph-incremental.sh"), root)
    for f in ("feeder-guard.sh", "feeder_budget.py"):
        shutil.copy(os.path.join(ROOT, "scripts", f), root / "scripts")
    (root / "config" / "instance_settings.sh").write_text("")
    stack = root / "scripts" / "stack"              # the stack's compose entry point (it has the whatsapp-feeder)
    stack.write_text("#!/bin/sh\necho \"$*\" >> \"$CALLS\"\necho 'done: 3 episode(s) ingested (0 skipped), estimated $0.06'\n")
    stack.chmod(0o755)
    (root / "graphiti-feeder" / "whatsapp_feeder.py").write_text(
        "import sys\nopen(sys.argv[sys.argv.index('--write-meta') + 1], 'w').write('{}')\n")
    (root / "graphiti-feeder" / "subscription_cap.py").write_text(
        "print('feeders 0.09 of 0.20 this week; total 0.50')\n")                   # exit 0: not paused
    (root / "data" / "whatsapp-graph" / "spent.json").write_text(
        json.dumps({"window": date.today().isoformat(), "spent": 40.0, "reserved": 0.0}))
    calls = tmp_path / "calls"
    env = dict(os.environ, GRAPH_LLM_PROVIDER=provider, WA_GRAPH_DAILY_MAX_COST="40", WA_LANES="1",
               CALLS=str(calls), FEEDER_PROC=str(_proc(tmp_path, 8_000_000)), FEEDER_MAX_LOAD="1000",
               FEEDER_SWAP_SAMPLE_S="0")
    r = subprocess.run(["bash", "-c", _STUBS + f"bash {root}/whatsapp-graph-incremental.sh"], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    made = calls.read_text().splitlines() if calls.exists() else []
    # the passes; the run's last call is the dry run that counts what is left for the memory import's status
    assert made and made[-1].endswith("whatsapp-feeder --all --dry-run")
    return (root / "whatsapp-graph.log").read_text(), made[:-1]


def test_the_dollar_guard_never_stops_the_whatsapp_lanes_on_the_subscription(tmp_path):
    log, calls = _wa_run(tmp_path, "claude-subscription")
    assert "cost guard" not in log
    assert len(calls) == 1 and "whatsapp-feeder --all" in calls[0]
    assert "--max-cost" not in calls[0]                    # no dollar limit inside the pass either
    assert "lane 1 caught up" in log


@pytest.mark.parametrize("provider", ["openai", "deepseek", "anthropic"])
def test_the_dollar_guard_still_stops_a_paid_api(tmp_path, provider):
    log, calls = _wa_run(tmp_path, provider)
    assert "lane 1 stop: daily cost guard $40 reached" in log
    assert calls == []


def test_only_the_subscription_escapes_the_dollar_caps(tmp_path):
    out = _bash('for p in claude-subscription " Claude-Subscription" openai deepseek anthropic ""; do '
                'feeder_dollar_capped "$p" && echo capped || echo free; done', tmp_path,
                {"GRAPH_LLM_PROVIDER": "claude-subscription"})
    assert out.stdout.split() == ["free", "free", "capped", "capped", "capped", "free"]   # "" = GRAPH_LLM_PROVIDER


def test_recent_telegram_chats_share_the_first_pass_and_resume_history(tmp_path, monkeypatch):
    today = datetime.now(timezone.utc).date().isoformat()
    old = "2001-01-01"
    monkeypatch.setattr(feeder.settings, "rules", lambda name: {"graph_namespaces": ["tg_100000003"]})
    monkeypatch.setattr(feeder, "load_roster", lambda env: {})
    root = tmp_path / "tg"
    _chat(root, "Anna", 100000001, [old, today])
    _chat(root, "Team", 100000002, [old, today])
    note = root / "Team/Team.md"
    note.write_text(note.read_text().replace("Telegram · private", "Telegram · group"))
    _chat(root, "Zed", 100000003, [old, today])
    env = _env(tmp_path)
    fs = FakeSink()
    assert feeder.main(["--all", "--max-episodes", "3"], env=env, sink=fs) == 0
    assert [c["group_id"] for c in fs.calls] == ["tg_100000003", "tgchat_100000002", "tg_100000001"]
    assert all(c["name"].endswith(today) for c in fs.calls)
    fs = FakeSink()
    assert feeder.main(["--all"], env=env, sink=fs) == 0
    assert len(fs.calls) == 3 and all(c["name"].endswith(old) for c in fs.calls)
    assert all(len(entry["days"]) == 2 for entry in feeder.load_state(env["STATE_FILE"]).values())


def test_recent_day_is_not_replayed_during_backfill_after_a_failed_request(tmp_path, monkeypatch):
    today = datetime.now(timezone.utc).date().isoformat()
    _chat(tmp_path / "tg", "Anna", 100000001, ["2001-01-01", today])
    monkeypatch.setattr(feeder, "_attempt_episode", lambda *args: calls.append(args[1].day) or "transient")
    monkeypatch.setattr(feeder.time, "sleep", lambda _: None)
    calls = []
    env = _env(tmp_path)
    assert feeder.main(["--all", "--since", today], env=env, sink=FakeSink()) == 0
    assert calls == [today]
    assert not feeder.load_state(env["STATE_FILE"])
    assert feeder.main(["--all", "--until", "2001-01-01"], env=env, sink=FakeSink()) == 0
    assert calls == [today, "2001-01-01"]


def _busy_assistant(tmp_path, monkeypatch):
    _grounded(monkeypatch)
    monkeypatch.setattr(feeder.settings, "rules", lambda name: {"graph_namespaces": ["tg_100000003"]})
    monkeypatch.setattr(feeder, "subscription_paused", lambda env: None)
    root = tmp_path / "tg"
    day = "2026-01-02"
    _chat(root, "Assistant", 100000003, [day])
    path = root / "Assistant/Assistant.md"
    blocks = "".join(f"**{day} 12:{i:02} · Alex Example**\nmessage {i}\n\n" for i in range(10, -1, -1))
    path.write_text(path.read_text().split("**")[0] + blocks)
    return _env(tmp_path, FEEDER_LLM_PROVIDER="gateway")


def test_assistant_split_day_resumes_each_grant_without_replaying_or_losing_messages(tmp_path, monkeypatch, capsys):
    env = _busy_assistant(tmp_path, monkeypatch)
    fs = FakeSink()
    fs.episode_exists = lambda name, gid, body: {"name": name, "group_id": gid, "body": body} in fs.calls
    assert feeder.main(["--all", "--dry-run"], env=env, sink=fs) == 0
    assert "done: 3 episode(s)" in capsys.readouterr().out
    for attempt in range(1, 4):
        assert feeder.main(["--all", "--max-episodes", "1"], env=env, sink=fs) == 0
        assert len(fs.calls) == attempt
        assert "done: 1 episode(s) ingested" in capsys.readouterr().out
        state = feeder.load_state(env["STATE_FILE"])
        assert feeder.load_dayset(state, "100000003") == (set() if attempt < 3 else {"2026-01-02"})
    assert [len(c["body"].splitlines()) for c in fs.calls] == [5, 5, 1]
    assert [line.split(": message ")[1] for c in fs.calls for line in c["body"].splitlines()] == [
        str(i) for i in range(11)]
    assert feeder.main(["--all"], env=env, sink=fs) == 0
    assert len(fs.calls) == 3


@pytest.mark.parametrize("provider,own,max_msgs,n", [
    ("gateway", True, 4, 3),
    ("gateway", False, 50, 1),
    ("anthropic", True, 50, 1),
])
def test_assistant_batches_respect_the_model_namespace_and_smaller_limits(
        tmp_path, monkeypatch, provider, own, max_msgs, n):
    env = _busy_assistant(tmp_path, monkeypatch)
    env.update(FEEDER_LLM_PROVIDER=provider, FEEDER_MAX_MSGS=str(max_msgs))
    if not own:
        monkeypatch.setattr(feeder.settings, "rules", lambda name: {"graph_namespaces": ["tg_100000004"]})
    fs = FakeSink()
    assert feeder.main(["--all"], env=env, sink=fs) == 0
    assert len(fs.calls) == n
    assert all(len(call["body"].splitlines()) <= max_msgs for call in fs.calls)


def test_gateway_assistant_history_keeps_only_the_last_2500_characters_in_whole_episodes(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(feeder.settings, "rules", lambda name: {"graph_namespaces": ["tg_100000003"]})
    rows = [SimpleNamespace(valid_at=i, content="x" * size) for i, size in enumerate((1, 500, 2_000))]
    assert feeder._gateway_history(rows, group_ids=["tg_100000003"]) == rows[1:]
    assert feeder._gateway_history(rows, group_ids=["tg_100000004"]) is rows


def test_split_day_failure_does_not_spend_the_same_grant_again(tmp_path, monkeypatch):
    env = _busy_assistant(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(feeder, "_attempt_episode", lambda *args: calls.append(args[1].name) or "transient")
    monkeypatch.setattr(feeder.time, "sleep", lambda _: None)
    assert feeder.main(["--all", "--max-episodes", "1"], env=env, sink=FakeSink()) == 0
    assert len(calls) == 1
    assert not feeder.load_state(env["STATE_FILE"])
