# SPDX-License-Identifier: AGPL-3.0-only
"""The installable stack: template rendering, secret scoping, the gateway-config renderer, and
the hardening rules stack/compose.yml must keep (docs/PACKAGING.md §7)."""
import importlib.util
import json
import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


init = _load("stack_init", "scripts/stack-init.py")
oc = _load("render_openclaw", "scripts/render-openclaw.py")
ALL_MODULES = {"auth", "sync", "media", "meetings", "tailnet"}


def _settings(**kw):
    get = lambda k, d="": kw.get(k, d)                                   # noqa: E731
    get_list = lambda k: [x.strip() for x in kw.get(k, "").split(",") if x.strip()]  # noqa: E731
    return get, get_list


# ----------------------------------------------------------------------------- templates

def test_render_template_blocks_and_values():
    text = "a {{X}}\n#if module:sync\nsync\n#if TLS=internal\ninner\n#endif\n#endif\n#if TLS=off\noff\n#endif\nz\n"
    r = init.render_template
    assert r(text, {"X": "1", "TLS": "internal"}, {"sync"}) == "a 1\nsync\ninner\nz\n"
    assert r(text, {"X": "1", "TLS": "internal"}, set()) == "a 1\nz\n"       # inner follows outer
    assert r(text, {"X": "1", "TLS": "off"}, {"sync"}) == "a 1\nsync\noff\nz\n"
    with pytest.raises(KeyError):
        r("{{MISSING}}\n", {}, set())
    for broken in ("#if module:a\nx\n", "x\n#endif\n", "#if nonsense\n#endif\n"):
        with pytest.raises(ValueError):
            r(broken, {}, set())


@pytest.mark.parametrize("mode,tls", [("local", "auto"), ("domain", "auto"), ("domain", "internal"),
                                      ("domain", "off")])
@pytest.mark.parametrize("modules", [set(), ALL_MODULES])
def test_shipped_templates_render_completely(mode, tls, modules):
    get, _ = _settings(DOMAIN="bot.example.org", AUTH_MODE=mode, EDGE_TLS=tls)
    values = {**init.site_values(get, modules), "AUTH_PASSWORD_HASH": "$2a$14$hash"}
    names = [f"auth/Caddyfile.{mode}.tmpl", "sync/livesync.ini.tmpl"]
    if mode == "domain":
        names.append("auth/authelia.configuration.yml.tmpl")
    for name in names:
        with open(os.path.join(ROOT, "stack", name), encoding="utf-8") as f:
            out = init.render_template(f.read(), values, modules)
        assert "{{" not in out and "#if" not in out and "#endif" not in out, name
        assert ("couchdb:5984" in out) == ("sync" in modules) or "Caddyfile" not in name
        assert ("media-proxy:8000" in out) == ("media" in modules) or "Caddyfile" not in name
        if name.startswith("auth/Caddyfile"):
            assert "request_header -Remote-User" in out       # clients cannot name themselves
            assert ("tls internal" in out) == (mode == "domain" and tls == "internal")
            assert ("forward_auth" in out) == (mode == "domain")
            assert ("basic_auth" in out) == (mode == "local")


def test_site_values():
    get, _ = _settings(DOMAIN="bot.example.org", AUTH_MODE="domain", EDGE_TLS="internal")
    v = init.site_values(get, set())
    assert v["SITE_ADDRESS"] == "bot.example.org:443"
    assert v["SYNC_SITE_ADDRESS"] == "sync.bot.example.org:443"
    assert v["SYNC_ORIGINS"] == ",https://sync.bot.example.org"
    get, _ = _settings(DOMAIN="bot.example.org", AUTH_MODE="domain", EDGE_TLS="off", SYNC_DOMAIN="s.example.org")
    assert init.site_values(get, set())["SYNC_SITE_ADDRESS"] == "http://s.example.org:80"
    get, _ = _settings(DOMAIN="bot.example.org", AUTH_MODE="domain", SYNC_DOMAIN="", MEETINGS_DOMAIN="")
    v = init.site_values(get, set())                          # empty in the file = derive
    assert (v["SYNC_SITE_ADDRESS"], v["MEETINGS_SITE_ADDRESS"]) == ("sync.bot.example.org", "meetings.bot.example.org")
    get, _ = _settings(DOMAIN="", EDGE_TLS="auto")
    assert init.site_values(get, set())["SYNC_ORIGINS"] == ""
    with pytest.raises(SystemExit):
        init.site_values(_settings(EDGE_TLS="maybe")[0], set())


# ----------------------------------------------------------------------------- secrets

LINES = {k: f"{k}=v-{k.lower()}" for k in (
    "ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "OPENAI_API_KEY", "DEEPSEEK_API_KEY",
    "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN_HOME",
    "NEO4J_PASSWORD", "COUCHDB_PASSWORD", "OPENCLAW_GATEWAY_PASSWORD")}
LINES["ELEVENLABS_API_KEY"] = "ELEVENLABS_API_KEY="


def _keys(lines):
    return [l.split("=", 1)[0] for l in lines]


def test_gateway_gets_only_its_own_secrets():
    got = _keys(init.scoped(LINES, "gateway"))
    assert got == ["ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "OPENAI_API_KEY", "OPENCLAW_GATEWAY_PASSWORD"]
    assert not [k for k in got if k.startswith(("GOOGLE_", "NEO4J_", "COUCHDB_", "DEEPSEEK"))]


def test_google_credentials_reach_the_gateway_only_on_request():
    got = _keys(init.scoped(LINES, "gateway", google_in_gateway=True))
    assert {"GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN_HOME"} <= set(got)
    assert not [k for k in _keys(init.scoped(LINES, "graph", google_in_gateway=True)) if k.startswith("GOOGLE_")]


def test_google_scope_and_changed_files(tmp_path):
    assert init.scoped(LINES, "google") == [LINES[k] for k in sorted(LINES) if k.startswith("GOOGLE_")]
    assert init.scoped({"GOOGLE_OAUTH_CLIENT_ID": "GOOGLE_OAUTH_CLIENT_ID="}, "google") == []      # unset in the template
    assert set(init.SCOPE_SERVICES) == set(init.SCOPES)
    (tmp_path / "secrets.env").write_text("ANTHROPIC_API_KEY=a\nGOOGLE_OAUTH_CLIENT_ID=c\n")
    state = str(tmp_path / "state")
    _, changed = init.write_secret_scopes(state, False, root=str(tmp_path))
    assert set(changed) == set(init.SCOPES)                               # first write
    before = os.stat(os.path.join(state, "secrets", "graph.env")).st_mtime_ns
    assert init.write_secret_scopes(state, False, root=str(tmp_path))[1] == []
    (tmp_path / "secrets.env").write_text("ANTHROPIC_API_KEY=a\nGOOGLE_OAUTH_CLIENT_ID=other\n")
    assert init.write_secret_scopes(state, False, root=str(tmp_path))[1] == ["google"]
    assert os.stat(os.path.join(state, "secrets", "graph.env")).st_mtime_ns == before
    (tmp_path / "secrets.env").write_text("ANTHROPIC_API_KEY=b\nGOOGLE_OAUTH_CLIENT_ID=other\n")
    assert init.write_secret_scopes(state, False, root=str(tmp_path))[1] == ["gateway", "graph", "graph-ui", "meetings"]
    (tmp_path / "secrets.env").write_text("ANTHROPIC_API_KEY=b\nGOOGLE_OAUTH_CLIENT_ID=other\nTELEGRAM_BOT_TOKEN=t\n")
    assert init.write_secret_scopes(state, False, root=str(tmp_path))[1] == ["gateway", "meetings", "selfadmin"]


def test_scoped_lines_pass_values_through_untouched():
    odd = {"ANTHROPIC_API_KEY": 'ANTHROPIC_API_KEY=a="b" $c #d '}
    assert init.scoped(odd, "graph-ui") == ['ANTHROPIC_API_KEY=a="b" $c #d ']
    assert _keys(init.scoped(LINES, "graph")) == ["OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY"]


def test_no_scope_is_given_the_bot_wide_passwords():
    for scope in init.SCOPES:
        assert not {"NEO4J_PASSWORD", "COUCHDB_PASSWORD", "LIVESYNC_PASSPHRASE"} & set(init.SCOPES[scope])
        if scope != "gateway":
            assert "OPENCLAW_GATEWAY_PASSWORD" not in init.SCOPES[scope]


def test_read_env_lines(tmp_path):
    p = tmp_path / "s.env"
    p.write_text("# c\nA=1\nbad line\nB=x=y\n\nlower=no\n")
    assert init.read_env_lines(str(p)) == {"A": "A=1", "B": "B=x=y"}
    assert init.read_env_lines(str(tmp_path / "none")) == {}


def test_bootstrap_keeps_existing_and_follows_modules():
    add = init.missing_bootstrap({"NEO4J_PASSWORD"}, set())
    assert "NEO4J_PASSWORD" not in add and "COUCHDB_PASSWORD" not in add
    assert add["NEO4J_USER"] == "neo4j" and len(add["OPENCLAW_GATEWAY_PASSWORD"]) >= 24
    both = init.missing_bootstrap(set(), {"sync"})
    assert len(both["COUCHDB_PASSWORD"]) >= 24 and both["COUCHDB_PASSWORD"] != both["LIVESYNC_PASSPHRASE"]
    assert init.missing_bootstrap(set(init.BOOTSTRAP), {"sync"}) == {}


def test_generated_passwords_are_safe_on_a_command_line():
    for _ in range(50):
        for key, value in init.missing_bootstrap(set(), {"sync"}).items():
            assert re.fullmatch(r"[A-Za-z0-9]+", value), key


def test_media_config_keeps_clear_keys_out_of_the_rclone_file():
    conf, backup = init.media_config("/data/media/store", obscure=lambda v: "OBSCURED")
    assert "remote = /data/media/store" in conf and conf.count("OBSCURED") == 2
    clear = re.findall(r"password2?: (\S+)", backup)
    assert len(clear) == 2 and clear[0] != clear[1] and all(len(c) >= 32 for c in clear)
    assert not any(c in conf for c in clear)


def test_write_private_mode(tmp_path):
    p = tmp_path / "d" / "f"
    init.write_private(str(p), "x")
    assert oct(p.stat().st_mode & 0o777) == "0o600" and p.read_text() == "x"
    init.write_private(str(p), "y", 0o644)
    assert oct(p.stat().st_mode & 0o777) == "0o644" and p.read_text() == "y"


# ----------------------------------------------------------------------------- gateway config

def test_openclaw_defaults_are_the_hardened_ones():
    cfg = oc.render(*_settings(TELEGRAM_OWNER_ID="100000001"))
    assert cfg["channels"]["telegram"]["allowFrom"] == ["100000001"]
    assert cfg["channels"]["telegram"]["groupAllowFrom"] == ["100000001"]
    assert cfg["gateway"]["trustedProxies"] == ["10.213.7.2"]          # one address, not a subnet
    assert cfg["tools"]["exec"]["mode"] == "ask"
    assert cfg["browser"]["ssrfPolicy"]["dangerouslyAllowPrivateNetwork"] is False
    assert cfg["browser"]["extraArgs"] == []
    assert cfg["skills"]["entries"]["exit-node"]["enabled"] is False
    assert cfg["gateway"]["controlUi"]["allowedOrigins"] == ["http://127.0.0.1:8080", "http://localhost:8080"]
    assert cfg["gateway"]["auth"]["password"] == "${OPENCLAW_GATEWAY_PASSWORD}"   # a reference, no value
    assert "meta" not in cfg and "wizard" not in cfg


def test_openclaw_settings_and_opt_outs():
    cfg = oc.render(*_settings(
        TELEGRAM_OWNER_ID="7", MODULES="tailnet,auth", AUTH_MODE="domain", DOMAIN="bot.example.org",
        EXEC_MODE="full", BROWSER_PRIVATE_NETWORK="on", GATEWAY_TRUSTED_PROXIES="10.0.0.0/8,127.0.0.1",
        CONTROL_UI_PATH="/secure/x/admin", BOT_MODEL="anthropic/other", BOT_SKILLS="flight-search",
        BOT_SKILLS_OFF="advise", STACK_NET="10.9.9"))
    assert cfg["gateway"]["trustedProxies"] == ["10.0.0.0/8", "127.0.0.1"]
    assert cfg["gateway"]["controlUi"] == {"basePath": "/secure/x/admin",
                                           "allowedOrigins": ["https://bot.example.org"]}
    assert cfg["tools"]["exec"]["mode"] == "full"
    assert cfg["browser"]["ssrfPolicy"]["dangerouslyAllowPrivateNetwork"] is True
    assert cfg["browser"]["extraArgs"] == ["--proxy-server=socks5://ts-openclaw:1055"]
    assert cfg["skills"]["entries"]["exit-node"]["enabled"] is True
    assert cfg["skills"]["entries"]["flight-search"] == {"enabled": True}
    assert cfg["skills"]["entries"]["advise"] == {"enabled": False}
    assert cfg["agents"]["defaults"]["model"]["primary"] == "anthropic/other"
    assert oc.render(*_settings(TELEGRAM_OWNER_ID="7", STACK_NET="10.9.9"))["gateway"]["trustedProxies"] == ["10.9.9.2"]


def test_openclaw_rejects_missing_owner_and_bad_exec_mode():
    with pytest.raises(SystemExit):
        oc.render(*_settings())
    with pytest.raises(SystemExit):
        oc.render(*_settings(TELEGRAM_OWNER_ID="7", EXEC_MODE="yolo"))


def test_compare_reports_paths_never_values(tmp_path):
    a = {"x": {"token": "SECRET-A", "same": 1}, "l": [1, {"k": "SECRET-B"}], "meta": {"v": 1}, "only": 1}
    b = {"x": {"token": "SECRET-C", "same": 1}, "l": [1, {"k": "SECRET-D"}], "meta": {"v": 2}, "new": []}
    p = tmp_path / "o.json"
    p.write_text(json.dumps(b))
    diffs = oc.compare(a, str(p))
    assert diffs == ["l[1].k", "new  (only in the file)", "only  (only in the render)", "x.token"]
    assert "SECRET" not in " ".join(diffs)
    assert oc.differing_paths({"l": [1]}, {"l": [1, 2]}) == ["l"]
    assert oc.differing_paths(a, a) == []


def test_openclaw_custom_endpoints():
    base = oc.render(*_settings(TELEGRAM_OWNER_ID="7"))
    assert "apiRoot" not in base["channels"]["telegram"] and "models" not in base
    assert base["plugins"]["allow"].count("anthropic") == 1
    cfg = oc.render(*_settings(TELEGRAM_OWNER_ID="7", TELEGRAM_API_ROOT="http://10.1.1.1:8081/",
                               TELEGRAM_API_PRIVATE="on", BOT_MODEL="local/tiny",
                               BOT_LLM_BASE_URL="http://10.1.1.1:8082/v1/"))
    assert cfg["channels"]["telegram"]["apiRoot"] == "http://10.1.1.1:8081"
    assert cfg["channels"]["telegram"]["network"] == {"dangerouslyAllowPrivateNetwork": True}
    prov = cfg["models"]["providers"]["local"]
    assert prov["baseUrl"] == "http://10.1.1.1:8082/v1" and prov["models"][0]["id"] == "tiny"
    assert prov["apiKey"] == "${BOT_LLM_API_KEY}"                       # a reference, no value
    assert "local" not in cfg["plugins"]["allow"]
    other = oc.render(*_settings(TELEGRAM_OWNER_ID="7", BOT_MODEL="openai/gpt-x"))
    assert "openai" in other["plugins"]["allow"] and other["plugins"]["entries"]["openai"] == {"enabled": True}
    with pytest.raises(SystemExit):
        oc.render(*_settings(TELEGRAM_OWNER_ID="7", BOT_MODEL="nomodel", BOT_LLM_BASE_URL="http://x/v1"))


def test_update_touches_only_the_settings_derived_keys():
    old = oc.render(*_settings(TELEGRAM_OWNER_ID="7", TELEGRAM_API_ROOT="http://x"))
    old["meta"] = {"written": "by the gateway"}
    old["channels"]["telegram"]["streaming"]["mode"] = "partial"          # an owner's own edit
    old["skills"]["entries"]["capture"]["enabled"] = False
    new = oc.render(*_settings(TELEGRAM_OWNER_ID="8", AUTH_MODE="domain", DOMAIN="bot.example.org",
                               MODULES="tailnet", BOT_SKILLS="flight-search"))
    get_list = _settings(BOT_SKILLS="flight-search")[1]
    changed = oc.update(old, new, get_list)
    assert set(changed) == {
        "channels.telegram.allowFrom", "channels.telegram.groupAllowFrom", "channels.telegram.apiRoot",
        "gateway.controlUi.allowedOrigins", "browser.extraArgs", "skills.entries.exit-node.enabled",
        "skills.entries.flight-search"}
    assert "apiRoot" not in old["channels"]["telegram"]
    assert old["gateway"]["controlUi"]["allowedOrigins"] == ["https://bot.example.org"]
    assert old["meta"] == {"written": "by the gateway"}
    assert old["channels"]["telegram"]["streaming"]["mode"] == "partial"
    assert old["skills"]["entries"]["capture"]["enabled"] is False
    assert oc.update(old, new, get_list) == []
    moved = oc.render(*_settings(TELEGRAM_OWNER_ID="8", AUTH_MODE="domain", DOMAIN="bot.example.org",
                                 MODULES="tailnet", BOT_SKILLS="flight-search", STACK_NET="10.9.9",
                                 EXEC_MODE="deny", BOT_MODEL="anthropic/other"))
    assert set(oc.update(old, moved, get_list)) == {
        "gateway.trustedProxies", "tools.exec.mode", "agents.defaults.model.primary"}
    assert old["gateway"]["trustedProxies"] == ["10.9.9.2"]


# ----------------------------------------------------------------------------- compose rules

yaml = pytest.importorskip("yaml")


def _compose(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return yaml.safe_load(f)


STACK = _compose("stack/compose.yml")
SERVICES = STACK["services"]


def test_every_service_has_no_new_privileges():
    for name, svc in SERVICES.items():
        assert "no-new-privileges:true" in svc.get("security_opt", []), name


def test_only_the_auth_proxy_publishes_ports_and_on_loopback_by_default():
    assert [n for n, s in SERVICES.items() if s.get("ports")] == ["edge"]
    for port in SERVICES["edge"]["ports"]:
        assert port.startswith("${EDGE_BIND:-127.0.0.1}:"), port


def test_only_the_socket_proxy_holds_the_docker_socket_and_only_the_operators_reach_it():
    holders = [n for n, s in SERVICES.items() if any("docker.sock" in str(v) for v in s.get("volumes", []))]
    assert holders == ["docker-proxy"]
    proxy, sched = SERVICES["docker-proxy"], SERVICES["scheduler"]
    assert proxy["networks"] == ["control"] and "ports" not in proxy and proxy["read_only"] is True
    assert proxy["cap_drop"] == ["ALL"] and "group_add" not in sched
    assert STACK["networks"]["control"]["internal"] is True
    assert {n for n, s in SERVICES.items() if "control" in s.get("networks", [])} == {"scheduler", "docker-proxy", "selfadmin"}
    assert sorted(sched["networks"]) == ["control", "egress"] and "ports" not in sched
    assert sched["environment"]["DOCKER_HOST"] == "tcp://docker-proxy:2375"
    # every directory the proxy may allow as a bind source is one it can see, read-only
    roots = proxy["environment"]["PROXY_BIND_ROOTS"].split(":")
    assert roots == ["${PROJECT_ROOT}", "${VAULT_HOST_DIR}", "${DATA_DIR}"]
    for root in roots:
        assert f"{root}:{root}:ro" in proxy["volumes"]


def test_selfadmin_is_off_by_default_holds_no_secrets_file_and_reaches_docker_only_through_the_proxy():
    svc = SERVICES["selfadmin"]
    assert svc["profiles"] == ["selfadmin"] and "ports" not in svc and svc["cap_drop"] == ["ALL"]
    assert sorted(svc["networks"]) == ["control", "egress"]
    assert svc["environment"]["DOCKER_HOST"] == "tcp://docker-proxy:2375"
    assert [e["path"] for e in svc["env_file"]] == ["${STATE_DIR:-./state}/secrets/selfadmin.env"]
    assert init.SCOPES["selfadmin"] == ["TELEGRAM_BOT_TOKEN"]
    mounts = svc["volumes"]
    assert not any("docker.sock" in m or "VAULT" in m for m in mounts)
    # the secrets files inside the checkout are covered by an empty read-only file or directory
    for target in ("${PROJECT_ROOT}/secrets.env", "${PROJECT_ROOT}/.env", "${STATE_DIR:-${PROJECT_ROOT}/state}/secrets"):
        assert any(m.startswith("./stack/selfadmin/mask/") and m.endswith(f":{target}:ro") for m in mounts), target
    # the assistant's container gets the request directory through its normal mount, nothing new
    assert not any("selfadmin" in str(v) for v in SERVICES["openclaw-gateway"].get("volumes", []))


def test_google_credentials_live_in_the_sidecar_only():
    readers = [n for n, s in SERVICES.items()
               if any("google.env" in (e["path"] if isinstance(e, dict) else e) for e in s.get("env_file", []))]
    assert readers == ["google-actions"]
    side = SERVICES["google-actions"]
    assert side["profiles"] == ["google"] and side["read_only"] is True and side["cap_drop"] == ["ALL"]
    assert sorted(side["networks"]) == ["egress", "mcp"] and "ports" not in side
    assert side["environment"]["GOOGLE_ACTIONS_INVITES"] == "${GOOGLE_ACTIONS_INVITES:-off}"
    assert SERVICES["openclaw-gateway"]["environment"]["GOOGLE_SIDECAR_URL"] == "http://google-actions:8000"
    assert side["environment"]["GOOGLE_MAIL_TOOL"] == "${GOOGLE_MAIL_TOOL:-on}"


def test_no_service_reads_the_whole_secrets_file():
    for name, svc in SERVICES.items():
        for entry in svc.get("env_file", []):
            path = entry["path"] if isinstance(entry, dict) else entry
            assert re.fullmatch(r"\$\{STATE_DIR:-\./state\}/secrets/[a-z-]+\.env", path), (name, path)
            assert os.path.basename(path)[:-4] in init.SCOPES, (name, path)


def test_networks_are_split():
    nets = STACK["networks"]
    assert {n for n, v in nets.items() if (v or {}).get("internal")} == {"mcp", "graph", "edge", "sync", "control"}
    assert nets["egress"]["driver_opts"]["com.docker.network.bridge.enable_icc"] == "false"
    members = lambda net: {n for n, s in SERVICES.items() if net in s.get("networks", [])}  # noqa: E731
    assert members("gateway") == {"openclaw-gateway", "edge"}             # the proxy and nothing else
    assert SERVICES["edge"]["networks"]["gateway"]["ipv4_address"] == "${STACK_NET:-10.213.7}.2"
    assert nets["gateway"]["ipam"]["config"][0]["subnet"] == "${STACK_NET:-10.213.7}.0/29"
    assert oc.DEFAULT_STACK_NET == "10.213.7"
    subnets = [v["ipam"]["config"][0]["subnet"] for v in nets.values()]
    assert len(set(subnets)) == len(nets) and all(s.startswith("${STACK_NET:-10.213.7}.") for s in subnets)
    assert set(SERVICES["edge"]["networks"]) == {"gateway", "edge"}        # never egress (see compose)
    assert SERVICES["memgraph"]["networks"] == ["graph"]
    assert "graph" not in SERVICES["openclaw-gateway"]["networks"]         # reaches it via MCP only
    assert "edge" not in SERVICES["openclaw-gateway"]["networks"]


# (new install, first host): the same software where the first host names a moving tag. Each
# pair was checked against the first host's local images when the pins were written: its
# caddy:2.11 is the 2.11.7 digest, its graph server is 1.0.2-standalone. Its Tailscale sidecar
# is an older pull of :latest and moves with the next `docker-compose pull`.
MOVING_ON_THE_FIRST_HOST = {
    ("caddy:2.11.7", "caddy:2.11"),
    ("zepai/knowledge-graph-mcp:1.0.2-standalone", "zepai/knowledge-graph-mcp:standalone"),
    ("tailscale/tailscale:v1.104.1", "tailscale/tailscale:latest"),
}
# The Graphiti services of both layouts run the upstream image plus the Memgraph adapter
# (graphiti/memgraph/Dockerfile), built locally; the first host tags it with graphiti-core's version.
GRAPHITI_MEMGRAPH_ON_THE_FIRST_HOST = {"graphiti-mcp", "graphiti-feeder", "notes-feeder", "meetings-feeder",
                                       "gmail-feeder"}


def test_shared_services_do_not_drift_from_the_legacy_file():
    """Both layouts run the same software: image, build, command, entrypoint and health probe."""
    if not os.path.exists(os.path.join(ROOT, "docker-compose.stack.yml")):
        pytest.skip("the older layout's compose file is not part of the public tree")
    legacy = _compose("docker-compose.stack.yml")["services"]
    shared = sorted(set(legacy) & set(SERVICES))
    assert len(shared) >= 12
    same_image_var = {"openclaw-gateway"}
    for name in shared:
        for key in ("image", "build", "entrypoint", "healthcheck"):
            if name == "memgraph" and key == "healthcheck":
                continue                                   # a shorter recovery window on a small box
            if name == "openclaw-gateway" and key in ("image", "build"):
                continue        # new installs build the browser in; the first host has its own image
            if name in GRAPHITI_MEMGRAPH_ON_THE_FIRST_HOST and key in ("image", "build"):
                assert legacy[name]["image"] == "mybot/graphiti-memgraph:0.28.2", f"{name}.image"
                assert SERVICES[name]["image"] == "${IMAGE_PREFIX:-mybot}/graphiti-memgraph:${IMAGE_TAG:-latest}", name
                continue
            mine, theirs = SERVICES[name].get(key), legacy[name].get(key)
            if key == "image":
                # New installs pin by digest (tests/test_pins.py). The first host keeps the
                # references its containers were created from, so compare what they name.
                mine = mine.split("@")[0].replace("${IMAGE_PREFIX:-mybot}", "mybot").replace("${IMAGE_TAG:-latest}", "latest")
                theirs = theirs.split("@")[0]
                assert (mine, theirs) in MOVING_ON_THE_FIRST_HOST or mine == theirs, f"{name}.image"
                continue
            assert mine == theirs, f"{name}.{key}"
        # Memgraph's flags size it (memory limit, parallel recovery of the first host's 12 GB graph)
        if name not in same_image_var and name != "memgraph":
            assert SERVICES[name].get("command") == legacy[name].get("command"), f"{name}.command"


# ----------------------------------------------------------------------------- build or pull

def _stack(tmp_path, settings, *args):
    """scripts/stack with a stand-in for docker that prints what it was asked to run."""
    import subprocess
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    (fake / "docker").write_text('#!/bin/sh\n[ "$1 $2" = "compose version" ] && exit 0\n'
                                 'echo "PREFIX=$IMAGE_PREFIX TAG=$IMAGE_TAG ARGS=$*"\n', encoding="utf-8")
    (fake / "docker").chmod(0o755)
    env_file = tmp_path / "instance.env"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in {"STACK_LAYOUT": "hardened", "MODULES": "auth", **settings}.items()),
                        encoding="utf-8")
    env = {"PATH": f"{fake}:{os.environ['PATH']}", "MYBOT_INSTANCE_ENV": str(env_file), "HOME": str(tmp_path)}
    r = subprocess.run([os.path.join(ROOT, "scripts", "stack"), *args], capture_output=True, text=True, env=env)
    return r.returncode, (r.stdout + r.stderr).strip()


def test_own_images_are_built_locally_unless_the_settings_say_pull(tmp_path):
    assert _stack(tmp_path, {}, "image-name", "scheduler") == (0, "mybot/scheduler:latest")
    # a tag left over in the settings does not rename locally built images
    assert _stack(tmp_path, {"IMAGE_TAG": "v9"}, "image-name", "scheduler") == (0, "mybot/scheduler:latest")
    rc, out = _stack(tmp_path, {}, "up", "-d")
    assert rc == 0 and "PREFIX=mybot TAG=latest" in out and "--no-build" not in out and "--profile auth up -d" in out
    pull = {"IMAGE_SOURCE": "pull", "IMAGE_NAMESPACE": "someone/bot", "IMAGE_TAG": "v1.2.3"}
    assert _stack(tmp_path, pull, "image-name", "graph-ui") == (0, "ghcr.io/someone/bot/graph-ui:v1.2.3")
    assert _stack(tmp_path, {**pull, "IMAGE_REGISTRY": "registry.example"}, "image-name", "x")[1] == "registry.example/someone/bot/x:v1.2.3"
    rc, out = _stack(tmp_path, pull, "up", "-d")
    assert rc == 0 and "PREFIX=ghcr.io/someone/bot TAG=v1.2.3" in out and out.endswith("up --no-build --pull missing -d")
    assert _stack(tmp_path, pull, "run", "--rm", "telegram-backup")[1].endswith("run --pull missing --rm telegram-backup")
    assert _stack(tmp_path, pull, "ps")[1].endswith(" ps")
    # without a tag: the release tag the checkout is at, else latest (a test tree is at no tag)
    assert _stack(tmp_path, {"IMAGE_SOURCE": "pull", "IMAGE_NAMESPACE": "a/b"}, "image-name", "x")[1].startswith("ghcr.io/a/b/x:")
    rc, out = _stack(tmp_path, {"IMAGE_SOURCE": "pull"}, "up", "-d")
    assert rc != 0 and "IMAGE_NAMESPACE" in out
    rc, out = _stack(tmp_path, {"IMAGE_SOURCE": "sideload"}, "up", "-d")
    assert rc != 0 and "build or pull" in out


def test_every_own_image_follows_the_switch():
    own = {n: s["image"] for n, s in SERVICES.items() if "build" in s or "mybot" in s.get("image", "")}
    assert len(own) >= 9
    for name, image in own.items():
        assert "${IMAGE_PREFIX:-mybot}/" in image and ":${IMAGE_TAG:-latest}" in image, name


def test_media_settings_follow_the_auth_mode_and_hold_no_secret():
    base = {"DATA_DIR": "/srv/d", "EDGE_HTTP_PORT": "9001"}
    get, _ = _settings(**base)
    local = init.media_settings(get)
    assert 'MEDIA_PROXY_BASE="http://127.0.0.1:9001/secure/media"' in local and 'S3_REMOTE="mediacrypt:"' in local
    assert 'MEDIA_HMAC_SECRET_FILE="/srv/d/media/config/hmac.secret"' in local
    get, _ = _settings(**base, AUTH_MODE="domain", DOMAIN="bot.example.org")
    assert 'MEDIA_PROXY_BASE="https://bot.example.org/secure/media"' in init.media_settings(get)
    get, _ = _settings(**base, AUTH_MODE="domain", DOMAIN="bot.example.org", EDGE_TLS="off")
    assert 'MEDIA_PROXY_BASE="http://bot.example.org/secure/media"' in init.media_settings(get)
    get, _ = _settings(**base, MEDIA_PROXY_BASE="https://m.example.org/x/", MEDIA_REMOTE="other:")
    text = init.media_settings(get)
    assert 'MEDIA_PROXY_BASE="https://m.example.org/x"' in text and 'S3_REMOTE="other:"' in text


def test_whatsapp_keys_reach_the_importer_only():
    lines = {"WHATSAPP_DECRYPTION_KEY": "WHATSAPP_DECRYPTION_KEY=" + "ab" * 32,
             "WHATSAPP_DECRYPTION_KEY_15550100199": "WHATSAPP_DECRYPTION_KEY_15550100199=" + "cd" * 32,
             "WHATSAPP_DECRYPTION_KEY_EXTRA": "WHATSAPP_DECRYPTION_KEY_EXTRA=x", "TELEGRAM_BOT_TOKEN": "TELEGRAM_BOT_TOKEN=1:x",
             "ANTHROPIC_API_KEY": "ANTHROPIC_API_KEY=k"}
    assert init.scoped(lines, "whatsapp") == [lines["WHATSAPP_DECRYPTION_KEY"], lines["WHATSAPP_DECRYPTION_KEY_15550100199"]]
    for scope in init.SCOPES:
        if scope != "whatsapp":
            assert not any("WHATSAPP" in line for line in init.scoped(lines, scope, google_in_gateway=True)), scope
    readers = [n for n, s in SERVICES.items()
               if any("whatsapp.env" in (e["path"] if isinstance(e, dict) else e) for e in s.get("env_file", []))]
    assert readers == ["whatsapp-importer"]
    wa = SERVICES["whatsapp-importer"]
    assert wa["profiles"] == ["jobs"] and wa["cap_drop"] == ["ALL"] and wa["networks"] == ["egress"]
    assert not any("VAULT" in v or "docker.sock" in v or "PROJECT_ROOT" in v for v in wa["volumes"])
    # nothing else mounts the importer's sandbox except the uploader of its decrypted media
    holders = [n for n, s in SERVICES.items() if any("WHATSAPP_DATA_DIR" in str(v) for v in s.get("volumes", []))]
    assert sorted(holders) == ["media-upload", "whatsapp-importer"]


def test_backup_containers_have_no_docker_and_write_only_under_backups():
    b = SERVICES["backup"]
    assert b["profiles"] == ["jobs"] and b["cap_drop"] == ["ALL"] and b["networks"] == ["egress"] and "env_file" not in b
    writable = [v for v in b["volumes"] if not v.endswith(":ro")]
    assert writable == ["${DATA_DIR}/backups:${DATA_DIR}/backups"]
    assert "DOCKER_HOST" not in b["environment"]
    r = SERVICES["memgraph-restore"]
    assert r["profiles"] == ["jobs"] and r["network_mode"] == "none" and "networks" not in r
    assert r["image"] == SERVICES["memgraph"]["image"]                      # the same Memgraph as the live one
    assert r["volumes"] == ["${DATA_DIR}/backups/restore-test/memgraph-data:/var/lib/memgraph"]   # never the live graph
    assert r["cap_drop"] == ["ALL"] and r["user"] == SERVICES["memgraph"]["user"]


def test_the_graph_is_memgraph_and_nothing_else():
    """Neo4j was removed (2026-11): one graph database, every client pointed at it."""
    text = open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8").read()
    assert not re.search(r"neo4j[:/_-]|\bneo4j:", text.replace("NEO4J_", "")), "a Neo4j service, image or volume"
    mg = SERVICES["memgraph"]
    assert mg["image"].startswith("memgraph/memgraph:") and mg["user"] == "${PUID:-1000}:${PGID:-1000}"
    assert mg["cap_drop"] == ["ALL"] and mg["networks"] == ["graph"] and "ports" not in mg
    assert "--storage-properties-on-edges=true" in mg["command"]           # Graphiti's facts are edge properties
    assert all(v.startswith("${DATA_DIR") for v in mg["volumes"])         # made by stack-init as the user
    clients = [n for n, s in SERVICES.items() if "NEO4J_URI" in (s.get("environment") or {})]
    assert {"graphiti-mcp", "graph-tools", "graph-ui", "graphiti-feeder"} <= set(clients)
    for n in clients:
        assert SERVICES[n]["environment"]["NEO4J_URI"] == "bolt://memgraph:7687", n
    # the MCP server and the feeders run graphiti-core with the Memgraph driver patched in
    assert SERVICES["graphiti-mcp"]["build"]["context"] == "./graphiti/memgraph"
    for n in ("graphiti-mcp", "graphiti-feeder", "notes-feeder", "meetings-feeder", "gmail-feeder"):
        assert SERVICES[n]["image"] == "${IMAGE_PREFIX:-mybot}/graphiti-memgraph:${IMAGE_TAG:-latest}", n
