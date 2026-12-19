# SPDX-License-Identifier: AGPL-3.0-only
"""Setting circles up on an experimental instance, whole: `./install module login circles` in a checkout of its own, the
code it shows in the terminal, the app's bundle through the real gateway (suslik/src/main.js), the real circles-setup
beside the login, the number on both sides, "yes", and the genesis in anchor/, which the real desk-core then reads.

Docker is a stand-in that runs the two services as processes, each with the environment its compose service gives it
and, under /circles, only what it mounts. So a path, a port or a bearer that only one side knows fails here."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

import pytest
from stack_env import ROOT, env_file, filled, handed_over, service

pytest.importorskip("core_desk", reason="desk-core (frontdesk/core_desk.py) is not in this tree")
if not sys.platform.startswith("linux"):
    pytest.skip("the services' own addresses need Linux's 127.0.0.0/8", allow_module_level=True)

import chains as CH  # noqa: E402
import genesis as G  # noqa: E402
import proto as P  # noqa: E402
from test_front_desk_reach import Installation, _ask, gateway_dir  # noqa: E402, F401 (a fixture)

ROUTE = "/api/v1/circles/genesis"
PROJECT = "exp"
SETUP, LOGIN, ENROL = f"{PROJECT}-circles-setup-1", f"{PROJECT}-circles-login", f"{PROJECT}-circles-enrol-1"
DOCKER = r'''#!%(python)s
import json, os, pathlib, signal, subprocess, sys, time
sys.path.insert(0, %(tests)r)
from stack_env import filled, service
box, argv = pathlib.Path(%(box)r), sys.argv[1:]
if argv[:2] == ["compose", "version"]:
    print("2.40.0"); sys.exit()
if argv[0] == "version":
    print("28.0.1"); sys.exit()
if argv[:3] == ["compose", "run", "--help"]:      # a compose whose `run` knows --pull (scripts/stack asks)
    print("      --pull string   Pull image before running"); sys.exit()
with open(box / "asked", "a") as f:
    f.write(json.dumps(argv) + "\n")
def pid(name):
    try:
        n = int((box / name).read_text()); os.kill(n, 0); return n
    except (OSError, ValueError):
        return 0
if argv[0] == "rm":
    for name in argv[2:]:
        if pid(name): os.kill(pid(name), signal.SIGKILL)
        (box / name).unlink(missing_ok=True)
    sys.exit()
if "config" in argv:            # as compose: a service whose profile is off (experimental-off) is in no list
    print(json.dumps({"services": {}})); sys.exit()
if "ps" in argv:
    sys.exit()
at = next(i for i, a in enumerate(argv) if a in ("up", "run"))
name = next(a for a in argv[at:] if a in ("circles-setup", "circles-enrol", "circles-login", "suslik-connect"))
if (box / "no-image").exists():
    sys.exit("No such image")
if name == "suslik-connect":
    sys.exit()
s, view = service(name, argv), box / "seen" / name
for v in s["volumes"]:                                          # what it mounts, and nothing beside it
    src, dst = filled(v, os.environ).split(":")[:2]
    if dst.startswith("/circles"):
        if not os.path.isdir(src): sys.exit(f"Docker would make {src} as root")
        link = view / dst.lstrip("/")
        link.parent.mkdir(parents=True, exist_ok=True)
        link.unlink(missing_ok=True)
        link.symlink_to(src)
env = {"PATH": os.environ["PATH"], "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
       **{k: filled(v, os.environ).replace("/circles", f"{view}/circles") for k, v in s["environment"].items()}}
os.chdir(os.path.join(%(at)r, "frontdesk"))
if name in ("circles-setup", "circles-enrol"):
    own = {"circles-setup": %(setup)r, "circles-enrol": %(enrol)r}[name]
    if pid(own): sys.exit()                                     # as compose: what runs unchanged is left running
    if pid(%(setup)r) or pid(%(enrol)r): sys.exit("Address already in use")     # the two share one address
    with open(box / "setup.log", "ab") as log:
        p = subprocess.Popen([sys.executable, *s["command"]], env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
    (box / own).write_text(str(p.pid))
    for _ in range(100):
        if not subprocess.run([sys.executable, *s["healthcheck"]["test"][2:]], env=env, capture_output=True).returncode: sys.exit()
        time.sleep(0.1)
    sys.exit("unhealthy")
cmd = argv[argv.index(name) + 1:]
if (box / "slow-login").exists():
    time.sleep(3)
wait = box / "code-lives-s"
if wait.exists():                                               # 15 minutes, shortened
    cmd = ["-c", f"import genesis, os, sys; sys.exit(genesis.login(os.environ['CIRCLES_DIR'], wait_s={wait.read_text()}))"]
p = subprocess.Popen([sys.executable, *cmd], env=env)
(box / argv[argv.index("--name") + 1]).write_text(str(p.pid))
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
rc = p.wait()
(box / argv[argv.index("--name") + 1]).unlink(missing_ok=True)
sys.exit(rc)
'''


class App:
    """The owner's phone: one approver key and one recovery code (its key and its blob), kept over every try."""

    def __init__(self, desk: "Instance"):
        self.desk, phone, recovery = desk, P.new_key(), P.new_key()
        self.blob = P.dcbor({"v": 1, "salt": P.salt(), "nonce": P.salt(), "ct": P.b64u(os.urandom(48))})
        agree = P.xwing_pub(os.urandom(32))                      # beside the bundle, which names it by its hash
        self.agree_pubs = {P.key_id(P.pub_of(phone)): agree}
        self.fixed = {"approvers": [{"key": P.key_id(P.pub_of(k)), "pub": P.pub_of(k), **kind} for k, kind in (
            (phone, {"kind": "hardware", "agree_sha256": P.agree_sha256(agree)}), (recovery, {"kind": "recovery"}))],
                      "audit_pub": P.xwing_pub(os.urandom(32)), "recovery_pub": P.xwing_pub(os.urandom(32))}

    def get(self) -> dict:
        code, st = _ask(f"http://127.0.0.1:{self.desk.inst.port}{ROUTE}", token=self.desk.inst.token)
        assert code == 200, st
        return st

    def post(self, session, code: str, components=None) -> tuple[int, dict]:
        g = {"v": 1, **self.fixed, "components": components or {}, "blob_sha256": P.hx(self.blob),
             "ts": int(time.time() * 1000), "salt": P.salt(), "hmac": ""}
        g["hmac"] = P.genesis_mac(P.untyped_code(code), g)
        self.genesis = g
        return _ask(f"http://127.0.0.1:{self.desk.inst.port}{ROUTE}", "POST",
                    {"session": session, "bundle": g, "blob": P.b64u(self.blob), "agree_pubs": self.agree_pubs},
                    self.desk.inst.token)

    def enrol(self, code: str, typed: str = "") -> dict:
        """Type the code in: the open session, its components checked under the code, the bundle."""
        st = self.get()
        assert st["state"] == "waiting" and st["path"] == "terminal", st
        assert st["components_mac"] == G.components_mac(P.untyped_code(code), st["components"])
        status, got = self.post(st["session"], typed or code, st["components"])
        assert (status, got["state"]) == (200, "received"), got
        assert got["fingerprint"] == P.fingerprint(P.dcbor(self.genesis))
        return got


class Terminal:
    """`./install module login circles`, typed on the server."""

    def __init__(self, desk: "Instance", *flags: str):
        self.desk, self.said = desk, ""
        self.p = subprocess.Popen(["./install", "module", "login", "circles", *flags], cwd=desk.at, env=desk.env, text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        desk.terminals.append(self)

    def _read(self) -> None:
        while c := self.p.stdout.read(1):
            self.said += c

    def until(self, pattern: str, s: float = 60) -> re.Match:
        end = time.monotonic() + s
        while not (m := re.search(pattern, self.said)):
            assert time.monotonic() < end and (self.p.poll() is None or self.reader.is_alive()), self.said
            time.sleep(0.02)
        return m

    def code(self) -> str:
        return self.until(r"Code: ([A-Z2-7 ]{31})\n[\s\S]*draft-check +\d")[1].replace(" ", "")

    def type(self, text: str) -> None:
        self.p.stdin.write(text + "\n")
        self.p.stdin.flush()

    def ended(self, s: float = 60) -> int:
        rc = self.p.wait(s)
        self.reader.join(10)
        return rc


class Instance:
    """An experimental instance in its own checkout, its gateway and desk-core running, circles not set up."""

    def __init__(self, tmp, gateway: str, **settings):
        self.tmp, self.at, self.box, self.terminals = tmp, tmp / "checkout", tmp / "box", []
        for d in (self.box, tmp / "bin"):
            d.mkdir(parents=True)
        for d in ("config", "scripts", "stack", "frontdesk", "connectors", "media-proxy"):
            shutil.copytree(os.path.join(ROOT, d), self.at / d, symlinks=True,
                            ignore=shutil.ignore_patterns("node_modules", "__pycache__", "instance.env", "*.pyc"))
        shutil.copy(os.path.join(ROOT, "install"), self.at / "install")
        self.inst = Installation(tmp / "inst", gateway, **{**EXPERIMENTAL, "EXPERIMENTAL_OF_DATA_DIR": str(tmp / "main-data"),
                                                          "EXPERIMENTAL_OF_ASSISTANT_DIR": str(tmp / "main-home"), **settings})
        env_file(self.at / "config" / "instance.env", self.inst.settings)
        docker = tmp / "bin" / "docker"
        docker.write_text(DOCKER % {"python": sys.executable, "tests": os.path.join(ROOT, "tests"), "box": str(self.box),
                                    "at": str(self.at), "setup": SETUP, "enrol": ENROL})
        docker.chmod(0o755)
        self.env = {"PATH": f"{tmp / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp), "PYTHONUNBUFFERED": "1",
                    "PYTHONDONTWRITEBYTECODE": "1"}
        self.circles = self.inst.data / "circles"

    def asked(self) -> list[list[str]]:
        p = self.box / "asked"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def running(self) -> list[str]:
        return [n for n in (SETUP, LOGIN, ENROL) if (self.box / n).exists()]


EXPERIMENTAL = {"COMPOSE_PROJECT_NAME": PROJECT, "COMPOSE_PROFILES": "experimental-circles", "EXPERIMENTAL_GATEWAY_PORT": "18793",
                "EXPERIMENTAL_OF_PROJECT": "main", "IMAGE_SOURCE": "pull", "IMAGE_NAMESPACE": "jagajaga/suslik", "IMAGE_TAG": "exp-1"}


@pytest.fixture(scope="module")
def desk(tmp_path_factory, gateway_dir):                                                   # noqa: F811 (the fixture)
    tmp = tmp_path_factory.mktemp("setup")
    (tmp / "inst").mkdir()
    d = Instance(tmp, gateway_dir)
    try:
        made = d.inst.stack_init("--front-desk")
        assert made.returncode == 0, made.stderr
        d.inst.desk_core()
        d.inst.gateway()
        yield d
    finally:
        d.inst.stop()
        subprocess.run([str(tmp / "bin" / "docker"), "rm", "-f", SETUP, LOGIN, ENROL], check=False)


@pytest.fixture
def phone(desk):
    return App(desk)


def _folders(desk) -> dict[str, tuple]:
    return {str(p): (p.stat().st_uid, p.stat().st_gid, p.stat().st_mode) for p in desk.circles.rglob("*") if p.is_dir()}


@pytest.fixture
def clean(desk):
    """Before and after each set-up: nothing anchored, and both containers gone."""
    anchor = desk.circles / "anchor"
    was = anchor.stat()
    shutil.rmtree(anchor)
    anchor.mkdir(0o755)
    os.chown(anchor, was.st_uid, was.st_gid)                     # run as root, the installer gave it to the desk's user
    made = _folders(desk)
    yield
    for t in desk.terminals:
        if t.p.poll() is None:                                  # only after a failed test
            os.killpg(t.p.pid, signal.SIGINT)
            t.ended()
    desk.terminals.clear()
    assert _folders(desk) == made                                # the owner and the mode of each folder
    assert desk.running() == []
    assert list((desk.circles / "enrol-in").iterdir()) == []
    for flag in ("code-lives-s", "no-image", "slow-login"):
        (desk.box / flag).unlink(missing_ok=True)


def _nobody_there(phone: App) -> None:
    st = phone.get()
    assert (st["state"], st["path"], st["session"]) == ("none", "terminal", None) and st["text"]
    code, r = phone.post("a-session-of-before", P.typed_code(os.urandom(16)))
    assert (code, r["code"]) == (409, "no_session") and r["error"] == st["text"]


def test_the_whole_set_up_from_the_code_to_the_anchor(desk, phone, clean):
    _nobody_there(phone)
    t = Terminal(desk)
    code = t.code()
    which = f"{PROJECT} in {desk.at} (the experimental instance beside main)"
    assert which in t.said[:t.said.index("Code:")] and str(desk.circles) in t.said[:t.said.index("Code:")]
    assert desk.running() == [SETUP, LOGIN]
    got = phone.enrol(code)
    assert t.until(r"this number:\n +((?:\d{5} ?){4})")[1].strip() == got["short_fingerprint"]
    assert phone.get()["state"] == "received" and not (desk.circles / "anchor" / "genesis.cbor").exists()
    t.type("yes")
    t.until("Done\\.")
    end = phone.get()
    assert end["state"] in ("confirmed", "done")
    assert t.ended() == 0, t.said
    g = (desk.circles / "anchor" / "genesis.cbor").read_bytes()
    assert g == P.dcbor(phone.genesis) and (desk.circles / "anchor" / "recovery-blob.cbor").read_bytes() == phone.blob
    # with both gone, desk-core says it is set up, and neither side takes another
    for _ in range(100):
        if (st := phone.get())["state"] == "done":
            break
        time.sleep(0.1)
    assert (st["state"], st["fingerprint"], st["short_fingerprint"]) == ("done", got["fingerprint"], got["short_fingerprint"])
    status, r = phone.post("again", code)
    assert (status, r["code"]) == (409, "anchored")
    t = Terminal(desk)
    assert t.ended() == 1 and "already set up" in t.said and "Code:" not in t.said
    assert (desk.circles / "anchor" / "genesis.cbor").read_bytes() == g
    # nothing pulled, nothing built; the bearer in no output and in nothing asked of docker
    started = [a for a in desk.asked() if "up" in a or "run" in a]
    assert started and all(a[a.index("--pull") + 1] == "never" and a.count("--pull") == 1 for a in started)
    assert all("--no-build" in a for a in started if "up" in a) and not any("build" in a or "pull" in a for a in desk.asked())
    bearer = (desk.circles / "keys" / "suslik-gateway-circles-setup" / "bearer").read_text().strip()
    logs = (desk.box / "setup.log").read_text() + desk.inst.said("gateway") + desk.inst.said("desk-core")
    assert len(bearer) >= 43 and bearer not in t.said + json.dumps(desk.asked()) + logs
    assert code not in logs + json.dumps(desk.asked())


def test_a_bundle_under_another_code_is_refused_and_writes_nothing(desk, phone, clean):
    t = Terminal(desk)
    phone.enrol(t.code(), typed=P.typed_code(os.urandom(16)))
    t.until("Refused: .*Nothing was written")
    time.sleep(2.5)                                              # longer than the app's 2 s between two looks
    assert phone.get()["state"] == "refused"                    # it hears how the login ended before the service goes
    assert t.ended() == 1 and list((desk.circles / "anchor").iterdir()) == []


def test_after_an_expired_code_a_new_login_takes_the_same_recovery_code(desk, phone, clean):
    (desk.box / "code-lives-s").write_text("3")
    t = Terminal(desk)
    old = t.code()
    session = phone.get()["session"]
    t.until("The code expired")
    assert phone.get()["state"] == "expired"
    assert phone.post(session, old)[1]["code"] == "no_session"
    assert t.ended() == 1 and list((desk.circles / "anchor").iterdir()) == []
    _nobody_there(phone)
    (desk.box / "code-lives-s").unlink()
    t = Terminal(desk)
    code = t.code()
    assert code != old
    st = phone.get()
    assert phone.post(session, code, st["components"])[1]["code"] == "no_session"       # the first login's session
    phone.enrol(code)
    t.until("Type yes")
    t.type("yes")
    assert t.ended() == 0, t.said
    assert (desk.circles / "anchor" / "recovery-blob.cbor").read_bytes() == phone.blob


def test_another_number_on_the_app_writes_nothing(desk, phone, clean):
    t = Terminal(desk)
    phone.enrol(t.code())
    t.until("Type yes")
    t.type("no")
    assert t.ended() == 1 and "Nothing was written" in t.said and list((desk.circles / "anchor").iterdir()) == []


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_a_second_terminal_is_refused_and_stopping_the_first_leaves_nothing_open(desk, phone, clean, sig):
    t = Terminal(desk)
    code = t.code()
    second = Terminal(desk)
    assert second.ended() == 2 and "already open in another terminal" in second.said and "Code:" not in second.said
    assert desk.running() == [SETUP, LOGIN] and phone.get()["state"] == "waiting"
    session = phone.get()["session"]
    (os.killpg if sig == signal.SIGINT else os.kill)(t.p.pid, sig)                # Ctrl-C reaches the whole terminal
    assert t.ended() == 130, t.said
    assert desk.running() == [] and list((desk.circles / "anchor").iterdir()) == []
    _nobody_there(phone)
    assert phone.post(session, code)[1]["code"] == "no_session"


def test_two_terminals_at_the_same_moment_open_one_set_up(desk, phone, clean):
    both = [Terminal(desk), Terminal(desk)]
    end = time.monotonic() + 60
    while not any(t.p.poll() is not None for t in both) and time.monotonic() < end:
        time.sleep(0.05)
    refused, first = sorted(both, key=lambda t: t.p.poll() is None)
    assert refused.ended() == 2 and "already open in another terminal" in refused.said
    phone.enrol(first.code())                                   # the refused one took nothing of it down
    first.until("Type yes")
    first.type("no")
    assert first.ended() == 1


def test_what_a_killed_command_left_running_is_replaced(desk, phone, clean):
    t = Terminal(desk)
    old = t.code()
    os.kill(t.p.pid, signal.SIGKILL)
    t.p.wait()
    assert desk.running() == [SETUP, LOGIN]
    assert phone.get()["state"] == "waiting"
    (desk.box / "slow-login").write_text("")
    again = Terminal(desk)
    again.until("Its data:")
    seen = set()
    while "Code:" not in again.said and again.p.poll() is None:      # the killed one's session is not shown again
        if desk.running() == [SETUP]:
            seen.add(phone.get()["state"])
    (desk.box / "slow-login").unlink()
    code = again.code()
    assert code != old and seen == {"none"}
    phone.enrol(code)
    again.until("Type yes")
    again.type("no")
    assert again.ended() == 1


def test_without_the_release_s_image_it_says_so_and_asks_for_no_code(desk, clean):
    (desk.box / "no-image").write_text("")
    t = Terminal(desk)
    assert t.ended() == 2 and "deploy this release first" in t.said and "Code:" not in t.said


def test_when_its_folders_cannot_be_made_it_stops_before_any_container(desk, clean):
    init = desk.at / "scripts" / "stack-init.py"
    was = init.read_text()
    assert was.count("sys.exit(main(sys.argv[1:]))") == 1        # run it fails; imported, its rules are still there
    init.write_text(was.replace("sys.exit(main(sys.argv[1:]))", "sys.exit('a folder is in the way')"))
    try:
        asked = len(desk.asked())
        t = Terminal(desk)
        assert t.ended() == 2 and "circles may not run here (the reason is above)" in t.said and "Code:" not in t.said
        assert not [a for a in desk.asked()[asked:] if "up" in a or "run" in a]
    finally:
        init.write_text(was)


def test_with_desk_core_down_and_no_set_up_open_the_app_hears_that(desk, phone, clean):
    desk.inst.stop("desk-core")
    try:
        url = f"http://127.0.0.1:{desk.inst.port}{ROUTE}"
        for method, body in (("GET", None), ("POST", {})):
            code, r = _ask(url, method, body, desk.inst.token)
            assert (code, r["code"]) == (503, "desk_down")
    finally:
        desk.inst.desk_core()


def test_the_service_takes_only_its_bearer_and_only_that_route(desk, clean):
    t = Terminal(desk)
    t.code()
    env = desk.inst.as_run("suslik-gateway")
    with open(env["SUSLIK_CIRCLES_SETUP_BEARER_FILE"], encoding="ascii") as f:
        token = f.read().strip()
    url = env["SUSLIK_CIRCLES_SETUP_URL"]
    assert _ask(url + "/v1/logins/circles", token=token)[0] == 200
    with open(env["SUSLIK_DESK_BEARER_FILE"], encoding="ascii") as f:
        other = f.read().strip()
    for bad in ("", "x" * 43, other):
        assert _ask(url + "/v1/logins/circles", token=bad)[0] == 401
        assert _ask(url + "/v1/logins/circles", "POST", {}, bad)[0] == 401
    for method, path in (("GET", "/v1/logins"), ("GET", "/v1/circles/state"), ("DELETE", "/v1/logins/circles"),
                         ("POST", "/v1/logins/circles/reset"), ("GET", "/")):
        assert _ask(url + path, method, None, token)[0] in (404, 405), path
    os.killpg(t.p.pid, signal.SIGINT)
    assert t.ended() == 130


def test_the_service_ends_by_itself_when_the_login_is_gone(tmp_path, monkeypatch):
    import circles_setup as S
    assert S.LIFE_S >= G.SESSION_TTL_S + G.WRITE_AGE_MS / 1000 and S.LIFE_S < 3600 and S.TERMINAL not in G.APP_ORIGINS
    (tmp_path / "keys" / "suslik-gateway-circles-setup").mkdir(parents=True)
    (tmp_path / "keys" / "suslik-gateway-circles-setup" / "bearer").write_text("x" * 43)
    monkeypatch.setenv("CIRCLES_DIR", str(tmp_path))
    monkeypatch.setenv("SETUP_LISTEN", "127.0.0.1:0")
    at = time.monotonic()
    S.main(life_s=0.3)
    assert time.monotonic() - at < 5


# ------------------------------------------------------------------------------------------- where it must not run

def _tree(top) -> dict[str, tuple]:
    return {str(p.relative_to(top)): (p.lstat().st_mode, p.lstat().st_mtime_ns) for p in sorted(top.rglob("*"))}


@pytest.mark.parametrize("settings", [
    {"EXPERIMENTAL_OF_DATA_DIR": "", "COMPOSE_PROFILES": "", "COMPOSE_PROJECT_NAME": "main"},                    # the main instance
    {"EXPERIMENTAL_OF_DATA_DIR": "", "COMPOSE_PROFILES": "experimental-circles", "COMPOSE_PROJECT_NAME": "main"},
    {"COMPOSE_PROFILES": ""}])                                                        # an experimental one with circles off
def test_where_circles_is_off_it_refuses_and_leaves_nothing_behind(tmp_path, settings):
    (tmp_path / "inst").mkdir()
    d = Instance(tmp_path, "", **settings)
    before = _tree(tmp_path)
    t = Terminal(d)
    assert t.ended() == 2
    name = settings.get("COMPOSE_PROJECT_NAME", PROJECT)
    assert f"circles is not switched on in {name} in {d.at}" in t.said and "nothing was started and nothing written" in t.said
    assert "Code:" not in t.said and d.asked() == [] and _tree(tmp_path) == before


@pytest.mark.parametrize("theirs", ["the same", "slash", "link", "inside", "around", "dots"])
def test_settings_that_point_at_the_main_instance_s_data_touch_nothing(tmp_path, theirs):
    """A settings file copied from the main instance: not one file, folder, mode or time there changes."""
    (tmp_path / "inst").mkdir()
    main = tmp_path / "srv" / "main-data"
    for sub in ("suslik/keys", "circles/keys/desk-core", "circles/enrol"):
        (main / sub).mkdir(parents=True)
    (main / "circles" / "enrol" / "session.json").write_text("{}")
    (tmp_path / "srv" / "link").symlink_to(main)
    data = {"the same": main, "slash": f"{main}/", "link": tmp_path / "srv" / "link", "inside": main / "exp",
            "around": tmp_path / "srv", "dots": f"{main}/../main-data"}[theirs]
    d = Instance(tmp_path, "", EXPERIMENTAL_OF_DATA_DIR=str(main))
    d.inst.settings["DATA_DIR"] = str(data)
    env_file(d.at / "config" / "instance.env", d.inst.settings)
    before = _tree(tmp_path)
    t = Terminal(d)
    assert t.ended() == 2
    assert "overlaps the main instance's" in t.said and "nothing was started and nothing written" in t.said
    assert "Code:" not in t.said and d.asked() == [] and _tree(tmp_path) == before


def test_a_normal_installation_keeps_suslik_connect_s_login(tmp_path):
    (tmp_path / "inst").mkdir()
    d = Instance(tmp_path, "", MODULES="suslik,circles", EXPERIMENTAL_OF_DATA_DIR="", COMPOSE_PROFILES="", COMPOSE_PROJECT_NAME="main")
    t = Terminal(d)
    assert t.ended() == 0, t.said
    assert f"Setting up circles for main in {d.at}." in t.said and "experimental" not in t.said
    run = [a for a in d.asked() if "run" in a]
    assert [a[-4:] for a in run] == [["suslik-connect", "python3", "frontdesk/genesis.py", "login"]]
    assert "SUSLIK_CIRCLES_SETUP_URL" not in service("suslik-gateway", run[0])["environment"]
    assert service("circles-setup", run[0]) == {} == service("circles-login", run[0])


# ------------------------------------------------------------------------------------------------- the two services

@pytest.fixture(scope="module")
def services(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("services")
    settings = {**EXPERIMENTAL, "STACK_LAYOUT": "hardened", "MODULES": "suslik", "DATA_DIR": "/srv/exp/data", "STATE_DIR": "/srv/exp/state",
                "VAULT_HOST_DIR": "/srv/exp/vault", "OWNER_NAME": "Alex", "ASKER_PUBLIC_NAME": "ask.example.test", "STACK_NET": "10.213.9", "OPENCLAW_CONFIG_DIR": str(tmp / "home"), "SETUP_STATE_DIR": "/srv/exp/setup",
                "EXPERIMENTAL_OF_DATA_DIR": "/srv/main", "EXPERIMENTAL_OF_ASSISTANT_DIR": "/srv/main-home", "CIRCLES_ENROL": "app"}
    env, args = handed_over(tmp, settings)
    return {n: json.loads(filled(json.dumps(service(n, args)), env)) for n in
            ("circles-setup", "circles-login", "circles-enrol", "desk-core", "suslik-gateway", "suslik-connect")}


@pytest.mark.parametrize("name", ["circles-setup", "circles-login", "circles-enrol"])
def test_both_are_locked_down_and_no_up_starts_them(services, name):
    s = services[name]
    assert s["image"] == services["desk-core"]["image"] and "build" not in s
    assert s["profiles"] == services["suslik-connect"]["profiles"] == ["experimental-off"] and s["restart"] == "no"
    assert s["read_only"] is True and s["cap_drop"] == ["ALL"] and s["security_opt"] == ["no-new-privileges:true"]
    assert s["mem_limit"] == s["memswap_limit"] and s["user"] == "1000:1000" and s["pids_limit"]
    assert not {"ports", "privileged", "cap_add", "devices", "extra_hosts", "pid", "ipc", "secrets", "env_file", "tmpfs"} & set(s)
    assert not [v for v in s["volumes"] if "docker.sock" in v]


def test_the_service_sees_the_session_and_the_place_for_the_bundle_and_no_more(services):
    """The terminal path's service writes no anchor, also where the app path is on: that is circles-enrol's."""
    s, root = services["circles-setup"], "/srv/exp/data/circles/"
    assert sorted(s["volumes"]) == [root + "enrol-in:/circles/enrol-in", root + "enrol:/circles/enrol:ro",
                                    root + "keys/suslik-gateway-circles-setup:/circles/keys/suslik-gateway-circles-setup:ro"]
    assert "CIRCLES_ENROL" not in s["environment"] and s["command"] == ["circles_setup.py"]
    assert list(s["networks"]) == ["desk"]                              # no way out: an internal network
    gw = services["suslik-gateway"]
    assert "desk" in gw["networks"] and gw["environment"]["SUSLIK_CIRCLES_SETUP_URL"] == "http://" + s["environment"]["SETUP_LISTEN"]
    assert services["circles-login"]["network_mode"] == "none" and "networks" not in services["circles-login"]


def test_the_app_path_s_service_sees_what_writing_a_genesis_writes_and_no_more(services):
    """circles-enrol: the published keys and the open session read-only, its first-use secret, and what
    genesis.write_anchor writes. Never log/, a component's keys/, enrol-in/ or the rest. The gateway reaches it where it
    reaches circles-setup; the setting comes from this instance's own settings."""
    s, setup, root = services["circles-enrol"], services["circles-setup"], "/srv/exp/data/circles/"
    assert sorted(s["volumes"]) == sorted([
        root + "enrol:/circles/enrol:ro", root + "keys/suslik-gateway-circles-setup:/circles/keys/suslik-gateway-circles-setup:ro",
        root + "pub:/circles/pub:ro", root + "enrol-app:/circles/enrol-app", root + "anchor:/circles/anchor",
        root + "devices:/circles/devices", root + "marks:/circles/marks", root + "digest:/circles/digest"])
    assert s["environment"] == {**setup["environment"], "CIRCLES_ENROL": "app"} and s["command"] == ["circles_setup.py", "--app"]
    assert s["networks"] == setup["networks"] and s["healthcheck"] == setup["healthcheck"]


@pytest.fixture(scope="module")
def app_desk(tmp_path_factory, gateway_dir):                                               # noqa: F811 (the fixture)
    """An experimental instance whose host wrote CIRCLES_ENROL=app."""
    tmp = tmp_path_factory.mktemp("app-path")
    (tmp / "inst").mkdir()
    d = Instance(tmp, gateway_dir, CIRCLES_ENROL="app")
    try:
        made = d.inst.stack_init("--front-desk")
        assert made.returncode == 0, made.stderr
        d.inst.desk_core()
        d.inst.gateway()
        G.published(str(d.circles), make=True)      # each component publishes its key as it starts; desk-core's is there
        yield d
    finally:
        d.inst.stop()
        subprocess.run([str(tmp / "bin" / "docker"), "rm", "-f", SETUP, LOGIN, ENROL], check=False)


def _alive(pid_file) -> bool:
    try:
        os.kill(int(pid_file.read_text()), 0)
        return True
    except (OSError, ValueError):
        return False


def _front_desk_start(desk) -> None:
    """What the front desk's start does there for the app path (scripts/experimental.py circles_app_path)."""
    up = subprocess.run(["scripts/stack", "up", "-d", "--no-build", "--no-deps", "circles-enrol"], cwd=desk.at,
                        env=desk.env, capture_output=True, text=True)
    assert up.returncode == 0, up.stdout + up.stderr


def test_a_login_in_the_terminal_shuts_the_app_path_while_it_runs_and_opens_it_again_after(app_desk):
    """The two services share one address: the login removes circles-enrol before circles-setup starts, its session alone
    is answered, and once it ends with circles still not set up, circles-enrol runs again and the login says so."""
    phone = App(app_desk)
    _front_desk_start(app_desk)
    assert phone.get()["path"] == "app" and _alive(app_desk.box / ENROL)
    (app_desk.box / "code-lives-s").write_text("4")
    t = Terminal(app_desk)
    t.code()
    st = phone.get()
    assert (st["state"], st["path"], st["tofu_secret"]) == ("waiting", "terminal", None) and st["session"]
    assert not _alive(app_desk.box / ENROL) and _alive(app_desk.box / SETUP)
    t.until("The code expired")
    assert t.ended() == 1
    (app_desk.box / "code-lives-s").unlink()
    assert "the app can set it up again" in t.said
    assert _alive(app_desk.box / ENROL) and not (app_desk.box / SETUP).exists()
    st = phone.get()
    assert (st["state"], st["path"]) == ("waiting", "app") and st["tofu_secret"]
    assert not (app_desk.circles / "anchor" / "genesis.cbor").exists()


def _set(desk, value: str) -> str:
    """`./install set CIRCLES_ENROL=...`, typed on the server."""
    r = subprocess.run(["./install", "set", f"CIRCLES_ENROL={value}"], cwd=desk.at, env=desk.env, capture_output=True,
                       text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def test_a_reset_closes_the_app_path_and_only_the_owner_opens_it_again(app_desk):
    """A lost phone may still be signed in. --reset-approvers writes CIRCLES_ENROL=terminal and removes circles-enrol
    before its code, says to unpair the lost phone, and an expired login leaves the app path shut. `./install set` then
    starts and stops circles-enrol, though `scripts/stack config` lists no service of the experimental-off profile."""
    phone, env = App(app_desk), app_desk.at / "config" / "instance.env"
    was = env.read_text()
    try:
        _front_desk_start(app_desk)
        assert phone.get()["path"] == "app" and _alive(app_desk.box / ENROL)
        (app_desk.box / "code-lives-s").write_text("2")
        t = Terminal(app_desk, "--reset-approvers")
        t.code()
        assert "unpair the lost" in t.said and "./install set CIRCLES_ENROL=app" in t.said
        assert not _alive(app_desk.box / ENROL) and "\nCIRCLES_ENROL=terminal\n" in env.read_text()
        t.until("The code expired")
        assert t.ended() == 1
        (app_desk.box / "code-lives-s").unlink()
        assert "the app can set it up again" not in t.said and not _alive(app_desk.box / ENROL)
        st = phone.get()
        assert st["path"] != "app" and not st.get("tofu_secret"), st
        said = _set(app_desk, "app")
        assert "circles-enrol started" in said and _alive(app_desk.box / ENROL)
        st = phone.get()
        assert (st["state"], st["path"]) == ("waiting", "app") and st["tofu_secret"]
        said = _set(app_desk, "terminal")
        assert "circles-enrol stopped" in said and not _alive(app_desk.box / ENROL)
        st = phone.get()
        assert st["path"] != "app" and not st.get("tofu_secret"), st
    finally:
        env.write_text(was)
        (app_desk.box / "code-lives-s").unlink(missing_ok=True)
        subprocess.run([str(app_desk.tmp / "bin" / "docker"), "rm", "-f", ENROL], check=False)
        assert not (app_desk.circles / "anchor" / "genesis.cbor").exists()


def test_a_reset_that_cannot_start_still_shuts_the_app_path(app_desk):
    """A reset that stops before its login (another set-up holds the lock here) has already written CIRCLES_ENROL=terminal
    and removed circles-enrol, which would otherwise keep serving the app path with the setting it started with."""
    import fcntl
    phone, env = App(app_desk), app_desk.at / "config" / "instance.env"
    was = env.read_text()
    other = os.open(app_desk.at / "scripts", os.O_RDONLY)
    try:
        _front_desk_start(app_desk)
        assert phone.get()["path"] == "app" and _alive(app_desk.box / ENROL)
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        t = Terminal(app_desk, "--reset-approvers")
        assert t.ended() == 2 and "already open in another terminal" in t.said and "Code:" not in t.said
        assert "unpair the lost" in t.said and "\nCIRCLES_ENROL=terminal\n" in env.read_text()
        assert not _alive(app_desk.box / ENROL)
        st = phone.get()
        assert st["path"] != "app" and not st.get("tofu_secret"), st
    finally:
        os.close(other)
        env.write_text(was)
        subprocess.run([str(app_desk.tmp / "bin" / "docker"), "rm", "-f", ENROL], check=False)


def test_with_circles_enrol_app_the_app_sets_it_up_in_one_tap(app_desk):
    """Then the phone alone through the real gateway: no terminal, no code. circles-enrol sees only what it mounts, two
    phones post at once, one writes anchor/ once and the other hears that number through the real client, desk-core
    reads it, and circles-enrol ends by itself."""
    phone, other = App(app_desk), App(app_desk)
    _front_desk_start(app_desk)
    st = phone.get()
    assert (st["state"], st["path"], st["session"], st["components_mac"]) == ("waiting", "app", None, None), st
    comps, secret, code = st["components"], st["tofu_secret"], P.typed_code(P.unb64u(st["tofu_secret"]))
    assert comps == G.published(str(app_desk.circles), make=False) and set(comps) == set(G.PHASE2)
    assert other.get()["tofu_secret"] == secret                         # the same attempt
    got = {}
    both = [threading.Thread(target=lambda a=a: got.__setitem__(a, a.post(None, code, comps))) for a in (phone, other)]
    for x in both:
        x.start()
    for x in both:
        x.join(30)
    (won, (status, done)), (lost, (late, refused)) = sorted(got.items(), key=lambda kv: kv[1][0])
    own = P.fingerprint(P.dcbor(won.genesis))
    assert status == 200 and done["state"] in ("confirmed", "done") and done["fingerprint"] == own, done
    assert (late, refused["code"], refused["fingerprint"], refused["short_fingerprint"]) == (
        409, "anchored", own, P.short_fingerprint(own)), refused
    assert P.fingerprint(P.dcbor(lost.genesis)) != own                 # the other phone sees a number not its own
    first = P.dcbor(won.genesis)
    assert (app_desk.circles / "anchor" / "genesis.cbor").read_bytes() == first
    assert (app_desk.circles / "anchor" / "recovery-blob.cbor").read_bytes() == won.blob
    assert not (app_desk.circles / "enrol-app" / "tofu.json").exists()
    for _ in range(100):
        if (st := phone.get())["state"] == "done":
            break
        time.sleep(0.1)
    assert (st["state"], st["fingerprint"], st["short_fingerprint"]) == ("done", own, P.short_fingerprint(own))
    for _ in range(100):
        if not _alive(app_desk.box / ENROL):
            break
        time.sleep(0.1)
    else:
        pytest.fail("circles-enrol still runs once circles is set up")
    # once only, with nobody left but desk-core: a late bundle still hears the number that is there
    status, r = phone.post(None, code, comps)
    assert (status, r["code"], r["fingerprint"]) == (409, "anchored", own)
    assert (app_desk.circles / "anchor" / "genesis.cbor").read_bytes() == first
    logs = (app_desk.box / "setup.log").read_text() + app_desk.inst.said("gateway")
    assert secret not in logs and code not in logs                     # the first-use secret is in no log


def test_a_set_up_stopped_before_its_recovery_blob_is_not_called_finished(tmp_path):
    (tmp_path / "anchor").mkdir()
    (tmp_path / "anchor" / "genesis.cbor").write_bytes(b"x")
    said = []
    assert G.login(str(tmp_path), say=said.append) == 1 and "--reset-approvers" in said[0] and "last step" in said[0]
    (tmp_path / "anchor" / "recovery-blob.cbor").write_bytes(b"x")
    assert G.login(str(tmp_path), say=said.append) == 1 and "already set up" in said[1]


def test_a_session_left_by_a_killed_login_is_over_when_its_time_is(tmp_path):
    """Nobody is left to write "expired" into it."""
    (tmp_path / "enrol").mkdir()
    (tmp_path / "enrol" / "session.json").write_text(json.dumps({"v": 1, "id": "s", "state": "waiting", "expires_at": 1000}))
    assert G.app_get(str(tmp_path), "terminal", now=999)["state"] == "waiting"
    assert G.app_get(str(tmp_path), "terminal", now=1000)["state"] == "expired"
    with pytest.raises(G.GenesisError) as e:
        G.app_post(str(tmp_path), "terminal", {"session": "s", "bundle": {}, "blob": ""}, now=1000)
    assert e.value.code == "no_session"


def test_the_open_session_holds_nothing_secret(tmp_path):
    said = []
    assert G.login(str(tmp_path), say=said.append, wait_s=0, poll_s=0.01) == 1
    code = re.search(r"Code: ([A-Z2-7 ]{31})", "\n".join(said))[1].replace(" ", "")
    s = json.loads((tmp_path / "enrol" / "session.json").read_text())
    assert set(s) == {"v", "id", "components", "mac", "expires_at", "state"}
    assert code not in json.dumps(s) and P.b64u(P.untyped_code(code)) not in json.dumps(s)
    assert s["components"] == {c: CH.published_pub(str(tmp_path), c) for c in G.PHASE2}
