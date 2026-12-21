# SPDX-License-Identifier: AGPL-3.0-only
"""The unattended boot driver: certificate, install, database, assistant, suslik. Every external effect
(commands, TLS, sleeping, the clock, the sign-in) is a fake; nothing starts a container."""
import hashlib
import hmac
import importlib.util
import json
import os
import re
import stat
import urllib.parse

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sb = _load("setup_boot", "scripts/setup_boot.py")
status = _load("setup_status_t", "stack/setup/status.py")
installer = _load("installer_t", "scripts/installer.py")
pins_mod = _load("pins_t", "scripts/pins.py")

CODE = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567ABCDEFGHIJKLMNOPQRST"[:52]
ANTHROPIC = "sk-ant-api03-SECRETSECRETSECRET"
PS_ALL_OK = [{"Service": s, "State": "running", "Health": h} for s, h in
             [("memgraph", "healthy"), ("openclaw-gateway", "healthy"), ("suslik-gateway", "healthy"),
              ("public-edge", ""), ("setup-status", "")]]
OWNER = {"username": "owner", "password": "pw-secret-value", "totp_uri": "otpauth://totp/x?secret=Y"}
PAIR = {"pair_code": "ABCD2345", "pair_expires": 1795000900}


class Fake:
    def __init__(self):
        self.calls = []
        self.ps = PS_ALL_OK
        self.rules = []          # (predicate(argv), (rc, output) or callable)
        self.installs = 0

    def __call__(self, argv, input=None):
        self.calls.append(list(argv))
        for pred, answer in self.rules:
            if pred(argv):
                rule = answer(argv) if callable(answer) else answer
                if rule is not None:
                    return rule
        j = " ".join(argv)
        if argv[:4] == ["ip", "-4", "route", "get"]:
            return 0, "1.1.1.1 via 203.0.113.1 dev eth0 src 203.0.113.7 uid 0\n"
        if j.endswith(" ps -a --format json"):
            return 0, json.dumps(self.ps)
        if j.endswith("wget -qO- http://127.0.0.1:8000/healthz"):
            return 0, json.dumps({"ok": True, "openclaw": "ready", "login": "local"}) + "\n"
        if "setup-owner" in j:
            return 0, json.dumps(OWNER) + "\n"
        if "pair-code" in j:
            return 0, json.dumps(PAIR) + "\n"
        return 0, ""

    def index(self, *needles, start=0):
        for i, c in enumerate(self.calls[start:], start):
            if all(n in " ".join(c) for n in needles):
                return i
        return -1


class World:
    def __init__(self, tmp_path, names=("k7m2qx-203-0-113-7.sslip.io",), cloud=None, signin=None, key_status=(200,),
                 models=None, prefix="k7m2qx"):
        self.tmp = tmp_path
        tmp_path.mkdir(parents=True, exist_ok=True)
        # setup.sh keeps the install's name prefix here before it hands over (a Linux run has no answers yet)
        prefix_file = tmp_path / "etc" / "name-prefix"
        if prefix is not None:
            prefix_file.parent.mkdir(parents=True, exist_ok=True)
            prefix_file.write_text(prefix + "\n")
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.fake = Fake()
        self.t = [1_000_000]
        self.on_sleep = []
        self.connected = set(names)
        self.cloud = tmp_path / "answers.env"
        if cloud is not None:
            self.cloud.write_text(cloud)
        self.signed, self.signed_at = [], []
        self.key_checks, self.key_status = [], list(key_status)
        # the provider's models: id -> the status of a request to it (listed ones only); None: no answer
        self.models, self.model_calls = models, []
        self.chowned, self.links = [], []
        self.private = tmp_path / "state.private"
        self.setup = status.SetupDir(str(self.state))
        self.boot = sb.Boot(self.setup, CODE, self.fake, self.connect, self.sleep, lambda: self.t[0],
                            signin=signin or (lambda *a: self.signed.append(a[0]) or self.signed_at.append(len(self.fake.calls))),
                            chown=lambda p, u, g: self.chowned.append((p, u, g)) or self.links.extend([p] if os.path.islink(p) else []), uid=1234, gid=1235,
                            root=ROOT, data_root=str(tmp_path / "data"), cloud_answers=str(self.cloud),
                            prefix_file=str(prefix_file),
                            key_check=self.check_key, spawn=lambda fn: fn(), model_http=self.model_http,
                            backup_key_dir=str(tmp_path / "backup-ssh"))

    def model_http(self, method, url, headers, body):
        self.model_calls.append((method, url, headers, body))
        models = self.models if self.models is not None else {m: 200 for p in installer.MODEL_PREFERENCES.values()
                                                               for ids in p.values() for m in ids}
        if method == "GET":
            return (200, {"data": [{"id": m} for m in models]}) if isinstance(models, dict) else (models, None)
        return models.get(body["model"], 404), None

    def check_key(self, url, headers):
        self.key_checks.append((url, headers))
        return self.key_status.pop(0) if len(self.key_status) > 1 else self.key_status[0]

    def connect(self, host, port, server_hostname):
        if server_hostname not in self.connected:
            raise OSError("no certificate")

    def sleep(self, s):
        self.t[0] += s
        if self.on_sleep:
            self.on_sleep.pop(0)()


# The official setup page (https://jagajaga.me/suslik/setup) and the origin a server lets read its status.
OFFICIAL_PAGE = "https://jagajaga.me/suslik/setup"
OFFICIAL_ORIGIN = OFFICIAL_PAGE[:OFFICIAL_PAGE.index("/", len("https://"))]
ANSWERS = f"OWNER_NAME=Sam\nOWNER_TZ=Europe/Berlin\nAI_PROVIDER=anthropic-key\nANTHROPIC_API_KEY={ANTHROPIC}\n"
# A cloud-init's answers: the page's name prefix with them (contract §1).
CLOUD_ANSWERS = ANSWERS + "SUSLIK_NAME_PREFIX=k7m2qx\n"


def test_sslip_name_and_private_addresses():
    assert sb.sslip_name("203.0.113.7") == "203-0-113-7.sslip.io"
    assert sb.sslip_name("203.0.113.7", "k7m2qx") == "k7m2qx-203-0-113-7.sslip.io"
    for src in ("10.0.0.5", "192.168.1.2", "172.16.0.9", "100.64.1.1", "127.0.0.1", "169.254.3.3"):
        with pytest.raises(sb.BootError, match="public IPv4"):
            sb.public_ipv4(lambda argv, input=None, s=src: (0, f"1.1.1.1 via x dev eth0 src {s} uid 0\n"))
    assert sb.public_ipv4(Fake()) == "203.0.113.7"


def test_merge_answers_fills_what_the_server_knows():
    m = sb.merge_answers({"AI_PROVIDER": "anthropic-key", "SETUP_CODE": "X", "SUSLIK_FETCH_TOKEN": "t",
                          "MODULES": "core"}, "a.sslip.io", "https://page.example")
    assert m["MODULES"] == "suslik,proactive" and m["WAIT_SECONDS"] == "0" and m["START"] == "yes"
    assert m["DATA_ROOT"] == sb.DATA_ROOT and m["SUSLIK_PUBLIC_NAME"] == "a.sslip.io"
    assert m["SETUP_PAGE_ORIGIN"] == "https://page.example"
    assert "SETUP_CODE" not in m and "SUSLIK_FETCH_TOKEN" not in m
    assert sb.merge_answers({"AI_PROVIDER": "openai-key"}, "a", "https://p")["MODULES"] == "suslik"
    kept = sb.merge_answers({"SUSLIK_PUBLIC_NAME": "mine.example", "SETUP_PAGE_ORIGIN": "https://o"}, "a", "https://p")
    assert kept["SUSLIK_PUBLIC_NAME"] == "mine.example" and kept["SETUP_PAGE_ORIGIN"] == "https://o"


def test_redact_hides_secrets_codes_and_secret_lines():
    text = f"x {ANTHROPIC} y {CODE}\nOPENAI_API_KEY=sk-x123\nexport GITHUB_TOKEN=abc\nshort=1 hi\nNAME=fine"
    out = sb.redact(text, [ANTHROPIC, CODE, "short"])
    assert ANTHROPIC not in out and CODE not in out and "sk-x123" not in out and "=abc" not in out
    assert "[hidden]" in out and "NAME=fine" in out and "short=1 hi" in out   # under 8 chars: not a secret


def test_certificate_ready_uses_the_name_and_system_trust():
    seen = []
    assert sb.certificate_ready("a.sslip.io", lambda h, p, server_hostname: seen.append((h, p, server_hostname)))
    assert seen == [("127.0.0.1", 443, "a.sslip.io")]
    def refuse(h, p, server_hostname):
        raise OSError("x")
    assert sb.certificate_ready("a", refuse) is False


def test_the_public_python_is_only_what_compose_pins(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.certificate()
    pinned = [t for c in w.fake.calls if c[:3] == ["docker", "run", "-d"] for t in c if "@sha256:" in t]
    assert len(pinned) == 2
    compose = open(os.path.join(ROOT, "stack/compose.yml")).read()
    assert pinned and all(p in compose and "@sha256:" in p for p in pinned)


def test_certificate_serves_status_through_the_boot_edge(tmp_path):
    w = World(tmp_path, cloud=CLOUD_ANSWERS, prefix="abcd23")
    w.boot.certificate()
    cf = (w.private / "edge" / "Caddyfile").read_text()
    assert "k7m2qx-203-0-113-7.sslip.io, k7m2qx-203-0-113-7.nip.io" in cf and "respond 503" in cf
    assert "suslik-gateway" not in cf
    status_run = next(c for c in w.fake.calls if "suslik-setup-status" in c and "run" in c)
    for want in ("--read-only", "--network", "suslik-setup", "setup-status", "1234:1235"):
        assert want in status_run
    assert "SETUP_PAGE_ORIGIN=" + OFFICIAL_ORIGIN in status_run
    edge = next(c for c in w.fake.calls if "suslik-setup-edge" in c and "run" in c)
    assert "80:80" in edge and "443:443" in edge
    assert w.boot.server_name == "k7m2qx-203-0-113-7.sslip.io"


def test_external_tls_serves_status_on_loopback(tmp_path):
    w = World(tmp_path, cloud="SUSLIK_TLS=external\nSUSLIK_HTTP_PORT=8780\nSUSLIK_PUBLIC_NAME=suslik.tail1.ts.net\n"
                              "SETUP_PAGE_ORIGIN=https://page.example\n" + ANSWERS, names=())
    w.boot.run_from("certificate")
    assert not any("suslik-setup-edge" in c for c in w.fake.calls)
    run = next(c for c in w.fake.calls if "suslik-setup-status" in c and "run" in c)
    assert "127.0.0.1:8780:8790" in run and "SETUP_PAGE_ORIGIN=https://page.example" in run
    assert w.setup.status(0)["result"]["server_url"] == "https://suslik.tail1.ts.net"


def test_server_url_is_the_name_that_has_a_certificate(tmp_path):
    w = World(tmp_path, cloud=ANSWERS, names=("k7m2qx-203-0-113-7.nip.io",))
    w.boot.run_from("certificate")
    assert w.setup.status(0)["result"]["server_url"] == "https://k7m2qx-203-0-113-7.nip.io"


@pytest.mark.parametrize("cloud", [ANSWERS, CLOUD_ANSWERS, ANSWERS + "SUSLIK_PUBLIC_NAME=k7m2qx-203-0-113-7.sslip.io\n"])
def test_the_name_with_a_certificate_becomes_the_public_name_for_the_install(tmp_path, cloud):
    """The gateway's origin (pair page buttons, pair response, ./install module login suslik) is
    https://SUSLIK_PUBLIC_NAME: it must be the name that got the certificate, not its twin (R18)."""
    w = World(tmp_path, cloud=cloud, names=("k7m2qx-203-0-113-7.nip.io",))
    seen = []
    def peek(argv):
        if "--answers" in argv:
            seen.append(sb._read_env(argv[argv.index("--answers") + 1]))
        return None
    w.fake.rules.append((lambda a: True, peek))
    w.boot.run_from("certificate")
    assert seen and all(a["SUSLIK_PUBLIC_NAME"] == "k7m2qx-203-0-113-7.nip.io" for a in seen)
    # the prefix is in the name, not a setting of its own
    assert all("SUSLIK_NAME_PREFIX" not in a for a in seen)
    assert installer.public_settings(seen[-1])["SUSLIK_FALLBACK_NAME"] == "k7m2qx-203-0-113-7.sslip.io"
    assert w.setup.status(0)["result"]["server_url"] == "https://k7m2qx-203-0-113-7.nip.io"


def test_no_certificate_in_ten_minutes_fails_the_step(tmp_path):
    w = World(tmp_path, cloud=ANSWERS, names=())
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["failed"]["step"] == "certificate"
    assert w.t[0] - 1_000_000 >= 600


def test_a_cloud_server_whose_certificate_fails_switches_itself_off(tmp_path):
    """Without a certificate the page cannot read the status: a server the setup page made switches off,
    and the page reads that from the provider (the cloud-init does the same when setup.sh fails)."""
    w = World(tmp_path, cloud=CLOUD_ANSWERS, names=())
    w.boot.cloud_server = True
    w.boot.run_from("certificate")
    assert w.setup.status(0)["failed"]["step"] == "certificate"
    assert w.fake.calls[-1] == ["systemctl", "poweroff"]
    # it does not sit out the day a retry may take
    assert w.t[0] - 1_000_000 < 700
    assert w.setup.status(0)["steps"][4]["state"] == "pending"


def test_only_a_cloud_server_and_only_the_certificate_step_switch_off(tmp_path):
    # a machine of the owner's own waits for "run the command again" / Try again
    w = World(tmp_path / "own", cloud=CLOUD_ANSWERS, names=())
    assert w.boot.cloud_server is False
    w.on_sleep = [lambda: None] * 200 + [lambda: w.setup.request_retry()]
    w.boot.run_from("certificate")
    assert ["systemctl", "poweroff"] not in w.fake.calls
    # a cloud server whose install fails reports it on the page (its status server is up): no switch-off
    w = World(tmp_path / "cloud", cloud=CLOUD_ANSWERS)
    w.boot.cloud_server = True
    w.fake.rules.append((lambda argv: "--answers" in " ".join(argv), (2, "install: bad answer")))
    real_sleep = w.sleep
    def bounded(sec):
        real_sleep(sec)
        if w.t[0] - 1_000_000 > 3 * 60:
            raise RuntimeError("stop")
    w.boot.sleep = bounded
    with pytest.raises(RuntimeError, match="stop"):
        w.boot.run_from("certificate")
    assert w.setup.status(0)["failed"]["step"] == "install"
    assert ["systemctl", "poweroff"] not in w.fake.calls


def test_the_boot_driver_reads_the_cloud_flag_from_its_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SUSLIK_CLOUD_SERVER", "1")
    assert World(tmp_path / "a", cloud=CLOUD_ANSWERS).boot.cloud_server is True
    monkeypatch.setenv("SUSLIK_CLOUD_SERVER", "")
    assert World(tmp_path / "b", cloud=CLOUD_ANSWERS).boot.cloud_server is False
    monkeypatch.setenv("SUSLIK_CLOUD_SERVER", "yes")
    assert World(tmp_path / "c", cloud=CLOUD_ANSWERS).boot.cloud_server is False


def test_linux_path_waits_for_answers(tmp_path):
    w = World(tmp_path)
    seen = []
    def page_answers():
        seen.append(w.setup.action())
        w.setup.save_answers(ANSWERS)
    w.on_sleep = [lambda: None, page_answers]
    w.boot.server_name = "203-0-113-7.sslip.io"
    w.boot.install()
    assert seen == [{"kind": "answers"}]
    assert w.setup.action() is None
    assert w.fake.index("./install") >= 0 or w.fake.index("install", "--answers") >= 0


def test_install_order_and_the_proxy_leaves_before_the_stack_takes_the_ports(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.server_name = "203-0-113-7.sslip.io"
    w.boot.public_name = "203-0-113-7.sslip.io"
    w.boot.install()
    c = w.fake.calls
    installs = [i for i, a in enumerate(c) if "--answers" in a]
    assert len(installs) == 2
    build = w.fake.index("stack", "build")
    rm_edge = w.fake.index("rm", "-f", "suslik-setup-edge", start=build)
    rm_status = w.fake.index("rm", "-f", "suslik-setup-status", start=build)
    assert installs[0] < build < rm_edge < installs[1] and build < rm_status < installs[1]


def test_prefetch_pulls_what_a_set_up_server_runs_and_builds_from_and_nothing_else():
    refs = sb.prefetch_refs()
    names = [r.split("@")[0] for r in refs]
    assert all("@sha256:" in r for r in refs) and len(refs) == len(set(refs))
    # the assistant's base image (about 1.2 GB), the graph database, the proxies and the status server
    assert any(n.startswith("ghcr.io/openclaw/openclaw:") for n in names)
    assert any(n.startswith(p) for n in names for p in ("memgraph/memgraph:",)) and any(n.startswith("caddy:") for n in names)
    assert any(n.startswith("zepai/knowledge-graph-mcp:") for n in names)   # graphiti-mcp is built from it
    assert any(n.startswith("node:") for n in names)                        # the Suslik server is built from it
    # what the images of the modules the apps switch on are built from (built at setup too: _build_app_images) ...
    assert any(n.startswith("rclone/") for n in names)
    assert any(n.startswith("python:") for n in names)              # telegram-backup is built from it ...
    assert not any(n.startswith("golang:") for n in names)          # ... and the toolchain only when it compiles its tools
    # ... and nothing of a module a set-up server does not run
    assert not any(n.startswith(p) for n in names for p in ("couchdb:", "authelia/", "denoland/"))
    run, other = set(), set()
    for svc in pins_mod.compose_services().values():
        ref = pins_mod.defaults(svc.get("image", ""))
        if "@sha256:" in ref and not svc["build"]:
            (run if not svc["profiles"] or set(svc["profiles"]) & set(sb.SETUP_PROFILES) else other).add(ref)
    assert run <= set(refs)
    # what only other modules run is left out (tailscale stays: the assistant's image copies its CLI; rclone: the
    # media proxy, which the apps' Telegram backup needs, is built from it)
    later = {r for s, svc in pins_mod.compose_services().items()
             if s in set(sb.app_build_targets()[1]) and svc["build"] and "$" not in svc["build"]["context"]
             for r, _ in pins_mod.dockerfile_images(sb.ROOT, os.path.join(svc["build"]["context"], svc["build"]["dockerfile"]))}
    assert not {r for r in other - run - later if not r.startswith("tailscale/")} & set(refs)


def test_prefetch_starts_once_after_the_boot_containers_and_finishes_before_the_build(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.run_from("certificate")
    pulls = [i for i, c in enumerate(w.fake.calls) if c[:2] == ["docker", "pull"]]
    assert len(pulls) == len(sb.prefetch_refs())
    edge = w.fake.index("run", "suslik-setup-edge")
    assert edge < min(pulls) and max(pulls) < w.fake.index("stack", "build")
    w.boot.certificate()                       # a retried certificate step does not pull again
    assert len([c for c in w.fake.calls if c[:2] == ["docker", "pull"]]) == len(pulls)
    log = (w.private / "logs" / "prefetch.log").read_text()
    assert "docker pull -q ghcr.io/openclaw/openclaw:" in log and "exit 0 after" in log
    install = (w.private / "logs" / "install.log").read_text()     # each command says how long it took
    assert install.count("exit 0 after ") == len([l for l in install.splitlines() if l.startswith("$ ")]) >= 4


def test_an_unreadable_compose_file_only_means_nothing_is_pulled_ahead(tmp_path, monkeypatch):
    w = World(tmp_path, cloud=ANSWERS)
    def broken(root):
        raise OSError("no such file")
    monkeypatch.setattr(sb, "prefetch_refs", broken)
    w.boot.run_from("certificate")
    assert w.setup.status(0)["done"] is True
    assert not any(c[:2] == ["docker", "pull"] for c in w.fake.calls)
    assert "nothing pulled ahead: OSError" in (w.private / "logs" / "prefetch.log").read_text()


def test_a_failing_or_hanging_prefetch_never_stops_setup(tmp_path):
    later = []
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.spawn = later.append                # never run: the pulls hang
    w.fake.rules.append((lambda a: a[:2] == ["docker", "pull"], (1, "toomanyrequests")))
    w.boot.run_from("certificate")
    assert w.setup.status(0)["done"] is True   # the install waited its bounded time, then built
    assert w.fake.index("stack", "build") >= 0
    assert w.t[0] - 1_000_000 >= sb.PREFETCH_WAIT
    for pull in later:                         # and the pulls, failing, are only logged
        pull()
    assert "exit 1 after" in (w.private / "logs" / "prefetch.log").read_text()


def test_compose_env_is_rendered_before_the_images_are_fetched(tmp_path):
    """The START=no install stops before apply(), so nothing has written .env yet; compose interpolates
    the whole file for build/pull too and refuses on ${NEO4J_PASSWORD:?}. stack-init.py must run first."""
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.server_name = w.boot.public_name = "203-0-113-7.sslip.io"
    w.boot.install()
    installs = [i for i, a in enumerate(w.fake.calls) if "--answers" in a]
    init = w.fake.index("scripts/stack-init.py")
    assert init >= 0 and installs[0] < init < w.fake.index("stack", "build") < installs[1]
    assert "--secrets" not in w.fake.calls[init]


def test_install_writes_answers_with_start_no_then_yes_mode_600(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.server_name = w.boot.public_name = "203-0-113-7.sslip.io"
    seen = []
    def peek(argv):
        if "--answers" in argv:
            p = argv[argv.index("--answers") + 1]
            seen.append((open(p).read(), stat.S_IMODE(os.stat(p).st_mode)))
        return None
    w.fake.rules.append((lambda a: True, peek))
    w.boot.install()
    assert [("START=no" in t, "START=yes" in t) for t, _ in seen] == [(True, False), (False, True)]
    assert all(mode == 0o600 for _, mode in seen)
    assert "SETUP_CODE" not in seen[0][0] and CODE not in seen[0][0]
    assert not any(CODE in " ".join(a) for a in w.fake.calls)


def test_answers_files_are_deleted_even_on_failure(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.server_name = w.boot.public_name = "x.sslip.io"
    w.fake.rules.append((lambda a: "build" in a, (1, "boom")))
    with pytest.raises(sb.BootError):
        w.boot.install()
    assert not (w.private / "answers.env").exists() and not w.cloud.exists()


def test_failure_log_tail_never_carries_a_secret(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.server_name = w.boot.public_name = "x.sslip.io"
    noisy = f"pulling\nusing key {ANTHROPIC}\ncode {CODE}\nOPENAI_API_KEY=placeholder-openai-value\nERROR no space left"
    w.fake.rules.append((lambda a: "build" in a, (1, noisy)))
    w.boot.run_from("install")
    f = w.setup.status(0)["failed"]
    assert f["step"] == "install" and "no space left" in f["log_tail"]
    for secret in (ANTHROPIC, CODE, "placeholder-openai-value"):
        assert secret not in f["log_tail"] and secret not in f["message"]
    assert "[hidden]" in f["log_tail"]
    assert ANTHROPIC not in (w.private / "logs" / "install.log").read_text()


def test_result_has_the_contract_fields(tmp_path, monkeypatch):
    monkeypatch.setattr(sb.installer, "machine_facts", lambda: {"ram_mb": 8000})
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.run_from("certificate")
    r = w.setup.status(0)["result"]
    assert set(r) == {"server_url", "pair_code", "pair_expires", "owner", "graph", "features_off", "backup"}
    assert set(r["owner"]) == {"username", "password", "totp_uri"}
    assert r["graph"] in ("on", "off-no-openai-key")
    assert r["server_url"] == "https://k7m2qx-203-0-113-7.sslip.io"
    assert w.setup.status(0)["done"] is True


def test_result_graph_is_off_on_a_small_machine(tmp_path, monkeypatch):
    """Below the embedder's 4 GB the graph is off whatever keys there are; the page says why."""
    monkeypatch.setattr(sb.installer, "machine_facts", lambda: {"ram_mb": 3000})
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.run_from("certificate")
    assert w.setup.status(0)["result"]["graph"] == "off-small-machine"


def test_the_command_lines_carry_no_secret(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.run_from("certificate")
    flat = "\n".join(" ".join(c) for c in w.fake.calls)
    for secret in (ANTHROPIC, CODE, OWNER["password"]):
        assert secret not in flat
    assert not any(secret in (w.private / "logs" / n).read_text() for secret in (ANTHROPIC, CODE, OWNER["password"])
                   for n in os.listdir(w.private / "logs"))


def test_a_failed_step_is_retried_from_that_step(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    boom = {"n": 0}
    def db(argv):
        if " ps -a" in " ".join(argv) and boom["n"] == 0:
            boom["n"] += 1
            return 0, json.dumps([{"Service": "memgraph", "State": "exited", "Health": ""}])
    w.fake.rules.append((lambda a: True, db))
    w.on_sleep = []
    original = w.sleep
    def sleep(s):
        original(s)
        if w.setup.has_failed_step() and not os.path.exists(w.state / "retry"):
            w.setup.request_retry()
    w.boot.sleep = sleep
    w.boot.run_from("certificate")
    assert boom["n"] == 1
    assert len([a for a in w.fake.calls if "--answers" in a]) == 2      # one install, not two
    assert w.setup.status(0)["done"] is True


def test_a_finished_setup_is_not_run_again(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "consumed").write_text("")
    codefile = tmp_path / "code"
    codefile.write_text(CODE)
    fake = Fake()
    rc = sb.main(["--state", str(state), "--code-file", str(codefile)], run=fake)
    assert rc == 0 and fake.calls == [] and not codefile.exists()


def test_main_writes_the_code_hash_and_deletes_the_code_file(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    codefile = tmp_path / "code"
    codefile.write_text(CODE + "\n")
    fake = Fake()
    cloud = tmp_path / "a.env"
    cloud.write_text(ANSWERS)
    sb.main(["--state", str(state), "--code-file", str(codefile)], run=fake, connect=lambda *a, **k: None,
            sleep=lambda s: None, cloud_answers=str(cloud), data_root=str(tmp_path / "d"), key_check=lambda url, headers: 200,
            prefix_file=str(tmp_path / "name-prefix"), model_http=lambda *a: (0, None))   # offline: no answer
    import hashlib
    assert (state / "code.sha256").read_text().strip() == hashlib.sha256(CODE.encode()).hexdigest()
    assert not codefile.exists()


def test_setup_run_again_on_a_running_stack_frees_ports_80_and_443_first(tmp_path):
    # a fresh install whose assistant step failed, then the command run again: the boot proxy could not bind
    # the ports the stack's public-edge held (exit 125) and setup failed at once
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.run_from("certificate")
    stop = w.fake.index("stop", "public-edge")
    assert 0 <= stop < w.fake.index("docker", "run", sb.BOOT_EDGE)
    assert w.setup.status(0)["done"] is True

    (tmp_path / "v").mkdir()
    v = World(tmp_path / "v", cloud=ANSWERS)
    v.fake.ps = []                                       # a fresh machine: no stack yet, nothing to stop
    v.boot.certificate()
    assert v.fake.index("stop", "public-edge") == -1 and v.fake.index("docker", "run", sb.BOOT_EDGE) >= 0


# -- the Claude subscription sign-in: redeemed the moment its code arrives, stored at the assistant step ------------------

SUB_ANSWERS = ANSWERS.replace("anthropic-key", "claude-subscription").replace(f"ANTHROPIC_API_KEY={ANTHROPIC}\n", "")
CLAUDE_TOKEN = "sk-ant-oat01-" + "T" * 90
EARLY_STATE, EARLY_VERIFIER = "S" * 32, "V" * 64
EARLY = f"page-auth-code#{EARLY_STATE}#{EARLY_VERIFIER}"


def claude_world(tmp_path, answer=(200, {"access_token": CLAUDE_TOKEN}), cloud=SUB_ANSWERS):
    """A World whose token endpoint is faked: each exchange is (its json, how many commands ran before it)."""
    w = World(tmp_path, cloud=cloud)
    w.exchanges = []
    answers = list(answer) if isinstance(answer, list) else [answer]

    def post(url, *, json=None, form=None):
        assert url == sb.signin_mod.CLAUDE["token"]
        w.exchanges.append((json, len(w.fake.calls)))
        return answers.pop(0) if len(answers) > 1 else answers[0]
    w.boot.post = w.boot.claude.post = post
    return w


def _stored(w):
    i = w.fake.index("paste-token")
    return i, w.fake.calls[i]


def _logs(w):
    return "".join(p.read_text() for p in (w.private / "logs").iterdir())


def test_the_pages_early_code_is_redeemed_at_once_and_stored_at_the_assistant_step(tmp_path):
    w = claude_world(tmp_path)
    w.setup.save_early_signin(EARLY)                  # the page sent it as soon as the server answered
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is True and st["failed"] is None and st["signin_early"] == "ok"
    sent, ran = w.exchanges[0]
    assert len(w.exchanges) == 1
    assert sent["code"] == "page-auth-code" and sent["state"] == EARLY_STATE and sent["code_verifier"] == EARLY_VERIFIER
    assert ran <= w.fake.index("--answers"), "redeemed during the certificate step, long before the assistant"
    i, argv = _stored(w)
    assert "openclaw-gateway" in argv and i > w.fake.index("--answers") and CLAUDE_TOKEN not in " ".join(argv)
    assert CLAUDE_TOKEN in w.boot.secrets and CLAUDE_TOKEN not in _logs(w)
    assert not any(CLAUDE_TOKEN in p.read_text(errors="replace") for p in w.state.iterdir() if p.is_file())
    assert st["action"] is None
    # once signed in, a second early code is refused (status.py answers 409)
    with pytest.raises(FileExistsError):
        w.setup.save_early_signin(EARLY)


def test_an_early_code_claude_refuses_falls_back_to_the_sign_in_action_shown_right_after_the_certificate(tmp_path):
    w = claude_world(tmp_path, answer=[(400, {"error": "invalid_grant"}), (200, {"access_token": CLAUDE_TOKEN})])
    w.setup.save_early_signin(EARLY)                  # stale: Claude refuses it
    shown = []

    def paste(argv):
        a = w.setup.action()
        if a and a.get("kind") == "sign-in" and not shown:
            shown.append((a, len(w.fake.calls)))
            state = urllib.parse.parse_qs(urllib.parse.urlsplit(a["url"]).query)["state"][0]
            w.setup.save_signin_code(f"the-pasted-code#{state}")
        return None
    w.fake.rules.append((lambda argv: True, paste))
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["signin_early"] == "failed" and st["done"] is True and st["failed"] is None
    action, at = shown[0]
    assert action["provider"] == "claude-subscription" and action["needs_code"] is True
    assert at - 1 <= w.fake.index("--answers"), "the action shows from the certificate on, not after the install"
    assert [e[0]["code"] for e in w.exchanges] == ["page-auth-code", "the-pasted-code"]
    assert w.exchanges[1][1] < w.fake.index("openclaw-gateway"), "redeemed during the install"
    assert _stored(w)[0] > 0 and st["action"] is None


def test_without_an_early_code_the_page_path_shows_the_action_as_soon_as_the_answers_are_in(tmp_path):
    w = claude_world(tmp_path, cloud=None)
    w.boot.claude.tick()
    assert w.setup.action() is None, "the provider is not known before the answers"
    w.boot.given = sb.installer.parse_env(SUB_ANSWERS)
    w.boot._want_signin(w.boot.given)
    a = w.setup.action()
    assert a["kind"] == "sign-in" and a["expires"] == w.t[0] + sb.signin_mod.CLAUDE_WAIT_S
    # the keys action takes its place for a moment, and the sign-in comes back after it
    w.boot.claude.pause()
    w.setup.set_action({"kind": "keys"})
    w.boot.claude.tick()
    assert w.setup.action() == {"kind": "keys"}
    w.boot.claude.want()
    assert w.setup.action()["url"] == a["url"]
    # an early code that arrives now still wins, and takes the action down
    w.setup.save_early_signin(EARLY)
    w.boot.claude.tick()
    assert w.setup.action() is None and w.boot.claude.token == CLAUDE_TOKEN
    assert w.setup.status(0)["signin_early"] == "ok"


def test_a_refused_pasted_code_gives_a_new_link_and_says_why(tmp_path):
    w = claude_world(tmp_path, answer=(400, {}))
    w.boot.claude.want()
    first = w.setup.action()
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(first["url"]).query)["state"][0]
    w.setup.save_signin_code(f"wrong#{state}")
    w.boot.claude.tick()
    again = w.setup.action()
    assert again["url"] != first["url"] and again["error"].startswith("Claude refused the code")
    w.setup.save_signin_code("from-another#sign-in")          # another sign-in's code: the same link stays
    w.boot.claude.tick()
    assert w.setup.action()["url"] == again["url"] and "another sign-in" in w.setup.action()["error"]


@pytest.mark.parametrize("early", [True, False])
def test_blocked_claude_signin_can_change_provider_on_the_same_server(tmp_path, early):
    w = claude_world(tmp_path, answer=(403, {"error": CLAUDE_TOKEN}))
    w.boot.cloud_server = True
    if early:
        w.setup.save_early_signin(EARLY)
        w.boot.signin_tick()  # watch thread, even before the certificate
    failures = []

    def sleep(s):
        w.sleep(s)
        st = w.setup.status(0)
        if st["failed"] and not failures:
            failures.append(st)
            assert w.t[0] - 1_000_000 < 60
            w.setup.request_retry()
        elif st["action"] == {"kind": "answers"}:
            w.setup.save_answers(ANSWERS)
        elif not early and w.boot.step == "assistant" and not w.exchanges:
            state = urllib.parse.parse_qs(urllib.parse.urlsplit(st["action"]["url"]).query)["state"][0]
            w.setup.save_signin_code(f"secret-pasted-code#{state}")

    w.boot.sleep = sleep
    w.boot.run_from("certificate")
    failed, = failures
    assert failed["action"] is None
    assert failed["failed"]["step"] == ("install" if early else "assistant")
    assert failed["failed"]["retry"] == "answers"
    assert "HTTP 403" in failed["failed"]["message"]
    assert failed["signin_early"] == ("failed" if early else None)
    assert w.setup.status(0)["done"] and w.boot.given["AI_PROVIDER"] == "anthropic-key"
    assert len(w.exchanges) == 1 and w.fake.index("poweroff") == -1
    for secret in (CLAUDE_TOKEN, EARLY_VERIFIER, "page-auth-code", "secret-pasted-code"):
        assert secret not in _logs(w) + str(failed)


@pytest.mark.parametrize("http,why", [(0, "could not reach"), (429, "temporarily unavailable"),
                                      (503, "temporarily unavailable")])
def test_temporary_exchange_failure_explains_why_and_allows_a_fresh_code(tmp_path, http, why):
    w = claude_world(tmp_path, answer=[(http, {"error": CLAUDE_TOKEN}), (200, {"access_token": CLAUDE_TOKEN})])
    w.setup.save_early_signin(EARLY)
    w.boot.claude.want()
    a = w.setup.action()
    assert why in a["error"] and CLAUDE_TOKEN not in str(a) + _logs(w)
    state = urllib.parse.parse_qs(urllib.parse.urlsplit(a["url"]).query)["state"][0]
    w.setup.save_signin_code(f"another-code#{state}")
    assert w.boot.claude.wait(w.sleep) == CLAUDE_TOKEN
    assert w.setup.action() is None


def test_no_sign_in_at_all_fails_the_assistant_step_after_30_minutes(tmp_path):
    w = claude_world(tmp_path)
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["failed"]["step"] == "assistant" and "No sign-in arrived within 30 minutes" in st["failed"]["message"]
    assert st["action"]["kind"] == "sign-in"
    assert w.fake.index("paste-token") == -1


def test_the_watch_thread_redeems_a_code_whatever_step_runs(tmp_path):
    import threading
    import time as _time
    w = claude_world(tmp_path)
    w.boot.watch_signin(sleep=lambda s: _time.sleep(0.01))
    try:
        w.setup.save_early_signin(EARLY)
        deadline = _time.time() + 5
        while w.boot.claude.token is None and _time.time() < deadline:
            _time.sleep(0.01)
        assert w.boot.claude.token == CLAUDE_TOKEN
    finally:
        w.boot.watching = False


# -- the Linux command reports its address to the page (ntfy.sh) ----------------------------------------------------------

def test_relay_test_vectors():
    assert sb.relay_topic(CODE) == hashlib.sha256(("suslik-relay-topic\n" + CODE).encode()).hexdigest()[:32]
    addr = "https://k7m2qx-203-0-113-7.sslip.io"
    assert sb.relay_mac(CODE, addr) == hmac.new(CODE.encode(), ("suslik-relay\n" + addr).encode(), hashlib.sha256).hexdigest()
    assert json.loads(sb.relay_body(CODE, addr)) == {"v": 1, "address": addr, "mac": sb.relay_mac(CODE, addr)}
    assert sb.relay_body(CODE, addr).startswith('{"v":1,"address":"https://')
    # the vectors the page is tested against (setup/src)
    assert sb.relay_topic("A" * 52) == "f961b74dc39258180de7585cd430429c"
    assert sb.relay_mac("A" * 52, "https://k7m2qx-203-0-113-7.sslip.io") == "c380cf75a7912b0b3037871e35b57ad355d4d7765830b9cebdeea8c1f33cfdcf"
    assert sb.relay_topic(CODE) == "0b1ed582b1f52ab10f00700a7047ded6"
    assert sb.relay_mac(CODE, "https://home.example.com") == "4c9ac2f6be43553af10874b96cb1d106ef5892779190567e5be86fe3a6429d9a"


def report_world(tmp_path, probe=(200,), posted=(200,)):
    w = World(tmp_path, cloud=ANSWERS)
    w.probes, w.posts = [], []
    probes, posts = list(probe), list(posted)
    w.boot.report_address = "https://k7m2qx-203-0-113-7.sslip.io"
    w.boot.status_probe = lambda name, code, port: w.probes.append((name, code, port, len(w.fake.calls))) or (
        probes.pop(0) if len(probes) > 1 else probes[0])
    w.boot.relay_post = lambda url, body: w.posts.append((url, body)) or (posts.pop(0) if len(posts) > 1 else posts[0])
    return w


def test_the_address_is_sent_once_the_status_endpoint_answers_on_its_name(tmp_path):
    w = report_world(tmp_path, probe=(0, 0, 200))
    w.boot.run_from("certificate")
    assert [p[:3] for p in w.probes] == [("k7m2qx-203-0-113-7.sslip.io", CODE, None)] * 3
    assert w.probes[-1][3] <= w.fake.index("--answers"), "right after the certificate"
    assert w.posts == [(f"https://ntfy.sh/{sb.relay_topic(CODE)}",
                        sb.relay_body(CODE, "https://k7m2qx-203-0-113-7.sslip.io"))]
    assert CODE not in _logs(w)
    assert w.setup.status(0)["done"] is True


def test_a_relay_that_fails_is_tried_a_few_times_and_never_stops_setup(tmp_path):
    w = report_world(tmp_path, posted=(0,))
    w.boot.run_from("certificate")
    assert len(w.posts) == sb.RELAY_TRIES and w.setup.status(0)["done"] is True
    w = report_world(tmp_path / "down", probe=(0,))
    w.boot.run_from("certificate")
    assert len(w.probes) == sb.RELAY_PROBES and w.posts == [] and w.setup.status(0)["done"] is True
    w = report_world(tmp_path / "boom")
    w.boot.relay_post = lambda url, body: 1 / 0
    w.boot.run_from("certificate")
    assert w.setup.status(0)["done"] is True


def test_no_report_address_sends_nothing(tmp_path):
    w = report_world(tmp_path)
    w.boot.report_address = ""
    w.boot.run_from("certificate")
    assert w.probes == [] and w.posts == []


def test_a_public_name_from_setup_sh_names_the_server_behind_nat(tmp_path):
    w = World(tmp_path, names=("home.example.com",), cloud=ANSWERS)
    w.boot.given_public_name = "home.example.com"
    w.fake.rules.append((lambda a: a[:2] == ["ip", "-4"], (0, "1.1.1.1 via 10.0.0.1 dev eth0 src 10.0.2.15 uid 0\n")))
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is True and st["result"]["server_url"] == "https://home.example.com"


def test_main_passes_the_public_name_and_the_report_address_and_refuses_bad_ones(tmp_path, monkeypatch):
    seen = {}

    class FakeBoot:
        def __init__(self, setup, code, *a, public_name="", report_address="", **kw):
            seen.update(public_name=public_name, report_address=report_address)
            self.watching = False

        def watch_signin(self):
            seen["watched"] = True

        def run_from(self, step):
            pass
    monkeypatch.setattr(sb, "Boot", FakeBoot)
    for args, rc in [(["--public-name", "home.example.com", "--report-address", "https://home.example.com"], 0),
                     (["--public-name", "not a name"], 2), (["--report-address", "http://x.example.com"], 2)]:
        state = tmp_path / str(len(seen)) / "state"
        state.parent.mkdir(parents=True, exist_ok=True)
        code = tmp_path / "code"
        code.write_text(CODE)
        assert sb.main(["--state", str(state), "--code-file", str(code), *args]) == rc
    assert seen["public_name"] == "home.example.com" and seen["report_address"] == "https://home.example.com"
    assert seen["watched"] is True


def test_chatgpt_signin_failure_is_a_failed_retryable_assistant_step(tmp_path):
    import importlib
    sig = _load("sig_t", "scripts/subscription_signin.py")
    w = World(tmp_path, cloud=ANSWERS.replace("anthropic-key", "chatgpt-subscription"), signin=sig.run_signin)
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["failed"]["step"] == "assistant" and "ChatGPT sign-in is not available" in st["failed"]["message"]


def _retry_when_failed(w):
    retries = []
    original = w.sleep
    def sleep(s):
        original(s)
        if w.setup.has_failed_step() and not (w.state / "retry").exists() and w.setup.action() is None \
                and len(retries) < 3:
            retries.append(1)
            w.setup.request_retry()
    w.boot.sleep = sleep


def test_answers_the_installer_rejects_are_asked_again_on_retry(tmp_path):
    """A bad answer must not be a dead end: the retry discards the cached answers and asks the page (R17)."""
    w = World(tmp_path)
    w.fake.rules.append((lambda a: "--answers" in a and "OWNER_NAME=\n" in open(a[-1]).read(),
                         (1, "cannot continue:\n  - OWNER_NAME is empty")))
    given = iter([ANSWERS.replace("OWNER_NAME=Sam", "OWNER_NAME="), ANSWERS])
    asked, retries = [], []
    original = w.sleep
    def sleep(s):
        original(s)
        if w.setup.action() == {"kind": "answers"} and not (w.state / "answers.env").exists():
            asked.append(1)
            w.setup.save_answers(next(given))
        elif w.setup.has_failed_step() and not (w.state / "retry").exists() and w.setup.action() is None \
                and len(retries) < 3:
            retries.append(1)
            w.setup.request_retry()
    w.boot.sleep = sleep
    w.boot.run_from("certificate")
    assert len(asked) == 2
    assert w.setup.status(0)["done"] is True


def test_asking_again_keeps_what_only_the_cloud_answers_carry(tmp_path):
    """The page can resend only its own keys: a rejected cloud/Mac answer set must keep SUSLIK_TLS,
    SUSLIK_HTTP_PORT and SETUP_PAGE_ORIGIN for the retried install (R20)."""
    cloud = ("SUSLIK_TLS=external\nSUSLIK_PUBLIC_NAME=suslik.tail1.ts.net\nSUSLIK_HTTP_PORT=8780\n"
             "SETUP_PAGE_ORIGIN=https://page.example\n" + ANSWERS.replace("OWNER_NAME=Sam", "OWNER_NAME="))
    w = World(tmp_path, cloud=cloud)
    seen = []
    def install(argv):
        if "--answers" not in argv:
            return None
        a = sb._read_env(argv[-1])
        seen.append(a)
        return (1, "cannot continue:\n  - OWNER_NAME is empty") if not a.get("OWNER_NAME") else None
    w.fake.rules.append((lambda a: True, install))
    asked, retries = [], []
    original = w.sleep
    def sleep(s):
        original(s)
        if w.setup.action() == {"kind": "answers"} and not (w.state / "answers.env").exists():
            asked.append(1)
            w.setup.save_answers(ANSWERS)
        elif w.setup.has_failed_step() and not (w.state / "retry").exists() and w.setup.action() is None \
                and len(retries) < 3:
            retries.append(1)
            w.setup.request_retry()
    w.boot.sleep = sleep
    w.boot.run_from("certificate")
    assert asked == [1] and len(seen) == 3
    for a in seen[1:]:
        assert a["OWNER_NAME"] == "Sam" and a["SUSLIK_TLS"] == "external" and a["SUSLIK_HTTP_PORT"] == "8780"
        assert a["SETUP_PAGE_ORIGIN"] == "https://page.example" and a["SUSLIK_PUBLIC_NAME"] == "suslik.tail1.ts.net"
    assert w.setup.status(0)["done"] is True


def test_a_provider_the_sign_in_refuses_is_asked_again_from_the_install(tmp_path):
    w = World(tmp_path, cloud=ANSWERS.replace("anthropic-key", "chatgpt-subscription"), signin=sb.run_signin)
    asked, retries = [], []
    original = w.sleep
    def sleep(s):
        original(s)
        if w.setup.action() == {"kind": "answers"} and not (w.state / "answers.env").exists():
            asked.append(1)
            w.setup.save_answers(ANSWERS)
        elif w.setup.has_failed_step() and not (w.state / "retry").exists() and w.setup.action() is None \
                and len(retries) < 3:
            retries.append(1)
            w.setup.request_retry()
    w.boot.sleep = sleep
    w.boot.run_from("certificate")
    assert asked == [1]
    assert len([a for a in w.fake.calls if "--answers" in a]) == 4      # installed again with the new answers
    assert w.setup.status(0)["done"] is True


def test_a_failure_not_caused_by_the_answers_keeps_them(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.server_name = w.boot.public_name = "k7m2qx-203-0-113-7.sslip.io"
    fails = {"n": 0}
    def once(argv):
        if "build" in argv and fails["n"] == 0:
            fails["n"] += 1
            return 1, "network down"
        return None
    w.fake.rules.append((lambda a: True, once))
    _retry_when_failed(w)
    w.boot.run_from("install")
    assert w.setup.action() is None and w.setup.status(0)["done"] is True


def test_every_state_file_is_handed_to_the_status_users_and_the_dir_is_private(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    assert stat.S_IMODE(os.stat(w.state).st_mode) == 0o700
    w.boot.run_from("certificate")
    owned = {p for p, u, g in w.chowned if (u, g) == (1234, 1235)}
    assert str(w.state) in owned
    for name in ("progress", "result.json", "code.sha256"):
        path = str(w.state / name)
        if os.path.exists(path):
            assert path in owned, name
    assert str(w.state / "progress") in owned and str(w.state / "result.json") in owned
    assert "1234:1235" in next(c for c in w.fake.calls if "suslik-setup-status" in c and "run" in c)


def test_a_failure_after_the_hand_over_is_still_served_and_retry_removes_the_boot_containers_again(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    starts = {"n": 0}
    def final_install_fails(argv):
        if "--answers" in argv and starts["n"] == 1:
            starts["n"] += 2     # second ./install call, once
            return 1, "no port"
        if "--answers" in argv:
            starts["n"] += 1
        return None
    def stack_down(argv):
        if " ps -a" in " ".join(argv) and w.setup.has_failed_step():
            return 0, "[]"
    w.fake.rules += [(lambda a: True, final_install_fails), (lambda a: True, stack_down)]
    seen = []
    original = w.sleep
    def sleep(s):
        original(s)
        if w.setup.has_failed_step() and not seen:
            seen.append(len(w.fake.calls))
            w.setup.request_retry()
    w.boot.sleep = sleep
    w.boot.run_from("certificate")
    calls = w.fake.calls
    fail_at = seen[0]
    # boot status and edge were started again after the hand-over, before the retry
    reruns = [i for i, c in enumerate(calls) if c[:3] == ["docker", "run", "-d"]]
    assert sum(1 for i in reruns if "suslik-setup-status" in calls[i]) == 2
    assert sum(1 for i in reruns if "suslik-setup-edge" in calls[i]) == 2
    # and removed again before the START=yes install that follows
    last_install = max(i for i, c in enumerate(calls) if "--answers" in c)
    last_rm = max(i for i, c in enumerate(calls) if c[:3] == ["docker", "rm", "-f"] and "suslik-setup-edge" in c)
    assert max(reruns) < last_rm < last_install
    assert w.setup.status(0)["done"] is True


def test_the_page_origin_comes_from_answers_then_setup_sh_then_the_default(tmp_path, monkeypatch):
    monkeypatch.delenv("SETUP_PAGE_ORIGIN", raising=False)
    assert sb.DEFAULT_PAGE_URL == OFFICIAL_PAGE
    assert sb.default_origin() == OFFICIAL_ORIGIN == sb.DEFAULT_PAGE_ORIGIN
    monkeypatch.setenv("SETUP_PAGE_ORIGIN", "https://env.example")
    assert sb.default_origin() == "https://env.example"
    w = World(tmp_path / "a", cloud=None) if False else None
    for cloud, want in (("SETUP_PAGE_ORIGIN=https://given.example\n" + ANSWERS, "https://given.example"), (ANSWERS, "https://env.example")):
        d = tmp_path / want.split("//")[1]
        d.mkdir()
        w = World(d, cloud=cloud)
        w.boot.certificate()
        run = next(c for c in w.fake.calls if "suslik-setup-status" in c and "run" in c)
        assert f"SETUP_PAGE_ORIGIN={want}" in run


def test_a_planted_symlink_is_neither_chowned_nor_written_through(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    w = World(tmp_path, cloud=ANSWERS)
    for name in ("progress", "fail.log", "result.json", "logs"):
        os.symlink(victim, w.state / name)
    w.boot.run_from("certificate")
    assert victim.read_text() == "untouched"
    assert w.links == []            # nothing was chowned while it was a link
    assert w.setup.status(0)["done"] is True


def test_the_merged_answers_and_logs_live_outside_the_shared_dir(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    seen = []
    def peek(argv):
        if "--answers" in argv:
            p = argv[argv.index("--answers") + 1]
            seen.append(p)
        return None
    w.fake.rules.append((lambda a: True, peek))
    w.boot.run_from("certificate")
    assert seen and all(p.startswith(str(w.private) + os.sep) for p in seen)
    assert stat.S_IMODE(os.stat(w.private).st_mode) == 0o700
    assert sorted(os.listdir(w.state)) == sorted(n for n in os.listdir(w.state) if n not in ("logs", "edge", "answers.env"))


def test_a_planted_symlink_for_the_private_dir_is_refused(tmp_path):
    (tmp_path / "elsewhere").mkdir()
    os.symlink(tmp_path / "elsewhere", tmp_path / "state.private")
    with pytest.raises(sb.BootError):
        World(tmp_path, cloud=ANSWERS)


def test_a_post_install_failure_with_the_stack_down_is_served_and_the_retry_brings_the_stack_back(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    state = {"up": False}
    def ps(argv):
        j = " ".join(argv)
        if j.endswith("up -d"):
            state["up"] = True
        if j.endswith(" ps -a --format json") and not state["up"] and w.boot.step == "database":
            return 0, "[]"
    w.fake.rules.append((lambda a: True, ps))
    original = w.sleep
    def sleep(s):
        original(s)
        if w.setup.has_failed_step() and not (w.state / "retry").exists():
            w.setup.request_retry()
    w.boot.sleep = sleep
    w.boot.run_from("certificate")
    calls = w.fake.calls
    runs = [i for i, c in enumerate(calls) if c[:3] == ["docker", "run", "-d"] and "suslik-setup-edge" in c]
    assert len(runs) == 2                                   # came back after the database failure
    rm = max(i for i, c in enumerate(calls) if c[:3] == ["docker", "rm", "-f"] and "suslik-setup-edge" in c)
    up = max(i for i, c in enumerate(calls) if c[-2:] == ["up", "-d"])
    assert runs[1] < rm < up
    assert len([c for c in calls if "--answers" in c]) == 2     # no second install
    assert w.setup.status(0)["done"] is True


def test_the_gateway_origin_is_the_public_name():
    """What R18 relies on: the gateway names exactly SUSLIK_PUBLIC_NAME (pair page, pair response), unless the
    host names an origin of its own (SUSLIK_PUBLIC_ORIGIN, which the setup never writes)."""
    with open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8") as f:
        assert "SUSLIK_PUBLIC_ORIGIN: ${SUSLIK_PUBLIC_ORIGIN:-https://${SUSLIK_PUBLIC_NAME:-localhost}}\n" in f.read()


RID = "86d9012a-8b43-4770-84da-06386f20f4c5"
WAITING = f'pairing required: run "openclaw devices approve {RID}" on the gateway host'


def _gateway_world(tmp_path, pending_name="suslik-gateway"):
    """The Suslik gateway waits for OpenClaw to approve its device until `openclaw devices approve` runs."""
    w = World(tmp_path, cloud=ANSWERS)
    state = {"approved": False}
    def health(argv):
        if " ".join(argv).endswith("wget -qO- http://127.0.0.1:8000/healthz"):
            return 0, json.dumps({"ok": True, "openclaw": "ready" if state["approved"] else WAITING}) + "\n"
    def devices(argv):
        if argv[-3:] == ["devices", "list", "--json"]:
            pending = [] if state["approved"] else [{"requestId": RID, "displayName": pending_name, "clientId": "cli"}]
            return 0, "OpenClaw 2026.10.2\n" + json.dumps({"pending": pending, "paired": []})
    def approve(argv):
        if argv[-3:] == ["devices", "approve", RID]:
            state["approved"] = True
            return 0, "Approved"
    w.fake.rules += [(lambda a: True, health), (lambda a: True, devices), (lambda a: True, approve)]
    return w, state


def test_the_suslik_gateway_is_approved_in_openclaw_before_the_setup_is_done(tmp_path, monkeypatch):
    """A fresh server: nobody is there to run `openclaw devices approve`, so without this every chat message
    waits in the outbox and the bot never answers (the Mac's end-to-end check, 2026-11-25)."""
    monkeypatch.setattr(sb.installer, "machine_facts", lambda: {"ram_mb": 8000})
    w, state = _gateway_world(tmp_path)
    w.boot.run_from("certificate")
    approve = w.fake.index("openclaw-gateway", "devices", "approve", RID)
    assert approve >= 0 and state["approved"]
    assert w.fake.calls[approve][-5:] == ["openclaw-gateway", "openclaw", "devices", "approve", RID]
    assert w.fake.index("devices", "list", "--json") < approve < w.fake.index("pair-code")
    assert w.setup.status(0)["done"] is True
    assert sum(1 for c in w.fake.calls if "approve" in c) == 1


def test_a_request_openclaw_does_not_list_for_the_suslik_gateway_is_never_approved(tmp_path):
    w, state = _gateway_world(tmp_path, pending_name="someone-else")
    w.boot.run_from("certificate")
    assert not any("approve" in c for c in w.fake.calls)
    st = w.setup.status(0)
    assert st["done"] is False and st["failed"]["step"] == "suslik"
    assert "connection to the assistant" in st["failed"]["message"]
# -- the AI key is tried before setup is done (the setup e2e's cloud-failure: an invalid key reached done) --

def test_an_anthropic_key_is_checked_once_the_assistant_is_up(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.run_from("certificate")
    assert w.setup.status(0)["done"] is True
    assert w.key_checks == [("https://api.anthropic.com/v1/models", {"x-api-key": ANTHROPIC, "anthropic-version": "2023-06-01"})]


def test_an_openai_key_is_checked_with_its_bearer(tmp_path):
    w = World(tmp_path, cloud=ANSWERS.replace("AI_PROVIDER=anthropic-key", "AI_PROVIDER=openai-key")
              .replace(f"ANTHROPIC_API_KEY={ANTHROPIC}", "OPENAI_API_KEY=sk-proj-SECRETSECRETSECRET"))
    w.boot.run_from("certificate")
    assert w.key_checks == [("https://api.openai.com/v1/models", {"Authorization": "Bearer sk-proj-SECRETSECRETSECRET"})]


def test_a_subscription_has_no_key_to_check(tmp_path):
    w = World(tmp_path, cloud=ANSWERS.replace("anthropic-key", "claude-subscription"))
    w.boot.run_from("certificate")
    assert w.key_checks == []


@pytest.mark.parametrize("refused", [401, 403])
def test_a_refused_key_fails_the_assistant_step_without_showing_it(tmp_path, refused):
    w = World(tmp_path, cloud=ANSWERS, key_status=(refused,))
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is False and st["failed"]["step"] == "assistant"
    assert st["failed"]["message"] == "Anthropic did not accept this API key. Copy it again, all of it, or make a new one, and enter it again."
    assert f"HTTP {refused}" in st["failed"]["log_tail"]
    assert st["failed"]["retry"] == "answers"                       # the page asks for another key
    assert f"checking the Anthropic API key: HTTP {refused}" in st["failed"]["log_tail"]
    assert ANTHROPIC not in json.dumps(st)
    assert len(w.key_checks) == 1                                   # refused is final: no retries
    assert w.fake.index("setup-owner") == -1                       # no owner, no pairing code


def test_a_provider_that_does_not_answer_is_tried_again_then_setup_goes_on(tmp_path):
    w = World(tmp_path, cloud=ANSWERS, key_status=(0, 503, 0, 0, 0, 0))
    w.boot.run_from("certificate")
    assert w.setup.status(0)["done"] is True
    assert len(w.key_checks) == sb.KEY_TRIES
    log = (w.private / "logs" / "assistant.log").read_text()
    assert "could not check the Anthropic API key (no answer); going on" in log and ANTHROPIC not in log
    # the done screens say the key is unchecked: setup going on is not the key being good
    assert w.setup.status(0)["result"]["key_unchecked"] == "Anthropic"


def test_a_key_that_answers_on_a_later_try_passes(tmp_path):
    w = World(tmp_path, cloud=ANSWERS, key_status=(0, 200))
    w.boot.run_from("certificate")
    assert w.setup.status(0)["done"] is True and len(w.key_checks) == 2
    assert "key_unchecked" not in w.setup.status(0)["result"]


def test_a_refused_key_is_asked_again_from_the_install(tmp_path):
    w = World(tmp_path, cloud=ANSWERS, key_status=(401, 200))
    asked, retries = [], []
    original = w.sleep
    def sleep(s):
        original(s)
        if w.setup.action() == {"kind": "answers"} and not (w.state / "answers.env").exists():
            asked.append(1)
            w.setup.save_answers(ANSWERS)
        elif w.setup.has_failed_step() and not (w.state / "retry").exists() and w.setup.action() is None \
                and len(retries) < 3:
            retries.append(1)
            w.setup.request_retry()
    w.boot.sleep = sleep
    w.boot.run_from("certificate")
    assert asked == [1] and len(w.key_checks) == 2
    assert w.setup.status(0)["done"] is True


# -- the models the key may use (bug: a pinned id OpenClaw upgraded to one the key's project may not use) --

def _installed_answers(w):
    seen = []
    def peek(argv):
        if "--answers" in argv:
            seen.append(installer.parse_env(open(argv[argv.index("--answers") + 1]).read()))
        return None
    w.fake.rules.append((lambda a: True, peek))
    return seen


OPENAI_ANSWERS = ANSWERS.replace("AI_PROVIDER=anthropic-key", "AI_PROVIDER=openai-key").replace(
    f"ANTHROPIC_API_KEY={ANTHROPIC}", "OPENAI_API_KEY=sk-proj-SECRETSECRETSECRET")


def test_the_installer_gets_the_models_the_openai_key_may_use_with_a_fallback(tmp_path):
    # the e2e's project: gpt-5.6-sol and -luna are listed but refused (403); gpt-5.5 and the minis answer
    w = World(tmp_path, cloud=OPENAI_ANSWERS,
              models={"gpt-5.6-sol": 403, "gpt-5.6-luna": 403, "gpt-5.5": 200, "gpt-5.4": 200, "gpt-5.4-mini": 200,
                      "gpt-4o-mini": 200})
    seen = _installed_answers(w)
    w.boot.run_from("certificate")
    assert w.setup.status(0)["done"] is True
    got = seen[0]
    assert got["BOT_MODEL"] == "openai/gpt-5.5" and got["BOT_FALLBACK_MODELS"] == "openai/gpt-5.4"
    assert got["BOT_UTILITY_MODEL"] == "openai/gpt-5.4-mini" and got["SUSLIK_NAMING_FALLBACK_MODEL"] == "gpt-5.4-mini"
    tried = [b["model"] for m, _, _, b in w.model_calls if m == "POST"]
    assert tried == ["gpt-5.6-sol", "gpt-5.5", "gpt-5.4", "gpt-5.4-mini"]      # unlisted ones are not called
    assert all(h == {"Authorization": "Bearer sk-proj-SECRETSECRETSECRET"} for _, _, h, _ in w.model_calls)
    log = (w.private / "logs" / "install.log").read_text()
    assert "OpenAI model gpt-5.6-sol: HTTP 403" in log and "SECRETSECRET" not in log


def test_an_anthropic_key_gets_its_models_and_the_naming_model(tmp_path):
    w = World(tmp_path, cloud=ANSWERS, models={"claude-sonnet-5": 404, "claude-sonnet-5-5": 200,
                                               "claude-opus-5": 200, "claude-haiku-5-5": 200})
    seen = _installed_answers(w)
    w.boot.run_from("certificate")
    got = seen[0]
    assert (got["BOT_MODEL"], got["BOT_FALLBACK_MODELS"], got["BOT_UTILITY_MODEL"], got["SUSLIK_NAMING_MODEL"]) == (
        "anthropic/claude-sonnet-5-5", "anthropic/claude-opus-5", "anthropic/claude-haiku-5-5", "claude-haiku-5-5")
    assert all(h == {"x-api-key": ANTHROPIC, "anthropic-version": "2023-06-01"} for _, _, h, _ in w.model_calls)


def test_a_key_that_may_use_no_model_fails_the_install_before_anything_is_built(tmp_path):
    w = World(tmp_path, cloud=OPENAI_ANSWERS, models={"gpt-5.6-sol": 403, "gpt-5.5": 403, "gpt-6-sol": 200})
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is False and st["failed"]["step"] == "install"
    # no build command (an argument "build"); pulling a pinned builder base image (caddy:…-builder) is no build
    assert w.fake.index("install", "--answers") == -1 and not [c for c in w.fake.calls if "build" in c]
    assert st["failed"]["message"].startswith("The OpenAI API key cannot use any model the assistant runs on (gpt-5.6-sol")
    assert "SECRETSECRET" not in json.dumps(st)
    assert w.fake.index("setup-owner") == -1
    assert "the OpenAI API key cannot use any model" in st["failed"]["log_tail"]


@pytest.mark.parametrize("refused", [401, 403])
def test_a_key_the_model_listing_refuses_fails_the_install_before_anything_is_built(tmp_path, refused):
    # a fresh install with a mistyped key: the listing said 401 before the install, yet setup built every image
    # for 15 minutes and only then failed the assistant step
    w = World(tmp_path, cloud=ANSWERS, models=refused)
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is False and st["failed"]["step"] == "install"
    assert st["failed"]["message"] == "Anthropic did not accept this API key. Copy it again, all of it, or make a new one, and enter it again."
    assert f"HTTP {refused}" in st["failed"]["log_tail"]
    assert st["failed"]["retry"] == "answers"
    assert ANTHROPIC not in json.dumps(st)
    # no build command (an argument "build"); pulling a pinned builder base image (caddy:…-builder) is no build
    assert w.fake.index("install", "--answers") == -1 and not [c for c in w.fake.calls if "build" in c] and w.key_checks == []


def test_an_owner_bot_model_or_a_provider_that_does_not_answer_keeps_the_installer_s_model(tmp_path):
    w = World(tmp_path, cloud=OPENAI_ANSWERS + "BOT_MODEL=openai/gpt-5.5\n")
    seen = _installed_answers(w)
    w.boot.run_from("certificate")
    assert w.model_calls == [] and seen[0]["BOT_MODEL"] == "openai/gpt-5.5" and "BOT_FALLBACK_MODELS" not in seen[0]

    (tmp_path / "v").mkdir()
    v = World(tmp_path / "v", cloud=OPENAI_ANSWERS, models=0)        # no answer: setup goes on, the defaults stay
    seen = _installed_answers(v)
    v.boot.run_from("certificate")
    assert v.setup.status(0)["done"] is True and "BOT_MODEL" not in seen[0]


def test_a_subscription_chooses_no_model(tmp_path):
    w = World(tmp_path, cloud=ANSWERS.replace("anthropic-key", "claude-subscription"))
    w.boot.run_from("certificate")
    assert w.model_calls == []


def test_a_key_that_may_use_no_model_is_asked_again_from_the_install(tmp_path):
    w = World(tmp_path, cloud=OPENAI_ANSWERS, models={"gpt-5.6-sol": 403})
    asked, retries = [], []
    original = w.sleep
    def sleep(s):
        original(s)
        if w.setup.action() == {"kind": "answers"} and not (w.state / "answers.env").exists():
            asked.append(1)
            w.models = {"gpt-5.5": 200}                 # another key, of a project that may use gpt-5.5
            w.setup.save_answers(OPENAI_ANSWERS)
        elif w.setup.has_failed_step() and not (w.state / "retry").exists() and w.setup.action() is None \
                and len(retries) < 3:
            retries.append(1)
            w.setup.request_retry()
    w.boot.sleep = sleep
    seen = _installed_answers(w)
    w.boot.run_from("certificate")
    assert asked == [1] and w.setup.status(0)["done"] is True
    assert seen[-1]["BOT_MODEL"] == "openai/gpt-5.5"


# ---- a full release pins its images by digest (images.lock): pulled, never built, unless a pull fails

LOCK_NAMES = [i["name"] for i in pins_mod.build_matrix(ROOT)]


def _release_root(tmp_path, lock=True):
    """A release checkout: this tree's scripts and compose file, VERSION, images.lock, and a fake
    installer run that writes the IMAGE_* answers into config/instance.env as the real one does."""
    root = tmp_path / "suslik"
    root.mkdir()
    for name in ("scripts", "stack", "install"):
        (root / name).symlink_to(os.path.join(ROOT, name))
    (root / "config").mkdir()
    (root / "VERSION").write_text("1.2.3\n")
    if lock:
        (root / "images.lock").write_text("".join(
            f"{n} ghcr.io/jagajaga/suslik/{n}@sha256:{format(i + 1, 'x').rjust(64, '0')}\n" for i, n in enumerate(LOCK_NAMES)))
    return root


def _release_world(tmp_path, lock=True, answers=ANSWERS):
    root = _release_root(tmp_path, lock)
    w = World(tmp_path, cloud=answers)
    w.boot.root, w.boot.stack = str(root), str(root / "scripts" / "stack")
    w.boot.server_name = w.boot.public_name = "203-0-113-7.sslip.io"
    w.boot.step = "install"
    w.answers_seen = []

    def installer_run(argv):
        if "--answers" in argv:
            text = open(argv[argv.index("--answers") + 1]).read()
            w.answers_seen.append(text)
            (root / "config" / "instance.env").write_text(
                "".join(l + "\n" for l in text.splitlines() if l.startswith("IMAGE_")))
        if argv[-2:] == ["config", "--services"]:
            return 0, "openclaw-gateway\ngraphiti-mcp\ngraph-tools\nmemgraph\nscheduler\nsuslik-gateway\nembedder\n"
        if argv[:3] == ["docker", "image", "inspect"]:
            return 1, "No such image"
        return None
    w.fake.rules.append((lambda a: True, installer_run))
    return w, root


def test_a_release_with_images_lock_pulls_its_images_by_digest_and_builds_nothing(tmp_path):
    w, root = _release_world(tmp_path)
    w.boot.install()
    assert "IMAGE_SOURCE=pull\n" in w.answers_seen[0] and "IMAGE_NAMESPACE=jagajaga/suslik\n" in w.answers_seen[0]
    assert "IMAGE_REGISTRY=ghcr.io\n" in w.answers_seen[0] and "IMAGE_TAG" not in w.answers_seen[0]
    pulls = [c[-1] for c in w.fake.calls if c[:2] == ["docker", "pull"]]
    assert pulls and all(p.startswith("ghcr.io/jagajaga/suslik/") and "@sha256:" in p for p in pulls)
    assert {p.split("@")[0].rsplit("/", 1)[1] for p in pulls} == {"openclaw", "graphiti-memgraph", "graph-tools", "scheduler",
                                                                  "suslik-gateway", "embedder"}
    assert ["docker", "tag", pulls[0], pulls[0].split("@")[0] + ":v1.2.3"] in w.fake.calls
    assert not [c for c in w.fake.calls if c[0].endswith("scripts/stack") and c[1:2] in (["build"], ["pull"])]   # no build, no pull by tag
    installs = [i for i, a in enumerate(w.fake.calls) if "--answers" in a]
    assert installs[0] < w.fake.calls.index(["docker", "pull", "-q", pulls[0]]) < installs[1]
    log = (w.private / "logs" / "install.log").read_text()
    assert "images: pulled ghcr.io/jagajaga/suslik/openclaw@sha256:" in log and "images: pulled every image after" in log
    assert "FALLBACK" not in log


def test_private_image_is_prefetched_and_installed_from_stable_by_digest(tmp_path):
    w, root = _release_world(tmp_path)
    lock = sb.read_lock(str(root))
    primary = lock.ref("openclaw")
    stable = "ghcr.io/jagajaga/suslik-stable@" + lock.images["openclaw"]
    w.fake.rules.insert(0, (lambda a: a == ["docker", "pull", "-q", primary], (1, "denied")))
    w.boot.prefetch()
    assert ["docker", "pull", "-q", stable] in w.fake.calls
    w.fake.calls.clear()
    w.boot.install()
    pulls = [c[-1] for c in w.fake.calls if c[:2] == ["docker", "pull"]]
    assert pulls[pulls.index(primary) + 1] == stable
    assert ["docker", "tag", stable, lock.local("openclaw")] in w.fake.calls
    assert not [c for c in w.fake.calls if c[1:2] == ["build"]]
    log = (w.private / "logs" / "install.log").read_text()
    assert "images: pulled " + stable in log and "FALLBACK" not in log


def _deny_image(w, name):
    digest = sb.read_lock(w.boot.root).images[name]
    w.fake.rules.insert(0, (lambda a: a[:2] == ["docker", "pull"] and a[-1].endswith("@" + digest),
                            (1, "Error response from daemon: unauthorized")))


def test_a_pull_that_fails_builds_that_image_and_the_install_log_says_so(tmp_path, capsys):
    w, root = _release_world(tmp_path)
    _deny_image(w, "graph-tools")
    w.boot.install()
    builds = [c for c in w.fake.calls if c[1:2] == ["build"]]
    assert builds == [[str(root / "scripts" / "stack"), "build", "graph-tools"]]
    log = (w.private / "logs" / "install.log").read_text()
    line = next(l for l in log.splitlines() if "FALLBACK TO BUILDING graph-tools" in l)
    assert "unauthorized" in line and "ghcr.io/jagajaga/suslik/graph-tools@sha256:" in line
    assert "images: built graph-tools, pulled the rest" in log
    assert "FALLBACK TO BUILDING graph-tools" in capsys.readouterr().out       # the journal too


def test_a_build_after_a_failed_pull_that_fails_too_fails_the_step_with_the_fallback_in_its_tail(tmp_path):
    w, root = _release_world(tmp_path)
    _deny_image(w, "openclaw")
    w.fake.rules.insert(0, (lambda a: a[1:2] == ["build"], (1, "no space left on device")))
    w.boot.run_from("install")
    failed = w.setup.status(0)
    assert failed["failed"]["step"] == "install" and "getting the images failed" in failed["failed"]["message"].lower()
    assert "FALLBACK TO BUILDING openclaw" in failed["failed"]["log_tail"]
    assert "retry" not in failed["failed"]                         # a plain retry may work: nothing to ask again


def test_without_images_lock_the_stack_is_built_as_before(tmp_path):
    w, root = _release_world(tmp_path, lock=False)
    w.boot.install()
    assert "IMAGE_SOURCE" not in w.answers_seen[0]
    assert w.fake.index("stack", "build") >= 0 and not [c for c in w.fake.calls if c[:2] == ["docker", "pull"]]


def _notice_at(w, pred):
    """The page's notice (status `notice`) at each call `pred` picks, in order."""
    seen = []
    def look(argv):
        if pred(argv):
            seen.append(w.setup.status(0)["notice"])
        return None
    w.fake.rules.insert(0, (lambda a: True, look))
    return seen


def test_a_release_that_pulls_its_images_says_nothing_about_building(tmp_path):
    w, root = _release_world(tmp_path)
    seen = _notice_at(w, lambda a: a[:2] == ["docker", "pull"] or "--answers" in a)
    w.boot.install()
    assert seen and set(seen) == {None}
    assert w.setup.status(0)["notice"] is None


def test_without_images_lock_the_page_is_told_before_the_build_that_it_takes_longer(tmp_path):
    w, root = _release_world(tmp_path, lock=False)
    seen = _notice_at(w, lambda a: a[0].endswith("scripts/stack") and "build" in a)
    w.boot.install()
    assert seen and set(seen) == {sb.NOTICE_NO_LOCK}
    assert "about 30 minutes" in sb.NOTICE_NO_LOCK
    # gone once the images are there: the stack starts
    assert w.setup.status(0)["notice"] is None
    assert "images: no images.lock for these settings: building every image on this server" in (w.private / "logs" / "install.log").read_text()


def test_a_pull_that_falls_back_to_building_tells_the_page_before_the_build(tmp_path):
    w, root = _release_world(tmp_path)
    _deny_image(w, "graph-tools")
    seen = _notice_at(w, lambda a: a[0].endswith("scripts/stack") and "build" in a)
    w.boot.install()
    assert seen == [sb.NOTICE_FALLBACK]
    assert w.setup.status(0)["notice"] is None


def test_the_answers_that_pull_by_tag_build_nothing_and_say_nothing(tmp_path):
    w, root = _release_world(tmp_path, lock=False, answers=ANSWERS + "IMAGE_SOURCE=pull\n")
    seen = _notice_at(w, lambda a: a[0].endswith("scripts/stack") and a[1:2] == ["pull"])
    w.boot.install()
    assert seen == [None]


def test_a_server_that_builds_also_builds_what_the_apps_switch_on(tmp_path):
    """The connector cannot build through the Docker proxy (scripts/connector.py Host.fetch_images): without
    images.lock, setup builds the images of every module Settings ▸ Connections switches on as well."""
    w, root = _release_world(tmp_path, lock=False)
    w.boot.install()
    profiles, services = sb.app_build_targets(str(root))
    assert {"meeting-sync", "telegram-backup", "whatsapp-importer", "graph-ui", "secrets-panel", "media-proxy"} <= set(services)
    assert {"meetings", "jobs", "auth", "media"} <= set(profiles)
    # one at a time, never all at once (run 45765310482: a 4 GB server out of memory and swap), telegram-backup too
    builds = [(i, c) for i, c in enumerate(w.fake.calls) if c[0].endswith("scripts/stack") and "build" in c and len(c) > 2
              and c[-1] in services]
    assert [c[-1] for _, c in builds] == services and "telegram-backup" in services
    for _, c in builds:
        assert c[c.index("build") + 1:] == [c[-1]]
        assert all(["--profile", p] == c[i:i + 2] for i, p in zip(range(1, 2 * len(profiles), 2), profiles))
    second_install = [i for i, a in enumerate(w.fake.calls) if "--answers" in a][1]
    assert w.fake.index("stack", "build") < builds[0][0] and builds[-1][0] < second_install
    log = (w.private / "logs" / "install.log").read_text()
    assert "not built here" not in log
    # this release has no prebuilt Telegram tools: the image compiles them, and the log says so
    assert "telegram-backup: no prebuilt Go tools here: compiling them (about 3 GB of memory)" in log


def _prebuilt(root, arches=("amd64", "arm64"), tools=sb.TELEGRAM_TOOLS):
    d = root / "telegram-backup" / "prebuilt"
    d.mkdir(parents=True)
    names = [f"{t}-linux-{a}" for a in arches for t in tools]
    for n in names:
        (d / n).write_bytes(n.encode())
    (d / "SHA256SUMS").write_text("".join(f"{'0' * 64}  {n}\n" for n in names))


def _release_with_tools(tmp_path, **kw):
    """A release checkout whose telegram-backup holds the prebuilt tools setup.sh fetched."""
    w, root = _release_world(tmp_path, lock=False)
    (root / "telegram-backup").mkdir()
    for f in os.listdir(os.path.join(ROOT, "telegram-backup")):
        (root / "telegram-backup" / f).symlink_to(os.path.join(ROOT, "telegram-backup", f))
    _prebuilt(root, **kw)
    return w, root


def test_with_the_prebuilt_telegram_tools_the_log_says_the_image_installs_them(tmp_path, monkeypatch):
    monkeypatch.setattr(sb.platform, "machine", lambda: "x86_64")
    w, root = _release_with_tools(tmp_path)
    w.boot.install()
    log = (w.private / "logs" / "install.log").read_text()
    assert "telegram-backup: the release's prebuilt Go tools for linux/amd64" in log and "compiling them" not in log
    build = next(l for l in log.splitlines() if l.startswith("$ ") and l.endswith(" build telegram-backup"))
    assert log.index("prebuilt Go tools") < log.index(build)                  # said just before it is built


@pytest.mark.parametrize("machine,kw,arch", [
    ("aarch64", {}, "arm64"),
    ("x86_64", {"arches": ("arm64",)}, ""),                            # none for this machine
    ("x86_64", {"tools": ("getmedia", "getcontacts")}, ""),            # one is missing
    ("riscv64", {}, ""),
])
def test_the_prebuilt_tools_count_only_when_all_are_here_for_this_machine(tmp_path, machine, kw, arch):
    root = tmp_path / "r"
    root.mkdir()
    _prebuilt(root, **kw)
    assert sb.telegram_tools_arch(str(root), machine) == arch
    (root / "telegram-backup" / "prebuilt" / "SHA256SUMS").write_text("")
    assert sb.telegram_tools_arch(str(root), machine) == ""            # no sums, no prebuilt path


def test_a_failed_build_of_the_apps_modules_does_not_fail_setup(tmp_path):
    w, root = _release_world(tmp_path, lock=False)
    w.fake.rules.insert(0, (lambda a: "build" in a and a[-1] == "meeting-sync", (1, "no space left on device")))
    w.boot.install()                                 # no BootError: the install step goes on
    assert len([a for a in w.fake.calls if "--answers" in a]) == 2
    assert any(a[-1] == "whatsapp-importer" and "build" in a for a in w.fake.calls)     # the next one is still built
    log = (w.private / "logs" / "install.log").read_text()
    assert "not built here: meeting-sync: switching their modules on from the apps will say so" in log


def test_answers_that_choose_the_image_source_win_over_the_lock(tmp_path):
    w, root = _release_world(tmp_path, answers=ANSWERS + "IMAGE_SOURCE=build\n")
    w.boot.install()
    assert "IMAGE_NAMESPACE" not in w.answers_seen[0]
    assert w.fake.index("stack", "build") >= 0 and not [c for c in w.fake.calls if c[:2] == ["docker", "pull"]]


def test_prefetch_pulls_the_locked_images_instead_of_what_they_are_built_from(tmp_path):
    root = _release_root(tmp_path)
    refs = sb.prefetch_refs(str(root))
    names = [r.split("@")[0] for r in refs]
    assert "ghcr.io/jagajaga/suslik/openclaw" in names and "ghcr.io/jagajaga/suslik/suslik-gateway" in names
    assert not any(n.startswith(("ghcr.io/openclaw/openclaw:", "zepai/", "node:")) for n in names)   # no build bases
    assert any(n.startswith("memgraph/memgraph:") for n in names)             # third-party images as before
    assert not any("/whatsapp-importer" in n or "/backup" in n for n in names)   # nor what setup does not run


FF_KEY = "ff_SECRETSECRETSECRET.1"


# the features a key switches on: where backups go is a key too, never a feature that is "off"
# (and CONNECT_IN_APP, the services to finish in the app, is no feature either)
FEATURES = [k for k in status.FEATURE_KEYS if k not in status.BACKUP_KEYS and k != status.CONNECT_KEY]


def _answers_files(w):
    seen = []
    def peek(argv):
        if "--answers" in argv:
            seen.append(open(argv[argv.index("--answers") + 1]).read())
        return None
    w.fake.rules.append((lambda a: True, peek))
    return seen


def test_extra_keys_are_asked_for_once_and_reach_the_installer(tmp_path):
    w = World(tmp_path, cloud=ANSWERS + "SETUP_KEYS=yes\n")
    w.boot.server_name = w.boot.public_name = "203-0-113-7.sslip.io"
    seen, files = [], _answers_files(w)
    def page_keys():
        seen.append(w.setup.action())
        w.setup.save_keys(f"FIREFLIES_API_KEY={FF_KEY}\nSERPAPI_KEY=serp-1\n")
    w.on_sleep = [lambda: None, page_keys]
    w.boot.install()
    assert seen == [{"kind": "keys"}] and w.setup.action() is None
    assert all(f"FIREFLIES_API_KEY={FF_KEY}\n" in t and "SERPAPI_KEY=serp-1\n" in t for t in files) and len(files) == 2
    assert all("SETUP_KEYS" not in t for t in files)
    off = [line for line in files[0].splitlines() if line.startswith("SETUP_FEATURES_OFF=")]
    assert off and "FIREFLIES_API_KEY" not in off[0] and "ELEVENLABS_API_KEY" in off[0]
    # the installer stores them in secrets.env (mode 600), never in config/instance.env
    _, settings, secrets = installer.split_answers(status.parse_env(files[0]))
    assert {"FIREFLIES_API_KEY", "SERPAPI_KEY"} <= set(secrets) and "FIREFLIES_API_KEY" not in settings
    # a value is a secret: redacted from every failure tail
    assert FF_KEY in w.boot.secrets
    # a retried install does not ask again
    w.boot.install()
    assert seen == [{"kind": "keys"}]


def test_without_setup_keys_nothing_is_asked_and_every_feature_is_off(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    files = _answers_files(w)
    w.boot.run_from("certificate")
    assert all(a != {"kind": "keys"} for a in [w.setup.action()])
    st = w.setup.status(0)
    assert st["done"] is True
    assert st["result"]["features_off"] == FEATURES
    assert f"SETUP_FEATURES_OFF={','.join(FEATURES)}\n" in files[0]


def test_keys_that_never_come_leave_their_features_off_and_setup_goes_on(tmp_path):
    w = World(tmp_path, cloud=ANSWERS + "SETUP_KEYS=yes\n")
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is True and st["failed"] is None and st["action"] is None
    assert st["result"]["features_off"] == FEATURES
    assert w.t[0] - 1_000_000 >= sb.KEYS_WAIT
    assert "the extra keys did not arrive" in (w.private / "logs" / "install.log").read_text()


def test_only_feature_keys_are_taken_from_the_keys_file(tmp_path):
    w = World(tmp_path, cloud=ANSWERS + "SETUP_KEYS=yes\n")
    (w.state / "keys.env").write_text(f"FIREFLIES_API_KEY={FF_KEY}\nANTHROPIC_API_KEY=sk-ant-evil\nMODULES=all\n")
    assert w.boot._keys({"SETUP_KEYS": "yes"}) == {"FIREFLIES_API_KEY": FF_KEY}


def test_connect_in_app_becomes_a_setting_of_known_shape_never_a_secret_or_a_feature_off(tmp_path):
    w = World(tmp_path, cloud=ANSWERS + "SETUP_KEYS=yes\n")
    w.boot.server_name = w.boot.public_name = "203-0-113-7.sslip.io"
    files = _answers_files(w)
    w.on_sleep = [lambda: None, lambda: w.setup.save_keys("CONNECT_IN_APP=telegram.Whatsapp.whatsapp.telegram.slack\nSERPAPI_KEY=serp-1\n")]
    w.boot.install()
    text = files[0]
    assert "CONNECT_IN_APP=" not in text.replace("SETUP_CONNECT_IN_APP=", "")
    assert "SETUP_CONNECT_IN_APP=telegram,whatsapp,slack\n" in text
    _, settings, secrets = installer.split_answers(status.parse_env(text))
    assert settings["SETUP_CONNECT_IN_APP"] == "telegram,whatsapp,slack" and not any("CONNECT" in k for k in secrets)
    off = [line for line in text.splitlines() if line.startswith("SETUP_FEATURES_OFF=")][0]
    assert "CONNECT_IN_APP" not in off and "SERPAPI_KEY" not in off
    assert "telegram.Whatsapp.whatsapp.telegram.slack" not in w.boot.secrets


def test_connect_in_app_ids_are_kept_in_order_once_and_only_when_shaped_like_one():
    assert status.connect_ids("gmail.calendar.gmail..Bad.x_y.ext-google-drive") == ["gmail", "calendar", "ext-google-drive"]
    assert status.connect_ids("") == [] and status.connect_ids(None) == []
    assert len(status.connect_ids(".".join(f"s{i}" for i in range(40)))) == status.CONNECT_MAX


def test_no_connect_in_app_leaves_an_empty_setting_and_no_feature_off(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    files = _answers_files(w)
    w.boot.run_from("certificate")
    assert "SETUP_CONNECT_IN_APP=\n" in files[0]
    assert "CONNECT_IN_APP" not in w.setup.status(0)["result"]["features_off"]


TOKEN = "Abcdefghijklmnopqrstuvwxyz0123456789_-ABCDE"


GOOGLE_CLIENT = {"GOOGLE_OAUTH_CLIENT_ID": "1234-abcdef.apps.googleusercontent.com", "GOOGLE_OAUTH_CLIENT_SECRET": "GOCSPX-x"}


def _with_secrets(monkeypatch, values):
    """secrets.env as the installer left it (the World's root is this checkout: nothing is written there)."""
    read = sb._read_env
    monkeypatch.setattr(sb, "_read_env", lambda path: dict(values) if path.endswith("secrets.env") else read(path))


def test_a_google_client_gets_a_one_time_link_through_the_server_in_the_result(tmp_path, monkeypatch):
    w = World(tmp_path, cloud=ANSWERS)
    w.fake.rules.append((lambda argv: "setup-link" in argv, (0, json.dumps({"token": TOKEN, "expires": 1795003600}) + "\n")))
    _with_secrets(monkeypatch, GOOGLE_CLIENT)
    w.boot.run_from("certificate")
    result = w.setup.status(0)["result"]
    assert result["connect_links"] == {"google": f"https://{w.boot.server_name}/api/v1/connect/google/from-setup?t={TOKEN}"}
    assert TOKEN in w.boot.secrets          # redacted from any log tail, as a key is


def test_no_google_client_or_no_token_means_no_link_and_setup_goes_on(tmp_path, monkeypatch):
    w = World(tmp_path / "none", cloud=ANSWERS)
    _with_secrets(monkeypatch, {"GOOGLE_OAUTH_CLIENT_ID": GOOGLE_CLIENT["GOOGLE_OAUTH_CLIENT_ID"]})
    w.boot.run_from("certificate")
    assert "connect_links" not in w.setup.status(0)["result"]
    assert w.fake.index("setup-link") == -1, "half a client: the server is not even asked"
    for i, answer in enumerate([(1, "boom\n"), (0, json.dumps({"token": "short"}) + "\n"), (0, "not json\n")]):
        w = World(tmp_path / f"answer-{i}", cloud=ANSWERS)
        w.fake.rules.append((lambda argv: "setup-link" in argv, answer))
        _with_secrets(monkeypatch, GOOGLE_CLIENT)
        w.boot.run_from("certificate")
        st = w.setup.status(0)
        assert st["done"] is True and st["failed"] is None and "connect_links" not in st["result"], answer


def test_the_secret_names_that_do_not_look_like_secrets_still_go_to_secrets_env():
    for name in ("GOOGLE_OAUTH_CLIENT_ID", "TG_API_ID") + tuple(FEATURES):   # where backups go never reaches the installer
        assert installer.is_secret(name), name


# -- the install's name prefix (run 45667015926: Let's Encrypt's 5 certificates a week for one exact name
# were used up by servers that got the same address) ------------------------------------------------

def test_name_prefix_comes_from_the_answers_and_is_kept(tmp_path):
    path = str(tmp_path / "etc" / "name-prefix")
    assert sb.name_prefix({"SUSLIK_NAME_PREFIX": "k7m2qx"}, path) == "k7m2qx"
    assert open(path).read() == "k7m2qx\n"
    assert oct(os.stat(path).st_mode & 0o777) == "0o644"
    # a later run without answers (setup run again on this machine) keeps it
    assert sb.name_prefix({}, path) == "k7m2qx"
    # the page's prefix wins: it polls the name the cloud-init made
    assert sb.name_prefix({"SUSLIK_NAME_PREFIX": "abcd23"}, path) == "abcd23"
    assert sb.name_prefix({}, path) == "abcd23"


def test_name_prefix_is_made_once_when_there_is_none(tmp_path):
    path = str(tmp_path / "name-prefix")
    made = sb.name_prefix({}, path)
    assert re.fullmatch(r"[a-z2-7]{6}", made)
    assert sb.name_prefix({}, path) == made
    assert len({sb.new_name_prefix() for _ in range(50)}) > 45
    # a bad prefix in the answers or the file is never used
    for bad in ("", "abc", "ABCDEF", "k7m2-qx", "a" * 17, "k7m2qx\nX=1"):
        (tmp_path / "bad").write_text(bad)
        got = sb.name_prefix({"SUSLIK_NAME_PREFIX": bad}, str(tmp_path / "bad"))
        assert got != bad and re.fullmatch(r"[a-z2-7]{6}", got)


def test_a_second_run_on_the_same_machine_keeps_the_name(tmp_path):
    """setup run again (after a failure, with a new code) asks for the same name: no new certificate."""
    names = []
    for run in range(2):
        cloud = ANSWERS if run else CLOUD_ANSWERS
        w = World(tmp_path / str(run), cloud=cloud, names=("k7m2qx-203-0-113-7.sslip.io",), prefix=None)
        w.boot.prefix_file = str(tmp_path / "etc" / "name-prefix")
        w.boot.certificate()
        names.append(w.boot.server_name)
    assert names == ["k7m2qx-203-0-113-7.sslip.io"] * 2


def test_the_merged_answers_drop_the_prefix():
    m = sb.merge_answers({"OWNER_NAME": "Sam", "SUSLIK_NAME_PREFIX": "k7m2qx"}, "k7m2qx-203-0-113-7.sslip.io",
                         "https://page.example")
    assert "SUSLIK_NAME_PREFIX" not in m and m["SUSLIK_PUBLIC_NAME"] == "k7m2qx-203-0-113-7.sslip.io"


# -- backups: where they go is checked from the server, then the first backup runs at the end ---------------------------

bdt = _load("backup_dest_t", "tests/test_backup_dest.py")
S3_KEYS = (f"BACKUP_S3_ENDPOINT=fsn1.your-objectstorage.com\nBACKUP_S3_ACCESS_KEY={bdt.ACCESS}\n"
           f"BACKUP_S3_SECRET_KEY={bdt.SECRET}\n")


def backup_world(tmp_path, cloud=ANSWERS + "SETUP_KEYS=yes\n", keys=S3_KEYS, s3=None, status_file=None):
    w = World(tmp_path, cloud=cloud)
    w.s3 = s3 if s3 is not None else bdt.FakeS3()
    w.boot.s3, w.boot.resolve = w.s3, lambda host: ["93.184.215.14"]
    data = tmp_path / "data"
    (tmp_path / "instance.env").write_text("")
    w.files = _answers_files(w)

    def page_keys():
        if keys:
            w.setup.save_keys(keys)
    w.on_sleep = [lambda: None, page_keys]
    # what the installer writes (instance.env) is faked: the real checkout's config is never touched
    real = sb._read_env
    w.data = data

    def read_env(path):
        if path.endswith(os.path.join("config", "instance.env")):
            return {"DATA_DIR": str(data), "PUID": "1234", "PGID": "1235", "COMPOSE_PROJECT_NAME": "suslik"}
        return real(path)
    w.read_env = read_env
    w.status_file = status_file
    def once(argv):
        if "--once" in argv and status_file is not None:
            p = data / "home" / ".local" / "state" / "suslik" / "backup-status.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(status_file))
        return None
    w.fake.rules.append((lambda a: True, once))
    return w


def test_a_checked_bucket_turns_backups_on_and_the_first_backup_runs(tmp_path, monkeypatch):
    w = backup_world(tmp_path, status_file={"last_backup_result": "ok", "last_restore_result": "ok"})
    monkeypatch.setattr(sb, "_read_env", w.read_env)
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is True and st["failed"] is None
    b = st["result"]["backup"]
    bucket = next(iter(w.s3.buckets))
    assert b == {"state": "on", "where": f"Hetzner Object Storage, bucket {bucket}", "first": "ok", "message": None,
                 "media": "Photos and files from your chats are kept in the same bucket, encrypted."}
    # the encrypted media store goes to the same bucket, under media/: its remote now, its [mediacrypt] when made
    media = (w.data / "media" / "config" / "rclone.conf").read_text()
    assert "[suslik-media-s3]" in media and f"secret_access_key = {bdt.SECRET}" in media
    assert all(f"MEDIA_STORE_REMOTE=suslik-media-s3:{bucket}/media\n" in t for t in w.files)
    assert st["backup"] == b
    # the installer is told to run the backup module, toward the remote; the keys never reach it
    for text in w.files:
        assert "MODULES=suslik,proactive,backup\n" in text or ("backup" in re.search(r"MODULES=(.*)", text).group(1))
        assert f"BACKUP_REMOTE=suslik-s3:{bucket}\n" in text
        assert bdt.SECRET not in text and "BACKUP_S3_" not in text
        assert "BACKUP_S3" not in re.search(r"SETUP_FEATURES_OFF=(.*)", text).group(1)
    conf = (w.data / "backups" / "config" / "rclone.conf").read_text()
    assert f"secret_access_key = {bdt.SECRET}" in conf
    # the check ran before the install wrote anything, the first backup after the assistant, before the owner
    first_install = w.fake.index("--answers")
    init = w.fake.index("scripts/backup.py", "init")
    once = w.fake.index("scheduler.py", "--once", "bot-backup")
    owner = w.fake.index("setup-owner")
    assert first_install < init < once < owner
    assert w.s3.log and w.s3.log[0][0] == "PUT"
    assert bdt.SECRET in w.boot.secrets
    assert bdt.SECRET not in "".join(p.read_text() for p in (w.private / "logs").iterdir())
    assert sb.STEPS.index("assistant") < sb.STEPS.index("backups") < sb.STEPS.index("suslik")
    assert status.STEP_IDS[-2:] == ("backups", "suslik")


@pytest.mark.parametrize("s3,code", [(bdt.FakeS3(secret="another-secret-key-000"), "did not accept"),
                                     (bdt.FakeS3(down=True), "could not reach")])
def test_a_bucket_that_fails_the_check_leaves_backups_off_and_setup_goes_on(tmp_path, monkeypatch, s3, code):
    w = backup_world(tmp_path, s3=s3)
    monkeypatch.setattr(sb, "_read_env", w.read_env)
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is True and st["failed"] is None
    b = st["result"]["backup"]
    assert b["state"] == "failed" and code in b["message"] and "Settings ▸ Backups" in b["message"]
    assert bdt.SECRET not in json.dumps(st)
    assert all("BACKUP_REMOTE=suslik" not in t and ",backup" not in t for t in w.files)
    assert w.fake.index("scripts/backup.py") == -1
    assert not (w.data / "backups" / "config" / "rclone.conf").exists()


def test_no_place_given_means_backups_off_with_where_to_set_them_up(tmp_path, monkeypatch):
    w = backup_world(tmp_path, cloud=ANSWERS)
    monkeypatch.setattr(sb, "_read_env", w.read_env)
    w.boot.run_from("certificate")
    b = w.setup.status(0)["result"]["backup"]
    assert b["state"] == "off" and b["first"] is None and "Settings ▸ Backups" in b["message"]
    # without a bucket, chat photos and files go to this server's disk, and the result says so
    assert "this server's disk" in b["media"]
    assert all("MEDIA_STORE_REMOTE" not in t for t in w.files)
    assert w.fake.index("scripts/backup.py") == -1 and w.s3.log == []


def test_the_answers_file_may_choose_the_bucket_or_no_backups(tmp_path, monkeypatch):
    w = backup_world(tmp_path, cloud=ANSWERS + S3_KEYS + "BACKUP_S3_BUCKET=my-backups\n", keys="",
                     s3=bdt.FakeS3(buckets={"my-backups": {}}), status_file={"last_backup_result": "ok",
                                                                               "last_restore_result": "ok"})
    monkeypatch.setattr(sb, "_read_env", w.read_env)
    w.boot.run_from("certificate")
    assert w.setup.status(0)["result"]["backup"]["where"] == "Hetzner Object Storage, bucket my-backups"
    w2 = backup_world(tmp_path / "skip", cloud=ANSWERS + "BACKUP=skip\n", keys="")
    monkeypatch.setattr(sb, "_read_env", w2.read_env)
    w2.boot.run_from("certificate")
    assert w2.setup.status(0)["result"]["backup"]["state"] == "off"
    assert all("BACKUP=skip" not in t for t in w2.files)


@pytest.mark.parametrize("status_file,says", [
    ({"last_backup_result": "failed", "last_backup_error": "restic: repository not found"}, "The first backup failed: restic"),
    ({"last_backup_result": "ok", "last_restore_result": "failed"}, "restoring it as a test did not work"),
    (None, "The first backup failed: it did not finish"),
])
def test_a_first_backup_that_fails_is_said_honestly_and_setup_still_finishes(tmp_path, monkeypatch, status_file, says):
    w = backup_world(tmp_path, status_file=status_file)
    monkeypatch.setattr(sb, "_read_env", w.read_env)
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is True and st["failed"] is None
    b = st["result"]["backup"]
    assert b["state"] == "on" and b["first"] == "failed" and says in b["message"] and "Back up now" in b["message"]


def test_a_repository_that_cannot_be_made_is_a_failed_first_backup_not_a_failed_setup(tmp_path, monkeypatch):
    w = backup_world(tmp_path)
    monkeypatch.setattr(sb, "_read_env", w.read_env)
    w.fake.rules.insert(0, (lambda a: "init" in a and "scripts/backup.py" in a, (1, "Fatal: create repository failed")))
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is True and st["result"]["backup"]["first"] == "failed"
    assert "creating the backup's repository failed" in st["result"]["backup"]["message"].lower()
    assert w.fake.index("--once", "bot-backup") == -1


# -- a Hetzner Storage Box the page made: the server's own key, sftp, no password ever on the server ------------------

PUB = "ssh-ed25519 " + "A" * 68 + " suslik-backup"
PEM = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\ninvented\n-----END OPENSSH " + "PRIVATE KEY-----\n"   # invented, split for the scanner
BOX = "BACKUP_KIND=storagebox\nBACKUP_SFTP_HOST=u123456.your-storagebox.de\nBACKUP_SFTP_USER=u123456\n"


class FakeBox:
    """ssh-keygen and sftp on the host: keys written as files; the box's folder as a dict."""

    def __init__(self, refuse_first=0):
        self.files, self.refuse = {}, refuse_first
        self.calls = []

    def __call__(self, argv):
        if argv[0] == "ssh-keygen":
            path = argv[argv.index("-f") + 1]
            open(path, "w").write(PEM)
            open(path + ".pub", "w").write(PUB + "\n")
            return 0, ""
        if argv[0] != "sftp":
            return None
        self.calls.append(argv)
        if self.refuse:
            self.refuse -= 1
            return 255, "u123456@u123456.your-storagebox.de: Permission denied (publickey)."
        for line in open(argv[argv.index("-b") + 1]).read().splitlines():
            op, *args = line.lstrip("-").split()
            if op == "put":
                self.files[args[1]] = open(args[0], "rb").read()
            elif op == "get":
                open(args[1], "wb").write(self.files[args[0]])
            elif op == "rm":
                self.files.pop(args[0], None)
            elif op == "ls" and args[0] not in self.files:
                return 1, "not found"
        return 0, ""


def test_a_storage_box_is_checked_with_the_servers_own_key_and_holds_backups_and_media(tmp_path, monkeypatch):
    w = backup_world(tmp_path, cloud=ANSWERS + BOX, keys="",
                     status_file={"last_backup_result": "ok", "last_restore_result": "ok"})
    box = FakeBox(refuse_first=2)
    w.fake.rules.insert(0, (lambda a: a[0] in ("ssh-keygen", "sftp"), box))
    monkeypatch.setattr(sb, "_read_env", w.read_env)
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is True and st["failed"] is None
    # the public key is in the status for the page; the private one never leaves this machine
    assert st["backup_ssh_key"] == PUB
    b = st["result"]["backup"]
    assert b["state"] == "on" and b["first"] == "ok" and b["where"] == "a Hetzner Storage Box"
    assert "same Storage Box" in b["media"]
    assert len(box.calls) == 4 and box.files == {}              # two refusals waited out; nothing left behind
    assert all("-P" in c and "23" in c and "-i" in c and "BatchMode=yes" in c for c in box.calls)
    for text in w.files:
        assert "BACKUP_REMOTE=suslik-box:suslik\n" in text and "MEDIA_STORE_REMOTE=suslik-media-box:suslik/media\n" in text
        assert "BACKUP_SFTP" not in text and "BACKUP_KIND" not in text
    conf = (w.data / "backups" / "config" / "rclone.conf").read_text()
    assert "[suslik-box]\ntype = sftp\nhost = u123456.your-storagebox.de\nuser = u123456\nport = 23\n" in conf
    assert "key_pem = " + PEM.strip().replace("\n", "\\n") in conf
    assert "[suslik-media-box]" in (w.data / "media" / "config" / "rclone.conf").read_text()


def test_a_storage_box_the_page_could_not_make_leaves_backups_off_and_says_so(tmp_path, monkeypatch):
    w = backup_world(tmp_path, cloud=ANSWERS + "BACKUP_KIND=storagebox\n", keys="")
    monkeypatch.setattr(sb, "_read_env", w.read_env)
    w.fake.rules.insert(0, (lambda a: a[0] in ("ssh-keygen", "sftp"), FakeBox()))
    w.boot.run_from("certificate")
    b = w.setup.status(0)["result"]["backup"]
    assert b["state"] == "failed" and "could not make the Storage Box" in b["message"] and "Settings ▸ Backups" in b["message"]


def test_a_box_that_never_takes_the_key_fails_the_check_after_a_while(tmp_path, monkeypatch):
    w = backup_world(tmp_path, cloud=ANSWERS + BOX, keys="")
    monkeypatch.setattr(sb, "_read_env", w.read_env)
    w.fake.rules.insert(0, (lambda a: a[0] in ("ssh-keygen", "sftp"), FakeBox(refuse_first=10_000)))
    w.boot.run_from("certificate")
    b = w.setup.status(0)["result"]["backup"]
    assert b["state"] == "failed" and "did not accept this server's key" in b["message"]

# -- automatic updates (scripts/auto_update.py), when the answers ask for them (the terminal setup) ------------

def _update_release_root(tmp_path):
    root = tmp_path / "release"
    root.mkdir()
    (root / "VERSION").write_text("1.0.0\n")
    (root / "MANIFEST.sha256").write_text("")
    return root


def test_automatic_updates_are_turned_on_only_when_asked(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.root = str(_update_release_root(tmp_path))
    sysd = tmp_path / "systemd"
    sysd.mkdir()
    w.boot.systemd_dir = str(sysd)
    assert w.boot.auto_update({}) == "" and os.listdir(sysd) == []
    assert w.boot.auto_update({"AUTO_UPDATE": "off"}) == "" and os.listdir(sysd) == []
    assert w.boot.auto_update({"AUTO_UPDATE": "on", "OWNER_TZ": "UTC"}) == "on"
    assert sorted(os.listdir(sysd)) == ["suslik-auto-update.service", "suslik-auto-update.timer"]
    assert ["systemctl", "enable", "--now", "suslik-auto-update.timer"] in w.fake.calls


def test_automatic_updates_never_fail_setup(tmp_path):
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.step = "suslik"
    sysd = tmp_path / "systemd"
    sysd.mkdir()
    w.boot.systemd_dir = str(sysd)
    w.boot.root = str(tmp_path / "not-a-release")                   # a git checkout or a tree without a manifest
    os.makedirs(w.boot.root)
    assert w.boot.auto_update({"AUTO_UPDATE": "on"}) == "unavailable"
    w.boot.root = str(_update_release_root(tmp_path))
    w.fake.rules.append((lambda argv: argv[:2] == ["systemctl", "enable"], (1, "Failed")))
    assert w.boot.auto_update({"AUTO_UPDATE": "on"}) == "unavailable"
    log = (w.private / "logs" / "suslik.log").read_text()
    assert "automatic updates: not turned on" in log


def test_the_result_says_automatic_updates_are_on(tmp_path, monkeypatch):
    monkeypatch.setattr(sb.installer, "machine_facts", lambda: {"ram_mb": 8000})
    w = World(tmp_path, cloud=ANSWERS)
    real = sb._read_env
    monkeypatch.setattr(sb, "_read_env", lambda p: {**real(p), "AUTO_UPDATE": "on"} if p.endswith("instance.env") else real(p))
    monkeypatch.setattr(sb.Boot, "auto_update", lambda self, s: "on" if s.get("AUTO_UPDATE") == "on" else "")
    w.boot.run_from("certificate")
    assert w.setup.status(0)["result"]["auto_update"] == "on"


# -- the backup key on the done screen ------------------------------------------------------------------------------------

BACKUP_PASSWORD = "Abcdefgh" * 4 + "Zz9"


def test_with_backups_on_the_result_carries_the_backup_key_in_groups_and_no_log_does(tmp_path, monkeypatch):
    w = backup_world(tmp_path, status_file={"last_backup_result": "ok", "last_restore_result": "ok"})
    pw = w.data / "backups" / "config" / "restic-password"
    pw.parent.mkdir(parents=True, exist_ok=True)
    pw.write_text(BACKUP_PASSWORD + "\n")
    monkeypatch.setattr(sb, "_read_env", lambda p: {**w.read_env(p), "STACK_LAYOUT": "hardened"}
                        if p.endswith(os.path.join("config", "instance.env")) else w.read_env(p))
    w.boot.run_from("certificate")
    result = w.setup.status(0)["result"]
    assert result["backup_key"] == "Abcdefgh Abcdefgh Abcdefgh Abcdefgh Zz9"
    assert BACKUP_PASSWORD in w.boot.secrets and result["backup_key"] in w.boot.secrets
    assert "Abcdefgh" not in _logs(w)
    assert sb.redact(f"x {BACKUP_PASSWORD} {result['backup_key']}", w.boot.secrets) == "x [hidden] [hidden]"


def test_with_backups_off_or_no_readable_key_there_is_no_backup_key(tmp_path, monkeypatch):
    w = World(tmp_path, cloud=ANSWERS)
    w.boot.run_from("certificate")
    assert "backup_key" not in w.setup.status(0)["result"]
    w = backup_world(tmp_path / "nokey", status_file={"last_backup_result": "ok", "last_restore_result": "ok"})
    monkeypatch.setattr(sb, "_read_env", lambda p: {**w.read_env(p), "STACK_LAYOUT": "hardened"}
                        if p.endswith(os.path.join("config", "instance.env")) else w.read_env(p))
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is True and "backup_key" not in st["result"]


# -- the late round of the "More features" keys (the page's "Connect your services", typed during the install) -----------

def late_world(tmp_path, first="", late=None):
    """SETUP_KEYS=yes: the first round sends `first` (may be empty), the late round `late` (None: never comes)."""
    w = World(tmp_path, cloud=ANSWERS + "SETUP_KEYS=yes\n")
    w.seen = []

    def page(argv):
        a = w.setup.action()
        if a and a.get("kind") == "keys" and a not in w.seen:
            w.seen.append(a)
            if not a.get("late"):
                w.setup.save_keys(first)
            elif late is not None:
                w.setup.save_keys(late)
        return None
    w.fake.rules.append((lambda argv: True, page))
    sleep = w.boot.sleep
    w.boot.sleep = lambda secs: (page(None), sleep(secs))[1]      # the page answers while setup waits
    return w


def test_an_empty_first_round_is_nothing_now_and_setup_goes_on(tmp_path):
    w = late_world(tmp_path, first="", late="")
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is True and st["failed"] is None
    assert w.seen == [{"kind": "keys"}, {"kind": "keys", "late": True}]
    assert w.boot.keys == {} and st["result"]["features_off"] == FEATURES
    assert not any(c[1:2] == ["secret"] for c in w.fake.calls)


def test_late_keys_are_saved_on_stdin_and_the_services_restart_with_them(tmp_path):
    w = late_world(tmp_path, first=f"FIREFLIES_API_KEY={FF_KEY}\n",
                   late=f"FIREFLIES_API_KEY={FF_KEY}\nSERPAPI_KEY=serp-late-1\nCONNECT_IN_APP=telegram.whatsapp.google\n")
    settings = tmp_path / "instance.env"
    settings.write_text("PUID=1000\nSETUP_CONNECT_IN_APP=old\n")
    settings.chmod(0o640)
    w.boot.settings_path = str(settings)
    inputs = []
    real = w.fake.__call__
    def run(argv, input=None):
        inputs.append((list(argv), input))
        return real(argv, input)
    w.boot.run = run
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is True and st["failed"] is None and st["action"] is None
    saved = [(a, i) for a, i in inputs if a[1:2] == ["secret"]]
    assert saved == [([os.path.join(ROOT, "install"), "secret", "SERPAPI_KEY", "--no-start"], "serp-late-1\n")], \
        "only the new one, the unchanged one is not saved again, CONNECT_IN_APP never"
    saved_at = w.fake.index("secret", "SERPAPI_KEY")
    init = w.fake.index("stack-init.py", start=saved_at)
    up = w.fake.index("up", "-d", start=saved_at)
    assert saved_at < init < up < w.fake.index("setup-owner"), "rendered and restarted with the key before the owner"
    assert "serp-late-1" in w.boot.secrets and "serp-late-1" not in _logs(w)
    assert st["result"]["connect_in_app"] == "telegram.whatsapp.google"
    assert "CONNECT_IN_APP" not in st["result"]["features_off"]
    assert w.seen[-1] == {"kind": "keys", "late": True}
    # chosen during the install: the setting the app's Inbox items come from, written before the restart, the rest kept
    assert settings.read_text() == "PUID=1000\nSETUP_CONNECT_IN_APP=telegram,whatsapp,google\n"
    assert oct(settings.stat().st_mode & 0o777) == "0o640"


def test_late_keys_that_never_come_leave_setup_to_finish_after_20_minutes(tmp_path):
    w = late_world(tmp_path, first="SERPAPI_KEY=serp-1\n", late=None)
    w.boot.run_from("certificate")
    st = w.setup.status(0)
    assert st["done"] is True and st["failed"] is None and st["action"] is None
    assert w.seen[-1] == {"kind": "keys", "late": True}
    assert "the late keys did not arrive" in (w.private / "logs" / "suslik.log").read_text()
    assert not any(c[1:2] == ["secret"] for c in w.fake.calls)
    assert st["result"]["late_keys"] == "missed", "the done screen lists the services that did not arrive"


def test_late_keys_that_come_say_nothing_missed(tmp_path):
    w = late_world(tmp_path, first="", late="")
    w.boot.run_from("certificate")
    assert "late_keys" not in w.setup.status(0)["result"]


MEETINGS_BUILD = ["--profile", "meetings", "build", "meeting-sync"]


def test_fireflies_chosen_on_a_release_server_builds_the_meetings_image_for_the_apps(tmp_path):
    w = late_world(tmp_path, first="", late=f"FIREFLIES_API_KEY={FF_KEY}\nCONNECT_IN_APP=fireflies.oura\n")
    w.boot.locked = True
    w.boot.run_from("certificate")
    assert w.setup.status(0)["done"] is True
    assert [c for c in w.fake.calls if c[1:] == MEETINGS_BUILD] == [[w.boot.stack, *MEETINGS_BUILD]]


def test_no_meetings_image_without_fireflies_or_on_a_server_that_built_every_image(tmp_path):
    for locked, late in ((True, "CONNECT_IN_APP=oura\n"), (False, "CONNECT_IN_APP=fireflies\n")):
        w = late_world(tmp_path / str(locked), first="", late=late)
        w.boot.locked = locked
        w.boot.run_from("certificate")
        assert not [c for c in w.fake.calls if c[1:] == MEETINGS_BUILD], (locked, late)


def test_connect_in_app_is_never_a_secret_or_off_only_the_inbox_setting(tmp_path):
    w = late_world(tmp_path, first="CONNECT_IN_APP=telegram\n", late="")
    files = _answers_files(w)
    w.boot.run_from("certificate")
    # only as SETUP_CONNECT_IN_APP, the setting the app's Inbox items come from; never the key itself, never off
    assert files and all("\nCONNECT_IN_APP" not in "\n" + t for t in files)
    assert all("SETUP_CONNECT_IN_APP=telegram\n" in t for t in files)
    assert all("CONNECT_IN_APP" not in line for t in files for line in t.splitlines() if line.startswith("SETUP_FEATURES_OFF="))
    assert w.setup.status(0)["result"]["connect_in_app"] == "telegram"
    assert "telegram" not in w.boot.secrets
