# SPDX-License-Identifier: AGPL-3.0-only
"""desk-llm-proxy on the owner's Claude subscription (frontdesk/llmproxy.py SubscriptionProvider): the token OpenClaw
keeps as a Bearer, the oauth beta, the Claude Code identity before the pinned prompt and nothing else changed, every
call under the cap every caller of the subscription shares; a hold, a 429 or no token sends nothing and is the
provider's refusal, never a retry. DESK_LLM_API_KEY, when set, is its fallback (Providers): the same request, once,
whenever the subscription refuses it so; on an installation not on the subscription, the key alone.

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


def test_the_subscription_first_and_its_own_key_as_its_fallback():
    access = LP.model_access
    assert access("sk-invented", "claude-subscription", "claude-subscription") == ("subscription", "key")
    assert access("sk-invented", "", "claude-subscription") == ("subscription", "key")
    assert access("sk-invented", "anthropic-key", "") == access("sk-invented", "", "") == ("key",)     # as before
    assert access("", "claude-subscription", "") == access(None, "claude-subscription", None) == ("subscription",)
    assert access("", "", "claude-subscription") == ("subscription",)          # an installation from before AI_PROVIDER
    assert access("", "openai-key", "claude-subscription") == ("subscription",)
    for ai, graph in (("", ""), ("anthropic-key", "anthropic"), ("openai-key", "openai"), ("chatgpt-subscription", "")):
        with pytest.raises(SystemExit, match="DESK_LLM_API_KEY"):
            access("", ai, graph)


# -- the key as the subscription's fallback (Providers)
KEY = "sk-ant-api03-invented-fallback-9999"
DRAFT = LP.request_body("PINNED DRAFT PROMPT", "Is Alex free on the 21st?", None, LP.DRAFT_MAX_TOKENS,
                        "claude-sonnet-5-5")


def both(tokens=None, cap=None, clock=None):
    return LP.Providers([(LP.NAMES["subscription"], sub(tokens, cap, clock)),
                         (LP.NAMES["key"], LP.Provider(KEY, None, None))])


def on(sent):
    """Which provider a request went to, by its headers: 'subscription' or 'key'."""
    h = {k.lower(): v for k, v in sent["headers"].items()}
    assert ("authorization" in h) != ("x-api-key" in h), h
    return "subscription" if "authorization" in h else "key"


def assert_the_keys_request(sent, body):
    """The key's own request: its key, no beta, and the body exactly as written (no identity block; the same
    THINKING_OFF setting for its model)."""
    h = {k.lower(): v for k, v in sent["headers"].items()}
    assert h["x-api-key"] == KEY and "authorization" not in h and "anthropic-beta" not in h
    assert sent["body"] == body and isinstance(sent["body"]["system"], str)
    assert sent["body"].get("thinking") == LP.THINKING_OFF.get(body["model"])


def quiet(log):
    assert KEY not in log and TOKEN not in log and "invented-fallback" not in log, log


def test_the_subscription_answers_and_the_key_is_not_asked(monkeypatch, capsys):
    host = Host(monkeypatch)
    p = both()
    assert p(json.loads(json.dumps(DRAFT)), timeout=LP.DRAFT_TIMEOUT_S) == ANSWER
    assert [on(x) for x in host.sent] == ["subscription"]
    assert host.sent[0]["body"]["thinking"] == {"type": "between_tools"}
    log = capsys.readouterr().err
    assert "claude-sonnet-5-5 answered on the owner's Claude subscription" in log and "DESK_LLM_API_KEY" not in log
    quiet(log)


@pytest.mark.parametrize("held", ["the subscription answered 429", "the week is at 0.96 of its limit (hard stop 0.95)",
                                  "the subscription's status is 'rejected'"])
def test_while_the_cap_holds_the_key_answers_the_same_request(monkeypatch, capsys, held):
    host, cap = Host(monkeypatch), Cap(held=(held, 2000.0))
    p = both(cap=cap)
    for n in (1, 2):
        assert p(json.loads(json.dumps(DRAFT))) == ANSWER
        assert [on(x) for x in host.sent] == ["key"] * n
    assert_the_keys_request(host.sent[0], DRAFT)
    assert [c for c in cap.calls if c[0] != "paused"] == []          # the key's answer is not the subscription's
    log = capsys.readouterr().err
    assert log.count(f"{held}; DESK_LLM_API_KEY is asked instead") == 1, log
    assert log.count("claude-sonnet-5-5 answered on DESK_LLM_API_KEY") == 2
    quiet(log)


@pytest.mark.parametrize("refusal", [(429, {"retry-after": "60"}, {"error": {"type": "rate_limit_error"}}),
                                     (403, {"anthropic-ratelimit-unified-status": "rejected"}, {})])
def test_a_429_from_the_subscription_is_answered_by_the_key_once(monkeypatch, capsys, refusal):
    host, cap, clock = Host(monkeypatch, [refusal]), Cap(), Clock(1000.0)
    p = both(cap=cap, clock=clock)
    assert p(json.loads(json.dumps(DRAFT))) == ANSWER
    assert [on(x) for x in host.sent] == ["subscription", "key"]
    assert host.sent[0]["body"]["system"][0]["text"] == IDENTITY
    assert_the_keys_request(host.sent[1], DRAFT)
    log = capsys.readouterr().err
    assert f"the subscription answered {refusal[0]}" in log and "answered on DESK_LLM_API_KEY" in log
    quiet(log)


def test_without_a_token_the_key_answers(monkeypatch, capsys):
    host = Host(monkeypatch)
    for missing in (None, ""):
        assert both(tokens=Tokens(missing))(json.loads(json.dumps(BODY))) == ANSWER
    assert [on(x) for x in host.sent] == ["key", "key"]
    assert_the_keys_request(host.sent[0], BODY)
    log = capsys.readouterr().err
    assert "no Claude subscription token" in log and "DESK_LLM_API_KEY is asked instead" in log
    quiet(log)


def test_when_the_key_refuses_too_nothing_is_served_and_nothing_is_asked_again(monkeypatch, capsys):
    host = Host(monkeypatch, [(429, {"retry-after": "60"}, {"error": {"type": "rate_limit_error"}}),
                              (429, {}, {"error": {"type": "rate_limit_error"}}),
                              (529, {}, {"error": {"type": "overloaded_error"}})])
    clock = Clock(1000.0)
    p = both(clock=clock)
    with pytest.raises(LP.Refused) as e:            # each asked once: the subscription, then the key
        p(BODY)
    assert e.value.code == "provider" and [on(x) for x in host.sent] == ["subscription", "key"]
    with pytest.raises(LP.Refused) as e:            # the subscription is held now: the key alone, once
        p(BODY)
    assert e.value.code == "provider" and [on(x) for x in host.sent] == ["subscription", "key", "key"]
    quiet(capsys.readouterr().err)
    # the subscription alone, held: its refusal is the provider's, nothing is sent and nothing is asked again
    host.sent.clear()
    alone = LP.Providers([(LP.NAMES["subscription"], sub(cap=Cap(held=("the subscription answered 429", 2000.0))))])
    with pytest.raises(LP.Refused) as e:
        alone(BODY)
    assert e.value.code == "provider" and host.sent == []
    assert "; the question waits" in capsys.readouterr().err


@pytest.mark.parametrize("refusal", [(401, {}, {"error": {"type": "authentication_error"}}),
                                     (403, {}, {"error": {"type": "permission_error"}}),
                                     (500, {}, {"error": {"type": "api_error"}}),
                                     (529, {"anthropic-ratelimit-unified-status": "allowed"}, {}),
                                     OSError, TimeoutError])
def test_any_other_refusal_or_fault_of_the_subscription_is_not_switched(monkeypatch, refusal):
    """An authentication error, a fault or a connection that failed is the answer: the request may have been read (a
    timeout), or the key would fail the same way (egress); a broken subscription is said, not silently paid for."""
    host = Host(monkeypatch, [] if isinstance(refusal, type) else [refusal])
    p = both()
    if isinstance(refusal, type):
        def broken(*a, **kw):
            host.sent.append({"path": "/v1/messages", "body": {}, "headers": {"authorization": "Bearer x"}})
            raise refusal("invented")
        monkeypatch.setattr(p.chain[0][1], "_post", broken)
    with pytest.raises(LP.Refused if not isinstance(refusal, type) else refusal):
        p(BODY)
    assert [on(x) for x in host.sent] == ["subscription"]


def test_its_own_key_alone_as_before(monkeypatch, capsys):
    host = Host(monkeypatch, [(200, {}, ANSWER), (429, {}, {"error": {"type": "rate_limit_error"}})])
    p = LP.Providers([(LP.NAMES["key"], LP.Provider(KEY, None, None))])
    assert p(json.loads(json.dumps(BODY))) == ANSWER
    with pytest.raises(LP.Refused, match="provider"):
        p(BODY)
    assert [on(x) for x in host.sent] == ["key", "key"]
    assert_the_keys_request(host.sent[0], BODY)
    quiet(capsys.readouterr().err)


def test_the_subscription_alone_as_before(monkeypatch, capsys):
    host = Host(monkeypatch, [(200, WEEK, ANSWER), (429, {"retry-after": "60"}, {})])
    p = LP.Providers([(LP.NAMES["subscription"], sub())])
    assert p(BODY) == ANSWER
    with pytest.raises(LP.Refused, match="provider"):
        p(BODY)
    with pytest.raises(LP.Refused, match="provider"):         # held now: nothing sent
        p(BODY)
    assert [on(x) for x in host.sent] == ["subscription", "subscription"]
    log = capsys.readouterr().err
    assert "answered on the owner's Claude subscription" in log and "the question waits" in log
    quiet(log)


def test_the_proxy_is_built_with_the_subscription_first_then_the_key(monkeypatch):
    made = []
    monkeypatch.setattr(LP, "subscription_provider", lambda s, egress, eb: made.append(sub()) or made[-1])
    settings = {"DESK_LLM_API_KEY": KEY, "AI_PROVIDER": "claude-subscription", "GRAPH_LLM_PROVIDER": ""}
    p = LP.providers(settings.get, None, None)
    assert [n for n, _ in p.chain] == ["the owner's Claude subscription", "DESK_LLM_API_KEY"]
    assert p.chain[0][1] is made[-1] and p.chain[1][1].key == KEY and type(p.chain[1][1]) is LP.Provider
    assert made[-1].then == "DESK_LLM_API_KEY is asked instead"
    q = LP.providers({**settings, "AI_PROVIDER": ""}.get, None, None)            # the key alone, as before
    assert [n for n, _ in q.chain] == ["DESK_LLM_API_KEY"] and len(made) == 1
    q = LP.providers({**settings, "DESK_LLM_API_KEY": ""}.get, None, None)       # the subscription alone, as before
    assert [n for n, _ in q.chain] == ["the owner's Claude subscription"] and q.chain[0][1].then == "the question waits"
