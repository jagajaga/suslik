# SPDX-License-Identifier: AGPL-3.0-only
"""Subscription sign-in from the setup page (Task 10): PKCE paste-back for Claude, device code for
ChatGPT. Everything external is faked; no token may reach argv, logs or stdout."""
import base64
import hashlib
import importlib.util
import os
import urllib.parse

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, *parts):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, *parts))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sub = _load("subscription_signin", "scripts", "subscription_signin.py")
status = _load("setup_status", "stack", "setup", "status.py")

TOKEN = "sk-ant-oat01-" + "T" * 90
ACCESS, REFRESH = "chatgpt-access-secret", "chatgpt-refresh-secret"


class Clock:
    def __init__(self, t=1_795_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class Run:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, *, input=None):
        self.calls.append((list(argv), input))
        return 0, ""


@pytest.fixture
def setup(tmp_path):
    d = tmp_path / "state"
    d.mkdir()
    return status.SetupDir(str(d))


def state_of(url):
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]


def test_constants_live_in_one_place():
    assert sub.CLAUDE["scope"] == "user:inference"
    assert sub.CLAUDE["expires_in"] == 31536000
    assert sub.CHATGPT["verify_url"] == "https://auth.openai.com/codex/device"
    assert sub.CHATGPT["usercode"] == "https://auth.openai.com/api/accounts/deviceauth/usercode"
    assert sub.CHATGPT["poll"] == "https://auth.openai.com/api/accounts/deviceauth/token"
    assert sub.CHATGPT["token"] == "https://auth.openai.com/oauth/token"
    assert sub.CHATGPT["redirect"] == "https://auth.openai.com/deviceauth/callback"
    assert sub.CLAUDE["client_id"] and sub.CHATGPT["client_id"]


def test_claude_url_is_pkce_and_asks_for_a_code():
    verifier = "v" * 64
    url = sub.claude_authorize_url(verifier, "st-1")
    parts = urllib.parse.urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == sub.CLAUDE["authorize"]
    q = {k: v[0] for k, v in urllib.parse.parse_qs(parts.query).items()}
    assert q["code"] == "true"
    assert q["response_type"] == "code"
    assert q["code_challenge_method"] == "S256"
    want = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert q["code_challenge"] == want
    assert q["redirect_uri"] == sub.CLAUDE["redirect"]
    assert q["client_id"] == sub.CLAUDE["client_id"]
    assert q["scope"] == "user:inference"
    assert q["state"] == "st-1"


def test_claude_flow_waits_for_the_pasted_code_and_stores_the_token(setup):
    run, clock = Run(), Clock()
    posts, seen = [], {}

    def post(url, *, json=None, form=None):
        posts.append((url, json, form))
        return 200, {"access_token": TOKEN, "token_type": "Bearer"}

    def sleep(_s):
        seen.setdefault("action", setup.action())
        setup.save_signin_code("abc#" + state_of(seen["action"]["url"]))

    sub.run_signin("claude", setup, run, post, sleep, clock)

    a = seen["action"]
    assert a["kind"] == "sign-in" and a["provider"] == "claude-subscription"
    assert a["needs_code"] is True and a["user_code"] is None
    assert a["expires"] == int(clock.t) + 1800
    assert a["url"].startswith(sub.CLAUDE["authorize"])
    (url, body, form), = posts
    assert url == sub.CLAUDE["token"] and form is None
    assert body["grant_type"] == "authorization_code" and body["code"] == "abc"
    assert body["code_verifier"] and body["redirect_uri"] == sub.CLAUDE["redirect"]
    assert body["state"] == state_of(a["url"]) and body["expires_in"] == 31536000
    # the token reaches OpenClaw on stdin, never in argv
    assert any(inp == TOKEN for _argv, inp in run.calls)
    assert all(TOKEN not in " ".join(argv) for argv, _ in run.calls)
    argvs = [" ".join(argv) for argv, _ in run.calls]
    assert any("paste-token" in s and "--provider anthropic" in s and "anthropic:manual" in s for s in argvs)
    assert any("order set" in s and "anthropic:manual" in s for s in argvs)
    assert setup.action() is None


def test_a_code_from_another_signin_is_refused(setup):
    with pytest.raises(sub.SigninError, match="another sign-in"):
        sub.claude_exchange("abc#some-other-state", "v" * 64, "mine", lambda *a, **k: (200, {}))


def test_run_signin_keeps_the_action_after_a_wrong_code_and_times_out(setup):
    run, clock = Run(), Clock()
    steps = []

    def post(*_a, **_k):
        raise AssertionError("a refused code must not reach the token endpoint")

    def sleep(s):
        steps.append(setup.action())
        setup.save_signin_code("abc#wrong")
        clock.t += 600

    with pytest.raises(sub.SigninError, match="no sign-in arrived"):
        sub.run_signin("claude", setup, run, post, sleep, clock)
    assert len(steps) >= 2 and all(a is not None for a in steps)
    assert run.calls == []


def test_a_token_endpoint_refusal_ends_the_signin(setup):
    clock = Clock()

    def post(url, *, json=None, form=None):
        return 401, {"error": "invalid_grant"}

    def sleep(_s):
        setup.save_signin_code("abc#" + state_of(setup.action()["url"]))

    with pytest.raises(sub.SigninError, match="refused"):
        sub.run_signin("claude", setup, Run(), post, sleep, clock)
    assert setup.action() is None


def test_chatgpt_start_and_poll(setup):
    clock, sleeps, polls = Clock(), [], []

    def post(url, *, json=None, form=None):
        if url == sub.CHATGPT["usercode"]:
            assert json == {"client_id": sub.CHATGPT["client_id"]}
            return 200, {"device_auth_id": "dev-1", "user_code": "ABCD-1234", "interval": "5"}
        if url == sub.CHATGPT["poll"]:
            assert json == {"device_auth_id": "dev-1", "user_code": "ABCD-1234"}
            polls.append(1)
            if len(polls) <= 2:
                return 403, {}
            return 200, {"authorization_code": "ac", "code_challenge": "cc", "code_verifier": "cv"}
        assert url == sub.CHATGPT["token"]
        assert form["grant_type"] == "authorization_code" and form["code"] == "ac"
        assert form["code_verifier"] == "cv" and form["redirect_uri"] == sub.CHATGPT["redirect"]
        assert form["client_id"] == sub.CHATGPT["client_id"]
        return 200, {"id_token": "i", "access_token": ACCESS, "refresh_token": REFRESH}

    start = sub.chatgpt_start(post)
    assert start == {"device_auth_id": "dev-1", "user_code": "ABCD-1234", "interval": 5}
    cred = sub.chatgpt_poll(start, post, sleeps.append, clock)
    assert cred["access"] == ACCESS and cred["refresh"] == REFRESH and cred["expires"] > 0
    assert sleeps == [5, 5]


def test_chatgpt_poll_times_out(setup):
    clock = Clock()

    def sleep(_s):
        clock.t += 1000

    with pytest.raises(sub.SigninError, match="no sign-in arrived"):
        sub.chatgpt_poll({"device_auth_id": "d", "user_code": "u", "interval": 5},
                         lambda *a, **k: (403, {}), sleep, clock)


def test_chatgpt_is_refused_up_front_while_the_assistant_cannot_store_it(setup):
    # Spike: the pinned OpenClaw image has no non-interactive way to save a ChatGPT OAuth login.
    def post(*_a, **_k):
        raise AssertionError("no device code should be requested")

    with pytest.raises(sub.SigninError, match="not available in this version of the assistant"):
        sub.run_signin("chatgpt", setup, Run(), post, lambda s: None, Clock())
    assert setup.action() is None
    with pytest.raises(sub.SigninError, match="choose an API key instead"):
        sub.store_in_openclaw("chatgpt", {"access": ACCESS}, Run())


def test_chatgpt_flow_shape_once_the_assistant_can_store_it(setup, monkeypatch):
    monkeypatch.setattr(sub, "CHATGPT_STORE_SUPPORTED", True)
    stored, seen, clock = [], {}, Clock()
    monkeypatch.setattr(sub, "store_in_openclaw", lambda p, c, r: stored.append((p, c)))
    polls = []

    def post(url, *, json=None, form=None):
        if url == sub.CHATGPT["usercode"]:
            return 200, {"device_auth_id": "d", "usercode": "WXYZ-9876", "interval": 1}
        if url == sub.CHATGPT["poll"]:
            polls.append(1)
            seen.setdefault("action", setup.action())
            return (200, {"authorization_code": "a", "code_challenge": "c", "code_verifier": "v"}) \
                if len(polls) > 1 else (404, {})
        return 200, {"id_token": "i", "access_token": ACCESS, "refresh_token": REFRESH}

    sub.run_signin("chatgpt", setup, Run(), post, lambda s: None, clock)
    assert seen["action"] == {"kind": "sign-in", "provider": "chatgpt-subscription",
                              "url": sub.CHATGPT["verify_url"], "user_code": "WXYZ-9876",
                              "needs_code": False, "expires": int(clock.t) + 900}
    assert stored[0][0] == "chatgpt" and stored[0][1]["access"] == ACCESS
    assert setup.action() is None


def test_store_failure_is_a_plain_message_without_output(setup):
    def run(argv, *, input=None):
        return 1, "boom " + (input or "")

    with pytest.raises(sub.SigninError) as e:
        sub.store_in_openclaw("claude", TOKEN, run)
    assert TOKEN not in str(e.value) and "boom" not in str(e.value)


def test_tokens_never_appear_in_argv_or_logs(setup, capsys, caplog):
    run, clock = Run(), Clock()

    def post(url, *, json=None, form=None):
        return 200, {"access_token": TOKEN}

    def sleep(_s):
        setup.save_signin_code("abc#" + state_of(setup.action()["url"]))

    caplog.set_level("DEBUG")
    sub.run_signin("claude", setup, run, post, sleep, clock)
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err + caplog.text
    assert all(TOKEN not in a for argv, _ in run.calls for a in argv)
    for name in os.listdir(setup.path) if hasattr(setup, "path") else []:
        assert TOKEN not in open(os.path.join(setup.path, name)).read()


def test_real_post_and_run_are_plain_stdlib():
    assert callable(sub.real_post) and callable(sub.make_run)
    r = sub.make_run(["python3", "-c", "import sys; sys.stdout.write(sys.stdin.read())"])
    assert r([], input="hello") == (0, "hello")


def test_a_non_ascii_paste_is_a_mismatch_not_a_crash(setup):
    with pytest.raises(sub.SigninError, match="another sign-in"):
        sub.claude_exchange("abc#état-é", "v" * 64, "mine", lambda *a, **k: (200, {}))
    clock, n = Clock(), []

    def sleep(_s):
        n.append(setup.action())
        setup.save_signin_code("abc#é✓")
        clock.t += 900

    with pytest.raises(sub.SigninError, match="no sign-in arrived"):
        sub.run_signin("claude", setup, Run(), lambda *a, **k: (200, {}), sleep, clock)
    assert len(n) >= 2 and all(a is not None for a in n)


def test_the_pages_early_code_is_exchanged_with_its_own_verifier_and_state():
    sent = []

    def post(url, *, json=None, form=None):
        sent.append(json)
        return 200, {"access_token": TOKEN}
    early = "the-code#" + "s" * 32 + "#" + "v" * 64
    assert sub.claude_redeem_early(early, post) == TOKEN
    assert sent[0]["code"] == "the-code" and sent[0]["state"] == "s" * 32 and sent[0]["code_verifier"] == "v" * 64
    for bad in ("the-code#" + "s" * 32, "a#b#c", "x" * 600):
        with pytest.raises(sub.SigninError):
            sub.claude_redeem_early(bad, post)
    assert len(sent) == 1
    with pytest.raises(sub.SigninError, match="refused"):
        sub.claude_redeem_early(early, lambda url, **k: (400, {}))
