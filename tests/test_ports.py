# SPDX-License-Identifier: AGPL-3.0-only
"""No two services of the stack publish the same host port, in any TLS mode, auth mode or profile set.

The installer decides every published port (scripts/installer.py, "Published ports"); stack/compose.yml
turns the settings into `ports`. These tests resolve compose's own `ports` strings with the settings the
installer writes, for every combination of the profiles whose services publish a port, and look for two
that meet. A Mac server (SUSLIK_TLS=external) once had the public proxy and the auth proxy both on
127.0.0.1:8443, so switching Telegram on (which brings the auth proxy) failed with "port is already allocated".
"""
import importlib.util
import itertools
import os
import re

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("installer", os.path.join(ROOT, "scripts/installer.py"))
ins = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ins)

with open(os.path.join(ROOT, "stack/compose.yml"), encoding="utf-8") as f:
    SERVICES = yaml.safe_load(f)["services"]
with open(os.path.join(ROOT, "config/instance.example.env"), encoding="utf-8") as f:
    EXAMPLE = ins.parse_env(f.read())
PUBLISHING = {n: s for n, s in SERVICES.items() if s.get("ports")}
# Every profile a publishing service belongs to; a service with no profile always runs.
PROFILES = sorted({p for s in PUBLISHING.values() for p in s.get("profiles", [])})
PROFILE_SETS = [set(c) for n in range(len(PROFILES) + 1) for c in itertools.combinations(PROFILES, n)]


def interpolate(text: str, env: dict[str, str]) -> str:
    """compose's ${VAR}, ${VAR:-default} and ${VAR-default}."""
    def one(m: re.Match) -> str:
        name, op, default = m.group(1), m.group(2) or "", m.group(3) or ""
        value = env.get(name)
        if op == ":-" and not value or op == "-" and value is None:
            return default
        return value or ""
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?-)([^}]*))?\}", one, text)


def compose_ports(env: dict[str, str], profiles: set[str]) -> list[tuple[str, str, str]]:
    """(service, host address, host port) of every port the services of `profiles` publish; '' port: Docker's pick."""
    out = []
    for name, svc in PUBLISHING.items():
        if svc.get("profiles") and not set(svc["profiles"]) & profiles:
            continue
        for spec_ in svc["ports"]:
            host, _, _container = interpolate(spec_, env).rpartition(":")
            address, _, port = host.rpartition(":")
            out.append((name, address, port))
    return out


def shared(ports: list[tuple[str, str, str]]) -> list[str]:
    any_ = ("", "0.0.0.0", "::")
    return [f"{a[0]} and {b[0]} on {a[2]}" for a, b in itertools.combinations(ports, 2)
            if a[2] and a[2] == b[2] and (a[1] == b[1] or a[1] in any_ or b[1] in any_)]


def installed(change: dict[str, str]) -> dict[str, str]:
    """What a first install writes (installer.gather: the public name's settings, then the auth proxy's ports),
    then what every later settings write keeps (installer.set_settings: port_settings)."""
    s = {**EXAMPLE, "MODULES": "auth,suslik", **change}
    s.update(ins.public_settings(s))
    if "EDGE_HTTP_PORT" not in change:
        s.update(ins.edge_ports(s))
    s.update(ins.port_settings(s))
    return s


TLS = {
    "no public name": {},
    "acme": {"SUSLIK_PUBLIC_NAME": "203-0-113-7.sslip.io", "SUSLIK_TLS": "acme"},
    **{f"external on {p}": {"SUSLIK_PUBLIC_NAME": "suslik.tail1.ts.net", "SUSLIK_TLS": "external", "SUSLIK_HTTP_PORT": p}
       for p in ("8780", "8080", "8443", "8081", "8444")},
}
AUTH = {
    "local": {"AUTH_MODE": "local"},
    "domain behind another proxy": {"AUTH_MODE": "domain", "DOMAIN": "bot.example.org", "EDGE_TLS": "off"},
    "domain": {"AUTH_MODE": "domain", "DOMAIN": "bot.example.org", "EDGE_BIND": "0.0.0.0",
               "EDGE_HTTP_PORT": "80", "EDGE_HTTPS_PORT": "443"},
}


def test_the_model_is_what_compose_publishes():
    """installer.published_ports, which the installer decides with, is compose's `ports` (all profiles on)."""
    assert set(PUBLISHING) == {"edge", "public-edge"}, "a new service publishes a port: add it to installer.published_ports"
    for tls, auth in itertools.product(TLS.values(), AUTH.values()):
        s = installed({**tls, **auth})
        want = sorted((svc, a, p) for svc, binds in ins.published_ports(s).items() for a, p in binds)
        got = sorted(compose_ports(s, set(PROFILES)) if s.get("SUSLIK_PUBLIC_NAME")
                     else [x for x in compose_ports(s, set(PROFILES)) if x[0] != "public-edge"])
        assert got == want, (tls, auth)


@pytest.mark.parametrize("tls", TLS)
@pytest.mark.parametrize("auth", AUTH)
def test_no_two_services_share_a_port_in_any_mode_or_profile_set(tls, auth):
    s = installed({**TLS[tls], **AUTH[auth]})
    refused = ins.port_clashes(s)
    if refused:
        # only where two services must have the same public port: the auth proxy's own certificates on 80/443
        # and the public name's on 80/443 as well
        assert auth == "domain" and tls == "acme", refused
        assert any("edge and public-edge would both publish port 443" in r for r in refused)
        assert any("port" in e for e in ins.validate_settings(s))
        return
    for profiles in PROFILE_SETS:
        if "public" in profiles and not s.get("SUSLIK_PUBLIC_NAME"):
            continue        # scripts/stack: no public name, no public profile (test_stack.py checks that)
        assert not shared(compose_ports(s, profiles)), (tls, auth, sorted(profiles), shared(compose_ports(s, profiles)))


def test_the_mac_server_switches_telegram_on():
    """The case that broke: external TLS on 8780, the auth proxy off; Telegram brings the auth proxy."""
    s = installed(TLS["external on 8780"] | {"MODULES": "suslik"})
    on = {**s, "MODULES": ",".join(ins.with_requirements(["suslik", "telegram"]))}
    assert "auth" in on["MODULES"]
    assert not shared(compose_ports(on, set(PROFILES))) and not ins.port_clashes(on)
    assert s["PUBLIC_HTTPS_BIND"] == "127.0.0.1:" and (s["EDGE_HTTP_PORT"], s["EDGE_HTTPS_PORT"]) == ("8080", "8443")


def test_an_install_whose_ports_met_is_mended_on_the_next_switch(tmp_path, monkeypatch):
    """A Mac server set up before the fix has PUBLIC_HTTPS_BIND=127.0.0.1:8443 beside the auth proxy's 8443:
    the next settings write (the connector switching Telegram on) moves the auth proxy, not the running proxy."""
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(tmp_path / "instance.env"))
    monkeypatch.setattr(ins, "EXAMPLE_ENV", os.path.join(ROOT, "config", "instance.example.env"))
    old = {"STACK_LAYOUT": "hardened", "MODULES": "suslik", "SUSLIK_PUBLIC_NAME": "suslik.tail1.ts.net",
           "SUSLIK_TLS": "external", "SUSLIK_HTTP_PORT": "8780", "PUBLIC_HTTP_BIND": "127.0.0.1:8780",
           "PUBLIC_HTTPS_BIND": "127.0.0.1:8443", "EDGE_HTTP_PORT": "8080", "EDGE_HTTPS_PORT": "8443"}
    (tmp_path / "instance.env").write_text("".join(f"{k}={v}\n" for k, v in old.items()))
    assert ins.port_clashes(old)
    ins.set_settings({"MODULES": "auth,suslik,telegram"})
    now = ins.settings_now()
    assert now["PUBLIC_HTTPS_BIND"] == "127.0.0.1:8443" and now["PUBLIC_HTTP_BIND"] == "127.0.0.1:8780"
    assert (now["EDGE_HTTP_PORT"], now["EDGE_HTTPS_PORT"]) == ("8081", "8444")
    assert not ins.port_clashes(now) and not shared(compose_ports({**EXAMPLE, **now}, set(PROFILES)))


def test_the_first_install_skips_ports_in_use_and_ports_of_other_services():
    s = {**EXAMPLE, **TLS["external on 8080"]}
    s.update(ins.public_settings(s))
    assert ins.edge_ports(s, lambda p: True) == {"EDGE_HTTP_PORT": "8081", "EDGE_HTTPS_PORT": "8444"}
    assert ins.edge_ports(s, lambda p: p > 8082) == {"EDGE_HTTP_PORT": "8083", "EDGE_HTTPS_PORT": "8446"}


@pytest.mark.parametrize("bind,clash", [("127.0.0.1", True), ("0.0.0.0", True), ("localhost", True), ("10.0.0.5", False)])
def test_a_port_is_shared_when_the_addresses_overlap(bind, clash):
    s = {**EXAMPLE, "EDGE_BIND": bind, **TLS["external on 8780"], "PUBLIC_HTTP_BIND": "127.0.0.1:8080"}
    assert bool(ins.port_clashes(s)) is clash


def test_switching_the_auth_proxy_to_domain_mode_beside_a_public_name_is_refused(tmp_path, monkeypatch):
    """Both proxies would need 80 and 443: ./install auth domain says so and changes nothing."""
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(tmp_path / "instance.env"))
    monkeypatch.setattr(ins, "EXAMPLE_ENV", os.path.join(ROOT, "config", "instance.example.env"))
    text = "STACK_LAYOUT=hardened\nMODULES=suslik\nSUSLIK_PUBLIC_NAME=203-0-113-7.sslip.io\nSUSLIK_TLS=acme\n"
    (tmp_path / "instance.env").write_text(text)
    with pytest.raises(ins.Stop) as e:
        ins.cmd_auth(["domain", "bot.example.org", "--no-start"])
    assert "would both publish port" in str(e.value)
    assert (tmp_path / "instance.env").read_text() == text


def test_a_first_install_gives_the_auth_proxy_ports_nothing_else_has(tmp_path, monkeypatch):
    """installer.gather: SUSLIK_HTTP_PORT on 8080 and 8081 in use on this machine -> the auth proxy on 8082/8445."""
    monkeypatch.setattr(ins, "INSTANCE_ENV", str(tmp_path / "instance.env"))
    monkeypatch.setattr(ins, "SECRETS_ENV", str(tmp_path / "secrets.env"))
    monkeypatch.setattr(ins, "EXAMPLE_ENV", os.path.join(ROOT, "config", "instance.example.env"))
    monkeypatch.setattr(ins, "port_free", lambda port: port != 8081)
    answers = {"DATA_ROOT": str(tmp_path / "data"), "OWNER_NAME": "Alex Example", "OWNER_TZ": "Europe/London",
               "AI_PROVIDER": "openai-key", "OPENAI_API_KEY": "sk-x", "MODULES": "suslik",
               "SUSLIK_PUBLIC_NAME": "suslik.tail1.ts.net", "SUSLIK_TLS": "external", "SUSLIK_HTTP_PORT": "8080"}
    facts = {"uid": 1000, "gid": 1000, "docker_gid": "999", "subnets": [], "ram_mb": 16000}
    settings, _, _ = ins.gather(ins.Asker(answers), facts, {})
    assert (settings["EDGE_HTTP_PORT"], settings["EDGE_HTTPS_PORT"]) == ("8082", "8445")
    assert settings["PUBLIC_HTTP_BIND"] == "127.0.0.1:8080" and settings["PUBLIC_HTTPS_BIND"] == "127.0.0.1:"
