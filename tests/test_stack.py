# SPDX-License-Identifier: AGPL-3.0-only
"""The installable stack: template rendering, secret scoping, the gateway-config renderer, and
the hardening rules stack/compose.yml must keep (docs/PACKAGING.md §7)."""
import ast
import copy
import functools
import importlib.util
import json
import os
import re
import shutil
import subprocess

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
    "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN_HOME", "GOOGLE_DRIVE_READ_HOME",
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


def test_the_graph_gets_no_embedder_key():
    """The embedder is the stack's own service and takes no key: graphiti/config.yaml carries its
    placeholder, so no scope gets an embedder setting and none gets an embedding key."""
    lines = {**LINES, "EMBEDDING_API_KEY": "EMBEDDING_API_KEY=e k"}
    assert _keys(init.scoped(lines, "graph")) == ["OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY"]
    assert not any("EMBEDDER__" in l or l.startswith("EMBEDDING_") for scope in init.SCOPES
                   for l in init.scoped(lines, scope))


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


def test_openclaw_without_telegram_has_the_channel_off():
    cfg = oc.render(*_settings())                        # no TELEGRAM_OWNER_ID
    assert cfg["channels"]["telegram"]["enabled"] is False
    assert cfg["channels"]["telegram"]["allowFrom"] == []
    assert cfg["channels"]["telegram"]["groupAllowFrom"] == []


def test_the_suslik_gateway_is_trusted_only_when_its_module_is_on():
    assert oc.render(*_settings(TELEGRAM_OWNER_ID="7"))["gateway"]["trustedProxies"] == ["10.213.7.2"]
    on = oc.render(*_settings(TELEGRAM_OWNER_ID="7", MODULES="suslik"))["gateway"]["trustedProxies"]
    assert on == ["10.213.7.2", "10.213.7.162"]


def test_openclaw_rejects_bad_exec_mode():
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


def test_openclaw_gets_the_chosen_models_exactly_with_a_fallback_and_a_utility_model():
    # OpenClaw moves to `fallbacks` when the primary fails (a 403 for a model the key may not use
    # included); without it the run ended with "next=none". The ids go in as setup chose them.
    cfg = oc.render(*_settings(TELEGRAM_OWNER_ID="7", BOT_MODEL="openai/gpt-5.5",
                               BOT_FALLBACK_MODELS="openai/gpt-5.4", BOT_UTILITY_MODEL="openai/gpt-5.4-mini"))
    assert cfg["agents"]["defaults"]["model"] == {"primary": "openai/gpt-5.5", "fallbacks": ["openai/gpt-5.4"]}
    assert cfg["agents"]["defaults"]["utilityModel"] == "openai/gpt-5.4-mini"
    assert cfg["plugins"]["allow"].count("openai") == 1
    plain = oc.render(*_settings(TELEGRAM_OWNER_ID="7"))
    assert "fallbacks" not in plain["agents"]["defaults"]["model"] and "utilityModel" not in plain["agents"]["defaults"]
    # --update writes them when set and leaves an owner's own alone when not
    old = copy.deepcopy(plain)
    assert set(oc.update(old, cfg, _settings()[1])) == {
        "agents.defaults.model.primary", "agents.defaults.model.fallbacks", "agents.defaults.utilityModel",
        "plugins.allow", "plugins.entries.openai"}
    assert old["agents"]["defaults"]["model"]["fallbacks"] == ["openai/gpt-5.4"]
    owner = copy.deepcopy(plain)
    owner["agents"]["defaults"]["utilityModel"] = "anthropic/mine"
    oc.update(owner, plain, _settings()[1])
    assert owner["agents"]["defaults"]["utilityModel"] == "anthropic/mine"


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


class _ComposeLoader(yaml.SafeLoader):
    """Compose's merge tags (`!override`, `!reset`) read as their plain value."""


for _tag in ("!override", "!reset"):
    _ComposeLoader.add_constructor(_tag, lambda loader, node: (
        loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode)
        else loader.construct_mapping(node) if isinstance(node, yaml.MappingNode) else loader.construct_scalar(node)))


def _compose(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return yaml.load(f, Loader=_ComposeLoader)   # noqa: S506 (a SafeLoader)


STACK = _compose("stack/compose.yml")
SERVICES = STACK["services"]


def test_every_service_has_no_new_privileges():
    for name, svc in SERVICES.items():
        assert "no-new-privileges:true" in svc.get("security_opt", []), name


def test_only_the_two_proxies_publish_ports():
    assert {n for n, s in SERVICES.items() if s.get("ports")} == {"edge", "public-edge"}
    for port in SERVICES["edge"]["ports"]:
        assert port.startswith("${EDGE_BIND:-127.0.0.1}:"), port
    pub = SERVICES["public-edge"]
    assert pub["ports"] == ["${PUBLIC_HTTP_BIND:-80}:80", "${PUBLIC_HTTPS_BIND:-443}:443"]
    assert pub["profiles"] == ["public"] and set(pub["networks"]) == {"public", "desk-public"}
    assert pub["cap_drop"] == ["ALL"] and pub["cap_add"] == ["NET_BIND_SERVICE"]
    # the same Caddy as the other proxy, built with the rate limiter: its runtime is that proxy's image, by digest
    assert pub["image"] == "${IMAGE_PREFIX:-mybot}/public-edge:${IMAGE_TAG:-latest}"
    assert pub["build"] == {"context": "./stack/public-edge", "labels": {KEEP_LABEL: "true"}}
    df = open(os.path.join(ROOT, "stack", "public-edge", "Dockerfile"), encoding="utf-8").read()
    assert f"\nFROM {SERVICES['edge']['image']}\n" in df
    # and the builder is that Caddy's own release: a Caddy bump touches stack/public-edge/, which builds and tests the
    # edge image (tests/test_public_edge_live.py, `caddy validate` on the asker host's block included)
    runtime = re.fullmatch(r"caddy:([0-9.]+)@sha256:[0-9a-f]{64}", SERVICES["edge"]["image"])
    builder = rf"^FROM caddy:{re.escape(runtime[1]) if runtime else '-'}-builder@sha256:[0-9a-f]{{64}} AS build$"
    assert runtime and re.search(builder, df, re.M)
    # and the Caddy it compiles is that release too (go.mod's require, which main.go is built against)
    gomod = open(os.path.join(ROOT, "stack", "public-edge", "go.mod"), encoding="utf-8").read()
    assert re.findall(r"^\s*github\.com/caddyserver/caddy/v2 (v\S+)$", gomod, re.M) == [f"v{runtime[1]}"]
    assert pub["restart"] == "unless-stopped"
    assert STACK["networks"]["public"].get("internal") is not True


def _public(**kw):
    values = {"SUSLIK_PUBLIC_NAME": "203-0-113-7.sslip.io", "SUSLIK_FALLBACK_NAME": "203-0-113-7.nip.io",
              "PUBLIC_EDGE_MODE": "full", "SUSLIK_TLS": "acme", **kw}
    return init.public_caddyfile(values)


def test_public_caddyfile_serves_both_names():
    text = _public()
    sites = [l for l in text.splitlines() if l.endswith(" {") and not l.startswith(("\t", " ", "#"))]
    assert sites[0] == "203-0-113-7.sslip.io, 203-0-113-7.nip.io {"
    assert "reverse_proxy setup-status:8790" in text and "reverse_proxy suslik-gateway:8000" in text
    assert "flush_interval -1" in text and "max_size 4GB" in text and "admin off" in text
    for private in ("secrets-panel", "graph-ui", "openclaw-gateway", "couchdb", "media-proxy"):
        assert private not in text, private
    assert "{{" not in text
    setup = _public(PUBLIC_EDGE_MODE="setup")
    assert "suslik-gateway" not in setup and "respond 503" in setup and "setup-status:8790" in setup
    assert "{{" not in setup
    ext = _public(SUSLIK_TLS="external", SUSLIK_PUBLIC_NAME="suslik.tail1.ts.net", SUSLIK_FALLBACK_NAME="")
    assert "http://suslik.tail1.ts.net {" in ext.splitlines() and "{{" not in ext
    assert "nip.io" not in _public(SUSLIK_FALLBACK_NAME="")


def test_behind_a_tls_terminator_the_public_edge_passes_on_the_real_client_address():
    """SUSLIK_TLS=external: every request reaches Caddy from the same local hop (the terminator, the
    docker port-forward), so the gateway's per-address pairing limit would lock everyone out together.
    Caddy trusts X-Forwarded-For only from the one hop Docker's port forward comes from (the `public`
    network's gateway), never from any other private address, takes the rightmost address that is not
    that hop, and hands the gateway exactly that."""
    ext = _public(SUSLIK_TLS="external", SUSLIK_PUBLIC_NAME="suslik.tail1.ts.net", SUSLIK_FALLBACK_NAME="")
    lines = [l.strip() for l in ext.splitlines()]
    for want in ("trusted_proxies static 10.213.7.113/32", "client_ip_headers X-Forwarded-For",
                 "trusted_proxies_strict", "header_up X-Forwarded-For {client_ip}"):
        assert want in lines, want
    # global options, not a site's
    assert ext.index("trusted_proxies static") < ext.index("http://suslik.tail1.ts.net {")
    setup = _public(SUSLIK_TLS="external", SUSLIK_PUBLIC_NAME="suslik.tail1.ts.net", SUSLIK_FALLBACK_NAME="",
                    PUBLIC_EDGE_MODE="setup")
    assert "trusted_proxies static 10.213.7.113/32" in setup
    # no private range as a whole: a container or the host's own public address is not the terminator
    for text in (ext, setup):
        assert "private_ranges" not in text and [l for l in text.splitlines() if "trusted_proxies static" in l] == \
            ["\t\ttrusted_proxies static 10.213.7.113/32"]
    # the hop follows the installation's own stack range
    moved = _public(SUSLIK_TLS="external", SUSLIK_PUBLIC_NAME="suslik.tail1.ts.net", SUSLIK_FALLBACK_NAME="",
                    STACK_NET="10.77.3")
    assert "trusted_proxies static 10.77.3.113/32" in [l.strip() for l in moved.splitlines()]
    # straight from the internet (our own certificate) nobody's forwarded header is believed
    for mode in ("full", "setup"):
        acme = _public(PUBLIC_EDGE_MODE=mode)
        assert "trusted_proxies" not in acme and "client_ip_headers" not in acme and "header_up" not in acme


def _net(value):
    import ipaddress
    return ipaddress.ip_network(value.replace("${STACK_NET:-10.213.7}", "10.213.7"))


def _addr(value):
    import ipaddress
    return ipaddress.ip_address(value.replace("${STACK_NET:-10.213.7}", "10.213.7"))


def _members(name):
    """(services that take an automatic address on network `name`, the addresses pinned on it)."""
    auto, pinned = [], []
    for svc_name, svc in SERVICES.items():
        nets = svc.get("networks") or []
        if name not in nets:
            continue
        pin = (nets[name] or {}).get("ipv4_address") if isinstance(nets, dict) else None
        (pinned.append(_addr(pin)) if pin else auto.append(svc_name))
    return auto, pinned


def test_no_two_stack_networks_overlap_and_all_sit_in_stack_net():
    stack_net = _net("${STACK_NET:-10.213.7}.0/24")
    seen = {}
    for name, net in STACK["networks"].items():
        (cfg,) = net["ipam"]["config"]
        subnet = _net(cfg["subnet"])
        assert subnet.subnet_of(stack_net), name
        for other, theirs in seen.items():
            assert not subnet.overlaps(theirs), f"networks {name} and {other} overlap"
        seen[name] = subnet
        if "ip_range" in cfg:
            assert _net(cfg["ip_range"]).subnet_of(subnet), name
        for pin in _members(name)[1]:
            assert pin in subnet, f"{name}: pinned {pin} is outside {subnet}"


# Services the jobs and the installer start as one-off containers (`docker compose run`): link-people and the other
# graph jobs (graph-tools), the feeders' imports (scripts/memory-import.sh, extension-feed.sh), the backups and
# importers. Each such container takes one more automatic address on every network of its service.
ONE_OFF_SERVICES = ("graph-tools", "graphiti-feeder", "telegram-backup", "whatsapp-importer", "backup")
ONE_OFF_ROOM = 4


def test_networks_that_one_off_containers_join_have_room_for_them():
    """`docker compose run graph-tools` failed live with "no available IPv4 addresses" on network `suslik`, a /29 whose
    automatic range of four was taken by the services on it. Count, conservatively, the addresses Docker can hand out
    (never the subnet's first, last or gateway address, nor a pinned one) against the services plus ONE_OFF_ROOM."""
    nets = {n for s in ONE_OFF_SERVICES for n in (SERVICES[s].get("networks") or [])}
    assert {"graph", "suslik", "egress"} <= nets
    for name in sorted(nets):
        (cfg,) = STACK["networks"][name]["ipam"]["config"]
        subnet = _net(cfg["subnet"])
        pool = _net(cfg["ip_range"]) if "ip_range" in cfg else subnet
        gateway = _addr(cfg["gateway"]) if "gateway" in cfg else subnet.network_address + 1
        auto, pinned = _members(name)
        taken = {subnet.network_address, subnet.broadcast_address, gateway, *pinned}
        free = sum(1 for a in pool if a not in taken)
        assert free >= len(auto) + ONE_OFF_ROOM, f"network {name}: {free} automatic addresses for {len(auto)} services"
        assert all(p not in pool for p in pinned), f"network {name}: a pinned address inside its automatic range"


def test_the_trusted_hop_is_the_public_networks_gateway():
    """Docker gives a network its subnet's first host address as the gateway; the port forward enters from it."""
    assert STACK["networks"]["public"]["ipam"]["config"][0]["subnet"] == "${STACK_NET:-10.213.7}.112/29"
    assert init.edge_upstream("") == "10.213.7.113/32" and init.edge_upstream("192.168.40") == "192.168.40.113/32"
    for bad in ("10.213", "10.213.7.0", "10.213.x", "10.213.300", "10.213.7/24"):
        with pytest.raises(ValueError):
            init.edge_upstream(bad)


def test_public_profile_needs_the_module_and_a_name(tmp_path):
    name = "203-0-113-7.sslip.io"
    rc, out = _stack(tmp_path, {"MODULES": "suslik", "SUSLIK_PUBLIC_NAME": name}, "profiles")
    assert rc == 0 and "public" in out.split()
    for other in ({"MODULES": "suslik"}, {"MODULES": "auth", "SUSLIK_PUBLIC_NAME": name}):
        rc, out = _stack(tmp_path, other, "profiles")
        assert rc == 0 and "public" not in out.split(), other


def test_only_the_socket_proxy_holds_the_docker_socket_and_only_the_operators_reach_it():
    holders = [n for n, s in SERVICES.items() if any("docker.sock" in str(v) for v in s.get("volumes", []))]
    assert holders == ["docker-proxy"]
    proxy, sched = SERVICES["docker-proxy"], SERVICES["scheduler"]
    assert proxy["networks"] == ["control"] and "ports" not in proxy and proxy["read_only"] is True
    assert proxy["cap_drop"] == ["ALL"] and "group_add" not in sched
    assert STACK["networks"]["control"]["internal"] is True
    assert {n for n, s in SERVICES.items() if "control" in s.get("networks", [])} == {"scheduler", "docker-proxy", "selfadmin",
                                                                                   "suslik-connect"}
    assert sorted(sched["networks"]) == ["addonmail", "control", "egress"] and "ports" not in sched
    assert sched["environment"]["DOCKER_HOST"] == "tcp://docker-proxy:2375"
    # every directory the proxy may allow as a bind source is one it can see, read-only
    roots = re.findall(r"\$\{(?:[^{}]|\{[^{}]*\})*\}[^:$]*", proxy["environment"]["PROXY_BIND_ROOTS"])  # `:` inside ${...:-x} too
    assert roots == ["${PROJECT_ROOT}", BOT_HOME, "${VAULT_HOST_DIR}", "${DATA_DIR}",
                     "${SETUP_STATE_DIR:-/var/lib/suslik-setup}/paired.d"]
    for root in roots:
        assert f"{root}:{root}:ro" in proxy["volumes"]


# The assistant's home at its host path, for the services that run the checkout's scripts against it.
BOT_HOME = "${OPENCLAW_CONFIG_DIR:-${PROJECT_ROOT}/openclaw}"
CODE_IN_HOME = ("skills", "hooks", "bin")       # openclaw/ of the checkout: code, never the owner's data


def _sources(service: str, values: dict) -> dict:
    """container path -> (host path, mode) of a service's bind mounts under `values`."""
    out = {}
    for volume in SERVICES[service]["volumes"]:
        parts = _interpolate(volume, values).split(":")
        if parts[0].startswith(("/", "./")):
            out[parts[1]] = (os.path.normpath(os.path.join(values["PROJECT_ROOT"], parts[0])), (parts[2:] or ["rw"])[0])
    return out


@pytest.mark.parametrize("home", ["", "/srv/bot-home"])
def test_the_assistants_home_may_live_outside_the_checkout(home):
    """OPENCLAW_CONFIG_DIR is the assistant's home (its own data); unset, it is the checkout's openclaw/. Wherever it
    is, the gateway sees the checkout's skills, hooks and bin over it, the workspace and the login secrets follow it,
    the people registry is the home's, and every service that runs the checkout's scripts against the home has it
    at its host path (the backup and the Docker proxy read-only)."""
    values = {"PROJECT_ROOT": "/opt/suslik", "DATA_DIR": "/opt/data", "VAULT_HOST_DIR": "/opt/vault",
              "OPENCLAW_CONFIG_DIR": home}
    at = home or "/opt/suslik/openclaw"
    gw = _sources("openclaw-gateway", values)
    assert gw["/home/node/.openclaw"] == (at, "rw")
    assert gw["/home/node/.openclaw/workspace"] == (f"{at}/workspace", "rw")
    assert gw["/home/node/.config/openclaw"] == (f"{at}/.auth-secrets", "rw")
    for code in CODE_IN_HOME:      # read-only: the assistant never edits the code it runs
        assert gw[f"/home/node/.openclaw/{code}"] == (f"/opt/suslik/openclaw/{code}", "ro")
    # The installation's own skills: in its data (the home unless OWNER_SKILLS_DIR says otherwise), read-only too.
    assert gw["/home/node/.openclaw/owner-skills"] == (f"{at}/owner-skills", "ro")
    assert _sources("openclaw-gateway", {**values, "OWNER_SKILLS_DIR": "/srv/mine"})["/home/node/.openclaw/owner-skills"] == ("/srv/mine", "ro")
    assert _sources("openclaw-gateway", {**values, "OPENCLAW_WORKSPACE_DIR": "/w", "OPENCLAW_AUTH_PROFILE_SECRET_DIR": "/a"}
                    )["/home/node/.openclaw/workspace"] == ("/w", "rw")
    assert _sources("graph-tools", values)["/people-db"] == (f"{at}/people-registry", "rw")
    assert _sources("meeting-sync", values)["/people"] == (f"{at}/people-registry", "rw")
    for service, mode in (("scheduler", "rw"), ("suslik-connect", "rw"), ("selfadmin", "rw"), ("backup", "ro"),
                          ("docker-proxy", "ro")):
        assert _sources(service, values)[at] == (at, mode), service
        assert any(v.startswith(f"{BOT_HOME}:{BOT_HOME}") for v in SERVICES[service]["volumes"]), service
    # nothing else of the checkout's openclaw/ is mounted by its place in the checkout: the rest follows the setting
    for name, svc in SERVICES.items():
        for volume in svc.get("volumes", []):
            if isinstance(volume, str) and volume.startswith("./openclaw/"):
                assert volume.split("/")[2].split(":")[0] in CODE_IN_HOME, (name, volume)


def test_stack_init_makes_the_mount_points_of_the_code_in_a_home_kept_elsewhere(tmp_path, monkeypatch):
    """The checkout's skills, hooks and bin are mounted over the home's. In a home outside the checkout those mount
    points do not exist, Docker would make them as root, and the gateway could not write its own home."""
    root, home = str(tmp_path / "root"), str(tmp_path / "bot-home")
    os.makedirs(root)
    owners = {}
    monkeypatch.setattr(init.os, "getuid", lambda: 0)
    monkeypatch.setattr(init.os, "chown", lambda p, u, g: owners.__setitem__(os.path.normpath(p), (u, g)))
    lookup = {"PROJECT_ROOT": root, "DATA_DIR": str(tmp_path / "data"), "VAULT_HOST_DIR": str(tmp_path / "vault"),
              "OPENCLAW_CONFIG_DIR": home}.get
    with open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8") as f:
        made = init.make_openclaw_bind_dirs(f.read(), lookup, root, home, 1000, 1000)
    for rel in (*CODE_IN_HOME, "workspace", "people-registry", "state", ".auth-secrets"):
        path = os.path.join(home, rel)
        assert os.path.isdir(path) and path in made and owners[path] == (1000, 1000), rel
    assert not os.path.exists(os.path.join(root, "openclaw"))       # nothing of the owner's is made in the checkout


def _interpolate(text: str, values: dict) -> str:
    """Compose's ${VAR}, ${VAR:-default} and ${VAR:?message}, nested defaults included."""
    def one(m):
        name, op, rest = m.group(1), m.group(2) or "", m.group(3) or ""
        value = values.get(name, "")
        return value if value or op != ":-" else rest
    while True:
        new = re.sub(r"\$\{([A-Z_][A-Z0-9_]*)(?:(:-|:\?)((?:[^{}])*))?\}", one, text)
        if new == text:
            return text
        text = new


def test_the_proxy_may_create_every_network_of_the_stack_and_nothing_wider():
    """A module switched on from the apps may be the first to use a network (meeting notes: `edge`): the proxy creates
    it only inside PROXY_SUBNETS, which must hold every network stack/compose.yml defines."""
    proxy_mod = _load("dockerproxy_for_networks", "stack/dockerproxy/proxy.py")
    env = SERVICES["docker-proxy"]["environment"]
    assert env["PROXY_SUBNETS"] == "${STACK_NET:-10.213.7}.0/24"
    for net in ("10.213.7", "172.30.9"):
        policy = proxy_mod.Policy("mybot", ["/opt/suslik"], subnets=[_interpolate(env["PROXY_SUBNETS"], {"STACK_NET": net})])
        for name, spec in STACK["networks"].items():
            configs = [{k.capitalize() if k != "ip_range" else "IPRange": _interpolate(v, {"STACK_NET": net})
                        for k, v in c.items()} for c in spec["ipam"]["config"]]
            body = {"Name": f"mybot_{name}", "Driver": "bridge", "Internal": bool(spec.get("internal")),
                    "Labels": {"com.docker.compose.project": "mybot"}, "Options": spec.get("driver_opts") or {},
                    "IPAM": {"Driver": "default", "Config": configs}}
            assert policy.network_ok(body) == "", (net, name, policy.network_ok(body))


# Started by the installer (root, the real socket) and never recreated through the proxy: the proxy itself, and the
# setup page's status server, which reads and writes the whole setup state (codes, the result).
INSTALLER_ONLY = {"docker-proxy", "setup-status"}


@pytest.mark.parametrize("home", ["", "/srv/bot-home"])
def test_every_service_the_proxy_may_recreate_mounts_only_what_it_allows(home):
    """setup-e2e run 45757511009: a key change made the connector recreate suslik-gateway, and the proxy refused it,
    because its paired.d mount lay outside the proxy's roots. Every bind source of every other service, on a server
    the installer set up (scripts/installer.py fresh_settings), passes the proxy's own check. The same with the
    assistant's home kept outside the checkout (OPENCLAW_CONFIG_DIR)."""
    proxy_mod = _load("dockerproxy_for_stack", "stack/dockerproxy/proxy.py")
    installer = _load("installer_for_proxy_roots", "scripts/installer.py")
    values = {**installer.fresh_settings("/opt/suslik", "/opt/suslik-data", 1000, 1000, "999"),
              "STATE_DIR": "/opt/suslik/state", "OPENCLAW_CONFIG_DIR": home}
    env = SERVICES["docker-proxy"]["environment"]
    roots = _interpolate(env["PROXY_BIND_ROOTS"], values).split(":")      # as the proxy splits what compose made
    assert "/var/lib/suslik-setup/paired.d" in roots
    policy = proxy_mod.Policy("mybot", roots, realpath=lambda p: p)
    named = set(STACK.get("volumes") or {})
    checked = 0
    for name, svc in SERVICES.items():
        if name in INSTALLER_ONLY:
            continue
        for volume in svc.get("volumes", []):
            text = _interpolate(volume if isinstance(volume, str) else volume["source"], values)
            source = text.split(":")[0]
            if source in named:
                continue
            if source.startswith("./"):
                source = os.path.normpath(os.path.join(values["PROJECT_ROOT"], source))
            assert policy.bind_ok(source), (name, volume, source)
            checked += 1
    assert checked > 40


def test_browser_helper_shares_only_the_gateway_network_and_the_filler_script():
    helper = SERVICES["browser-helper"]
    assert helper["profiles"] == ["selfadmin"]
    assert helper["network_mode"] == "service:openclaw-gateway"
    assert helper["depends_on"]["openclaw-gateway"]["restart"] is True
    assert "browser-helper" in SERVICES["selfadmin"]["depends_on"]
    assert helper["image"] == SERVICES["docker-proxy"]["image"]
    assert helper["command"] == ["sleep", "infinity"]
    assert helper["user"] == "65534:65534" and helper["read_only"]
    assert helper["cap_drop"] == ["ALL"] and helper["logging"]["driver"] == "none"
    assert helper["mem_limit"] == helper["memswap_limit"] == "256m" and helper["pids_limit"] == 32
    assert helper["volumes"] == ["./selfadmin/cdpfill.py:/cdpfill.py:ro"]
    assert not set(helper).intersection({"pid", "ipc", "networks", "ports", "secrets", "env_file",
                                         "environment", "privileged", "cap_add", "devices"})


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
    assert sorted(side["networks"]) == ["addonmail", "contacts", "egress", "mcp"] and "ports" not in side
    assert side["environment"]["GOOGLE_ACTIONS_INVITES"] == "${GOOGLE_ACTIONS_INVITES:-off}"
    assert side["environment"]["GOOGLE_ACTIONS_SEND"] == "${GOOGLE_ACTIONS_SEND:-off}"
    assert SERVICES["openclaw-gateway"]["environment"]["GOOGLE_ACTIONS_SEND"] == "${GOOGLE_ACTIONS_SEND:-off}"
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
    assert {n for n, v in nets.items() if (v or {}).get("internal")} == {"mcp", "graph", "edge", "sync", "control", "suslik",
                                                                              "connect", "cx-sandbox", "modules", "contacts",
                                                                              "addonmail", "desk", "desk-public",
                                                                              "desk-core", "desk-llm"}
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
    assert members("modules") == set()        # the owner's modules and the proxy join it from their own file only
    # the Telegram backup reaches google-actions' contacts operations, and only those (google-actions/contacts.py)
    assert members("contacts") == {"google-actions", "telegram-backup"}
    assert SERVICES["google-actions"]["environment"]["GOOGLE_ACTIONS_CONTACTS_NET"] == \
        nets["contacts"]["ipam"]["config"][0]["subnet"]
    # the add-ons' trusted side reaches google-actions' add-on mail operations, and only those (google-actions/addonmail.py);
    # never the assistant, never a sandbox
    assert members("addonmail") == {"google-actions", "scheduler", "suslik-connect"}
    # by an alias on that network alone: plain google-actions can resolve to its egress address, which nobody reaches
    assert SERVICES["google-actions"]["networks"]["addonmail"]["aliases"] == ["google-actions.addonmail"]
    for name in ("scheduler", "suslik-connect"):
        assert SERVICES[name]["environment"]["ADDON_MAIL_URL"] == "http://google-actions.addonmail:8000"
    assert '"http://google-actions.addonmail:8000"' in open(os.path.join(ROOT, "scripts", "addons.py")).read()
    assert SERVICES["google-actions"]["environment"]["GOOGLE_ACTIONS_ADDON_NET"] == \
        nets["addonmail"]["ipam"]["config"][0]["subnet"]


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


EMBEDDERS = ("graphiti-mcp", "graph-tools", "graphiti-feeder", "notes-feeder", "meetings-feeder", "gmail-feeder",
             "connectors-feeder")


def test_no_service_has_an_embedder_setting():
    """The embedder is fixed (voyage-4-nano, 1024, the embedder service): a setting could only make
    one service embed differently from the vectors already stored."""
    for name, svc in SERVICES.items():
        env = svc.get("environment") or {}
        assert not [k for k in env if k.startswith("EMBEDDING_")], name
    with open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8") as f:
        assert "EMBEDDING_" not in f.read()


def test_graphiti_mcp_embeds_with_the_local_embedder_and_no_openai_key():
    with open(os.path.join(ROOT, "graphiti", "config.yaml"), encoding="utf-8") as f:
        text = f.read()
    emb = yaml.safe_load(text)["embedder"]
    assert emb["provider"] == "openai"                 # the server's client for any OpenAI-style endpoint
    assert emb["model"] == "voyage-4-nano" and emb["dimensions"] == 1024
    # a placeholder key, never OpenAI's: the server must start with no OPENAI_API_KEY at all
    assert emb["providers"]["openai"] == {"api_key": "local", "api_url": "http://embedder:8000/v1"}
    assert "EMBEDDING_" not in text and "text-embedding" not in text


def test_every_copy_of_the_embedder_agrees():
    """Five places carry the embedder (they ship in different images); a mismatch would put vectors of
    two models, or two sizes, in one index."""
    import re
    want = ("voyage-4-nano", 1024, "http://embedder:8000/v1")
    feeder = _load("feeder_embedding", "graphiti-feeder/embedding.py")
    assert (feeder.MODEL, feeder.DIMENSIONS, feeder.BASE_URL) == want
    src = open(os.path.join(ROOT, "graphiti", "memgraph", "graphiti_memgraph", "clients.py"), encoding="utf-8").read()
    assert re.search(r'EMBEDDER_MODEL = "voyage-4-nano"', src) and "DIMENSIONS = 1024" in src
    assert 'EMBEDDER_URL = "http://embedder:8000/v1"' in src
    tools = open(os.path.join(ROOT, "graph-tools", "engine.py"), encoding="utf-8").read()
    assert '_EMBEDDER = {"model": "voyage-4-nano", "dimensions": 1024, "base_url": "http://embedder:8000/v1"}' in tools
    reembed = _load("graph_reembed", "scripts/graph_reembed.py")
    assert (reembed.MODEL, reembed.DIMENSIONS) == want[:2]
    server = open(os.path.join(ROOT, "embedder", "server.py"), encoding="utf-8").read()
    assert 'SERVED = "voyage-4-nano"' in server and "DEFAULT_DIMENSIONS = 1024" in server


# ----------------------------------------------------------------------------- build or pull

def _stack(tmp_path, settings, *args):
    """scripts/stack with a stand-in for docker that prints what it was asked to run."""
    import subprocess
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    (fake / "docker").write_text('#!/bin/sh\n[ "$1 $2" = "compose version" ] && exit 0\n'
                                 # a compose whose `run` knows --pull (tests/test_stack_run_pull.py: one that does not)
                                 '[ "$*" = "compose run --help" ] && { echo "      --pull string   Pull image"; exit 0; }\n'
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
    assert rc == 0 and "PREFIX=mybot TAG=latest" in out and "--no-build" not in out and "--profile auth --profile embedder up -d" in out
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


def test_the_run_pull_callers_are_those_tests_test_stack_run_pull_runs():
    """tests/test_stack_run_pull.py runs each caller of `scripts/stack run` with --pull, as its source gives them."""
    from test_stack_run_pull import JOBS, LOGIN, REFRESH

    def src(rel):
        return open(os.path.join(ROOT, rel), encoding="utf-8").read()

    def quoted(args):
        return ", ".join(f'"{a}"' for a in args)
    assert f"run({quoted(REFRESH[0])}," in src("scripts/experimental.py")
    assert f'scripts/stack {" ".join(JOBS[0][:6])} "$LABEL=$name" "$@"' in src("scripts/circles-jobs.sh")
    assert f'stack({quoted(LOGIN[0][:6])}, login, LOGIN_SERVICE, {quoted(LOGIN[0][8:10])},' in src("scripts/installer.py")

def test_a_local_build_carries_no_timestamped_attestation(tmp_path):
    """The default provenance attestation holds the build's times, so every build of an unchanged checkout
    got a new image ID and a re-run of the installer (or `module add`) recreated every container built here."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "docker").write_text('#!/bin/sh\n[ "$1 $2" = "compose version" ] && exit 0\n'
                                             'echo "ATTEST=$BUILDX_NO_DEFAULT_ATTESTATIONS"\n', encoding="utf-8")
    (tmp_path / "bin" / "docker").chmod(0o755)
    import subprocess
    for layout in ("hardened", "legacy"):
        (tmp_path / "instance.env").write_text(f"STACK_LAYOUT={layout}\nMODULES=auth\n", encoding="utf-8")
        env = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "MYBOT_INSTANCE_ENV": str(tmp_path / "instance.env"),
               "HOME": str(tmp_path)}
        r = subprocess.run([os.path.join(ROOT, "scripts", "stack"), "build"], capture_output=True, text=True, env=env)
        assert r.returncode == 0 and r.stdout.strip() == "ATTEST=1", (layout, r.stdout, r.stderr)


KEEP_LABEL = "me.jagajaga.suslik.keep"


def test_every_own_image_carries_the_label_a_hosts_image_prune_keeps():
    """The jobs' images are `run`, never `up`: no container holds them between runs, so a host's nightly
    `docker image prune -a` takes them unless it skips this label (docs/INSTALL.md "Cleaning up images")."""
    own = lambda image: image.split("}/", 1)[1].split(":", 1)[0] if "IMAGE_PREFIX" in image else None  # noqa: E731
    built = {own(svc["image"]): svc for svc in SERVICES.values() if "build" in svc}
    for name, svc in built.items():
        assert svc["build"]["labels"] == {KEEP_LABEL: "true"}, name
    # every image of the stack's own that a service or a job uses is one of those builds
    used = {own(svc["image"]) for svc in SERVICES.values() if own(svc.get("image", ""))}
    assert used <= set(built) and {"backup", "telegram-backup", "whatsapp-importer", "scheduler",
                                   "graphiti-memgraph"} <= used
    # and the published ones carry it too (IMAGE_SOURCE=pull)
    workflow = open(os.path.join(ROOT, ".github", "workflows", "images.yml"), encoding="utf-8").read()
    assert f"{KEEP_LABEL}=true" in workflow.split("id: meta", 1)[1].split("- name:", 1)[0]
    doc = open(os.path.join(ROOT, "docs", "INSTALL.md"), encoding="utf-8").read()
    assert f'docker image prune -a -f --filter "label!={KEEP_LABEL}"' in doc


def _stack_tools(tmp_path, machine, names, sums=True):
    """The image stage scripts/stack chooses for telegram-backup's Go tools, in a checkout whose
    telegram-backup/prebuilt holds `names`, on a machine `uname -m` calls `machine`."""
    import shutil
    import subprocess
    root = tmp_path / "root"
    for d in ("scripts", "config", "telegram-backup/prebuilt"):
        (root / d).mkdir(parents=True, exist_ok=True)
    shutil.copy(os.path.join(ROOT, "scripts", "stack"), root / "scripts" / "stack")
    shutil.copy(os.path.join(ROOT, "config", "instance_settings.sh"), root / "config" / "instance_settings.sh")
    for n in names:
        (root / "telegram-backup" / "prebuilt" / n).write_text(n)
    if sums:
        (root / "telegram-backup" / "prebuilt" / "SHA256SUMS").write_text("".join(f"{'0' * 64}  {n}\n" for n in names))
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    (fake / "docker").write_text('#!/bin/sh\n[ "$1 $2" = "compose version" ] && exit 0\necho "STAGE=$TELEGRAM_TOOLS_STAGE"\n')
    (fake / "uname").write_text(f'#!/bin/sh\necho {machine}\n')
    for f in ("docker", "uname"):
        (fake / f).chmod(0o755)
    (tmp_path / "instance.env").write_text("STACK_LAYOUT=hardened\nMODULES=auth\n")
    env = {"PATH": f"{fake}:{os.environ['PATH']}", "MYBOT_INSTANCE_ENV": str(tmp_path / "instance.env"), "HOME": str(tmp_path)}
    r = subprocess.run([str(root / "scripts" / "stack"), "build", "telegram-backup"], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


TOOLS_AMD64 = ["getmedia-linux-amd64", "getcontacts-linux-amd64", "getchatmembers-linux-amd64", "tdl-linux-amd64"]


@pytest.mark.parametrize("machine,names,sums,stage", [
    ("x86_64", TOOLS_AMD64, True, "tools-prebuilt"),
    ("aarch64", [n.replace("amd64", "arm64") for n in TOOLS_AMD64], True, "tools-prebuilt"),
    ("aarch64", TOOLS_AMD64, True, "tools-compile"),                    # another architecture's
    ("x86_64", TOOLS_AMD64[:2], True, "tools-compile"),                 # one is missing
    ("x86_64", TOOLS_AMD64, False, "tools-compile"),                    # nothing to check them against
    ("x86_64", [], True, "tools-compile"),                              # a git checkout, a release without them
])
def test_telegram_backup_installs_the_prebuilt_tools_when_they_are_here(tmp_path, machine, names, sums, stage):
    """setup.sh fetches the release's Go tools into telegram-backup/prebuilt: with all of them for this machine the
    image installs them (stage tools-prebuilt, no compile, which holds about 3 GB of memory), else it compiles them."""
    assert _stack_tools(tmp_path, machine, names, sums) == f"STAGE={stage}"


def test_the_compose_file_and_the_dockerfile_take_the_stage_scripts_stack_chooses():
    svc = yaml.safe_load(open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8"))["services"]["telegram-backup"]
    assert svc["build"]["args"] == {"TOOLS_STAGE": "${TELEGRAM_TOOLS_STAGE:-tools-compile}"}
    text = open(os.path.join(ROOT, "telegram-backup", "Dockerfile"), encoding="utf-8").read()
    first_from = text.index("\nFROM ")
    assert "\nARG TOOLS_STAGE=tools-compile\n" in text[:first_from]          # global: a FROM may use it
    assert "\nFROM ${TOOLS_STAGE} AS tools\n" in text
    stages = re.findall(r"^FROM .* AS (tools-\w+)$", text, re.M)
    assert stages == ["tools-compile", "tools-prebuilt"]
    prebuilt = text[text.index(" AS tools-prebuilt\n"):text.index("\nFROM ${TOOLS_STAGE}")]
    assert "PREBUILT=/src/prebuilt /src/tools/build.sh /out" in prebuilt and "golang" not in prebuilt
    assert "COPY prebuilt/ /src/prebuilt/" in prebuilt and "COPY tools/build.sh /src/tools/build.sh" in prebuilt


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
    for n in ("graphiti-mcp", "graphiti-feeder", "notes-feeder", "meetings-feeder", "gmail-feeder", "connectors-feeder"):
        assert SERVICES[n]["image"] == "${IMAGE_PREFIX:-mybot}/graphiti-memgraph:${IMAGE_TAG:-latest}", n


# ----------------------------------------------------------------------------- the embedder

def test_the_embedder_service():
    svc = SERVICES["embedder"]
    assert svc["build"] == {"context": "./embedder"} or svc["build"]["context"] == "./embedder"
    assert svc["image"] == "${IMAGE_PREFIX:-mybot}/embedder:${IMAGE_TAG:-latest}"
    assert svc["profiles"] == ["embedder"] and "ports" not in svc
    assert svc["security_opt"] == ["no-new-privileges:true"] and svc["cap_drop"] == ["ALL"]
    assert svc["read_only"] is True and svc["mem_limit"] == "3g"
    # only on the internal graph network, where every service that embeds sits; never on egress
    assert svc["networks"] == ["graph"] and STACK["networks"]["graph"]["internal"] is True
    for name in EMBEDDERS:
        assert "graph" in SERVICES[name]["networks"], name
    assert "healthcheck" in svc or "HEALTHCHECK" in open(os.path.join(ROOT, "embedder", "Dockerfile")).read()
    # graphiti-mcp waits for it where there is one
    assert SERVICES["graphiti-mcp"]["depends_on"]["embedder"] == {"condition": "service_healthy", "required": False}


def test_the_embedder_starts_unless_the_machine_is_too_small(tmp_path):
    for settings in ({}, {"GRAPH_STATE": "on"}, {"GRAPH_STATE": "off-no-openai-key"}):
        rc, out = _stack(tmp_path, settings, "profiles")
        assert rc == 0 and "embedder" in out.split(), settings
    rc, out = _stack(tmp_path, {"GRAPH_STATE": "off-small-machine"}, "profiles")
    assert rc == 0 and "embedder" not in out.split()
    rc, out = _stack(tmp_path, {}, "up", "-d")
    assert rc == 0 and "--profile embedder" in out


# -- the Suslik server inside the stack (docs/modules/suslik.md) ------------------------------------

def test_the_suslik_gateway_sits_on_its_own_networks_and_publishes_nothing():
    svc = SERVICES["suslik-gateway"]
    assert svc["profiles"] == ["suslik"] and "ports" not in svc
    assert set(svc["networks"]) == {"suslik", "public", "connect", "desk"}
    assert svc["networks"]["suslik"]["ipv4_address"] == "${STACK_NET:-10.213.7}.162"
    assert STACK["networks"]["suslik"]["internal"] is True
    assert not STACK["networks"]["public"].get("internal")
    members = {n for n, s in SERVICES.items() if "suslik" in s.get("networks", [])}
    assert members == {"suslik-gateway", "openclaw-gateway", "graph-tools", "meeting-sync"}
    # its connector is on a network of the two alone: the assistant cannot reach it
    assert {n for n, s in SERVICES.items() if "connect" in s.get("networks", [])} == {"suslik-gateway", "suslik-connect"}
    assert STACK["networks"]["connect"]["internal"] is True
    con = SERVICES["suslik-connect"]
    assert con["profiles"] == ["suslik"] and "ports" not in con and con["cap_drop"] == ["ALL"]
    assert con["command"] == ["python3", "scripts/connector.py", "serve"] and con["environment"]["DOCKER_HOST"] == "tcp://docker-proxy:2375"
    assert not any("docker.sock" in v for v in con["volumes"])
    assert svc["environment"]["SUSLIK_CONNECT_URL"] == "http://suslik-connect:8001"
    for vol in svc["volumes"]:
        assert "secrets.env" not in vol and "docker.sock" not in vol
    assert "env_file" not in svc                                      # keys arrive as files in /keys
    assert svc["user"] == "${PUID:-1000}:${PGID:-1000}" and svc["mem_limit"] == "512m"
    assert svc["security_opt"] == ["no-new-privileges:true"]
    env = svc["environment"]
    assert env["SUSLIK_SETUP_PAIRED_FILE"] == "/setup-paired/paired" and _interpolate(env["SUSLIK_BASE_PATH"], {}) == ""
    assert env["SUSLIK_AI_PROVIDER"] == "${AI_PROVIDER:-}" and env["SUSLIK_GRAPH_STATE"] == "${GRAPH_STATE:-on}"


def test_the_gateway_is_configured_with_names_the_server_reads():
    src = open(os.path.join(ROOT, "suslik", "src", "config.js"), encoding="utf-8").read()
    names = list(SERVICES["suslik-gateway"]["environment"])
    for piece in OPTIONAL.get("suslik", {}).values():         # and the host pieces' (stack/optional/suslik)
        names += list(piece["services"]["suslik-gateway"].get("environment", {}))
    for name in names:
        # the meetings names are built from a prefix (meetingsEnv in config.js)
        stem = name[len("SUSLIK_MEETINGS_"):] if name.startswith("SUSLIK_MEETINGS_") else None
        assert re.search(rf"\b{name}\b", src) or (stem and re.search(rf"meetingsEnv\(env, '{stem}'\)", src)), name


# -- a host behind a front door of its own (docs/modules/suslik.md "Behind a front door of the host's own") ----------

# stack/optional/<profile>/<KEY>.yml: what scripts/stack adds while the profile is on and KEY is set.
OPTIONAL = {profile: {name[:-4]: _compose(f"stack/optional/{profile}/{name}")
                      for name in sorted(os.listdir(os.path.join(ROOT, "stack", "optional", profile)))}
            for profile in sorted(os.listdir(os.path.join(ROOT, "stack", "optional")))}
EXAMPLE_TEXT = open(os.path.join(ROOT, "config", "instance.example.env"), encoding="utf-8").read()
SUSLIK_DOC = open(os.path.join(ROOT, "docs", "modules", "suslik.md"), encoding="utf-8").read()

# Each host setting of the Suslik server and of meetings, and what the container gets with it unset: what the
# server's code (suslik/src/config.js) and the meetings service (suslik/meetings/server/app/config.py) do anyway.
GATEWAY_HOST_SETTINGS = {
    "SUSLIK_PUBLIC_ORIGIN": ("SUSLIK_PUBLIC_ORIGIN", "https://localhost"), "SUSLIK_BASE_PATH": ("SUSLIK_BASE_PATH", ""),
    "SUSLIK_TRUSTED_PROXIES": ("SUSLIK_TRUSTED_PROXIES", "public-edge"),
    "SUSLIK_OWNER_NAME": ("SUSLIK_OWNER_NAME", "Alex Example"),
    "AUTHELIA_URL": ("AUTHELIA_URL", ""), "AUTHELIA_HOST": ("AUTHELIA_HOST", ""),
    "AUTHELIA_ALLOWED_USERS": ("AUTHELIA_ALLOWED_USERS", ""), "SUSLIK_APP_CERT_SHA256": ("SUSLIK_APP_CERT_SHA256", ""),
    "SUSLIK_TELEGRAM_MIRROR": ("SUSLIK_TELEGRAM_MIRROR", ""), "SUSLIK_BOT_PORT": ("SUSLIK_BOT_PORT", "8002"),
    "SUSLIK_MAC_TOOLS_TOKEN_FILE": ("SUSLIK_MAC_TOOLS_TOKEN_FILE", ""),
    "SUSLIK_ELEVENLABS_KEY_FILE": ("SUSLIK_ELEVENLABS_KEY_FILE", ""), "SUSLIK_EMBEDDER_URL": ("SUSLIK_EMBEDDER_URL", ""),
    "SUSLIK_WORKSPACE_DIR": ("SUSLIK_WORKSPACE_DIR", ""),
    "SUSLIK_AGENT_WORKSPACE_DIR": ("SUSLIK_AGENT_WORKSPACE_DIR", "/home/node/.openclaw/workspace"),
    "SUSLIK_AGENT_VAULT_DIR": ("SUSLIK_AGENT_VAULT_DIR", "/vault"),
    "SUSLIK_SECRETS_PANEL_URL": ("SECRETS_PANEL_URL", ""),
    "SUSLIK_SECRETS_PANEL_TOKEN_FILE": ("SECRETS_PANEL_TOKEN_FILE", "/keys/secrets-panel.token"),
    "SUSLIK_SECRETS_PANEL_PUBLIC_URL": ("SECRETS_PANEL_PUBLIC_URL", ""),
    "SUSLIK_MEMORY_IMPORT_AI": ("SUSLIK_MEMORY_IMPORT_AI", ""), "SUSLIK_TRACE_EVENTS": ("SUSLIK_TRACE_EVENTS", "0"),
    "OPENCLAW_AGENT_ID": ("OPENCLAW_AGENT_ID", "main"),
}
MEETINGS_HOST_SETTINGS = {"MEETINGS_FIREFLIES_POLL_S": ("FIREFLIES_POLL_S", ""),
                          "MEETINGS_FIREFLIES_GRACE_MIN": ("FIREFLIES_GRACE_MIN", ""),
                          "MEETINGS_FIREFLIES_SINCE": ("FIREFLIES_SINCE", ""),
                          "MEETINGS_FIREFLIES_MAX_PER_POLL": ("FIREFLIES_MAX_PER_POLL", ""),
                          "MEETINGS_TELEGRAM_MAX_AGE_DAYS": ("TELEGRAM_MAX_AGE_DAYS", "")}


def _example_value(key):
    m = re.search(rf"^{key}=(.*)$", EXAMPLE_TEXT, re.M)
    return m and m.group(1)


@pytest.mark.parametrize("service,settings", [("suslik-gateway", GATEWAY_HOST_SETTINGS),
                                              ("meeting-sync", MEETINGS_HOST_SETTINGS)])
def test_each_host_setting_unset_gives_what_every_install_runs_with_and_set_reaches_the_service(service, settings):
    env = SERVICES[service]["environment"]
    for key, (name, unset) in settings.items():
        assert _interpolate(env[name], {"OWNER_NAME": "Alex Example"}) == unset, key
        assert _interpolate(env[name], {key: "/set/by/owner"}) == "/set/by/owner", key
        # documented, and empty in the example (a fresh install's instance.env starts from it)
        assert _example_value(key) == "", key
        assert f"`{key}`" in SUSLIK_DOC, key
    # the self-administration's SECRETS_PANEL_URL (the page it links to) never becomes the server's internal API
    assert _interpolate(SERVICES["suslik-gateway"]["environment"]["SECRETS_PANEL_URL"],
                        {"SECRETS_PANEL_URL": "https://bot.example.org/secure/secrets"}) == ""


def test_the_public_origin_follows_the_public_name_unless_the_host_names_its_own():
    env = SERVICES["suslik-gateway"]["environment"]
    assert _interpolate(env["SUSLIK_PUBLIC_ORIGIN"], {"SUSLIK_PUBLIC_NAME": "203-0-113-7.sslip.io"}) == \
        "https://203-0-113-7.sslip.io"
    assert _interpolate(env["SUSLIK_PUBLIC_ORIGIN"], {"SUSLIK_PUBLIC_NAME": "203-0-113-7.sslip.io",
                                                      "SUSLIK_PUBLIC_ORIGIN": "https://bot.example.org"}) == "https://bot.example.org"


def test_meetings_data_is_where_the_host_says_and_unset_stays_where_it_was():
    data, models = SERVICES["meeting-sync"]["volumes"][:2]
    assert _interpolate(data, {"MEETING_SYNC_DATA": "/srv/m"}) == "/srv/m/data:/data"
    assert _interpolate(models, {"MEETING_SYNC_DATA": "/srv/m"}) == "/srv/m/models:/models"
    assert _interpolate(data, {}) == "./state/meetings/data:/data"
    # a host whose MEETING_SYNC_DATA is the data folder itself (what the host jobs and the backup read)
    host = {"MEETING_SYNC_DATA": "/srv/m/data", "MEETINGS_DATA_HOST_DIR": "/srv/m/data",
            "MEETINGS_MODELS_HOST_DIR": "/srv/m/models"}
    assert (_interpolate(data, host), _interpolate(models, host)) == ("/srv/m/data:/data", "/srv/m/models:/models")
    for key in ("MEETINGS_DATA_HOST_DIR", "MEETINGS_MODELS_HOST_DIR"):
        assert _example_value(key) == "" and f"`{key}`" in SUSLIK_DOC, key


# SUSLIK_AUTH_NETWORK, the host's front-door network: per module, the services its front door proxies to, which join
# that network so the front door never joins one of the stack's (nothing would join it again after a reboot or a
# recreate). Not secrets-panel: it answers only the stack's own `edge`, and the first host's front door runs a
# `secrets-panel` of its own on that network, whose name the two would share.
FRONT_DOOR = {"suslik": {"suslik-gateway", "openclaw-gateway"}, "auth": {"graph-ui"}, "media": {"media-proxy"}}


def test_each_optional_piece_is_its_settings_and_touches_only_its_modules_service():
    assert set(OPTIONAL) == {"suslik", "meetings", "auth", "media", "selfadmin"}
    own = {"suslik": {"suslik-gateway"}, "meetings": {"meeting-sync"}, "selfadmin": {"selfadmin"}}
    for profile, pieces in OPTIONAL.items():
        assert pieces, profile
        for key, piece in pieces.items():
            if key == EXPERIMENTAL:
                continue                                  # a whole side instance: its own test below
            text = open(os.path.join(ROOT, "stack", "optional", profile, f"{key}.yml"), encoding="utf-8").read()
            front_door = key == "SUSLIK_AUTH_NETWORK"
            assert set(piece) <= {"services", "networks"}, key
            assert set(piece["services"]) == (FRONT_DOOR[profile] if front_door else own[profile]), (profile, key)
            for name, svc in piece["services"].items():
                # a module's own service, or a core one (no profile: always there) for the front door
                assert profile in SERVICES[name].get("profiles", [profile] if front_door else []), (key, name)
                assert set(svc) <= {"environment", "volumes", "networks", "ports"}, key
                if front_door:
                    assert svc == {"networks": {"front-door": {}}}, (profile, name)   # one more network, nothing else
                for port in svc.get("ports", []):
                    assert port.startswith("127.0.0.1:"), (key, port)            # loopback only, for the host's proxy
                for volume in svc.get("volumes", []):
                    assert "docker.sock" not in volume and "secrets" not in volume, (key, volume)
            # only ever added with its setting set, so it may require it
            assert f"${{{key}:?}}" in text and _example_value(key) == "" and f"`{key}`" in SUSLIK_DOC, key
            assert not re.findall(r"\$\{(?!" + key + r"[:}])[A-Z]", text.split("services:", 1)[1].replace(
                "${SUSLIK_FCM_DIR:-/fcm}", "")), key                          # no other setting decides it
            for net in piece.get("networks", {}).values():
                assert net["external"] is True, key                           # a network of the host's, never one made here


# The experimental instance beside a main one (docs/CHANNELS.md): one piece that makes the stack a side instance.
EXPERIMENTAL = "EXPERIMENTAL_OF_DATA_DIR"
EXPERIMENTAL_RUNS = {"memgraph", "graph-tools", "suslik-gateway"}


def test_an_experimental_instance_runs_three_services_and_reads_the_main_one_s_data_only_read_only():
    piece = OPTIONAL["suslik"][EXPERIMENTAL]
    text = open(os.path.join(ROOT, "stack", "optional", "suslik", f"{EXPERIMENTAL}.yml"), encoding="utf-8").read()
    svcs = piece["services"]
    # every service that would start with the module on (no profile, or one scripts/stack switches on with it) is
    # switched off by a profile nothing switches on, but the three; !override, so a profile it had does not stay
    would_start = {n for n, s in SERVICES.items() if not set(s.get("profiles", [])) - {"suslik", "embedder", "public"}}
    off = {n for n, s in svcs.items() if s.get("profiles") == ["experimental-off"]}
    # its own three, only ever started by `./install module login circles` and, for the app path, the front desk's start
    # (tests/test_front_desk_setup.py)
    set_up = off - set(SERVICES)
    assert set_up == {"circles-setup", "circles-login", "circles-enrol"}
    off -= set_up
    assert would_start - off == EXPERIMENTAL_RUNS and off <= set(SERVICES) and not off & EXPERIMENTAL_RUNS
    assert text.count('profiles: !override ["experimental-off"]') == 1
    for name in EXPERIMENTAL_RUNS:
        svc = svcs[name]
        for volume in svc.get("volumes", []):
            # the main instance's directories are read-only; what is written is this instance's own DATA_DIR
            if "EXPERIMENTAL_OF_" in volume:
                assert volume.endswith(":ro"), volume
            else:
                assert volume.startswith("${DATA_DIR:?}/") and not volume.endswith(":ro"), volume
        # caps without swap, and the kernel takes these first if the machine runs out of memory
        assert svc["oom_score_adj"] == 1000 and "cpus" in svc, name
        assert svc["memswap_limit"] == svc.get("mem_limit", SERVICES[name].get("mem_limit")), name
        for port in svc.get("ports", []):
            assert port.startswith("127.0.0.1:"), port
        assert "networks" not in svc, name                          # never a network of the main instance's
    # this Memgraph writes no durability file: the snapshot it loads is the main instance's, read-only
    flags = svcs["memgraph"]["command"]
    for flag in ("--storage-wal-enabled=false", "--storage-snapshot-interval-sec=0", "--storage-snapshot-on-exit=false",
                 "--data-recovery-on-startup=true"):
        assert flag in flags, flag
    assert svcs["memgraph"]["volumes"] == ["${EXPERIMENTAL_OF_DATA_DIR:?}/memgraph/data/snapshots:/var/lib/memgraph/snapshots:ro"]
    assert svcs["suslik-gateway"]["environment"]["SUSLIK_APP_CHANNEL"] == "experimental"
    # the gateway keeps no memory view of a copy, in memory or on disk (suslik/src/graphs.js)
    assert svcs["suslik-gateway"]["environment"]["GRAPH_READ_ONLY_COPY"] == "1"
    # the copy's gate (graph-tools/sealed_copy.py) and its pass: nothing is served until the sealed items are gone
    assert svcs["graph-tools"]["environment"]["GRAPH_READ_ONLY_COPY"] == "1"
    assert svcs["contour-seal"]["environment"]["GRAPH_READ_ONLY_COPY"] == "1"
    assert set(piece) == {"services", "x-off", "x-circles"} and f"`{EXPERIMENTAL}`" in SUSLIK_DOC and _example_value(EXPERIMENTAL) == ""



def _copy_start(tmp_path, entry):
    """The experimental Memgraph's entrypoint, run by sh with its paths under tmp_path and memgraph a stand-in."""
    script = entry[2].replace("$$", "$").replace("/var/lib/memgraph", str(tmp_path / "data"))
    script = script.replace("exec /usr/lib/memgraph/memgraph", "exec echo started")
    return subprocess.run([entry[0], entry[1], script, *entry[3:], "--a", "--b"], capture_output=True, text=True)


def _copy_start_problem(tmp_path, entry) -> str | None:
    """What is wrong with how this entrypoint starts the copy's Memgraph, or None."""
    data = tmp_path / "data"
    shutil.rmtree(data, ignore_errors=True)
    (data / "text_indices" / "episode_content").mkdir(parents=True)
    (data / "text_indices" / "episode_content" / "segment").write_text("a sealed text")
    (data / "snapshots").mkdir()
    out = _copy_start(tmp_path, entry)
    if out.returncode != 0 or out.stdout != "started --a --b\n":
        return f"it does not start Memgraph with its flags: {out}"
    if (data / "text_indices").exists() or not (data / "snapshots").is_dir():
        return "it starts without deleting the text indexes, or deletes more"
    if _copy_start(tmp_path, entry).returncode != 0:
        return "with nothing to delete it does not start"
    if os.geteuid() != 0:                       # root deletes what a read-only directory holds
        kept = data / "text_indices" / "episode_content"
        kept.mkdir(parents=True)
        (kept / "segment").write_text("a sealed text")
        kept.chmod(0o555)
        try:
            out = _copy_start(tmp_path, entry)
        finally:
            kept.chmod(0o755)
        if out.returncode == 0 or "started" in out.stdout:
            return "it starts over text indexes it could not delete"
    return None


def test_every_start_of_the_copy_s_memgraph_deletes_its_text_indexes_first(tmp_path):
    """A restart after a crash or a reboot (restart: unless-stopped) loads again without refresh-graph: its old
    text indexes may still hold the sealed texts, and those of the indexes the pass dropped are rebuilt. One it
    cannot delete starts no Memgraph."""
    entry = OPTIONAL["suslik"][EXPERIMENTAL]["services"]["memgraph"]["entrypoint"]
    assert entry[:2] == ["/bin/sh", "-c"] and entry[3:] == ["memgraph"]
    assert _copy_start_problem(tmp_path, entry) is None
    # mutants: no delete; a delete that may fail and starts anyway; the image's own entrypoint
    assert _copy_start_problem(tmp_path, [*entry[:2], entry[2].replace('rm -rf "$$d" && ', ""), *entry[3:]])
    assert _copy_start_problem(tmp_path, [*entry[:2], entry[2].replace(" && ", "; "), *entry[3:]]) or os.geteuid() == 0
    assert _copy_start_problem(tmp_path, ["/bin/sh", "-c", 'exec /usr/lib/memgraph/memgraph "$$@"', "memgraph"])


def test_the_labeller_and_the_sealer_read_the_vault_and_cannot_write_it():
    """Their raw-text units come from the owner's notes (docs/CIRCLES.md §5.3): mounted read-only, once, in both."""
    for name in ("contour-label", "contour-seal"):
        mounts = [v for v in SERVICES[name]["volumes"] if "VAULT_HOST_DIR" in v]
        assert len(mounts) == 1 and mounts[0].endswith(":/vault:ro"), (name, mounts)
        assert SERVICES[name]["environment"]["VAULT_DIR"] == "/vault", name

def test_the_front_door_reaches_its_upstreams_on_its_own_network_under_the_names_it_proxies_to():
    pieces = {p: OPTIONAL[p]["SUSLIK_AUTH_NETWORK"] for p in FRONT_DOOR}
    for profile, piece in pieces.items():
        # all of them the one network SUSLIK_AUTH_NETWORK names, under one key, never one of the stack's
        assert piece["networks"] == {"front-door": {"external": True, "name": "${SUSLIK_AUTH_NETWORK:?}"}}, profile
        for name in piece["services"]:
            assert "front-door" not in SERVICES[name].get("networks", {}), name
            # no alias: the front door asks for the service's own name (its Caddyfile's upstream)
            assert "aliases" not in str(piece["services"][name]), name
    joined = set().union(*FRONT_DOOR.values())
    assert "secrets-panel" not in joined and "edge" not in joined and "authelia" not in joined
    assert SERVICES["secrets-panel"]["environment"]["PANEL_TRUSTED_PROXY"] == "edge"
    assert "front-door" not in STACK["networks"]


def _all_networks(name):
    """A service's networks in the stack plus those every optional piece adds (each may be on at once)."""
    out = {}
    pieces = [SERVICES[name]] + [p["services"][name] for ps in OPTIONAL.values() for p in ps.values()
                                 if name in p.get("services", {})]
    for svc in pieces:
        nets = svc.get("networks") or {}
        for net, cfg in (nets.items() if isinstance(nets, dict) else ((n, None) for n in nets)):
            out.setdefault(net, set()).update((cfg or {}).get("aliases", []))
    return out


def test_who_calls_the_assistant_uses_a_name_that_resolves_only_on_its_intended_network():
    # OpenClaw trusts addresses (gateway.trustedProxies). A caller that shares several networks with it and asks for
    # a name all of them carry connects from whichever address the resolver picks: the Suslik server from its
    # front-door address (SUSLIK_AUTH_NETWORK, a new one on every recreate) instead of its pinned STACK_NET.162.
    target = "openclaw-gateway"
    gw = _all_networks(target)
    names_on = {net: {target} | aliases for net, aliases in gw.items()}
    every_name = set().union(*names_on.values())
    callers = {}
    for name, svc in SERVICES.items():
        env = svc.get("environment") or {}
        for value in (env.values() if isinstance(env, dict) else env):
            for host in re.findall(r"://([A-Za-z0-9_.-]+)", str(value)):
                if host in every_name and name != target:
                    callers.setdefault(name, set()).add(host)
    assert set(callers) == {"suslik-gateway"}, callers                    # a new caller: this guard covers it too
    for caller, hosts in callers.items():
        shared = set(_all_networks(caller)) & set(gw)
        for host in hosts:
            resolves = {net for net, names in names_on.items() if host in names}
            assert resolves & shared, (caller, host)                     # reachable at all
            if len(shared) > 1:
                assert len(resolves) == 1, (caller, host, sorted(resolves))
    assert callers["suslik-gateway"] == {"openclaw-gateway.suslik"}
    assert gw["suslik"] == {"openclaw-gateway.suslik"} and not any(gw[n] for n in gw if n != "suslik")
    assert "front-door" in set(_all_networks("suslik-gateway")) & set(gw)   # why the alias is needed


def test_scripts_stack_adds_an_optional_piece_only_with_its_module_on_and_its_setting_set(tmp_path):
    piece = lambda p, k: f"-f {ROOT}/stack/optional/{p}/{k}.yml"           # noqa: E731
    rc, out = _stack(tmp_path, {"MODULES": "suslik,meetings"}, "config")
    assert rc == 0 and "stack/optional" not in out                         # nothing set: the stack as it was
    on = {"MODULES": "suslik,meetings", "SUSLIK_AUTH_NETWORK": "auth-gateway_internal",
          "SUSLIK_FCM_KEY_HOST_FILE": "/srv/keys/fcm.json", "MEETINGS_HOST_PORT": "8792",
          "MEETINGS_TIMELINE_HOST_DIR": "/srv/timeline"}
    rc, out = _stack(tmp_path, on, "config")
    assert rc == 0
    for p, k in (("suslik", "SUSLIK_AUTH_NETWORK"), ("suslik", "SUSLIK_FCM_KEY_HOST_FILE"),
                 ("meetings", "MEETINGS_HOST_PORT"), ("meetings", "MEETINGS_TIMELINE_HOST_DIR")):
        assert piece(p, k) in out, k
    for p, k in (("suslik", "SUSLIK_TELEGRAM_BACKUP_HOST_DIR"), ("meetings", "MEETINGS_OWNER_VOICE_HOST_DIR")):
        assert piece(p, k) not in out, k
    # before the settings files and the profiles, with the other compose files
    assert out.index(piece("suslik", "SUSLIK_AUTH_NETWORK")) < out.index("--env-file") < out.index("--profile")
    # the front door's network for every module that is on: auth and media bring their panels to it
    rc, out = _stack(tmp_path, {**on, "MODULES": "auth,media,suslik"}, "config")
    assert rc == 0 and all(piece(p, "SUSLIK_AUTH_NETWORK") in out for p in ("suslik", "auth", "media"))
    rc, out = _stack(tmp_path, {**on, "MODULES": "auth,media,suslik", "SUSLIK_AUTH_NETWORK": ""}, "config")
    assert rc == 0 and "stack/optional" not in out.replace(piece("suslik", "SUSLIK_FCM_KEY_HOST_FILE"), "")
    # a module that is off, or a meetings server outside the stack, brings none of its pieces
    rc, out = _stack(tmp_path, {**on, "MODULES": "auth"}, "config")
    assert rc == 0 and "stack/optional" not in out.replace(piece("auth", "SUSLIK_AUTH_NETWORK"), "")
    rc, out = _stack(tmp_path, {**on, "MEETINGS_SERVER": "external"}, "config")
    assert rc == 0 and piece("suslik", "SUSLIK_AUTH_NETWORK") in out and "stack/optional/meetings" not in out


def test_gateway_keys_are_private_and_the_notify_token_is_shared(tmp_path):
    keys, copy = tmp_path / "keys", tmp_path / "oc" / "credentials" / "suslik-notify.token"
    changed = init.write_suslik_keys(str(keys), {"ANTHROPIC_API_KEY": "sk-ant-x", "OTHER": "no"}, str(copy))
    assert sorted(changed) == ["anthropic.key", "bot-notify.token"]
    assert (keys / "anthropic.key").read_text() == "sk-ant-x"
    assert oct((keys / "anthropic.key").stat().st_mode & 0o777) == "0o600"
    assert not (keys / "openai.key").exists() and not (keys / "other.key").exists()
    token = (keys / "bot-notify.token").read_text()
    assert len(token) == 64 and copy.read_text() == token
    connect = (keys / "connect.token").read_text()         # the connector's bearer: made once, restarts nothing
    assert len(connect) == 64 and connect != token
    assert oct((keys / "connect.token").stat().st_mode & 0o777) == "0o600"
    assert oct(copy.stat().st_mode & 0o777) == "0o600"
    assert init.write_suslik_keys(str(keys), {"ANTHROPIC_API_KEY": "sk-ant-x"}, str(copy)) == []
    assert (keys / "bot-notify.token").read_text() == token and (keys / "connect.token").read_text() == connect
    assert init.write_suslik_keys(str(keys), {"ANTHROPIC_API_KEY": "sk-ant-y", "UPLOAD_TOKEN": "u"}, str(copy)) == [
        "anthropic.key", "meetings.token"]
    assert init.GATEWAY_KEYS == {"ANTHROPIC_API_KEY": "anthropic.key", "OPENAI_API_KEY": "openai.key",
                                 "TELEGRAM_BOT_TOKEN": "telegram-bot.token", "UPLOAD_TOKEN": "meetings.token",
                                 "ELEVENLABS_API_KEY": "elevenlabs.key"}


def test_gateway_key_files_hold_the_values_not_the_env_lines(tmp_path):
    # The Suslik server sends a key file's content as the key: a file holding `OPENAI_API_KEY=sk-...` was
    # sent as "Bearer OPENAI_API_KEY=..." (401), and `ANTHROPIC_API_KEY=` (no key) made it try Anthropic.
    root, keys, copy = tmp_path / "root", tmp_path / "keys", tmp_path / "oc" / "notify.token"
    root.mkdir()
    (root / ".env").write_text("NEO4J_PASSWORD=pw\n")
    (root / "secrets.env").write_text('# keys\nANTHROPIC_API_KEY=\nOPENAI_API_KEY=sk-proj-abc\nUPLOAD_TOKEN="up"\n')
    values = init.env_values(str(root))
    assert values == {"NEO4J_PASSWORD": "pw", "ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "sk-proj-abc", "UPLOAD_TOKEN": "up"}
    keys.mkdir()
    (keys / "anthropic.key").write_text("ANTHROPIC_API_KEY=")          # what the earlier version left
    (keys / "telegram-bot.token").write_text("a token the owner put here")
    changed = init.write_suslik_keys(str(keys), values, str(copy))
    assert (keys / "openai.key").read_text() == "sk-proj-abc" and (keys / "meetings.token").read_text() == "up"
    assert not (keys / "anthropic.key").exists()                        # no key: no file, not a placeholder
    assert (keys / "telegram-bot.token").read_text() == "a token the owner put here"
    assert {"openai.key", "anthropic.key", "meetings.token"} <= set(changed)
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    assert "write_suslik_keys(os.path.join(data, \"suslik\", \"keys\"), env_values(ROOT)," in src


def test_the_paired_marker_directory_is_made_for_the_gateway(tmp_path):
    setup = tmp_path / "setup"
    assert init.make_paired_dir(str(setup), os.getuid(), os.getgid()) == str(setup / "paired.d")
    assert (setup / "paired.d").is_dir() and oct(setup.stat().st_mode & 0o777) == "0o700"
    assert init.make_paired_dir(str(setup), os.getuid(), os.getgid()) == str(setup / "paired.d")   # again: fine
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert init.make_paired_dir(str(blocker / "sub"), os.getuid(), os.getgid()) == ""
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    assert 'make_paired_dir(setup_dir, int(get("PUID")' in src       # main makes it when suslik is on


def test_every_openclaw_bind_source_exists_and_belongs_to_the_gateway_before_up(tmp_path, monkeypatch):
    """A fresh install: nothing of the assistant's tree exists. Docker would create each missing bind source
    as root and openclaw-gateway (uid 1000) crash-loops on `EPERM chmod .../state`; stack-init makes them all,
    as 1000, from stack/compose.yml itself."""
    root = str(tmp_path / "root")
    os.makedirs(root)
    env = {"PROJECT_ROOT": root, "DATA_DIR": str(tmp_path / "data"), "VAULT_HOST_DIR": str(tmp_path / "vault")}
    lookup = env.get
    owners = {}
    monkeypatch.setattr(init.os, "getuid", lambda: 0)
    monkeypatch.setattr(init.os, "chown", lambda p, u, g: owners.__setitem__(os.path.normpath(p), (u, g)))
    with open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8") as f:
        text = f.read()
    oc_dir = os.path.join(root, "openclaw")
    made = init.make_openclaw_bind_dirs(text, lookup, root, "openclaw", 1000, 1000)

    # Independently of stack-init's own reading of the file: every bind source compose has under the tree.
    sources = set()
    for svc in SERVICES.values():
        for vol in svc.get("volumes") or []:
            vol = vol if isinstance(vol, str) else vol.get("source", "")
            src = init.compose_expand(vol, lookup).split(":")[0]
            src = os.path.normpath(os.path.join(root, src))
            if src == oc_dir or src.startswith(oc_dir + os.sep):
                sources.add(src)
    for rel in ("state", "agents/main/agent", "proactive", ".auth-secrets", "media/inbound/suslik", "workspace"):
        assert os.path.join(oc_dir, rel) in sources                      # the ones the gateways need
    for src in sources:
        assert os.path.isdir(src), src
        assert owners.get(src) == (1000, 1000), src
        assert src in made
    assert oct(os.stat(os.path.join(oc_dir, ".auth-secrets")).st_mode & 0o777) == "0o700"
    assert oct(os.stat(os.path.join(oc_dir, "state")).st_mode & 0o777) == "0o700"
    assert oct(os.stat(os.path.join(oc_dir, "proactive")).st_mode & 0o777) == "0o755"
    for d in made:                                                     # parents it made too
        assert owners.get(d) == (1000, 1000), d
    assert not any(d.startswith(str(tmp_path / "data")) for d in made)  # only the assistant's tree

    # Again on an install Docker already broke: root-owned directories are handed over, nothing new made.
    owners.clear()
    monkeypatch.setattr(init.os, "stat", lambda p: os.stat_result((0o40755, 0, 0, 0, 0, 0, 0, 0, 0, 0)))
    assert init.make_openclaw_bind_dirs(text, lookup, root, "openclaw", 1000, 1000) == []
    assert all(owners.get(src) == (1000, 1000) for src in sources)


def test_stack_init_makes_the_openclaw_bind_sources_on_every_run():
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    main = src[src.index("def main("):]
    assert "make_openclaw_bind_dirs(" in main
    # after the --secrets early return (which must not create anything) but before anything else returns
    assert main.index("make_openclaw_bind_dirs(") > main.index('if "--secrets" in argv:')
    assert init.compose_expand("${A:-${B:-./x}}/y", {"B": "/b"}.get) == "/b/y"
    assert init.compose_expand("${A:-./x}", {"A": ""}.get) == "./x"
    assert init.compose_expand("${A:?set A}/z", {"A": "/a"}.get) == "/a/z"


def test_setup_status_is_read_only_and_unpublished():
    svc = SERVICES["setup-status"]
    assert svc["read_only"] is True
    assert "ports" not in svc
    assert svc["networks"] == ["public"]
    assert svc["profiles"] == ["public"]
    assert svc["cap_drop"] == ["ALL"]
    assert svc["image"] == SERVICES["docker-proxy"]["image"]


def test_setup_status_requires_no_variable_at_compose_time():
    text = json.dumps(SERVICES["setup-status"])
    assert "?" not in re.findall(r"\$\{[^}]*\}", text) and not re.search(r"\$\{[A-Z_]+:\?", text)


def test_root_services_without_capabilities_keep_their_data_out_of_the_hand_over():
    """A root container with every capability dropped is an ordinary "other" to a uid-1000 0700
    tree; the installer hands DATA_DIR to uid 1000, so such a service's writable data dir must be
    one it leaves to root (installer.ROOT_OWNED_DATA)."""
    ins = _load("installer_for_stack", "scripts/installer.py")

    def image_user(svc) -> str:
        """The USER its own image's Dockerfile ends on ("" for none, or an image built elsewhere)."""
        context = (svc.get("build") or {}).get("context") if isinstance(svc.get("build"), dict) else svc.get("build")
        path = os.path.join(ROOT, str(context or ""), "Dockerfile")
        if not context or not os.path.isfile(path):
            return ""
        users = re.findall(r"(?m)^USER\s+(\S+)", open(path, encoding="utf-8").read())
        return users[-1] if users else ""

    for name, svc in SERVICES.items():
        if "ALL" not in (svc.get("cap_drop") or []) or svc.get("user"):
            continue
        if image_user(svc) not in ("", "0", "root", "0:0"):
            continue                                    # not root: its image runs as a user (graph-ui: 1000)
        for vol in svc.get("volumes") or []:
            if isinstance(vol, str) and vol.startswith("${DATA_DIR") and not vol.endswith(":ro"):
                sub = vol.split(":", 1)[0].split("}", 1)[1].strip("/").split("/")[0]
                assert sub in ins.ROOT_OWNED_DATA, (name, vol)


def test_a_release_tarball_without_git_pulls_the_tag_of_its_version(tmp_path):
    """A server set up by setup.sh runs from the release tarball: no .git, a VERSION file. The tag of
    the stack's own images is then v<VERSION> (images.lock's digests are tagged with it)."""
    import shutil
    import subprocess
    tree = tmp_path / "suslik-1.2.3"
    (tree / "scripts").mkdir(parents=True)
    shutil.copy(os.path.join(ROOT, "scripts", "stack"), tree / "scripts" / "stack")
    shutil.copytree(os.path.join(ROOT, "config"), tree / "config")
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "MYBOT_INSTANCE_ENV": str(tmp_path / "instance.env")}
    (tmp_path / "instance.env").write_text("STACK_LAYOUT=hardened\nIMAGE_SOURCE=pull\nIMAGE_NAMESPACE=a/b\n")

    def name():
        r = subprocess.run([str(tree / "scripts" / "stack"), "image-name", "x"], capture_output=True, text=True, env=env)
        return r.returncode, r.stdout.strip()
    assert name() == (0, "ghcr.io/a/b/x:latest")                 # no VERSION: latest, as before
    (tree / "VERSION").write_text("1.2.3\n")
    assert name() == (0, "ghcr.io/a/b/x:v1.2.3")
    (tree / ".git").mkdir()                                       # a checkout: its tag, never VERSION
    assert name() == (0, "ghcr.io/a/b/x:latest")


def test_each_more_features_key_reaches_only_the_service_that_uses_it():
    """The setup page's optional keys (stack/setup/status.py FEATURE_KEYS) are useless unless a service
    reads them: flight search in the assistant, Fireflies in the meetings service, Google in its
    sidecar, the chat imports in their importers, DeepSeek in the graph's feeders."""
    lines = {k: f"{k}=v" for k in ("SERPAPI_KEY", "TRAVELPAYOUTS_TOKEN", "FIREFLIES_API_KEY", "ELEVENLABS_API_KEY",
                                   "DEEPSEEK_API_KEY", "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET",
                                   "WHATSAPP_DECRYPTION_KEY", "TG_API_ID", "TG_API_HASH")}
    where = {scope: set(_keys(init.scoped(lines, scope))) for scope in init.SCOPES}
    assert where["gateway"] == {"SERPAPI_KEY", "TRAVELPAYOUTS_TOKEN", "ELEVENLABS_API_KEY"}
    assert where["meetings"] == {"FIREFLIES_API_KEY", "ELEVENLABS_API_KEY"}
    assert where["graph"] == {"DEEPSEEK_API_KEY"}
    assert where["google"] == {"GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"}
    assert where["whatsapp"] == {"WHATSAPP_DECRYPTION_KEY"} and where["telegram"] == {"TG_API_ID", "TG_API_HASH"}
    assert not where["selfadmin"] and not where["graph-ui"]
    # read aloud: the Suslik server reads ElevenLabs from its own key file
    assert init.GATEWAY_KEYS["ELEVENLABS_API_KEY"] == "elevenlabs.key"


def test_stack_init_refuses_the_hosts_own_public_address_in_the_egress_proxy():
    """cx-egress must not connect to this host's public IP (spec §6 threat notes): known from an <ip>.sslip.io name."""
    ask = lambda **v: (lambda key, default="": v.get(key, default))      # noqa: E731
    got = init.egress_refuse(ask(SUSLIK_PUBLIC_NAME="mybot-203-0-113-7.sslip.io"), set())
    assert got == {"CX_EGRESS_REFUSE": "203.0.113.7/32"}
    assert init.egress_refuse(ask(SUSLIK_PUBLIC_NAME="mybot-203.0.113.7.nip.io"), set()) == got
    assert init.egress_refuse(ask(SUSLIK_PUBLIC_NAME="bot.example.org"), set()) == {}          # cannot tell: built-ins only
    assert init.egress_refuse(ask(SUSLIK_PUBLIC_NAME="mybot-999-0-113-7.sslip.io"), set()) == {}
    assert init.egress_refuse(ask(SUSLIK_PUBLIC_NAME="mybot-203-0-113-7.sslip.io", CX_EGRESS_REFUSE="1.2.3.4/32"), set()) == {}
    assert init.egress_refuse(ask(SUSLIK_PUBLIC_NAME="mybot-203-0-113-7.sslip.io"), {"CX_EGRESS_REFUSE"}) == {}


def test_stack_init_makes_the_connectors_directories_before_docker_does(tmp_path, monkeypatch):
    """The compose file binds `connectors` and `connectors/_registry`: missing, Docker makes them as root and the
    connector service cannot write registry.json. 700 and 755, handed to PUID when run as root."""
    state = str(tmp_path / "suslik")
    owners = {}
    monkeypatch.setattr(init.os, "getuid", lambda: 0)
    monkeypatch.setattr(init.os, "chown", lambda p, u, g: owners.__setitem__(os.path.normpath(p), (u, g)))
    made = init.make_connector_dirs(state, 1000, 1000)
    assert made == [os.path.join(state, "connectors"), os.path.join(state, "connectors", "_registry")]
    assert oct(os.stat(made[0]).st_mode & 0o777) == "0o700" and oct(os.stat(made[1]).st_mode & 0o777) == "0o755"
    assert all(owners[d] == (1000, 1000) for d in made)
    text = open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8").read()
    assert "suslik/connectors/_registry:/connectors:ro" in text
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    assert "make_connector_dirs(" in src[src.index("def main("):]


def test_the_state_directories_above_a_bind_belong_to_the_installation_not_root(tmp_path, monkeypatch):
    """graph-tools mounts connectors/_registry on every installation. Before this, an installation without the
    connector module had none of DATA_DIR/home/.local/state/suslik, Docker made the whole chain as root, and the
    scheduler (PUID) could not make its own directory there: PermissionError, restarting for ever. Every directory
    between DATA_DIR/home and the state directory is made, and as root handed over when it is root's."""
    home = tmp_path / "home"
    home.mkdir()
    state = home / ".local" / "state" / "suslik"
    owners = {}
    monkeypatch.setattr(init.os, "getuid", lambda: 0)
    monkeypatch.setattr(init.os, "chown", lambda p, u, g: owners.__setitem__(os.path.normpath(p), (u, g)))
    init.make_connector_dirs(str(state), 1000, 1000, home=str(home))
    chain = [home / ".local", home / ".local" / "state", state, state / "connectors", state / "connectors" / "_registry"]
    assert all(p.is_dir() for p in chain)
    assert all(owners[str(p)] == (1000, 1000) for p in chain), owners
    # a directory Docker already made as root on an earlier run is handed over too; another user's is left alone
    owners.clear()
    real_stat = init.os.stat
    monkeypatch.setattr(init.os, "stat", lambda p, *a, **k: type("S", (), {
        "st_uid": 0 if str(p).endswith("state") else 1000, "st_mode": real_stat(p).st_mode})())
    init.make_connector_dirs(str(state), 1000, 1000, home=str(home))
    assert str(home / ".local" / "state") in owners and str(home / ".local") not in owners
    with pytest.raises(ValueError):
        init.make_connector_dirs(str(tmp_path / "elsewhere"), 1000, 1000, home=str(home))
    # and main() calls it whatever the modules: outside the connector module's own block
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    body = src[src.index("def main("):]
    call = body.index("make_connector_dirs(")
    assert 'home=os.path.join(get("DATA_DIR"), "home")' in body[call:call + 300]
    assert body.rfind('if "suslik" in modules', 0, call) < body.rfind("    for d in (get(\"VAULT_HOST_DIR\")", 0, call)


def test_the_roster_lives_in_the_state_directory_and_an_old_one_moves_there_once(tmp_path, monkeypatch):
    """The people panel writes roster.json; it used to write it into the checkout (graphiti-feeder/). stack-init
    makes <state>/roster (the installation's, not root's), moves a roster left in the checkout there once, and
    never overwrites one already there. compose mounts that directory, not the checkout, wherever roster.json is
    read or written."""
    state, root = tmp_path / "state", tmp_path / "checkout"
    (root / "graphiti-feeder").mkdir(parents=True)
    old = root / "graphiti-feeder" / "roster.json"
    owners = {}
    monkeypatch.setattr(init.os, "getuid", lambda: 0)
    monkeypatch.setattr(init.os, "chown", lambda p, u, g: owners.__setitem__(os.path.basename(p), (u, g)))
    assert init.make_roster_dir(str(state), 1000, 1000, str(root)) == ""
    assert (state / "roster").is_dir() and owners["roster"] == (1000, 1000)
    old.write_text('{"1": {"canonical": "Ann Example"}}')
    assert init.make_roster_dir(str(state), 1000, 1000, str(root)).startswith("moved ")
    assert not old.exists() and json.loads((state / "roster" / "roster.json").read_text())["1"]
    assert owners["roster.json.tmp"] == (1000, 1000)
    old.write_text("{}")
    assert "left as it was" in init.make_roster_dir(str(state), 1000, 1000, str(root))
    assert old.exists() and json.loads((state / "roster" / "roster.json").read_text())["1"]
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    assert "make_roster_dir(" in src[src.index("def main("):]
    text = open(os.path.join(ROOT, "stack", "compose.yml"), encoding="utf-8").read()
    assert "graphiti-feeder:/roster" not in text
    assert text.count("${DATA_DIR}/home/.local/state/suslik/roster:/roster:ro") == 4
    assert text.count("${DATA_DIR}/home/.local/state/suslik/roster:/roster:rw") == 1


def _stack_profiles(tmp_path, **env):
    import subprocess
    settings = tmp_path / "instance.env"
    settings.write_text("")
    run_env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "MYBOT_INSTANCE_ENV": str(settings),
               "STATE_DIR": str(tmp_path / "state"), "STACK_LAYOUT": "hardened", **env}
    out = subprocess.run([os.path.join(ROOT, "scripts", "stack"), "profiles"], env=run_env,
                         capture_output=True, text=True, check=True).stdout
    return out.split()


def test_an_external_meetings_server_leaves_only_its_service_out(tmp_path):
    assert "meetings" in _stack_profiles(tmp_path, MODULES="auth,meetings")
    assert "meetings" in _stack_profiles(tmp_path, MODULES="auth,meetings", MEETINGS_SERVER="")
    outside = _stack_profiles(tmp_path, MODULES="auth,meetings,telegram", MEETINGS_SERVER="external")
    assert "meetings" not in outside
    assert {"auth", "telegram"} <= set(outside)


def test_meeting_notes_name_the_owner_as_the_install_does_unless_the_meetings_override_says_otherwise():
    env = SERVICES["meeting-sync"]["environment"]
    for key, name in (("MEETINGS_OWNER_NAME", "OWNER_NAME"), ("MEETINGS_OWNER_ALIASES", "OWNER_ALIASES")):
        assert _interpolate(env[name], {name: "Alex Example"}) == "Alex Example", key
        assert _interpolate(env[name], {name: "Alex Example", key: "Alex"}) == "Alex", key
        assert _example_value(key) == "" and f"`{key}`" in SUSLIK_DOC, key


def test_the_assistant_can_write_no_part_of_the_checkout():
    """Every bind mount of the assistant's gateway that comes from the checkout is read-only, its data folders
    aside: the assistant once edited a tracked skill in place, and its writable places are its home, workspace and
    vault (all data). The checkout is PROJECT_ROOT; a data folder may never sit inside it here."""
    values = {"PROJECT_ROOT": "/opt/suslik", "DATA_DIR": "/data", "VAULT_HOST_DIR": "/vault", "OPENCLAW_CONFIG_DIR": "/home-data"}
    writable = [(dest, src) for dest, (src, mode) in _sources("openclaw-gateway", values).items()
                if mode != "ro" and (src == "/opt/suslik" or src.startswith("/opt/suslik/"))]
    assert writable == []


def test_run_only_services_never_carry_a_healthcheck():
    """A feeder or a job is a one-off `run --rm`. The feeders' image is graphiti-mcp's, whose healthcheck asks a server
    on :8000 that a feeder never starts, so Docker and every health view called a working run "unhealthy" (2026-12).
    Every service that only runs (no restart policy, in the feeder or jobs profile) has its healthcheck disabled."""
    run_only = {n: s for n, s in SERVICES.items() if "restart" not in s and {"feeder", "jobs"} & set(s.get("profiles", []))}
    assert {"graphiti-feeder", "connectors-feeder", "whatsapp-feeder", "telegram-backup", "backup"} <= set(run_only)
    for name, svc in run_only.items():
        assert (svc.get("healthcheck") or {}).get("disable") is True, name


def test_a_new_media_store_goes_where_media_store_remote_says_and_an_old_one_is_kept(tmp_path):
    mdir = tmp_path / "media"
    (mdir / "config").mkdir(parents=True)
    (mdir / "config" / "rclone.conf").write_text("[suslik-media-s3]\ntype = s3\n")
    said = init.ensure_media_store(str(mdir), "suslik-media-s3:b-1/media", obscure=lambda v: "OBSCURED")
    text = (mdir / "config" / "rclone.conf").read_text()
    assert text.startswith("[suslik-media-s3]\ntype = s3\n\n") and "[mediacrypt]" in text
    assert "remote = suslik-media-s3:b-1/media\n" in text and "in the bucket" in said
    assert (mdir / "config" / "KEY-BACKUP.txt").exists()
    assert init.ensure_media_store(str(mdir), "other:x", obscure=lambda v: "X") == ""
    assert (mdir / "config" / "rclone.conf").read_text() == text            # its keys open what is stored
    disk = tmp_path / "disk"
    said = init.ensure_media_store(str(disk), "", obscure=lambda v: "OBSCURED")
    assert f"remote = {disk / 'store'}\n" in (disk / "config" / "rclone.conf").read_text()
    assert "on this server's disk" in said


def test_circles_directories_and_the_bearer_are_made_once_for_the_installation(tmp_path, monkeypatch):
    """docs/CIRCLES.md §4: one writer per directory, made before Docker makes them as root; the bearer between the
    gateway and graph-tools's /circles routes is made once and kept."""
    owners = {}
    monkeypatch.setattr(init.os, "getuid", lambda: 0)
    monkeypatch.setattr(init.os, "chown", lambda p, u, g: owners.__setitem__(os.path.normpath(p), (u, g)))
    made = init.make_circles_dirs(str(tmp_path), 1000, 1000)
    assert [os.path.relpath(d, tmp_path) for d in made] == [
        "circles", "circles/core", "circles/defs", "circles/labels", "circles/bearer",
        # phase 5 (§11): the keyring's own, each caller's socket directory, the sealed store, and the keyring as a reader
        "circles/keyring", "circles/keyring-sock", "circles/keyring-sock/graph-tools", "circles/keyring-sock/contour-seal",
        "circles/sealed", "circles/anchor", "circles/log", "circles/pub", "circles/pub/keyring", "circles/keys",
        "circles/keys/keyring", "circles/marks", "circles/marks/keyring",
        "circles/desk", "circles/desk/recovery"]
    # desk/recovery: the keyring mounts it, so without it here Docker would make it as root, and desk-core could not write
    # the blob of the first recovery rotation
    for private in ("keyring", "desk", "desk/recovery"):
        assert oct(os.stat(tmp_path / "circles" / private).st_mode & 0o777) == "0o700", private
    assert oct(os.stat(tmp_path / "circles" / "core").st_mode & 0o777) == "0o700"
    token = (tmp_path / "circles" / "bearer" / "token").read_text()
    assert len(token) == 64 and oct(os.stat(tmp_path / "circles" / "bearer" / "token").st_mode & 0o777) == "0o640"
    init.make_circles_dirs(str(tmp_path), 1000, 1000)
    assert (tmp_path / "circles" / "bearer" / "token").read_text() == token
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    assert "make_circles_dirs(" in src[src.index("def main("):]


def test_the_circles_bearer_exists_only_where_circles_is_on(tmp_path, monkeypatch):
    """graph-tools's /circles routes answer 404 without a token (graph-tools/server.py _circles_refused): with circles
    off stack-init writes none, and removes one left from when it was on; on, it is made once and kept, as before."""
    monkeypatch.setattr(init.os, "getuid", lambda: 1000)
    token = tmp_path / "circles" / "bearer" / "token"
    init.make_circles_dirs(str(tmp_path), 1000, 1000, bearer=False)
    assert (tmp_path / "circles" / "bearer").is_dir() and not token.exists()
    init.make_circles_dirs(str(tmp_path), 1000, 1000)
    kept = token.read_text()
    init.make_circles_dirs(str(tmp_path), 1000, 1000, bearer=True)
    assert token.read_text() == kept and len(kept) == 64
    init.make_circles_dirs(str(tmp_path), 1000, 1000, bearer=False)
    assert not token.exists()
    init.make_circles_dirs(str(tmp_path), 1000, 1000, bearer=False)
    of = lambda d: (lambda k, default="": d.get(k, default))  # noqa: E731
    assert not init.circles_bearer_wanted(of({}), {"suslik"})
    assert not init.circles_bearer_wanted(of({"COMPOSE_PROFILES": "experimental-circles"}), {"suslik"})
    assert not init.circles_bearer_wanted(of({"SUSLIK_TASK_PROFILES": "off", "SUSLIK_CIRCLES_DIR": ""}), {"suslik"})
    assert init.circles_bearer_wanted(of({}), {"suslik", "circles"})
    assert init.circles_bearer_wanted(of({"EXPERIMENTAL_OF_DATA_DIR": "/x", "COMPOSE_PROFILES": "a,experimental-circles"}),
                                      {"suslik"})
    assert init.circles_bearer_wanted(of({"SUSLIK_CIRCLES_DIR": "/circles"}), {"suslik"})
    assert init.circles_bearer_wanted(of({"SUSLIK_TASK_PROFILES": "on"}), {"suslik"})
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    main = src[src.index("def main("):]
    assert "bearer=circles_bearer_wanted(get, modules))" in main[:main.index("front_desk(get, modules)")]


def test_the_keyring_has_no_network_and_each_caller_reaches_only_its_own_socket():
    """docs/CIRCLES.md §11, §13: the keyring is network_mode none, read-only, hardened; only it mounts its keys; each
    caller mounts only its own socket directory, read-only; it is off unless SUSLIK_KEYRING=on."""
    kr = SERVICES["keyring"]
    assert kr["network_mode"] == "none" and "networks" not in kr and "ports" not in kr
    assert kr["read_only"] is True and kr["cap_drop"] == ["ALL"] and kr["profiles"] == ["feeder"]
    assert "no-new-privileges:true" in kr["security_opt"] and kr["mem_limit"]
    assert not [k for k in kr.get("environment", {}) if "KEY" in k and k.endswith("_FILE")]
    # of desk-core's own folder it sees the recovery blobs alone (a restore needs each code's salt), never circles.db
    assert [m for m in _mounts("keyring") if "/circles/desk" in m] == [
        "${DATA_DIR}/circles/desk/recovery:/circles/desk/recovery:ro"]
    for name in SERVICES:
        for m in _mounts(name):
            src = m.split(":")[0]
            if src.endswith("/circles/keyring") or "/circles/keyring/" in src:
                assert name == "keyring", f"{name} mounts the keyring's own directory"
            if "/circles/keyring-sock" in src and name != "keyring":
                caller = src.rstrip("/").split("/")[-1]
                assert m.endswith(":ro") and caller in (name, "graph-tools" if name == "graph-tools" else name), m
    assert not [m for m in _mounts("openclaw-gateway") if "keyring" in m]
    seal = SERVICES["contour-seal"]
    assert set(seal["networks"]) == {"graph"} and seal["profiles"] == ["feeder"] and seal["read_only"] is True
    exp = open(os.path.join(ROOT, "scripts", "experimental.py"), encoding="utf-8").read()
    assert "scripts/stack up -d --no-build --no-deps keyring" in exp and "SUSLIK_KEYRING=on" in exp


def test_stack_init_makes_the_circles_directories_alone(tmp_path, monkeypatch):
    vals = {"STACK_LAYOUT": "hardened", "DATA_DIR": str(tmp_path)}
    monkeypatch.setattr(init.settings, "get", lambda k, d="": vals.get(k, d))
    monkeypatch.setattr(init.settings, "get_list", lambda k: [])
    monkeypatch.setattr(init, "write_private", lambda p, *a, **k: p.startswith(str(tmp_path)) or pytest.fail(p))
    (tmp_path / "circles" / "anchor").mkdir(parents=True)
    (tmp_path / "circles" / "anchor").chmod(0o711)
    real, changed = os.chmod, []
    monkeypatch.setattr(init.os, "chmod", lambda p, m: (changed.append(os.path.relpath(p, tmp_path)), real(p, m)))
    assert init.main(["--circles-dirs"]) == 0
    assert os.listdir(tmp_path) == ["circles"] and not (tmp_path / "circles" / "bearer" / "token").exists()
    assert (tmp_path / "circles" / "desk" / "recovery").is_dir() and "circles/desk/recovery" in changed
    # what was there is left alone: another user's (Docker made it) would refuse the chmod and stop the ship
    monkeypatch.setattr(init, "make_circles_dirs", lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "no", "x")))
    assert init.main(["--circles-dirs"]) == 1                                    # one line, no traceback
    assert "circles/anchor" not in changed and oct((tmp_path / "circles" / "anchor").stat().st_mode & 0o777) == "0o711"


def test_task_profiles_are_one_setting_for_the_gateway_the_assistant_and_graph_tools():
    for name in ("suslik-gateway", "openclaw-gateway", "graph-tools"):
        assert SERVICES[name]["environment"]["SUSLIK_TASK_PROFILES"] == "${SUSLIK_TASK_PROFILES:-}", name


def test_the_gateway_knows_whether_this_instance_runs_the_keyring():
    """"Locked away" is offered on a contour only where the keyring runs (suslik/src/contours.js)."""
    assert SERVICES["suslik-gateway"]["environment"]["SUSLIK_KEYRING"] == "${SUSLIK_KEYRING:-}"


def _mounts(svc):
    return [v if isinstance(v, str) else f"{v.get('source')}:{v.get('target')}" for v in SERVICES[svc].get("volumes") or []]


def test_circles_one_writer_per_directory_and_the_assistant_sees_none_of_it():
    """The gateway writes core/ and defs/; contour-label writes labels/; graph-tools only reads; the assistant mounts
    no circles directory and holds no bearer (docs/CIRCLES.md §4, §5.6)."""
    writes = {}
    for name in SERVICES:
        for m in _mounts(name):
            if "/circles/" in m.split(":")[0] and not m.endswith(":ro"):
                writes.setdefault(m.split(":")[0].split("/circles/")[1], set()).add(name)
    phase1 = {"core": {"suslik-gateway"}, "defs": {"suslik-gateway"}, "labels": {"contour-label"},
              "sealed": {"contour-seal"}, "pub/keyring": {"keyring"}, "keys/keyring": {"keyring"},
              "keyring": {"keyring"}, "keyring-sock": {"keyring"}, "marks/keyring": {"keyring"}}
    assert {k: v for k, v in writes.items() if k in phase1} == phase1
    # the front desk's: one writer each (test_the_front_desk_has_one_writer_per_directory)
    assert all(len(v) == 1 for v in writes.values()), writes
    assert not [m for m in _mounts("openclaw-gateway") if "circles" in m]
    assert all(m.endswith(":ro") for m in _mounts("graph-tools") if "circles" in m)
    lab = SERVICES["contour-label"]
    assert set(lab["networks"]) == {"graph", "egress"} and lab["profiles"] == ["feeder"]
    assert lab["read_only"] is True and lab["cap_drop"] == ["ALL"] and "ports" not in lab


# -- circles: the front desk (the circles design, jagajaga/suslik#94, §4, §13, §16.2) -----------------------------------

DESK_SERVICES = ("desk-gate", "desk-core", "desk-llm", "desk-llm-proxy", "desk-egress", "day-signer")
DESK_JOBS = ("desk-export",)


def _desk_nets(name):
    nets = SERVICES[name].get("networks") or {}
    return set(nets) if isinstance(nets, (dict, list)) else set()


def test_desk_llm_mounts_only_its_two_bearers_has_one_network_and_writes_nothing():
    llm = SERVICES["desk-llm"]
    # the files llm.py's SETTINGS reads under DESK_LLM_KEYS: core.bearer (desk-core's) and proxy.bearer (its own)
    assert llm["volumes"] == ["${DATA_DIR}/circles/keys/desk-core-desk-llm/bearer:/keys/core.bearer:ro",
                              "${DATA_DIR}/circles/keys/desk-llm-desk-llm-proxy/bearer:/keys/proxy.bearer:ro"]
    assert llm["environment"]["DESK_LLM_KEYS"] == "/keys"
    assert _desk_nets("desk-llm") == {"desk-llm"} and llm["user"] == "65534:65534"
    assert "env_file" not in llm and not any(k in llm["environment"] for k in ("NEO4J_PASSWORD", "DESK_LLM_API_KEY"))
    # nobody, with the installation's group, which is what reads its bearers (0640 in a 0750 directory)
    assert llm["group_add"] == ["${PGID:-1000}"]
    assert init.GROUP_READABLE_BEARERS == ("desk-core-desk-llm", "desk-llm-desk-llm-proxy")
    # each reaches desk-llm and the one service on its other end, and no other service, read-only
    for bearer, other in (("desk-core-desk-llm", "desk-core"), ("desk-llm-desk-llm-proxy", "desk-llm-proxy")):
        holders = sorted(n for n in SERVICES if any(f"/keys/{bearer}" in m for m in _mounts(n)))
        assert holders == sorted(["desk-llm", other]), bearer
        assert all(m.endswith(":ro") for n in holders for m in _mounts(n) if f"/keys/{bearer}" in m), bearer


# Each front-desk entry point's SETTINGS table (frontdesk/core.py, llm.py, llmproxy.py; #140) is everything it reads:
# the environment and the files under it. Its compose service gives exactly those settings, and mounts every file the
# table reads at the path the table names, from the bearer the other end of that link reads.
DESK_ENTRY_POINTS = {"desk-core": "core", "desk-llm": "llm", "desk-llm-proxy": "llmproxy"}
# what the system reads, not the entry point: the owner's zone for desk-core's day boundaries
DESK_SYSTEM_ENV = {"desk-core": {"TZ"}}
NET_VALUES = {"STACK_NET": "10.213.7"}


def _entry_settings(module: str) -> dict:
    """An entry point's SETTINGS, read from its source (its imports need the image's packages)."""
    path = os.path.join(ROOT, "frontdesk", f"{module}.py")
    assert os.path.exists(path), f"frontdesk/{module}.py is missing: it comes with #140 (feat/circles-core)"
    tree = ast.parse(open(path, encoding="utf-8").read())
    found = [ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
             and [getattr(t, "id", "") for t in n.targets] == ["SETTINGS"]]
    assert len(found) == 1, module
    return found[0]


def _container_file(svc: str, path: str) -> str | None:
    """The host source (C/ for ${DATA_DIR}/circles/) of the file a container of `svc` reads at `path`, or None."""
    best = None
    for v in SERVICES[svc].get("volumes") or []:
        src, target = v.split(":")[:2]
        if (path == target or path.startswith(target.rstrip("/") + "/")) and (best is None or len(target) > len(best[1])):
            best = (src, target, v.endswith(":ro"))
    if best is None:
        return None
    src, target, ro = best
    assert ro, f"{svc} mounts {target} writable, and reads a bearer under it"
    return (src + path[len(target):]).replace("${DATA_DIR}/circles/", "C/")


def _listen(value: str) -> tuple[str, str]:
    host, _, port = _interpolate(value, NET_VALUES).rpartition(":")
    return host, port


def test_the_front_desk_services_give_their_entry_points_exactly_their_settings():
    files = {}
    for svc, module in DESK_ENTRY_POINTS.items():
        table, s = _entry_settings(module), SERVICES[svc]
        env = dict(s.get("environment") or {})
        assert s["command"] == [f"/app/{module}.py"], svc
        assert s["healthcheck"]["test"] == ["CMD", "python3", f"/app/{module}.py", "--check"], svc
        # nothing the table does not list, and every setting it requires (the model key comes from its scope file)
        assert set(env) - DESK_SYSTEM_ENV.get(svc, set()) <= set(table["env"]), (svc, set(env) - set(table["env"]))
        given = set(env) | ({k for k in init.SCOPES["desk-llm"]} if s.get("env_file") else set())
        missing = {k for k, e in table["env"].items() if e["required"] and k not in given}
        assert not missing, (svc, missing)
        # each listener on one of the service's own addresses, never a wildcard
        own = {_interpolate(n["ipv4_address"], NET_VALUES) for n in s["networks"].values()}
        for k in (k for k in env if k.endswith("_LISTEN")):
            host, port = _listen(env[k])
            assert host in own and port.isdigit(), (svc, k, env[k])
        # every file the table reads when its setting is given: mounted read-only, from a bearer stack-init makes
        for key, f in table["files"].items():
            if f["when"] not in env:
                continue
            under = env.get(f["under"]) or table["env"][f["under"]]["default"]
            src = _container_file(svc, f"{under.rstrip('/')}/{f['path']}")
            assert src is not None, (svc, key, f"{under}/{f['path']}")
            assert re.fullmatch(r"C/keys/[a-z-]+(/bearer)?", src) and src.split("/")[2] in (
                *init.CIRCLES_BEARERS, *init.FEDERATION_BEARERS), (svc, src)
            files[(svc, key)] = src.removesuffix("/bearer")
    # the two ends of each link read one bearer, and each address a client is given is its server's listener
    core, llm, proxy = (SERVICES[n]["environment"] for n in ("desk-core", "desk-llm", "desk-llm-proxy"))
    assert files[("desk-core", "llm_bearer")] == files[("desk-llm", "core_bearer")] == "C/keys/desk-core-desk-llm"
    assert files[("desk-llm", "proxy_bearer")] == files[("desk-llm-proxy", "llm_bearer")] \
        == "C/keys/desk-llm-desk-llm-proxy"
    assert files[("desk-core", "gateway_bearer")] == "C/keys/suslik-gateway-desk-core"   # stack-init's desk-core.token
    gate = SERVICES["desk-gate"]["environment"]
    assert files[("desk-core", "gate_bearer")] == "C/keys/desk-gate-desk-core"
    assert _container_file("desk-gate", gate["DESK_CORE_BEARER_FILE"]) == "C/keys/desk-gate-desk-core/bearer"
    assert _interpolate(gate["DESK_CORE_URL"], NET_VALUES) == "http://" + _interpolate(core["DESK_GATE_LISTEN"], NET_VALUES)
    assert _interpolate(core["DESK_LLM_URL"], NET_VALUES) == "http://" + _interpolate(llm["LLM_LISTEN"], NET_VALUES)
    assert _interpolate(llm["PROXY_URL"], NET_VALUES) == "http://" + _interpolate(proxy["PROXY_LISTEN"], NET_VALUES)
    egress = SERVICES["desk-egress"]
    assert files[("desk-llm-proxy", "egress_bearer")] == "C/keys/desk-llm-proxy-desk-egress"
    assert "${DATA_DIR}/circles/keys/desk-llm-proxy-desk-egress:/bearers/desk-llm-proxy:ro" in egress["volumes"]
    host, port = _listen(proxy["DESK_EGRESS"])
    listen = re.search(r"--listen (\S+)", egress["command"][-1]).group(1)
    addrs, _, eport = _interpolate(listen, NET_VALUES).rpartition(":")
    assert host in addrs.split(",") and port == eport
    assert host == _interpolate(egress["networks"]["desk-llm"]["ipv4_address"], NET_VALUES)
    # the gateway's bearer is the one stack-init copies to the gateway's desk-core.token
    assert 'if b == "suslik-gateway-desk-core":' in open(os.path.join(ROOT, "scripts", "stack-init.py"),
                                                          encoding="utf-8").read()


def test_desk_llm_proxy_holds_the_only_model_key_of_the_front_desk():
    readers = [n for n, s in SERVICES.items()
               if any("desk-llm.env" in (e["path"] if isinstance(e, dict) else e) for e in s.get("env_file", []))]
    assert readers == ["desk-llm-proxy"]
    assert init.SCOPES["desk-llm"] == ["DESK_LLM_API_KEY"] and init.SCOPE_SERVICES["desk-llm"] == ["desk-llm-proxy"]
    for name in DESK_SERVICES + DESK_JOBS:
        if name != "desk-llm-proxy":
            assert "env_file" not in SERVICES[name], name
    assert "DESK_LLM_API_KEY" not in open(os.path.join(ROOT, "secrets.template.env"), encoding="utf-8").read()
    assert not any("DESK_LLM_API_KEY" in keys for scope, keys in init.SCOPES.items() if scope != "desk-llm")



def test_no_service_but_desk_llm_proxy_names_the_model_key_anywhere():
    """The model key reaches desk-llm-proxy alone, through its own env file: no other service, in compose or any
    optional overlay, may name DESK_LLM_API_KEY or that file anywhere (environment, env_file, command, labels,
    healthcheck), nor may a top-level extension that services merge in."""
    def named(obj) -> bool:
        text = json.dumps(obj)
        return "DESK_LLM_API_KEY" in text or "desk-llm.env" in text
    places = [("stack/compose.yml", STACK)]
    places += [(f"{m}/{n}", o) for m, files in OPTIONAL.items() for n, o in files.items()]
    for where, doc in places:
        for name, svc in (doc.get("services") or {}).items():
            assert name == "desk-llm-proxy" or not named(svc), (where, name)
        assert not named({k: v for k, v in doc.items() if k.startswith("x-")}), where

def test_the_model_key_is_written_only_to_desk_llm_proxys_own_file(tmp_path):
    """DESK_LLM_API_KEY, set in the host's secrets.env (`./install secret`), lands in secrets/desk-llm.env alone, mode
    600 as every scope file, and in no other scope's file (docs/CIRCLES.md §13: read only by desk-llm-proxy)."""
    (tmp_path / "secrets.env").write_text("ANTHROPIC_API_KEY=a\nDESK_LLM_API_KEY=sk-invented-0000\n")
    state = str(tmp_path / "state")
    init.write_secret_scopes(state, False, root=str(tmp_path), modules=frozenset({"suslik", "circles"}))
    d = os.path.join(state, "secrets")
    with open(os.path.join(d, "desk-llm.env"), encoding="utf-8") as f:
        assert f.read() == "DESK_LLM_API_KEY=sk-invented-0000\n"
    modes = {n: os.stat(os.path.join(d, n)).st_mode & 0o777 for n in os.listdir(d) if n.endswith(".env")}
    assert modes["desk-llm.env"] == 0o600 and set(modes.values()) == {0o600}
    for n in modes:
        if n != "desk-llm.env":
            with open(os.path.join(d, n), encoding="utf-8") as f:
                assert "sk-invented-0000" not in f.read(), n


def _plant_env_file(svc):
    return lambda mp: mp.setitem(SERVICES[svc], "env_file", [{"path": "${STATE_DIR:-./state}/secrets/desk-llm.env"}])


@pytest.mark.parametrize("what, plant, guard", [
    ("desk-core reads the key's file", _plant_env_file("desk-core"), "proxy"),
    ("the gateway reads the key's file", _plant_env_file("suslik-gateway"), "proxy"),
    ("desk-llm is given the key", lambda mp: mp.setitem(SERVICES["desk-llm"], "environment",
                                                        {**SERVICES["desk-llm"]["environment"],
                                                         "DESK_LLM_API_KEY": "${DESK_LLM_API_KEY}"}), "llm"),
    ("the gateway's scope takes the key", lambda mp: mp.setitem(init.SCOPES, "gateway",
                                                                [*init.SCOPES["gateway"], "DESK_LLM_API_KEY"]), "proxy"),
    ("another service reads the scope", lambda mp: mp.setitem(init.SCOPE_SERVICES, "desk-llm",
                                                              ["desk-llm-proxy", "desk-core"]), "proxy"),
    ("the scope file readable by others", lambda mp: mp.setattr(
        init, "write_private", functools.partial(init.write_private, mode=0o644)), "file"),
])
def test_the_model_key_guards_can_fail(monkeypatch, tmp_path, what, plant, guard):
    """Each guard of the model key's scope, broken in turn in memory, must then fail."""
    plant(monkeypatch)
    run = {"proxy": test_desk_llm_proxy_holds_the_only_model_key_of_the_front_desk,
           "llm": test_desk_llm_mounts_only_its_two_bearers_has_one_network_and_writes_nothing,
           "file": lambda: test_the_model_key_is_written_only_to_desk_llm_proxys_own_file(tmp_path)}[guard]
    with pytest.raises(AssertionError):
        run()


SUBSCRIPTION_WORDS = ("OPENCLAW_CONFIG_DIR", "EXPERIMENTAL_OF_ASSISTANT_DIR", "/oc-state", "OPENCLAW_DB", "graph-subcap",
                      "SUBSCRIPTION_CAP_STATE", "claude_subscription", "subscription_cap")


def test_of_the_front_desk_only_desk_llm_proxy_reads_the_owners_subscription():
    """The owner's Claude subscription token (in OpenClaw's state) and the cap every caller of it shares reach the front
    desk through desk-llm-proxy alone, the token read-only: no other desk service or job, in compose or the
    experimental overlay, mounts OpenClaw's state, the cap or their code, nor is told where they are."""
    overlay = OPTIONAL["suslik"][EXPERIMENTAL]["services"]
    for name in DESK_SERVICES + DESK_JOBS + ("desk-edge",):
        for svc in (SERVICES.get(name) or {}, overlay.get(name) or {}):
            text = json.dumps({k: svc.get(k) for k in ("volumes", "environment", "env_file", "command", "entrypoint")})
            assert name == "desk-llm-proxy" or not any(w in text for w in SUBSCRIPTION_WORDS), name
    proxy = SERVICES["desk-llm-proxy"]
    env = proxy["environment"]
    assert f"{OWNER_TOKEN}:/oc-state:ro" in proxy["volumes"] and env["OPENCLAW_DB"] == "/oc-state/openclaw.sqlite"
    assert "./data/graph-subcap:/subcap" in proxy["volumes"] and env["SUBSCRIPTION_CAP_STATE"] == "/subcap/state.json"
    # the settings llmproxy chooses by, as ./install writes them, and the hard stop every caller keeps
    assert env["AI_PROVIDER"] == "${AI_PROVIDER:-}" and env["GRAPH_LLM_PROVIDER"] == "${GRAPH_LLM_PROVIDER:-}"
    assert env["SUBSCRIPTION_HARD_STOP"] == STACK["x-subscription-env"]["SUBSCRIPTION_HARD_STOP"]
    # the feeders' own: the same database and the same cap, so a 429 one of them saw holds the desk too
    sub = STACK["x-subscription-env"]
    assert sub["OPENCLAW_DB"] == env["OPENCLAW_DB"] and sub["SUBSCRIPTION_CAP_STATE"] == env["SUBSCRIPTION_CAP_STATE"]


@pytest.mark.parametrize("what, plant", [
    ("desk-core mounts OpenClaw's state", lambda mp: mp.setitem(
        SERVICES["desk-core"], "volumes", [*SERVICES["desk-core"]["volumes"], f"{OWNER_TOKEN}:/oc-state:ro"])),
    ("desk-gate is told where the token is", lambda mp: mp.setitem(
        SERVICES["desk-gate"], "environment", {**SERVICES["desk-gate"]["environment"], "OPENCLAW_DB": "/x"})),
    ("desk-llm mounts the cap", lambda mp: mp.setitem(
        SERVICES["desk-llm"], "volumes", [*SERVICES["desk-llm"]["volumes"], "./data/graph-subcap:/subcap"])),
    ("the proxy may write OpenClaw's state", lambda mp: mp.setitem(
        SERVICES["desk-llm-proxy"], "volumes",
        [v.replace("/oc-state:ro", "/oc-state") for v in SERVICES["desk-llm-proxy"]["volumes"]])),
])
def test_the_subscription_guard_can_fail(monkeypatch, what, plant):
    plant(monkeypatch)
    with pytest.raises(AssertionError):
        test_of_the_front_desk_only_desk_llm_proxy_reads_the_owners_subscription()


def test_stack_init_makes_the_subscription_caps_directory_for_the_installations_user(tmp_path, monkeypatch):
    """desk-llm-proxy runs as the installation's user and writes the cap's state: stack-init makes its directory before
    Docker makes it as root, and as root hands over one Docker made; what is in it stays as it is."""
    d = tmp_path / "data" / "graph-subcap"
    monkeypatch.setattr(init.os, "getuid", lambda: 1000)
    assert init.make_subcap_dir(str(tmp_path), 1000, 1000) == str(d) and d.is_dir()
    chowned = []
    monkeypatch.setattr(init.os, "getuid", lambda: 0)
    monkeypatch.setattr(init.os, "chown", lambda p, u, g: chowned.append((p, u, g)))
    monkeypatch.setattr(init.os, "makedirs", lambda *a, **kw: None)
    for owner in (1001, 0):                                     # the user's own is left; one Docker made is handed over
        monkeypatch.setattr(init.os, "stat", lambda p, *a, o=owner, **kw: type("S", (), {"st_uid": o})())
        init.make_subcap_dir(str(tmp_path), 1001, 1002)
    assert chowned == [(str(d), 1001, 1002)]
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    for where in ("def main(", "def front_desk_alone("):
        body = src[src.index(where):]
        end = body.find("\ndef ")
        body = body[:end] if end > 0 else body
        assert "make_subcap_dir(ROOT," in body, where



# Every host-side source each front-desk service mounts, and whether read-only: C/ is ${DATA_DIR}/circles/. A mount
# that is not here fails, whatever its target (the review's mutant mounted the whole circles root at /data).
RO, RW = True, False
VAULT = "${VAULT_HOST_DIR:?set VAULT_HOST_DIR in config/instance.env}"
# OpenClaw's state, where the owner's Claude subscription token is: this installation's, or on an experimental instance
# (no assistant of its own) the main instance's, read-only
OWNER_TOKEN = "${EXPERIMENTAL_OF_ASSISTANT_DIR:-${OPENCLAW_CONFIG_DIR:-./openclaw}}/state"
DESK_MOUNT_SOURCES = {
    "desk-gate": {"C/anchor": RO, "C/log/approvers": RO, "C/log/askers": RO, "C/log/release": RO,
                  "C/release-head": RO, "C/days-head": RO, "C/pub": RO, "C/pub/desk-gate": RW, "C/keys/desk-gate": RW,
                  "C/keys/desk-gate-desk-core": RO, "C/keys/desk-gate-desk-egress": RO, "C/marks/desk-gate": RW,
                  "C/queue": RW},
    "desk-core": {"C/anchor": RO, "C/log": RW, "C/desk": RW, "C/devices": RW, "C/desk-open": RW, "C/check-in": RW,
                  "C/release": RO, "C/release-head": RO, "C/days": RO, "C/days-head": RO, "C/digest": RO,
                  "C/marks": RO, "C/pub": RO, "C/pub/desk-core": RW, "C/keys/desk-core": RW,
                  "C/keys/suslik-gateway-desk-core": RO, "C/keys/desk-gate-desk-core": RO,
                  "C/keys/desk-core-desk-llm": RO, "C/jobs": RO,
                  "C/keys/federation-local": RO, "C/keys/draft-check": RO},
    "desk-llm": {"C/keys/desk-core-desk-llm/bearer": RO, "C/keys/desk-llm-desk-llm-proxy/bearer": RO},
    "desk-llm-proxy": {"C/anchor": RO, "C/log/approvers": RO, "C/log/askers": RO, "C/log/release": RO, "C/pub": RO,
                       "C/days-head": RO, "C/release-head": RO,       # the drafter's row freshness: heads only
                       "C/pub/desk-llm-proxy": RW, "C/keys/desk-llm-proxy": RW, "C/keys/desk-llm-desk-llm-proxy": RO,
                       "C/keys/desk-llm-proxy-desk-egress": RO, "C/marks/desk-llm-proxy": RW, "C/llm-proxy": RW,
                       # the owner's Claude subscription: its code, OpenClaw's state and the shared cap (OWNER_TOKEN)
                       "./suslik/meetings/server/app/claude_subscription.py": RO,
                       "./graphiti-feeder/subscription_cap.py": RO, OWNER_TOKEN: RO, "./data/graph-subcap": RW},
    "desk-egress": {"./stack/cxegress/proxy.py": RO, "./selfadmin/domains.py": RO, "./connectors/engine": RO,
                    "./connectors/schema.json": RO, "C/keys/desk-gate-desk-egress": RO,
                    "C/keys/desk-llm-proxy-desk-egress": RO, "C/keys/desk-egress-federation": RO},
    "day-signer": {"C/anchor": RO, "C/log": RO, "C/labels": RO, "C/calendar": RO, "C/trips-found": RO,
                   "C/check-in/auto": RO,
                   "C/check-in/flags": RO, "C/check-in/hisdays": RO, "C/pub": RO, "C/pub/day-signer": RW, "C/keys/day-signer": RW,
                   "C/marks/day-signer": RW, "C/days": RW, "C/days-head": RW, "C/digest/horizon": RW,
                   "C/day-signer": RW},
    "desk-export": {VAULT: RO, "C/anchor": RO, "C/log": RO, "C/defs": RO, "C/labels": RO, "C/registry": RO, "C/pub": RO,
                    "C/pub/desk-export": RW, "C/keys/desk-export": RW, "C/marks/desk-export": RW, "C/release": RW,
                    "C/release-head": RW, "C/digest/export": RW, "C/desk-export": RW,
                    "./openclaw/skills/people-registry/people_names.py": RO, "./graph-tools/contours.py": RO},
    "desk-edge": {"./stack/public/asker-edge.Caddyfile": RO, "./stack/public/asker": RO},
}


def _desk_sources(volumes) -> dict:
    """{host source (C/ for ${DATA_DIR}/circles/): read-only} of short-syntax volumes; long syntax is refused."""
    out = {}
    for v in volumes or []:
        assert isinstance(v, str), f"long-syntax volume: {v}"
        m = re.fullmatch(r"(\$\{[^}]*\}[^:]*|[^:$]+):(/[^:]+)(?::(ro|rw))?", v)
        assert m, v
        src = m[1].replace("${DATA_DIR}/circles/", "C/")
        assert src not in out, f"mounted twice: {v}"
        out[src] = m[3] == "ro"
    return out


def test_every_front_desk_service_mounts_exactly_its_allowed_host_sources():
    """M2 of the review: each front-desk service and job, and the experimental instance's desk-edge, mounts exactly
    the host directories listed above, read-only where marked; the overlay adds none to them."""
    overlay = OPTIONAL["suslik"][EXPERIMENTAL]["services"]
    for name, want in DESK_MOUNT_SOURCES.items():
        svc = SERVICES.get(name) or overlay[name]
        assert _desk_sources(svc.get("volumes")) == want, name
        assert not {"volumes_from", "devices"} & set(svc), name
        if name in SERVICES:
            assert "volumes" not in (overlay.get(name) or {}), name


# What the frontdesk image must carry beside its modules (frontdesk/Dockerfile: COPY . /app, less .dockerignore):
# every file a module opens under its own directory, by the patterns the modules build.
FRONTDESK_SHIPS = ("vectors/digest_groups.json",     # core_decide, at import
                   "core_words.json",                # core_routes, genesis
                   "circle_parts.json",              # ticks, the circles answer's read-back
                   "prompts/*.txt",                  # llmproxy refuses to start without them
                   "lang/*.json",                    # render, canonical
                   "territories.json",               # render, his country's name in brackets
                   "unicode/ucd-*.json", "unicode/uri-schemes.json")    # canonical
# Code a module reaches outside frontdesk/ (two directories up from itself): how each service that runs it gets it.
# None: no service of the image runs that module (genesis runs on the host, in suslik-connect's image).
FRONTDESK_OUTSIDE = {"graph-tools/contours.py": ("graph-tools/contours.py", "/graph-tools/contours.py"),
                     "openclaw/skills/people-registry": ("openclaw/skills/people-registry/people_names.py",
                                                         "/people-registry/people_names.py"),
                     "scripts/qr_text.py": None,
                     # llmproxy on the owner's Claude subscription: the module every caller reads its token with, and
                     # the cap they share
                     "suslik/meetings/server/app/claude_subscription.py": (
                         "suslik/meetings/server/app/claude_subscription.py",
                         "/suslik/meetings/server/app/claude_subscription.py"),
                     "graphiti-feeder/subscription_cap.py": ("graphiti-feeder/subscription_cap.py",
                                                             "/graphiti-feeder/subscription_cap.py")}


def _frontdesk_paths() -> dict:
    """{(module, depth, pattern)}: each os.path.join over the module's own directory (depth 1) or its parent (depth
    2), read from the AST; a part that is not a constant is `*`, an f-string keeps its constant text."""
    import ast

    def from_file(node, depth):
        for _ in range(depth):
            if not (isinstance(node, ast.Call) and ast.unparse(node.func) == "os.path.dirname" and len(node.args) == 1):
                return False
            node = node.args[0]
        return any(isinstance(n, ast.Name) and n.id == "__file__" for n in ast.walk(node))

    def part(a):
        if isinstance(a, ast.Constant) and isinstance(a.value, str):
            return a.value
        if isinstance(a, ast.JoinedStr):
            return "".join(v.value if isinstance(v, ast.Constant) else "*" for v in a.values)
        return "*"

    found = set()
    fd = os.path.join(ROOT, "frontdesk")
    for f in sorted(os.listdir(fd)):
        if not f.endswith(".py"):
            continue
        tree = ast.parse(open(os.path.join(fd, f), encoding="utf-8").read())
        alias = {n.targets[0].id: d for n in ast.walk(tree) for d in (1, 2) if isinstance(n, ast.Assign)
                 and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name) and from_file(n.value, d)}
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Call) and ast.unparse(n.func) == "os.path.join" and n.args):
                continue
            base, depth = n.args[0], None
            for d in (1, 2):
                if from_file(base, d):
                    depth = d
            if isinstance(base, ast.Name) and base.id in alias:
                depth = alias[base.id]
            if isinstance(base, ast.Call) and ast.unparse(base.func) == "os.path.dirname" and base.args \
                    and isinstance(base.args[0], ast.Name) and base.args[0].id in alias:
                depth = alias[base.args[0].id] + 1
            if depth:
                found.add((f[:-3], depth, "/".join(part(a) for a in n.args[1:])))
    return found


def _dockerignored(rel: str, patterns: list[str]) -> bool:
    """Docker's .dockerignore over a path of the context: the last matching pattern wins, `!` re-includes, a pattern
    that matches a directory takes what is under it, `*` stays within one part and `**` crosses parts."""
    def rx(p):
        out, i = "", 0
        while i < len(p):
            if p.startswith("**", i):
                out, i = out + ".*", i + 2
            elif p[i] == "*":
                out, i = out + "[^/]*", i + 1
            elif p[i] == "?":
                out, i = out + "[^/]", i + 1
            else:
                out, i = out + re.escape(p[i]), i + 1
        return re.compile(out + "(/.*)?")
    ignored = False
    for p in patterns:
        neg = p.startswith("!")
        p = os.path.normpath(p[1:] if neg else p).lstrip("/")
        if rx(p).fullmatch(rel):
            ignored = not neg
    return ignored


def _frontdesk_closure(entry: str) -> set:
    """The frontdesk modules an entry point imports, transitively (from the AST)."""
    import ast
    fd = os.path.join(ROOT, "frontdesk")
    mods = {f[:-3] for f in os.listdir(fd) if f.endswith(".py")}
    seen, todo = set(), [entry]
    while todo:
        m = todo.pop()
        if m in seen or m not in mods:
            continue
        seen.add(m)
        for n in ast.walk(ast.parse(open(os.path.join(fd, m + ".py"), encoding="utf-8").read())):
            if isinstance(n, ast.Import):
                todo += [a.name.split(".")[0] for a in n.names]
            elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                todo.append(n.module.split(".")[0])
    return seen


def test_the_frontdesk_image_ships_every_file_its_modules_read():
    """1. .dockerignore leaves in every file FRONTDESK_SHIPS names. 2. Every path a module opens under its own
    directory is named there (found by AST; make_*.py are the generators that write them, in the checkout)."""
    ignore = [l.strip() for l in open(os.path.join(ROOT, "frontdesk", ".dockerignore"), encoding="utf-8")
              if l.strip() and not l.lstrip().startswith("#")]
    import glob
    for pattern in FRONTDESK_SHIPS:
        files = [os.path.relpath(f, os.path.join(ROOT, "frontdesk"))
                 for f in glob.glob(os.path.join(ROOT, "frontdesk", pattern))] or [pattern.replace("*", "x")]
        for rel in files:
            assert not _dockerignored(rel, ignore), rel
    opened = {(m, p) for m, d, p in _frontdesk_paths() if d == 1 and not m.startswith("make_")}
    assert opened and {p for _, p in opened} <= set(FRONTDESK_SHIPS), opened


# Outside code only one entry point's main() reaches, though other services import its module for other things
# (desk-core imports llmproxy for check_peer_proof): the owner's Claude subscription, desk-llm-proxy's alone.
FRONTDESK_ENTRY_ONLY = {"suslik/meetings/server/app/claude_subscription.py": "llmproxy",
                        "graphiti-feeder/subscription_cap.py": "llmproxy"}
# what reaches it, each name used only inside the next: the paths, the loader, the provider, the providers in their
# order (the subscription, then its fallback key), then main()
SUBSCRIPTION_CHAIN = ("SUBSCRIPTION_CODE", "subscription_code", "subscription_provider", "providers", "main")


def subscription_chain_breaks() -> list:
    """Where the chain SUBSCRIPTION_CHAIN leaks: a name of it used outside the next one in llmproxy, or at all in
    another frontdesk module."""
    import ast
    out = []
    fd = os.path.join(ROOT, "frontdesk")
    for f in sorted(os.listdir(fd)):
        if not f.endswith(".py"):
            continue
        tree = ast.parse(open(os.path.join(fd, f), encoding="utf-8").read())
        if f != "llmproxy.py":
            out += [(f, n.attr) for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr in SUBSCRIPTION_CHAIN[:-1]]
            continue
        owner = {}
        for fn in tree.body:
            for n in ast.walk(fn):
                if isinstance(n, ast.Name) and n.id in SUBSCRIPTION_CHAIN[:-1] and not isinstance(n.ctx, ast.Store):
                    owner.setdefault(n.id, set()).add(fn.name if isinstance(fn, ast.FunctionDef) else "<module>")
        for i, name in enumerate(SUBSCRIPTION_CHAIN[:-1]):
            if owner.get(name) != {SUBSCRIPTION_CHAIN[i + 1]}:
                out.append((f, name, sorted(owner.get(name, ()))))
    return out


def test_only_desk_llm_proxys_main_reaches_the_subscription_code():
    assert subscription_chain_breaks() == []
    assert set(FRONTDESK_ENTRY_ONLY) <= set(FRONTDESK_OUTSIDE)


def test_the_subscription_chain_guard_can_fail(monkeypatch, tmp_path):
    fd = tmp_path / "frontdesk"
    shutil.copytree(os.path.join(ROOT, "frontdesk"), fd, ignore=shutil.ignore_patterns("__pycache__", "prompts",
                                                                                         "vectors", "unicode"))
    src = (fd / "core_desk.py").read_text(encoding="utf-8")
    (fd / "core_desk.py").write_text(src + "\n\ndef _x():\n    import llmproxy as LP\n    return LP.subscription_code()\n",
                                     encoding="utf-8")
    monkeypatch.setitem(globals(), "ROOT", str(tmp_path))
    assert subscription_chain_breaks() == [("core_desk.py", "subscription_code")]
    (fd / "core_desk.py").write_text(src, encoding="utf-8")
    lp = (fd / "llmproxy.py").read_text(encoding="utf-8")
    (fd / "llmproxy.py").write_text(lp.replace("    def check(self, req)", "    def _y(self):\n        return "
                                               "subscription_code()\n\n    def check(self, req)"), encoding="utf-8")
    assert [b[1] for b in subscription_chain_breaks()] == ["subscription_code"]


def test_the_frontdesk_services_get_the_code_their_modules_reach_outside_frontdesk():
    """3. A module that reaches two directories up (outside the image's /app) needs that code from the checkout: each
    service whose entry point imports it mounts exactly that file, read-only, where the module looks; its third-party
    imports are in the image's requirements. And no service of the image runs a module marked host-only."""
    import ast
    import sys
    reach = {}
    for m, d, p in _frontdesk_paths():
        if d == 2:
            assert p in FRONTDESK_OUTSIDE, (m, p)
            reach.setdefault(m, set()).add(p)
    assert reach
    reqs = open(os.path.join(ROOT, "frontdesk", "requirements.in"), encoding="utf-8").read()
    image = "${IMAGE_PREFIX:-mybot}/frontdesk:${IMAGE_TAG:-latest}"
    users = {n: s for n, s in SERVICES.items() if s.get("image") == image}
    assert users
    for name, svc in users.items():
        entry = os.path.basename(svc["command"][0])[:-3]
        for m in _frontdesk_closure(entry) & set(reach):
            for p in reach[m]:
                if p in FRONTDESK_ENTRY_ONLY and FRONTDESK_ENTRY_ONLY[p] != entry:
                    continue                    # only that entry point's main() reaches it (checked below)
                assert FRONTDESK_OUTSIDE[p] is not None, (name, m, p)
                src, target = FRONTDESK_OUTSIDE[p]
                assert f"./{src}:{target}:ro" in svc.get("volumes", []), (name, m, src)
    # every import, also inside a function or under an `if`: export.py imports neo4j only where NEO4J_URI is set, which
    # is only in its container. One for a module of frontdesk/ itself needs no line in the requirements.
    entries = {os.path.basename(s["command"][0])[:-3] for s in users.values()}
    modules = set().union(*map(_frontdesk_closure, entries))
    outside = {os.path.basename(src)[:-3]: src for src, _ in filter(None, FRONTDESK_OUTSIDE.values())}
    lock = open(os.path.join(ROOT, "frontdesk", "requirements.txt"), encoding="utf-8").read()
    asked = set()
    for src in (*(f"frontdesk/{m}.py" for m in modules), *outside.values()):
        for n in ast.walk(ast.parse(open(os.path.join(ROOT, src), encoding="utf-8").read())):
            names = [a.name for a in n.names] if isinstance(n, ast.Import) else \
                [n.module] if isinstance(n, ast.ImportFrom) and n.module and not n.level else []
            for top in {x.split(".")[0] for x in names} - set(sys.stdlib_module_names) - modules - set(outside):
                if top not in ("babel",):                # lexicon's month names: optional, it degrades without
                    assert re.search(rf"^{re.escape(top)}==", reqs, re.M), (src, top)
                    assert re.search(rf"^{re.escape(top)}==", lock, re.M), (src, top)
                    asked.add(top)
    assert asked == {"anyascii", "cryptography", "neo4j"}

def test_desk_gate_mounts_no_store_of_owner_data():
    targets = [m.split(":")[1] for m in _mounts("desk-gate")]
    for never in ("/circles/core", "/circles/desk", "/circles/devices", "/circles/desk-open", "/circles/release",
                  "/circles/days", "/circles/log/changes", "/circles/log/content", "/circles/log", "/circles/check-in",
                  "/circles/check-out", "/circles/calendar", "/circles/labels"):
        assert never not in targets, never
    assert all(m.endswith(":ro") for m in _mounts("desk-gate") if "/log/" in m or "/anchor" in m)
    assert _desk_nets("desk-gate") == {"desk-public", "desk-core"}


def test_desk_gate_reads_its_core_bearer_and_nothing_of_core_s_read_write():
    """Review low on #131: desk-gate's bearer for desk-core, and every key directory but its own, read-only."""
    for m in _mounts("desk-gate"):
        if "/keys/" in m and "/keys/desk-gate:" not in m:
            assert m.endswith(":ro"), m
    assert "${DATA_DIR}/circles/keys/desk-gate-desk-core:/circles/keys/desk-gate-desk-core:ro" in _mounts("desk-gate")


def test_desk_egress_listens_on_its_two_stack_addresses_only():
    """Review low on #131: never 0.0.0.0 (that is the egress network too). Exactly its desk-public address, which
    desk-gate dials, and its desk-llm address, which desk-llm-proxy dials, on one port."""
    eg = SERVICES["desk-egress"]
    listen = re.search(r"--listen (\S+)", eg["command"][2]).group(1)
    hosts, port = listen.rsplit(":", 1)
    hosts = hosts.split(",")
    assert "0.0.0.0" not in listen and len(hosts) == 2
    nets = eg["networks"]
    assert hosts == [nets["desk-public"]["ipv4_address"], nets["desk-llm"]["ipv4_address"]]
    assert SERVICES["desk-gate"]["environment"]["DESK_EGRESS"] == f"{hosts[0]}:{port}"
    assert SERVICES["desk-llm-proxy"]["environment"]["DESK_EGRESS"] == f"{hosts[1]}:{port}"
    assert "ipv4_address" not in (nets.get("egress") or {})


DAY_SIGNER_MOUNTS = {
    "anchor": True, "log": True, "labels": True, "calendar": True, "trips-found": True, "check-in/auto": True,
    "check-in/flags": True,
    "check-in/hisdays": True, "pub": True,
    "pub/day-signer": False, "keys/day-signer": False, "marks/day-signer": False, "days": False, "days-head": False,
    "digest/horizon": False, "day-signer": False}


def test_the_day_signer_is_a_long_running_service_with_no_network():
    """The circles design §7.4 "Two signers" (the §12 decision): the day signer runs as a service of the circles
    profiles, not a job. No network, noexec /tmp, a process cap, a heartbeat healthcheck. It reads check-in/ (its
    automatic answers to co-sign, check-in/auto/) and writes days/ (days/auto/) and its own state, day-signer/."""
    sig = SERVICES["day-signer"]
    assert sig["profiles"] == ["circles"] and sig["restart"] == "unless-stopped"
    assert sig["network_mode"] == "none" and "networks" not in sig and "ports" not in sig
    assert sig["tmpfs"] == ["/tmp:size=64m,mode=1777,noexec"] and 0 < sig["pids_limit"] <= 64
    assert sig["command"] == ["/app/daysign.py", "--serve", "--heartbeat", "/tmp/heartbeat"]
    hc = sig["healthcheck"]
    assert hc["test"] == ["CMD", "python3", "/app/daysign.py", "--check", "/tmp/heartbeat"] and "disable" not in hc
    got = {}
    for m in _mounts("day-signer"):
        src, dst, *mode = m.split(":")
        rel = src.split("${DATA_DIR}/circles/", 1)[1]
        assert dst == f"/circles/{rel}", m
        got[rel] = mode == ["ro"]
    assert got == DAY_SIGNER_MOUNTS
    # on the experimental instance it comes with the profile, like the other services
    assert OPTIONAL["suslik"][EXPERIMENTAL]["services"]["day-signer"]["profiles"] == ["experimental-circles"]
    # nothing starts it through the docker proxy any more: no job runs it
    jobs = open(os.path.join(ROOT, "scripts", "circles-jobs.sh"), encoding="utf-8").read()
    assert "day-signer" not in jobs.replace("# ", "#").split("\nset -u", 1)[1]
    # its state survives a restore (the automatic answers' ledger); stack-init makes it, 700
    assert ("day-signer", 0o700, True) in init.CIRCLES_DIRS



def test_the_day_signer_s_command_and_healthcheck_parse_with_daysign_s_own_arguments(monkeypatch):
    """compose.yml's argv for the day signer, read with frontdesk/daysign.py's own argument parser: an unknown or
    renamed flag fails here, not as a container that restarts for ever. Red until the branch carries daysign.py's
    --serve, --heartbeat and --check (#147): #131 merges after it."""
    import argparse

    import daysign

    class Parsed(Exception):
        pass

    real = argparse.ArgumentParser.parse_args

    def parse_only(self, args=None, namespace=None):
        raise Parsed(real(self, args, namespace))          # an unknown flag exits 2 here, as in the container

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", parse_only)

    def parsed(argv):
        assert argv[0] == "/app/daysign.py", argv
        with pytest.raises(Parsed) as e:
            daysign.main(argv[1:])
        return vars(e.value.args[0])

    sig = SERVICES["day-signer"]
    run = parsed(sig["command"])
    assert run["serve"] is True and run["heartbeat"] and not run["check"], run
    test = sig["healthcheck"]["test"]
    assert test[:2] == ["CMD", "python3"], test
    check = parsed(test[2:])
    assert check["check"] == run["heartbeat"] and not check["serve"], check      # it checks the file the loop beats


def test_the_day_signer_mounts_exactly_its_list_and_of_check_in_only_its_requests_read_only():
    """The day signer's volumes, exactly: of desk-core's check-in/ only check-in/flags/,
    check-in/hisdays/ and check-in/auto/, read-only; stack-init makes them (700) so Docker never makes a bind source
    as root. The experimental overlay leaves its volumes alone."""
    D = "${DATA_DIR}/circles"
    assert SERVICES["day-signer"]["volumes"] == [
        f"{D}/anchor:/circles/anchor:ro", f"{D}/log:/circles/log:ro", f"{D}/labels:/circles/labels:ro",
        f"{D}/calendar:/circles/calendar:ro", f"{D}/trips-found:/circles/trips-found:ro",
        f"{D}/check-in/auto:/circles/check-in/auto:ro",
        f"{D}/check-in/flags:/circles/check-in/flags:ro", f"{D}/check-in/hisdays:/circles/check-in/hisdays:ro",
        f"{D}/pub:/circles/pub:ro",
        f"{D}/pub/day-signer:/circles/pub/day-signer", f"{D}/keys/day-signer:/circles/keys/day-signer",
        f"{D}/marks/day-signer:/circles/marks/day-signer", f"{D}/days:/circles/days",
        f"{D}/days-head:/circles/days-head", f"{D}/digest/horizon:/circles/digest/horizon",
        f"{D}/day-signer:/circles/day-signer"]
    assert "volumes" not in OPTIONAL["suslik"][EXPERIMENTAL]["services"]["day-signer"]
    made = {d: m for d, m, _ in init.CIRCLES_DIRS}
    assert made["check-in/auto"] == made["check-in/flags"] == made["check-in/hisdays"] == made["check-in"] == 0o700

def test_desk_gate_sees_the_day_signer_s_head_only_and_desk_core_its_days_read_only():
    assert [m for m in _mounts("desk-gate") if "/circles/days" in m] == [
        "${DATA_DIR}/circles/days-head:/circles/days-head:ro"]
    assert [m for m in _mounts("desk-core") if "/circles/days" in m] == [
        "${DATA_DIR}/circles/days:/circles/days:ro", "${DATA_DIR}/circles/days-head:/circles/days-head:ro"]


def test_desk_core_is_on_no_graph_egress_suslik_or_public_network_and_reads_the_release_store_read_only():
    assert _desk_nets("desk-core") == {"desk", "desk-core", "desk-llm"}
    assert "${DATA_DIR}/circles/release:/circles/release:ro" in _mounts("desk-core")
    assert "${DATA_DIR}/circles/days:/circles/days:ro" in _mounts("desk-core")


def test_of_the_new_services_only_the_jobs_hold_the_graph_and_only_desk_egress_reaches_out():
    for name in DESK_SERVICES:
        env = SERVICES[name].get("environment") or {}
        assert "NEO4J_PASSWORD" not in env and "graph" not in _desk_nets(name), name
        assert ("egress" in _desk_nets(name)) == (name == "desk-egress"), name
    for name in ("desk-export",):
        assert SERVICES[name]["environment"]["NEO4J_PASSWORD"].startswith("${NEO4J_PASSWORD")
        assert _desk_nets(name) == {"graph"}
    signer = SERVICES["day-signer"]
    assert signer["network_mode"] == "none" and "networks" not in signer and "NEO4J_PASSWORD" not in signer["environment"]


def test_no_new_service_writes_the_anchor_and_every_front_desk_directory_has_one_writer():
    writers = {}
    for name in SERVICES:
        for m in _mounts(name):
            src = m.split(":")[0]
            if "/circles/" in src and not m.endswith(":ro"):
                writers.setdefault(src.split("/circles/", 1)[1], set()).add(name)
    assert not any(k == "anchor" or k.startswith("anchor/") for k in writers)
    assert all(len(w) == 1 for w in writers.values()), writers
    assert writers["log"] == writers["devices"] == {"desk-core"} and writers["queue"] == {"desk-gate"}
    assert writers["release"] == {"desk-export"} and writers["days"] == {"day-signer"}
    assert writers["check-in"] == {"desk-core"}



def test_desk_export_s_own_state_is_kept_and_only_desk_export_mounts_it():
    """desk-export's state directory (frontdesk/export.py's default state_dir, CIRCLES.md §4 "desk-export/"): its
    export and digest sequence counters, which must never go back. A reset export_seq after a restore would have the
    senders refuse every new row as older_than_head, so it is backed up (no exclude names it or a parent), 700, and
    desk-export alone mounts it, read-write, where export.py looks."""
    assert ("desk-export", 0o700, True) in init.CIRCLES_DIRS
    assert not any("desk-export" == e or "desk-export".startswith(e + "/") for e in _circles_excludes())
    mounts = {n: [m for m in _mounts(n) if m.split(":")[0] == "${DATA_DIR}/circles/desk-export"] for n in SERVICES}
    assert {n: m for n, m in mounts.items() if m} == {
        "desk-export": ["${DATA_DIR}/circles/desk-export:/circles/desk-export"]}
    assert SERVICES["desk-export"]["environment"]["CIRCLES_DIR"] == "/circles"
    export = open(os.path.join(ROOT, "frontdesk", "export.py"), encoding="utf-8").read()
    assert 'state_dir = state_dir or os.path.join(circles_dir, "desk-export")' in export

def test_every_new_service_is_hardened():
    for name in DESK_SERVICES + DESK_JOBS:
        svc = SERVICES[name]
        assert svc["read_only"] is True and svc["cap_drop"] == ["ALL"] and "cap_add" not in svc, name
        assert "ports" not in svc and svc["security_opt"] == ["no-new-privileges:true"], name
        assert svc["mem_limit"] == svc["memswap_limit"] and "cpus" in svc and svc["pids_limit"] <= 256, name
        tmp = [t for t in svc.get("tmpfs", []) if t.startswith("/tmp")]
        assert (tmp and all("noexec" in t for t in tmp)) or "tmpfs" not in svc, name
        if name in DESK_SERVICES:
            assert svc["profiles"] == ["circles"] and svc["restart"] == "unless-stopped" and svc["healthcheck"]["test"]
        else:
            assert svc["profiles"] == ["jobs"] and svc["healthcheck"] == {"disable": True} and "restart" not in svc
        if name != "desk-llm":
            assert svc["user"] == "${PUID:-1000}:${PGID:-1000}", name


def test_the_four_desk_networks_sit_in_the_free_224_27_with_their_members():
    nets = STACK["networks"]
    for name, sub in (("desk", ".224/29"), ("desk-public", ".232/29"), ("desk-core", ".240/29"), ("desk-llm", ".248/29")):
        assert nets[name]["internal"] is True and nets[name]["ipam"]["config"][0]["subnet"] == "${STACK_NET:-10.213.7}" + sub
        # no address of the host on them: a host service on every address would answer the front desk there
        assert nets[name]["driver_opts"] == {"com.docker.network.bridge.inhibit_ipv4": "true"}, name
        assert "gateway" not in nets[name]["ipam"]["config"][0], name
    members = lambda net: {n for n, s in SERVICES.items() if net in (s.get("networks") or [])}  # noqa: E731
    assert members("desk") == {"suslik-gateway", "desk-core", "federation"}
    assert members("desk-public") == {"public-edge", "desk-gate", "desk-egress", "federation"}
    assert members("desk-core") == {"desk-gate", "desk-core"}
    assert members("desk-llm") == {"desk-core", "desk-llm", "desk-llm-proxy", "desk-egress"}


def test_desk_egress_gives_each_client_its_own_bearer_and_hosts():
    eg = SERVICES["desk-egress"]
    cmd = eg["command"][2]
    assert "--static" in cmd and "--control" not in cmd
    assert cmd.startswith("set -f; ")                                  # a `*.` host is never a shell glob
    assert f"--bearer desk-llm-proxy /bearers/desk-llm-proxy/bearer --allow desk-llm-proxy {_egress_provider()};" in cmd
    assert "--bearer desk-gate /bearers/desk-gate/bearer --allow desk-gate $$DESK_PUSH_HOSTS" in cmd
    assert eg["environment"]["DESK_PUSH_HOSTS"] == "${DESK_PUSH_HOSTS:-}"            # a setting, empty by default
    assert sorted(_mounts("desk-egress"))[:3] == ["${DATA_DIR}/circles/keys/desk-egress-federation:/bearers/federation:ro",
                                                  "${DATA_DIR}/circles/keys/desk-gate-desk-egress:/bearers/desk-gate:ro",
                                                  "${DATA_DIR}/circles/keys/desk-llm-proxy-desk-egress:/bearers/desk-llm-proxy:ro"]


def _desk_egress_argv(env):
    """desk-egress's compose command, run by a real sh with the proxy swapped for printf: the argv it would get."""
    import subprocess
    script = re.sub(r"\$\{[A-Z_]+:-([^}]*)\}", r"\1", SERVICES["desk-egress"]["command"][2]).replace("$$", "$")
    script = script.replace("exec python3 stack/cxegress/proxy.py", "printf '%s\\n'")
    r = subprocess.run(["sh", "-c", script], env={"PATH": os.environ["PATH"], **env}, capture_output=True, text=True,
                       check=True)
    return r.stdout.splitlines()


def test_desk_egress_is_given_each_of_this_server_s_public_names_to_refuse():
    """The circles spec: desk-egress refuses the server's public IP. Each public name set becomes a --refuse-name (the
    proxy looks it up itself, tests/test_desk_egress.py); an explicit CX_EGRESS_REFUSE still becomes --refuse."""
    names = ("SUSLIK_PUBLIC_NAME", "SUSLIK_FALLBACK_NAME", "FEDERATION_PUBLIC_NAME")
    argv = _desk_egress_argv({"SUSLIK_PUBLIC_NAME": "suslik.example.org", "SUSLIK_FALLBACK_NAME": "fallback.example.net",
                              "FEDERATION_PUBLIC_NAME": "fed.example.org", "CX_EGRESS_REFUSE": "198.51.100.7/32"})
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--refuse-name"] == [
        "suslik.example.org", "fallback.example.net", "fed.example.org"]
    assert argv[argv.index("--refuse") + 1] == "198.51.100.7/32"
    assert "--refuse-name" not in _desk_egress_argv({"SUSLIK_PUBLIC_NAME": "", "SUSLIK_FALLBACK_NAME": ""})
    env = SERVICES["desk-egress"]["environment"]
    assert {k: env[k] for k in names} == {k: f"${{{k}:-}}" for k in names}


def _asker_refusals(command, tmp_path, asker):
    """The --refuse-name list the command gives for this asker name, (without, with) federation's bearer."""
    import subprocess
    bearer = tmp_path / "bearer"
    script = command.replace("$$", "$").replace("/bearers/federation/bearer", str(bearer))
    script = script.replace("exec python3 stack/cxegress/proxy.py", "printf '%s\\n'")
    script = re.sub(r"\$\{[A-Z_]+:-([^}]*)\}", r"\1", script)
    out = []
    for held in (False, True):
        bearer.write_text("b" * 48 if held else "")
        argv = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True,
                              env={"PATH": os.environ["PATH"], "ASKER_PUBLIC_NAME": asker, "FRONTDESK_PEERS": "peers",
                                   "SUSLIK_PUBLIC_NAME": "suslik.example.org"}).stdout.splitlines()
        assert ("federation" in argv) is held
        out.append([argv[i + 1] for i, a in enumerate(argv) if a == "--refuse-name"])
    return tuple(out)


def _asker_is_refused_to_federation(command, tmp_path):
    assert _asker_refusals(command, tmp_path, "ask.example.org") == (
        ["suslik.example.org"], ["ask.example.org", "suslik.example.org"])
    assert _asker_refusals(command, tmp_path, "") == (["suslik.example.org"], ["suslik.example.org"])


def test_the_asker_s_own_name_is_refused_once_federation_may_reach_any_public_host(tmp_path):
    """Federation's client alone may reach any public host, so this server's asker page is refused too. Without that
    client the name is not given: one that does not resolve yet would refuse desk-llm-proxy everything."""
    _asker_is_refused_to_federation(SERVICES["desk-egress"]["command"][2], tmp_path)
    assert SERVICES["desk-egress"]["environment"]["ASKER_PUBLIC_NAME"] == "${ASKER_PUBLIC_NAME:-}"


@pytest.mark.parametrize("what, text, repl", [
    ("the asker's name left out", ' --refuse-name "$$ASKER_PUBLIC_NAME"', ""),
    ("the asker's name refused without federation", "in $$SUSLIK_PUBLIC_NAME ", "in $$ASKER_PUBLIC_NAME $$SUSLIK_PUBLIC_NAME "),
    ("an empty asker name passed on", 'if [ -n "$$ASKER_PUBLIC_NAME" ]', "if true"),
])
def test_a_desk_egress_command_that_gets_the_asker_s_name_wrong_is_caught(tmp_path, what, text, repl):
    command = SERVICES["desk-egress"]["command"][2]
    assert command.count(text) == 1, text
    with pytest.raises(AssertionError):
        _asker_is_refused_to_federation(command.replace(text, repl), tmp_path)


def _egress_provider() -> str:
    """The one host desk-egress lets desk-llm-proxy reach, as compose's command names it."""
    found = re.findall(r"--allow desk-llm-proxy ([^\s;]+);", SERVICES["desk-egress"]["command"][2])
    assert len(found) == 1, found
    return found[0]


def test_desk_egress_lets_the_proxy_reach_only_the_host_llmproxy_calls():
    """One source for the provider's host: llmproxy.py's PROVIDER_HOST (#140), fixed in code. desk-egress allows the
    proxy exactly that host, written out in compose, and no setting can move either one."""
    path = os.path.join(ROOT, "frontdesk", "llmproxy.py")
    assert os.path.exists(path), "frontdesk/llmproxy.py is missing: it comes with #140 (feat/circles-core)"
    tree = ast.parse(open(path, encoding="utf-8").read())
    host = [ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
            and [getattr(t, "id", "") for t in n.targets] == ["PROVIDER_HOST"]]
    assert host and _egress_provider() == host[0], (_egress_provider(), host)
    assert "PROVIDER_HOST" not in json.dumps(_entry_settings("llmproxy")["env"])
    for where, services in (("compose", SERVICES), ("overlay", OPTIONAL["suslik"][EXPERIMENTAL]["services"])):
        for name, svc in services.items():
            assert "DESK_LLM_HOST" not in json.dumps(svc), (where, name)


def _egress_argv(tmp_path, env):
    """desk-egress's own command line, run by sh as compose runs it, with python3 a stub that prints its arguments; the
    bearer paths point at invented bearers under tmp_path. Its working directory holds a file a shell glob would take."""
    stub = tmp_path / "bin"
    stub.mkdir(exist_ok=True)
    (stub / "python3").write_text("#!/bin/sh\nprintf '%s\\0' \"$@\"\n")
    (stub / "python3").chmod(0o755)
    for client in ("desk-gate", "desk-llm-proxy"):
        (tmp_path / "bearers" / client).mkdir(parents=True, exist_ok=True)
        (tmp_path / "bearers" / client / "bearer").write_text(client[-1] * 43)
    cwd = tmp_path / "app"
    cwd.mkdir(exist_ok=True)
    (cwd / "fcm.push.example.org").write_text("")             # what `*.push.example.org`, unquoted, would become
    eg = SERVICES["desk-egress"]
    assert eg["command"][:2] == ["sh", "-c"]
    import subprocess
    r = subprocess.run(["sh", "-c", eg["command"][2].replace("$$", "$")], cwd=cwd, capture_output=True, check=True,
                       env={"PATH": f"{stub}:/usr/bin:/bin", "CX_EGRESS_REFUSE": "", **env})
    argv = r.stdout.decode().split("\0")[:-1]
    return [a.replace("/bearers/", f"{tmp_path}/bearers/") for a in argv]


def test_desk_egress_reads_the_push_hosts_exactly_as_desk_gate_does(tmp_path):
    """Review High 3 on #131: one DESK_PUSH_HOSTS means the same host list to desk-gate (frontdesk/gate.py
    push_hosts_of) and to desk-egress (compose's command line run by sh, then the proxy's own parsing): host names or
    `*.` over one, separated by spaces. A `*.` entry stays itself even where a file name matches it, and a comma stops
    both rather than letting them read the setting apart."""
    import gate
    cx = _load("cxegress_for_stack", "stack/cxegress/proxy.py")
    llm = {"DESK_LLM_HOST": "api.model.example.com"}        # no longer read: the host is written out in compose
    for sample in ("fcm.push.example.net *.push.example.org web.push.example.com  updates.push.example.net",
                   "fcm.push.example.net", " *.push.example.org  ", "a.push.example.net\tb.push.example.net"):
        want = gate.push_hosts_of(sample)
        argv = _egress_argv(tmp_path, {"DESK_PUSH_HOSTS": sample, **llm})
        assert argv[0] == "stack/cxegress/proxy.py", argv
        args = cx.parse_args(argv[1:])
        clients = cx.static_clients(args.bearer, args.allow)
        assert want and clients["desk-gate"][1] == want, sample
        assert clients["desk-llm-proxy"][1] == [_egress_provider()]
        cx.StaticProxy(clients, "10.213.7", psl=cx.psl_list.Suffixes("// test list\ncom\nnet\norg\n"))
    # a comma: desk-gate does not start, and desk-egress refuses the same setting
    for bad in ("fcm.push.example.net,web.push.example.com", "fcm.push.example.net, web.push.example.com"):
        with pytest.raises(ValueError):
            gate.push_hosts_of(bad)
        assert gate.push_hosts_problem({"DESK_PUSH_HOSTS": bad})
        args = cx.parse_args(_egress_argv(tmp_path, {"DESK_PUSH_HOSTS": bad, **llm})[1:])
        with pytest.raises(ValueError):
            cx.StaticProxy(cx.static_clients(args.bearer, args.allow), "10.213.7",
                           psl=cx.psl_list.Suffixes("// test list\ncom\nnet\norg\n"))
    # no push hosts: desk-gate is no client of desk-egress at all, and the gate sends no notice
    assert gate.push_hosts_of("") == [] and re.search(r"^DESK_PUSH_HOSTS=$", EXAMPLE_TEXT, re.M)
    args = cx.parse_args(_egress_argv(tmp_path, {"DESK_PUSH_HOSTS": "", **llm})[1:])
    assert set(cx.static_clients(args.bearer, args.allow)) == {"desk-llm-proxy"}


def _asker(**kw):
    return init.public_caddyfile({"SUSLIK_PUBLIC_NAME": "203-0-113-7.sslip.io", "SUSLIK_FALLBACK_NAME": "203-0-113-7.nip.io",
                                  "PUBLIC_EDGE_MODE": "full", "SUSLIK_TLS": "acme", "ASKER_PUBLIC_NAME": "ask.example.org",
                                  **kw.pop("values", {})}, **kw)


def _snippet(text):
    start = text.index("(asker_page) {")
    lines = []
    for line in text[start:].splitlines():
        lines.append(line)
        if line == "}":
            return "\n".join(lines)


def test_the_asker_site_comes_with_circles_and_a_name_and_forces_its_headers():
    on = _asker(modules=frozenset({"suslik", "circles"}))
    assert "ask.example.org {" in on.splitlines() and "{{" not in on
    snip = _snippet(on)
    for want in ("header_down Content-Type application/json", "header_down X-Content-Type-Options nosniff",
                 "header_down Content-Security-Policy \"sandbox; default-src 'none'\"",
                 "header_down -Service-Worker-Allowed", "reverse_proxy desk-gate:8790", "root * /srv/asker"):
        assert want in snip, want
    assert "script-src 'self'" in snip and "unsafe" not in snip
    # the access log: 7 days on the tmpfs, no query string, no cookie
    assert "/var/log/asker/access.log" in on and "request>uri regexp [?#].*$ \"\"" in on
    assert "request>headers>Cookie delete" in on
    assert "tmpfs" in SERVICES["public-edge"] and SERVICES["public-edge"]["tmpfs"][0].startswith("/var/log/asker:")
    assert "./stack/public/asker:/srv/asker:ro" in SERVICES["public-edge"]["volumes"]
    # off: no module, no name, the setup mode (scripts/setup_boot.py passes no modules), and no fallback name for it
    for off in (_asker(), _asker(modules=frozenset({"suslik"})), _asker(modules=frozenset({"suslik", "circles"}),
                                                                         values={"ASKER_PUBLIC_NAME": ""}),
                _asker(modules=frozenset({"suslik", "circles"}), values={"PUBLIC_EDGE_MODE": "setup"})):
        assert "asker" not in off and "desk-gate" not in off
    assert "ask.example.org, " not in on and "nip.io {" not in on.replace("203-0-113-7.nip.io {", "")
    ext = _asker(modules=frozenset({"suslik", "circles"}), values={"SUSLIK_TLS": "external",
                                                                    "SUSLIK_PUBLIC_NAME": "suslik.tail1.ts.net",
                                                                    "SUSLIK_FALLBACK_NAME": ""})
    assert "http://ask.example.org {" in ext.splitlines()
    with pytest.raises(ValueError):
        _asker(modules=frozenset({"suslik", "circles"}), values={"ASKER_PUBLIC_NAME": "203-0-113-7.sslip.io"})
    # what desk-gate refuses to start with, the edge refuses to serve (frontdesk/gate.py HOST_RE): nothing normalised
    for bad in ("a b", "https://ask.example.org", "ask.example.org:443", "ask.example.org/v1", "Ask.Example.Org",
                "ask.example.org."):
        with pytest.raises(ValueError):
            _asker(modules=frozenset({"suslik", "circles"}), values={"ASKER_PUBLIC_NAME": bad})


ASKER_HOSTS = ("ask.example.org", "a-1.b2.example.org", "x.y", "ask.example.org.", "Ask.Example.Org", "192.0.2.7",
               "ask.example.123", "10.0.0.1", "2130706433", "0x7f.1", "ask..example.org", "-ask.example.org",
               "ask-.example.org", "a" * 64 + ".example.org", ".".join(["a" * 63] * 4), "ask.example.org:443",
               "ask.example.org/v1", "https://ask.example.org", "ask.example.o-g", "ask.example.org-", "asker", "")


@pytest.mark.parametrize("host", ASKER_HOSTS)
def test_the_edge_takes_exactly_the_asker_hosts_desk_gate_serves(host):
    """fd-gate's rule (frontdesk/gate.py asker_host_problem): an IP literal or anything else desk-gate will not serve
    gets no asker site either, so the edge is never built for a host whose passkeys cannot work."""
    import gate
    serves = host != "" and not gate.asker_host_problem({"DESK_ASKER_HOST": host})
    try:
        on = _asker(modules=frozenset({"suslik", "circles"}), values={"ASKER_PUBLIC_NAME": host})
        built = f"{host} {{" in on.splitlines()
    except ValueError:
        built = False
    assert built is serves, host
    assert serves is (host in ("ask.example.org", "a-1.b2.example.org", "x.y", "ask.example.o-g")), host


def _block(text, opener):
    """The lines of the Caddyfile block that `opener` (a line's stripped text) opens, its own braces balanced."""
    lines = text.splitlines()
    start = [i for i, l in enumerate(lines) if l.strip() == opener]
    assert len(start) == 1, opener
    depth, out = 0, []
    for line in lines[start[0]:]:
        depth += line.count("{") - line.count("}")
        out.append(line.strip())
        if depth == 0:
            return out[1:-1]


ACCESS_LOG_DAYS = 7          # docs/CIRCLES.md §13 and §14.2: the asker site's access log, at most 7 days


def _hours(v):
    assert re.fullmatch(r"\d+h", v), v
    return int(v[:-1])


def test_the_asker_access_log_is_kept_by_time_and_fits_its_tmpfs():
    """Review low on #131: kept by time, never past the design's days, and never larger than its tmpfs. The writer
    rolls at midnight (roll_at, roll_interval: a fixed hour, with no write needed) and deletes rolled files older than
    roll_keep_for when it rolls and when it starts. A rolled file holds up to one interval of entries and waits up to
    one more for the next roll, so the oldest entry it can keep is roll_keep_for + 2 intervals old."""
    on = _asker(modules=frozenset({"suslik", "circles"}))
    opts = dict(l.split(None, 1) for l in _block(on, "output file /var/log/asker/access.log {"))
    assert opts["roll_at"] == "00:00" and _hours(opts["roll_interval"]) == 24
    assert _hours(opts["roll_keep_for"]) + 2 * _hours(opts["roll_interval"]) <= ACCESS_LOG_DAYS * 24
    assert "roll_disabled" not in opts and "roll_uncompressed" not in opts
    # every file it may keep at once: the rolled ones, the live one and one being compressed, at their largest
    size_mib = int(re.fullmatch(r"(\d+)MiB", opts["roll_size"]).group(1))
    tmpfs = [t for t in SERVICES["public-edge"]["tmpfs"] if t.startswith("/var/log/asker:")]
    assert len(tmpfs) == 1
    tmpfs_mb = int(re.search(r"size=(\d+)m\b", tmpfs[0]).group(1))
    assert (int(opts["roll_keep"]) + 2) * size_mib * 2 ** 20 <= tmpfs_mb * 10 ** 6


def _limit(text):
    """The asker site's one rate limit: (key, events, window in seconds)."""
    zones = [i for i, l in enumerate(text.splitlines()) if l.strip().startswith("zone ")]
    assert len(zones) == 1 and text.count("rate_limit {") == 1
    opts = dict(l.split(None, 1) for l in _block(text, text.splitlines()[zones[0]].strip()))
    window = re.fullmatch(r"(\d+)([smh])", opts["window"])
    return opts["key"], int(opts["events"]), int(window.group(1)) * {"s": 1, "m": 60, "h": 3600}[window.group(2)]


def test_the_asker_api_has_one_fixed_limit_at_the_edge_above_every_budget():
    """The circles design §9.1: one fixed limit at the edge, the same for every asker, set above every budget so it
    reveals no policy. Per client address (never the hop in front), on the API, answered with the gate's own `rate`
    error, which the page words from the shared words (asker.rate)."""
    import gate
    on = _asker(modules=frozenset({"suslik", "circles"}))
    snip = _snippet(on)
    key, events, window_s = _limit(snip)
    assert key == "{client_ip}"
    # above desk-gate's own per-session limit, rate and count, with room for a household behind one address
    assert events >= 5 * gate.RATE_MAX and events / window_s >= 5 * gate.RATE_MAX / gate.RATE_WINDOW_S
    # inside the API's route, before desk-gate is reached; never on the page's static files
    api = _block(snip, "handle /v1/* {")
    assert api[0] == "route {" and api[1] == "rate_limit {" and any(l.startswith("reverse_proxy ") for l in api)
    assert "rate_limit {" not in "\n".join(_block(snip, "handle @page {"))
    limited = _block(snip, "handle_errors 429 {")
    assert "respond `{\"error\":\"rate\"}` 429" in limited and gate.ERRORS["rate"] == 429
    assert "header Content-Security-Policy \"sandbox; default-src 'none'\"" in limited
    words = json.load(open(os.path.join(ROOT, "frontdesk", "core_words.json"), encoding="utf-8"))
    assert "asker.rate" in json.dumps(words)
    # the other errors still read as the front desk being down
    assert "respond `{\"error\":\"down\"}` 503" in _block(snip, "handle_errors {")


def test_the_asker_api_sends_only_the_edge_s_headers_and_answers_an_oversized_body_413():
    """What desk-gate's answers may carry past the edge: the forced headers, none that acts on the page's origin
    (clears it, links or preloads, refreshes away, downloads, opens the API to other origins), and no cookie but the
    session's in the shape desk-gate sends it; anything else becomes an empty session cookie. A body over the size
    limit gets the gate's own `too_long` with the API's headers, not the "down" of every other error.
    tests/test_public_edge_live.py checks both on the built image against a hostile desk-gate."""
    import gate
    on = _asker(modules=frozenset({"suslik", "circles"}))
    snip = _snippet(on)
    proxy = _block(snip, "reverse_proxy desk-gate:8790 {")
    drops = sorted(l.split()[1] for l in proxy if l.startswith("header_down -"))
    assert drops == sorted(["-Service-Worker-Allowed", "-Server", "-Clear-Site-Data", "-Link", "-Refresh",
                            "-Content-Disposition", "-Access-Control-*"]), drops
    rewrite = [l for l in proxy if l.startswith("header_down Set-Cookie ")]
    assert len(rewrite) == 1 and len([l for l in proxy if "Set-Cookie" in l and not l.startswith("#")]) == 1
    find, repl = re.fullmatch(r'header_down Set-Cookie "([^"]+)" "([^"]+)"', rewrite[0]).groups()
    # as Go reads it: `$` is the end of the text (Python's \Z), and `.` takes a line break too ((?s), asked for)
    assert find.startswith("(?s)^")
    find_re, repl_py = re.compile(find.replace("$|", r"\Z|").removesuffix("$") + r"\Z"), re.sub(r"\$(\d)", r"\\\1", repl)

    def out(cookie):        # Go's ReplaceAllString; this pattern matches once, from the start
        return find_re.sub(repl_py, cookie, count=1)
    session = f"{gate.COOKIE}={'A' * 43}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age={gate.SESSION_S}"
    assert out(session) == session
    empty = f"{gate.COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age="
    for bad in ("tracker=1; Domain=example.org; Path=/", session + "; Domain=example.org",
                session.replace("SameSite=Strict", "SameSite=None"), "__Host-desk=a b; Path=/", "",
                f"{gate.COOKIE}=x; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=1\nSet-Cookie: a=b"):
        assert out(bad) == empty, bad
    # the shape is desk-gate's own: what _send writes for a session
    src = open(os.path.join(ROOT, "frontdesk", "gate.py"), encoding="utf-8").read()
    assert '"Set-Cookie", f"{COOKIE}={cookie}; Path=/; Secure; HttpOnly; SameSite=Strict; "' in src
    assert 'f"Max-Age={max_age}"' in src and "max_age: int = SESSION_S" in src and "secrets.token_urlsafe(32)" in src
    # and what it writes to sign out (DELETE /v1/session): the cookie emptied and expired, passed as it is
    signout = f"{gate.COOKIE}=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0"
    assert out(signout) == signout and 'cookie="", max_age=0' in src
    big = _block(snip, "handle_errors 413 {")
    assert "respond `{\"error\":\"too_long\"}` 413" in big and gate.ERRORS["too_long"] == 413
    assert big[:4] == _block(snip, "handle_errors 429 {")[:4]       # the API's own headers, no-store included
    # the limit that 413 answers, on both edges' asker sites
    with open(os.path.join(ROOT, "stack", "public", "asker-edge.Caddyfile"), encoding="utf-8") as f:
        edge = f.read()
    for text, site in ((on, "ask.example.org {"), (edge, ":8080 {")):
        assert _block(text, site)[:3] == ["request_body {", "max_size 64KB", "}"], site


def test_the_experimental_edge_believes_the_forwarded_address_from_the_one_measured_hop_only():
    """desk-edge sits behind the machine's own Caddy, reached through Docker's port forward on the loopback, which
    arrives from the `public` network's gateway (measured on Docker 29 with the userland proxy). It trusts that one
    address, the one public-edge trusts behind a terminator (edge_upstream), and reads X-Forwarded-For right to left."""
    edge = open(os.path.join(ROOT, "stack", "public", "asker-edge.Caddyfile"), encoding="utf-8").read()
    servers = _block(edge, "servers {")
    assert servers == ["trusted_proxies static {$EDGE_UPSTREAM}", "trusted_proxies_strict",
                       "client_ip_headers X-Forwarded-For"]
    piece = OPTIONAL["suslik"][EXPERIMENTAL]["services"]["desk-edge"]
    for net in ("10.213.7", "10.77.3", "172.31.250"):
        assert _interpolate(piece["environment"]["EDGE_UPSTREAM"], {"STACK_NET": net}) == init.edge_upstream(net)
    assert _interpolate(piece["environment"]["EDGE_UPSTREAM"], {}) == init.edge_upstream("")
    # that address is the gateway Docker gives `public`: its subnet's first host, so the subnet stays pinned
    import ipaddress
    sub = ipaddress.ip_network(_interpolate(STACK["networks"]["public"]["ipam"]["config"][0]["subnet"], {}))
    assert sub.prefixlen == 29 and "gateway" not in STACK["networks"]["public"]["ipam"]["config"][0]
    assert ipaddress.ip_network(init.edge_upstream("")) == ipaddress.ip_network(f"{next(sub.hosts())}/32")
    assert set(piece["networks"]) == {"desk-public", "public"} and STACK["networks"]["desk-public"]["internal"]
    # public-edge straight from the internet believes no forwarded header (its own test covers the terminator mode)
    assert "trusted_proxies" not in _asker(modules=frozenset({"suslik", "circles"}))


def test_an_experimental_edge_serves_the_same_asker_routes():
    on = _asker(modules=frozenset({"suslik", "circles"}))
    edge = open(os.path.join(ROOT, "stack", "public", "asker-edge.Caddyfile"), encoding="utf-8").read()
    assert _snippet(edge) == _snippet(on)
    assert "auto_https off" in edge and ":8080 {" in edge and "import asker_page" in edge


def test_keys_is_the_installation_user_s_alone_with_circles_on_or_off(tmp_path, monkeypatch):
    """keys/ is 0700 whether the front desk is on (make_desk_dirs after make_circles_dirs) or off (phase 1's and 5's
    alone): the two never disagree. That locks no service out: every one that mounts a directory under it runs as the
    installation's user, its owner, and desk-llm (nobody) mounts only its two bearer files, which the runtime binds
    as root, so it never walks keys/."""
    monkeypatch.setattr(init.os, "getuid", lambda: 0)
    monkeypatch.setattr(init.os, "chown", lambda p, u, g: None)
    mode = lambda p: oct(os.stat(p).st_mode & 0o777)  # noqa: E731
    init.make_circles_dirs(str(tmp_path / "off"), 1000, 1001)
    assert mode(tmp_path / "off" / "circles" / "keys") == "0o700"
    init.make_circles_dirs(str(tmp_path / "on"), 1000, 1001)
    init.make_desk_dirs(str(tmp_path / "on"), 1000, 1001)
    assert mode(tmp_path / "on" / "circles" / "keys") == "0o700"
    dirs = {n: [m.split(":")[0] for m in _mounts(n) if "/circles/keys/" in m.split(":")[0]] for n in SERVICES}
    owner = "${PUID:-1000}:${PGID:-1000}"
    assert {n for n, ms in dirs.items() if ms and SERVICES[n].get("user") != owner} == {"desk-llm"}
    assert all(m.endswith("/bearer") for m in dirs["desk-llm"]), dirs["desk-llm"]


def test_the_front_desk_directories_keys_and_bearers(tmp_path, monkeypatch):
    owners = {}
    monkeypatch.setattr(init.os, "getuid", lambda: 0)
    monkeypatch.setattr(init.os, "chown", lambda p, u, g: owners.__setitem__(os.path.normpath(p), (u, g)))
    init.make_circles_dirs(str(tmp_path), 1000, 1001)                    # phase 1's (labels/), made on every run
    owners.clear()
    init.make_desk_dirs(str(tmp_path), 1000, 1001)
    c = tmp_path / "circles"
    mode = lambda p: oct(os.stat(p).st_mode & 0o777)  # noqa: E731
    assert mode(c / "desk") == mode(c / "desk-open") == mode(c / "queue") == mode(c / "keys" / "desk-gate") == "0o700"
    bearers = {b: (c / "keys" / b / "bearer").read_text() for b in init.CIRCLES_BEARERS}
    assert all(len(t) >= 43 for t in bearers.values()) and len(set(bearers.values())) == len(bearers)
    # desk-llm's two bearers: the user and its group (desk-llm's group_add), never others; every other one the user's
    for b in ("desk-core-desk-llm", "desk-llm-desk-llm-proxy"):
        assert mode(c / "keys" / b / "bearer") == "0o640" and mode(c / "keys" / b) == "0o750", b
        assert owners[os.path.normpath(c / "keys" / b / "bearer")] == (1000, 1001)
    for b in init.CIRCLES_BEARERS:
        if b not in ("desk-core-desk-llm", "desk-llm-desk-llm-proxy"):
            assert mode(c / "keys" / b / "bearer") == "0o600" and mode(c / "keys" / b) == "0o700", b
    # a bearer an earlier version left world-readable is narrowed on the next run
    os.chmod(c / "keys" / "desk-llm-desk-llm-proxy" / "bearer", 0o644)
    os.chmod(c / "keys" / "desk-llm-desk-llm-proxy", 0o755)
    init.make_desk_dirs(str(tmp_path), 1000, 1001)
    assert mode(c / "keys" / "desk-llm-desk-llm-proxy" / "bearer") == "0o640"
    assert mode(c / "keys" / "desk-llm-desk-llm-proxy") == "0o750"
    assert (tmp_path / "suslik" / "keys" / "desk-core.token").read_text() == bearers["suslik-gateway-desk-core"]
    assert all(v == (1000, 1001) for v in owners.values())
    init.make_desk_dirs(str(tmp_path), 1000, 1001)
    assert {b: (c / "keys" / b / "bearer").read_text() for b in init.CIRCLES_BEARERS} == bearers
    # every bind source a front-desk service mounts exists after it, so Docker never makes one as root
    for name in DESK_SERVICES + DESK_JOBS:
        for m in _mounts(name):
            src = m.split(":")[0]
            if src.startswith("${DATA_DIR}/circles/"):
                made = c / src[len("${DATA_DIR}/circles/"):]
                # a directory, or a bearer file desk-llm mounts on its own
                assert made.is_dir() or (made.name == "bearer" and made.is_file()), (name, src)


def test_the_gateway_s_bearer_under_its_old_name_is_removed_once_renamed(tmp_path, monkeypatch):
    """keys/gateway-desk-core, the gateway's bearer before #140's names: once keys/suslik-gateway-desk-core exists
    (and the gateway's desk-core.token follows it), stack-init removes the old one; a link there goes as a link."""
    monkeypatch.setattr(init.os, "getuid", lambda: 1000)
    keys = tmp_path / "circles" / "keys"
    old = keys / init.RENAMED_BEARER
    old.mkdir(parents=True)
    (old / "bearer").write_text("o" * 43)
    init.make_desk_dirs(str(tmp_path), 1000, 1001)
    assert not os.path.lexists(old) and (keys / "suslik-gateway-desk-core" / "bearer").is_file()
    assert init.RENAMED_BEARER not in init.CIRCLES_BEARERS
    token = (tmp_path / "suslik" / "keys" / "desk-core.token").read_text()
    assert token == (keys / "suslik-gateway-desk-core" / "bearer").read_text() != "o" * 43
    # a link in its place: removed, and what it points to left alone
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "keep").write_text("x")
    old.symlink_to(outside, target_is_directory=True)
    init.make_desk_dirs(str(tmp_path), 1000, 1001)
    assert not os.path.lexists(old) and (outside / "keep").read_text() == "x"
    # and nothing else under keys/ goes
    assert sorted(p.name for p in keys.iterdir()) == sorted(
        {*init.CIRCLES_BEARERS, *(c for c in init.CIRCLES_COMPONENTS), *init.FEDERATION_BEARERS})
    assert not any(list((keys / b).iterdir()) for b in init.FEDERATION_BEARERS)        # made with module federation


def _circles_excludes():
    desc = json.load(open(os.path.join(ROOT, "connectors", "platform", "circles", "connector.json"), encoding="utf-8"))
    assert {e["store"] for e in desc["backup"]["exclude"]} == {"circles"} and desc["stores"][0]["at"] == "data:circles"
    return [e["glob"] for e in desc["backup"]["exclude"]]


def test_the_genesis_writes_only_inside_the_directories_stack_init_makes():
    """frontdesk/genesis.py's every path under the circles directory (os.path.join(d, "<dir>", ...)) is one stack-init
    makes, so the backup's excludes, which are stack-init's, cover what it writes: its enrolment directories are not
    backed up (an enrolment's session and bundle), nor marks/ and digest/, which a reset clears, and anchor/, which it writes
    once, is."""
    tree = ast.parse(open(os.path.join(ROOT, "frontdesk", "genesis.py"), encoding="utf-8").read())
    written = {n.args[1].value for n in ast.walk(tree)
               if isinstance(n, ast.Call) and ast.unparse(n.func) == "os.path.join" and len(n.args) >= 2
               and isinstance(n.args[0], ast.Name) and n.args[0].id == "d" and isinstance(n.args[1], ast.Constant)}
    made = {d: b for d, _, b in init.CIRCLES_BASE_DIRS + init.CIRCLES_DIRS if d}
    assert {"anchor", "enrol", "enrol-in", "enrol-app"} <= written       # the reading above still finds them
    assert written <= made.keys(), written - made.keys()
    assert {d: made[d] for d in written} == {"anchor": True, "log": True, "enrol": False, "enrol-in": False,
                                             "enrol-app": False, "marks": False, "digest": False}


def test_the_backup_leaves_out_exactly_the_front_desk_directories_the_design_keeps_out():
    """docs/CIRCLES.md §4 (the "Backed up" column) and §7.6 "Clear text": the circles description's excludes are the
    directories stack-init makes and marks not backed up, topmost only, by their real names. desk-core's open asks
    (proto.OPEN_DIR, written once) are among them; the day signer's own state (its auto ledger) is not."""
    import proto as P
    dirs = [(d, b) for d, _, b in init.CIRCLES_BASE_DIRS + init.CIRCLES_DIRS if d]
    out = {d for d, b in dirs if not b}
    topmost = sorted(d for d in out if not any(d.startswith(o + "/") for o in out))
    excludes = _circles_excludes()
    assert sorted(excludes) == topmost and len(excludes) == len(set(excludes))
    assert P.OPEN_DIR == init.OPEN_DIR == "desk-open" and P.OPEN_DIR in excludes
    # and that list is §4's "no" column, written out here rather than read back from the code it checks (plus phase 1's
    # bearer/, a token the gateway makes again): digest/ covers digest/export/ and digest/horizon/
    assert set(excludes) == {"desk-open", "check-in", "release", "release-head", "days", "days-head",
                             "llm-proxy", "calendar", "trips-found", "registry", "jobs", "queue", "digest", "log/names",
                             "keys", "marks",
                             "bearer", "enrol", "enrol-in", "enrol-app"}
    # what the design keeps: the logs, the policy store, the anchor, the published keys, the two signers' own state
    kept = {d for d, b in dirs if b}
    assert {"anchor", "log", "log/content", "core", "desk", "pub", "labels", "day-signer", "desk-export"} <= kept \
        and not kept & set(excludes)
    # desk-core writes its open asks under that very name, and no other service mounts it
    assert f"${{DATA_DIR}}/circles/{P.OPEN_DIR}:/circles/{P.OPEN_DIR}" in _mounts("desk-core")
    assert [n for n in SERVICES if any(f"/circles/{P.OPEN_DIR}" in m for m in _mounts(n))] == ["desk-core"]


def test_circles_refuses_where_it_may_not_run():
    good = {"STACK_LAYOUT": "hardened", "GATEWAY_GOOGLE_ACTIONS": "off"}
    get = lambda d: lambda k, default="": d.get(k, default)  # noqa: E731
    assert init.circles_refusals(get(good), {"suslik", "circles"}, "27.3.1") == []
    assert init.circles_refusals(get({}), {"suslik"}, "") == []                       # off: nothing to refuse
    assert init.circles_refusals(get(good), {"circles"}, "27.3.1") == ["circles needs module suslik"]
    assert init.circles_refusals(get({**good, "STACK_LAYOUT": "legacy"}), {"suslik", "circles"}, "27.3.1")
    assert init.circles_refusals(get({**good, "GATEWAY_GOOGLE_ACTIONS": "on"}), {"suslik", "circles"}, "27.3.1")
    assert init.circles_refusals(get({**good, "DESK_PUSH_HOSTS": "a.example.test *.example.test"}), {"suslik", "circles"}, "27.3.1") == []
    (why,) = init.circles_refusals(get({**good, "DESK_PUSH_HOSTS": "a.example.test,b"}), {"suslik", "circles"}, "27.3.1")
    assert "spaces, not commas" in why
    for v, ok in (("26.0.0", True), ("25.0.5", True), ("25.0.4", False), ("23.0.11", True), ("24.0.9", False),
                  ("23.0.10", False), ("29.1.3", True), ("", False), ("garbage", False)):
        assert init.docker_dns_safe(v) is ok, v
        assert bool(init.circles_refusals(get(good), {"suslik", "circles"}, v)) is not ok, v


@pytest.mark.parametrize("way", ["module", "experimental profile"])
def test_the_circles_refusals_and_the_bearers_come_whichever_way_the_front_desk_comes_on(tmp_path, monkeypatch, way):
    """Review 8 on #131: an experimental instance switches the front desk on with COMPOSE_PROFILES=experimental-circles,
    not MODULES. It gets the same refusals (the Docker DNS floor, Google actions) and the same bearers."""
    me = os.getuid() or 1000
    monkeypatch.setattr(init.os, "getuid", lambda: me)                       # not root: never chown in a test
    good = {"STACK_LAYOUT": "hardened", "GATEWAY_GOOGLE_ACTIONS": "off", "DATA_DIR": str(tmp_path)}
    on = ({"MODULES": "suslik,circles"} if way == "module" else
          {"MODULES": "suslik", "EXPERIMENTAL_OF_DATA_DIR": str(tmp_path / "main"),
           "COMPOSE_PROFILES": "experimental-gamma, experimental-circles"})
    modules = lambda d: {m for m in d.get("MODULES", "").split(",") if m}  # noqa: E731
    get = lambda d: lambda k, default="": d.get(k, default)                  # noqa: E731
    asked = []
    docker = lambda v: lambda: asked.append(v) or v                         # noqa: E731
    s = {**good, **on}
    refused, made = init.front_desk(get(s), modules(s), docker("23.0.10"))
    assert refused and "CVE-2024-29018" in refused[0] and made == [] and asked == ["23.0.10"]
    refused, _ = init.front_desk(get({**s, "GATEWAY_GOOGLE_ACTIONS": "on"}), modules(s), docker("27.3.1"))
    assert any("GATEWAY_GOOGLE_ACTIONS" in r for r in refused)
    refused, made = init.front_desk(get(s), modules(s), docker("27.3.1"))
    assert refused == [] and made
    assert all((tmp_path / "circles" / "keys" / b / "bearer").is_file() for b in init.CIRCLES_BEARERS)
    # off, either way: nothing refused, nothing made, Docker not asked
    asked.clear()
    for off in ({"MODULES": "suslik"}, {"MODULES": "suslik", "COMPOSE_PROFILES": "experimental-circles"},
                {"MODULES": "suslik", "EXPERIMENTAL_OF_DATA_DIR": "/srv/main", "COMPOSE_PROFILES": "circles,jobs"}):
        assert init.front_desk(get({**good, **off}), modules(off), docker("23.0.10")) == ([], []), off
    assert asked == []
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    assert "\n    refused, made = front_desk(get, modules)\n    if refused:\n" in src[src.index("def main("):]


def test_the_installers_circles_line_says_what_stack_init_refuses():
    """Review low on #131: the module table said circles "refuses the hardened layout"; it needs that layout and
    refuses the legacy one. Each refusal the line names is one circles_refusals makes, and the layout it says it
    refuses is the one refused."""
    ins = _load("installer_for_circles_line", "scripts/installer.py")
    line = ins.STATES["circles"][1]
    get = lambda d: lambda k, default="": d.get(k, default)  # noqa: E731
    good = {"STACK_LAYOUT": "hardened", "GATEWAY_GOOGLE_ACTIONS": "off"}
    on = {"suslik", "circles"}
    assert init.circles_refusals(get(good), on, "27.3.1") == []
    for layout in ("legacy", "hardened"):
        refused = bool(init.circles_refusals(get({**good, "STACK_LAYOUT": layout}), on, "27.3.1"))
        assert (f"refuses the {layout} layout" in line) is refused, layout
    assert "Google actions" in line and init.circles_refusals(get({**good, "GATEWAY_GOOGLE_ACTIONS": "on"}), on, "27.3.1")
    assert "Docker older than the DNS fix" in line and init.circles_refusals(get(good), on, "25.0.4")


def test_an_experimental_instance_switches_the_front_desk_on_only_deliberately(tmp_path):
    piece = OPTIONAL["suslik"][EXPERIMENTAL]["services"]
    for name in DESK_SERVICES:
        assert piece[name]["profiles"] == ["experimental-circles"] and piece[name]["oom_score_adj"] == 1000, name
    for name in DESK_JOBS:
        assert piece[name] == {"oom_score_adj": 1000}, name              # keeps `jobs`: never started by up
    edge = piece["desk-edge"]
    assert edge["profiles"] == ["experimental-circles"] and edge["ports"] == ["127.0.0.1:${EXPERIMENTAL_ASKER_PORT:-18794}:8080"]
    assert edge["read_only"] is True and edge["cap_drop"] == ["ALL"] and edge["mem_limit"] == edge["memswap_limit"]
    # review lows on #131: no program runs from its /tmp, a process cap, and a healthcheck of the page it serves
    assert edge["tmpfs"] == ["/tmp:size=4m,mode=1777,noexec"] and 0 < edge["pids_limit"] <= 64
    assert edge["healthcheck"]["test"] == ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/index.html"]
    assert edge["image"] == SERVICES["public-edge"]["image"] and set(edge["networks"]) == {"desk-public", "public"}
    # a fixed address in the full /29: public-edge's own, which the overlay switches off
    edge_ip = edge["networks"]["desk-public"]["ipv4_address"]
    assert edge_ip == SERVICES["public-edge"]["networks"]["desk-public"]["ipv4_address"] == "${STACK_NET:-10.213.7}.234"
    assert piece["public-edge"]["profiles"] == ["experimental-off"]
    text = open(os.path.join(ROOT, "stack", "optional", "suslik", f"{EXPERIMENTAL}.yml"), encoding="utf-8").read()
    # the cost the overlay and docs/CHANNELS.md state is the sum of the caps of what the profile starts
    on = [n for n in (*DESK_SERVICES, "desk-edge")]
    mem = sum(int((piece.get(n) or {}).get("mem_limit", SERVICES.get(n, {}).get("mem_limit", "0m"))[:-1]) for n in on)
    cpus = sum(float((piece.get(n) or {}).get("cpus", SERVICES.get(n, {}).get("cpus", 0))) for n in on)
    gb = f"about {round(mem / 1024 * 2) / 2:g} GB"
    channels = open(os.path.join(ROOT, "docs", "CHANNELS.md"), encoding="utf-8").read()
    for where in (text, channels):
        assert gb in " ".join(where.split()) and f"{cpus:g} cores" in " ".join(where.split()), (gb, cpus)
    # scripts/stack: the experimental-* profiles of COMPOSE_PROFILES, only on an experimental instance
    own = {k: str(tmp_path / k.lower()) for k in ("DATA_DIR", "STATE_DIR", "OPENCLAW_CONFIG_DIR", "SETUP_STATE_DIR")}
    exp = {"MODULES": "suslik", "EXPERIMENTAL_OF_DATA_DIR": str(tmp_path / "main"), "EXPERIMENTAL_OF_ASSISTANT_DIR":
           str(tmp_path / "main-home"), "COMPOSE_PROJECT_NAME": "suslik-exp", "STACK_NET": "10.214.9",
           "EXPERIMENTAL_GATEWAY_PORT": "18793", **own}
    rc, out = _stack(tmp_path, exp, "profiles")
    assert rc == 0 and "experimental-circles" not in out.split()
    rc, out = _stack(tmp_path, {**exp, "COMPOSE_PROFILES": "experimental-circles,jobs,circles"}, "profiles")
    assert rc == 0 and "experimental-circles" in out.split() and "jobs" not in out.split()
    rc, out = _stack(tmp_path, {"MODULES": "suslik", "COMPOSE_PROFILES": "experimental-circles"}, "profiles")
    assert rc == 0 and "experimental-circles" not in out.split()


def test_the_asker_page_is_hash_pinned():
    import subprocess
    import sys
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "asker_page.py"), "--check"], capture_output=True,
                       text=True)
    assert r.returncode == 0, r.stderr
    html = open(os.path.join(ROOT, "stack", "public", "asker", "index.html"), encoding="utf-8").read()
    assert html.count('integrity="sha256-') == 5 and "<script>" not in html and "style=" not in html
    assert "http" not in html.replace("http-equiv", "")                          # no third-party anything


# ── federation (docs/CIRCLES.md §10, §13; module federation) ──────────────────────────────────────────────────────
def test_fed_signer_has_no_network_its_own_uid_and_its_key_on_its_own_volume():
    sig = SERVICES["fed-signer"]
    assert sig["profiles"] == ["federation"] and sig["network_mode"] == "none" and "networks" not in sig
    assert sig["user"].startswith("64011:") and sig["read_only"] is True and sig["cap_drop"] == ["ALL"]
    assert "ports" not in sig and "env_file" not in sig
    assert "fed_signer_key:/var/lib/fed-signer" in sig["volumes"]
    # the chains read-only; the one writable DATA_DIR mount is where the sealed root goes for the backup
    assert "${DATA_DIR}/federation/root-sealed:/sealed" in sig["volumes"]
    assert sig["environment"]["FED_SIGNER_SEALED_DIR"] == "/sealed"
    for v in sig["volumes"]:
        if v.startswith("${DATA_DIR}") and v != "${DATA_DIR}/federation/root-sealed:/sealed":
            assert v.endswith(":ro"), v
    # the plain root key never reaches a backup: a named volume, not DATA_DIR
    assert "fed_signer_key" in STACK["volumes"]


def test_federation_is_on_desk_and_desk_public_only_and_binds_each_listener_to_its_own_address():
    fed = SERVICES["federation"]
    nets = STACK["networks"]
    assert fed["profiles"] == ["federation"] and set(fed["networks"]) == {"desk", "desk-public"}
    assert "egress" not in fed["networks"] and "ports" not in fed and fed["read_only"] and fed["cap_drop"] == ["ALL"]
    env = fed["environment"]
    assert env["FED_LOCAL_LISTEN"] == fed["networks"]["desk"]["ipv4_address"] + ":8461"
    assert env["FED_PUBLIC_LISTEN"] == fed["networks"]["desk-public"]["ipv4_address"] + ":8460"
    assert fed["networks"]["desk"]["ipv4_address"] == "${STACK_NET:-10.213.7}.228"
    assert nets["desk"]["ipam"]["config"][0]["subnet"] == "${STACK_NET:-10.213.7}.224/29"
    assert nets["desk-public"]["ipam"]["config"][0]["subnet"] == "${STACK_NET:-10.213.7}.232/29"
    assert nets["desk"]["internal"] and nets["desk-public"]["internal"]
    # its only way out is desk-egress, with its own bearer
    assert env["DESK_EGRESS_URL"] == "http://desk-egress:3128" and "FED_EXTRA_CA_FILE" not in env
    # the two MLS files in two directories; the chains read-only; the plain root key not here at all
    vols = fed["volumes"]
    assert "${DATA_DIR}/federation/mls-durable:/mls-durable" in vols and "${DATA_DIR}/federation/mls-secrets:/mls-secrets" in vols
    assert not any("fed_signer_key" in v for v in vols)
    for v in vols:
        if "/circles/" in v and "keys" not in v:
            assert v.endswith(":ro"), v


def test_desk_egress_is_the_only_new_service_on_egress_and_serves_federation_only_with_its_bearer():
    egr = SERVICES["desk-egress"]
    assert egr["profiles"] == ["circles"] and set(egr["networks"]) == {"desk-public", "desk-llm", "egress"}
    cmd = egr["command"][-1]
    assert "--static" in cmd and "--control" not in cmd
    assert "[ -s /bearers/federation/bearer ]; then" in cmd and "--allow federation \"*\"" in cmd
    for name in ("federation", "fed-signer"):
        assert "egress" not in SERVICES[name].get("networks", [])


def test_desk_egress_command_starts_a_static_proxy_with_federation_capped(tmp_path):
    """The compose command, run by sh up to its exec, gives argv the merged proxy takes: federation with its bearer,
    any public host, and a tunnel cap of its own, beside desk-llm-proxy; with no bearer file, no federation client."""
    import subprocess
    import sys
    cmd = SERVICES["desk-egress"]["command"][-1].replace("$$", "$")
    cmd = cmd.replace("/bearers/federation/", str(tmp_path / "keys") + "/")
    cmd = cmd.replace("/bearers/desk-llm-proxy/", str(tmp_path / "llm") + "/")
    (tmp_path / "llm").mkdir()
    (tmp_path / "llm" / "bearer").write_text("l" * 48)
    cmd = cmd.replace("exec python3 stack/cxegress/proxy.py", "printf '%s\\n'")
    cmd = cmd.replace("${STACK_NET:-10.213.7}", "10.213.7")
    sys.path.insert(0, os.path.join(ROOT, "stack", "cxegress"))
    proxy = _load("cxegress_for_compose", "stack/cxegress/proxy.py")

    def argv(peers="peers"):
        out = subprocess.run(["sh", "-c", cmd, "sh"], capture_output=True, text=True, check=True,
                             env={"PATH": os.environ["PATH"], "CX_EGRESS_REFUSE": "", "FRONTDESK_PEERS": peers}).stdout
        return proxy.parse_args(out.splitlines())

    assert [n for n, _ in argv().bearer] == ["desk-llm-proxy"] and argv().max_tunnels == []
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "bearer").write_text("b" * 48)
    assert [n for n, _ in argv(peers="").bearer] == ["desk-llm-proxy"]      # the module off again: its bearer stays
    args = argv()
    assert args.static and args.control is None
    caps = {name: int(n) for name, n in args.max_tunnels}
    assert set(caps) == {"federation"}
    p = proxy.StaticProxy(proxy.static_clients(args.bearer, args.allow), args.stack_net, max_tunnels=caps)
    assert set(p._bearers) == {"desk-llm-proxy", "federation"}
    assert p._grants["federation"].max_tunnels == caps["federation"]


def test_federation_dirs_and_bearers_are_made_once_with_the_module_on(tmp_path, monkeypatch):
    """docs/CIRCLES.md §10.10: the two MLS directories apart (the secrets one never backed up), the tip and marks
    private; desk-core's and desk-egress's bearers made once and kept."""
    monkeypatch.setattr(init.os, "getuid", lambda: 0)
    monkeypatch.setattr(init.os, "chown", lambda p, u, g: None)
    made = [os.path.relpath(d, tmp_path) for d in init.make_federation_dirs(str(tmp_path), 1000, 1000)]
    assert {"federation/mls-durable", "federation/mls-secrets", "federation/tip", "federation/marks"} <= set(made)
    for d in ("mls-durable", "mls-secrets", "tip", "marks"):
        assert oct(os.stat(tmp_path / "federation" / d).st_mode & 0o777) == "0o700"
    # fed-signer (its own UID, the stack's group) writes the sealed root; nobody else may
    assert oct(os.stat(tmp_path / "federation" / "root-sealed").st_mode & 0o777) == "0o770"
    # and the backup takes it: the federation store excludes only the secrets, the tip and the marks
    desc = json.load(open(os.path.join(ROOT, "connectors", "platform", "federation", "connector.json"), encoding="utf-8"))
    assert {e["glob"] for e in desc["backup"]["exclude"]} == {"mls-secrets", "tip", "marks"}
    tokens = {n: (tmp_path / "circles" / "keys" / n / "bearer").read_text() for n in ("federation-local", "desk-egress-federation")}
    assert all(len(t) >= 32 and all(c.isalnum() or c in "-_" for c in t) for t in tokens.values())
    assert tokens["federation-local"] != tokens["desk-egress-federation"]
    init.make_federation_dirs(str(tmp_path), 1000, 1000)
    assert {n: (tmp_path / "circles" / "keys" / n / "bearer").read_text() for n in tokens} == tokens
    src = open(os.path.join(ROOT, "scripts", "stack-init.py"), encoding="utf-8").read()
    main = src[src.index("def main("):]
    assert 'if "federation" in modules:\n        make_federation_dirs(' in main


def test_federation_gets_its_own_name_or_a_path_and_only_json_without_script():
    """docs/CIRCLES.md §13: FEDERATION_PUBLIC_NAME (the owner's own, per instance) gets a site serving only
    /federation/v1/*; without one, the path goes to federation before the gateway's catch-all. Forced headers either
    way; nothing without the module, nothing in setup mode."""
    def render(modules, **kw):
        values = {"SUSLIK_PUBLIC_NAME": "203-0-113-7.sslip.io", "SUSLIK_FALLBACK_NAME": "", "PUBLIC_EDGE_MODE": "full",
                  "SUSLIK_TLS": "acme", **kw}
        return init.public_caddyfile(values, modules)
    assert "federation" not in render(set()) and "8460" not in render(set())
    site = render({"suslik", "federation"}, FEDERATION_PUBLIC_NAME="fed.alex.example")
    assert "fed.alex.example {" in site.splitlines() and "{{" not in site
    own = site[site.index("fed.alex.example {"):]
    assert "reverse_proxy 10.213.7.237:8460" in own and "respond 404" in own and "suslik-gateway" not in own
    main = site[:site.index("fed.alex.example {")]
    assert "handle /federation/v1/*" not in main
    path = render({"suslik", "federation"})
    assert path.index("handle /federation/v1/*") < path.index("reverse_proxy suslik-gateway:8000")
    for text in (site, path):
        block = text[text.index("handle /federation/v1/*"):]
        block = block[:block.index("reverse_proxy")]
        for want in ("Content-Type application/json", "X-Content-Type-Options nosniff",
                     "Content-Security-Policy \"sandbox; default-src 'none'\"", "-Service-Worker-Allowed", "max_size 64KB"):
            assert want in block, want
    assert "federation" not in render({"suslik", "federation"}, PUBLIC_EDGE_MODE="setup")
    assert "10.77.3.237:8460" in render({"suslik", "federation"}, STACK_NET="10.77.3")
    with pytest.raises(ValueError):
        render({"suslik", "federation"}, FEDERATION_PUBLIC_NAME="fed.example/../x")
    # the federation name may be the main name itself: the path on the one site, which Caddy would refuse twice
    same = render({"suslik", "federation"}, FEDERATION_PUBLIC_NAME="203-0-113-7.sslip.io")
    assert same.count("203-0-113-7.sslip.io {") == 1 and "handle /federation/v1/*" in same
    assert same == render({"suslik", "federation"})
    # beside the asker host: each name its own site; one name for both is refused (Caddy would not start)
    three = render({"suslik", "circles", "federation"}, FEDERATION_PUBLIC_NAME="fed.alex.example",
                   ASKER_PUBLIC_NAME="ask.alex.example").splitlines()
    assert all(three.count(f"{n} {{") == 1 for n in ("203-0-113-7.sslip.io", "fed.alex.example", "ask.alex.example"))
    with pytest.raises(ValueError):
        render({"suslik", "circles", "federation"}, FEDERATION_PUBLIC_NAME="ask.alex.example",
               ASKER_PUBLIC_NAME="ask.alex.example")
    # the setup page's own render passes no modules
    assert "public_caddyfile(values)" in open(os.path.join(ROOT, "scripts", "setup_boot.py"), encoding="utf-8").read()


def test_the_experimental_federation_edge_routes_exactly_as_public_edges_federation_site():
    """stack/public/federation-edge.Caddyfile (an experimental instance, public-edge off) serves /federation/v1/*
    with the same limits and forced headers as the FEDERATION=site block of Caddyfile.tmpl, and nothing else."""
    def block(text, start):
        i = text.index(start)
        depth, j = 0, text.index("{", i)
        for k in range(j, len(text)):
            depth += {"{": 1, "}": -1}.get(text[k], 0)
            if depth == 0:
                return text[i:k + 1]
        raise AssertionError(start)

    tmpl = open(os.path.join(ROOT, "stack", "public", "Caddyfile.tmpl"), encoding="utf-8").read()
    edge = open(os.path.join(ROOT, "stack", "public", "federation-edge.Caddyfile"), encoding="utf-8").read()
    site = tmpl[tmpl.index("#if FEDERATION=site"):]
    norm = lambda b: [line.strip() for line in b.replace("{{FED_UPSTREAM}}", "UP").replace("{$FED_UPSTREAM}", "UP").splitlines()
                      if line.strip()]
    assert norm(block(site, "handle /federation/v1/*")) == norm(block(edge, "handle /federation/v1/*"))
    assert "respond 404" in block(edge, ":8080") and "auto_https off" in edge and "admin off" in edge


def test_only_the_new_google_account_can_skip_gateway_recreation():
    old = {"GOOGLE_REFRESH_TOKEN_WORK": "GOOGLE_REFRESH_TOKEN_WORK=w", "OPENAI_API_KEY": "OPENAI_API_KEY=fake"}
    new = {**old, "GOOGLE_REFRESH_TOKEN_HOME": "GOOGLE_REFRESH_TOKEN_HOME=h"}
    assert init.only_new_google_token(old, new, "home")
    assert init.only_new_google_token(old, {**new, "GOOGLE_DRIVE_READ_HOME": "GOOGLE_DRIVE_READ_HOME=on"}, "home")
    assert not init.only_new_google_token(old, {**new, "GOOGLE_DRIVE_READ_WORK": "GOOGLE_DRIVE_READ_WORK=on"}, "home")
    assert not init.only_new_google_token(old, {**new, "GOOGLE_DRIVE_READ_HOME": "GOOGLE_DRIVE_READ_HOME=off"}, "home")
    assert not init.only_new_google_token({}, new, "home")
    assert not init.only_new_google_token(old, new, "other")
    assert not init.only_new_google_token(old, {**new, "GOOGLE_REFRESH_TOKEN_WORK": "changed"}, "home")
    assert not init.only_new_google_token(old, {**new, "OPENAI_API_KEY": "changed"}, "home")
    assert not init.only_new_google_token(new, old, "home")


def test_google_add_refreshes_the_sidecar_and_preserves_other_restart_requests(tmp_path, monkeypatch, capsys):
    state = str(tmp_path / "state")
    config = {"STACK_LAYOUT": "hardened", "GATEWAY_GOOGLE_ACTIONS": "on", "STATE_DIR": state}
    monkeypatch.setattr(init.settings, "get", config.get)
    monkeypatch.setattr(init.settings, "get_list", lambda _: ["gmail", "calendar"])
    monkeypatch.setattr(init, "ROOT", str(tmp_path))
    write = init.write_secret_scopes
    monkeypatch.setattr(init, "write_secret_scopes", lambda *a, **kw: write(*a, root=str(tmp_path), **kw))
    source = tmp_path / "secrets.env"
    source.write_text("GOOGLE_REFRESH_TOKEN_WORK=old\nOPENCLAW_GATEWAY_PASSWORD=fixture\n")
    assert init.main(["--secrets"]) == 0
    capsys.readouterr()
    source.write_text(source.read_text() + "GOOGLE_REFRESH_TOKEN_HOME=fresh\nGOOGLE_DRIVE_READ_HOME=on\n")
    assert init.main(["--secrets", "--google-add=home"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "restart: google-actions"
    assert "GOOGLE_DRIVE_READ_HOME=on" in (tmp_path / "state/secrets/google.env").read_text()
    source.write_text(source.read_text().replace("fresh", "rotated"))
    assert init.main(["--secrets", "--google-add=home"]) == 0
    assert set(capsys.readouterr().out.splitlines()[-1].split()[1:]) == {"google-actions", "openclaw-gateway"}


def test_selfadmin_replies_only_get_the_selected_key_when_enabled(tmp_path):
    (tmp_path / "secrets.env").write_text("ANTHROPIC_API_KEY=a\nOPENAI_API_KEY=b\nTELEGRAM_BOT_TOKEN=t\n")
    for enabled, provider, extra in [(True, "anthropic", ["ANTHROPIC_API_KEY"]), (True, "openai", ["OPENAI_API_KEY"]),
                                     (False, "openai", []), (True, "unknown", []), (True, "", [])]:
        init.write_secret_scopes(str(tmp_path), False, root=str(tmp_path), reply_provider=provider,
                                 modules=frozenset(["selfadmin"] if enabled else []))
        assert _keys((tmp_path / "secrets/selfadmin.env").read_text().splitlines()) == ["TELEGRAM_BOT_TOKEN", *extra]
    assert init.SCOPES["selfadmin"] == ["TELEGRAM_BOT_TOKEN"]


def test_worker_reads_live_approval_database_with_wal_read_only():
    svc = SERVICES["selfadmin"]
    assert svc["environment"]["PAYMENTS_SUSLIK_DB"] == "/suslik-approvals/suslik.sqlite"
    assert "${DATA_DIR}/suslik/data:/suslik-approvals:ro" in svc["volumes"]
    assert "${DATA_DIR}/suslik/data:/data" in SERVICES["suslik-gateway"]["volumes"]
