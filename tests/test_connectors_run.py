# SPDX-License-Identifier: AGPL-3.0-only
"""The connector orchestrator (scripts/connectors_run.py, spec §6 and §7): the sandbox's create body field by field, that
the docker proxy accepts it and refuses every loosened variant, where the secret goes, the egress grant, the run lock,
the schedule and the OAuth flows. No Docker: a fake daemon stands in (the real one is tests/test_cx_sandbox_live.py)."""
import base64
import copy
import hashlib
import http.server
import importlib.util
import json
import os
import socket
import sys
import threading
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod             # dataclasses look their module up here
    spec.loader.exec_module(mod)
    return mod


orch = load("connectors_run_t", "scripts/connectors_run.py")
dockerproxy = load("dockerproxy_for_run", "stack/dockerproxy/proxy.py")
TOKEN = "t0k3n-" + "a" * 40
SECRET = "pat-SECRET-" + "q" * 24                          # a pasted token, as the engine's pattern allows


# ── fixtures ─────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "state" / "connectors"
    root.mkdir(parents=True)
    key = tmp_path / "vault.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    (tmp_path / "secrets.env").write_text("OURA_CLIENT_ID=cid-123\nOURA_CLIENT_SECRET=csecret-456\n")
    return orch.Paths(root=str(root), engine=os.path.join(ROOT, "connectors/engine"),
                      schema=os.path.join(ROOT, "connectors/schema.json"),
                      catalog=os.path.join(ROOT, "connectors/catalog"), image="bot/scheduler:t", project="bot",
                      proxy_url="http://cx-egress:3128", control="/nonexistent", key=str(key),
                      secrets_env=str(tmp_path / "secrets.env"), docker_host="tcp://127.0.0.1:1")


def policy_for(paths):
    return dockerproxy.Policy("bot", [paths.root, ROOT], realpath=lambda p: p, connectors_root=paths.root,
                              engine_paths=[paths.engine, paths.schema])


def oura(paths):
    return orch.load_definition("oura", paths)


class FakeControl:
    def __init__(self):
        self.calls = []

    def grant(self, token, domains, ttl):
        self.calls.append(("grant", token, list(domains), ttl))

    def revoke(self, token):
        self.calls.append(("revoke", token))

    def log(self, token):
        self.calls.append(("log", token))
        return [{"host": "api.ouraring.com", "ok": True, "bytes": 100, "why": "approved"},
                {"host": "api.ouraring.com", "ok": True, "bytes": 50, "why": "approved"},
                {"host": "example.org", "ok": False, "bytes": 0, "why": "not approved"}]


class FakeDocker:
    """Records what the orchestrator asks of Docker; `on_run` plays the container (writes out/, returns the exit)."""

    def __init__(self, on_run=None, code=0, timed_out=False, delay=0.0, oom=False):
        self.created, self.secrets, self.removed, self.killed = [], [], [], []
        self.on_run, self.code, self.timed_out, self.delay, self.oom = on_run, code, timed_out, delay, oom
        self.active = self.peak = 0
        self._lock = threading.Lock()

    def leftovers(self):
        return []

    def create(self, name, body):
        self.created.append((name, copy.deepcopy(body)))
        return "c" + str(len(self.created))

    def run_to_end(self, cid, line, deadline):
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            self.secrets.append(line)
            time.sleep(self.delay)
            if self.on_run:
                self.on_run(self.created[-1][1])
            return self.timed_out, (None if self.timed_out else self.code)
        finally:
            with self._lock:
                self.active -= 1

    def inspect_state(self, cid):
        return {"OOMKilled": self.oom}

    def remove(self, cid):
        self.removed.append(cid)


def status_writer(**fields):
    """What the engine writes at the end of a run, into the out/ the body binds."""
    def play(body):
        out = [b.split(":")[0] for b in body["HostConfig"]["Binds"] if b.endswith(":/out:rw")][0]
        status = {"at": "2099-01-01T00:00:00Z", "result": "ok", "requests": 3, "items": 5, "episodes": 2, "ready": 7}
        status.update(fields)
        with open(os.path.join(out, "status.json"), "w") as f:
            json.dump(status, f)
    return play


def env_for(paths, docker=None, control=None, **kw):
    return orch.Env(paths, docker=docker or FakeDocker(on_run=status_writer()), control=control or FakeControl(), **kw)


# ── the create body, field by field (spec §6) ────────────────────────────────────────────────────
def test_spec_matches_the_sandbox_table(paths):
    body = orch.spec("oura", oura(paths), 7, paths, token=TOKEN)
    hc = body["HostConfig"]
    base = os.path.join(paths.root, "oura")
    assert body["Image"] == "bot/scheduler:t"
    assert body["User"] == "65534:65534"
    assert body["Labels"] == {"com.docker.compose.project": "bot", "suslik.connector": "oura"}
    assert body["Cmd"] == ["python3", "-m", "connectors.engine.run", "--def", "/def/connector.json", "--state", "/state",
                           "--out", "/out"]
    assert body["OpenStdin"] is True and body["StdinOnce"] is True and body["AttachStdin"] is True
    assert body["Tty"] is False
    assert hc["ReadonlyRootfs"] is True
    assert hc["Tmpfs"] == {"/tmp": "rw,noexec,nosuid,nodev,size=16m"}
    assert hc["CapDrop"] == ["ALL"] and hc.get("CapAdd") is None
    assert hc["SecurityOpt"] == ["no-new-privileges:true"]
    assert hc["Memory"] == hc["MemorySwap"] == 256 * 1024 * 1024
    assert hc["NanoCpus"] == 500_000_000
    assert hc["PidsLimit"] == 64
    assert hc["NetworkMode"] == "bot_cx-sandbox"
    assert list(body["NetworkingConfig"]["EndpointsConfig"]) == ["bot_cx-sandbox"]
    assert hc["Privileged"] is False
    assert hc["Binds"] == [f"{paths.engine}:/app/connectors/engine:ro", f"{paths.schema}:/app/connectors/schema.json:ro",
                           f"{base}/definition.json:/def/connector.json:ro", f"{base}/state:/state:rw",
                           f"{base}/out:/out:rw"]
    env = dict(e.split("=", 1) for e in body["Env"])
    assert env["HTTPS_PROXY"] == "http://cx-egress:3128" and env["CX_PROXY_TOKEN"] == TOKEN
    assert "DOCKER_HOST" not in env


def test_a_custom_connector_also_mounts_its_script_read_only(paths):
    defn = {"id": "my-x", "transform": True, "auth": [{"kind": "none"}], "domains": ["a.example.com"]}
    body = orch.spec("my-x", defn, 1, paths)
    base = os.path.join(paths.root, "my-x")
    assert f"{base}/transform.py:/def/transform.py:ro" in body["HostConfig"]["Binds"]
    assert body["Cmd"][-2:] == ["--transform", "/def/transform.py"]
    assert "CX_PROXY_TOKEN" not in " ".join(body["Env"])           # no token granted yet: none named


def test_the_secret_is_only_on_the_attach_stream(paths):
    """The connector's secret reaches the container on stdin and nowhere in what creates it."""
    orch.Vault(paths.key, paths.root).seal("oura", "token", SECRET.encode())
    docker = FakeDocker(on_run=status_writer())
    env = env_for(paths, docker=docker)
    result = orch.run("oura", reason="test", env=env)
    assert result.state == "ok"
    assert docker.secrets == [json.dumps({"token": SECRET}).encode() + b"\n"]
    name, body = docker.created[0]
    for place in (body["Env"], body["Cmd"], body["Labels"], body["HostConfig"]["Binds"], [name]):
        assert SECRET not in json.dumps(place)
    assert SECRET not in json.dumps(body)
    for _, _, files in os.walk(os.path.join(paths.root, "oura", "out")):
        assert files == ["status.json"]
    assert SECRET not in open(os.path.join(paths.root, "oura", "out", "status.json")).read()


# ── the docker proxy's policy (spec §6 "the docker proxy's policy gains") ─────────────────────────
def test_the_docker_proxy_accepts_the_orchestrators_spec(paths):
    p = policy_for(paths)
    assert p.create_ok(orch.spec("oura", oura(paths), 1, paths, token=TOKEN)) == ""
    custom = {"id": "my-x", "transform": True}
    assert p.create_ok(orch.spec("my-x", custom, 1, paths, token=TOKEN)) == ""


def mutate(fn):
    def go(body):
        fn(body)
        return body
    return go


LOOSENED = {
    "writable root": lambda b: b["HostConfig"].update(ReadonlyRootfs=False),
    "no readonly flag": lambda b: b["HostConfig"].pop("ReadonlyRootfs"),
    "an extra bind": lambda b: b["HostConfig"]["Binds"].append("/etc:/host:ro"),
    "another connector's state": lambda b: b["HostConfig"]["Binds"].append(
        b["HostConfig"]["Binds"][-2].replace("/oura/", "/other/").replace(":/state", ":/state2")),
    "the sealed directory": lambda b: b["HostConfig"]["Binds"].append(
        b["HostConfig"]["Binds"][-1].replace("/out:/out", "/sealed:/sealed")),
    "state read-only swapped to engine write": lambda b: b["HostConfig"]["Binds"].__setitem__(
        0, b["HostConfig"]["Binds"][0].replace(":ro", ":rw")),
    "definition writable": lambda b: b["HostConfig"]["Binds"].__setitem__(
        2, b["HostConfig"]["Binds"][2].replace(":ro", ":rw")),
    "state mounted elsewhere": lambda b: b["HostConfig"]["Binds"].__setitem__(
        3, b["HostConfig"]["Binds"][3].replace(":/state:", ":/etc:")),
    "a docker socket bind": lambda b: b["HostConfig"]["Binds"].append("/var/run/docker.sock:/s:rw"),
    "a second network": lambda b: b["NetworkingConfig"]["EndpointsConfig"].update({"bot_egress": {}}),
    "the egress network": lambda b: (b["HostConfig"].update(NetworkMode="bot_egress"),
                                     b["NetworkingConfig"].update(EndpointsConfig={"bot_egress": {}})),
    "no network mode": lambda b: b["HostConfig"].pop("NetworkMode"),
    "no pids limit": lambda b: b["HostConfig"].pop("PidsLimit"),
    "too many pids": lambda b: b["HostConfig"].update(PidsLimit=65),
    "unlimited pids": lambda b: b["HostConfig"].update(PidsLimit=-1),
    "root user": lambda b: b.update(User="0:0"),
    "no user": lambda b: b.pop("User"),
    "another user": lambda b: b.update(User="1000:1000"),
    "memory over 256 MB": lambda b: b["HostConfig"].update(Memory=256 * 1024 * 1024 + 1, MemorySwap=256 * 1024 * 1024 + 1),
    "no memory limit": lambda b: b["HostConfig"].pop("Memory"),
    "swap": lambda b: b["HostConfig"].update(MemorySwap=512 * 1024 * 1024),
    "too much cpu": lambda b: b["HostConfig"].update(NanoCpus=1_000_000_000),
    "no cpu limit": lambda b: b["HostConfig"].pop("NanoCpus"),
    "no-new-privileges missing": lambda b: b["HostConfig"].update(SecurityOpt=[]),
    "capabilities kept": lambda b: b["HostConfig"].update(CapDrop=[]),
    "a capability added": lambda b: b["HostConfig"].update(CapAdd=["NET_ADMIN"]),
    "privileged": lambda b: b["HostConfig"].update(Privileged=True),
    "host network": lambda b: b["HostConfig"].update(NetworkMode="host"),
    "a volume mount": lambda b: b["HostConfig"].update(Mounts=[{"Type": "volume", "Source": "bot_x", "Target": "/x"}]),
    "a published port": lambda b: b["HostConfig"].update(PortBindings={"80/tcp": [{"HostPort": "80"}]}),
    "an executable tmp": lambda b: b["HostConfig"].update(Tmpfs={"/tmp": "rw,exec,size=16m"}),
    "a tmpfs over the engine": lambda b: b["HostConfig"]["Tmpfs"].update({"/app/connectors/engine": "rw,noexec"}),
    "a device": lambda b: b["HostConfig"].update(Devices=[{"PathOnHost": "/dev/sda"}]),
    "no connector label": lambda b: b["Labels"].pop("suslik.connector"),
    "another project": lambda b: b["Labels"].update({"com.docker.compose.project": "other"}),
}


@pytest.mark.parametrize("what", sorted(LOOSENED))
def test_the_docker_proxy_refuses_every_loosened_sandbox(paths, what):
    body = orch.spec("oura", oura(paths), 1, paths, token=TOKEN)
    LOOSENED[what](body)
    assert policy_for(paths).create_ok(body) != "", what


def test_a_container_labelled_as_a_connector_run_needs_the_sandbox_network(paths):
    """Leaving the network out would put the container on Docker's default bridge: refused, not loosened."""
    body = orch.spec("oura", oura(paths), 1, paths)
    body["HostConfig"].pop("NetworkMode")
    body.pop("NetworkingConfig")
    assert policy_for(paths).create_ok(body) != ""


def test_without_a_configured_root_no_sandbox_is_created(paths):
    body = orch.spec("oura", oura(paths), 1, paths)
    bare = dockerproxy.Policy("bot", [paths.root, ROOT], realpath=lambda p: p)
    assert "not configured" in bare.create_ok(body)


# ── a run ────────────────────────────────────────────────────────────────────────────────────────
def test_a_run_grants_the_domains_then_revokes_and_removes(paths):
    docker, control = FakeDocker(on_run=status_writer()), FakeControl()
    result = orch.run("oura", reason="test", env=orch.Env(paths, docker=docker, control=control))
    assert result.state == "ok" and result.episodes == 2
    grant, log, revoke = control.calls[0], control.calls[1], control.calls[2]
    assert grant[0] == "grant" and grant[2] == ["api.ouraring.com", "cloud.ouraring.com"] and 600 < grant[3] <= 900
    token = grant[1]
    assert log == ("log", token) and revoke == ("revoke", token)
    name, body = docker.created[0]
    assert name.startswith("cx-run-oura-") and f"CX_PROXY_TOKEN={token}" in body["Env"]
    assert docker.removed == ["c1"]
    assert [r["host"] for r in result.requests] == ["api.ouraring.com", "api.ouraring.com", "example.org"]
    status = json.load(open(os.path.join(paths.root, "oura", "out", "status.json")))
    assert status["hosts"] == {"api.ouraring.com": {"requests": 2, "bytes": 150, "refused": 0},
                               "example.org": {"requests": 1, "bytes": 0, "refused": 1}}
    assert status["result"] == "ok" and status["episodes"] == 2


def test_the_sandbox_directories_are_writable_by_nobody_and_nothing_else_is(paths):
    orch.run("oura", reason="test", env=env_for(paths))
    base = os.path.join(paths.root, "oura")
    assert oct(os.stat(base).st_mode & 0o777) == "0o700"
    assert oct(os.stat(base + "/state").st_mode & 0o777) == "0o777"
    assert oct(os.stat(base + "/out").st_mode & 0o777) == "0o777"
    assert oct(os.stat(base + "/definition.json").st_mode & 0o777) in ("0o644", "0o664", "0o600")
    assert json.load(open(base + "/definition.json"))["id"] == "oura"       # the catalog's, copied


@pytest.mark.parametrize("code, state", [(0, "ok"), (1, "failed"), (3, "needs_signin")])
def test_the_exit_code_is_the_state(paths, code, state):
    result = orch.run("oura", reason="test", env=env_for(paths, docker=FakeDocker(on_run=status_writer(), code=code)))
    assert result.state == state


def test_a_run_killed_before_it_reported_still_leaves_a_status(paths):
    out = os.path.join(paths.root, "oura", "out")
    docker = FakeDocker(code=137, oom=True)
    result = orch.run("oura", reason="test", env=env_for(paths, docker=docker))
    assert result.state == "failed"
    status = json.load(open(os.path.join(out, "status.json")))
    assert status["result"].startswith("failed:") and "memory" in status["result"]
    assert docker.removed == ["c1"]


def test_a_stale_status_is_not_taken_for_this_runs(paths):
    base = os.path.join(paths.root, "oura")
    os.makedirs(base + "/out")
    with open(base + "/out/status.json", "w") as f:
        json.dump({"at": "2000-01-01T00:00:00Z", "result": "ok", "requests": 1, "items": 1, "episodes": 1, "ready": 1}, f)
    os.utime(base + "/out/status.json", (1, 1))
    result = orch.run("oura", reason="test", env=env_for(paths, docker=FakeDocker(code=137)))
    assert result.state == "failed"
    assert json.load(open(base + "/out/status.json"))["result"].startswith("failed:")


def test_a_timeout_is_reported_and_cleaned_up(paths):
    docker, control = FakeDocker(timed_out=True), FakeControl()
    result = orch.run("oura", reason="test", env=orch.Env(paths, docker=docker, control=control))
    assert result.state == "timeout"
    assert "ten minutes" in json.load(open(os.path.join(paths.root, "oura", "out", "status.json")))["result"]
    assert docker.removed == ["c1"] and control.calls[-1][0] == "revoke"


def test_a_container_is_removed_when_following_it_times_out(paths):
    """A busy daemon that answers too late (a socket timeout is an OSError) must not leave the container behind."""
    class Slow(FakeDocker):
        def run_to_end(self, cid, line, deadline):
            raise TimeoutError("timed out")
    docker, control = Slow(), FakeControl()
    result = orch.run("oura", reason="test", env=orch.Env(paths, docker=docker, control=control))
    assert result.state == "failed" and docker.removed == ["c1"]
    assert [c[0] for c in control.calls][-2:] == ["log", "revoke"]


def test_a_container_is_removed_even_when_the_proxy_log_or_inspect_fails(paths):
    class Broken(FakeDocker):
        def inspect_state(self, cid):
            raise TimeoutError("timed out")

    class BrokenControl(FakeControl):
        def log(self, token):
            raise RuntimeError("down")
    docker = Broken(on_run=status_writer())
    orch.run("oura", reason="test", env=orch.Env(paths, docker=docker, control=BrokenControl()))
    assert docker.removed == ["c1"]


def test_the_engine_is_readable_to_the_sandbox_when_it_starts(paths, tmp_path):
    """2027-01-02: an update under umask 077 left the engine's files owner-only, and every run ended unread."""
    engine, schema, secret = tmp_path / "engine", tmp_path / "schema.json", tmp_path / "secret"
    (engine / "sub").mkdir(parents=True)
    for f in (engine / "run.py", engine / "sub" / "x.py", schema, secret):
        f.write_text("x")
        f.chmod(0o600)
    (engine / "link").symlink_to(secret)
    (engine / "sub").chmod(0o700)
    engine.chmod(0o700)
    paths.engine, paths.schema = str(engine), str(schema)
    seen = {}

    class Looks(FakeDocker):
        def create(self, name, body):
            for f in (engine, engine / "sub", engine / "run.py", engine / "sub" / "x.py", schema, secret):
                seen[f.name] = oct(f.stat().st_mode & 0o777)
            return super().create(name, body)
    orch.run("oura", reason="test", env=orch.Env(paths, docker=Looks(on_run=status_writer()), control=FakeControl()))
    assert seen == {"engine": "0o755", "sub": "0o755", "run.py": "0o644", "x.py": "0o644", "schema.json": "0o644",
                    "secret": "0o600"}


def test_a_create_that_timed_out_is_removed_by_its_name(paths):
    """The daemon may have made the container after the answer stopped being waited for: the name finds it."""
    class LateCreate(FakeDocker):
        def create(self, name, body):
            self.created.append((name, body))
            raise TimeoutError("timed out")
    docker = LateCreate()
    orch.run("oura", reason="test", env=orch.Env(paths, docker=docker, control=FakeControl()))
    assert len(docker.removed) == 1 and docker.removed[0].startswith("cx-run-oura-")


def test_every_docker_call_of_a_run_waits_as_long_as_a_busy_daemon_takes():
    """Creating the container is the daemon's heaviest call (it lays out the container's root): on a box under load it
    answers in more than a minute, so it waits as long as start, inspect, kill and remove do (SLOW_CALL_S)."""
    docker = orch.Docker("tcp://127.0.0.1:9")
    seen = []

    def request(method, path, body=None, timeout=60):
        seen.append((method, path.split("?")[0], timeout))
        return (201, {"Id": "c1"}) if path.startswith("/containers/create") else (204, {})
    docker.request = request
    assert docker.create("cx-run-oura-1", {}) == "c1"
    docker.start("c1")
    docker.inspect_state("c1")
    docker.kill("c1")
    docker.remove("c1")
    docker.leftovers()
    assert [s for s in seen if s[2] < orch.SLOW_CALL_S] == []


def test_remove_tries_again_when_the_daemon_is_too_busy_to_answer():
    docker = orch.Docker("tcp://127.0.0.1:9")
    answers = [TimeoutError("timed out"), (500, None), (204, None)]

    def request(method, path, body=None, timeout=60):
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    docker.request = request
    assert docker.remove("abc") is True and answers == []
    answers[:] = [TimeoutError("x")] * 4
    assert docker.remove("abc") is False


def test_a_status_planted_as_a_link_is_not_followed(paths, tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text(json.dumps({"at": "x", "result": "ok"}))
    out = os.path.join(paths.root, "oura", "out")
    os.makedirs(out)
    os.symlink(target, os.path.join(out, "status.json"))
    assert orch.read_status(os.path.join(out, "status.json")) is None


def test_no_sign_in_means_needs_signin_without_starting_a_sandbox(paths):
    docker = FakeDocker()
    # oura via oauth: access token sealed but no refresh token and already expired
    vault = orch.Vault(paths.key, paths.root)
    vault.seal("oura", "access_token", b"old")
    vault.seal("oura", "expires_at", b"1")
    result = orch.run("oura", reason="test", env=env_for(paths, docker=docker))
    assert result.state == "needs_signin" and docker.created == []
    assert "needs_signin" in json.load(open(os.path.join(paths.root, "oura", "out", "status.json")))["result"]


def test_a_catalog_connector_that_does_not_exist_is_refused_without_a_directory(paths):
    with pytest.raises(ValueError):
        orch.run("nope", reason="test", env=env_for(paths))
    assert not os.path.exists(os.path.join(paths.root, "nope"))
    with pytest.raises(ValueError):
        orch.run("../x", reason="test", env=env_for(paths))


# ── the lock ─────────────────────────────────────────────────────────────────────────────────────
def test_runs_are_serialized(paths):
    docker = FakeDocker(on_run=status_writer(), delay=0.3)
    env = env_for(paths, docker=docker)
    threads = [threading.Thread(target=lambda: orch.run("oura", reason="t", env=env)) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(docker.created) == 3 and docker.peak == 1


def test_a_tick_stops_at_a_busy_sandbox(paths):
    os.makedirs(paths.root + "/oura")
    open(paths.root + "/oura/on", "w").close()
    # The holder's container runs until the test lets it end: the checks below happen while it runs, however
    # slow the machine (conditions, not the clock).
    running, release = threading.Event(), threading.Event()
    write = status_writer()

    def hold(body):
        running.set()
        assert release.wait(60), "the test never let the holder end"
        write(body)
    holder = FakeDocker(on_run=hold)
    t = threading.Thread(target=lambda: orch.run("oura", reason="t", env=env_for(paths, docker=holder)))
    t.start()
    other = FakeDocker(on_run=status_writer())
    try:
        assert running.wait(60), "the holder's container never started"
        assert orch.tick(env_for(paths, docker=other)) == []
        with pytest.raises(orch.Busy):
            orch.run("oura", reason="t", env=env_for(paths, docker=other), wait=False)
    finally:
        release.set()
        t.join()
    assert other.created == []


# ── the schedule ─────────────────────────────────────────────────────────────────────────────────
def test_tick_runs_connectors_that_are_on_and_due(paths):
    import datetime as dt
    for cid in ("oura",):
        os.makedirs(f"{paths.root}/{cid}", exist_ok=True)
    open(paths.root + "/oura/on", "w").close()
    os.makedirs(paths.root + "/garmin")                                  # off: no marker
    docker = FakeDocker(on_run=status_writer(at="2099-01-01T00:00:00Z"))    # the sandbox's own `at` is not believed
    now = dt.datetime.now(dt.timezone.utc)
    done = orch.tick(env_for(paths, docker=docker), now=now)               # never ran: due
    at = json.load(open(paths.root + "/oura/out/status.json"))["at"]
    assert at < "2099" and abs(dt.datetime.fromisoformat(at.replace("Z", "+00:00")) - now).total_seconds() < 60
    assert [c for c, _ in done] == ["oura"] and len(docker.created) == 1
    assert orch.tick(env_for(paths, docker=docker), now=now + dt.timedelta(hours=5, minutes=59)) == []   # every 6h
    # the run wrote its own `at` from the real clock a moment after `now`, so ask a minute past the 6 hours
    again = orch.tick(env_for(paths, docker=docker), now=now + dt.timedelta(hours=6, minutes=1))
    assert [c for c, _ in again] == ["oura"]


def test_a_tick_says_how_many_it_fetched_only_when_every_run_counted(paths, capsys):
    """RESULT <n> item is what a run asked for now reports (scripts/action_outcome.py): printed only when every due
    connector ended ok with its count; a run that did not count leaves the tick silent (unknown, not 0)."""
    import datetime as dt
    os.makedirs(paths.root + "/oura")
    open(paths.root + "/oura/on", "w").close()
    now = dt.datetime.now(dt.timezone.utc)
    done = orch.tick(env_for(paths, docker=FakeDocker(on_run=status_writer(episodes=2))), now=now)
    assert done[0][1].counted and "RESULT 2 item" in capsys.readouterr().out.splitlines()
    assert orch.tick(env_for(paths), now=now) == [] and "RESULT 0 item" in capsys.readouterr().out.splitlines()
    uncounted = status_writer()

    def no_count(body):
        uncounted(body)
        out = [b.split(":")[0] for b in body["HostConfig"]["Binds"] if b.endswith(":/out:rw")][0]
        st = json.load(open(os.path.join(out, "status.json")))
        del st["episodes"]
        json.dump(st, open(os.path.join(out, "status.json"), "w"))
    done = orch.tick(env_for(paths, docker=FakeDocker(on_run=no_count)), now=now + dt.timedelta(hours=7))
    assert done and not done[0][1].counted and done[0][1].episodes == 0
    assert "RESULT" not in capsys.readouterr().out


def test_shortest_every_comes_from_the_definition(paths):
    assert orch.shortest_every_minutes(oura(paths)) == 360


# ── the real Docker client, against a small fake daemon on a socket ──────────────────────────────
class Daemon:
    """Speaks just enough of the Engine API: create, attach (hijack), start, wait, json, delete."""

    def __init__(self):
        self.requests, self.stdin = [], b""
        self.started = threading.Event()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        line = head.split(b"\r\n")[0].decode()
        method, path, _ = line.split(" ")
        lower = {k.lower(): v.strip() for k, v in (h.split(":", 1) for h in head.decode().split("\r\n")[1:])}
        length = int(lower.get("content-length", 0))
        while len(rest) < length:
            rest += conn.recv(4096)
        self.requests.append((method, path, json.loads(rest) if rest else None, lower))
        if path.endswith("/attach?stream=1&stdin=1&stdout=1&stderr=1"):
            conn.sendall(b"HTTP/1.1 101 UPGRADED\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n")
            while chunk := conn.recv(4096):
                self.stdin += chunk
            self.started.wait(5)
            conn.sendall(b"\x01\x00\x00\x00\x00\x00\x00\x02ok")
            conn.close()
            return
        reply = {"/containers/create": (201, {"Id": "abc"}), "/containers/abc/start": (204, None),
                 "/containers/abc/wait": (200, {"StatusCode": 3}),
                 "/containers/abc/json": (200, {"State": {"ExitCode": 3, "OOMKilled": False}})}
        status, payload = reply.get(path.split("?")[0], (200, [] if method == "GET" else None))
        if path.endswith("/start"):
            self.started.set()
        raw = json.dumps(payload).encode() if payload is not None else b""
        conn.sendall(f"HTTP/1.1 {status} X\r\nContent-Length: {len(raw)}\r\nConnection: close\r\n\r\n".encode() + raw)
        conn.close()


def test_the_docker_client_attaches_starts_writes_stdin_and_waits():
    daemon = Daemon()
    docker = orch.Docker(f"tcp://127.0.0.1:{daemon.port}")
    cid = docker.create("cx-run-x-1", {"Image": "i"})
    assert cid == "abc"
    timed_out, code = docker.run_to_end(cid, b'{"token": "s"}\n', time.monotonic() + 20)
    assert (timed_out, code) == (False, 3)
    assert daemon.stdin == b'{"token": "s"}\n'
    kinds = [(m, p.split("?")[0]) for m, p, _, _ in daemon.requests]
    assert kinds.index(("POST", "/containers/abc/attach")) < kinds.index(("POST", "/containers/abc/start"))
    assert docker.inspect_state(cid)["ExitCode"] == 3
    # the secret travelled on the stream only: not in any request line or body
    assert not any(b"token" in (p + json.dumps(b)).encode() for _, p, b, _ in daemon.requests)
    daemon.sock.close()


# ── OAuth ────────────────────────────────────────────────────────────────────────────────────────
class FakeToken:
    """A token endpoint: records forms, answers from a queue."""

    def __init__(self, *answers):
        self.answers, self.forms = list(answers), []

    def __call__(self, url, form, timeout=30):
        self.forms.append((url, dict(form)))
        return self.answers.pop(0)


GOOD = (200, {"access_token": "acc-1", "refresh_token": "ref-1", "expires_in": 86400, "token_type": "bearer"})
REDIRECT = "https://suslik.example.net/oauth/callback"


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def oauth_env(paths, *answers):
    token, clock = FakeToken(*answers), Clock()
    return orch.Env(paths, post_form=token, clock=clock), token, clock


def started(paths, env, device="dev-1"):
    url = orch.oauth_start("oura", device, REDIRECT, env=env)
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    return url, q


def test_oauth_start_builds_a_pkce_authorize_address(paths):
    env, _, _ = oauth_env(paths)
    url, q = started(paths, env)
    assert url.startswith("https://cloud.ouraring.com/oauth/authorize?")
    assert q["response_type"] == ["code"] and q["client_id"] == ["cid-123"] and q["redirect_uri"] == [REDIRECT]
    assert q["scope"] == ["daily personal"] and q["code_challenge_method"] == ["S256"]
    pending_path = os.path.join(paths.root, "oura", "oauth-pending.json")
    assert oct(os.stat(pending_path).st_mode & 0o777) == "0o600"
    pending = json.load(open(pending_path))
    mine = pending[q["state"][0]]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(mine["verifier"].encode()).digest()).rstrip(b"=").decode()
    assert q["code_challenge"] == [challenge] and mine["device"] == "dev-1"
    assert "csecret-456" not in open(pending_path).read() and "csecret-456" not in url


def test_oauth_start_needs_the_client_keys(paths):
    open(paths.secrets_env, "w").close()
    with pytest.raises(orch.OAuthError) as e:
        orch.oauth_start("oura", "dev-1", REDIRECT, env=oauth_env(paths)[0])
    assert "OURA_CLIENT_ID" in e.value.sentence


def test_oauth_finish_exchanges_the_code_and_seals_the_tokens(paths):
    env, token, clock = oauth_env(paths, GOOD)
    _, q = started(paths, env)
    orch.oauth_finish(q["state"][0], "code-9", device_id="dev-1", env=env)
    url, form = token.forms[0]
    assert url == "https://api.ouraring.com/oauth/token"
    assert form["grant_type"] == "authorization_code" and form["code"] == "code-9"
    assert form["client_id"] == "cid-123" and form["client_secret"] == "csecret-456" and form["redirect_uri"] == REDIRECT
    verifier = form["code_verifier"]
    assert base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode() == q["code_challenge"][0]
    vault = orch.Vault(paths.key, paths.root)
    assert vault.open("oura", "access_token") == b"acc-1" and vault.open("oura", "refresh_token") == b"ref-1"
    assert float(vault.open("oura", "expires_at")) == clock.t + 86400
    assert json.load(open(os.path.join(paths.root, "oura", "oauth-pending.json"))) == {}
    # no secret in the clear anywhere under the connector's directory
    for dirpath, _, files in os.walk(os.path.join(paths.root, "oura")):
        for f in files:
            blob = open(os.path.join(dirpath, f), "rb").read()
            assert b"acc-1" not in blob and b"ref-1" not in blob and b"csecret-456" not in blob


def test_an_oauth_state_is_single_use_bound_to_a_device_and_expires(paths):
    env, token, clock = oauth_env(paths, GOOD, GOOD)
    _, q = started(paths, env)
    state = q["state"][0]
    with pytest.raises(orch.OAuthError):
        orch.oauth_finish(state, "c", device_id="another-device", env=env)
    with pytest.raises(orch.OAuthError):                                  # the failed attempt used the state up
        orch.oauth_finish(state, "c", device_id="dev-1", env=env)
    assert token.forms == []
    _, q = started(paths, env)
    clock.t += 601
    with pytest.raises(orch.OAuthError) as e:
        orch.oauth_finish(q["state"][0], "c", env=env)
    assert "too long" in e.value.sentence
    with pytest.raises(orch.OAuthError):
        orch.oauth_finish("never-issued", "c", env=env)
    _, q = started(paths, env)
    orch.oauth_finish(q["state"][0], "c", env=env)
    with pytest.raises(orch.OAuthError):
        orch.oauth_finish(q["state"][0], "c", env=env)                    # replay


def test_a_failed_exchange_seals_nothing(paths):
    env, _, _ = oauth_env(paths, (400, {"error": "invalid_grant"}))
    _, q = started(paths, env)
    with pytest.raises(orch.OAuthError):
        orch.oauth_finish(q["state"][0], "c", env=env)
    assert orch.Vault(paths.key, paths.root).open("oura", "access_token") is None


def test_the_token_endpoint_must_be_one_the_definition_lists(paths):
    env, token, _ = oauth_env(paths)
    defn = oura(paths)
    with pytest.raises(orch.OAuthError):
        orch._token_request({"token": "https://evil.example.com/token"}, defn, {}, env)
    with pytest.raises(orch.OAuthError):
        orch._token_request({"token": "http://api.ouraring.com/oauth/token"}, defn, {}, env)
    assert token.forms == []


def sealed_env(paths, *answers, expires_in=1000):
    env, token, clock = oauth_env(paths, *answers)
    vault = orch.Vault(paths.key, paths.root)
    vault.seal("oura", "access_token", b"acc-0")
    vault.seal("oura", "refresh_token", b"ref-0")
    vault.seal("oura", "expires_at", str(int(clock.t + expires_in)).encode())
    return env, token, clock, vault


def test_a_fresh_access_token_is_returned_without_a_request(paths):
    env, token, _, _ = sealed_env(paths)
    assert orch.access_token("oura", env=env) == "acc-0" and token.forms == []


def test_an_access_token_near_its_end_is_refreshed_and_the_new_refresh_token_sealed_first(paths):
    env, token, clock, vault = sealed_env(paths, (200, {"access_token": "acc-2", "refresh_token": "ref-2",
                                                        "expires_in": 3600}), expires_in=200)
    order = []
    real = vault.seal
    vault.seal = lambda cid, name, value: (order.append(name), real(cid, name, value))[1]
    env.vault = vault
    assert orch.access_token("oura", env=env) == "acc-2"
    _, form = token.forms[0]
    assert form["grant_type"] == "refresh_token" and form["refresh_token"] == "ref-0"
    assert order.index("refresh_token") < order.index("access_token")
    assert vault.open("oura", "refresh_token") == b"ref-2"
    assert float(vault.open("oura", "expires_at")) == clock.t + 3600
    assert orch.access_token("oura", env=env) == "acc-2" and len(token.forms) == 1


def test_a_refresh_that_returns_no_new_refresh_token_keeps_the_old_one(paths):
    env, _, _, vault = sealed_env(paths, (200, {"access_token": "acc-2", "expires_in": 3600}), expires_in=10)
    assert orch.access_token("oura", env=env) == "acc-2"
    assert vault.open("oura", "refresh_token") == b"ref-0"


def test_a_refused_refresh_asks_for_a_new_sign_in(paths):
    env, _, _, _ = sealed_env(paths, (400, {"error": "invalid_grant"}), expires_in=10)
    with pytest.raises(orch.NeedsSignin):
        orch.access_token("oura", env=env)


def serve_form(handler_paths=()):
    seen = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen["body"] = self.rfile.read(int(self.headers["Content-Length"])).decode()
            seen["type"] = self.headers["Content-Type"]
            seen["path"] = self.path
            if self.path == "/redir":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:1/x")
                self.end_headers()
                return
            raw = b'{"access_token": "a"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


def test_post_form_posts_a_form_to_the_address_it_resolved_and_follows_no_redirect():
    import http.client
    server, seen = serve_form()
    dialled = []

    def connection(host, addr, timeout):
        dialled.append((host, addr))
        return http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)    # stands in for TLS
    resolve = lambda host: ["93.184.216.34"]                                                    # noqa: E731
    try:
        got = orch.post_form("https://api.example.com/token?x=1", {"a": "b c"}, resolve=resolve, connection=connection)
        assert got == (200, {"access_token": "a"}) and dialled == [("api.example.com", "93.184.216.34")]
        assert seen["body"] == "a=b+c" and seen["type"] == "application/x-www-form-urlencoded" and seen["path"] == "/token?x=1"
        assert orch.post_form("https://api.example.com/redir", {}, resolve=resolve, connection=connection)[0] == 302
    finally:
        server.shutdown()


@pytest.mark.parametrize("answer", [["127.0.0.1"], ["10.0.0.5"], ["169.254.169.254"], ["100.64.0.1"], ["10.213.7.162"],
                                    ["93.184.216.34", "10.0.0.5"], ["203.0.113.7"], ["::1"], []])
def test_post_form_refuses_what_cx_egress_would_refuse(answer):
    dialled = []
    with pytest.raises(orch.OAuthError):
        orch.post_form("https://api.example.com/token", {}, stack_net="10.213.7", refuse=["203.0.113.7/32"],
                       resolve=lambda host: answer, connection=lambda *a: dialled.append(a))
    assert dialled == []


@pytest.mark.parametrize("url", ["http://api.example.com/t", "https://api.example.com:8443/t", "https://1.2.3.4/t",
                                 "ftp://api.example.com/t"])
def test_post_form_only_speaks_https_443_to_a_name(url):
    with pytest.raises(orch.OAuthError):
        orch.post_form(url, {}, resolve=lambda h: ["93.184.216.34"], connection=lambda *a: pytest.fail("dialled"))


def test_the_default_exchange_uses_the_stacks_address_rules(paths):
    paths.stack_net, paths.refuse = "10.213.7", ("203.0.113.7/32",)
    env = orch.Env(paths)
    orig = orch.socket.getaddrinfo
    orch.socket.getaddrinfo = lambda *a, **k: [(2, 1, 6, "", ("203.0.113.7", 443))]
    try:
        with pytest.raises(orch.OAuthError):
            env.exchange("https://api.ouraring.com/oauth/token", {})
    finally:
        orch.socket.getaddrinfo = orig


# ── oauth is the catalog's only ──────────────────────────────────────────────────────────────────
def test_a_custom_connector_cannot_sign_in_with_oauth(paths):
    base = os.path.join(paths.root, "my-x")
    os.makedirs(base)
    open(os.path.join(base, "oauth-pending.json"), "w").write("{}")
    env, token, _ = oauth_env(paths)
    with pytest.raises(orch.OAuthError):
        orch.oauth_start("my-x", "dev", REDIRECT, env=env)
    with pytest.raises(orch.OAuthError):
        orch.access_token("my-x", env=env)
    assert token.forms == []


@pytest.mark.parametrize("keys", [{"id": "ANTHROPIC_API_KEY"}, {"id": "OURA_CLIENT_ID", "secret": "TELEGRAM_BOT_TOKEN"},
                                  {"id": "lower_client_id"}])
def test_client_keys_must_be_oauth_client_keys(paths, keys):
    open(paths.secrets_env, "a").write("ANTHROPIC_API_KEY=sk-ant-x\nTELEGRAM_BOT_TOKEN=t\n")
    with pytest.raises(orch.OAuthError):
        orch._client({"clientKeys": keys}, orch.Env(paths))


def test_only_the_named_client_keys_are_read(paths):
    got = orch._client({"clientKeys": {"id": "OURA_CLIENT_ID", "secret": "OURA_CLIENT_SECRET"}}, orch.Env(paths))
    assert got == ("cid-123", "csecret-456")


# ── one hostile connector does not stop the rest ─────────────────────────────────────────────────
def test_a_status_that_is_not_a_plain_file_is_set_aside(paths):
    out = os.path.join(paths.root, "oura", "out")
    os.makedirs(out)
    os.mkfifo(os.path.join(out, "status.json"))
    assert orch.read_status(os.path.join(out, "status.json")) is None          # does not block
    assert not os.path.exists(os.path.join(out, "status.json")) and any(n.startswith("status.json.refused") for n in os.listdir(out))
    os.makedirs(os.path.join(out, "status.json"))
    assert orch.run("oura", reason="t", env=env_for(paths)).state == "ok"      # the directory was in the way
    assert json.load(open(os.path.join(out, "status.json")))["result"] == "ok"


@pytest.mark.parametrize("at", ["garbage", "", "9999-99-99T00:00:00Z", "0001-01-01T00:00:00+23:59"])
def test_an_unreadable_or_naive_at_does_not_break_the_schedule(paths, at):
    import datetime as dt
    defn = oura(paths)
    out = os.path.join(paths.root, "oura", "out")
    os.makedirs(out, exist_ok=True)
    json.dump({"at": at, "result": "ok"}, open(os.path.join(out, "status.json"), "w"))
    now = dt.datetime(2020, 1, 1, 1, 0, tzinfo=dt.timezone.utc)
    assert orch.due("oura", defn, paths, now) is True               # never trusted, never an exception


def test_a_naive_at_is_taken_as_utc(paths):
    import datetime as dt
    out = os.path.join(paths.root, "oura", "out")
    os.makedirs(out, exist_ok=True)
    json.dump({"at": "2020-01-01T00:00:00", "result": "ok"}, open(os.path.join(out, "status.json"), "w"))
    defn = oura(paths)
    assert orch.due("oura", defn, paths, dt.datetime(2020, 1, 1, 5, 0, tzinfo=dt.timezone.utc)) is False
    assert orch.due("oura", defn, paths, dt.datetime(2020, 1, 1, 6, 0, tzinfo=dt.timezone.utc)) is True


def test_one_connector_raising_does_not_stop_the_next(paths, capsys):
    for cid in ("aaa", "oura"):
        os.makedirs(f"{paths.root}/{cid}")
        open(f"{paths.root}/{cid}/on", "w").close()
    real = orch.load_definition

    def load(cid, p):
        if cid == "aaa":
            raise RuntimeError("secret detail that must not be logged")
        return real(cid, p)
    orch.load_definition = load
    try:
        done = orch.tick(env_for(paths))
    finally:
        orch.load_definition = real
    assert [c for c, _ in done] == ["oura"]
    err = capsys.readouterr().err
    assert "aaa" in err and "RuntimeError" in err and "secret detail" not in err


def test_leftovers_are_asked_for_by_project_and_connector_label():
    daemon = Daemon()
    docker = orch.Docker(f"tcp://127.0.0.1:{daemon.port}", "bot")
    assert docker.leftovers() == []
    path = urllib.parse.unquote(daemon.requests[0][1])
    assert "suslik.connector" in path and "com.docker.compose.project=bot" in path
    docker.remove("abc")
    assert daemon.requests[-1][1] == "/containers/abc?force=1"
    daemon.sock.close()


# ── the control socket and the stack's own files ─────────────────────────────────────────────────
def test_the_control_client_speaks_json_lines(tmp_path):
    path = str(tmp_path / "c.sock")
    server = socket.socket(socket.AF_UNIX)
    server.bind(path)
    server.listen(4)
    got = []

    def serve():
        for reply in ({"ok": True}, [{"host": "h", "ok": True, "bytes": 1, "why": "approved"}], {"ok": True}):
            conn, _ = server.accept()
            got.append(json.loads(conn.recv(65536)))
            conn.sendall(json.dumps(reply).encode() + b"\n")
            conn.close()
    threading.Thread(target=serve, daemon=True).start()
    control = orch.Control(path)
    control.grant(TOKEN, ["api.example.com"], 660)
    assert control.log(TOKEN)[0]["host"] == "h"
    control.revoke(TOKEN)
    assert got == [{"op": "grant", "token": TOKEN, "domains": ["api.example.com"], "ttl": 660},
                   {"op": "log", "token": TOKEN}, {"op": "revoke", "token": TOKEN}]
    assert orch.Control(str(tmp_path / "none.sock")).log(TOKEN) == []        # a proxy that is down: no log, no crash


def test_the_compose_file_hands_the_sandbox_its_networks_and_the_proxy_its_roots():
    import yaml
    stack = yaml.safe_load(open(os.path.join(ROOT, "stack/compose.yml")))
    nets = stack["networks"]
    assert nets["cx-sandbox"]["internal"] is True
    assert nets["cx-sandbox"]["ipam"]["config"][0]["subnet"] == "${STACK_NET:-10.213.7}.128/28"
    egress = stack["services"]["cx-egress"]
    assert egress["read_only"] is True and egress["cap_drop"] == ["ALL"]
    assert set(egress["networks"]) == {"cx-sandbox", "egress"}
    for name in ("scheduler", "suslik-connect"):
        assert "cx-sandbox" not in stack["services"][name]["networks"]
        assert stack["services"][name]["environment"]["CX_CONTROL"] == "${DATA_DIR}/cxegress/control.sock"
    env = stack["services"]["docker-proxy"]["environment"]
    assert env["PROXY_CONNECTORS_ROOT"] == "${DATA_DIR}/home/.local/state/suslik/connectors"
    assert env["PROXY_ENGINE_PATHS"] == "${PROJECT_ROOT}/connectors/engine:${PROJECT_ROOT}/connectors/schema.json"
    assert not any("cxegress" in v for v in stack["services"]["openclaw-gateway"].get("volumes", []))


def test_what_the_sandbox_writes_is_readable_by_the_trusted_side(tmp_path):
    """The sandbox runs as nobody and the orchestrator and feeder as the stack's user: files must be world-readable."""
    from connectors.engine import out
    path = tmp_path / "x" / "status.json"
    out.write_json(path, {"a": 1})
    assert oct(path.stat().st_mode & 0o777) == "0o644"


# ── a store another reader expects is a description field (`publish`), not a connector's id ────────
def _publishing_catalog(tmp_path, paths, publish):
    """A catalog holding one copy of a real connector under the id keepsake, with `publish` and a memory source."""
    import dataclasses
    import shutil
    cat = tmp_path / "catalog"
    shutil.copytree(os.path.join(paths.catalog, "oura"), cat / "keepsake")
    d = json.loads((cat / "keepsake" / "connector.json").read_text())
    d["id"] = "keepsake"
    d["memory"] = {"group": "cx_keepsake", "kind": "note"}
    if publish:
        d["publish"] = publish
    (cat / "keepsake" / "connector.json").write_text(json.dumps(d))
    return dataclasses.replace(paths, catalog=str(cat), setting_dirs={"KEEPSAKE_DIR": str(tmp_path / "reader")})


def _store_writer(content=b"store-bytes"):
    play = status_writer()

    def go(body):
        play(body)
        out = [b.split(":")[0] for b in body["HostConfig"]["Binds"] if b.endswith(":/out:rw")][0]
        with open(os.path.join(out, "store.sqlite"), "wb") as f:
            f.write(content)
    return go


def test_a_connector_with_publish_is_handed_its_file_and_published_like_garmin(paths, tmp_path, monkeypatch):
    paths = _publishing_catalog(tmp_path, paths, [{"from": "store.sqlite", "to": {"setting": "KEEPSAKE_DIR", "default": "data:keepsake"}}])
    reader = tmp_path / "reader"
    reader.mkdir()
    (reader / "keepsake.sqlite").write_bytes(b"the reader's last copy")
    calls = []
    hand, publish = orch.hand_in_store, orch.publish_store
    monkeypatch.setattr(orch, "hand_in_store", lambda *a, **k: calls.append("hand_in") or hand(*a, **k))
    monkeypatch.setattr(orch, "publish_store", lambda *a, **k: calls.append("publish") or publish(*a, **k))
    orch.Vault(paths.key, paths.root).seal("keepsake", "token", SECRET.encode())
    assert orch.run("keepsake", reason="test", env=env_for(paths, docker=FakeDocker(on_run=_store_writer()))).state == "ok"
    assert calls == ["hand_in", "publish"]
    assert (reader / "keepsake.sqlite").read_bytes() == b"store-bytes"
    assert (tmp_path / "state" / "connectors" / "keepsake" / "state" / "host.sqlite").read_bytes() == b"the reader's last copy"
    assert json.loads((reader / "sync-status.json").read_text())["result"] == "ok"


def test_a_connector_without_publish_is_never_handed_or_published(paths, tmp_path, monkeypatch):
    paths = _publishing_catalog(tmp_path, paths, None)
    monkeypatch.setattr(orch, "hand_in_store", lambda *a, **k: pytest.fail("handed in"))
    monkeypatch.setattr(orch, "publish_store", lambda *a, **k: pytest.fail("published"))
    orch.Vault(paths.key, paths.root).seal("keepsake", "token", SECRET.encode())
    assert orch.run("keepsake", reason="test", env=env_for(paths, docker=FakeDocker(on_run=_store_writer()))).state == "ok"
    assert not (tmp_path / "reader").exists()


def test_the_pause_asks_for_the_source_the_description_names(paths, tmp_path):
    asked = []
    withsrc = _publishing_catalog(tmp_path, paths, None)
    d = json.loads((tmp_path / "catalog" / "keepsake" / "connector.json").read_text())
    d["memory"] = {"source": "my-feed"}
    (tmp_path / "catalog" / "keepsake" / "connector.json").write_text(json.dumps(d))
    env = env_for(withsrc, paused=lambda source: asked.append(source) or False)
    env.is_paused("keepsake")
    env.is_paused("oura")
    assert asked == ["my-feed", "cx-oura"]


def test_an_old_login_is_found_for_a_connector_that_publishes_a_store(paths, tmp_path):
    paths = _publishing_catalog(tmp_path, paths, [{"from": "store.sqlite", "to": {"setting": "KEEPSAKE_DIR", "default": "data:keepsake"}}])
    assert orch.old_login(paths) == []
    legacy = os.path.join(os.path.dirname(paths.root), "keepsake")
    os.makedirs(legacy)
    open(os.path.join(legacy, "credentials.json"), "w").close()
    assert orch.old_login(paths) == ["keepsake"]


def test_a_publish_directory_without_its_setting_is_the_default_the_description_names(tmp_path):
    garmin = json.load(open(os.path.join(ROOT, "connectors/catalog/garmin/connector.json")))["publish"][0]["to"]
    repo = tmp_path / "checkout"
    (repo / "config").mkdir(parents=True)
    import shutil
    shutil.copytree(os.path.join(ROOT, "connectors", "catalog", "garmin"), repo / "connectors" / "catalog" / "garmin")
    # nothing sets either setting: the checkout's own openclaw directory, then garmin under it
    p = orch.Paths.from_env({"MYBOT_ROOT": str(repo), "MYBOT_STATE_DIR": str(tmp_path / "state")})
    assert p.place(garmin) == str(repo / "openclaw" / "garmin")
    # the instance's setting for the directory it sits under
    (repo / "config" / "instance.env").write_text('OPENCLAW_CONFIG_DIR="/home/example/assistant"\n')
    assert orch.Paths.from_env({"MYBOT_ROOT": str(repo)}).place(garmin) == "/home/example/assistant/garmin"
    # the environment's wins over the instance's
    assert orch.Paths.from_env({"MYBOT_ROOT": str(repo), "OPENCLAW_CONFIG_DIR": "/srv/example/oc"}).place(garmin) == "/srv/example/oc/garmin"
    # the store's own setting wins over every default
    env = {"MYBOT_ROOT": str(repo), "OPENCLAW_CONFIG_DIR": "/srv/example/oc", "GARMIN_DATA_DIR": "/srv/example/skill"}
    assert orch.Paths.from_env(env).place(garmin) == "/srv/example/skill"
    assert orch.Paths.from_env({"MYBOT_ROOT": str(repo)}).place({"setting": "UNSET_DIR", "default": "setting:UNKNOWN_DIR/x"}) is None


def test_the_tick_runs_a_publishing_connector_under_its_own_id(paths, tmp_path):
    paths = _publishing_catalog(tmp_path, paths, [{"from": "store.sqlite", "to": {"setting": "KEEPSAKE_DIR", "default": "data:keepsake"}}])
    os.makedirs(f"{paths.root}/keepsake")
    open(f"{paths.root}/keepsake/on", "w").close()
    orch.Vault(paths.key, paths.root).seal("keepsake", "token", SECRET.encode())
    asked = []
    docker = FakeDocker(on_run=_store_writer(b"ticked"))
    done = orch.tick(env_for(paths, docker=docker, paused=lambda source: asked.append(source) or False))
    assert [(c, r.state) for c, r in done] == [("keepsake", "ok")]
    assert set(asked) == {"cx-keepsake"} and len(docker.created) == 1
    assert (tmp_path / "reader" / "keepsake.sqlite").read_bytes() == b"ticked"
    assert os.path.isfile(os.path.join(os.path.dirname(paths.root), "keepsake", "sync.lock"))


def test_paths_keep_only_the_settings_the_catalogs_locations_name(tmp_path):
    env = {"MYBOT_ROOT": ROOT, "MYBOT_STATE_DIR": str(tmp_path), "GARMIN_DATA_DIR": "/srv/example/skill",
           "OPENCLAW_CONFIG_DIR": "/srv/example/oc", "UNRELATED_TOKEN": "not-held", "HOME": "/home/example"}
    held = orch.Paths.from_env(env).environ
    assert held["GARMIN_DATA_DIR"] == "/srv/example/skill" and held["OPENCLAW_CONFIG_DIR"] == "/srv/example/oc"
    assert "UNRELATED_TOKEN" not in held and "HOME" not in held and "MYBOT_ROOT" not in held


def test_a_sandbox_image_that_lost_its_name_is_named_again_and_the_run_starts():
    """2026-12-29: a `docker image prune -a` by hand took mybot/scheduler:latest from the image the stack runs, and
    every add-on run failed with 'No such image' until the name was put back."""
    docker = orch.Docker("tcp://127.0.0.1:9", "std")
    answers = [(404, {"message": "No such image: mybot/scheduler:latest"}), (201, {"Id": "c1"})]
    restored = []

    def request(method, path, body=None, timeout=60):
        assert path.startswith("/containers/create")
        return answers.pop(0)
    docker.request = request
    docker.restore_names = lambda: restored.append(1) or ["mybot/scheduler:latest"]
    assert docker.create("cx-run-oura-1", {}) == "c1" and restored == [1] and answers == []


def test_a_sandbox_image_that_cannot_be_named_again_fails_as_before():
    docker = orch.Docker("tcp://127.0.0.1:9", "std")
    docker.request = lambda method, path, body=None, timeout=60: (404, {"message": "No such image: x:latest"})
    docker.restore_names = lambda: []
    import pytest
    with pytest.raises(RuntimeError, match=r"could not be created \(404\) No such image"):
        docker.create("cx-run-oura-1", {})
    calls = []
    docker.request = lambda method, path, body=None, timeout=60: calls.append(1) or (500, {"message": "No such image?"})
    docker.restore_names = lambda: calls.append("restore") or ["x"]
    with pytest.raises(RuntimeError):
        docker.create("cx-run-oura-1", {})
    assert calls == [1], "only a missing image is a reason to restore names"
