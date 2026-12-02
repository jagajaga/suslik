# SPDX-License-Identifier: AGPL-3.0-only
"""Telegram signed the backup's server out (docs/modules/telegram.md, "Signed out by Telegram").

2026-12-01: Telegram stopped accepting the session (AUTH_KEY_UNREGISTERED on every call). The runs went on daily with
71 errors each, logged no FATAL, the app said Connected and the health check said nothing. Now:

- a run asks Telegram once; when it says the session is gone, the run logs one FATAL line, writes
  config/signed-out.json (the code and the time only) and runs no other Telegram step; a run that is signed in
  again removes it;
- no answer at all (network) and never signed in are not "signed out";
- every Telegram step holds the account's session lock, so nothing uses the session beside a sign-in or a check;
- the health check names it.
"""
import fcntl
import json
import os
import subprocess

from test_telegram_accounts import _export, _install

FAKE_TDL = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ["TDL_CALLS"], "a") as f:
    f.write(" ".join(sys.argv[1:3]) + "\n")
mode = open(os.environ["TDL_MODE"]).read().strip()
if mode == "in" and sys.argv[1:3] == ["chat", "ls"]:
    sys.stdout.write(json.dumps([{"id": 1, "type": "private", "visible_name": "Ann", "username": "-"}]))
elif mode == "unregistered":           # what Telegram answers a session it dropped (the helpers print it so)
    sys.stderr.write("run: callback: rpcDoRequest: rpc error code 401: AUTH_KEY_UNREGISTERED\n"); sys.exit(1)
elif mode == "tdl-words":              # tdl itself, checked on the live server 2026-12-02
    sys.stderr.write("Error: callback:\n    github.com/gotd/td/telegram.(*Client).Run.func3\n"
                     "        github.com/gotd/td@v0.140.0/telegram/connect.go:180\n  - not authorized. please login first\n")
    sys.exit(1)
elif mode == "network":
    sys.stderr.write("Error: dial tcp 149.154.167.50:443: i/o timeout\n"); sys.exit(1)
else:
    sys.exit(2)
'''


def _setup(tmp_path, mode, session=True):
    bin_, home, vault, env = _install(tmp_path)
    (bin_ / "tdl").write_text(FAKE_TDL)
    _export(home, "hi")
    if session:
        (home / "config" / "session").mkdir(parents=True)
        (home / "config" / "session" / "default").write_bytes(b"x" * 16)
    (tmp_path / "mode").write_text(mode)
    env = dict(env, TDL_MODE=str(tmp_path / "mode"), TDL_CALLS=str(tmp_path / "calls"))
    return bin_, home, vault, env


def _run(bin_, env, *args):
    return subprocess.run(["bash", str(bin_ / "daily.sh"), *args], env=env, capture_output=True, text=True, timeout=120)


def _calls(tmp_path):
    p = tmp_path / "calls"
    out = p.read_text().splitlines() if p.exists() else []
    p.unlink(missing_ok=True)
    return out


def _log(home):
    return "".join(p.read_text() for p in sorted((home / "logs").glob("daily-*.log")))


def test_signed_out_is_one_fatal_line_a_marker_and_no_other_telegram_step(tmp_path):
    bin_, home, vault, env = _setup(tmp_path, "unregistered")
    r = _run(bin_, env)
    assert r.returncode != 0, "the run fails, so the scheduler reports it"
    assert _calls(tmp_path) == ["chat ls"], "one question to Telegram, then nothing"
    log = _log(home)
    assert log.count("FATAL") == 1 and "signed this server out of the account (AUTH_KEY_UNREGISTERED)" in log
    assert "Settings > Connections > Telegram account" in log and "./install module login telegram" in log
    marker = json.loads((home / "config" / "signed-out.json").read_text())
    assert marker["reason"] == "AUTH_KEY_UNREGISTERED" and set(marker) == {"reason", "at"}
    assert (vault / "Telegram" / "Ann" / "Ann.md").exists(), "what was exported before is still rendered"
    first = marker["at"]
    _run(bin_, env)                                   # the next day: still one question, the first time kept
    assert _calls(tmp_path) == ["chat ls"]
    assert json.loads((home / "config" / "signed-out.json").read_text())["at"] == first
    # --check says so, without asking Telegram
    r = _run(bin_, env, "--check")
    assert "signed in:    no, Telegram signed this server out (AUTH_KEY_UNREGISTERED)" in r.stdout
    assert _calls(tmp_path) == []

    # signed in again: the marker goes and the export runs
    (tmp_path / "mode").write_text("in")
    before = len(_log(home))
    _run(bin_, env)
    assert "FATAL" not in _log(home)[before:]
    assert not (home / "config" / "signed-out.json").exists()
    assert _calls(tmp_path).count("chat ls") >= 2, "the check, then the export's own chat list"


def test_tdls_own_words_for_a_dropped_session_count_too(tmp_path):
    bin_, home, vault, env = _setup(tmp_path, "tdl-words")
    _run(bin_, env)
    assert json.loads((home / "config" / "signed-out.json").read_text())["reason"] == "not_authorized"
    r = _run(bin_, env, "--check", "--online")
    assert "signed in:    no, Telegram signed this server out (not_authorized)" in r.stdout


def test_no_answer_and_never_signed_in_are_not_signed_out(tmp_path):
    bin_, home, vault, env = _setup(tmp_path, "network")
    _run(bin_, env)
    assert not (home / "config" / "signed-out.json").exists() and "FATAL" not in _log(home)
    assert len(_calls(tmp_path)) >= 2, "the export still tries, as before"

    bin_, home, vault, env = _setup(tmp_path / "fresh", "unregistered", session=False)
    r = _run(bin_, env, "--check", "--online")
    assert "never signed in" in r.stdout
    _run(bin_, env)
    assert not (home / "config" / "signed-out.json").exists() and "FATAL" not in _log(home)


def test_nothing_uses_the_session_while_another_process_holds_its_lock(tmp_path):
    bin_, home, vault, env = _setup(tmp_path, "in")
    env = dict(env, TELEGRAM_SESSION_LOCK_WAIT="1")
    with open(home / "config" / ".session.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # a sign-in replacing the session (scripts/connector.py)
        r = _run(bin_, env)
        assert _calls(tmp_path) == [], "no Telegram call beside the holder"
        assert "the Telegram session was busy" in _log(home) and r.returncode != 0
        r = _run(bin_, env, "--check", "--online")
        assert "not asked (a run is using the session" in r.stdout and _calls(tmp_path) == []
    _run(bin_, env)
    assert _calls(tmp_path), "free again: the run asks Telegram"


def test_the_health_check_names_it_per_account(tmp_path, monkeypatch):
    import healthcheck as hc
    monkeypatch.setattr(hc, "TELEGRAM_HOME", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_ACCOUNTS", "work")
    for home in (tmp_path, tmp_path / "accounts" / "work"):
        (home / "logs").mkdir(parents=True)
        (home / "config").mkdir(parents=True)
        (home / "logs" / "daily-2026-12-01.log").write_text("================ DAILY RUN DONE x\n")
    now = os.path.getmtime(tmp_path / "logs" / "daily-2026-12-01.log") + 60
    assert hc.check_telegram(now, {}) == []
    (tmp_path / "accounts" / "work" / "config" / "signed-out.json").write_text(
        json.dumps({"reason": "AUTH_KEY_UNREGISTERED", "at": 1}))
    problems = hc.check_telegram(now, {})
    assert [p.key for p in problems] == ["telegram:work:signed_out"]
    assert "AUTH_KEY_UNREGISTERED" in problems[0].msg and "sign in again" in problems[0].msg
