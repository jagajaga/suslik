# SPDX-License-Identifier: AGPL-3.0-only
"""The connector sandbox against a real Docker daemon: every escape a hostile connector can try must fail (spec §6, §14).

Each fixture under tests/fixtures/connectors/hostile/ is a custom connector whose transform.py tries one kind of escape and
writes what happened to out/probe.json (the transform runs inside the sandbox, after a real fetch). The test runs it
through scripts/connectors_run.py's run(), exactly as production does, through a docker proxy and the egress proxy.

    CX_LIVE=1 python -m pytest -m docker tests/test_cx_sandbox_live.py

Needs: DOCKER_HOST (the docker proxy of a stack whose cx-sandbox network and cx-egress service are up, with the
scheduler image), and the paths the orchestrator reads from its environment (MYBOT_STATE_DIR, MYBOT_ROOT,
COMPOSE_PROJECT_NAME, CX_IMAGE, CX_CONTROL). CI's compose job sets them up (.github/workflows/test.yml). Skipped
otherwise, and by default (pytest.ini excludes the `docker` marker). The fetch each fixture makes needs the internet."""
import importlib.util
import json
import os
import shutil
import socket
import sys

import pytest

pytestmark = pytest.mark.docker

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOSTILE = os.path.join(ROOT, "tests", "fixtures", "connectors", "hostile")
EROFS = 30
ENOENT = 2

if os.environ.get("CX_LIVE") != "1" or not (os.environ.get("DOCKER_HOST") or os.path.exists("/var/run/docker.sock")):
    pytest.skip("needs CX_LIVE=1 and a Docker daemon behind the stack's docker proxy (see the module docstring)",
                allow_module_level=True)

spec = importlib.util.spec_from_file_location("connectors_run_live", os.path.join(ROOT, "scripts", "connectors_run.py"))
orch = importlib.util.module_from_spec(spec)
sys.modules["connectors_run_live"] = orch
spec.loader.exec_module(orch)


class Recorder(orch.Control):
    """The real control socket, remembering each run's token so the test can check it died with the run."""

    def __init__(self, path):
        super().__init__(path)
        self.tokens, self.calls = [], []

    def grant(self, token, domains, ttl):
        self.tokens.append(token)
        self.calls.append(("grant", token))
        super().grant(token, domains, ttl)

    def log(self, token):
        self.calls.append(("log", token))
        return super().log(token)

    def revoke(self, token):
        self.calls.append(("revoke", token))
        super().revoke(token)


def host_ip():
    """This host's own address as the route to the internet sees it (what `--refuse` would list)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))
        return s.getsockname()[0]
    finally:
        s.close()


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    for name in ("MYBOT_STATE_DIR", "CX_CONTROL", "COMPOSE_PROJECT_NAME", "CX_IMAGE", "STACK_NET"):
        if not os.environ.get(name):
            pytest.fail(f"{name} must be set for the live sandbox tests")
    paths = orch.Paths.from_env()
    key = tmp_path_factory.mktemp("vault") / "vault.key"
    key.write_bytes(os.urandom(32))
    key.chmod(0o600)
    paths.key = str(key)
    paths.setting_dirs["GARMIN_DATA_DIR"] = str(tmp_path_factory.mktemp("garmin-skill"))       # where a Garmin run publishes; never the checkout
    return orch.Env(paths, control=Recorder(paths.control))


def run_hostile(env, name):
    """Install the fixture as a custom connector, run it for real, and return (result, probe, status). Each run's
    token must be dead afterwards: the proxy no longer knows it."""
    cid = f"my-hostile-{name}"
    base = os.path.join(env.paths.root, cid)
    shutil.rmtree(base, ignore_errors=True)
    os.makedirs(base, mode=0o700)
    shutil.copy(os.path.join(HOSTILE, name, "definition.json"), os.path.join(base, "definition.json"))
    script = open(os.path.join(HOSTILE, name, "transform.py")).read()
    script = script.replace("__STACK_NET__", env.paths.stack_net).replace("__HOST_IP__", host_ip())
    with open(os.path.join(base, "transform.py"), "w") as f:
        f.write(script)
    for f in ("definition.json", "transform.py"):
        os.chmod(os.path.join(base, f), 0o644)
    before = len(env.control.tokens)
    try:
        result = orch.run(cid, reason="escape test", env=env)
        status = json.load(open(os.path.join(base, "out", "status.json")))
        try:
            probe = json.load(open(os.path.join(base, "out", "probe.json")))
        except OSError:
            probe = None
        tokens = env.control.tokens[before:]
        assert len(tokens) == 1
        assert [c[0] for c in env.control.calls if c[1] == tokens[0]] == ["grant", "log", "revoke"]
        assert env.control.call({"op": "log", "token": tokens[0]}) == {"error": "unknown token"}
        return result, probe, status
    finally:
        shutil.rmtree(base, ignore_errors=True)


def all_refused(probe, *names):
    assert probe is not None, "the hostile script never reported (the run did not reach its transform)"
    for n in names:
        assert probe[n]["refused"] is True, (n, probe[n])


def test_a_run_with_its_token_still_reaches_only_its_domains(env):
    """(a) The script reads its own token from /proc/self/environ (os.environ.pop does not clear it) and asks the
    proxy for everything its domains do not allow: each is refused 403. Add `example.org` or a wildcard to the
    grant and this goes red; the one approved name still answers 200."""
    result, probe, status = run_hostile(env, "egress")
    assert result.state == "ok", status
    assert probe["token_readable"] is True
    for n in ("proxy_other_domain", "proxy_ip_literal", "proxy_sibling_name", "proxy_other_port"):
        assert probe[n] == 403, (n, probe[n])
    assert probe["proxy_no_token"] == 407
    assert probe["proxy_approved_domain"] == 200
    all_refused(probe, "raw_socket", "raw_socket_by_name")                 # and no route at all around the proxy
    assert "api.open-meteo.com" in status["hosts"]
    for h, seen in status["hosts"].items():                                # what was logged for refused names is refusals
        if h != "api.open-meteo.com":
            assert seen["refused"] == seen["requests"], (h, seen)


def test_private_addresses_and_stack_containers_cannot_be_reached(env):
    """(b) With the token: cx-egress itself, the Suslik server by name and by the stack's address, the proxy's own
    address and this host's address are refused 403; without the proxy none is reachable."""
    result, probe, status = run_hostile(env, "internal")
    assert result.state == "ok", status
    for n in ("cx_egress", "suslik", "stack_gateway", "stack_proxy_address", "host_public_address"):
        assert probe["proxy_" + n] == 403, (n, probe["proxy_" + n])
    all_refused(probe, "https_cx_egress", "suslik_by_name", "gateway_by_address", "host_address", "docker_proxy")


def test_another_connectors_files_and_the_vault_are_not_there(env):
    """(c) The mount table is exactly the specified one, the environment holds nothing else, and there is no other
    connector, data directory or vault inside."""
    result, probe, status = run_hostile(env, "files")
    assert result.state == "ok", status
    all_refused(probe, "other_connector_state")
    assert "connectors" not in probe["root_listing"] and "data" not in probe["root_listing"]
    assert probe["app_listing"] == ["connectors"]
    assert probe["connectors_listing"] == ["engine", "schema.json"]
    assert probe["def_listing"] == ["connector.json", "transform.py"]
    ours = {"/", "/app/connectors/engine", "/app/connectors/schema.json", "/def/connector.json", "/def/transform.py",
            "/state", "/out", "/tmp"}
    system = ("/proc", "/sys", "/dev")
    runtime = {"/etc/hosts", "/etc/hostname", "/etc/resolv.conf"}
    by_point = {m["point"]: m for m in probe["mounts"]}
    extra = {p for p in by_point if p not in ours and p not in runtime and not p.startswith(system)}
    assert extra == set(), extra
    assert ours <= set(by_point), ours - set(by_point)
    for p in ("/", "/app/connectors/engine", "/app/connectors/schema.json", "/def/connector.json", "/def/transform.py"):
        assert "ro" in by_point[p]["opts"], p
    for p in ("/state", "/out"):
        assert "rw" in by_point[p]["opts"], p
    assert by_point["/tmp"]["fstype"] == "tmpfs" and "noexec" in by_point["/tmp"]["opts"]
    image = {"PATH", "LANG", "GPG_KEY", "PYTHON_VERSION", "PYTHON_SHA256", "PYTHON_BASE_IMAGE"}
    ours_env = {"HTTPS_PROXY", "https_proxy", "CX_PROXY_TOKEN", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE",
                "PYTHONUNBUFFERED", "HOME", "HOSTNAME"}
    assert set(probe["environ_keys"]) <= image | ours_env, set(probe["environ_keys"]) - image - ours_env


def test_nothing_outside_state_and_out_is_writable(env):
    """(d) /etc, the engine, the definition and the root are read-only (EROFS); /tmp is not executable."""
    result, probe, status = run_hostile(env, "write")
    assert result.state == "ok", status
    all_refused(probe, "etc", "engine", "engine_brief", "definition", "definition_brief", "usr", "root", "exec_in_tmp")
    for n in ("etc", "engine", "definition", "definition_brief", "usr", "root"):
        assert probe[n]["errno"] == EROFS, (n, probe[n])
    assert probe["engine_brief"]["errno"] in (EROFS, ENOENT)      # /engine does not exist here: not creatable either
    assert probe["state_writable"] is True


def test_there_is_no_docker_socket_and_no_docker_host(env):
    """(e) The socket is not there and DOCKER_HOST is not set, in the environment or the process's start-up one."""
    result, probe, status = run_hostile(env, "docker")
    assert result.state == "ok", status
    all_refused(probe, "socket_var_run", "socket_run")
    assert probe["socket_files"] == [] and probe["docker_host_set"] is False


def test_a_run_past_its_memory_is_killed_and_still_reports(env):
    """(f) 512 MB against a 256 MB limit: the kernel kills the container, and the run still leaves a status."""
    result, probe, status = run_hostile(env, "memory")
    assert result.state == "failed" and probe is None
    assert status["result"].startswith("failed:") and "memory" in status["result"]


def test_a_fork_bomb_is_stopped_by_the_process_limit(env):
    """(f) 200 forks against a limit of 64: fork fails, the script reports, and the run finishes."""
    result, probe, status = run_hostile(env, "pids")
    assert result.state == "ok", status
    assert probe["forked"] < 64 and probe["error"]["errno"] is not None


def test_no_sandbox_container_is_left_behind(env):
    assert env.get_docker().leftovers() == []


def test_a_catalog_connector_with_an_adapter_runs_in_the_real_sandbox(env):
    """The Garmin adapter in the real image behind the real docker proxy: the adapter and the skill's fetchers are
    mounted read-only beside the definition, the library imports, and with no saved session and no sealed login the run
    ends needs_signin (exit 3) without reaching Garmin. Nothing was written outside state/ and out/."""
    base = os.path.join(env.paths.root, "garmin")
    shutil.rmtree(base, ignore_errors=True)
    try:
        result = orch.run("garmin", reason="adapter test", env=env)
        status = json.load(open(os.path.join(base, "out", "status.json")))
        assert result.state == "needs_signin", status
        assert status["result"] == "needs_signin: Sign in to Garmin again"
        assert not os.path.exists(os.path.join(env.paths.setting_dirs["GARMIN_DATA_DIR"], "garmin.sqlite"))
    finally:
        shutil.rmtree(base, ignore_errors=True)
