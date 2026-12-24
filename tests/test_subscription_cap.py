# SPDX-License-Identifier: AGPL-3.0-only
"""The graph feeders on the owner's Claude subscription, capped (graphiti-feeder/subscription_cap.py,
subscription_llm.py).

What must hold for the owner:
- the feeders use at most SUBSCRIPTION_FEEDER_SHARE_7D (0.20) of the week themselves: their share is the rise of
  the weekly utilization between their own answers while they are active, never what the bot used while they
  were idle; under the cap they go on, at it they stop until the weekly reset, and a new week starts a fresh share;
- whatever their share, they stop at SUBSCRIPTION_HARD_STOP (0.95) of the week or when the subscription's status
  is a rejection, so the owner is never locked out; `allowed_warning` (reported from about 0.75 of the week) is
  not a rejection, so they still get their 0.20;
- a 429 stops every feeder until the reset it names: no call is made before it (no retry storm);
- every process and lane shares one state;
- a paused feeder stops between days with nothing lost, and its lanes start no new pass.
"""
import asyncio
import json
import multiprocessing
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

import feeder
import subscription_cap as C

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import subscription_llm as L

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WEEK_END = 1_795_629_600
NEXT_WEEK_END = WEEK_END + 7 * 86400


def hdr(util, reset=WEEK_END, status="allowed", **extra):
    h = {C.H_UTIL: f"{util:.2f}", C.H_RESET: str(reset), C.H_STATUS: status}
    h.update(extra)
    return h


class Clock:
    def __init__(self, t=WEEK_END - 9 * 3600):
        self.t = t

    def __call__(self):
        return self.t


def cap(tmp_path, clock=None, **env):
    env = {"SUBSCRIPTION_CAP_STATE": str(tmp_path / "subcap" / "state.json"), **env}
    logs = []
    return C.Cap(C.Config(env), clock=clock or Clock(), log=logs.append), logs


# --------------------------- attribution ---------------------------

def test_rises_between_active_feeder_answers_are_the_feeders_share(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.64))                                  # first answer: the baseline, nothing charged
    for util in (0.64, 0.65, 0.65, 0.67):
        clock.t += 20
        c.record(hdr(util))
    st = c.state()
    assert st["baseline"] == 0.64 and st["share"] == pytest.approx(0.03) and st["total"] == 0.67


def test_what_the_bot_used_while_the_feeders_were_idle_is_not_theirs(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.64))
    clock.t += 20
    c.record(hdr(0.65))                                  # feeders active: charged
    clock.t += 3600                                      # feeders idle for an hour; the bot moved it to 0.80
    c.record(hdr(0.80))
    clock.t += 20
    c.record(hdr(0.81))
    assert c.state()["share"] == pytest.approx(0.02)


def test_a_falling_reading_charges_nothing_and_coming_back_is_not_new_use(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.30))
    clock.t += 10
    c.record(hdr(0.29))
    clock.t += 10
    c.record(hdr(0.30))
    assert c.state()["share"] == 0
    clock.t += 10
    c.record(hdr(0.31))
    assert c.state()["share"] == pytest.approx(0.01)


def test_a_flickering_reading_does_not_inflate_the_share(tmp_path):
    """Live, 2026-11-25 evening: the reading went 0.01, 0.02, 0.01, 0.02, ... answer after answer, and every
    upward flick was counted (share 0.17 with the week at 0.02). Only a new high counts."""
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.00))
    for i in range(200):
        clock.t += 2
        c.record(hdr(0.01 if i % 2 else 0.02))
    st = c.state()
    assert st["share"] == pytest.approx(0.02) and st["peak_total"] == 0.02
    assert st["share"] <= st["peak_total"] - st["baseline"] + 1e-9
    # The bot takes the week to 0.10 while the feeders are idle; then they flicker around it again.
    clock.t += 3600
    c.record(hdr(0.10))
    for i in range(200):
        clock.t += 2
        c.record(hdr(0.09 if i % 2 else 0.10))
    st = c.state()
    assert st["share"] == pytest.approx(0.02) and st["peak_total"] == 0.10


def test_the_share_never_exceeds_the_weeks_rise(tmp_path):
    """An inflated share left by older code is cut back to the rise of the week since its baseline."""
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.00))
    st = c.state()
    st.update(share=0.17, peak_total=0.02)
    c._write(st)
    clock.t += 2
    c.record(hdr(0.01))
    assert c.state()["share"] == pytest.approx(0.02)
    c.check()                                            # 0.02 of 0.20: not paused


def test_rounded_readings_add_up_to_the_true_use_over_many_calls(tmp_path):
    """Each call moves the week by far less than the 0.01 the header shows; the summed charges must still
    follow the true rise (they telescope), not lose or multiply the rounding."""
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    true = 0.6412
    c.record(hdr(round(true, 2)))
    for _ in range(400):
        clock.t += 5
        true += 0.00037
        c.record(hdr(round(true, 2)))
    assert abs(c.state()["share"] - (true - 0.6412)) <= 0.01


# --------------------------- the cap ---------------------------

def test_below_the_cap_the_feeders_go_on(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.10))
    clock.t += 10
    c.record(hdr(0.29))
    assert c.state()["share"] == pytest.approx(0.19)
    c.check()                                            # no CapPaused
    assert c.paused() is None


def test_at_the_cap_the_feeders_wait_until_the_weekly_reset(tmp_path):
    clock = Clock()
    c, logs = cap(tmp_path, clock)
    c.record(hdr(0.10))
    clock.t += 10
    c.record(hdr(0.30))
    with pytest.raises(C.CapPaused) as e:
        c.check()
    assert e.value.until == WEEK_END
    assert any("paused" in m and "0.3" in m for m in logs)            # logged with the utilization
    clock.t = WEEK_END - 1
    with pytest.raises(C.CapPaused):
        c.check()
    clock.t = WEEK_END                                   # the week reset: the next answer re-bases
    c.check()


def test_the_cap_is_a_setting(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock, SUBSCRIPTION_FEEDER_SHARE_7D="0.05")
    c.record(hdr(0.10))
    clock.t += 10
    c.record(hdr(0.15))
    with pytest.raises(C.CapPaused):
        c.check()


def test_a_new_week_starts_a_fresh_share(tmp_path):
    clock = Clock()
    c, logs = cap(tmp_path, clock)
    c.record(hdr(0.10))
    clock.t += 10
    c.record(hdr(0.31))
    with pytest.raises(C.CapPaused):
        c.check()
    clock.t = WEEK_END + 60
    c.record(hdr(0.01, reset=NEXT_WEEK_END))
    st = c.state()
    assert st["window"] == NEXT_WEEK_END and st["share"] == 0 and st["baseline"] == 0.01
    c.check()
    assert any("resumed" in m for m in logs)


def test_an_episode_under_way_finishes_but_the_next_does_not_start(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.10))
    clock.t += 10
    c.record(hdr(0.30))
    c.check(share=False)                                 # a call inside the running episode
    with pytest.raises(C.CapPaused):
        c.check()                                        # the next episode


# --------------------------- hard stop, status, 429 ---------------------------

def test_hard_stop_whatever_the_feeders_share(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.95))                                  # the bot alone took the week there
    for share in (True, False):
        with pytest.raises(C.CapPaused) as e:
            c.check(share=share)
        assert "hard stop" in e.value.reason and e.value.until == WEEK_END


@pytest.mark.parametrize("status", ["rejected", "limited"])
def test_a_rejected_status_stops_them(tmp_path, status):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.40, status=status, **{C.H_UNIFIED_RESET: str(WEEK_END - 3600)}))
    for share in (True, False):
        with pytest.raises(C.CapPaused) as e:
            c.check(share=share)
        assert e.value.until == WEEK_END - 3600 and status in e.value.reason


def test_allowed_warning_is_allowed_up_to_their_share(tmp_path):
    """The subscription says allowed_warning from about 0.75 of the week. The owner: the feeders get their 0.20
    whatever anyone else used; only the share, the hard stop, a rejection or a 429 stops them."""
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    warn = {C.H_UNIFIED_RESET: str(WEEK_END - 3600)}
    c.record(hdr(0.75, status="allowed_warning", **warn))  # the bot took the week to 0.75
    for util in (0.80, 0.85, 0.90, 0.94):                  # the feeders' own 0.19, all under the warning
        clock.t += 60
        c.record(hdr(util, status="allowed_warning", **warn))
        c.check()
        c.check(share=False)
    assert c.state()["share"] == pytest.approx(0.19)
    clock.t += 60
    c.record(hdr(0.95, status="allowed_warning", **warn))
    with pytest.raises(C.CapPaused) as e:
        c.check(share=False)
    assert "hard stop" in e.value.reason


def test_allowed_warning_does_not_pause_with_a_small_share(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.76, status="allowed_warning"))
    c.check()
    st = c.state()
    line, paused = C.status_line(st, c.cfg, clock.t)
    assert not paused and "paused" not in line


@pytest.mark.parametrize("status,rejected", [
    ("allowed", False), ("allowed_warning", False), (None, False), ("", False),
    ("rejected", True), ("REJECTED", True), ("limited", True), ("rate_limited", True),
])
def test_is_rejected(status, rejected):
    assert C.is_rejected(status) is rejected


def test_a_429_backs_off_until_the_reset_it_names(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.40))
    c.record_429({C.H_UNIFIED_RESET: str(clock.t + 7200), "retry-after": "60"})
    clock.t += 3600
    with pytest.raises(C.CapPaused) as e:
        c.check(share=False)
    assert e.value.until == pytest.approx(clock.t + 3600)
    clock.t += 3600
    c.check(share=False)


def test_a_429_without_a_reset_uses_retry_after(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record_429({"retry-after": "120"})
    with pytest.raises(C.CapPaused):
        c.check(share=False)
    clock.t += 121
    c.check(share=False)


# --------------------------- the client ---------------------------

class FakeRaw:
    def __init__(self, headers):
        self.headers = headers

    def parse(self):
        return SimpleNamespace(content=[], usage=None)


class FakeAsyncClient:
    """AsyncAnthropic's messages.with_raw_response.create, recording what it was asked."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []
        self.inflight = self.peak = 0
        outer = self

        class Raw:
            async def create(self, **kw):
                outer.calls.append(kw)
                outer.inflight += 1
                outer.peak = max(outer.peak, outer.inflight)
                await asyncio.sleep(0.01)
                outer.inflight -= 1
                a = outer.answers.pop(0) if outer.answers else hdr(0.40)
                if isinstance(a, Exception):
                    raise a
                return FakeRaw(a)

        self.messages = SimpleNamespace(with_raw_response=Raw())


class Tokens:
    def token(self):
        return "sk-ant-oat01-test"


class RateLimited(Exception):
    """What anthropic.RateLimitError carries that the client reads: the status and the answer's headers."""
    status_code = 429

    def __init__(self, headers):
        super().__init__("rate limited")
        self.response = SimpleNamespace(headers=headers)


def rate_limited(headers):
    return RateLimited(headers)


def test_calls_carry_the_identity_block_and_feed_the_shared_cap(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    fake = FakeAsyncClient([hdr(0.40), hdr(0.41)])
    sub = L.SubscriptionAnthropic(Tokens(), c, make_client=lambda token: fake, extra_system=feeder.KEEP_LANGUAGE)
    for _ in range(2):
        asyncio.run(sub.messages.create(model="claude-haiku-5-5", system="extract", max_tokens=10, messages=[]))
    sys0 = fake.calls[0]["system"]
    assert [b["text"] for b in sys0] == [L.shared().IDENTITY, "extract", feeder.KEEP_LANGUAGE]
    assert c.state()["calls"] == 2 and c.state()["total"] == 0.41


class Refused(Exception):
    """anthropic.BadRequestError as the client reads it."""
    status_code = 400


FORCED = {"model": "m", "system": "s", "max_tokens": 1, "messages": [], "tools": [{"name": "Facts"}],
          "tool_choice": {"type": "tool", "name": "Facts", "disable_parallel_tool_use": True}}


def test_a_model_that_refuses_a_forced_tool_is_asked_for_it_instead(tmp_path):
    fake = FakeAsyncClient([Refused('tool_choice: type "tool" and "any" are not supported for this model.')])
    sub = L.SubscriptionAnthropic(Tokens(), cap(tmp_path)[0], make_client=lambda token: fake)
    for model in ("m", "m", "other"):
        asyncio.run(sub.messages.create(**{**FORCED, "model": model}))
    assert [(c["model"], c["tool_choice"]["type"]) for c in fake.calls] == [
        ("m", "tool"), ("m", "auto"), ("m", "auto"), ("other", "tool")], "refused once, then remembered for that model"
    asked = fake.calls[1]
    assert asked["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert "`Facts`" in asked["system"][-1]["text"] and asked["tools"] == FORCED["tools"]


def test_any_other_refusal_is_raised_and_not_sent_again(tmp_path):
    fake = FakeAsyncClient([Refused("max_tokens: too many")])
    sub = L.SubscriptionAnthropic(Tokens(), cap(tmp_path)[0], make_client=lambda token: fake)
    with pytest.raises(Refused):
        asyncio.run(sub.messages.create(**FORCED))
    assert len(fake.calls) == 1


def test_after_a_429_no_call_is_made_until_the_reset(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    fake = FakeAsyncClient([rate_limited({C.H_UNIFIED_RESET: str(clock.t + 600)})])
    sub = L.SubscriptionAnthropic(Tokens(), c, make_client=lambda token: fake)
    with pytest.raises(RateLimited):
        asyncio.run(sub.messages.create(model="m", system="s", max_tokens=1, messages=[]))
    for _ in range(5):                                   # graphiti, the lanes, ... ask again: nothing goes out
        with pytest.raises(L.CapPausedCall):
            asyncio.run(sub.messages.create(model="m", system="s", max_tokens=1, messages=[]))
    assert len(fake.calls) == 1
    clock.t += 601
    asyncio.run(sub.messages.create(model="m", system="s", max_tokens=1, messages=[]))
    assert len(fake.calls) == 2


def test_in_flight_calls_of_one_process_are_bounded(tmp_path):
    c, _ = cap(tmp_path)
    fake = FakeAsyncClient([])
    sub = L.SubscriptionAnthropic(Tokens(), c, make_client=lambda token: fake, max_inflight=2)

    async def many():
        await asyncio.gather(*(sub.messages.create(model="m", system="s", max_tokens=1, messages=[])
                               for _ in range(8)))
    asyncio.run(many())
    assert len(fake.calls) == 8 and fake.peak == 2


# --------------------------- shared across processes ---------------------------

def _record_many(path, n, start):
    c = C.Cap(C.Config({"SUBSCRIPTION_CAP_STATE": path}), clock=lambda: start, log=lambda m: None)
    for i in range(n):
        c.record(hdr(0.50 + 0.01 * i))      # the week rises as they go
        c.episode_done()


def test_every_process_shares_one_state(tmp_path):
    path = str(tmp_path / "subcap" / "state.json")
    C.Cap(C.Config({"SUBSCRIPTION_CAP_STATE": path}), clock=lambda: 1000.0, log=lambda m: None).record(hdr(0.50))
    ctx = multiprocessing.get_context("fork")
    procs = [ctx.Process(target=_record_many, args=(path, 40, 1000.0)) for _ in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join()
    st = C.read_state(path)
    assert st["calls"] == 1 + 4 * 40 and st["episodes"] == 4 * 40     # no update lost under the lock
    # a cap reached by one process holds every other
    other = C.Cap(C.Config({"SUBSCRIPTION_CAP_STATE": path, "SUBSCRIPTION_FEEDER_SHARE_7D": "0.05"}),
                  clock=lambda: 1000.0, log=lambda m: None)
    assert st["share"] >= 0.05
    with pytest.raises(C.CapPaused):
        other.check()


# --------------------------- the feeders stop, nothing lost ---------------------------

def _paused_env(tmp_path, clock):
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.10))
    clock.t += 10
    c.record(hdr(0.30))
    return {"FEEDER_LLM_PROVIDER": "claude-subscription", "SUBSCRIPTION_CAP_STATE": str(c.path)}


def test_a_paused_cap_stops_the_feeder_between_days(tmp_path, monkeypatch):
    clock = Clock(t=1000.0)
    monkeypatch.setattr(C.time, "time", clock)
    env = _paused_env(tmp_path, clock)
    clock.t = WEEK_END - 5
    assert "paused by the subscription cap" in feeder.stop_requested(env)
    assert feeder.stop_requested({**env, "FEEDER_LLM_PROVIDER": "deepseek"}) is None
    clock.t = WEEK_END
    assert feeder.stop_requested(env) is None


class PausingSink:
    """A sink whose cap pauses after the first episode: add() raises CapPaused, paused() says why."""

    def __init__(self):
        self.calls = []
        self.held = False

    def paused(self):
        return ("the feeders used 0.20 of the week (cap 0.20)", WEEK_END) if self.held else None

    def add(self, name, body, source_description, reference_time, group_id, source_type="message"):
        if self.held:
            raise C.CapPaused("the feeders used 0.20 of the week (cap 0.20)", WEEK_END)
        self.calls.append(name)
        self.held = True

    def close(self):
        pass


def test_a_pause_mid_run_keeps_the_rest_for_later(tmp_path, monkeypatch, capsys):
    from test_feeder_lanes import _chat, _env, _grounded
    _grounded(monkeypatch)
    _chat(tmp_path / "tg", "Anna", 100000001, ["2026-01-01", "2026-01-02", "2026-01-03"])
    env = _env(tmp_path)
    sink = PausingSink()
    assert feeder.main(["--all"], env=env, sink=sink) == 0
    assert len(sink.calls) == 1                                       # nothing sent after the pause
    assert feeder.load_state(env["STATE_FILE"])["100000001"]["days"] == ["2026-01-01"]   # day 2 not lost
    out = capsys.readouterr()
    assert "stopped early, more to send" in out.out and "paused" in out.err


def test_attempt_episode_reports_a_pause_not_a_failure():
    sink = PausingSink()
    sink.held = True
    ep = SimpleNamespace(name="e", body="b", source_description="s", reference_time=None)
    assert feeder._attempt_episode(sink, ep, "g", (TimeoutError,), sleep=lambda s: None) == "paused"


def test_the_lanes_start_no_pass_while_paused(tmp_path):
    clock = Clock(t=1000.0)
    env = _paused_env(tmp_path, clock)
    # the state's window is in the future of the real clock only if we move it there
    st = C.read_state(env["SUBSCRIPTION_CAP_STATE"])
    import time
    st["window"] = time.time() + 3600
    with open(env["SUBSCRIPTION_CAP_STATE"], "w") as f:
        json.dump(st, f)
    guard = os.path.join(ROOT, "scripts", "feeder-guard.sh")
    run = lambda provider: subprocess.run(    # noqa: E731
        ["bash", "-c", f'. "{guard}"; if feeder_cap_paused {provider}; then echo "PAUSED $FEEDER_CAP_WHY"; '
                       'else echo GO; fi'],
        cwd=ROOT, env={**os.environ, "SUBSCRIPTION_CAP_STATE": env["SUBSCRIPTION_CAP_STATE"]},
        capture_output=True, text=True, timeout=60).stdout
    assert run("claude-subscription").startswith("PAUSED feeders paused by the subscription cap until")
    assert run("openai").strip() == "GO"


def test_healthcheck_shows_the_pause_as_news_not_an_error(tmp_path):
    import healthcheck
    clock = Clock()
    env = _paused_env(tmp_path, clock)
    st = C.read_state(env["SUBSCRIPTION_CAP_STATE"])
    [p] = healthcheck.subscription_cap_problems("claude-subscription", st, {}, clock.t)
    assert p.msg.startswith("feeders paused by the subscription cap until") and not p.alert
    assert healthcheck.subscription_cap_problems("openai", st, {}, clock.t) == []


def test_the_sink_checks_the_cap_before_each_episode_and_counts_the_done(tmp_path):
    clock = Clock()
    c, _ = cap(tmp_path, clock)
    c.record(hdr(0.10))
    sent = []

    class Graph:
        async def add_episode(self, **kw):
            sent.append(kw["name"])

    sink = feeder.GraphitiCoreSink(uri="", user="", password="", api_key="", llm_model="m", embed_model="e",
                                   embed_dim=1)
    sink._ensure = lambda: None
    sink._g, sink._cap = Graph(), c
    sink._loop, sink._episode_type = asyncio.new_event_loop(), SimpleNamespace(message="message")
    try:
        sink.add("ep1", "b", "s", None, "g")
        assert sent == ["ep1"] and c.state()["episodes"] == 1
        clock.t += 10
        c.record(hdr(0.30))                              # the feeders' share reached the cap
        with pytest.raises(C.CapPaused):
            sink.add("ep2", "b", "s", None, "g")
        assert sent == ["ep1"] and sink.paused() is not None
    finally:
        sink._loop.close()


def test_the_api_key_in_the_environment_is_never_sent(tmp_path, monkeypatch):
    anthropic = pytest.importorskip("anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-capped")
    sub = L.SubscriptionAnthropic(Tokens(), cap(tmp_path)[0])
    client = sub._client_for_token()
    assert isinstance(client, anthropic.AsyncAnthropic)
    assert client.auth_headers == {"Authorization": "Bearer sk-ant-oat01-test"}


def test_a_running_pass_follows_a_share_the_owner_just_lowered(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    cfg = C.Config({"SUBSCRIPTION_FEEDER_SHARE_7D": "0.20", "SUBSCRIPTION_CAP_STATE": str(state)})
    assert cfg.share_cap == pytest.approx(0.20)                     # no owner-cap.json: the setting
    (tmp_path / "owner-cap.json").write_text('{"cap": "10%"}')
    cfg._owner = (0.0, None)                                         # its 10 s have passed
    assert cfg.share_cap == pytest.approx(0.10)
    (tmp_path / "owner-cap.json").write_text('{"cap": "40/month"}')   # a dollar cap is no share: the setting again
    cfg._owner = (0.0, None)
    assert cfg.share_cap == pytest.approx(0.20)
    assert C.owner_share(tmp_path / "missing.json") is None
