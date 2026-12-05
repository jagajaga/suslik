# SPDX-License-Identifier: AGPL-3.0-only
"""The liveness job (scripts/liveness.py): a module's MCP server that hangs is found by a real MCP call (an open port
does not pass), restarted after FAILURES checks, left alone during a growing grace, and after MAX_PER_HOUR restarts
marked broken and told to the owner once. The apps' Restart and the assistant's restart forget its failures. The
servers here are fakes on the loopback; Docker is a recorder. Every name and key is invented."""
import http.server
import json
import os
import socketserver
import sys
import threading

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import liveness  # noqa: E402

KEY = "k" * 32


class FakeMcp:
    """A streamable-HTTP MCP server: `ok` answers (tools/list as an event stream), `hang` takes every request and
    never answers (the incident), `deny` answers 401 to a wrong key. `toolhang`: the MCP layer answers and lists its
    tools, but a tool call never returns (a stuck headless browser behind it, 2026-12-02); `tooltimeout` and
    `toolerror`: a tool call returns an error result, one that says it timed out and one that does not."""

    def __init__(self, mode="ok"):
        self.mode, self.calls, self.release = mode, [], threading.Event()
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_DELETE(self):
                fake.calls.append(("DELETE", self.headers.get("Mcp-Session-Id")))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.calls.append((body.get("method"), self.headers.get("Mcp-Session-Id")))
                if fake.mode == "hang":
                    fake.release.wait(30)
                    return
                if fake.mode == "rebind" and not (self.headers.get("Host") or "").startswith("localhost"):
                    self.send_response(421)            # an MCP server's DNS-rebinding guard, as the LinkedIn module
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if fake.mode == "fail":
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if body.get("method") == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if body["method"] == "initialize":
                    out = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": "x"}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Mcp-Session-Id", "s1")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                    return
                if body["method"] == "tools/call":
                    if fake.mode == "toolhang":
                        fake.release.wait(30)
                        return
                    said = {"tooltimeout": "Tool get_status timed out after 180s", "toolerror": "not signed in"}
                    result = {"content": [{"type": "text", "text": said.get(fake.mode, "fine")}],
                              "isError": fake.mode in said}
                    msg = {"jsonrpc": "2.0", "id": body["id"], "result": result}
                else:
                    msg = {"jsonrpc": "2.0", "id": body["id"], "result": {"tools": [{"name": "t"}]}}
                out = f"event: message\ndata: {json.dumps(msg)}\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        self.server = S(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def mcp():
    servers = []

    def make(mode="ok"):
        servers.append(FakeMcp(mode))
        return servers[-1]
    yield make
    for s in servers:
        s.close()


# ── the probe ──────────────────────────────────────────────────────────────────────────────────
def test_a_server_that_lists_its_tools_passes_and_its_session_is_closed(mcp):
    s = mcp("ok")
    assert liveness.probe_mcp(s.url, KEY, 5) == ""
    assert [c[0] for c in s.calls] == ["initialize", "notifications/initialized", "tools/list", "DELETE"]
    assert s.calls[2][1] == "s1"


def test_a_server_that_takes_the_request_and_never_answers_fails_within_the_timeout(mcp):
    s = mcp("hang")
    assert liveness.probe_mcp(s.url, KEY, 1) == "it did not answer in time"


def test_a_port_nobody_answers_on_fails(mcp):
    s = mcp("ok")
    url = s.url
    s.close()
    assert liveness.probe_mcp(url, KEY, 1)== "it cannot be reached"


def test_a_server_that_answers_4xx_is_alive_and_never_restarted(mcp):
    # 2026-12-02: the LinkedIn module answered 421 to the probe's Host and was restarted although it worked.
    # A quick 4xx is the probe's fault (a key, a Host, a path); only silence or a 5xx count as failing.
    assert liveness.probe_mcp(mcp("ok").url, "wrong", 5) == ""


def test_the_probe_names_localhost_so_a_rebinding_guard_lets_it_in(mcp):
    s = mcp("rebind")
    assert liveness.probe_mcp(s.url, KEY, 5) == ""
    assert [c[0] for c in s.calls][:3] == ["initialize", "notifications/initialized", "tools/list"]


def test_a_server_failing_with_5xx_counts_as_failing(mcp):
    assert liveness.probe_mcp(mcp("fail").url, KEY, 5) == "it answered with a server error"


def test_a_backend_that_hangs_behind_a_live_mcp_layer_fails_the_tool_call(mcp):
    s = mcp("toolhang")
    assert liveness.probe_mcp(s.url, KEY, 1) == ""                      # tools/list alone: it looks alive
    assert "tools/call" not in [c[0] for c in s.calls]                   # and no tool is called unless named
    assert liveness.probe_mcp(s.url, KEY, 1, "get_status") == "it did not answer in time"


def test_a_tool_that_answers_passes_and_its_arguments_are_sent(mcp):
    s = mcp("ok")
    assert liveness.probe_mcp(s.url, KEY, 5, "get_status", {"verbose": False}) == ""
    assert [c[0] for c in s.calls] == ["initialize", "notifications/initialized", "tools/list", "tools/call", "DELETE"]


def test_a_tool_error_is_an_answer_unless_it_says_it_timed_out(mcp):
    assert liveness.probe_mcp(mcp("toolerror").url, KEY, 5, "get_status") == ""
    assert liveness.probe_mcp(mcp("tooltimeout").url, KEY, 5, "get_status") == "a test request took too long inside it"


def test_a_4xx_is_still_alive_when_a_tool_is_named(mcp):
    assert liveness.probe_mcp(mcp("ok").url, "wrong", 5, "get_status") == ""


def test_memory_is_read_in_any_unit_docker_prints():
    assert liveness._mib("1.8GiB") == 1.8 * 1024 and liveness._mib("125MiB") == 125 and liveness._mib("512KiB") == 0.5
    assert liveness._mib("--") is None


# ── deciding ───────────────────────────────────────────────────────────────────────────────────
def test_three_failures_in_a_row_restart_then_a_doubling_grace_then_broken():
    rec, t, actions = {}, 1000.0, []
    for _ in range(40):                               # a check every 2 minutes for 80 minutes, always failing
        rec, action = liveness.step(rec, "hung", t)
        actions.append((t, action)) if action else None
        t += 120
    kinds = [a for _, a in actions]
    assert kinds == ["restart", "restart", "restart", "broken"]
    starts = [at for at, a in actions if a == "restart"]
    assert starts[1] - starts[0] > starts[0] - 1000 and starts[2] - starts[1] > starts[1] - starts[0]  # backoff
    assert rec["broken"] is True


def test_an_answer_clears_the_failures_and_a_broken_service_that_answers_is_recovered():
    rec, _ = liveness.step({"fails": 2}, "", 10)
    assert rec["fails"] == 0
    rec, action = liveness.step({"broken": True, "fails": 5}, "", 10)
    assert action == "recovered" and rec["broken"] is False


def test_a_stopped_or_starting_container_is_never_judged():
    t = liveness.Target("m-mcp", "M", "mcp", "http://x/mcp")
    never = lambda *a: pytest.fail("probed")        # noqa: E731
    assert liveness.check(t, {"state": "exited", "status": "Exited (0)"}, never) is None
    assert liveness.check(t, {"state": "running", "status": "Up 5s (health: starting)"}, never) is None
    assert liveness.check(t, None, never) is None
    assert liveness.check(t, {"state": "running", "status": "Up 1h (unhealthy)"}, never) == "it reports itself unhealthy"


# ── the job, end to end with a hanging server ──────────────────────────────────────────────────
class Docker:
    """docker ps / restart, recorded. One owner-module container and one extension service."""

    def __init__(self, ext_status="Up 2 hours (healthy)", stats="5\t125MiB / 3GiB"):
        self.argv, self.ext_status, self.stats = [], ext_status, stats

    def __call__(self, argv, timeout=None):
        self.argv.append(argv)
        if argv[:2] == ["docker", "ps"]:
            rows = [["p-demo-mcp-1", "running", "Up 44 hours", "demo-mcp", "", "demo", "False"],
                    ["p-demo-mcp-run-1", "running", "Up 1 minute", "demo-mcp", "", "demo", "True"],
                    ["p-notes-svc-1", "running", self.ext_status, "notes-svc", "notes", "", "False"]]
            return 0, "".join("\t".join(r) + "\n" for r in rows)
        if argv[:2] == ["docker", "restart"]:
            return 0, argv[-1]
        if argv[:2] == ["docker", "stats"]:
            return 0, "".join(f"{name}\t{self.stats}\n" for name in argv[5:])
        return 1, "unexpected"

    def restarts(self):
        return [a[-1] for a in self.argv if a[:2] == ["docker", "restart"]]


class Mod:
    def __init__(self, folder, url, **live):
        self.id, self.folder = "demo", str(folder)
        port = url.rsplit(":", 1)[1].split("/")[0]
        self.d = {"id": "demo", "title": "Demo", "containers": [{"name": "demo-mcp"}],
                  "mcp": {"container": "demo-mcp", "port": int(port), "path": "/mcp", "bearer": "token"},
                  **({"liveness": live} if live else {})}


def _module(tmp_path, url, **live):
    folder = tmp_path / "modules" / "demo"
    folder.mkdir(parents=True)
    (folder / "token").write_text(KEY + "\n")
    m = Mod(folder, url, **live)
    return m


def _passes(tmp_path, m, docker, n, notify, clock):
    """`n` runs of the job, two minutes apart, with the module's address on the loopback (not `modules`)."""
    real = liveness.owner_targets

    def here(mods):
        return [t._replace(url=t.url.replace("demo-mcp.modules", "127.0.0.1")) for t in real(mods)]
    liveness.owner_targets = here
    try:
        for _ in range(n):
            assert liveness.run(call=docker, mods=[m], notify=notify, path=str(tmp_path / "liveness.json"),
                                now=lambda: clock[0]) == 0
            clock[0] += 120
    finally:
        liveness.owner_targets = real


def test_a_hanging_mcp_module_is_restarted_by_the_job(tmp_path, mcp):
    s = mcp("hang")
    m = _module(tmp_path, s.url, timeout="1s")
    docker, told, clock = Docker(), [], [1000.0]
    _passes(tmp_path, m, docker, 3, told.append, clock)
    assert docker.restarts() == ["p-demo-mcp-1"]                  # that one container, not the one-off run
    state = json.loads((tmp_path / "liveness.json").read_text())
    assert state["history"][-1]["event"] == "restarted" and state["history"][-1]["service"] == "demo-mcp"
    assert "it did not answer in time" in state["history"][-1]["why"] and not told


def test_a_healthy_module_is_left_alone(tmp_path, mcp):
    m = _module(tmp_path, mcp("ok").url)
    docker, told = Docker(), []
    _passes(tmp_path, m, docker, 5, told.append, [1000.0])
    assert docker.restarts() == [] and not told


def test_after_three_restarts_in_an_hour_it_is_broken_and_the_owner_is_told_once(tmp_path, mcp):
    m = _module(tmp_path, mcp("hang").url, timeout="1s", failures=1)
    docker, told, clock = Docker(), [], [1000.0]
    _passes(tmp_path, m, docker, 14, told.append, clock)
    assert len(docker.restarts()) == liveness.MAX_PER_HOUR
    assert len(told) == 1 and "Demo stopped answering" in told[0] and "Restart" in told[0]
    assert json.loads((tmp_path / "liveness.json").read_text())["services"]["demo-mcp"]["broken"] is True


def test_an_unhealthy_extension_service_is_restarted_too(tmp_path):
    docker, clock = Docker(ext_status="Up 3 hours (unhealthy)"), [1000.0]
    for _ in range(3):
        liveness.run(call=docker, mods=[], notify=lambda _: None, path=str(tmp_path / "l.json"), now=lambda: clock[0])
        clock[0] += 120
    assert docker.restarts() == ["p-notes-svc-1"]


def test_a_restart_asked_for_forgets_the_failures_and_the_broken_mark(tmp_path):
    path = str(tmp_path / "liveness.json")
    with liveness._locked(path) as state:
        state["services"]["demo-mcp"] = {"broken": True, "fails": 4, "restarts": [1.0, 2.0, 3.0]}
    docker = Docker()
    assert liveness.restart(["demo-mcp"], "app", call=docker, path=path, now=lambda: 50.0) == (["demo-mcp"], "")
    assert docker.restarts() == ["p-demo-mcp-1"]
    rec = json.loads(open(path).read())["services"]["demo-mcp"]
    assert rec["broken"] is False and rec["fails"] == 0 and rec["restarts"] == [] and rec["grace_until"] == 50 + liveness.GRACE_S
    assert liveness.services_of(liveness.containers(docker, proj="p"), "demo") == ["demo-mcp"]
    assert liveness.restart(["nope"], "app", call=docker, path=path)[0] == []


def test_the_job_is_in_the_manifest_every_two_minutes():
    import jobs as manifest
    job = manifest.known()["liveness"]
    assert job.module == "core" and job.every == 120 and job.run == [["python3", "scripts/liveness.py"]]


# ── a hung backend behind a live MCP layer, and a leak (2026-12-02: tools/list passed for hours) ──────────────────
def test_a_module_whose_tool_call_hangs_is_restarted_although_it_lists_its_tools(tmp_path, mcp):
    s = mcp("toolhang")
    m = _module(tmp_path, s.url, timeout="1s", tool="get_status", every="2m")
    docker, told, clock = Docker(), [], [1000.0]
    _passes(tmp_path, m, docker, 3, told.append, clock)
    assert docker.restarts() == ["p-demo-mcp-1"]
    assert "it did not answer in time" in json.loads((tmp_path / "liveness.json").read_text())["history"][-1]["why"]


def test_without_a_named_tool_the_same_module_is_never_called_nor_restarted(tmp_path, mcp):
    s = mcp("toolhang")
    docker, told = Docker(), []
    _passes(tmp_path, _module(tmp_path, s.url, timeout="1s"), docker, 4, told.append, [1000.0])
    assert docker.restarts() == [] and "tools/call" not in [c[0] for c in s.calls]
    assert not any(a[:2] == ["docker", "stats"] for a in docker.argv)      # no limits: Docker is not asked either


def test_the_tool_is_called_only_when_due_and_the_checks_between_keep_its_failures(tmp_path, mcp):
    s = mcp("toolhang")
    m = _module(tmp_path, s.url, timeout="1s", tool="get_status", every="10m", failures=2)
    docker, clock = Docker(), [1000.0]
    _passes(tmp_path, m, docker, 5, lambda _: None, clock)              # 0, 2, 4, 6, 8 min: one call, one failure
    assert [c[0] for c in s.calls].count("tools/call") == 1 and docker.restarts() == []
    _passes(tmp_path, m, docker, 1, lambda _: None, clock)              # 10 min: the second failure in a row
    assert docker.restarts() == ["p-demo-mcp-1"]


def test_a_container_far_above_its_process_limit_is_restarted(tmp_path, mcp):
    m = _module(tmp_path, mcp("ok").url, maxPids=200, maxMemoryMb=1500)
    docker = Docker(stats="292\t1.8GiB / 3GiB")
    _passes(tmp_path, m, docker, 3, lambda _: None, [1000.0])
    assert docker.restarts() == ["p-demo-mcp-1"]
    why = json.loads((tmp_path / "liveness.json").read_text())["history"][-1]["why"]
    assert "292 processes and threads, more than its limit of 200" in why


def test_memory_above_the_limit_restarts_and_use_below_both_limits_does_not(tmp_path, mcp):
    url = mcp("ok").url
    docker = Docker(stats="40\t1.8GiB / 3GiB")
    _passes(tmp_path, _module(tmp_path, url, maxPids=200, maxMemoryMb=1500), docker, 3, lambda _: None, [1000.0])
    assert docker.restarts() == ["p-demo-mcp-1"]
    calm = tmp_path / "calm"
    docker = Docker(stats="150\t900MiB / 3GiB")
    _passes(calm, _module(calm, url, maxPids=200, maxMemoryMb=1500), docker, 3, lambda _: None, [1000.0])
    assert docker.restarts() == []


# ── the assistant restarts a hung module itself (2026-12-02: it said it could not) ─────────────────────────────────
def _skill():
    text = open(os.path.join(ROOT, "openclaw", "skills", "self-admin", "SKILL.md"), encoding="utf-8").read()
    head, body = text.split("\n---\n", 1)
    description = next(line for line in head.splitlines() if line.startswith("description:"))
    return description, " ".join(body.split())


def test_the_skill_is_found_when_a_modules_tools_hang_and_names_the_restart():
    # Only the description is in the assistant's context until it opens the skill; the chat that said "I can't
    # restart it" never opened it, because nothing there spoke of a module whose tools hang.
    description, _ = _skill()
    for words in ("MCP.<module>", "hang", "time out", "restart <module>-mcp", "approves"):
        assert words in description, words


def test_the_skill_says_to_restart_at_once_and_never_that_it_cannot():
    _, body = _skill()
    hung = body[body.index("**A module that stopped answering**"):body.index("## 2.")]
    assert "you can restart it, and you do" in hung and "do not wait for it" in hung
    assert "`restart <module>-mcp`" in hung and "card" in hung
    assert "Never tell the owner you cannot restart it" in hung
    assert "| `restart <service>` |" in body                     # the verb it is told to use exists in the list
