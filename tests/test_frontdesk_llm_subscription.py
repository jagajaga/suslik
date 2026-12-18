# SPDX-License-Identifier: AGPL-3.0-only
"""desk-llm-proxy on the owner's Claude subscription (frontdesk/llmproxy.py SubscriptionProvider): the token OpenClaw
keeps as a Bearer, the oauth beta, the Claude Code identity before the pinned prompt and nothing else changed, every
call under the cap every caller of the subscription shares; a hold, a 429 or no token sends nothing and is the
provider's refusal, never a retry. DESK_LLM_API_KEY, when set, wins.

Self-contained (fakes for the token, the cap and the provider's host), so tests/test_frontdesk_release_mutants_llmproxy.py
can run these in a copy of frontdesk/ alone. Invented tokens only; no real token or secrets file is read."""
import http.client
import json

import pytest

import llmproxy as LP

TOKEN = "sk-ant-oat01-invented-0000"
IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."
BODY = LP.request_body("PINNED PROMPT\n\nToday: 2027-01-15 (Friday)", "Is Alex free on the 21st?", None, 2048)
ANSWER = {"stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}
WEEK = {"anthropic-ratelimit-unified-status": "allowed", "anthropic-ratelimit-unified-7d-utilization": "0.31",
        "anthropic-ratelimit-unified-7d-reset": "1800000000"}


class Tokens:
    def __init__(self, value=TOKEN):
        self.value = value

    def token(self):
        return self.value


class Cap:
    """subscription_cap.Cap's face: paused(share=False), record, record_429; `broken` raises as a cap directory
    another user owns does."""

    def __init__(self, held=None, broken=False):
        self.held, self.broken, self.calls = held, broken, []

    def paused(self, share=True):
        self.calls.append(("paused", share))
        return self.held

    def record(self, headers):
        self.calls.append(("record", dict(headers)))
        if self.broken:
            raise PermissionError(13, "Permission denied")
        return {}

    def record_429(self, headers):
        self.calls.append(("record_429", dict(headers)))
        if self.broken:
            raise PermissionError(13, "Permission denied")
        return {"backoff_until": 5000.0}


class Host:
    """The provider's host: each connection made, each request sent, one answer per request in order."""

    def __init__(self, monkeypatch, answers=()):
        self.sent, self.answers = [], list(answers)
        host = self

        class Conn:
            def __init__(self, *a, **kw):
                pass

            def set_tunnel(self, *a, **kw):
                pass

            def request(self, method, path, body=None, headers=None):
                host.sent.append({"path": path, "body": json.loads(body), "headers": dict(headers)})

            def getresponse(self):
                status, headers, answer = host.answers.pop(0) if host.answers else (200, WEEK, ANSWER)
                return type("R", (), {"status": status, "headers": headers,
                                      "read": lambda s: json.dumps(answer).encode()})()
        monkeypatch.setattr(http.client, "HTTPSConnection", Conn)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def sub(tokens=None, cap=None, clock=None):
    return LP.SubscriptionProvider(tokens or Tokens(), cap or Cap(), IDENTITY, None, None, clock=clock or Clock())


def test_the_subscription_sends_its_token_the_beta_and_the_identity_before_the_pinned_prompt(monkeypatch):
    host, cap = Host(monkeypatch), Cap()
    assert sub(cap=cap)(BODY) == ANSWER
    (sent,) = host.sent
    h = {k.lower(): v for k, v in sent["headers"].items()}
    assert h["authorization"] == f"Bearer {TOKEN}" and h["anthropic-beta"] == LP.OAUTH_BETA == "oauth-2025-04-20"
    assert "x-api-key" not in h and h["anthropic-version"] == LP.API_VERSION and sent["path"] == "/v1/messages"
    # the identity first, as a block of its own; the pinned prompt and its preamble byte for byte as the second;
    # every other field exactly the key's
    body = sent["body"]
    assert body["system"] == [{"type": "text", "text": IDENTITY}, {"type": "text", "text": BODY["system"]}]
    assert {k: v for k, v in body.items() if k != "system"} == {k: v for k, v in BODY.items() if k != "system"}
    assert LP.subscription_body(BODY, IDENTITY) == body and BODY["system"].startswith("PINNED PROMPT")
    # the cap was asked first, without the graph's share; the answer's headers went to it
    assert cap.calls == [("paused", False), ("record", WEEK)]


def test_its_own_key_sends_the_key_and_nothing_of_the_subscription(monkeypatch):
    host = Host(monkeypatch)
    assert LP.Provider("sk-invented-key", None, None)(BODY) == ANSWER
    (sent,) = host.sent
    h = {k.lower(): v for k, v in sent["headers"].items()}
    assert h["x-api-key"] == "sk-invented-key" and "authorization" not in h and "anthropic-beta" not in h
    assert sent["body"] == BODY


def test_a_token_openclaw_changed_is_the_one_sent_next(monkeypatch):
    host, tokens = Host(monkeypatch), Tokens()
    p = sub(tokens=tokens)
    p(BODY)
    tokens.value = "sk-ant-oat01-invented-1111"
    p(BODY)
    assert [s["headers"]["authorization"] for s in host.sent] == [f"Bearer {TOKEN}", "Bearer sk-ant-oat01-invented-1111"]


@pytest.mark.parametrize("held", ["the subscription answered 429", "the week is at 0.96 of its limit (hard stop 0.95)",
                                  "the subscription's status is 'rejected'"])
def test_while_the_cap_holds_nothing_is_sent_and_the_provider_refuses(monkeypatch, capsys, held):
    host, cap = Host(monkeypatch), Cap(held=(held, 2000.0))
    p = sub(cap=cap)
    for _ in range(3):
        with pytest.raises(LP.Refused, match="provider"):
            p(BODY)
    assert host.sent == [] and [c for c in cap.calls if c[0] != "paused"] == []
    log = capsys.readouterr().err
    assert log.count(held) == 1, log                    # said once, not once an ask
    cap.held = None
    assert p(BODY) == ANSWER and len(host.sent) == 1


def test_without_a_token_nothing_is_sent(monkeypatch, capsys):
    host = Host(monkeypatch)
    for missing in (None, ""):
        with pytest.raises(LP.Refused, match="provider"):
            sub(tokens=Tokens(missing))(BODY)
    assert host.sent == [] and "no Claude subscription token" in capsys.readouterr().err


def test_a_429_holds_every_caller_and_this_one_until_its_time_and_is_never_tried_again(monkeypatch):
    host, cap, clock = Host(monkeypatch, [(429, {"retry-after": "60"}, {"error": {"type": "rate_limit_error"}})]), \
        Cap(), Clock(1000.0)
    p = sub(cap=cap, clock=clock)
    with pytest.raises(LP.Refused, match="provider"):
        p(BODY)
    assert len(host.sent) == 1 and ("record_429", {"retry-after": "60"}) in cap.calls
    assert not any(c[0] == "record" for c in cap.calls)
    # the shared cap keeps the hold (until 5000); this process keeps it too, should that state be lost
    clock.t = 4999.0
    with pytest.raises(LP.Refused, match="provider"):
        p(BODY)
    assert len(host.sent) == 1
    clock.t = 5000.0
    assert p(BODY) == ANSWER and len(host.sent) == 2


def test_a_cap_that_cannot_be_written_still_answers_and_still_holds_a_429(monkeypatch, capsys):
    host, cap, clock = Host(monkeypatch, [(200, WEEK, ANSWER), (200, WEEK, ANSWER),
                                          (429, {"retry-after": "60"}, {})]), Cap(broken=True), Clock(1000.0)
    p = sub(cap=cap, clock=clock)
    assert p(BODY) == ANSWER and p(BODY) == ANSWER
    with pytest.raises(LP.Refused, match="provider"):
        p(BODY)
    clock.t = 1059.0
    with pytest.raises(LP.Refused, match="provider"):
        p(BODY)
    assert len(host.sent) == 3
    clock.t = 1060.0
    assert p(BODY) == ANSWER
    assert capsys.readouterr().err.count("cannot be written") == 1


def test_a_429_that_names_no_time_holds_for_the_default():
    assert LP.retry_after({}) == LP.retry_after({"retry-after": "soon"}) == LP.retry_after({"retry-after": "0"}) \
        == LP.HELD_429_S == 1800
    assert LP.retry_after({"retry-after": "90"}) == 90.0


def test_what_the_cap_is_told_of_an_answer_that_is_not_one(monkeypatch):
    """An error that carries the subscription's status is counted like an answer; one that does not, not at all."""
    host = Host(monkeypatch, [(529, {"anthropic-ratelimit-unified-status": "allowed"}, {}), (500, {}, {})])
    cap = Cap()
    p = sub(cap=cap)
    for _ in range(2):
        with pytest.raises(LP.Refused, match="provider"):
            p(BODY)
    assert [c[0] for c in cap.calls] == ["paused", "record", "paused"] and len(host.sent) == 2


def test_the_subscription_unless_a_key_of_its_own_is_set():
    access = LP.model_access
    assert access("sk-invented", "claude-subscription", "claude-subscription") == "key"
    assert access("", "claude-subscription", "") == access(None, "claude-subscription", None) == "subscription"
    assert access("", "", "claude-subscription") == "subscription"          # an installation from before AI_PROVIDER
    assert access("", "openai-key", "claude-subscription") == "subscription"
    for ai, graph in (("", ""), ("anthropic-key", "anthropic"), ("openai-key", "openai"), ("chatgpt-subscription", "")):
        with pytest.raises(SystemExit, match="DESK_LLM_API_KEY"):
            access("", ai, graph)
