# SPDX-License-Identifier: AGPL-3.0-only
"""Guard (ui-truth class 2): every action the connector service answers for the apps (a run asked for now, Restart,
the first history import, a connector's first run after approve) says what it is doing in one shape
(scripts/action_outcome.py), and "done" never comes without a result, "failed" never without a reason. Each action is
driven through every way it can end and each answer it gives is checked. suslik/test/action-outcomes.test.js holds
the gateway to the same rule."""
import json
import os
import sys
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import action_outcome as A  # noqa: E402
import connectors_run as orch  # noqa: E402
import test_connector as TC  # noqa: E402
import test_connectors_registry as TR  # noqa: E402
from test_connectors_registry import parts  # noqa: E402,F401  (the registry's fixture)

C = TC.C


def ended(get, seconds=5):
    end = time.time() + seconds
    while time.time() < end:
        o = get()
        if o and o["state"] in ("done", "failed"):
            return o
        time.sleep(0.01)
    raise AssertionError("never ended")


def test_the_builder_refuses_what_the_rule_forbids():
    assert A.check(A.done(0, "item", since=1, at=2)) == ""
    assert A.check(A.failed("It stopped.", since=1, at=2)) == ""
    for bad in ({"state": "done", "since": 1, "at": 2, "result": None, "reason": None},
                {"state": "failed", "since": 1, "at": 2, "result": None, "reason": ""},
                {"state": "running", "since": None}, {"state": "started"}, None):
        assert A.check(bad)
    with pytest.raises(ValueError):
        A.make("done", since=1, at=2)
    with pytest.raises(ValueError):
        A.make("failed", since=1, at=2, reason="")


def test_an_unknown_count_is_null_never_zero():
    """A run that finished without saying how much is done with count null: the apps say "Done", and say "nothing
    new" only for a count known to be 0. A result with no count at all is still no result."""
    unknown = A.done(None, "item", since=1, at=2)
    assert unknown["result"] == {"count": None, "unit": "item"} and A.check(unknown) == ""
    assert A.done(0, "item", since=1, at=2)["result"]["count"] == 0
    assert A.check({"state": "done", "since": 1, "at": 2, "result": {"unit": "item"}, "reason": None})
    assert A.check({"state": "done", "since": 1, "at": 2, "result": {"count": True, "unit": "item"}, "reason": None})


def _quiet_run_now(conn, tmp_path, count):
    conn.more.base = str(tmp_path)
    os.makedirs(os.path.join(tmp_path, "scheduler", "logs"), exist_ok=True)
    with open(os.path.join(tmp_path, "scheduler", "logs", "demo-copy.log"), "w") as f:
        f.write("[x] START demo-copy\nfetched\n")                      # no RESULT line
    conn.run_job("demo-copy", count=count)
    return ended(lambda: conn.job_run("demo-copy"))


@pytest.mark.parametrize("count", [None, lambda: 7, lambda: 1 / 0], ids=["no-count", "unchanged", "unreadable"])
def test_a_run_that_did_not_say_how_much_is_not_nothing_new(count, tmp_path, monkeypatch):
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path))
    conn = C.Connector(TC.FakeHost(), state_dir=str(tmp_path), log=lambda text: None)
    o = _quiet_run_now(conn, tmp_path, count)
    assert o["state"] == "done" and o["result"] == {"count": None, "unit": "item"}, json.dumps(o)


def test_a_first_run_that_did_not_count_is_not_nothing_new(parts, monkeypatch):  # noqa: F811
    monkeypatch.setattr(orch, "run", lambda cid, **kw: orch.RunResult("ok"))
    TR.approve_scale(parts)
    parts.reg._launch("my-scale")
    o = ended(lambda: parts.reg.started_run("my-scale"))
    assert o["result"] == {"count": None, "unit": "item"}, json.dumps(o)


def test_read_result_takes_the_newest_runs_last_line():
    assert A.read_result("[a] START j\nRESULT 3 old\n[b] START j\nRESULT 4 messages\nRESULT 5 messages\n") == \
        {"count": 5, "unit": "messages"}
    assert A.read_result("[a] START j\nRESULT 3 old\n[b] START j\nnothing\n") is None
    assert A.read_result("RESULT many things\nRESULT 2 Bad Unit\n") is None


def _answers_of_runs(host, conn, tmp_path):
    """Every end of a run asked for now (connector.run_job), and what the apps read of it."""
    conn.more.base = str(tmp_path)
    out = [conn.run_job("demo-copy")]
    out.append(ended(lambda: conn.job_run("demo-copy")))
    for rc in (1, 2, 126, -1):
        host.answers["exec"] = (rc, "Traceback: boom")
        out += [conn.run_job("demo-copy"), ended(lambda: conn.job_run("demo-copy"))]
    return out


def _answers_of_imports(host, conn, tmp_path):
    conn.more.base = str(tmp_path)
    out = []
    for rc, log in ((0, ""), (0, "skipped: off\n"), (1, "")):
        os.makedirs(os.path.join(tmp_path, "scheduler", "logs"), exist_ok=True)
        with open(os.path.join(tmp_path, "scheduler", "logs", "telegram-backup.log"), "w") as f:
            f.write("[x] START telegram-backup\n" + log)
        host.answers["exec"] = (rc, "")
        conn.start_import("telegram")
        out.append(conn.state()["imports"]["telegram"]["outcome"])
        TC.wait_for(lambda: conn.state()["imports"]["telegram"]["state"] != "importing")
        out.append(conn.state()["imports"]["telegram"]["outcome"])
    return out


def _answers_of_restart(host, conn, tmp_path):
    host.answers["ps"] = (0, "\t".join(["bot-demo-mcp-1", "running", "Up 2 days", "demo-mcp", "", "demo", "False"]) + "\n")
    conn.restart_wait_s, conn.restart_every_s = 1, 0
    out = [conn.restart_module("demo")]
    host.answers["exec"] = (3, "")
    with pytest.raises(C.Refused) as e:
        conn.restart_module("demo")
    assert str(e.value).strip(), "a restart that does not answer says why"
    return out


@pytest.mark.parametrize("action", [_answers_of_runs, _answers_of_imports, _answers_of_restart],
                         ids=["run-now", "first-import", "restart"])
def test_no_connector_action_answers_done_without_a_result_or_failed_without_a_reason(action, tmp_path, monkeypatch):
    monkeypatch.setenv("MYBOT_STATE_DIR", str(tmp_path))
    host = TC.FakeHost()
    conn = C.Connector(host, state_dir=str(tmp_path), log=lambda text: None)
    answers = action(host, conn, tmp_path)
    assert answers
    for a in answers:
        o = {k: a.get(k) for k in ("state", "since", "at", "result", "reason")}
        assert A.check(o) == "", f"{action.__name__}: {json.dumps(a)}"
    assert any(a["state"] == "done" for a in answers if a["state"]) or action is _answers_of_restart


@pytest.mark.parametrize("answer", [orch.RunResult("ok", episodes=2), orch.RunResult("ok"), orch.RunResult("failed"),
                                    orch.RunResult("needs_signin"), orch.RunResult("timeout"), OSError("no docker")])
def test_a_connectors_first_run_after_approve_keeps_the_rule(answer, parts, monkeypatch):  # noqa: F811
    gate = threading.Event()

    def run(cid, **kw):
        gate.wait(5)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(orch, "run", run)
    TR.approve_scale(parts)
    parts.reg._launch("my-scale")
    first = parts.reg.started_run("my-scale")
    gate.set()
    for o in (first, ended(lambda: parts.reg.started_run("my-scale"))):
        assert A.check(o) == "", json.dumps(o)


def test_a_runs_end_is_done_partial_skipped_or_failed_and_says_why():
    """How a run ended (scripts/action_outcome.py run_end): partial, skipped and failed always say why; skipped and
    failed carry no result; done never a reason; ok keeps its old meaning (ended without an error)."""
    end = A.run_end
    assert end(10.7, ok=True, result={"count": 3, "unit": "chat"}) == {
        "at": 10, "ok": True, "state": "done", "reason": None, "result": {"count": 3, "unit": "chat"}}
    assert end(10, ok=True)["result"] is None                                  # did not say how much: "Done"
    assert end(10, ok=True, result={"count": -1, "unit": "chat"})["result"] is None
    assert end(10, ok=True, partial="Part.", result={"count": 2, "unit": "chat"})["state"] == "partial"
    assert end(10, ok=True, skipped="Paused.", partial="Part.", result={"count": 2, "unit": "chat"}) == {
        "at": 10, "ok": True, "state": "skipped", "reason": "Paused.", "result": None}
    assert end(10, ok=False, reason="It stopped.", skipped="Paused.") == {
        "at": 10, "ok": False, "state": "failed", "reason": "It stopped.", "result": None}
    with pytest.raises(ValueError):
        end(10, ok=False)                                                      # failed without a reason
    check = A.check_end
    assert check({"at": 1, "ok": False, "state": "partial", "reason": "Part.", "result": None}) == ""
    for bad in ({"at": 1, "ok": True, "state": "skipped", "reason": "", "result": None},
                {"at": 1, "ok": True, "state": "skipped", "reason": "x", "result": {"count": 1, "unit": "a"}},
                {"at": 1, "ok": True, "state": "done", "reason": "x", "result": None},
                {"at": 1, "ok": True, "state": "failed", "reason": "x", "result": None},
                {"at": 1, "ok": False, "state": "done", "reason": None, "result": None},
                {"at": None, "ok": True, "state": "done", "reason": None, "result": None},
                {"at": 1, "ok": True, "state": "ok", "reason": None, "result": None}):
        assert check(bad), bad
