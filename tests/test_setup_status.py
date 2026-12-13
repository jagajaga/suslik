# SPDX-License-Identifier: AGPL-3.0-only
"""The setup status endpoint (contract §3): code check, progress, failure tail, the result until
the first pairing, 410 afterwards, CORS, and a quiet log."""
import hashlib
import importlib.util
import json
import os
import threading
import urllib.error
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("setup_status", os.path.join(ROOT, "stack", "setup", "status.py"))
status = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(status)

CODE = "A" * 52
ORIGIN = "https://203-0-113-7.sslip.io"
RESULT = {
    "server_url": ORIGIN, "pair_code": "ABCD2345", "pair_expires": 1795000900,
    "owner": {"username": "owner", "password": "pw-secret-value", "totp_uri": "otpauth://totp/x?secret=Y"},
    "graph": "on",
}


@pytest.fixture
def setup(tmp_path):
    d = tmp_path / "state"
    d.mkdir()
    (d / "code.sha256").write_text(hashlib.sha256(CODE.encode()).hexdigest())
    return status.SetupDir(str(d))


@pytest.fixture
def url(setup):
    srv = status.make_server(setup, ORIGIN, host="127.0.0.1", port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def get(url, code=CODE, method="GET", headers=None):
    h = dict(headers or {})
    if code is not None:
        h["X-Setup-Code"] = code
    req = urllib.request.Request(url + "/setup/status", headers=h, method=method)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def test_wrong_or_missing_code_is_403_without_a_body(url):
    for code in (None, "B" * 52, ""):
        st, body, _ = get(url, code)
        assert (st, body) == (403, b"")


def test_steps_follow_the_progress_file(setup, url):
    setup.mark("boot", "done")
    setup.mark("docker", "running")
    st, body, h = get(url)
    d = json.loads(body)
    assert st == 200 and h["Cache-Control"] == "no-store"
    assert [s["id"] for s in d["steps"]] == list(status.STEP_IDS)
    by = {s["id"]: s for s in d["steps"]}
    assert by["boot"]["state"] == "done" and isinstance(by["boot"]["started"], int) and isinstance(by["boot"]["finished"], int)
    assert by["docker"]["state"] == "running" and by["docker"]["finished"] is None
    assert all(by[i]["state"] == "pending" for i in status.STEP_IDS[2:])
    assert d["done"] is False and d["result"] is None and d["failed"] is None and d["action"] is None


def test_a_failure_carries_the_last_40_lines(setup, url):
    setup.fail("install", "the installer stopped", "\n".join(f"l{i}" for i in range(100)))
    d = json.loads(get(url)[1])
    assert d["failed"] == {"step": "install", "message": "The installer stopped",
                           "log_tail": "\n".join(f"l{i}" for i in range(60, 100))}
    assert {s["id"]: s for s in d["steps"]}["install"]["state"] == "failed"


def test_a_failure_whose_retry_asks_for_the_answers_says_so(setup, url):
    # the page then asks the person for new answers (a refused key) instead of offering a bare retry
    setup.fail("install", "the Anthropic API key was refused (HTTP 401): check it and enter it again", "log", asks_answers=True)
    assert json.loads(get(url)[1])["failed"]["retry"] == "answers"
    setup.fail("install", "getting the images failed (exit 1)", "log")          # the next failure is a plain one
    assert "retry" not in json.loads(get(url)[1])["failed"]


# The page shows the message on its own line, as a sentence: a capital first letter, the rest word for word.
@pytest.mark.parametrize("given, shown", [
    ("the Anthropic API key was refused (HTTP 401): check it and enter it again",
     "The Anthropic API key was refused (HTTP 401): check it and enter it again"),
    ("getting the images failed (exit 1)\nmore", "Getting the images failed (exit 1)"),
    ("Already a sentence.", "Already a sentence."),
    ("[Errno 28] No space left on device", "[Errno 28] No space left on device"),
    ("éclair failed", "Éclair failed"),
    ("", ""),
])
def test_the_failure_message_is_a_sentence(setup, url, given, shown):
    setup.fail("install", given, "log")
    assert json.loads(get(url)[1])["failed"]["message"] == shown


def test_action_is_served_and_cleared(setup, url):
    setup.set_action({"kind": "answers"})
    assert json.loads(get(url)[1])["action"] == {"kind": "answers"}
    setup.set_action(None)
    assert json.loads(get(url)[1])["action"] is None


def test_result_is_served_until_the_first_pairing(setup, url):
    setup.finish(RESULT)
    for _ in range(3):
        st, body, _ = get(url)
        d = json.loads(body)
        assert st == 200 and d["done"] is True and d["result"] == RESULT
    os.makedirs(os.path.join(setup.path, "paired.d"), exist_ok=True)
    open(os.path.join(setup.path, "paired.d", "paired"), "w").close()
    assert get(url)[:2] == (410, b"")
    assert get(url, "B" * 52)[:2] == (410, b"")
    assert not os.path.exists(os.path.join(setup.path, "code.sha256"))
    assert not os.path.exists(os.path.join(setup.path, "result.json"))
    assert setup.consumed()


def test_result_expires_24_hours_after_done(setup):
    setup.finish(RESULT)
    done = int(os.path.getmtime(os.path.join(setup.path, "result.json")))
    assert setup.status(done + 86399)["result"] == RESULT
    assert setup.consume_if_due(done + 86399) is False
    assert setup.consume_if_due(done + 86400) is True
    assert setup.consume_if_due(done + 86400) is True      # idempotent
    assert setup.consumed()


def test_result_file_is_private(setup):
    setup.finish(RESULT)
    assert os.stat(os.path.join(setup.path, "result.json")).st_mode & 0o777 == 0o600


def test_concurrent_reads_at_the_pairing_moment(setup, url):
    setup.finish(RESULT)
    results, go = [], threading.Event()

    def reader():
        go.wait()
        for _ in range(10):
            st, body, _ = get(url)
            results.append((st, body))

    ts = [threading.Thread(target=reader) for _ in range(8)]
    for t in ts:
        t.start()
    go.set()
    os.makedirs(os.path.join(setup.path, "paired.d"), exist_ok=True)
    open(os.path.join(setup.path, "paired.d", "paired"), "w").close()
    for t in ts:
        t.join()
    assert len(results) == 80
    for st, body in results:
        assert st in (200, 410)
        if st == 200:
            assert json.loads(body)["result"] == RESULT
        else:
            assert body == b""


def test_paired_dir_may_be_missing(setup):
    assert setup.consume_if_due(0) is False
    assert setup.status(0)["done"] is False


def test_cors_allows_the_page_origin_and_null(url):
    st, _, h = get(url, None, "OPTIONS", {"Origin": ORIGIN})
    assert st == 204
    assert h["Access-Control-Allow-Methods"] == "GET, POST"
    assert h["Access-Control-Allow-Headers"] == "X-Setup-Code, Content-Type"
    assert h["Access-Control-Max-Age"] == "600"
    assert h["Vary"] == "Origin" and h["Cache-Control"] == "no-store"
    for origin, want in ((ORIGIN, ORIGIN), ("null", "null"), ("https://evil.example", ORIGIN), (None, ORIGIN)):
        hdr = {"Origin": origin} if origin else {}
        for method, code in (("OPTIONS", None), ("GET", CODE), ("GET", "B" * 52)):
            _, _, h = get(url, code, method, hdr)
            assert h["Access-Control-Allow-Origin"] == want


def test_unknown_paths_are_404(url):
    for path in ("/", "/setup", "/setup/other"):
        try:
            urllib.request.urlopen(url + path)
        except urllib.error.HTTPError as e:
            assert e.code == 404


def test_nothing_secret_reaches_the_log(setup, url, capsys):
    setup.finish(RESULT)
    assert get(url)[0] == 200
    assert get(url, "B" * 52)[0] == 403
    err = capsys.readouterr().err
    assert CODE not in err and "pw-secret-value" not in err and "B" * 52 not in err


@pytest.mark.parametrize("origin", [None, "", "http://a.example", "https://a.example/x", "*", "https://A.example"])
def test_main_refuses_a_missing_or_malformed_origin(monkeypatch, origin):
    monkeypatch.delenv("SETUP_PAGE_ORIGIN", raising=False)
    if origin is not None:
        monkeypatch.setenv("SETUP_PAGE_ORIGIN", origin)
    with pytest.raises(SystemExit) as e:
        status.main()
    assert "SETUP_PAGE_ORIGIN" in str(e.value.code)


# ---- POSTs (Task 9) -------------------------------------------------------------------------

def post(url, path, body=b"", code=CODE, ctype="text/plain", headers=None):
    h = {"Content-Type": ctype, **(headers or {})}
    if code is not None:
        h["X-Setup-Code"] = code
    if isinstance(body, str):
        body = body.encode()
    req = urllib.request.Request(url + path, data=body, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_answers_are_accepted_once_while_asked_for(setup, url):
    body = "OWNER_NAME=Ann\nOWNER_TZ=America/New_York\nAI_PROVIDER=anthropic-key\nANTHROPIC_API_KEY=sk-ant-x\n"
    assert post(url, "/setup/answers", body)[0] == 409
    setup.set_action({"kind": "answers"})
    assert post(url, "/setup/answers", body) == (204, b"")
    path = os.path.join(setup.path, "answers.env")
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert post(url, "/setup/answers", body)[0] == 409
    assert setup.take_answers() == {"OWNER_NAME": "Ann", "OWNER_TZ": "America/New_York",
                                    "AI_PROVIDER": "anthropic-key", "ANTHROPIC_API_KEY": "sk-ant-x"}
    assert not os.path.exists(path) and not os.path.exists(os.path.join(setup.path, "answers.taken"))
    assert setup.take_answers() is None


def test_answers_taken_by_the_boot_driver_block_a_second_save(setup):
    setup.save_answers("OWNER_NAME=Ann\n")
    os.rename(os.path.join(setup.path, "answers.env"), os.path.join(setup.path, "answers.taken"))
    with pytest.raises(FileExistsError):
        setup.save_answers("OWNER_NAME=Bob\n")


def test_answers_refuse_unknown_keys_and_unsafe_values(setup, url):
    setup.set_action({"kind": "answers"})
    st, body = post(url, "/setup/answers", "OWNER_NAME=Ann\nDATA_ROOT=/\n")
    assert (st, json.loads(body)) == (400, {"error": "unknown key DATA_ROOT"})
    for bad in ('OWNER_NAME=a$b', 'OWNER_NAME=a`b', 'OWNER_NAME=a\\b', 'OWNER_NAME=a,b', 'OWNER_NAME=a=b',
                'OWNER_NAME="a"b"', 'ANTHROPIC_API_KEY=k$y'):
        st, body = post(url, "/setup/answers", bad + "\n")
        assert (st, json.loads(body)) == (400, {"error": f"bad value for {bad.split('=')[0]}"}), bad
    assert not os.path.exists(os.path.join(setup.path, "answers.env"))
    assert post(url, "/setup/answers", 'OWNER_NAME="Zoë O\'Neil"\n')[0] == 204
    assert setup.take_answers() == {"OWNER_NAME": "Zoë O'Neil"}


def test_answers_refuse_a_provider_this_version_cannot_sign_in_to(setup, url):
    """R17: chatgpt-subscription is refused up front while the assistant cannot store its sign-in."""
    setup.set_action({"kind": "answers"})
    st, body = post(url, "/setup/answers", "OWNER_NAME=Ann\nAI_PROVIDER=chatgpt-subscription\n")
    err = json.loads(body)["error"]
    assert st == 400 and err.startswith("bad value for AI_PROVIDER: ") and "ChatGPT" in err
    assert not os.path.exists(os.path.join(setup.path, "answers.env"))
    assert post(url, "/setup/answers", "OWNER_NAME=Ann\nAI_PROVIDER=claude-subscription\n")[0] == 204


def test_the_chatgpt_refusal_follows_the_sign_in_module():
    spec = importlib.util.spec_from_file_location("sig", os.path.join(ROOT, "scripts", "subscription_signin.py"))
    sig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sig)
    assert status.CHATGPT_SUBSCRIPTION_SUPPORTED == sig.CHATGPT_STORE_SUPPORTED


def test_an_error_never_echoes_a_value(setup, url):
    setup.set_action({"kind": "answers"})
    _, body = post(url, "/setup/answers", "OWNER_NAME=Ann\nOPENAI_API_KEY=sk-secret$zzz\n")
    assert b"secret" not in body


def test_signin_code_only_when_a_code_is_awaited(setup, url):
    sign = {"kind": "sign-in", "provider": "claude-subscription", "url": "https://x", "user_code": None,
            "needs_code": True, "expires": 1}
    assert post(url, "/setup/signin", '{"code": "abc"}', ctype="application/json")[0] == 409
    setup.set_action({**sign, "needs_code": False})
    assert post(url, "/setup/signin", '{"code": "abc"}', ctype="application/json")[0] == 409
    setup.set_action({"kind": "answers"})
    assert post(url, "/setup/signin", '{"code": "abc"}', ctype="application/json")[0] == 409
    setup.set_action(sign)
    assert post(url, "/setup/signin", "not json", ctype="application/json")[0] == 400
    assert post(url, "/setup/signin", '{"code": 5}', ctype="application/json")[0] == 400
    assert post(url, "/setup/signin", '{"code": "  "}', ctype="application/json")[0] == 400
    assert post(url, "/setup/signin", '{"code": "abc#def"}', ctype="application/json") == (204, b"")
    assert os.stat(os.path.join(setup.path, "signin.code")).st_mode & 0o777 == 0o600
    assert setup.take_signin_code() == "abc#def"
    assert setup.take_signin_code() is None


def test_retry_only_after_a_failure(setup, url):
    assert post(url, "/setup/retry")[0] == 409
    setup.mark("boot", "running")
    assert post(url, "/setup/retry")[0] == 409
    setup.fail("docker", "no", "log")
    assert post(url, "/setup/retry") == (204, b"")
    assert setup.take_retry() is True
    assert setup.take_retry() is False


def test_posts_need_the_setup_code(setup, url):
    setup.set_action({"kind": "answers"})
    for p in ("/setup/answers", "/setup/signin", "/setup/retry"):
        assert post(url, p, "OWNER_NAME=Ann\n", code=None) == (403, b"")
        assert post(url, p, "OWNER_NAME=Ann\n", code="B" * 52) == (403, b"")
    assert not os.path.exists(os.path.join(setup.path, "answers.env"))
    setup.finish(RESULT)
    assert setup.consume_if_due(2**40)
    for p in ("/setup/answers", "/setup/signin", "/setup/retry"):
        assert post(url, p, "x", code=None) == (410, b"")
        assert post(url, p, "x") == (410, b"")


def test_oversized_body_is_413(setup, url):
    setup.set_action({"kind": "answers"})
    assert post(url, "/setup/answers", "OWNER_NAME=" + "a" * 9000)[0] == 413
    assert post(url, "/setup/answers", "OWNER_NAME=" + "a" * 9000, code=None)[0] == 403
    assert not os.path.exists(os.path.join(setup.path, "answers.env"))


def test_unknown_post_path_is_404(url):
    assert post(url, "/setup/other")[0] == 404


def test_the_answers_rules_equal_the_installers():
    spec = importlib.util.spec_from_file_location("installer", os.path.join(ROOT, "scripts", "installer.py"))
    inst = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(inst)
    assert status.FORBIDDEN == inst.FORBIDDEN
    samples = ['A=1', 'A="x y"', 'A=""', 'A="', 'a=1', 'A_B2=  v  ', '# c\nA=1\nB="q"\n\nC', 'A="a"b"', 'A=x\r\nB=y']
    for s in samples:
        assert status.parse_env(s) == inst.parse_env(s), s


def test_keys_are_accepted_once_while_asked_for_and_kept_private(setup, url):
    body = 'FIREFLIES_API_KEY="ff_abc.123"\nSERPAPI_KEY="serp-1/2+3="\n'
    assert post(url, "/setup/keys", body)[0] == 409                  # not asked for
    setup.set_action({"kind": "answers"})
    assert post(url, "/setup/keys", body)[0] == 409                  # asked for something else
    setup.set_action({"kind": "keys"})
    assert post(url, "/setup/keys", body) == (204, b"")
    path = os.path.join(setup.path, "keys.env")
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert post(url, "/setup/keys", body)[0] == 409                  # once
    assert setup.take_keys() == {"FIREFLIES_API_KEY": "ff_abc.123", "SERPAPI_KEY": "serp-1/2+3="}
    assert not os.path.exists(path) and setup.take_keys() is None


def test_keys_refuse_anything_but_the_feature_keys_and_their_bytes(setup, url):
    setup.set_action({"kind": "keys"})
    for bad, error in (("ANTHROPIC_API_KEY=sk-ant-x\n", "unknown key ANTHROPIC_API_KEY"),
                       ("OWNER_NAME=Ann\n", "unknown key OWNER_NAME"),
                       ("SERPAPI_KEY=a b\n", "bad value for SERPAPI_KEY"),
                       ("SERPAPI_KEY=a$b\n", "bad value for SERPAPI_KEY"),
                       ("SERPAPI_KEY=" + "x" * 513 + "\n", "bad value for SERPAPI_KEY")):
        st, out = post(url, "/setup/keys", bad)
        assert (st, json.loads(out)) == (400, {"error": error}), bad
        assert "a b" not in out.decode() and "sk-ant" not in out.decode()
    assert not os.path.exists(os.path.join(setup.path, "keys.env"))
    assert post(url, "/setup/keys", "SERPAPI_KEY=k\n", code="B" * 52)[0] == 403


def test_setup_keys_is_an_answer_and_only_yes(setup, url):
    setup.set_action({"kind": "answers"})
    st, out = post(url, "/setup/answers", "OWNER_NAME=Ann\nSETUP_KEYS=no\n")
    assert (st, json.loads(out)) == (400, {"error": "bad value for SETUP_KEYS"})
    assert post(url, "/setup/answers", "OWNER_NAME=Ann\nSETUP_KEYS=yes\n")[0] == 204
    # a feature key is never an answer: it comes in its own request
    setup.take_answers()
    st, out = post(url, "/setup/answers", "OWNER_NAME=Ann\nFIREFLIES_API_KEY=k\n")
    assert (st, json.loads(out)) == (400, {"error": "unknown key FIREFLIES_API_KEY"})


def test_a_notice_is_one_short_line_while_setup_runs_and_gone_once_it_is_done(tmp_path):
    d = status.SetupDir(str(tmp_path))
    assert d.status(0)["notice"] is None
    d.set_notice("Your server builds its images.\nsecond line")
    assert d.status(0)["notice"] == "Your server builds its images."
    d.set_notice("x" * 500)
    assert d.status(0)["notice"] == "x" * status.NOTICE_CHARS
    d.set_notice(None)
    assert d.status(0)["notice"] is None
    d.set_notice(None)          # twice is fine
    d.set_notice("building")
    d.finish({"server_url": "https://a.example"})
    assert d.status(0)["notice"] is None


# ---- the page's early Claude sign-in ----------------------------------------------------------

EARLY = "AuthCode-1.x_y#" + "S" * 32 + "#" + "V" * 64


def test_an_early_sign_in_code_is_taken_once_whatever_action_shows(setup, url):
    assert setup.status(0)["signin_early"] is None
    assert post(url, "/setup/signin", json.dumps({"code": EARLY}), ctype="application/json") == (204, b"")
    assert os.stat(os.path.join(setup.path, "signin.early")).st_mode & 0o777 == 0o600
    assert post(url, "/setup/signin", json.dumps({"code": EARLY}), ctype="application/json")[0] == 409
    assert setup.take_early_signin() == EARLY and setup.take_early_signin() is None
    # taken by the driver: still only once per run
    assert post(url, "/setup/signin", json.dumps({"code": EARLY}), ctype="application/json")[0] == 409
    setup.note_signin_early("failed")
    assert setup.status(0)["signin_early"] == "failed"
    setup.note_signin_early("ok")
    assert setup.status(0)["signin_early"] == "ok"
    with pytest.raises(ValueError):
        setup.note_signin_early("maybe")


def test_an_early_code_is_refused_once_the_sign_in_is_done_and_while_a_sign_in_action_shows_it_is_still_early(setup, url):
    setup.set_action({"kind": "sign-in", "provider": "claude-subscription", "url": "https://x", "user_code": None,
                      "needs_code": True, "expires": 1})
    assert post(url, "/setup/signin", json.dumps({"code": EARLY}), ctype="application/json") == (204, b"")
    assert setup.take_signin_code() is None and setup.take_early_signin() == EARLY
    os.unlink(os.path.join(setup.path, "signin.early.used"))
    setup.mark_signin_done()
    assert post(url, "/setup/signin", json.dumps({"code": EARLY}), ctype="application/json")[0] == 409


@pytest.mark.parametrize("bad", [
    "code#" + "S" * 32,                                    # two parts: the action's form, refused without the action
    "code#" + "S" * 32 + "#" + "V" * 20,                   # verifier too short
    "code#" + "S" * 32 + "#" + "V" * 64 + "#x",            # four parts
    "co de#" + "S" * 32 + "#" + "V" * 64,                  # a space
    "c" * 400 + "#" + "S" * 64 + "#" + "V" * 64,           # over 512
])
def test_only_the_three_part_form_is_early(setup, url, bad):
    assert post(url, "/setup/signin", json.dumps({"code": bad}), ctype="application/json")[0] == 409
    assert setup.take_early_signin() is None


def test_the_early_form_follows_the_sign_in_module():
    sub = _load_sub()
    assert status.SIGNIN_EARLY.pattern == sub.SIGNIN_EARLY.pattern
    assert status.SIGNIN_EARLY_MAX == sub.SIGNIN_EARLY_MAX


def _load_sub():
    import importlib.util
    spec = importlib.util.spec_from_file_location("sub_t", os.path.join(ROOT, "scripts", "subscription_signin.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_an_empty_keys_upload_is_nothing_now_and_the_late_round_takes_one_more(setup, url):
    setup.set_action({"kind": "keys"})
    assert post(url, "/setup/keys", b"") == (204, b"")                       # 0 bytes: nothing now
    assert post(url, "/setup/keys", "SERPAPI_KEY=k\n")[0] == 409             # not taken yet
    assert setup.take_keys() == {}
    setup.set_action({"kind": "keys", "late": True})
    assert post(url, "/setup/keys", "SERPAPI_KEY=k\nCONNECT_IN_APP=telegram.whatsapp.google\n") == (204, b"")
    assert setup.take_keys() == {"SERPAPI_KEY": "k", "CONNECT_IN_APP": "telegram.whatsapp.google"}
    setup.set_action(None)
    assert post(url, "/setup/keys", "SERPAPI_KEY=k\n")[0] == 409             # not asked for
