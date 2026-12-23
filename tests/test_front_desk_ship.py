# SPDX-License-Identifier: AGPL-3.0-only
"""scripts/experimental.py ship starts the front desk, or says why not. The real ship runs against an invented machine:
its ssh runs each script here, in a checkout of its own with the real scripts at two releases; docker and gh are
stand-ins that write down what they were asked. Then the pieces: the directories alone (stack-init.py --front-desk),
the room check, the list of services, and every variable scripts/stack exports."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest
import yaml
from stack_env import ROOT, env_file, handed_over, service

GB = 1024 ** 3
PROFILE = "experimental-circles"


def _load(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


exp = _load("experimental_ship", "scripts/experimental.py")
init = _load("stack_init_ship", "scripts/stack-init.py")

DOCKER = r"""#!/bin/sh
# a docker that only writes down what it was asked, and what was there when a service was started
last=; for a in "$@"; do last=$a; done
case "$*" in
  "compose version --short") echo 2.40.0; exit 0 ;;
  "compose version") exit 0 ;;
  "version --format"*) cat "$SHIP_FAKE/docker-version"; exit 0 ;;
  "info --format {{.ID}}") echo one-daemon; exit 0 ;;
  "info -f {{.DockerRootDir}}") echo /; exit 0 ;;
  "exec "*" live status") exit "$(cat "$SHIP_FAKE/live")" ;;
  *" config --images")
    echo ghcr.io/jagajaga/suslik/suslik-gateway:x
    case "$*" in *"--profile experimental-circles"*) echo ghcr.io/jagajaga/suslik/frontdesk:x ;; esac; exit 0 ;;
  inspect*) if grep -qx "$last" "$SHIP_FAKE/unhealthy"; then echo "exited"; else echo "running healthy"; fi; exit 0 ;;
esac
echo "$*" >> "$SHIP_FAKE/docker.log"
case "$*" in *" up "*" -d "*)
  echo "$last $(git rev-parse HEAD) $(cd "$SHIP_DATA" && find circles suslik/keys -type f 2>/dev/null | wc -l)" >> "$SHIP_FAKE/up.log" ;;
esac
"""
SSH = '#!/bin/sh\necho "ssh" >> "$SHIP_FAKE/ssh.log"\nshift\nif [ "$1" = bash ]; then exec "$@"; fi\nexec sh -c "$*"\n'
GH = """#!/bin/sh
case "$1 $2" in
  "release download") cp "$SHIP_FAKE/assets/$3/"* "$(while [ "$1" != -D ]; do shift; done; echo "$2")" ;;
  "auth token") echo invented ;;
  "api user") echo invented ;;
esac
"""


def _git(at, *args: str) -> str:
    return subprocess.run(["git", "-C", str(at), "-c", "user.name=t", "-c", "user.email=t@example.test",
                           "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(scope="module")
def origin(tmp_path_factory):
    """The repository with two releases: exp-1 from before the front desk's start, exp-2 this tree."""
    at = tmp_path_factory.mktemp("origin") / "repo"
    at.mkdir()
    for d in ("config", "scripts", "stack", "frontdesk", "connectors", "media-proxy"):
        shutil.copytree(os.path.join(ROOT, d), at / d, symlinks=True,
                        ignore=shutil.ignore_patterns("node_modules", "__pycache__", "instance.env", "*.pyc"))
    (at / ".gitignore").write_text("config/instance.env\n__pycache__/\n/state/\n/.env\n")
    script = at / "scripts" / "experimental.py"
    new = script.read_text()
    script.write_text(new.replace("front_desk_room", "room_of_before").replace('"front-desk"', '"not-yet"'))
    _git(at, "init", "-q", "-b", "experimental")
    _git(at, "add", "-A")
    _git(at, "commit", "-q", "-m", "one")
    _git(at, "tag", "exp-1")
    script.write_text(new)
    _git(at, "commit", "-q", "-am", "two")
    _git(at, "tag", "exp-2")
    return at


class Machine:
    def __init__(self, tmp, origin, monkeypatch, capfd, **settings):
        self.fake, self.data, self.at, self.capfd = tmp / "fake", tmp / "data", tmp / "checkout", capfd
        self.commits = {t: _git(origin, "rev-parse", t) for t in ("exp-1", "exp-2")}
        for d in (self.fake / "bin", self.data):
            d.mkdir(parents=True)
        for name, text in (("docker", DOCKER), ("ssh", SSH), ("gh", GH)):
            (self.fake / "bin" / name).write_text(text)
            (self.fake / "bin" / name).chmod(0o755)
        for name, text in (("docker-version", "28.0.1\n"), ("live", "0\n"), ("unhealthy", ""), ("docker.log", ""), ("up.log", "")):
            (self.fake / name).write_text(text)
        lock = "".join(f"{n} ghcr.io/jagajaga/suslik/{n}@sha256:{'0' * 64}\n" for n in ("suslik-gateway", "frontdesk"))
        for tag, commit in self.commits.items():
            d = self.fake / "assets" / tag
            d.mkdir(parents=True)
            files = {"images.lock": lock, "experimental.json": json.dumps({"commit": commit})}
            sums = "".join(f"{hashlib.sha256(t.encode()).hexdigest()}  {n}\n" for n, t in files.items())
            for n, t in {**files, "SHA256SUMS": sums}.items():
                (d / n).write_text(t)
        _git(tmp, "clone", "-q", str(origin), str(self.at))
        _git(self.at, "checkout", "-q", "--detach", "exp-1")
        self.settings = {
            "STACK_LAYOUT": "hardened", "MODULES": "suslik", "IMAGE_SOURCE": "pull", "IMAGE_NAMESPACE": "jagajaga/suslik",
            "IMAGE_TAG": "exp-1", "DATA_DIR": str(self.data), "STATE_DIR": str(tmp / "state"), "STACK_NET": "10.213.9",
            "OPENCLAW_CONFIG_DIR": str(tmp / "home"), "SETUP_STATE_DIR": str(tmp / "setup"), "COMPOSE_PROJECT_NAME": "exp",
            "EXPERIMENTAL_OF_DATA_DIR": str(tmp / "main-data"), "EXPERIMENTAL_OF_ASSISTANT_DIR": str(tmp / "main-home"),
            "EXPERIMENTAL_OF_PROJECT": "main", "EXPERIMENTAL_GATEWAY_PORT": "18793", "ASKER_PUBLIC_NAME": "ask.example.test",
            # this machine's own memory and disk are not what is tested here
            "EXPERIMENTAL_MIN_MEMORY_LEFT_GB": "-1000", "EXPERIMENTAL_MIN_FREE_GB": "0",
            "EXPERIMENTAL_MIN_DOCKER_FREE_GB": "-1000", **settings}
        self.set_up()
        monkeypatch.setenv("PATH", f"{self.fake / 'bin'}:{os.environ['PATH']}")
        monkeypatch.setenv("SHIP_FAKE", str(self.fake))
        monkeypatch.setenv("SHIP_DATA", str(self.data))
        for k in ("DATA_DIR", "MYBOT_INSTANCE_ENV", "MYBOT_CONFIG_DIR", "IMAGE_TAG", "COMPOSE_PROFILES"):
            monkeypatch.delenv(k, raising=False)
        self.graph, real = [], exp.ssh

        def ssh(target, script, *a, **kw):                      # the graph is tests/test_experimental.py's
            if "refresh-graph" in script:
                self.graph.append(script)
                return subprocess.CompletedProcess([], 0, "", "")
            return real(target, script, *a, **kw)
        monkeypatch.setattr(exp, "ssh", ssh)

    def set_up(self, **settings) -> None:
        self.settings.update(settings)
        env_file(self.at / "config" / "instance.env", self.settings)

    def ship(self, release="exp-2") -> int:
        for log in ("docker.log", "up.log"):
            (self.fake / log).write_text("")
        self.graph.clear()
        rc = exp.ship("host", str(self.at), release, "jagajaga/suslik", False)
        self.said = "".join(self.capfd.readouterr())
        return rc

    def started(self) -> list[str]:
        return [x.split()[0] for x in (self.fake / "up.log").read_text().splitlines()]

    def asked(self) -> str:
        return (self.fake / "docker.log").read_text()

    def head(self) -> str:
        return _git(self.at, "rev-parse", "HEAD")

    def files(self) -> dict[str, str]:
        return {str(p.relative_to(self.data)): p.read_text() for p in self.data.rglob("*")
                if p.is_file() and p.name != "refresh.log"}


@pytest.fixture
def machine(tmp_path, origin, monkeypatch, capfd):
    return lambda **settings: Machine(tmp_path, origin, monkeypatch, capfd, **settings)


def test_ship_starts_the_front_desk_after_its_directories_and_the_gateway(machine):
    m = machine(COMPOSE_PROFILES=PROFILE)
    assert m.ship() == 0, m.said
    assert m.started() == ["suslik-gateway", *exp.FRONT_DESK]
    rows = [x.split() for x in (m.fake / "up.log").read_text().splitlines()]
    assert {commit for _, commit, _ in rows} == {m.commits["exp-2"]}
    # the files (keys, bearers) there as each started: none for the gateway, every one for the whole front desk. Not
    # directories: the ship makes the installation's missing circles directories before anything starts
    made = {name: int(n) for name, _, n in rows}
    assert made["suslik-gateway"] == 0 and len({made[s] for s in exp.FRONT_DESK}) == 1
    assert made["desk-egress"] >= len(init.CIRCLES_BEARERS) + 4
    assert len(m.graph) == 1 and "shipped exp-2" in m.said
    assert "frontdesk@sha256" in m.asked()                        # its image came with the release
    # again: the same keys and bearers, and none of them anywhere in what ship printed or asked of docker
    first = m.files()
    said = m.said + m.asked() + (m.data / "experimental" / "refresh.log").read_text()
    assert m.ship() == 0, m.said
    assert m.files() == first and m.started() == ["suslik-gateway", *exp.FRONT_DESK]
    secrets = [t.strip() for t in first.values() if len(t.strip()) >= 32]
    # the gateway's copy, graph-tools's own, and circles-setup's with the gateway's copy of it
    assert len(secrets) == len(init.CIRCLES_BEARERS) + 4
    assert [s for s in secrets if s in said + m.said + m.asked()] == []


@pytest.mark.parametrize("profiles", ["", "experimental-other"])
def test_with_the_profile_off_ship_starts_none_and_makes_nothing(machine, profiles):
    m = machine(COMPOSE_PROFILES=profiles)
    # floors no machine has: they are the front desk's, and it is off
    m.set_up(EXPERIMENTAL_MIN_MEMORY_LEFT_GB="100000", EXPERIMENTAL_MIN_DOCKER_FREE_GB="100000000")
    assert m.ship() == 0, m.said
    assert m.started() == ["suslik-gateway"] and m.files() == {} and len(m.graph) == 1


@pytest.mark.parametrize("floor,why", [("EXPERIMENTAL_MIN_MEMORY_LEFT_GB", "of memory are available"),
                                       ("EXPERIMENTAL_MIN_DOCKER_FREE_GB", "where Docker keeps its data"),
                                       ("EXPERIMENTAL_MIN_FREE_GB", "where this instance writes")])
def test_below_a_floor_ship_stops_before_it_changes_anything(machine, floor, why):
    m = machine(COMPOSE_PROFILES=PROFILE)
    m.set_up(**{floor: "100000000"})
    before = (m.at / "config" / "instance.env").read_text()
    assert m.ship() != 0
    assert why in m.said and "exp-2 was not shipped" in m.said
    assert m.asked() == "" and m.started() == [] and m.graph == []           # no pull, no tag, no start: the gateway too
    assert m.head() == m.commits["exp-1"] and (m.at / "config" / "instance.env").read_text() == before and m.files() == {}


def test_a_wrong_push_host_stops_ship_before_it_changes_anything(machine):
    """desk-egress would not start on it, and the model is reached through desk-egress."""
    m = machine(COMPOSE_PROFILES=PROFILE)
    m.set_up(DESK_PUSH_HOSTS="push.example.test *.test")
    before = (m.at / "config" / "instance.env").read_text()
    assert m.ship() != 0
    assert "DESK_PUSH_HOSTS: '*.test'" in m.said and "exp-2 was not shipped" in m.said
    assert m.asked() == "" and m.started() == [] and m.head() == m.commits["exp-1"]
    assert (m.at / "config" / "instance.env").read_text() == before and m.files() == {}


def test_a_live_call_stops_it_first(machine):
    m = machine(COMPOSE_PROFILES=PROFILE)
    (m.fake / "live").write_text("3\n")
    assert m.ship() == 3 and m.asked() == "" and m.head() == m.commits["exp-1"]


def test_a_docker_too_old_for_the_front_desk_holds_nothing_else_up(machine):
    m = machine(COMPOSE_PROFILES=PROFILE)
    (m.fake / "docker-version").write_text("24.0.7\n")
    assert m.ship() == 1
    assert m.started() == ["suslik-gateway"] and len(m.graph) == 1
    assert "CVE-2024-29018" in m.said and "the front desk did not start" in m.said


def test_a_service_that_does_not_get_healthy_is_named(machine):
    m = machine(COMPOSE_PROFILES=PROFILE)
    (m.fake / "unhealthy").write_text("exp-desk-core-1\n")
    assert m.ship() == 1
    assert "not healthy: desk-core" in m.said and m.started() == ["suslik-gateway", *exp.FRONT_DESK] and len(m.graph) == 1


def test_a_release_from_before_this_is_shipped_as_it_was(machine):
    m = machine(COMPOSE_PROFILES=PROFILE)
    assert m.ship() == 0 and m.ship("exp-1") == 0, m.said
    assert m.started() == ["suslik-gateway"] and m.head() == m.commits["exp-1"]


# ------------------------------------------------------------------------------------ stack-init.py --front-desk

def _tree(top) -> dict[str, tuple]:
    return {str(p.relative_to(top)): (p.stat().st_mode, None if p.is_dir() else p.read_bytes()) for p in sorted(top.rglob("*"))}


def _stack_init(tmp, settings: dict, docker="28.0.1") -> subprocess.CompletedProcess:
    fake = tmp.parent / f"{tmp.name}-bin"
    fake.mkdir(exist_ok=True)
    (fake / "docker").write_text(f"#!/bin/sh\necho {docker}\n")
    (fake / "docker").chmod(0o755)
    return subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "stack-init.py"), "--front-desk"], text=True,
                          capture_output=True, env={"PATH": f"{fake}:{os.environ['PATH']}", "HOME": str(tmp.parent),
                                                    "MYBOT_INSTANCE_ENV": env_file(fake / "instance.env", settings)})


def _on(tmp) -> dict:
    return {"STACK_LAYOUT": "hardened", "MODULES": "suslik", "DATA_DIR": str(tmp / "data"), "STATE_DIR": str(tmp / "state"),
            "EXPERIMENTAL_OF_DATA_DIR": "/srv/main", "COMPOSE_PROFILES": PROFILE}


def test_the_directories_alone_are_all_the_services_mount_and_nothing_else(tmp_path):
    (tmp_path / "data").mkdir()
    r = _stack_init(tmp_path, _on(tmp_path))
    assert r.returncode == 0, r.stderr
    made = _tree(tmp_path)
    tokens = {"data/suslik/keys/" + init.gateway_key_file(),
              "data/suslik/keys/" + init.gateway_key_file("SUSLIK_CIRCLES_SETUP_BEARER_FILE", init.EXPERIMENTAL_COMPOSE)}
    assert {p.split("/")[1] for p in made if "/" in p} == {"circles", "suslik"} and len(tokens) == 2
    assert {p for p in made if p.startswith("data/suslik")} == {"data/suslik", "data/suslik/keys"} | tokens
    assert {made[t][0] & 0o777 for t in tokens} == {0o600}
    _, args = handed_over(tmp_path, {**_on(tmp_path), "STATE_DIR": str(tmp_path / "s")} | {
        "EXPERIMENTAL_OF_ASSISTANT_DIR": "/srv/main-home", "OPENCLAW_CONFIG_DIR": "/srv/exp/home", "STACK_NET": "10.213.9",
        "SETUP_STATE_DIR": "/srv/exp/setup", "COMPOSE_PROJECT_NAME": "exp", "EXPERIMENTAL_GATEWAY_PORT": "18793"})
    for s in (*exp.FRONT_DESK, "circles-setup", "circles-login", "circles-enrol"):
        for v in service(s, args).get("volumes") or []:
            src = v.split(":")[0]
            if src.startswith("${DATA_DIR}/"):
                assert "data/" + src.removeprefix("${DATA_DIR}/") in made, f"{s}: Docker would make {src} as root"


def test_the_directories_again_keep_every_key(tmp_path):
    (tmp_path / "data").mkdir()
    assert _stack_init(tmp_path, _on(tmp_path)).returncode == 0
    key = tmp_path / "data" / "circles" / "keys" / "desk-core" / "ed25519.key"
    key.write_text("the key a service made")
    before = _tree(tmp_path / "data")
    r = _stack_init(tmp_path, _on(tmp_path))
    assert r.returncode == 0 and _tree(tmp_path / "data") == before
    assert not [b for _, b in before.values() if b and b.decode() in r.stdout + r.stderr]


@pytest.mark.parametrize("change,docker,why", [({}, "24.0.7", "CVE-2024-29018"), ({"MODULES": "graph"}, "28.0.1", "module suslik"),
                                               ({"GATEWAY_GOOGLE_ACTIONS": "on"}, "28.0.1", "GATEWAY_GOOGLE_ACTIONS")])
def test_a_refusal_makes_nothing_and_says_why(tmp_path, change, docker, why):
    (tmp_path / "data").mkdir()
    r = _stack_init(tmp_path, {**_on(tmp_path), **change}, docker)
    assert r.returncode == 1 and why in r.stderr and _tree(tmp_path) == {"data": _tree(tmp_path)["data"]}


def test_off_it_makes_nothing(tmp_path):
    (tmp_path / "data").mkdir()
    r = _stack_init(tmp_path, {**_on(tmp_path), "COMPOSE_PROFILES": ""})
    assert r.returncode == 0 and "off" in r.stdout and list(_tree(tmp_path)) == ["data"]


# ------------------------------------------------------------------------------------ the services, their caps, the room

def _settings(tmp_path, **kw) -> dict:
    return {"STACK_LAYOUT": "hardened", "MODULES": "suslik", "DATA_DIR": "/srv/exp/data", "STATE_DIR": "/srv/exp/state",
            "OPENCLAW_CONFIG_DIR": str(tmp_path / "home"), "SETUP_STATE_DIR": "/srv/exp/setup", "COMPOSE_PROJECT_NAME": "exp",
            "STACK_NET": "10.213.9", "EXPERIMENTAL_OF_DATA_DIR": "/srv/main-data", "EXPERIMENTAL_GATEWAY_PORT": "18793",
            "EXPERIMENTAL_OF_ASSISTANT_DIR": "/srv/main-home", **kw}


def _services(tmp_path) -> dict[str, dict]:
    _, args = handed_over(tmp_path, _settings(tmp_path, COMPOSE_PROFILES=PROFILE))
    names = set()
    for path in exp.COMPOSE_FILES:
        names |= set(exp.memory_caps(pathlib.Path(ROOT, path).read_text()))
    return {n: service(n, args) for n in sorted(names)}


def test_ship_starts_exactly_the_profile_s_services_each_capped_in_memory_without_swap(tmp_path):
    desk = {n: s for n, s in _services(tmp_path).items() if PROFILE in (s.get("profiles") or [])}
    with open(os.path.join(ROOT, exp.COMPOSE_FILES[0]), encoding="utf-8") as f:
        uncapped = [n for n, s in yaml.safe_load(f)["services"].items() if "circles" in (s.get("profiles") or [])
                    and not s.get("mem_limit")]
    assert uncapped == [] and sorted(desk) == sorted(exp.FRONT_DESK)
    assert [n for n, s in desk.items() if not s.get("mem_limit") or s.get("memswap_limit") != s["mem_limit"]] == []


def test_each_service_starts_after_those_it_calls(tmp_path):
    desk = {n: s for n, s in _services(tmp_path).items() if n in exp.FRONT_DESK}
    at = {re.search(r"\.\d+$", str(net["ipv4_address"]))[0]: n for n, s in desk.items()
          for net in (s["networks"].values() if isinstance(s.get("networks"), dict) else []) if net and net.get("ipv4_address")}
    for name, s in desk.items():
        own = {a for a, n in at.items() if n == name}
        for value in (s.get("environment") or {}).values():
            for addr in re.findall(r"\}(\.\d+):\d+", str(value)):
                if addr in at and addr not in own:
                    assert exp.FRONT_DESK.index(at[addr]) < exp.FRONT_DESK.index(name), f"{name} calls {at[addr]}"


def test_the_caps_are_read_as_yaml_reads_them():
    for path in exp.COMPOSE_FILES:
        text = pathlib.Path(ROOT, path).read_text()
        plain = re.sub(r"!override", "", text)
        want = {n: str(s["mem_limit"]) for n, s in yaml.safe_load(plain)["services"].items() if "mem_limit" in s}
        assert exp.memory_caps(text) == want and len(want) > 1


CAPS = {"embedder": "2600m", "desk-gate": "256m", "desk-core": "512m", "desk-llm": "192m", "desk-llm-proxy": "256m",
        "desk-egress": "128m", "day-signer": "512m", "desk-edge": "64m"}      # 4520 MB
FLOORS = {"memory": 4 * GB, "docker": 5 * GB, "data": 8 * GB}


@pytest.mark.parametrize("memory,docker,data,caps,why", [
    (9 * GB, 8 * GB, 8 * GB, {}, None),
    (4 * GB + 4520 * 1024 ** 2, 8 * GB, 8 * GB, {}, None),                      # exactly the floor is enough
    (4 * GB + 4520 * 1024 ** 2 - 1, 8 * GB, 8 * GB, {}, "memory"),
    (9 * GB, 8 * GB - 1, 8 * GB, {}, "Docker"),
    (9 * GB, 8 * GB, 8 * GB - 1, {}, "this instance writes"),
    (60 * GB, 80 * GB, 80 * GB, {"desk-llm": ""}, "no memory cap this check can read for desk-llm"),
    (60 * GB, 80 * GB, 80 * GB, {"desk-gate": "${SOME:-1g}"}, "for desk-gate"),
])
def test_the_room_keeps_every_floor(memory, docker, data, caps, why):
    got = exp.room_problem({**CAPS, **caps}, memory, {"docker": docker, "data": data}, FLOORS, 3)
    assert got is None if why is None else why in got, got


def test_the_images_count_before_the_pull_and_not_after_it(monkeypatch):
    asked = []
    monkeypatch.setenv("COMPOSE_PROFILES", PROFILE)
    monkeypatch.setattr(exp, "settings_problems", lambda *a: [])
    monkeypatch.setattr(exp, "front_desk_room", lambda images_gb: asked.append(images_gb))
    assert exp.front_desk(dry_run=True, room_only=True) == exp.front_desk(dry_run=True) == 0
    assert asked == [exp.RELEASE_IMAGES_GB, 0]
    assert exp.room_problem(CAPS, 60 * GB, {"docker": 5 * GB, "data": 80 * GB}, FLOORS, 0) is None


@pytest.mark.parametrize("enrol, anchored, up_rc, healthy, rc, started", [
    ("app", False, 0, True, 0, True), ("app", True, 0, True, 0, False), ("", False, 0, True, 0, False),
    ("terminal", False, 0, True, 0, False), ("app", False, 1, True, 1, True), ("app", False, 0, False, 1, True)])
def test_the_app_path_s_service_starts_only_with_the_setting_and_until_circles_is_set_up(
        tmp_path, monkeypatch, enrol, anchored, up_rc, healthy, rc, started):
    """CIRCLES_ENROL=app on an experimental instance: circles-enrol is the app path (frontdesk/circles_setup.py --app)."""
    (tmp_path / "circles" / "anchor").mkdir(parents=True)
    if anchored:
        (tmp_path / "circles" / "anchor" / "genesis.cbor").write_bytes(b"a genesis")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CIRCLES_ENROL", enrol)
    ups = []
    monkeypatch.setattr(exp, "stack", lambda *a, **k: ups.append(a) or subprocess.CompletedProcess(a, up_rc))
    monkeypatch.setattr(exp, "wait_healthy", lambda service, s: healthy)
    assert exp.circles_app_path() == rc
    assert ups == ([("up", "-d", "--no-build", "--no-deps", "circles-enrol")] if started else [])


def test_the_front_desk_s_start_leaves_the_address_to_a_login_open_in_a_terminal(tmp_path, monkeypatch):
    """circles-setup and circles-enrol share one address: while `./install module login circles` holds its lock on
    scripts/ (scripts/installer.py circles_lock), the start leaves the app path to that login, which opens it when it
    ends, and is no failure."""
    import fcntl
    (tmp_path / "circles" / "anchor").mkdir(parents=True)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CIRCLES_ENROL", "app")
    ups = []
    monkeypatch.setattr(exp, "stack", lambda *a, **k: ups.append(a) or subprocess.CompletedProcess(a, 0))
    monkeypatch.setattr(exp, "wait_healthy", lambda service, s: True)
    login = os.open(os.path.join(exp.ROOT, "scripts"), os.O_RDONLY)
    try:
        fcntl.flock(login, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert exp.circles_app_path() == 0 and ups == []
    finally:
        os.close(login)
    assert exp.circles_app_path() == 0 and ups == [("up", "-d", "--no-build", "--no-deps", "circles-enrol")]
    fcntl.flock(held := os.open(os.path.join(exp.ROOT, "scripts"), os.O_RDONLY), fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.close(held)                                                      # and it let go of it


@pytest.mark.parametrize("enrol_rc", [0, 1])
def test_the_front_desk_s_start_opens_the_app_path_and_says_when_it_could_not(tmp_path, monkeypatch, enrol_rc):
    """front_desk(): its services, then circles-enrol where the app path is on and circles not set up; its failure is the
    start's failure."""
    (tmp_path / "circles" / "anchor").mkdir(parents=True)
    monkeypatch.setenv("COMPOSE_PROFILES", PROFILE)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CIRCLES_ENROL", "app")
    monkeypatch.setattr(exp, "settings_problems", lambda *a: [])
    monkeypatch.setattr(exp.settings, "push_hosts_problem", lambda *a: None)
    monkeypatch.setattr(exp, "front_desk_room", lambda *a: None)
    monkeypatch.setattr(exp.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))     # stack-init
    ups = []

    def stack(*a, **k):
        ups.append(a[-1])
        return subprocess.CompletedProcess(a, enrol_rc if a[-1] == "circles-enrol" else 0)
    monkeypatch.setattr(exp, "stack", stack)
    monkeypatch.setattr(exp, "wait_healthy", lambda service, s: True)
    assert exp.front_desk(dry_run=False) == enrol_rc
    assert ups == [*exp.FRONT_DESK, "circles-enrol"]


@pytest.mark.parametrize("profiles", ["", PROFILE, f"a,{PROFILE}", f"experimental-x {PROFILE}", f"{PROFILE}-2", "circles"])
def test_on_means_what_scripts_stack_takes_it_for(tmp_path, monkeypatch, profiles):
    env, args = handed_over(tmp_path, _settings(tmp_path, COMPOSE_PROFILES=profiles))
    monkeypatch.setenv("COMPOSE_PROFILES", profiles)
    on = PROFILE in args
    assert exp.front_desk_on() == on == bool(env["SUSLIK_DESK_URL"])


# ------------------------------------------------------------------------------------ scripts/stack's exports

SOURCES = {"suslik-gateway": "suslik/src", "scheduler": "scripts"}         # an image whose code is in no directory of its name


def test_every_variable_scripts_stack_exports_is_passed_on_and_read():
    """Compose uses it, and where a service gets it as a setting, that service's own code or command reads that setting."""
    script = pathlib.Path(ROOT, "scripts", "stack").read_text()
    exported = {n for line in re.findall(r"^\s*export (.+)$", script, re.M) for n in re.findall(r"\b([A-Z][A-Z0-9_]+)\b(?==|\s|$)", line.split("=")[0])}
    exported.discard("BUILDX_NO_DEFAULT_ATTESTATIONS")                     # docker's own
    assert {"IMAGE_TAG", "SUSLIK_DESK_URL"} <= exported
    files = [pathlib.Path(ROOT, "stack", "compose.yml"), *pathlib.Path(ROOT, "stack", "optional").rglob("*.yml")]
    texts = [re.sub(r"!override", "", f.read_text()) for f in files]
    assert [n for n in sorted(exported) if not any(re.search(r"\$\{" + n + r"\b", t) for t in texts)] == []
    code = {}
    for name, s in yaml.safe_load(texts[0])["services"].items():
        for key, value in (s.get("environment") or {}).items() if isinstance(s.get("environment"), dict) else ():
            if not any(re.search(r"\$\{" + n + r"\b", str(value)) for n in exported):
                continue
            image = re.search(r"/([a-z-]+):\$", str(s.get("image")))
            where = pathlib.Path(ROOT, SOURCES.get(image and image[1], image and image[1] or "none"))
            if where not in code:
                code[where] = "\n".join(p.read_text(errors="replace") for p in where.rglob("*") if p.suffix in (".py", ".js", ".sh"))
            assert re.search(r"\b" + key + r"\b", code[where] + str(s.get("command"))), f"{name} is given {key}, which nothing in {where} reads"
